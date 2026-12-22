"""Read Codex tool material from one prepared source, without expanding capture.

The immutable conversation remains the author-evidence authority. Native tool
records are a separate, on-demand aid; they are never user/assistant exchanges.
"""

from __future__ import annotations

from collections import defaultdict
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from typing import Any

from harness_mem.adapters import source_metadata
from harness_mem.adapters.codex_rollout import decode_rollout_bytes
from harness_mem.adapters.source_inspection import normalized_root, ownership_for, structured_roots
from harness_mem.capture_policy import decide_capture, redact_private_text, source_capture_policy
from harness_mem.core.schemas.session_distill import SessionDistillJob
from harness_mem.native_source_cleanup import (
    _codex_activity_lock_path, _codex_task_state_db_path, _is_link_or_reparse,
    _probe_activity_lock, _probe_codex_task_activity, path_from_local_file_uri,
)


_BOUNDARY = (
    "Native tool material only; not a user decision, assistant statement, or proof of "
    "current external truth. Use the existing conversation refs for author evidence. "
    "Only native tool-call/output records are selected; direct system/developer, "
    "host-context and reasoning records are excluded. Tool text can still embed "
    "catalogs or other-session material; it gains no author authority or new source scope."
)
_CALLS = {"function_call": "arguments", "custom_tool_call": "input"}
_OUTPUTS = {"function_call_output", "custom_tool_call_output"}


def _activity(source: Any, path: Path) -> None:
    # Reuse native liveness probes. Copied sources do not acquire the live host's
    # task database merely because their parent is also named 'sessions'.
    roots = [parent for parent in path.parents if parent.name in {"sessions", "archived_sessions"}]
    writer = _probe_activity_lock(_codex_activity_lock_path(source, roots))
    task = _probe_codex_task_activity(_codex_task_state_db_path(source, roots), source.session_id)
    if writer != "inactive" or task != "inactive":
        raise ValueError("native_evidence_source_active" if "active" in {writer, task}
                         else "native_evidence_liveness_unknown")


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(item["text"] for item in value if isinstance(item, dict)
                         and item.get("type") in {"input_text", "output_text", "text"}
                         and isinstance(item.get("text"), str))
    return ""


def paired_tool_records(records: list[dict[str, Any]]) -> dict[str, tuple[dict, dict]]:
    """Use the same unambiguous, ordered records for discovery and admission."""
    groups: dict[str, list[dict]] = defaultdict(list)
    for row in records:
        groups[row["call_id"]].append(row)
    pairs = {}
    for call_id, rows in groups.items():
        if len(rows) != 2:
            continue
        call, result = rows
        if call["type"] not in _CALLS or result["type"] != call["type"] + "_output":
            continue
        if "native_item_type" in call or "native_item_type" in result:
            if (call.get("native_item_type") != "CommandExecution"
                    or result.get("native_item_type") != "CommandExecution"
                    or call["native_line"] != result["native_line"]):
                continue
        elif call["native_line"] >= result["native_line"]:
            continue
        pairs[call_id] = (call, result)
    return pairs


def _response_records(records: list[tuple[int, dict[str, Any]]], *, private_tags: bool) -> list[dict[str, Any]]:
    output = []
    names: dict[str, str] = {}
    for line, record in records:
        payload = record.get("payload")
        if record.get("type") != "response_item" or not isinstance(payload, dict):
            continue
        kind = payload.get("type")
        if kind not in {*_CALLS, *_OUTPUTS}:
            continue
        expected_role = "assistant" if kind in _CALLS else "tool"
        if any(value is not None and value != expected_role
               for value in (record.get("role"), payload.get("role"))):
            continue
        call_id = payload.get("call_id")
        if not isinstance(call_id, str) or not call_id:
            continue
        body = _text(payload.get(_CALLS.get(kind, "output")))
        if not body:
            continue
        if private_tags:
            body, _ = redact_private_text(body)
        if kind in _CALLS and isinstance(payload.get("name"), str):
            names[call_id] = payload["name"]
        output.append({
            "native_line": line, "type": kind, "call_id": call_id,
            **({"name": names[call_id]} if call_id in names else {}),
            **({"timestamp": record["timestamp"]} if isinstance(record.get("timestamp"), str) else {}),
            "text": body,
        })
    return output


