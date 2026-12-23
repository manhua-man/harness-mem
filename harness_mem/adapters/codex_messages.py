"""Read only the public text of native Codex messages and delegated tasks."""

from __future__ import annotations

import re
from typing import Any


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


def delegated_request(payload: dict[str, Any], recipient: str | None) -> str:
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
