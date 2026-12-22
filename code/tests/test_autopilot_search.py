from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from harness_mem.agent_runtime import active_backend
from harness_mem.autopilot_search import plan_autopilot_search
from harness_mem.core.schemas import (
    AssimilationDecision,
    KnowledgeCandidate,
    KnowledgeEntry,
    ProjectKnowledgeSourceRef,
)
from harness_mem.core.schemas.memory_entry import MemoryEntry
from harness_mem.mcp import tool_handlers
from harness_mem.storage.local_memory_backend import LocalMemoryBackend


@pytest.fixture()
def backend(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_MEM_DISABLE_EMBEDDINGS", "1")

    async def _build():
        backend = LocalMemoryBackend(tmp_path)
        await backend.init()
        return backend

    backend = asyncio.run(_build())
    binding = active_backend.set(backend)
    try:
        yield backend
    finally:
        active_backend.reset(binding)
        asyncio.run(backend.close())


def test_session_start_uses_wake_not_autopilot_search() -> None:
    decision = plan_autopilot_search(
        event_name="before_agent_start",
        current_task="remember the previous convention before editing",
    )

    assert decision.should_search is False
    assert decision.trigger is None
    assert "wake" in decision.reason


def test_context_event_detects_project_convention_uncertainty() -> None:
    decision = plan_autopilot_search(
        event_name="context",
        current_task=(
            "Implement the runtime hook boundary in harness_mem/commands/manual_distill.py; "
            "not sure about the existing project convention."
        ),
        changed_files=["harness_mem/commands/manual_distill.py"],
    )

    assert decision.should_search is True
    assert decision.trigger == "project_convention_uncertainty"
    assert decision.query is not None
    assert "harness_mem/commands/manual_distill.py" in decision.query


def test_save_point_claims_trigger_prewrite_grounding() -> None:
    decision = plan_autopilot_search(
        event_name="prepareNextTurn",
        current_task="Distill accepted project memory after a session.",
        candidate_claims=[
            "The runtime search scheduler only searches on concrete uncertainty.",
        ],
    )

    assert decision.should_search is True
    assert decision.trigger == "prewrite_claim_grounding"
    assert not hasattr(decision, "include_history")


def test_autopilot_tick_skips_duplicate_recent_query() -> None:
    first = plan_autopilot_search(
        event_name="PostToolUse",
        current_task="Fix pytest timeout in Windows harness.",
        tool_name="pytest",
        tool_result="TimeoutError: pytest failed on Windows.",
        is_error=True,
    )
    assert first.should_search is True
    assert first.query is not None

    second = plan_autopilot_search(
        event_name="PostToolUse",
        current_task="Fix pytest timeout in Windows harness.",
        tool_name="pytest",
        tool_result="TimeoutError: pytest failed on Windows.",
        is_error=True,
        recent_queries=[first.query],
    )

    assert second.should_search is False
    assert second.trigger == "tool_failure"
    assert second.reason == "duplicate_recent_search"


def test_mcp_autopilot_tick_executes_search_on_tool_failure(backend) -> None:
    source = backend.data_dir / "SOURCE.md"
    source.write_text("# Test source\n", encoding="utf-8")
    entry = KnowledgeEntry(
        project_name="demo",
        module_path=["testing"],
        title="Windows pytest timeout",
        statement=(
            "Disable embeddings and isolate USERPROFILE before running memory tests."
        ),
        verified_at=datetime.now(timezone.utc),
    )
    candidate = KnowledgeCandidate(
        project_name="demo",
        candidate_type="memory",
        statement=entry.statement,
    )
    asyncio.run(
        backend.structured_store.knowledge_store.apply_current_change(
            candidate_before=candidate,
            candidate_after=candidate.model_copy(update={"status": "assimilated"}),
            decision=AssimilationDecision(
                project_name="demo",
                candidate_id=candidate.id,
                disposition="add",
                canonical_truth_ids=[entry.id],
                reason="Test fixture.",
            ),
            added_entries=[entry],
            predecessor_entries=[],
            source_refs_by_entry={
                entry.id: [
                    ProjectKnowledgeSourceRef(
                        label=source.name,
                        target=source.resolve().as_uri(),
                        kind="repository",
                        digest="a" * 64,
                    )
                ]
            },
        )
    )
    asyncio.run(
        backend.structured_store.save_memory_entry(
            MemoryEntry(
                project_name="demo",
                category="decision",
                content="Ignore this obsolete pytest timeout instruction.",
                source="test",
                status="user_confirmed",
            )
        )
    )

    payload = tool_handlers.tool_autopilot_search_tick(
        event_name="PostToolUse",
        project_name="demo",
        current_task="Fix pytest timeout in Windows harness.",
        tool_name="pytest",
        tool_result={"stderr": "TimeoutError: pytest failed on Windows."},
        is_error=True,
    )

    assert payload["success"] is True
    assert payload["search_executed"] is True
    assert payload["decision"]["trigger"] == "tool_failure"
    assert len(payload["context_injection"]["memories"]) == 1
    assert "search" not in payload
    injection = payload["context_injection"]
    assert injection["detail"] == "candidates"
    assert entry.statement not in str(payload)
    assert "obsolete pytest timeout instruction" not in str(payload)
    assert injection["target"] == "next_context"
    assert injection["source_ids"] == []
    assert injection["record_outcome_call"] is None
    assert asyncio.run(backend.structured_store.query_retrieval_signals("demo", signal_type="search_hit")) == []
    candidate = injection["memories"][0]
    assert candidate["title"] == entry.title
    assert candidate["project_name"] == "demo"
    assert "statement" not in candidate
    full = tool_handlers.tool_search_memory(
        query=injection["query"], scope="all", detail="full",
        cursor=candidate["read_cursor"], _include_diagnostics=True,
    )
    assert full["detail"] == "full"
    assert full["memories"] == [{
        "title": entry.title, "statement": entry.statement, "project_name": "demo",
        "source": {"kind": "repository"},
    }]
    signals = asyncio.run(backend.structured_store.query_retrieval_signals("demo", signal_type="search_hit"))
    assert [signal.target_id for signal in signals] == [entry.id]
    assert full["record_outcome_call"]["tool"] == "record_context_outcome"
    feedback = full["record_outcome_call"]["arguments"]
    assert feedback["source_ids"] == [entry.id]
    assert feedback["retrieval_id"] == full["retrieval_id"]
    assert feedback["surface"] == "search_all"
    recorded = tool_handlers.tool_record_context_outcome(**feedback, outcome="used")
    assert recorded["success"] is True
    assert recorded["truth_mutated"] is False
    outcomes = asyncio.run(backend.structured_store.query_retrieval_signals("demo", signal_type="context_outcome"))
    assert [signal.target_id for signal in outcomes] == [entry.id]


def test_mcp_autopilot_tick_skips_session_start_even_with_recall_words(backend) -> None:
    payload = tool_handlers.tool_autopilot_search_tick(
        event_name="SessionStart",
        project_name="demo",
        current_task="Remember the previous convention.",
    )

    assert payload["success"] is True
    assert payload["search_executed"] is False
    assert payload["decision"]["trigger"] is None
    assert "wake" in payload["decision"]["reason"]
    assert payload["context_injection"] is None
    assert "why_this_result" not in payload


def test_autopilot_empty_search_is_not_an_error(backend) -> None:
    payload = tool_handlers.tool_autopilot_search_tick(
        event_name="tool_result", project_name="demo", is_error=True,
        tool_name="pytest", tool_result="TimeoutError",
    )
    assert payload["success"] is True
    assert payload["context_injection"]["status"] == "empty"
    assert payload["context_injection"]["memories"] == []
    assert payload["context_injection"]["record_outcome_call"] is None


def test_autopilot_search_unavailable_is_not_success(monkeypatch) -> None:
    from harness_mem.mcp import read_search_handlers

    monkeypatch.setattr(read_search_handlers, "tool_search_memory", lambda **_: {
        "status": "unavailable", "reason": "Current memory is unavailable", "memories": [],
    })
    payload = read_search_handlers.tool_autopilot_search_tick(
        event_name="tool_result", project_name="demo", is_error=True,
        tool_name="pytest", tool_result="TimeoutError",
    )
    assert payload["success"] is False
    assert payload["search_executed"] is True
    assert payload["context_injection"] is None
    assert payload["error"] == "Current memory is unavailable"

    monkeypatch.setattr(read_search_handlers, "tool_search_memory", lambda **_: {
        "status": "empty", "memories": [],
    })
    recovered = read_search_handlers.tool_autopilot_search_tick(
        event_name="tool_result", project_name="demo", is_error=True,
        tool_name="pytest", tool_result="TimeoutError",
    )
    assert recovered["success"] is True
    assert recovered["context_injection"]["status"] == "empty"


def test_autopilot_without_project_searches_all_current_memory(monkeypatch) -> None:
    from harness_mem.mcp import read_search_handlers

    calls = []

    def global_search(**kwargs):
        calls.append(kwargs)
        return {"status": "empty", "memories": []}

    monkeypatch.setattr(read_search_handlers, "tool_search_memory", global_search)
    payload = read_search_handlers.tool_autopilot_search_tick(
        event_name="tool_result", is_error=True,
        tool_name="pytest", tool_result="TimeoutError",
    )
    assert payload["success"] is True
    assert payload["search_executed"] is True
    assert len(calls) == 1
    assert calls[0]["scope"] == "all"
    assert calls[0]["project_name"] is None
