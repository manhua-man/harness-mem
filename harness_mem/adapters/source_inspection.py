"""Read-only native source discovery, ownership and conservative draft checks.

No backend is constructed here. Host exporters remain the owners of container
decoding; this module only joins their results into the inspection contract.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from harness_mem.adapters import AdapterRegistry
from harness_mem.adapters.codex_rollout import decode_rollout_bytes
from harness_mem.adapters.parser import list_session_files
from harness_mem.adapters.protocol import Issue, SessionRecord
from harness_mem.adapters.source_metadata import codex_history_start, structured_metadata_roots
from harness_mem.capture_policy import decide_capture, redact_private_bytes, redact_private_text
from harness_mem.config.merge import MergedConfig
from harness_mem.transcript_chunking import sha256_bytes, source_uri_from_path

HOSTS = ("claude-code", "codex", "cursor", "grok", "hermes", "opencode", "antigravity")


@dataclass
class InspectedSource:
    client: str
    session_id: str
    source_uri: str
    native_digest: str
    text: str
    ownership: str
    readability: str
    reason: str | None
    record: SessionRecord
    adapter: Any
    preview_stamps: list[tuple[Path, int, int]] | None = None
    captured_bytes: bytes | None = None
    native_input_bytes: bytes | None = None
    authored_user_texts: list[str] | None = None
    project_roots: list[str] | None = None
    capture_config: MergedConfig | None = None
    native_input_digest: str | None = None
    codex_session_origin: dict[str, str] | None = None
    archive_state: str | None = None
    cursor_cleanup_primary_sha256: str | None = None
    cursor_cleanup_search_sha256: str | None = None
    hermes_cleanup_sha256: str | None = None
    antigravity_cleanup_sha256: str | None = None
    observed_rendering: str | None = None
    # Explicit local final answers with no retained user turn. Review-only,
    # never part of the transcript, source ledger, or a user's statements.
    review_finals: tuple[str, ...] = ()

    @property
    def native_cleanup_file_kind(self) -> str | None:
        """Retain the adapter-proven type needed by the native cleanup planner."""
        kind = self.record.get("source_kind")
        if self.client == "hermes" and kind == "sqlite-session-export":
            return kind
        if self.source_uri != source_uri_from_path(Path(self.record["path"])):
            return None  # A logical session exported from a shared container.
        if self.client == "hermes" and kind == "json":
            return kind
        if self.client == "antigravity" and kind in {"brain-jsonl", "antigravity-cli-transcript", "antigravity-sqlite"}:
            return kind
        return None


def normalized_root(value: str | Path) -> str:
    path = Path(value).expanduser()
    if not str(value).strip() or not path.is_absolute():
        return ""
    return os.path.normcase(str(path.resolve(strict=False))).rstrip("\\/")


def metadata_project_root(roots: list[str]) -> str:
    """Return exactly one native local workspace, or no binding."""
    local: set[str] = set()
    for value in roots:
        if not value:
            continue
        if value.startswith(("\\\\", "//")):
            return ""
        if "://" in value:
            uri = urlsplit(value)
            if uri.scheme != "file" or uri.netloc not in {"", "localhost"}:
                return ""
            value = unquote(uri.path)
            if os.name == "nt" and len(value) > 2 and value[0] == "/" and value[2] == ":":
                value = value[1:]
        path = Path(value)
        if not path.is_absolute():
            return ""
        local.add(normalized_root(path))
    if len(local) != 1:
        return ""
    return next(iter(local))


def ownership_for(roots: list[str], project_root: Path) -> str:
    """Only structured local workspace metadata can establish ownership."""
    owner = metadata_project_root(roots)
    if not owner:
        return "unknown"
    target = normalized_root(project_root)
    return "project" if owner == target else "other"


def build_inspection_adapter(client: str, *, project_root: Path | None = None) -> Any:
    kwargs: dict[str, Any] = {}
    if client != "claude-code":
        kwargs["project_root"] = project_root
    if client in {"codex", "hermes"}:
        kwargs["scope"] = "all" if project_root is None else "project"
    return AdapterRegistry.build(client, None, **kwargs)


def list_native_records(adapter: Any, client: str, issues: list[Issue]) -> list[SessionRecord]:
    metadata_reader = getattr(adapter, "list_session_metadata", None)
    if callable(metadata_reader):
        return metadata_reader(min_size_kb=0, limit=None, issues=issues)
    if client == "claude-code":
        return list_session_files(
            adapter.sessions_dir, pattern="*/*.jsonl", min_size_kb=0, issues=issues,
        )
    return adapter.list_sessions(min_size_kb=0, limit=None, issues=issues)


def _records(text: str, client: str) -> tuple[list[dict[str, Any]], str | None]:
    if not text.strip():
        return [], None
    try:
        if client == "hermes" and text.lstrip().startswith("{"):
            try:
                document = json.loads(text)
            except ValueError:
                document = None
            if isinstance(document, dict) and isinstance(document.get("messages"), list):
                return [document], None
        # JSONL records use LF (or CRLF), not Unicode line separators that can
        # legally occur inside a JSON string, including host tool output.
        values = [json.loads(line) for line in text.split("\n") if line.strip()]
    except (ValueError, TypeError):
        return [], "parse_failed"
    if any(not isinstance(value, dict) for value in values):
        return [], "unknown_format"
    return values, None


def _has_content(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict):
        return any(_has_content(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_content(item) for item in value)
    return value is not None and value is not False


def classify_records(records: list[dict[str, Any]], client: str) -> str:
    """Empty requires a recognized format with no interaction, never a size test."""
    if not records:
        return "empty_source"
    recognized = False
    interaction = False
    unknown = False
    if client == "codex" and any(row.get("type") == "retained_context" for row in records):
        from harness_mem.adapters.parser import codex_verified_answers
        try:
            interaction = bool(codex_verified_answers(records))
        except ValueError:
            return "unknown_format"
    for record in records:
        kind = str(record.get("type") or "")
        role = record.get("role")
        if client == "hermes" and isinstance(record.get("messages"), list):
            recognized = True
            interaction |= bool(record["messages"])
        elif record.get("format") in {
            "harness-mem-hermes-state-db-v1", "harness-mem-opencode-session-v1",
            "harness-mem-antigravity-history-v1", "harness-mem-antigravity-sqlite-v1",
        }:
            recognized = True
        elif record.get("table") in {"session", "sessions"} and isinstance(record.get("row"), dict):
            recognized = True
        elif record.get("table") in {"message", "messages", "part"} and isinstance(record.get("row"), dict):
            recognized = True
            interaction = True
        elif "history_record" in record or "transcript_record" in record:
            recognized = True
            interaction |= _has_content(record.get("history_record") or record.get("transcript_record"))
        elif client == "claude-code" and kind in {
            "queue-operation", "attachment", "atis-latch", "last-prompt", "cost-state",
        }:
            # Claude interleaves these host records with authored turns. A
            # queued or repeated prompt alone is not a conversation.
            recognized = True
        elif client == "codex" and kind in {
            "session_meta", "turn_context", "world_state", "compacted", "retained_context",
            "inter_agent_communication_metadata", "token_usage_record",
        }:
            recognized = True
        elif client == "codex" and kind in {"response_item", "event_msg"}:
            recognized = True
            payload = record.get("payload")
            if isinstance(payload, dict) and payload.get("type") in {
                "task_started", "task_complete", "token_count", "turn_aborted",
            }:
                continue
            interaction |= _has_content(payload)
        elif role in {"user", "assistant", "tool", "system"} or kind in {"user", "assistant"}:
            recognized = True
            message = record.get("message", record.get("content"))
            if isinstance(message, dict):
                message = message.get("content", message)
            interaction |= _has_content(message) or _has_content(record.get("tool_calls"))
        elif kind in {"turn_ended", "session_start", "session_end"}:
            recognized = True
        elif client == "antigravity" and kind in {"USER_INPUT", "PLANNER_RESPONSE", "AI_RESPONSE", "TOOL_CALL", "TOOL_RESULT"}:
            recognized = True
            interaction |= any(_has_content(record.get(key)) for key in ("content", "text", "message", "tool_calls"))
        elif client == "antigravity" and kind == "GENERIC":
            # Native CLI tool-result envelopes coexist with USER_INPUT and
            # PLANNER_RESPONSE. They do not make the format unknown, but alone
            # do not establish a user/assistant conversation either.
            recognized = True
        else:
            unknown = True
    if unknown:
        return "unknown_format"
    if interaction:
        return "readable"
    return "empty_draft" if recognized else "unknown_format"


def structured_roots(records: list[dict[str, Any]], client: str) -> list[str]:
    roots: list[str] = []
    if client == "codex":
        start = codex_history_start(records)
        if start:
            records = [records[0], *records[start:]]
    for record in records:
        metadata = record
        if client == "codex":
            if record.get("type") not in {"session_meta", "turn_context"}:
                continue
            metadata = record.get("payload") or {}
        if not isinstance(metadata, dict):
            continue
        # Do not inspect message content, tool arguments or textual path mentions.
        if client == "hermes":
            from harness_mem.adapters.hermes.adapter import hermes_workspace_roots
            roots.extend(hermes_workspace_roots(metadata))
        else:
            roots.extend(structured_metadata_roots(metadata))
    return roots


def read_native_source(adapter: Any, client: str, record: SessionRecord, *, project_root: Path | None = None) -> dict[str, Any]:
    """Reuse native exporters, never read a whole shared DB as one session."""
    path = Path(record["path"])
    session_id = record["session_id"]
    uri = source_uri_from_path(path)
    if client == "antigravity" and callable(getattr(adapter, "read_session_source", None)):
        return adapter.read_session_source(path, session_id, workspace_scoped=project_root is not None)
    if client == "cursor" and callable(getattr(adapter, "read_session_source", None)):
        return adapter.read_session_source(path, session_id)
    if client == "codex":
        from harness_mem.adapters.parser import parse_codex_archive_jsonl_session, render_codex_conversation
        raw = path.read_bytes()
        native_text = decode_rollout_bytes(path, raw).decode("utf-8-sig", errors="strict")
        records, error = _records(native_text, client)
        roots = structured_roots(records, client)
        readability = error or classify_records(records, client)
        issues = []
        metadata, turns = parse_codex_archive_jsonl_session(path, records=records, issues=issues)
        if issues:
            raise ValueError(issues[0]["code"])
        if metadata.get("native_session_id") not in (None, session_id):
            raise ValueError("Codex header does not match the selected session")
        text = render_codex_conversation(turns)
        finals = []
        if not text.strip() and not error and readability == "readable":
            from harness_mem.adapters.codex_messages import extract_archived_text
            for row in records[codex_history_start(records):]:
                payload = row.get("payload")
                if (row.get("type") == "response_item" and isinstance(payload, dict)
                        and payload.get("type") == "message" and payload.get("role") == "assistant"
                        and payload.get("phase") == "final_answer"):
                    answer = extract_archived_text(payload.get("content"))
                    if answer:
                        finals.append(answer)
        # Match the existing permitted conversation capture, not host-private
        # system/context records or hidden reasoning from the rollout file.
        # Original input is separate from capture for snapshot author binding.
        return {"raw_bytes": text.encode("utf-8"), "source_text": text,
                "source_uri": uri, "project_roots": roots,
                  "native_input_digest": sha256_bytes(raw), "review_finals": finals,
                "codex_session_origin": metadata["codex_session_origin"],
                "authored_user_texts": [turn["user"] for turn in turns if turn["user"].strip()],
                "readability": readability,
                "inspection_error": error or ("unknown_format" if readability == "unknown_format" else None)}
    if client == "hermes" and adapter._is_state_db(path):
        if callable(getattr(adapter, "read_session_source", None)):
            return adapter.read_session_source(path, session_id)
        from harness_mem.adapters.hermes.adapter import _export_state_db_session
        exported = _export_state_db_session(path, session_id)
        from harness_mem.adapters.hermes.adapter import hermes_workspace_roots
        return {**exported, "source_uri": f"{uri}#session={quote(session_id, safe='')}",
                "project_roots": hermes_workspace_roots(exported["session"])}
    if client == "opencode":
        return adapter.read_session_source(path, session_id)
    if client == "antigravity" and adapter._is_history_file(path):
        from harness_mem.adapters.antigravity.adapter import _history_export_for_session
        exported = _history_export_for_session(path, session_id, cli_root=adapter.cli_root)
        return {**exported, "source_uri": f"{uri}#conversation={quote(session_id, safe='')}", "project_roots": structured_roots(exported["records"], client)}
    raw = path.read_bytes()
    return {"raw_bytes": raw, "source_text": raw.decode("utf-8-sig", errors="strict"), "source_uri": uri, "project_roots": []}


def inspect_native_source(
    adapter: Any, client: str, record: SessionRecord, *, project_root: Path | None, config: MergedConfig,
) -> InspectedSource:
    """Inspect a selected source; None omits only the project ownership check."""
    uri = source_uri_from_path(Path(record["path"]))
    session_id = record["session_id"]
    admitted = decide_capture(config, client=client, session_id=session_id, source_uri=uri)
    if not admitted.admitted:
        return InspectedSource(client, session_id, uri, "", "", "unknown", "excluded", admitted.reason, record, adapter)
    exported = read_native_source(adapter, client, record, project_root=project_root)
    uri = exported.get("source_uri", uri)
    admitted = decide_capture(config, client=client, session_id=session_id, source_uri=uri)
    if not admitted.admitted:
        return InspectedSource(client, session_id, uri, "", "", "unknown", "excluded", admitted.reason, record, adapter)
    text = exported["source_text"]
    records: list[dict[str, Any]]
    error: str | None
    if client == "codex":
        # Classification and ownership already used the complete native JSONL.
        # The permitted prose is deliberately not a JSON source, and must not
        # be parsed again or carry host-private records into inspection output.
        records, error = [], exported.get("inspection_error")
    else:
        records, error = _records(text, client)
    # Antigravity owns full history/attachment membership validation, including
    # corroboration of a child cwd against the native workspace binding.
    roots = list(exported.get("project_roots") or [])
    if client != "antigravity":
        roots += structured_roots(records, client)
    if record.get("cwd"):
        roots.append(str(record["cwd"]))
    # Grok's URL-encoded full workspace bucket is a native identity, not a name.
    if client == "grok":
        bucket = Path(record["path"]).parent.parent.name
        decoded = unquote(bucket)
        if Path(decoded).is_absolute():
            roots = [decoded]
            for record_value in records:
                roots.extend(structured_metadata_roots(record_value, workspace_root=decoded))
    ownership = "source" if project_root is None else ownership_for(roots, project_root)
    status = exported.get("readability") or error or classify_records(records, client)
    # The native trajectory uses proprietary BLOBs. Persist the typed semantic
    # records and native digest, never an opaque copy that bypasses redaction.
    antigravity_sqlite = client == "antigravity" and record.get("source_kind") == "antigravity-sqlite"
    projected = exported.get("capture_bytes")
    if projected is None and antigravity_sqlite:
        projected = text.encode("utf-8")
    capture_input = projected if projected is not None else exported["raw_bytes"]
    if projected is not None:
        text = projected.decode("utf-8")
    if config.capture_private_tags:
        text, _ = redact_private_text(text)
        if client == "codex":
            # The Codex exporter returns only UTF-8 permitted conversation.
            # Literal mentions of encoded fields are not actual containers.
            captured_bytes = text.encode("utf-8")
        else:
            captured_bytes, _ = redact_private_bytes(capture_input)
            if projected is not None:
                text = captured_bytes.decode("utf-8")
    else:
        captured_bytes = capture_input
    # Filtered host context and assistant-only turns have no permitted dialogue.
    # Preserve unknown-format errors; only skip a fully parsed empty capture.
    finals = ()
    if client == "codex" and status == "readable" and not text.strip():
        status = "empty_draft"
        # Keep these as non-authoritative review material only. Do not
        # interpret a host prompt or a tool trace as the missing request.
        if not error and exported.get("review_finals"):
            answers = exported["review_finals"]
            if not any("<private" in a.lower() or "</private" in a.lower() for a in answers):
                finals = tuple(answers)
    readable = status == "readable"
    return InspectedSource(
        client, session_id, uri, sha256_bytes(captured_bytes), text, ownership,
        status, error, record, adapter,
        captured_bytes=captured_bytes if readable else None,
        native_input_bytes=exported["raw_bytes"] if readable and client != "codex" and projected is None else None,
        authored_user_texts=exported.get("authored_user_texts") if readable else None,
        project_roots=roots,
        capture_config=config,
        native_input_digest=exported.get("native_input_digest") if readable or finals else None,
        review_finals=finals,
        codex_session_origin=exported.get("codex_session_origin") if client == "codex" else None,
        archive_state=exported.get("archive_state") if client in {"cursor", "hermes", "opencode"} else None,
        cursor_cleanup_primary_sha256=exported.get("cursor_cleanup_primary_sha256") if client == "cursor" else None,
        cursor_cleanup_search_sha256=exported.get("cursor_cleanup_search_sha256") if client == "cursor" else None,
        hermes_cleanup_sha256=exported.get("hermes_cleanup_sha256") if client == "hermes" else None,
        antigravity_cleanup_sha256=exported.get("antigravity_cleanup_sha256") if antigravity_sqlite else None,
        observed_rendering=exported.get("observed_rendering") if antigravity_sqlite else None,
    )
