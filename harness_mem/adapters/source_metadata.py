"""Small native metadata readers shared by host discovery adapters.

Discovery never renders a conversation or certifies its complete revision.
The byte budget applies only to finding structured header metadata; it must
never be used to truncate a selected source's later complete read.
"""

from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
import json
import os
from pathlib import Path
from typing import Any, cast
from collections.abc import Iterable, Mapping, Sequence
from urllib.parse import unquote, urlsplit
from uuid import UUID

from harness_mem.adapters.codex_messages import delegated_request, extract_archived_text, sanitize_archived_user_text
from harness_mem.adapters.codex_rollout import is_compressed_rollout, read_rollout_bytes
from harness_mem.adapters.protocol import SessionRecord


ROOT_FIELDS = ("cwd", "project_root", "workspace_root", "workspace")
HEADER_BYTES = 65536
MAX_CODEX_HEADER_BYTES = 8 * 1024 * 1024


def _codex_header_origin(payload: Mapping[str, Any]) -> dict[str, str]:
    source = payload.get("source")
    subagent = source.get("subagent") if isinstance(source, dict) else None
    spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
    parent = spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
    declared = payload.get("parent_thread_id")
    if source == "subagent" or isinstance(source, dict) and "subagent" in source:
        if parent is not None and declared is not None and parent != declared:
            return {"kind": "declared_unknown"}
        parent = parent if parent is not None else declared
        if parent is None:
            return {"kind": "delegated"}
        if isinstance(parent, str) and parent.strip() and parent != payload.get("id"):
            return {"kind": "delegated", "parent_thread_id": parent}
        return {"kind": "declared_unknown"}
    if declared is not None or payload.get("thread_source") == "subagent":
        return {"kind": "declared_unknown"}
    if "source" not in payload:
        return {"kind": "legacy_missing"}
    if isinstance(source, str) and source in {"cli", "vscode", "exec"}:
        return {"kind": "primary"}
    return {"kind": "declared_unknown"}


def _turn_time(value: Any) -> int | None:
    """Native UUIDv7 creation time in milliseconds, never a lexical ID comparison."""
    if not isinstance(value, str):
        return None
    try:
        uid = UUID(value)
    except ValueError:
        return None
    return uid.int >> 80 if uid.version == 7 else None


def _event(row: Mapping[str, Any], kind: str) -> bool:
    payload = row.get("payload")
    return row.get("type") == "event_msg" and isinstance(payload, dict) and payload.get("type") == kind


def _child_turn(records, start, header, *, directed=False):
    """Corroborate the first task with native context, incoming work and completion."""
    if start >= len(records) or not _event(records[start], "task_started"):
        return False
    turn = records[start]["payload"].get("turn_id")
    if not isinstance(turn, str) or not turn:
        return False
    context = incoming = completed = False
    for i in range(start + 1, len(records)):
        row = records[i]
        if _event(row, "task_started"):
            break
        payload = row.get("payload")
        if not isinstance(payload, dict):
            continue
        if not incoming and (_event(row, "user_message") or _event(row, "agent_message")
                             or row.get("type") == "retained_context"):
            return False
        if row.get("type") == "turn_context":
            if payload.get("turn_id") != turn:
                return False
            context = True
        elif _event(row, "item_completed"):
            if payload.get("thread_id") != header["id"] or payload.get("turn_id") != turn:
                return False
            item = payload.get("item")
            if not isinstance(item, dict):
                return False
            completed = True
            if not incoming and item.get("type") != "UserMessage":
                return False
            if not incoming:
                previous = records[i - 1]
                message = previous.get("payload")
                if (directed or not context or previous.get("type") != "response_item"
                        or not isinstance(message, dict) or message.get("role") != "user"
                        or message.get("type") != "message"):
                    return False
                text = extract_archived_text(item.get("content"))
                if not text or text != extract_archived_text(message.get("content")):
                    return False
                incoming = True
        elif row.get("type") == "response_item" and not incoming:
            if payload.get("role") == "user" and sanitize_archived_user_text(
                    extract_archived_text(payload.get("content"))):
                # Setup messages may precede context. Real input must have a paired native item.
                if not context or i + 1 >= len(records) or not _event(records[i + 1], "item_completed"):
                    return False
                item = records[i + 1]["payload"].get("item")
                if not isinstance(item, dict) or item.get("type") != "UserMessage":
                    return False
            if payload.get("role") == "assistant":
                return False
            if payload.get("type") == "agent_message":
                request = delegated_request(payload, header.get("agent_path"))
                if not context or request.partition("\n")[0].strip() != "Message Type: NEW_TASK":
                    return False
                incoming = True
    return incoming and completed


