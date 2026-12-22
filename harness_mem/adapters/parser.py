"""Shared session parsing utilities for Claude Code and Codex .jsonl formats.

This is the **single source of truth** for session file parsing.
Derived from the original implementations in:
  - :mod:`harness_mem.adapters.claude_code.adapter`
  - :mod:`harness_mem.adapters.codex.adapter`

Usage::

    from harness_mem.adapters.parser import parse_claude_jsonl_session, list_session_files
    turns = parse_claude_jsonl_session(Path("session.jsonl"), on_error="silent")
    for turn in turns:
        print(turn["user"], turn["assistant"])
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from harness_mem.adapters.codex_rollout import read_rollout_bytes, rollout_stem
from harness_mem.adapters.protocol import SessionRecord
from harness_mem.adapters.source_metadata import codex_history_start, codex_session_origin
from harness_mem.rust_core import scan_jsonl

# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------

Turn = dict[str, Any]
"""A single conversational turn: ``{"user": str, "assistant": list[str], "tools": list[dict]}``."""

Issue = dict[str, str]
"""Diagnostic issue: ``{"level": str, "code": str, "message": str, "path"?: str, "session_id"?: str}``."""

# ---------------------------------------------------------------------------
# Claude Code .jsonl parser
# ---------------------------------------------------------------------------

def extract_claude_session_cwd(session_path: Path, *, max_lines: int = 50) -> Path | None:
    """Return the first usable ``cwd`` recorded in a Claude Code session.

    Claude stores project identity under ``~/.claude/projects`` using a
    normalized name, but individual session records usually preserve the real
    working directory.  Runtime commands use that cwd to build a project profile
    from source files instead of scanning the Claude session cache.
    """
    try:
        content = session_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None

    for index, line in enumerate(content.splitlines()):
        if index >= max_lines:
            break
        if not line.strip():
            continue
        try:
            record = json.loads(line.strip())
        except json.JSONDecodeError:
            continue
        cwd = record.get("cwd")
        if isinstance(cwd, str) and cwd.strip():
            return Path(cwd).expanduser()

    return None


def parse_claude_jsonl_session(
    session_path: Path,
    *,
    on_error: str = "silent",
    content: str | None = None,
) -> list[Turn]:
    """Parse a Claude Code ``.jsonl`` session file into a list of turns.

    Parameters
    ----------
    session_path:
        Path to the ``.jsonl`` file.
    on_error:
        How to handle top-level parse errors:

        - ``"silent"`` — suppress the exception, return whatever was parsed
        - ``"warn"`` — print a warning to stderr
        - ``"raise"`` — let the exception propagate

    Returns
    -------
    list[Turn]
        Each turn is a dict with keys ``user``, ``assistant``, ``tools``.
        Returns an empty list when the file is empty or unparseable
        (unless ``on_error="raise"``).
    """
    turns: list[Turn] = []
    current_turn: Turn | None = None

    try:
        if content is None:
            content = session_path.read_text(encoding="utf-8-sig", errors="replace")
        for record in scan_jsonl(content).records:
            record_type = record.get("type")

            if record_type == "user":
                message_content = record.get("message", {}).get("content", "")
                if isinstance(message_content, str) and message_content:
                    current_turn = {
                        "user": message_content,
                        "assistant": [],
                        "tools": [],
                    }
                    turns.append(current_turn)

            elif record_type == "assistant" and current_turn:
                message = record.get("message", {})
                content_items = message.get("content", [])

                if isinstance(content_items, list):
                    for item in content_items:
                        if not isinstance(item, dict):
                            continue
                        if item.get("type") == "text":
                            text = item.get("text", "")
                            if text:
                                current_turn["assistant"].append(text)

                        elif item.get("type") == "tool_use":
                            tool_name = item.get("name", "")
                            tool_input = item.get("input", {})
                            if tool_name:
                                current_turn["tools"].append({
                                    "name": tool_name,
                                    "input": str(tool_input),
                                })
    except Exception as exc:
        if on_error == "raise":
            raise
        elif on_error == "warn":
            import sys
            print(f"Warning: Error parsing session {session_path}: {exc}", file=sys.stderr)

    return turns


def render_claude_conversation(turns: list[Turn], session_id: str) -> str:
    """Render the same Claude turns for capture and immutable evidence replay."""
    lines = [f"# Session: {session_id}"]
    for index, turn in enumerate(turns, 1):
        lines.append(f"\n## Turn {index}")
        if turn.get("user"):
            lines.append(f"\nUser: {turn['user']}")
        for response in turn.get("assistant") or []:
            lines.append(f"\nAssistant: {response}")
        if turn.get("tools"):
            lines.append(f"\nTools: {', '.join(tool['name'] for tool in turn['tools'])}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Cursor .jsonl parser
# ---------------------------------------------------------------------------

def parse_cursor_jsonl_session(
    session_path: Path,
    *,
    issues: list[Issue] | None = None,
) -> list[Turn]:
    """Parse a Cursor agent transcript ``.jsonl`` session into turns.

    Cursor agent transcripts use role-based records with ``message.content``
    blocks similar to Claude assistant messages. Transcript files can also
    include non-conversation lifecycle records such as ``turn_ended``; those
    are ignored for memory ingestion.
    """
    issues = issues if issues is not None else []
    turns: list[Turn] = []
    current_turn: Turn | None = None

    try:
        content = session_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        raise ValueError(
            f"unable to read file ({type(exc).__name__}: {exc})"
        ) from exc

    scan_result = scan_jsonl(content)
    malformed_lines = len(scan_result.errors)
    valid_records = len(scan_result.records)
    nonempty_lines = valid_records + malformed_lines

    for record in scan_result.records:
        role = record.get("role")
        message = record.get("message", {})
        content_items = message.get("content", []) if isinstance(message, dict) else []

        if role == "user":
            user_text = _render_cursor_content_items(content_items)
            if user_text:
                current_turn = {
                    "user": user_text,
                    "assistant": [],
                    "tools": [],
                }
                turns.append(current_turn)
            continue

        if role == "assistant":
            if current_turn is None:
                current_turn = {"user": "", "assistant": [], "tools": []}
                turns.append(current_turn)
            if isinstance(content_items, list):
                for item in content_items:
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") == "text":
                        text = str(item.get("text") or "").strip()
                        if text:
                            current_turn["assistant"].append(text)
                    elif item.get("type") == "tool_use":
                        tool_name = str(item.get("name") or "")
                        tool_input = item.get("input", {})
                        if tool_name:
                            current_turn["tools"].append({
                                "name": tool_name,
                                "input": str(tool_input),
                            })
            continue

    if valid_records == 0 and nonempty_lines > 0:
        raise ValueError(
            f"no valid JSON records found; skipped {malformed_lines} malformed line(s)"
        )

    if malformed_lines > 0:
        _append_issue(
            issues,
            level="warning",
            code="session_malformed_lines_skipped",
            message=(
                f"Cursor session {session_path} skipped "
                f"{malformed_lines} malformed JSON line(s)"
            ),
            path=session_path,
        )

    if valid_records > 0 and not turns:
        _append_issue(
            issues,
            level="warning",
            code="session_empty_after_parse",
            message=(
                f"Cursor session {session_path} contained valid JSON records, "
                "but no transcript content was extracted"
            ),
            path=session_path,
        )

    return turns


def _render_cursor_content_items(content_items: Any) -> str:
    if not isinstance(content_items, list):
        return ""
    parts: list[str] = []
    for item in content_items:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "text":
            text = str(item.get("text") or "").strip()
            if text:
                parts.append(text)
    return "\n".join(parts).strip()


# ---------------------------------------------------------------------------
# Grok .jsonl parser
# ---------------------------------------------------------------------------

def parse_grok_jsonl_session(
    session_path: Path,
    *,
    issues: list[Issue] | None = None,
) -> list[Turn]:
    """Parse a Grok CLI ``chat_history.jsonl`` session into turns."""

    issues = issues if issues is not None else []
    turns: list[Turn] = []
    current_turn: Turn | None = None

    try:
        content = session_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        raise ValueError(
            f"unable to read file ({type(exc).__name__}: {exc})"
        ) from exc

    scan_result = scan_jsonl(content)
    malformed_lines = len(scan_result.errors)
    valid_records = len(scan_result.records)
    nonempty_lines = valid_records + malformed_lines

    for record in scan_result.records:
        record_type = record.get("type")
        if record_type == "user":
            user_text = _render_grok_content(record.get("content"))
            if user_text:
                current_turn = {
                    "user": user_text,
                    "assistant": [],
                    "tools": [],
                }
                turns.append(current_turn)
            continue

        if record_type == "assistant":
            if current_turn is None:
                current_turn = {"user": "", "assistant": [], "tools": []}
                turns.append(current_turn)
            assistant_text = _render_grok_content(record.get("content"))
            if assistant_text:
                current_turn["assistant"].append(assistant_text)
            for tool_call in record.get("tool_calls") or []:
                if not isinstance(tool_call, dict):
                    continue
                tool_name = str(tool_call.get("name") or "")
                if tool_name:
                    current_turn["tools"].append(
                        {
                            "name": tool_name,
                            "input": str(tool_call.get("arguments") or ""),
                        }
                    )

    if valid_records == 0 and nonempty_lines > 0:
        raise ValueError(
            f"no valid JSON records found; skipped {malformed_lines} malformed line(s)"
        )

    if malformed_lines > 0:
        _append_issue(
            issues,
            level="warning",
            code="session_malformed_lines_skipped",
            message=(
                f"Grok session {session_path} skipped "
                f"{malformed_lines} malformed JSON line(s)"
            ),
            path=session_path,
        )

    if valid_records > 0 and not turns:
        _append_issue(
            issues,
            level="warning",
            code="session_empty_after_parse",
            message=(
                f"Grok session {session_path} contained valid JSON records, "
                "but no transcript content was extracted"
            ),
            path=session_path,
        )

    return turns


def _render_grok_content(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "text":
            text = str(item.get("text") or "").strip()
            if text:
                parts.append(text)
    return "\n".join(parts).strip()


# ---------------------------------------------------------------------------
# Hermes .json parser
# ---------------------------------------------------------------------------

def parse_hermes_json_session(
    session_path: Path,
    *,
    issues: list[Issue] | None = None,
) -> list[Turn]:
    """Parse a Hermes ``session_*.json`` transcript into turns."""

    issues = issues if issues is not None else []
    try:
        data = json.loads(session_path.read_text(encoding="utf-8-sig", errors="replace"))
    except OSError as exc:
        raise ValueError(
            f"unable to read file ({type(exc).__name__}: {exc})"
        ) from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid Hermes JSON session: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("Hermes session root must be a JSON object")
    messages = data.get("messages")
    if not isinstance(messages, list):
        raise ValueError("Hermes session is missing messages[]")

    turns: list[Turn] = []
    current_turn: Turn | None = None
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "").strip().lower()
        content = _render_hermes_content(message.get("content"))
        if not content:
            content = _render_hermes_codex_message_items(
                message.get("codex_message_items")
            )

        if role == "user":
            if content:
                current_turn = {
                    "user": content,
                    "assistant": [],
                    "tools": [],
                }
                turns.append(current_turn)
            continue

        if role == "assistant":
            if current_turn is None:
                current_turn = {"user": "", "assistant": [], "tools": []}
                turns.append(current_turn)
            if content:
                current_turn["assistant"].append(content)
            current_turn["tools"].extend(
                _extract_hermes_tools(message.get("codex_message_items"))
            )

    if messages and not turns:
        _append_issue(
            issues,
            level="warning",
            code="session_empty_after_parse",
            message=(
                f"Hermes session {session_path} contained messages, "
                "but no transcript content was extracted"
            ),
            path=session_path,
        )

    return turns


def read_hermes_session_id(session_path: Path) -> str | None:
    """Return the ``session_id`` from a Hermes session file when present."""

    try:
        data = json.loads(session_path.read_text(encoding="utf-8-sig", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    session_id = data.get("session_id")
    if not isinstance(session_id, str):
        return None
    cleaned = session_id.strip()
    return cleaned or None


def _render_hermes_content(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, dict):
        for key in ("text", "content", "message"):
            value = content.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if isinstance(item, str) and item.strip():
            parts.append(item.strip())
            continue
        if not isinstance(item, dict):
            continue
        if item.get("type") in {None, "text", "output_text", "input_text"}:
            text = str(item.get("text") or item.get("content") or "").strip()
            if text:
                parts.append(text)
    return "\n".join(parts).strip()


def _render_hermes_codex_message_items(items: Any) -> str:
    if not isinstance(items, list):
        return ""
    parts: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "message":
            rendered = _render_hermes_content(item.get("content"))
            if rendered:
                parts.append(rendered)
    return "\n".join(parts).strip()


def _extract_hermes_tools(
    items: Any,
) -> list[dict[str, str]]:
    if not isinstance(items, list):
        return []
    tools: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        name = str(item.get("name") or item.get("tool_name") or "").strip()
        if item_type not in {"function_call", "tool_use", "tool_call"} and not name:
            continue
        if not name:
            name = str(item_type or "tool")
        tool_input = item.get("input")
        if tool_input is None:
            tool_input = item.get("arguments")
        tools.append(
            {
                "name": name,
                "input": json.dumps(tool_input, ensure_ascii=False)
                if isinstance(tool_input, (dict, list))
                else str(tool_input or ""),
            }
        )
    return tools


# ---------------------------------------------------------------------------
# Codex .jsonl parser
# ---------------------------------------------------------------------------

def parse_codex_jsonl_session(
    session_path: Path,
    *,
    issues: list[Issue] | None = None,
) -> list[Turn]:
    """Parse a Codex CLI ``.jsonl`` session file into a list of turns.

    Codex format differs from Claude Code — records use ``role``
    (``"user"`` / ``"assistant"``) with content in ``record["content"]``,
    and tool calls appear as ``tool_calls`` / ``function_call`` fields
    rather than content blocks.

    Parameters
    ----------
    session_path:
        Path to the ``.jsonl`` file.
    issues:
        Optional mutable list to append warnings to.

    Returns
    -------
    list[Turn]
        Each turn is a dict with keys ``user``, ``assistant``.

    Raises
    ------
    ValueError
        If the file contains lines but **no** valid ``.jsonl`` records.
    """
    issues = issues if issues is not None else []
    turns: list[Turn] = []
    current_turn: Turn | None = None

    try:
        content = session_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        raise ValueError(
            f"unable to read file ({type(exc).__name__}: {exc})"
        ) from exc

    scan_result = scan_jsonl(content)
    malformed_lines = len(scan_result.errors)
    valid_records = len(scan_result.records)
    nonempty_lines = valid_records + malformed_lines

    for record in scan_result.records:

        role = record.get("role", "")
        message_content = ""

        if role == "user":
            message_content = record.get("content", "") or ""
        elif role == "assistant":
            message_content = record.get("content", "") or ""

        # Also check type-based format (Codex sometimes uses Claude-style)
        rec_type = record.get("type", "")
        if rec_type == "user":
            message_content = record.get("message", {}).get("content", "") or ""

        if message_content and isinstance(message_content, str) and message_content.strip():
            if current_turn is None:
                current_turn = {"user": "", "assistant": []}
                turns.append(current_turn)

            if role == "user" or rec_type == "user":
                current_turn["user"] = message_content
            else:
                current_turn["assistant"].append(message_content)
        else:
            tool_calls = record.get("tool_calls", []) or record.get("function_call", {})
            if tool_calls:
                if current_turn is None:
                    current_turn = {"user": "", "assistant": []}
                    turns.append(current_turn)
                if isinstance(tool_calls, list):
                    for tc in tool_calls:
                        fn = tc.get("function", {})
                        current_turn["assistant"].append(
                            f"[tool: {fn.get('name', '?')}] {fn.get('arguments', '')}"
                        )
                elif isinstance(tool_calls, dict):
                    # function_call dict: keys are "name" and "arguments" directly
                    current_turn["assistant"].append(
                        f"[tool: {tool_calls.get('name', '?')}] {tool_calls.get('arguments', '')}"
                    )

    if valid_records == 0 and nonempty_lines > 0:
        raise ValueError(
            f"no valid JSON records found; skipped {malformed_lines} malformed line(s)"
        )

    if malformed_lines > 0:
        _append_issue(
            issues,
            level="warning",
            code="session_malformed_lines_skipped",
            message=(
                f"Codex session {session_path} skipped "
                f"{malformed_lines} malformed JSON line(s)"
            ),
            path=session_path,
        )

    if valid_records > 0 and not turns:
        _append_issue(
            issues,
            level="warning",
            code="session_empty_after_parse",
            message=(
                f"Codex session {session_path} contained valid JSON records, "
                "but no transcript content was extracted"
            ),
            path=session_path,
        )

    return turns


# ---------------------------------------------------------------------------
# Codex Archive .jsonl parser
# ---------------------------------------------------------------------------

BOILERPLATE_USER_PREFIXES = (
    "# Context from my IDE setup:",
    "## My request for Codex:",
)
IDE_CONTEXT_PREFIX = "# Context from my IDE setup:"
IDE_REQUEST_MARKER = "## My request for Codex:"
AGENTS_CONTEXT_PREFIX = "# AGENTS.md instructions"
TURN_ABORTED_REGEX = re.compile(r"<turn_aborted>.*?</turn_aborted>", re.DOTALL)
CODEX_DELEGATION_INPUT_REGEX = re.compile(
    r"<codex_delegation>.*?<input>\s*(.*?)\s*</input>.*?</codex_delegation>",
    re.DOTALL,
)


def is_codex_user_content_item(item: Any) -> bool:
    """Accept native text and image blocks without granting images text authorship."""
    if not isinstance(item, dict):
        return False
    if "role" in item and item["role"] != "user":
        return False
    if item.get("type") in {"text", "input_text"}:
        return isinstance(item.get("text"), str)
    if item.get("type") == "input_image":
        return (
            set(item) <= {"type", "image_url", "detail"}
            and isinstance(item.get("image_url"), str)
            and bool(item["image_url"].strip())
            and ("detail" not in item or item["detail"] in ("auto", "low", "high", "original"))
        )
    return False


def extract_archived_text(content: Any) -> str:
    """Extract and normalize text from various Codex content formats."""
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts = []
    for item in content:
        if not isinstance(item, dict):
            continue
        if item.get("type") not in {"text", "input_text", "output_text"}:
            continue
        text = item.get("text")
        if isinstance(text, str):
            if re.fullmatch(r"</?image\b[^>]*>", text.strip(), re.IGNORECASE):
                continue
            parts.append(text)
    return "\n\n".join(parts).strip()


def sanitize_archived_user_text(text: str) -> str:
    """Remove IDE boilerplate and aborted turn markers from Codex user messages."""
    cleaned = text.strip()
    if not cleaned:
        return ""
    # Desktop task delegation arrives as one host-authored ``user_message``
    # containing its capabilities, project instructions, and the actual user
    # request.  Persist only the explicit ``input`` payload.  Treating the
    # surrounding envelope as conversation is both a privacy leak and a
    # source of fabricated project knowledge.
    delegation = CODEX_DELEGATION_INPUT_REGEX.search(cleaned)
    if delegation is not None:
        cleaned = delegation.group(1).strip()
    elif cleaned.startswith("<recommended_plugins>") or AGENTS_CONTEXT_PREFIX in cleaned:
        return ""
    if cleaned.startswith("# Files mentioned by the user:") and IDE_REQUEST_MARKER in cleaned:
        cleaned = cleaned.split(IDE_REQUEST_MARKER, 1)[1].strip()
    if cleaned.startswith(AGENTS_CONTEXT_PREFIX) and IDE_REQUEST_MARKER not in cleaned:
        return ""
    if any(cleaned.startswith(prefix) for prefix in BOILERPLATE_USER_PREFIXES):
        # If it only contains boilerplate, it's effectively empty for memory
        if cleaned.startswith(IDE_CONTEXT_PREFIX) and IDE_REQUEST_MARKER in cleaned:
            cleaned = cleaned.split(IDE_REQUEST_MARKER, 1)[1].strip()
        else:
            return ""
    cleaned = TURN_ABORTED_REGEX.sub("", cleaned).strip()
    return cleaned


def _delegated_request(payload: dict[str, Any], recipient: str | None) -> str:
    """Keep only an incoming agent's public task, never its encrypted context."""
    author = payload.get("author")
    content = payload.get("content")
    if (not isinstance(recipient, str) or not recipient or payload.get("recipient") != recipient
            or not isinstance(author, str)
            or not author or author == recipient or not isinstance(content, list)):
        return ""
    text = extract_archived_text([
        part for part in content if isinstance(part, dict) and part.get("type") == "input_text"
    ])
    return text if text.startswith(("Message Type: NEW_TASK", "Message Type: MESSAGE")) else ""


