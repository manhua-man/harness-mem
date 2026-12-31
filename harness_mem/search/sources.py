"""Reopen verified Codex turns cited by a current knowledge entry."""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from io import BytesIO
import json
import os
import sqlite3
from urllib.parse import parse_qs, urlsplit

from harness_mem.adapters.codex_rollout import is_compressed_rollout, read_rollout_bytes
from harness_mem.adapters.parser import extract_archived_text, render_codex_conversation
from harness_mem.capture_policy import redact_private_text
from harness_mem.commands.manual_condition_review import codex_user_span
from harness_mem.commands.session_inventory import _unchanged
from harness_mem.config.errors import ConfigError
from harness_mem.mcp.distill_projection import _parse_exchanges, render_distill_exchange_windows
from harness_mem.search.history import CodexAdapter, _conversation, _dialogue, _digest, _failure_code
from harness_mem.storage.transcript_store import TranscriptStore
from harness_mem.transcript_chunking import source_uri_from_path, transcript_revision, transcript_source_id


def source_cursor(binding, entry, links):
    # Bind even when a citation changed without changing the stored statement.
    return "src." + _digest([binding, entry.model_dump(mode="json"), sorted(
        (link["locator"], link["content_sha256"]) for link in links
    )])


def _references(links):
    # Never open the path embedded in a locator. Only use the caller's store.
    groups = defaultdict(set)
    missing = 0
    for link in links:
        try:
            params = parse_qs(urlsplit(link["locator"]).fragment, strict_parsing=True)
            source, = params["source_id"]
            revision, = params["source_revision"]
            number, = params["exchange"]
            if not source or not revision or not number.isdecimal() or int(number) < 1:
                raise ValueError
            groups[source, revision].add((int(number), link["content_sha256"]))
        except (KeyError, ValueError, TypeError):
            missing += 1
    return groups, missing


def _candidates(directory, entry, source, revision, records, issue_sessions):
    # An archived or relocated session may have a different native path.
    session_id = None
    if (directory / "transcript_ledger.sqlite").is_file():
        with closing(TranscriptStore(directory, read_only=True)) as store:
            frozen = store.get_revision(source, revision)
        if frozen is not None:
            if (frozen.project_name != entry.project_name
                    or frozen.client not in {"codex", "codex-archive"}):
                return
            session_id = frozen.session_id
    report = entry.source_report
    if report and (report.source_id, report.source_revision) == (source, revision):
        if session_id and session_id != report.session_id:
            return
        session_id = report.session_id

    for record in records:
        sid = record["session_id"]
        if sid == os.environ.get("CODEX_THREAD_ID"):
            continue
        if session_id:
            if sid != session_id:
                continue
        elif not any(transcript_source_id(
            client=client, project_name=entry.project_name, session_id=sid,
            source_uri=source_uri_from_path(record["path"]),
        ) == source for client in ("codex", "codex-archive")):
            continue
        try:
            conversation = _conversation(record)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, ConfigError) as exc:
            issue_sessions[_failure_code(exc)].add(sid)
            raise
        if conversation is None:
            continue
        meta, turns, _, private = conversation
        text = render_codex_conversation(turns)
        if private:
            text, _ = redact_private_text(text)
        if transcript_revision(text) == revision:
            yield sid, meta, text, dict(_dialogue(turns, private)), record, turns, private


def _same_task(record, previous, fragment):
    """Require one closed native task with exactly this sequence of authored messages."""
    sid, tid = record["session_id"], previous["turn_id"]
    expected = [("user", previous["user"]), ("UserMessage", previous["user"])]
    for turn in (previous, fragment):
        if turn is fragment:
            expected.append(("user", fragment["user"]))
        for answer in turn["assistant"]:
            expected.extend([("AgentMessage", ""), ("assistant", answer)])

    events = []
    active = complete = context = False
    path = record["path"]
    # Use only the admitted snapshot. Native event metadata proves ownership,
    # but the text we return always comes from the filtered dialogue projection.
    stamps = [(path, record["mtime_ns"], record["size_bytes"])]
    with (BytesIO(read_rollout_bytes(path)) if is_compressed_rollout(path) else path.open("rb")) as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            payload = row.get("payload")
            if not isinstance(payload, dict):
                continue
            kind = row.get("type")
            event = payload.get("type") if kind == "event_msg" else None
            owner = payload.get("turn_id")
            if event == "task_started" and owner == tid:
                if active or complete:
                    return False
                active = True
                continue
            if not active:
                continue
            if owner not in (None, tid) or payload.get("thread_id") not in (None, sid):
                return False
            if kind in ("retained_context", "session_meta") or event in (
                "task_started", "turn_aborted", "user_message", "agent_message",
            ):
                return False
            if kind == "turn_context":
                if owner != tid:
                    return False
                context = True
            elif event == "task_complete":
                if owner != tid or not context or events != expected:
                    return False
                active, complete = False, True
            elif event == "item_completed":
                item = payload.get("item") or {}
                author = item.get("type")
                if author in ("UserMessage", "AgentMessage"):
                    if owner != tid or payload.get("thread_id") != sid:
                        return False
                    body = extract_archived_text(item.get("content")) if author == "UserMessage" else ""
                    events.append((author, body))
            elif kind == "response_item" and payload.get("type") == "message":
                role = payload.get("role")
                if role in ("user", "assistant"):
                    events.append((role, extract_archived_text(payload.get("content"))))
    return complete and _unchanged(stamps)


