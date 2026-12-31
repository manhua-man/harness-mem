"""Read Codex conversations directly, without opening the memory backend."""

from __future__ import annotations

from collections import Counter, defaultdict
from hashlib import sha256
from io import BytesIO
import json
import os
import re

from harness_mem.adapters.codex.adapter import CodexAdapter
from harness_mem.adapters.codex_rollout import InvalidRolloutCompression, is_compressed_rollout, read_rollout_bytes
from harness_mem.adapters.parser import parse_codex_archive_jsonl_session
from harness_mem.adapters.source_inspection import metadata_project_root, structured_roots
from harness_mem.capture_policy import decide_capture, redact_private_text, source_capture_policy
from harness_mem.commands.manual_condition_review import codex_user_span
from harness_mem.commands.session_inventory import (
    _device_project_name, _project_context_labels, _record_dependency_stamps, _unchanged,
)
from harness_mem.config.errors import ConfigError
from harness_mem.mcp.read_projection import resolve_read_budget
from harness_mem.mcp.response_budget import serialized_result_tokens
from harness_mem.read_knowledge import _passage_matches, _passage_terms
from harness_mem.transcript_chunking import source_uri_from_path


def _digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:32]


def _records(path):
    # Preserve ordinals for the native parent-history boundary. Discard bulky
    # non-dialogue events as we go, retaining calls needed by verified answers.
    records = []
    input_calls = set()
    inherited = False
    with (BytesIO(read_rollout_bytes(path)) if is_compressed_rollout(path) else path.open("rb")) as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("invalid_rollout_record")
            if not records and row.get("type") == "session_meta" and isinstance(row.get("payload"), dict):
                inherited = "subagent_history_start_ordinal" in row["payload"]
            ordinal = row.get("ordinal")
            payload = row.get("payload")
            kind = row.get("type")
            if kind == "response_item" and isinstance(payload, dict):
                event = payload.get("type")
                if event == "function_call" and payload.get("name") == "request_user_input":
                    input_calls.add(payload.get("call_id"))
                elif event in {"function_call", "function_call_output"}:
                    # Keep call identities for conflict checks in codex_verified_answers.
                    if payload.get("call_id") not in input_calls:
                        payload.pop("output", None)
                        payload.pop("arguments", None)
                elif event not in {"message", "agent_message"}:
                    row = {}
            elif kind == "event_msg" and isinstance(payload, dict):
                if inherited and payload.get("type") == "item_completed":
                    # Keep native provenance without retaining tool results or reasoning.
                    item = payload.get("item")
                    if isinstance(item, dict) and item.get("type") != "UserMessage":
                        payload["item"] = {"type": item.get("type")}
                elif payload.get("type") not in {"user_message", "agent_message", "task_started", "thread_settings_applied"}:
                    row = {}
            elif kind not in {"session_meta", "turn_context", "retained_context"}:
                row = {}
            if inherited and not row:
                row = {"ordinal": ordinal}
            records.append(row)
    return records


def _admitted(config, record):
    return decide_capture(config, client="codex", session_id=record["session_id"],
                          source_uri=source_uri_from_path(record["path"])).admitted


def _conversation(record):
    """Recheck workspace policy using all native roots, including late turns."""
    stamps = _record_dependency_stamps(record)
    if not _admitted(source_capture_policy(record["project_roots"]), record):
        return None
    try:
        records = _records(record["path"])
    except (OSError, ValueError) as exc:
        # A concurrent append may leave the reader on an incomplete JSON line.
        if not _unchanged(stamps):
            raise ValueError("session_changed") from exc
        raise
    if not _unchanged(stamps):
        raise ValueError("session_changed")
    roots = list(dict.fromkeys(structured_roots(records, "codex")))
    stamps.extend(_record_dependency_stamps({**record, "project_roots": roots}))
    policy = source_capture_policy(roots)
    if not _admitted(policy, record):
        return None
    issues = []
    meta, turns = parse_codex_archive_jsonl_session(record["path"], records=records, issues=issues)
    if not _unchanged(stamps):
        raise ValueError("session_changed")
    if issues:
        raise ValueError(issues[0]["code"])
    if not any(records):
        raise ValueError("empty_session")
    if meta.get("native_session_id") not in (None, record["session_id"]):
        raise ValueError("session_id_mismatch")
    return meta, turns, metadata_project_root(roots), policy.capture_private_tags