def codex_verified_answers(records: list[dict[str, Any]]) -> dict[int, list[tuple[str, str]]]:
    """Bind retained answers to local question calls, never to arbitrary tool text.

    Only the host's verified answer belongs to the user. Recover the actual
    question from the assistant's call, excluding recommendation descriptions.
    """
    retained = [row.get("payload") for row in records if row.get("type") == "retained_context"]
    if not retained:
        return {}
    requested = {item["call_id"] for item in retained
                 if isinstance(item, dict) and isinstance(item.get("call_id"), str)}
    start = codex_history_start(records)
    calls: dict[str, tuple[str, str]] = {}
    outputs: dict[str, str] = {}
    seen: dict[str, dict] = {}
    answers: dict[int, list[tuple[str, str]]] = {}
    active = ""
    for index, row in enumerate(records[start:], start):
        payload = row.get("payload")
        kind = row.get("type")
        if not isinstance(payload, dict):
            if kind == "retained_context":
                raise ValueError("invalid retained context")
            continue
        call = payload.get("call_id")
        event = payload.get("type")
        if kind == "turn_context" or (kind == "event_msg" and event == "task_started"):
            active = payload.get("turn_id") or ""
        if (kind == "response_item" and isinstance(call, str) and call in requested
                and event in ("function_call", "function_call_output")):
            if "role" in row or "role" in payload or payload.get("turn_id", active) != active:
                raise ValueError("conflicting input call context")
            if event == "function_call":
                if call in calls or payload.get("name") != "request_user_input":
                    raise ValueError("ambiguous input call")
                calls[call] = (active, payload.get("arguments"))
            else:
                if call not in calls or call in outputs or active != calls[call][0]:
                    raise ValueError("ambiguous input output")
                outputs[call] = payload.get("output")
            continue
        if kind != "retained_context":
            continue
        questions = payload.get("questions")
        if (event != "verified_answer" or set(row) - {"timestamp", "ordinal", "type", "payload"}
                or set(payload) != {"type", "call_id", "turn_id", "questions", "acceptance_order"}
                or not isinstance(call, str) or not call.strip() or call not in calls
                or not isinstance(active, str) or not active.strip()
                or active != payload["turn_id"] or active != calls[call][0]
                or type(payload["acceptance_order"]) is not int or payload["acceptance_order"] < 0
                or not isinstance(questions, list) or not questions):
            raise ValueError("unverified retained answer")
        if call in seen:
            if seen[call] != payload:
                raise ValueError("conflicting retained answers")
            continue
        seen[call] = payload
        answers[index] = []

    for index, pairs in answers.items():
        payload = records[index]["payload"]
        call = payload["call_id"]
        try:
            asked = json.loads(calls[call][1])["questions"]
            returned = json.loads(outputs[call])["answers"]
            if (not isinstance(asked, list) or not isinstance(returned, dict)
                    or len(asked) != len(payload["questions"]) or len(asked) != len(returned)
                    or {q["id"] for q in asked} != set(returned)):
                raise ValueError("incomplete input response")
            for q, item in zip(asked, payload["questions"]):
                question, answer = q["question"], item["answer"]
                if (set(item) != {"question", "answer"}
                        or not all(isinstance(s, str) and s.strip() for s in (question, item["question"], answer))
                        or not (item["question"] == question or item["question"].startswith(question + "\n"))
                        or returned[q["id"]]["answers"] != [answer]
                        or sanitize_archived_user_text(answer) != answer.strip()
                        or any(re.search(r"(?:^|\n)\s*(?:User|Assistant|Tool): ", text)
                               for text in (question, answer))):
                    raise ValueError("invalid retained answer content")
                pairs.append((question.strip(), answer.strip()))
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("invalid retained answer binding") from exc
    return answers


