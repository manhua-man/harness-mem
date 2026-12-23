"""Read-only knowledge and conversation search for the host Agent."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from harness_mem.search.hybrid_search import HybridSearchLayer
from harness_mem.search.project import _directory, list_projects, read_project

__all__ = ["search", "HybridSearchLayer", "read_project", "list_projects"]


def search(
    query: str, *, project_name: str | None = None, scope: str = "all",
    task_context: str | None = None, budget_tokens: int | None = None,
    detail: str = "auto", cursor: str | None = None, read_cursor: str | None = None,
    data_dir: str | Path | None = None, mode: str = "knowledge",
) -> dict[str, Any]:
    """Search saved knowledge, Codex history, or fall back from knowledge to history.

    Existing callers stay knowledge-only unless they ask to read native sessions.
    The host Search skill uses auto for ordinary questions.
    """
    from harness_mem.mcp.read_search_handlers import tool_search_memory

    if mode not in {"knowledge", "history", "auto"}:
        return {"status": "invalid", "memories": [], "reason": "mode must be knowledge, history or auto"}
    if mode != "knowledge" and (scope not in {"all", "project"} or (
        scope == "project" and (not isinstance(project_name, str) or not project_name.strip())
    )):
        return {"status": "invalid", "memories": [], "reason": "Use all or project with a project name."}

    def history(text: str):
        from harness_mem.search.history import search_history

        return search_history(
            text.strip(), directory=_directory(data_dir), project=project_name if scope == "project" else None,
            budget_tokens=budget_tokens, cursor=cursor, read_cursor=read_cursor, detail=detail,
        )

    if mode == "history" or (mode == "auto" and (read_cursor or cursor or "").startswith("hist.")):
        return history(query)

    result = tool_search_memory(
        query=query, project_name=project_name, scope=scope, task_context=task_context,
        budget_tokens=budget_tokens, detail=detail, cursor=cursor, read_cursor=read_cursor,
        _read_only_dir=_directory(data_dir), _allow_source_read=mode == "auto",
    )
    for key in ("continuation", "retry_without_project_filter"):
        if key in result:
            result[key].pop("tool", None)
            if mode == "auto":
                result[key]["arguments"]["mode"] = mode
    if "message" in result:
        result["message"] = result["message"].replace("call search_memory", "call search")
    if mode != "auto" or not query.strip() or cursor is not None or read_cursor is not None:
        return result
    if result.get("status") in {"empty", "unavailable"}:
        fallback = history(query)
        fallback["knowledge_status"] = result["status"]
        if result["status"] == "unavailable":
            fallback["knowledge_reason"] = result["reason"]
            if fallback["status"] == "empty":
                fallback["status"] = "unavailable"
        return fallback
    # A partial knowledge answer can leave a whole question unaddressed.
    # Wait for complete statements before relying on first-page match hints.
    if result.get("status") == "answered" and not result.get("continuation"):
        parts = zip(result.get("question_parts", []), result.get("question_part_matches", []))
        missing = [part for part, positions in parts if not positions]
        if missing:
            history_query = " ".join(missing)
            supplement = history(history_query)
            result.update(knowledge_status=result["status"], status="available",
                          history_status=supplement["status"], history_query=history_query)
            for key in ("history", "sessions_searched", "total_matches", "continuation", "incomplete", "issues",
                        "issue_sessions"):
                if key in supplement:
                    result[key] = supplement[key]
    return result
