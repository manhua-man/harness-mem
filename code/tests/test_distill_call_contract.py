"""Writing guidance is projected from canonical input data only after full preparation."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harness_mem.mcp import distill_handlers, tool_handlers
from test_device_memory_flow import device as device


@pytest.fixture
def compact_source(monkeypatch):
    body = "Complete parser body without exchange boundaries. SOURCE-TAIL"
    backend = SimpleNamespace(verbatim_store=SimpleNamespace(get=AsyncMock(
        return_value=SimpleNamespace(raw_content=body, metadata={"source_revision": "revision"}),
    )))
    monkeypatch.setattr(distill_handlers, "_get_backend", lambda: backend)
    monkeypatch.setattr(distill_handlers, "_load_distill_exchange_windows", lambda *_, **__: [])
    return {
        "success": True, "project_name": "p", "distill_mode": "lossless_chunks",
        "distill_status": "reviewing", "distill_job_id": "job", "source_id": "source",
        "source_revision": "revision", "evidence_mode": "semantic",
        "expected_chunk_count": 1, "completed_chunk_count": 1,
        "semantic_evidence": {"output_exchange_count": 0},
    }


def test_full_source_keeps_evidence_without_template(compact_source):
    original = deepcopy(compact_source)
    result = distill_handlers._compact_prepare_result(compact_source)
    assert result["project_name"] == "p"
    assert "finalize_contract" not in result
    assert result["semantic_evidence"]["content"].endswith("SOURCE-TAIL")
    assert result["semantic_evidence"]["content_sha256"] == hashlib.sha256(
        result["semantic_evidence"]["content"].encode(),
    ).hexdigest()
    assert compact_source == original


@pytest.mark.parametrize("changes", [
    {"success": False},
    {"distill_status": "processing"},
    {"distill_status": "not_queued"},
    {"evidence_mode": "raw"},
    {"completed_chunk_count": 0},
    {"chunks": [{"chunk_id": "unfinished"}]},
    {"project_name": ""},
    {"distill_job_id": ""},
    {"semantic_evidence": None},
])
def test_not_ready_results_never_retain_a_stale_contract(compact_source, changes):
    result = distill_handlers._compact_prepare_result({
        **compact_source, **changes,
    })
    assert "finalize_contract" not in result


def test_discovery_and_outer_context_failure_have_no_contract():
    discovery = {"success": True, "prepared": False, "sessions": []}
    assert distill_handlers._compact_prepare_result(discovery) == discovery

    @distill_handlers._with_complete_response_budget
    def failed_prepare():
        return {"success": False, "error": "current context unavailable"}

    assert failed_prepare() == {"success": False, "error": "current context unavailable"}


def test_completed_readback_has_no_call_template(monkeypatch):
    import harness_mem.commands.distill_result as results

    backend = SimpleNamespace(transcript_store=SimpleNamespace(get_distill_job=lambda _: object()))
    monkeypatch.setattr(distill_handlers, "_get_backend", lambda: backend)
    monkeypatch.setattr(results, "current_distill_result", AsyncMock(return_value={
        "success": True, "distill_status": "completed", "knowledge_changes": [], "not_written": True,
    }))
    result = distill_handlers._compact_prepare_result({
        "success": True, "distill_status": "completed", "distill_job_id": "job",
        "finalize_contract": {"stale": True},
    })
    assert result["distill_status"] == "completed" and "finalize_contract" not in result


def test_prepare_contract_preserves_sources_context_and_leaves_knowledge_candidates_empty(device):
    backend, write = device
    user = "For future work, retain the complete source evidence. USER-TAIL"
    path = write("contract-only", user)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"type": "response_item", "payload": {
            "type": "message", "role": "assistant", "content": [{
                "type": "output_text", "text": "I propose a rotating review schedule for future work. ASSISTANT-TAIL",
            }],
        }}) + "\n")
    original = path.read_bytes()
    store = backend.structured_store.knowledge_store
    assert asyncio.run(store.list_entries("global")) == []
    assert asyncio.run(store.list_candidates("global")) == []
    full = tool_handlers.tool_prepare_session_distill(
        client="codex", scope="all", session_id="contract-only", detail_level="full",
    )
    context = [{"title": "Entire old title", "statement": "Whole old statement. " * 100,
                "project_name": "context-owner", "module": ["Unchanged module"]}]
    full.update(current_knowledge=context, continuation={"cursor": "unchanged"})
    before = deepcopy(full)
    packet = distill_handlers._compact_prepare_result(full)
    assert "finalize_contract" not in packet
    assert packet["current_knowledge"] == context
    assert packet["continuation"] == full["continuation"]
    for window in packet["semantic_decision_exchanges"]:
        assert hashlib.sha256(window["content"].encode()).hexdigest() == window["content_sha256"]
        old = next(item for item in full["semantic_decision_exchanges"] if item["exchange_index"] == window["exchange_index"])
        assert {key: window[key] for key in ("content", "content_sha256", "exchange_index")} == {
            key: old[key] for key in ("content", "content_sha256", "exchange_index")
        }
    assert user in packet["semantic_decision_exchanges"][0]["content"]
    assert "ASSISTANT-TAIL" in packet["semantic_decision_exchanges"][0]["content"]
    assert packet["semantic_decision_exchanges"][0]["preceding_assistant_messages"] == ["Understood."]
    assert full == before and path.read_bytes() == original
    assert asyncio.run(store.list_entries("global")) == []
    assert asyncio.run(store.list_candidates("global")) == []
    assert len(list(backend.transcript_store.list_distill_jobs())) == 1