def parse_codex_archive_jsonl_session(
    session_path: Path,
    *,
    issues: list[Issue] | None = None,
    content: str | None = None,
    records: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[Turn]]:
    """Parse a Codex ``rollout-*.jsonl`` archive into metadata and turns."""
    session_meta: dict[str, Any] = {
        "session_id": rollout_stem(session_path),
        "native_session_id": None,
        "cwd": "",
        "start_timestamp": "",
        "last_timestamp": "",
        "invalid_json_lines": 0,
    }
    turns: list[Turn] = []
    # Intermediary turn lookup to handle multi-line tool/message events
    turn_lookup: dict[str, Turn] = {}

    def _ensure_turn(turn_id: str | None, *, boundary: bool = False) -> Turn:
        # Native response/event records can omit IDs. They still belong to the
        # preceding user/context until the next explicit conversational boundary.
        if not turn_id and turns and not boundary:
            return turns[-1]
        actual_id = turn_id or f"implicit-{len(turns) + 1}"
        while not turn_id and actual_id in turn_lookup:
            actual_id += "-next"
        if actual_id not in turn_lookup:
            new_turn: Turn = {
                "turn_id": actual_id,
                "user": "",
                "assistant": [],
                "tools": [],
                "timestamp": "",
            }
            turn_lookup[actual_id] = new_turn
            turns.append(new_turn)
        return turn_lookup[actual_id]

    try:
        if records is None:
            raw_content = (
                content
                if content is not None
                else read_rollout_bytes(session_path).decode("utf-8-sig", errors="replace")
            )
            archive_scan = scan_jsonl(raw_content)
            session_meta["invalid_json_lines"] = len(archive_scan.errors)
            records = archive_scan.records
        header = next((r.get("payload") for r in records if r.get("type") == "session_meta"), None)
        if isinstance(header, dict):
            native_id = header.get("id")
            if isinstance(native_id, str) and native_id.strip():
                session_meta["native_session_id"] = native_id
                session_meta["session_id"] = native_id
            session_meta["cwd"] = header.get("cwd") or ""
            session_meta["start_timestamp"] = header.get("timestamp") or ""
        try:
            start = codex_history_start(records)
        except ValueError as exc:
            session_meta["codex_session_origin"] = {"kind": "declared_unknown"}
            _append_issue(issues, level="error", code=str(exc),
                          message="Cannot prove Codex thread history boundary", path=session_path)
            return session_meta, []
        origin = codex_session_origin(records)
        session_meta["codex_session_origin"] = origin
        try:
            answers = codex_verified_answers(records)
        except ValueError:
            _append_issue(issues, level="error", code="invalid_retained_answer",
                          message="Cannot verify Codex answer origin", path=session_path)
            return session_meta, []
        recipient = (header.get("agent_path") if isinstance(header, dict)
                     and origin["kind"] == "delegated" else None)
        for index, record in enumerate(records[start:], start):
            top_level_type = record.get("type")
            payload = record.get("payload")
            if not isinstance(payload, dict):
                continue

            if top_level_type == "session_meta":
                continue
            if top_level_type == "retained_context":
                # A single native turn can include several question/answer
                # exchanges. Subsequent events still refer to its original ID.
                turn_id = payload["turn_id"]
                for question, answer in answers.get(index, []):
                    previous = _ensure_turn(turn_id)
                    previous["assistant"].append(question)
                    reply = _ensure_turn(None, boundary=True)
                    reply["timestamp"] = previous["timestamp"]
                    reply["user"] = answer
                    turn_lookup[turn_id] = reply
                continue

            role_values = [record.get("role"), payload.get("role")]
            nested_message = payload.get("message")
            if isinstance(nested_message, dict):
                role_values.append(nested_message.get("role"))
            declared_roles = {value for value in role_values if isinstance(value, str)}
            if top_level_type in {"user", "assistant", "tool"}:
                declared_roles.add(top_level_type)
            if top_level_type == "event_msg":
                event_role = {"user_message": "user", "agent_message": "assistant"}.get(
                    str(payload.get("type") or ""),
                )
                if event_role:
                    declared_roles.add(event_role)
            invalid_author = len(declared_roles) > 1 or any(
                value is not None and not isinstance(value, str) for value in role_values
            )
            if declared_roles == {"user"}:
                content_items = payload.get("content")
                if isinstance(content_items, list):
                    invalid_author |= any(
                        not is_codex_user_content_item(item)
                        for item in content_items
                    )
                if top_level_type == "event_msg":
                    invalid_author |= not isinstance(payload.get("message"), str)
            if invalid_author:
                _append_issue(issues, level="error", code="author_conflict",
                              message="Conflicting or malformed native message authorship", path=session_path)
                continue

            turn_id = payload.get("turn_id")
            # New Desktop subagents receive a structured agent message instead
            # of a user turn. Keep its label and the native delegated origin.
            # Evidence admission never treats delegated prompts as human policy.
            incoming = (top_level_type == "response_item" and payload.get("type") == "agent_message"
                        and origin["kind"] == "delegated")
            is_user = (incoming or top_level_type == "event_msg" and payload.get("type") == "user_message"
                       or top_level_type == "response_item" and payload.get("type") == "message"
                       and payload.get("role") == "user")
            # An excluded host-authored user message must also start a new
            # boundary, so its response cannot attach to a prior real request.
            boundary = top_level_type == "turn_context" or is_user and bool(
                turns and (turns[-1]["user"] or turns[-1]["assistant"] or turns[-1]["tools"])
            )
            turn = _ensure_turn(turn_id, boundary=boundary)

            if top_level_type == "turn_context":
                turn["timestamp"] = payload.get("current_date") or turn["timestamp"]
                continue

            if top_level_type == "event_msg":
                event_type = payload.get("type")
                if event_type == "user_message":
                    msg = sanitize_archived_user_text(str(payload.get("message") or ""))
                    if msg:
                        turn["user"] = (turn["user"] + "\n" + msg).strip()
                elif event_type == "agent_message":
                    msg = str(payload.get("message") or "")
                    phase = str(payload.get("phase") or "")
                    if msg and phase in ("commentary", "final_answer"):
                        turn["assistant"].append(msg)
                continue

            if top_level_type == "response_item":
                item_type = payload.get("type")
                if incoming and not declared_roles:
                    turn["user"] = _delegated_request(payload, recipient)
                elif item_type == "message":
                    role = payload.get("role")
                    text = extract_archived_text(payload.get("content"))
                    if role == "user":
                        sanitized = sanitize_archived_user_text(text)
                        if sanitized:
                            turn["user"] = (turn["user"] + "\n" + sanitized).strip()
                    elif role == "assistant" and text:
                        turn["assistant"].append(text)
                elif item_type == "function_call":
                    tool_name = str(payload.get("name") or "")
                    args = str(payload.get("arguments") or "")
                    turn["tools"].append({
                        "name": tool_name,
                        "input": args,
                    })

    except Exception as exc:
        _append_issue(issues, level="error", code="parse_failed", message=str(exc), path=session_path)

    # Clean up empty turns
    valid_turns = [
        t for t in turns
        if t["user"] or t["assistant"]
    ]
    return session_meta, valid_turns