def _failure_code(exc):
    # Only expose stable issue codes. Exception messages can contain private paths or text.
    if isinstance(exc, InvalidRolloutCompression):
        return "invalid_compression"
    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
        return "invalid_jsonl"
    if isinstance(exc, OSError):
        return "session_io_error"
    if isinstance(exc, ConfigError):
        return "capture_config_error"
    if isinstance(exc, ValueError) and str(exc) in {
        "session_changed", "session_id_mismatch", "empty_session", "invalid_rollout_record",
        "codex_unverified_inherited_history", "invalid_codex_header", "invalid_retained_answer",
        "author_conflict", "parse_failed",
    }:
        return str(exc)
    return "unreadable_session"


def _dialogue(turns, private_tags):
    # Keep native authorship. "User:" quoted by an assistant is still assistant text.
    hidden = False
    for number, turn in enumerate(turns, 1):
        user = turn["user"]
        start, end = codex_user_span(user)
        if start == end:
            continue
        messages = []
        for role, text in [("user", user[start:end]), *(("assistant", a) for a in turn["assistant"])]:
            if private_tags:
                if hidden:
                    close = re.search(r"</private\s*>", text, re.I)
                    if not close:
                        continue
                    text, hidden = text[close.end():], False
                text, _ = redact_private_text(text)
                opening = re.search(r"<private\b", text, re.I)
                if opening:
                    text, hidden = text[:opening.start()], True
            item = (role, text.strip())
            if item[1] and item not in messages:
                messages.append(item)
        if messages:
            yield number, messages


_HISTORY_FRAMING = re.compile(
    r"(?:在|是|有)?哪[一几]?[次场条段个天](?:的)?(?:聊天|对话|会话|记录)?[中里]?|"
    r"(?:历史|之前的|以前的)?(?:聊天|会话|对话)(?:记录)?[中里]?|"
    r"(?:提到|提起|谈到|讨论|说到|聊到|聊起|说起|提及|聊|说)过|怎么决定|"
    r"\b(?:previous|discuss(?:ed)?|conversation|session|history|mention(?:ed)?)\b",
    re.I,
)


def _match(text, query, terms):
    folded = text.casefold()
    index = folded.find(query)
    if index >= 0:
        return (2, len(terms)), index
    hits = _passage_matches(text, terms)
    if not hits or (len(hits) == 1 and len(terms) > 1 and len(next(iter(hits))) <= 2):
        return None
    # Prefer the densest group of matching terms in a long assistant answer.
    offsets = sorted(folded.index(term) for term in hits)
    anchor = offsets[0]
    best = left = 0
    for right, pos in enumerate(offsets):
        while pos - offsets[left] >= 120:
            left += 1
        if right - left > best:
            best, anchor = right - left, offsets[left]
    return (1, len(hits)), anchor


def _excerpt(text, offset, length):
    start = min(max(0, offset - 90), max(0, len(text) - length))
    end = start + length
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def _matches(record, conversation, name, query, terms, binding, selected):
    meta, turns, root, private = conversation
    origin = meta["codex_session_origin"]["kind"]
    locator = _digest([binding, str(record["path"]), record["session_id"]])
    for number, messages in _dialogue(turns, private):
        matches = []
        for role, text in messages:
            match = _match(text, query, terms)
            if match:
                score, offset = match
                matches.append((score, role, text, offset))
        if not matches:
            continue
        score, role, text, offset = max(matches, key=lambda row: row[0])
        revision = _digest([name, root, origin, number, messages])
        cursor = f"hist.read.{locator}.{revision}"
        if selected and cursor != selected:
            continue
        item = {
            "project_name": name, "session_id": record["session_id"],
            "archived": record["source_kind"] == "codex-archive",
            "session_time": meta.get("start_timestamp") or None, "origin": origin,
            "turn": number, "role": role, "excerpt": _excerpt(text, offset, max(300, len(query))),
            "read_cursor": cursor,
        }
        if selected:
            item["messages"] = [{"role": speaker, "text": body} for speaker, body in messages]
        yield (score, record["mtime_ns"], number), item


