"""Dream maintenance MCP handlers.

Dream remains an explicit maintenance surface. This module owns result
formatting and execution.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
from pathlib import Path
from typing import Any

from harness_mem.commands.support import find_project_root, get_active_project
from harness_mem.config.errors import ConfigError
from harness_mem.config.merge import MergedConfig, load_merged_config

from .handler_facade_proxy import tool_handlers_facade as _core


def _get_backend():
    return _core._get_backend()


def _run_command_to_payload(coro: Any) -> dict[str, Any]:
    """Capture command output for the stable tool-handler facade."""

    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        exit_code = asyncio.run(coro)
    return {
        "success": exit_code == 0,
        "exit_code": exit_code,
        "output": output.getvalue().strip(),
    }


_RISK_RANK = {"none": 0, "low": 1, "medium": 2, "high": 3}


def _highest_risk(values: list[str]) -> str:
    if not values:
        return "none"
    return max(values, key=lambda value: _RISK_RANK.get(value, 0))


def _maintenance_summary(
    *,
    candidate_counts: dict[str, int],
    risk_level: str,
    auto_applied: bool,
    needs_human_review: bool,
    message: str,
) -> dict[str, Any]:
    summary = {
        "candidate_counts": candidate_counts,
        "risk_level": risk_level,
        "auto_applied": auto_applied,
        "needs_human_review": needs_human_review,
        "message": message,
    }
    return {"maintenance_summary": dict(summary), **summary}


def _dream_run_summary(run_payload: dict[str, Any] | None) -> dict[str, Any]:
    if not run_payload:
        return _maintenance_summary(
            candidate_counts={
                "processed": 0,
                "applied": 0,
                "rejected": 0,
                "skipped": 0,
                "failed": 0,
            },
            risk_level="none",
            auto_applied=False,
            needs_human_review=False,
            message="No dream ledger exists yet; no maintenance has been applied.",
        )
    summary = {
        key: int(value or 0)
        for key, value in (run_payload.get("handling_summary") or {}).items()
    }
    items = run_payload.get("items") or []
    risk_level = _highest_risk(
        [str(item.get("risk") or "none") for item in items if isinstance(item, dict)]
    )
    source_reviews = run_payload.get("source_reviews") or {}
    retained_review = any(isinstance(row, dict) and row.get("needs_human_review")
        for row in source_reviews.values())
    failed = int(summary.get("failed", 0) or 0)
    applied = int(summary.get("applied", 0) or 0)
    continuation = run_payload.get("continuation") or {}
    unresolved_scope = continuation.get("unresolved_scope") or {}
    unresolved_count = len(unresolved_scope) if isinstance(unresolved_scope, dict) else 0
    execution_status = run_payload.get("execution_status") or continuation.get("execution_status")
    resolution_status = run_payload.get("resolution_status") or continuation.get("resolution_status")
    cleanup_complete = (
        execution_status == "completed"
        and resolution_status == "resolved"
        and failed == 0
        and unresolved_count == 0
        and not retained_review
    )
    if execution_status == "completed" and resolution_status == "unresolved":
        message = (
            "Dream finished traversing current knowledge with unresolved items; "
            "this is not successful cleanup."
        )
    elif execution_status == "failed" or resolution_status == "failed" or failed:
        message = "Dream reported an actual maintenance failure."
    elif retained_review:
        message = (
            "Source-unavailable memory remains recallable and awaits human judgment; "
            "no deletion was authorized."
        )
    elif applied:
        message = "Dream updated current knowledge."
    else:
        message = "No maintenance was applied in this dream run."
    payload = _maintenance_summary(
        candidate_counts=summary,
        risk_level=risk_level,
        auto_applied=applied > 0 and cleanup_complete,
        needs_human_review=failed > 0 or retained_review or unresolved_count > 0,
        message=message,
    )
    payload.update({
        "execution_status": execution_status,
        "resolution_status": resolution_status,
        "cleanup_complete": cleanup_complete,
        "unresolved_count": unresolved_count,
        "failure_count": failed,
    })
    if continuation.get("task_budget") is not None:
        payload["task_budget"] = continuation["task_budget"]
    if continuation.get("failure_reason"):
        payload["failure_reason"] = continuation["failure_reason"]
    return payload


def _resolve_project_for_dream(project_name: str | None) -> str | None:
    return (project_name or "").strip() or get_active_project()


def _resolve_project_root_for_dream(
    project_name: str,
    project_root: str | None,
) -> str | None:
    """Resolve a real project root without borrowing an unrelated cwd."""

    if project_root:
        root = Path(project_root).expanduser().resolve()
        if not root.is_dir():
            raise ConfigError(f"project root does not exist: {root}")
        return str(root)
    discovered = find_project_root(project_name)
    return str(discovered.resolve()) if discovered is not None else None


def tool_dream_ledger(
    project_name: str | None = None,
    run_id: str | None = None,
) -> dict:
    """Return the latest v3.1 DreamRun ledger, or one run by id."""
    from harness_mem.commands.dream import latest_dream_ledger

    resolved = _resolve_project_for_dream(project_name)
    if not resolved:
        return {
            "success": False,
            "error": "project_name is required when no active project is set",
            **_dream_run_summary(None),
        }
    backend = _get_backend()
    payload = asyncio.run(
        latest_dream_ledger(
            backend,
            project_name=resolved,
            run_id=run_id,
        )
    )
    return {**payload, **_dream_run_summary(payload.get("run"))}


def tool_dream_run(
    project_name: str | None = None,
    project_root: str | None = None,
) -> dict:
    """Run one v3.1 dream maintenance pass and return its ledger payload."""
    from harness_mem.commands.dream import dream_once

    resolved = _resolve_project_for_dream(project_name)
    if not resolved:
        return {
            "success": False,
            "error": "project_name is required when no active project is set",
            **_dream_run_summary(None),
        }
    try:
        root = _resolve_project_root_for_dream(resolved, project_root)
        config = load_merged_config(root) if root is not None else MergedConfig()
    except ConfigError as exc:
        return {"success": False, "error": str(exc), **_dream_run_summary(None)}
    backend = _get_backend()
    try:
        run = asyncio.run(
            dream_once(
                backend,
                project_name=resolved,
                project_root=root,
                config=config,
                source="agent",
            )
        )
    except Exception as exc:  # noqa: BLE001 - MCP tool should not crash JSON-RPC.
        return {
            "success": False,
            "error": str(exc) or exc.__class__.__name__,
            **_dream_run_summary(None),
        }
    run_payload = run.to_dict()
    return {
        "success": True,
        "project_name": resolved,
        "run": run_payload,
        **_dream_run_summary(run_payload),
    }
