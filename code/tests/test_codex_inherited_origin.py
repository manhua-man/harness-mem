"""Codex Desktop rollouts can contain a copy of the parent before the first child turn."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
import zstandard

from harness_mem.adapters.codex.adapter import CodexAdapter
from harness_mem.adapters.parser import parse_codex_archive_jsonl_session, render_codex_conversation
from harness_mem.adapters.source_inspection import inspect_native_source
from harness_mem.adapters.source_metadata import (
    HEADER_BYTES, codex_history_start, codex_session_origin, read_jsonl_metadata,
)
from harness_mem.commands.evidence_admission import validate_candidate_evidence
from harness_mem.config.merge import MergedConfig
from harness_mem.core.schemas import EvidenceRef
from harness_mem.mcp.distill_projection import render_distill_exchange_windows
from harness_mem.storage.local_memory_backend import LocalMemoryBackend


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.setenv("HARNESS_MEM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HARNESS_MEM_DISABLE_EMBEDDINGS", "1")


def _rollout(root):
    return [
        {"type": "session_meta", "payload": {
            "id": "child", "session_id": "parent", "cwd": str(root), "timestamp": "2026-01-02T12:00:00Z",
            "source": {"subagent": {"thread_spawn": {"parent_thread_id": "parent"}}},
            "agent_path": "/root/child", "thread_source": "subagent",
            "parent_thread_id": "parent", "forked_from_id": "parent", "subagent_history_start_ordinal": 5,
        }},
        {"type": "session_meta", "payload": {
            "id": "parent", "source": "vscode", "cwd": str(root / "other"), "timestamp": "2025-12-01T11:00:00Z",
        }},
        {"type": "turn_context", "payload": {"cwd": str(root / "other")}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": "PARENT_REQUEST"}},
        {"type": "event_msg", "payload": {"type": "agent_message", "phase": "final_answer",
                                          "message": "PARENT_REPLY"}},
        {"type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_id": "child"}},
        {"type": "turn_context", "payload": {"cwd": str(root)}},
        {"type": "inter_agent_communication_metadata", "payload": {"trigger_turn": True}},
        {"type": "response_item", "payload": {
            "type": "agent_message", "author": "/root", "recipient": "/root/child",
            "content": [{"type": "input_text", "text": "Message Type: NEW_TASK\nSender: /root\nPayload:\nCHILD_TASK"},
                        {"type": "encrypted_content", "encrypted_content": "HIDDEN"}],
        }},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": "CHILD_REPORT"}]}},
    ]


def _write(root, records, compressed=False):
    path = root / "archived_sessions" / ("rollout-child.jsonl.zst" if compressed else "rollout-child.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    data = "".join(json.dumps(record) + "\n" for record in records).encode()
    path.write_bytes(zstandard.ZstdCompressor().compress(data) if compressed else data)
    return path


@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.parametrize("large_header", [False, True])
def test_discovery_and_capture_belong_to_child(tmp_path, compressed, large_header):
    records = _rollout(tmp_path)
    if large_header:
        records[0]["payload"]["base_instructions"] = "x" * (HEADER_BYTES + 200)
    path = _write(tmp_path, records, compressed)
    expected = {"kind": "delegated", "parent_thread_id": "parent"}
    roots, header = read_jsonl_metadata(path, client="codex")
    assert roots == [str(tmp_path)]
    assert header["id"] == "child" and header["codex_session_origin"] == expected
    assert "base_instructions" not in header
    assert codex_history_start(records) == 5
    assert codex_session_origin(iter(records)) == expected
    meta, turns = parse_codex_archive_jsonl_session(path)
    assert meta["native_session_id"] == meta["session_id"] == "child"
    assert meta["cwd"] == str(tmp_path)
    assert meta["start_timestamp"] == records[0]["payload"]["timestamp"]
    assert meta["codex_session_origin"] == expected
    text = render_codex_conversation(turns)
    assert "CHILD_TASK" in text and "CHILD_REPORT" in text
    assert "PARENT_" not in text and "HIDDEN" not in text
    adapter = CodexAdapter(None, sessions_dir=tmp_path / "sessions", archive_dir=path.parent, scope="all")
    row = adapter.list_session_metadata()[0]
    native = inspect_native_source(adapter, "codex", row, project_root=tmp_path, config=MergedConfig())
    assert native.session_id == "child" and native.ownership == "project"
    assert native.text == text and native.codex_session_origin == expected


@pytest.mark.parametrize("problem", ["missing", "parent", "cut", "outside", "marker", "extra", "unrelated"])
def test_unproven_history_never_renders_parent_as_child(tmp_path, problem):
    records = _rollout(tmp_path)
    header = records[0]["payload"]
    if problem == "missing":
        del header["subagent_history_start_ordinal"]
    elif problem == "parent":
        header["parent_thread_id"] = "other"
    elif problem == "cut":
        header["subagent_history_start_ordinal"] = 3
    elif problem == "outside":
        header["subagent_history_start_ordinal"] = 100
    elif problem == "marker":
        records[5]["payload"]["thread_id"] = "parent"
    elif problem == "extra":
        records.append(records[1])
    else:
        records[1]["payload"]["id"] = "other"
    with pytest.raises(ValueError, match="unverified_inherited_history"):
        codex_history_start(records)
    issues = []
    meta, turns = parse_codex_archive_jsonl_session(_write(tmp_path, records), issues=issues)
    assert meta["native_session_id"] == meta["session_id"] == "child"
    assert meta["codex_session_origin"] == {"kind": "declared_unknown"}
    assert not turns and issues[0]["level"] == "error"


@pytest.mark.parametrize("primary", [True, False])
def test_agent_envelope_is_not_accepted_in_wrong_thread(tmp_path, primary):
    records = _rollout(tmp_path)
    if primary:
        records = [records[1], *records[6:]]
        records[0]["payload"]["agent_path"] = "/root/child"
    else:
        records[8]["payload"]["recipient"] = "/root/other"
    meta, turns = parse_codex_archive_jsonl_session(_write(tmp_path, records))
    assert "CHILD_TASK" not in render_codex_conversation(turns)


def test_delegated_task_cannot_be_used_as_human_evidence(tmp_path):
    async def check():
        records = _rollout(tmp_path)
        path = _write(tmp_path, records)
        backend = LocalMemoryBackend(tmp_path / "data")
        await backend.init()
        try:
            adapter = CodexAdapter(backend, sessions_dir=tmp_path / "sessions", archive_dir=path.parent,
                                   project_root=tmp_path)
            result = await adapter.sync_session(path, "child", project_name="demo")
            assert result.source.session_id == "child"
            rendering = backend.transcript_store.reconstruct(result.source.id)
            assert "PARENT_" not in rendering and "CHILD_TASK" in rendering
            window = render_distill_exchange_windows(rendering, [1])[0]
            subject = SimpleNamespace(project_name="demo", distill_job_id=result.distill_job_id,
                evidence_basis="user_statement", verification_outcome="verified",
                verification_refs=[EvidenceRef(kind="user_statement", role="user", exchange_index=1,
                                               content_sha256=window["content_sha256"])])
            verdict = await validate_candidate_evidence(backend, subject)
            assert verdict.verification_outcome == "unverified"
            assert "user_statement_role_mismatch" in verdict.reason_codes
        finally:
            await backend.close()
    asyncio.run(check())