def render_codex_conversation(turns: list[Turn]) -> str:
    """Render only the user/assistant conversation allowed into the ledger.

    A Codex rollout is a host event log, not a transcript.  It also carries
    system and developer prompts, tool definitions, tool output, and runtime
    state.  Those records are useful to Codex itself but must never become
    distillation evidence.  The native file remains in its host location; the
    persisted transcript is this immutable, permitted projection.
    """

    blocks: list[str] = []
    for turn in turns:
        user = str(turn.get("user") or "").strip()
        # A host-only turn may still have an agent response. Without a retained
        # user message it has no authorized conversational basis, so keeping
        # the response would let host context become standalone evidence.
        if not user:
            continue
        blocks.append(f"User: {user}")

        seen_assistant: set[str] = set()
        for raw_message in turn.get("assistant") or []:
            message = str(raw_message or "").strip()
            if message and message not in seen_assistant:
                blocks.append(f"Assistant: {message}")
                seen_assistant.add(message)

    return "\n\n".join(blocks)


# ---------------------------------------------------------------------------
# Session file listing
# ---------------------------------------------------------------------------

def list_session_files(
    directory: Path,
    *,
    min_size_kb: int = 0,
    pattern: str = "*.jsonl",
    issues: list[Issue] | None = None,
) -> list[SessionRecord]:
    """List session files in *directory*, sorted by modification time (newest first).

    Returns
    -------
    list[dict]
        Each dict has keys ``path``, ``name``, ``session_id``, ``size_kb``,
        ``size``, ``lines``, ``mtime`` (as :class:`~datetime.datetime` with
        UTC timezone).
    """
    if not directory.is_dir():
        return []

    sessions: list[SessionRecord] = []
    for session_file in sorted(directory.glob(pattern)):
        try:
            stat = session_file.stat()
        except OSError:
            _append_issue(
                issues, level="error", code="session_stat_failed",
                message="Unable to inspect session file; source retained.",
                path=session_file,
            )
            sessions.append({
                "path": session_file, "name": session_file.name,
                "session_id": session_file.stem, "source_status": "unreadable",
            })
            continue
        size_kb = stat.st_size / 1024
        if size_kb >= min_size_kb:
            session: SessionRecord = {
                "path": session_file,
                "name": session_file.name,
                "session_id": session_file.stem,
                "size_kb": size_kb,
                "size": f"{size_kb:.1f}KB",
                "mtime": datetime.fromtimestamp(
                    stat.st_mtime, tz=UTC
                ),
            }
            try:
                content = session_file.read_text(encoding="utf-8-sig", errors="strict")
            except (OSError, UnicodeError):
                session["source_status"] = "unreadable"
                _append_issue(
                    issues, level="error", code="session_read_failed",
                    message="Unable to read session text; source retained.",
                    path=session_file,
                )
            else:
                session["lines"] = len(content.splitlines())
                # This is source readability, not semantic draft classification.
                # Unknown or malformed nonempty JSON must never count as empty.
                session["source_status"] = "readable" if content.strip() else "empty_source"
            sessions.append(session)
    return sorted(sessions, key=session_sort_key, reverse=True)