def _invalid(reason):
    return {"status": "invalid", "reason": reason, "memories": [], "history": []}


def search_history(query, *, directory, project, budget_tokens, cursor, read_cursor, detail):
    """Rank one excerpt per matching turn, with a verified full-turn reread."""
    if not query or detail not in {"auto", "candidates", "full"}:
        return _invalid("History needs a non-empty query and a supported detail level.")
    if any(c is not None and not isinstance(c, str) for c in (read_cursor, cursor)):
        return _invalid("History cursors must be strings.")
    if read_cursor is not None and (detail != "full" or cursor is not None):
        return _invalid("Use detail=full with a single history read cursor.")
    binding = [query, project]
    terms = _passage_terms(_HISTORY_FRAMING.sub(" ", query))
    issues = []
    failures = Counter()
    issue_sessions = defaultdict(list)
    try:
        records = CodexAdapter(None, scope="all").list_session_metadata(issues=issues)
        labels = _project_context_labels(directory)
        owners = {}
        roots = {metadata_project_root(r["project_roots"]) for r in records}
        names = {root: _device_project_name(root, labels, owners) for root in sorted(roots) if root}
    except (OSError, ValueError, ConfigError):
        return {"status": "unavailable", "memories": [], "history": [],
                "reason": "Could not list local Codex sessions."}
    failures.update(issue["code"] for issue in issues)
    matches = []
    searched = 0
    for record in records:
        if record["session_id"] == os.environ.get("CODEX_THREAD_ID"):
            continue
        if read_cursor is not None:
            key = _digest([binding, str(record["path"]), record["session_id"]])
            if not read_cursor.startswith(f"hist.read.{key}."):
                continue
        try:
            if project and names.get(metadata_project_root(record["project_roots"]), "").casefold() != project.casefold():
                continue
            conversation = _conversation(record)
            if conversation is None:
                continue
            root = conversation[2]
            name = names.get(root)
            if project and (not name or name.casefold() != project.casefold()):
                continue
            rows = list(_matches(record, conversation, name, query.casefold(), terms, binding, read_cursor))
            matches.extend(rows)
            searched += 1
        except (OSError, ValueError, KeyError, TypeError, AttributeError, ConfigError) as exc:
            code = _failure_code(exc)
            failures[code] += 1
            issue_sessions[code].append(record["session_id"])
    matches.sort(key=lambda pair: pair[0], reverse=True)
    results = [item for _, item in matches]
    if read_cursor is not None and len(results) != 1:
        invalid = _invalid("History selection changed or is no longer available. Search again.")
        if failures:
            invalid.update(incomplete=True, issues=dict(failures), issue_sessions=dict(issue_sessions))
        return invalid
    result = {
        "query": query, "project_name": project, "memories": [], "history": [],
        "status": "available" if results else "unavailable" if failures else "empty",
        "sessions_searched": searched, "total_matches": len(results),
    }
    if failures:
        result.update(incomplete=True, issues=dict(failures))
        if issue_sessions:
            result["issue_sessions"] = dict(issue_sessions)
    if read_cursor is not None:
        result["history"] = results
        return result
    revision = _digest([binding, [r["read_cursor"] for r in results]])
    start = 0
    if cursor is not None:
        prefix = f"hist.page.{revision}."
        if not cursor.startswith(prefix) or not cursor[len(prefix):].isdecimal() or len(cursor) > len(prefix) + 12:
            return _invalid("History results changed or cursor is invalid. Search again.")
        start = int(cursor[len(prefix):])
        if not 0 < start < len(results):
            return _invalid("History cursor is out of range.")
    budget = resolve_read_budget(budget_tokens, surface="search")
    for i in range(start, len(results)):
        page = {**result, "history": [*result["history"], results[i]]}
        if i + 1 < len(results):
            args = {"mode": "history", "query": query, "cursor": f"hist.page.{revision}.{i + 1}"}
            if project:
                args.update(scope="project", project_name=project)
            if budget_tokens is not None:
                args["budget_tokens"] = budget_tokens
            page["continuation"] = {"arguments": args}
        else:
            page.pop("continuation", None)
        if i > start and serialized_result_tokens(page)[0] > budget:
            break
        result = page
    return result