def _legacy_history_start(records, header, parent):
    """Old single-header exports stored the end ordinal instead of a usable cut.

    The host can relabel inherited completion events with the child's ID.
    Do not trust that ID alone or scan forward past a conflicting local task.
    """
    child = header["id"]
    created = _turn_time(child)
    if created is None or any(type(row.get("ordinal")) is not int or row["ordinal"] != i
                              for i, row in enumerate(records)):
        return None
    fork = header.get("forked_from_id")
    directed = fork == parent and header.get("session_id") == parent
    if header.get("session_id") not in (child, parent):
        return None
    earlier = False
    for index, row in enumerate(records):
        if not _event(row, "task_started"):
            continue
        when = _turn_time(row["payload"].get("turn_id"))
        if when is None or when < created:
            # Pre-UUID compacted turns are distinguishable only with a
            # subsequent NEW_TASK addressed to the child, never by user role.
            if not fork or (when is None and not directed):
                return None
            earlier = True
            continue
        if (not fork and index != 1) or (fork and not earlier):
            return None
        if _child_turn(records, index, header, directed=directed):
            return index
        return None
    return None


def codex_history_start(records: Sequence[Mapping[str, Any]]) -> int:
    """Return the first locally authored record, or zero for a plain rollout.

    Desktop can prefix a delegated thread with an entire parent rollout. The
    child's own header is still record zero. Older layouts require independent
    task evidence if the parent header or the settings marker is incomplete.
    """
    headers = [(i, record.get("payload")) for i, record in enumerate(records)
               if record.get("type") == "session_meta"]
    if not headers:
        return 0
    first, header = headers[0]
    if not isinstance(header, dict):
        raise ValueError("invalid_codex_header")
    start = header.get("subagent_history_start_ordinal")
    if start is None:
        if any(not isinstance(value, dict) or value.get("id") != header.get("id")
               for _, value in headers[1:]):
            raise ValueError("codex_unverified_inherited_history")
        return 0
    child = header.get("id")
    parent = _codex_header_origin(header).get("parent_thread_id")
    if (first != 0 or not isinstance(child, str) or not child.strip() or not parent
            or header.get("forked_from_id", parent) != parent
            or type(start) is not int or not 1 < start <= len(records)):
        raise ValueError("codex_unverified_inherited_history")
    if start == len(records):
        boundary = _legacy_history_start(records, header, parent) if len(headers) == 1 else None
        if boundary is None:
            raise ValueError("codex_unverified_inherited_history")
        return boundary
    parent_header = (len(headers) == 2 and headers[1][0] == 1
                     and isinstance(headers[1][1], dict) and headers[1][1].get("id") == parent)
    event = records[start]
    if not _event(event, "thread_settings_applied"):
        raise ValueError("codex_unverified_inherited_history")
    marker = event["payload"]
    if parent_header and marker.get("thread_id") == child:
        return start
    if ((parent_header and "thread_id" not in marker)
            or (len(headers) == 1 and header.get("forked_from_id") == parent
                and marker.get("thread_id") == child)):
        if _child_turn(records, start + 1, header):
            return start
    raise ValueError("codex_unverified_inherited_history")