def _continuation(candidate, exchange):
    """Recover only an implicit environment-only split of one real user turn."""
    _, meta, _, dialogue, record, turns, private = candidate
    if meta["codex_session_origin"]["kind"] != "primary" or len(exchange["user"]) != 1:
        return None
    user, = exchange["user"]
    answers = exchange["assistant"]
    if (not answers or not user.startswith("<environment_context>")
            or not user.endswith("</environment_context>") or codex_user_span(user) != (0, 0)):
        return None
    indices = [i for i, turn in enumerate(turns)
               if turn["user"] == user and turn["assistant"] == answers]
    if len(indices) != 1 or indices[0] not in dialogue:
        return None
    # The zero-based fragment index is also the preceding turn's one-based number.
    number, = indices
    previous, fragment = turns[number - 1:number + 1]
    if (not fragment["turn_id"].startswith("implicit-") or dialogue[number][0][0] != "user"
            or not _same_task(record, previous, fragment)):
        return None
    # Reapply privacy and deduplication across the original prefix. Never change
    # the shared dialogue, even for another citation to the same native task.
    joined = {**previous, "assistant": previous["assistant"] + answers}
    messages = dict(_dialogue([*turns[:number - 1], joined], private)).get(number)
    if messages == [*dialogue[number], *(("assistant", answer) for answer in answers)]:
        return number, messages
    return None


def _turns(candidate, references):
    sid, meta, text, dialogue = candidate[:4]
    windows = {w["exchange_index"]: w["content_sha256"]
               for w in render_distill_exchange_windows(text, [i for i, _ in references])}
    exchanges = _parse_exchanges(text)[1]
    for index, digest in sorted(references):
        if windows.get(index) != digest:
            continue
        # Distill may merge exchanges. A matching ordinal alone is insufficient.
        cited = set()
        exchange = exchanges[index - 1]
        for role in ("user", "assistant"):
            for body in exchange[role]:
                if role == "user":
                    body = body[slice(*codex_user_span(body))]
                if body.strip():
                    cited.add((role, body.strip()))
        matches = [n for n, msgs in dialogue.items() if cited and cited.issubset(msgs)]
        if len(matches) == 1:
            number, = matches
            messages = dialogue[number]
        elif not matches and cited:
            try:
                recovered = _continuation(candidate, exchange)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                # A failed second read must not suppress other valid citations.
                continue
            if not recovered:
                continue
            number, messages = recovered
        else:
            continue
        yield {
            "session_id": sid, "time": meta.get("start_timestamp"), "turn": number,
            "origin": meta["codex_session_origin"]["kind"],
            "messages": [{"role": role, "text": body} for role, body in messages],
        }


def read_sources(directory, entry, links):
    groups, missing = _references(links)
    originals = []
    issue_sessions = defaultdict(set)
    try:
        records = CodexAdapter(None, scope="all").list_session_metadata(issues=[])
    except (OSError, ValueError, ConfigError):
        records = []
    for (source, revision), references in sorted(groups.items()):
        missing += len(references)
        try:
            candidate, = _candidates(directory, entry, source, revision, records, issue_sessions)
            for item in _turns(candidate, references):
                if item not in originals:
                    originals.append(item)
                missing -= 1
        except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, AttributeError, ConfigError):
            continue
    result = {"status": "available" if originals else "unavailable", "memories": [],
              "original": originals, "unavailable": missing}
    if missing:
        result["incomplete"] = True
    if issue_sessions:
        result["issues"] = {code: len(ids) for code, ids in issue_sessions.items()}
        result["issue_sessions"] = {code: sorted(ids) for code, ids in issue_sessions.items()}
    return result