def _command_execution(line: int, record: dict, session_id: str, private_tags: bool) -> tuple[dict, dict] | None:
    """A desktop completion has both sides on one real JSONL line."""
    payload = record.get("payload")
    if (record.get("type") != "event_msg" or not isinstance(payload, dict)
            or payload.get("type") != "item_completed" or payload.get("thread_id", session_id) != session_id):
        return None
    item = payload.get("item")
    if (not isinstance(item, dict) or item.get("type") != "CommandExecution"
            or any(row.get("role") not in (None, "tool") for row in (record, payload, item))
            or item.get("status") not in ("completed", "failed")):
        return None
    call_id, command = item.get("id"), item.get("command")
    body, exit_code = item.get("aggregated_output"), item.get("exit_code")
    if isinstance(command, list) and all(isinstance(arg, str) for arg in command):
        command = " ".join(command)
    if (not isinstance(call_id, str) or not call_id.strip() or len(call_id) > 180
            or not isinstance(command, str) or not command.strip()
            or not isinstance(body, str) or not body.strip()
            or exit_code is not None and type(exit_code) is not int):
        return None
    if private_tags:
        command, _ = redact_private_text(command)
        body, _ = redact_private_text(body)
    common = {
        "native_line": line, "native_item_type": "CommandExecution", "call_id": call_id,
        "name": "CommandExecution", "status": item["status"], "exit_code": exit_code,
        **({"timestamp": record["timestamp"]} if isinstance(record.get("timestamp"), str) else {}),
    }
    return ({**common, "type": "function_call", "text": command},
            {**common, "type": "function_call_output", "text": body})


def _tool_records(records: list[tuple[int, dict[str, Any]]], *, private_tags: bool) -> list[dict[str, Any]]:
    # The caller has already checked all remaining headers against the job.
    responses = _response_records(records, private_tags=private_tags)
    session_id = next((row["payload"]["id"] for _, row in records if row.get("type") == "session_meta"), None)
    if not session_id:
        return responses
    pairs = paired_tool_records(responses)
    by_line = {row["native_line"]: row for row in responses}
    wrappers: dict[str, str] = {}
    events: dict[str, tuple[dict, dict]] = {}
    output = []
    for line, record in records:
        if line in by_line:
            row = by_line[line]
            output.append(row)
            key = row["call_id"]
            if key in pairs and row.get("name") in ("exec", "exec_command", "shell", "shell_command"):
                if row["type"] in _CALLS:
                    wrappers[key] = pairs[key][1]["text"]
                else:
                    wrappers.pop(key, None)
            continue
        event = _command_execution(line, record, session_id, private_tags)
        if not event:
            continue
        call, result = event
        key = call["call_id"]
        if key in pairs:
            continue
        # Some hosts also return the command output inside an enclosing
        # tool response. Keep an event if that response omitted or cut it.
        body = result["text"]
        if wrappers and any(body == text or text.endswith("\n" + body) or "\n" + body + "\n" in text
                            or json.dumps(body, ensure_ascii=False) in text for text in wrappers.values()):
            continue
        if key in events:
            old_call, old_result = events[key]
            if (call["text"] == old_call["text"] and body == old_result["text"]
                    and call["status"] == old_call["status"] and call["exit_code"] == old_call["exit_code"]):
                continue
        events[key] = event
        output.extend(event)
    return output