def codex_session_origin(records: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Classify only native session headers, never user prose or task labels.

    Missing declarations preserve the pre-existing legacy author contract.
    An explicit unrecognized declaration cannot claim that legacy exemption.
    """
    rows = records if isinstance(records, Sequence) else list(records)
    headers = [r.get("payload") for r in rows if r.get("type") == "session_meta"]
    if len(headers) > 1:
        try:
            if codex_history_start(rows):
                headers = headers[:1]
        except ValueError:
            return {"kind": "declared_unknown"}
    if any(not isinstance(header, dict) for header in headers):
        return {"kind": "declared_unknown"}
    origins = [_codex_header_origin(header) for header in headers if isinstance(header, dict)]
    if not origins:
        return {"kind": "legacy_missing"}
    if any(origin != origins[0] for origin in origins[1:]):
        return {"kind": "declared_unknown"}
    return origins[0]


def codex_origin_allows_user_statements(origin: Any) -> bool:
    """A native user role in delegated/unknown work is no human policy proof."""
    return origin is None or isinstance(origin, dict) and origin.get("kind") in {
        "primary", "legacy_missing",
    }


def _local_metadata_path(value: str) -> Path | None:
    if "://" in value:
        uri = urlsplit(value)
        if uri.scheme != "file" or uri.netloc not in {"", "localhost"}:
            return None
        value = unquote(uri.path)
        if os.name == "nt" and len(value) > 2 and value[0] == "/" and value[2] == ":":
            value = value[1:]
    path = Path(value)
    return path.resolve(strict=False) if path.is_absolute() else None


def structured_metadata_roots(value: dict[str, Any], *, workspace_root: str | None = None) -> list[str]:
    """Read only native metadata fields, never message text or tool arguments."""
    explicit = list(dict.fromkeys(
        item for key in ROOT_FIELDS[1:]
        if isinstance((item := value.get(key)), str) and item.strip()
    ))
    if workspace_root:
        explicit.append(workspace_root)
    explicit = list(dict.fromkeys(explicit))
    cwd = value.get("cwd")
    if not isinstance(cwd, str) or not cwd.strip():
        return explicit
    # A native workspace/Git-root binding is stronger than its working directory.
    # Only corroborated child cwd is folded; different explicit roots conflict.
    paths = [_local_metadata_path(root) for root in explicit]
    candidate = _local_metadata_path(cwd)
    if explicit and candidate is not None and all(path is not None for path in paths):
        identities = {os.path.normcase(str(path)) for path in paths}
        if len(identities) == 1:
            owner = next(iter(identities))
            current = os.path.normcase(str(candidate))
            if current == owner or current.startswith(owner.rstrip("\\/") + os.sep):
                return explicit
    return list(dict.fromkeys([*explicit, cwd]))


def read_jsonl_metadata(
    path: Path, *, client: str, byte_budget: int = HEADER_BYTES, workspace_root: str | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Read complete header records within a bounded prefix, not the whole file."""
    stat = path.stat()
    roots, header = _read_jsonl_metadata(path.resolve(), client, byte_budget, stat.st_mtime_ns, stat.st_size, workspace_root)
    return list(roots), dict(header)


def _codex_prefix(path: Path, budget: int, size: int) -> tuple[bytes, bool]:
    """Use decompressed lengths to detect truncation and extend only a long first header."""
    compressed = is_compressed_rollout(path)
    ceiling = MAX_CODEX_HEADER_BYTES if budget == HEADER_BYTES else budget
    while True:
        data = read_rollout_bytes(path, limit=budget + int(compressed))
        truncated = (len(data) if compressed else size) > budget
        prefix = data[:budget]
        # Do not widen discovery for arbitrary oversized data or an anonymous
        # record. These hints only buy a full-header read, never an identity.
        if (not truncated or budget >= ceiling or b"\n" in prefix or b"\r" in prefix
                or b'"session_meta"' not in prefix or b'"id"' not in prefix):
            return prefix, truncated
        budget = min(ceiling, budget * 2)


@lru_cache(maxsize=4096)
def _read_jsonl_metadata(
    path: Path, client: str, byte_budget: int, mtime_ns: int, size_bytes: int, workspace_root: str | None,
) -> tuple[tuple[str, ...], dict[str, Any]]:
    # Cache structured metadata only, not conversation text or raw prefixes.
    # Full admission still reads the complete selected native source independently.
    roots: list[str] = []
    header: dict[str, Any] = {}
    codex_headers: list[dict[str, Any]] = []
    if client == "codex":
        prefix, truncated = _codex_prefix(path, byte_budget, size_bytes)
    else:
        with path.open("rb") as stream:
            prefix = stream.read(byte_budget)
        truncated = size_bytes > len(prefix)
    # An incomplete final line is not a JSON record and cannot establish roots.
    lines = prefix.splitlines()
    if prefix and not prefix.endswith((b"\n", b"\r")) and truncated:
        lines = lines[:-1]
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line.decode("utf-8-sig", errors="strict"))
        except (UnicodeError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        metadata = record
        if client == "codex":
            if record.get("type") not in {"session_meta", "turn_context"}:
                continue
            payload = record.get("payload")
            if not isinstance(payload, dict):
                continue
            metadata = payload
            if record.get("type") == "session_meta":
                codex_headers.append(record)
        if not header:
            header = {key: metadata[key] for key in (*ROOT_FIELDS, "id", "session_id", "timestamp")
                      if key in metadata and isinstance(metadata[key], (str, int, float))}
        roots.extend(structured_metadata_roots(metadata, workspace_root=workspace_root))
        if client == "codex" and record.get("type") == "session_meta" and (
            metadata.get("subagent_history_start_ordinal") is not None
        ):
            # The bounded prefix can stop inside a parent's copied history.
            # Full inspection independently verifies the cut and local roots.
            break
    if client == "codex":
        # A turn id cannot establish the identity of the archived thread.
        native_id = codex_headers[0]["payload"].get("id") if codex_headers else None
        header.pop("id", None)
        if isinstance(native_id, str) and native_id.strip():
            header["id"] = native_id
        header["codex_session_origin"] = codex_session_origin(codex_headers)
    return tuple(dict.fromkeys(roots)), header


def metadata_record(
    path: Path, session_id: str, *, project_roots: list[str],
    source_kind: str = "native", **extra: Any,
) -> SessionRecord:
    """Native metadata only: no digest, line count or semantic readability claim."""
    stat = path.stat()
    roots = list(dict.fromkeys(project_roots))
    return cast(SessionRecord, {
        **extra,
        "path": path,
        "session_id": session_id,
        "name": path.name,
        "size_kb": stat.st_size / 1024,
        "size_bytes": stat.st_size,
        "mtime": datetime.fromtimestamp(stat.st_mtime, timezone.utc),
        "mtime_ns": stat.st_mtime_ns,
        "source_kind": source_kind,
        "project_roots": roots,
        "metadata_status": "available" if roots else "unknown",
        **({"cwd": roots[0]} if len(roots) == 1 else {}),
    })