def session_sort_key(session: SessionRecord) -> datetime:
    """Extract the ``mtime`` key for sorting (fallback to epoch)."""
    mtime = session.get("mtime")
    if isinstance(mtime, datetime):
        return mtime
    return datetime.min.replace(tzinfo=UTC)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _build_issue(
    level: str,
    code: str,
    message: str,
    path: Path | None = None,
    session_id: str | None = None,
) -> Issue:
    issue: Issue = {
        "level": level,
        "code": code,
        "message": message,
    }
    if path is not None:
        issue["path"] = str(path)
    if session_id is not None:
        issue["session_id"] = session_id
    return issue


def _append_issue(
    issues: list[Issue] | None,
    *,
    level: str,
    code: str,
    message: str,
    path: Path | None = None,
    session_id: str | None = None,
) -> None:
    if issues is None:
        return
    issues.append(_build_issue(level, code, message, path, session_id))


__all__ = [
    "Turn",
    "Issue",
    "extract_claude_session_cwd",
    "parse_claude_jsonl_session",
    "parse_cursor_jsonl_session",
    "parse_grok_jsonl_session",
    "parse_codex_jsonl_session",
    "parse_codex_archive_jsonl_session",
    "render_codex_conversation",
    "list_session_files",
    "session_sort_key",
]