def native_tool_evidence(
    backend: Any, job: SessionDistillJob, request: dict[str, Any] | None = None,
    *, trace_ids: set[str] | None = None, include_records: bool = False,
) -> dict[str, Any]:
    """Verify a native source and optionally return paired evidence or one page."""
    try:
        if job.client not in {"codex", "codex-archive"}:
            return {"status": "not_applicable", "reason_codes": ["native_tool_reader_codex_only"]}
        ledger = backend.transcript_store
        source = ledger.get_source(job.source_id)
        revision = ledger.get_revision(job.source_id, job.source_revision)
        if source is None or revision is None:
            raise ValueError("native_evidence_source_missing")
        if (source.source_revision != job.source_revision or revision.source_id != job.source_id
                or revision.source_revision != job.source_revision
                or any(value.project_name != job.project_name or value.session_id != job.session_id
                       or value.client != job.client
                       or normalized_root(value.project_root) != normalized_root(job.project_root)
                       for value in (source, revision))
                or source.raw_sha256 != revision.raw_sha256
                or revision.coverage != "complete" or source.coverage != "complete"
                or source.status != "synced"
                or revision.metadata.get("evidence_state") == "source_pruned"):
            raise ValueError("native_evidence_binding_changed")
        keys = ("native_source_uri", "native_input_sha256", "source_context_roots")
        if any(source.metadata.get(key) != revision.metadata.get(key) for key in keys):
            raise ValueError("native_evidence_binding_changed")
        captured = ledger.reconstruct_raw(job.source_id, source_revision=job.source_revision)
        if sha256(captured).hexdigest() != revision.raw_sha256 or len(captured) != revision.raw_size_bytes:
            raise ValueError("native_evidence_captured_revision_invalid")
        locator = revision.metadata.get("native_source_uri")
        digest = revision.metadata.get("native_input_sha256")
        if not isinstance(locator, str) or not isinstance(digest, str) or len(digest) != 64:
            raise ValueError("native_evidence_binding_unavailable")
        binding = {"source_id": job.source_id, "source_revision": job.source_revision, "native_sha256": digest}
        if request is not None and any(request.get(key) != value for key, value in binding.items()):
            raise ValueError("native_evidence_request_binding_mismatch")
        path = path_from_local_file_uri(locator)
        if not path.is_file() or _is_link_or_reparse(path) or any(_is_link_or_reparse(parent) for parent in path.parents):
            raise ValueError("native_evidence_source_unavailable")
        from harness_mem.commands import session_inventory

        roots = revision.metadata.get("source_context_roots") or []
        config = source_capture_policy(roots, config_loader=session_inventory.load_merged_config)
        if not decide_capture(config, client=job.client, session_id=job.session_id, source_uri=locator).admitted:
            raise ValueError("native_evidence_source_excluded")
        _activity(source, path)
        before = path.stat()
        raw = path.read_bytes()
        if sha256(raw).hexdigest() != digest:
            raise ValueError("native_evidence_source_changed")
        # Decode one line at a time. Desktop rollouts can contain hundreds of
        # MiB of non-ASCII output and embedded media.
        with BytesIO(decode_rollout_bytes(path, raw)) as stream:
            del raw
            records = [(index, json.loads(line.decode("utf-8-sig" if index == 1 else "utf-8")))
                       for index, line in enumerate(stream, 1) if line.strip()]
        if any(not isinstance(record, dict) for _, record in records):
            raise ValueError("native_evidence_invalid_source")
        native_rows = [record for _, record in records]
        try:
            start = source_metadata.codex_history_start(native_rows)
        except ValueError as exc:
            raise ValueError("native_evidence_session_mismatch") from exc
        actual_roots = structured_roots(native_rows, "codex")
        del native_rows
        if start:
            # Keep absolute line numbers in evidence references. A child can
            # inherit parent tool calls, including repeated call IDs.
            records = [records[0], *records[start:]]
        headers = [record.get("payload") for _, record in records if record.get("type") == "session_meta"]
        if not headers or any(not isinstance(header, dict) or header.get("id") != job.session_id for header in headers):
            raise ValueError("native_evidence_session_mismatch")
        if (not job.project_root or ownership_for(actual_roots, Path(job.project_root)) != "project"
                or {normalized_root(value) for value in actual_roots} != {normalized_root(value) for value in roots}):
            raise ValueError("native_evidence_project_unproved")
        # A copied active rollout has no live writer lock. Its native lifecycle
        # still must not be presented as completed evidence.
        lifecycle = [record["payload"].get("type") for _, record in records
                     if record.get("type") == "event_msg" and isinstance(record.get("payload"), dict)
                     and record["payload"].get("type") in {"task_started", "task_complete", "turn_aborted"}]
        if lifecycle and lifecycle[-1] == "task_started":
            raise ValueError("native_evidence_source_active")
        material = _tool_records(records, private_tags=config.capture_private_tags)
        query = str((request or {}).get("query") or "").strip()
        # Recheck native bytes, ownership/policy dependencies and liveness after
        # projection; a prior page/locator never grants cached source access.
        after = path.stat()
        current_config = source_capture_policy(roots, config_loader=session_inventory.load_merged_config)
        if (before.st_mtime_ns != after.st_mtime_ns or before.st_size != after.st_size
                or sha256(path.read_bytes()).hexdigest() != digest or current_config != config):
            raise ValueError("native_evidence_source_changed")
        _activity(source, path)
        current_source = ledger.get_source(job.source_id)
        current_revision = ledger.get_revision(job.source_id, job.source_revision)
        current_job = ledger.get_distill_job(job.id)
        if (current_source != source or current_revision != revision
                or current_job is None or any(getattr(current_job, key) != getattr(job, key)
                   for key in ("source_id", "source_revision", "project_name", "project_root", "client", "session_id", "source_cleanup_status"))):
            raise ValueError("native_evidence_binding_changed")
        common = {"status": "available", "source_kind": "codex_tool_records", **binding,
                  "record_count": len(material), "boundary": _BOUNDARY}
        if include_records or trace_ids is not None:
            return {**common, "records": [item for item in material
                                          if trace_ids is None or item["call_id"] in trace_ids]}
        if request is None:
            return common
        if request.get("view", "records") != "records":
            raise ValueError("native_evidence_invalid_view")
        selected = [row for row in material if query.casefold() in json.dumps(row, ensure_ascii=False).casefold()]
        text = "\n".join(json.dumps(record, ensure_ascii=False) for record in selected)
        offset, page_chars = request.get("offset", 0), request.get("page_chars", 16000)
        if type(offset) is not int or type(page_chars) is not int or not 0 <= offset <= len(text) or not 1 <= page_chars <= 200000:
            raise ValueError("native_evidence_invalid_page_range")
        end = min(len(text), offset + page_chars)
        return {**common, "status": "read", "view": "records", "query": query or None, "matching_records": len(selected),
                "offset": offset, "end": end, "total_chars": len(text), "content": text[offset:end],
                "content_sha256": sha256(text.encode("utf-8")).hexdigest(),
                "next_offset": end if end < len(text) else None,
                "complete": offset == 0 and end == len(text), "revision_verified": True}
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        reason = str(exc) if isinstance(exc, ValueError) and str(exc).startswith("native_evidence_") else "native_evidence_source_unreadable"
        return {"status": "unavailable", "reason_codes": [reason]}
