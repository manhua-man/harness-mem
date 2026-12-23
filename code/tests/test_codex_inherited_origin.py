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


_CHILD = "01900000-0000-7000-8000-000000000001"
_TURN = "01900000-0001-7000-8000-000000000002"
_OLDER = "01899999-0000-7000-8000-000000000003"


def _historical(root, layout):
    base = _rollout(root)
    head = base[0]["payload"]
    head["id"] = _CHILD
    marker = base[5]
    marker["payload"]["thread_id"] = _CHILD
    task = {"type": "event_msg", "payload": {"type": "task_started", "turn_id": _TURN}}
    context = {"type": "turn_context", "payload": {"turn_id": _TURN, "cwd": str(root)}}
    complete = {"type": "event_msg", "payload": {
        "type": "item_completed", "turn_id": _TURN, "thread_id": _CHILD, "item": {"type": "Reasoning"},
    }}
    local = [task, context, *base[7:9], complete, base[9]]
    # These copies really can bear the child's ID. An item/thread match alone is unsafe.
    prefix = [
        {"type": "event_msg", "payload": {"type": "task_started", "turn_id": _OLDER}},
        *base[2:5],
        {"type": "event_msg", "payload": {
            "type": "item_completed", "turn_id": _OLDER, "thread_id": _CHILD,
            "item": {"type": "UserMessage", "content": [{"type": "text", "text": "PARENT_REQUEST"}]},
        }},
    ]
    if layout in {"plain", "old-fork"}:
        head["session_id"] = _CHILD
        del head["agent_path"]
        complete["payload"]["item"] = {"type": "UserMessage",
                                        "content": [{"type": "text", "text": "CHILD_TASK"}]}
        local[2:4] = [{"type": "response_item", "payload": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": "CHILD_TASK"}],
        }}]
    if layout == "plain":
        del head["forked_from_id"]
        prefix = []
    elif layout == "compact":
        prefix[0]["payload"]["turn_id"] = "rollout-2"
        prefix.insert(0, {"type": "compacted", "payload": {}})
    elif layout == "no-thread":
        del marker["payload"]["thread_id"]
        prefix.insert(0, base[1])
    marked = layout in {"no-thread", "no-parent-header"}
    rows = [base[0], *prefix, *([marker] if marked else []), *local]
    head["subagent_history_start_ordinal"] = 1 + len(prefix) if marked else len(rows)
    for n, row in enumerate(rows):
        row["ordinal"] = n
    return rows


@pytest.mark.parametrize("layout", ["plain", "old-fork", "compact", "no-thread", "no-parent-header"])
def test_historical_child_cut_shared_by_capture_and_search(tmp_path, monkeypatch, layout):
    from harness_mem.adapters.source_inspection import structured_roots
    from harness_mem.search import search
    from harness_mem.search.history import _records

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    rows = _historical(tmp_path, layout)
    path = _write(tmp_path, rows, compressed=True)
    before = path.read_bytes()
    cut = codex_history_start(rows)
    assert cut == codex_history_start(_records(path)) and cut > 0
    assert set(structured_roots(rows, "codex")) == {str(tmp_path)}
    meta, turns = parse_codex_archive_jsonl_session(path)
    assert meta["codex_session_origin"] == {"kind": "delegated", "parent_thread_id": "parent"}
    text = render_codex_conversation(turns)
    assert "CHILD_TASK" in text and "CHILD_REPORT" in text and "PARENT_" not in text
    hit, = search("CHILD_REPORT", mode="history")["history"]
    assert hit["session_id"] == _CHILD and hit["origin"] == "delegated"
    full = search("CHILD_REPORT", mode="history", detail="full", read_cursor=hit["read_cursor"])
    assert "PARENT_" not in str(full) and "HIDDEN" not in str(full)
    assert path.read_bytes() == before


@pytest.mark.parametrize("layout,problem", [
    ("old-fork", "undated-prefix"), ("old-fork", "newer-prefix"), ("old-fork", "different-body"),
    ("old-fork", "ordinal"), ("plain", "context"), ("compact", "recipient"), ("compact", "self"),
    ("compact", "prefix-input"), ("compact", "follow-up"), ("compact", "missing-completion"), ("no-thread", "wrong-turn"),
    ("no-thread", "foreign-marker"), ("no-parent-header", "missing-fork"),
    ("no-parent-header", "foreign-completion"),
])
def test_unproven_legacy_task_is_never_imported(tmp_path, layout, problem):
    rows = _historical(tmp_path, layout)
    header = rows[0]["payload"]
    if problem == "undated-prefix":
        rows[1]["payload"]["turn_id"] = "old-unknown"
    elif problem == "newer-prefix":
        rows[1]["payload"]["turn_id"] = _TURN
    elif problem == "different-body":
        rows[-2]["payload"]["item"]["content"][0]["text"] = "PARENT_REQUEST"
    elif problem == "ordinal":
        rows[2]["ordinal"] += 1
    elif problem == "context":
        rows[2]["payload"]["turn_id"] = _OLDER
    elif problem == "recipient":
        rows[-3]["payload"]["recipient"] = "/root/sibling"
    elif problem == "self":
        rows[-3]["payload"]["author"] = "/root/child"
    elif problem == "prefix-input":
        rows[-4] = {"ordinal": rows[-4]["ordinal"], "type": "response_item", "payload": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": "PARENT_REQUEST"}],
        }}
    elif problem == "follow-up":
        rows[-3]["payload"]["content"][0]["text"] = "Message Type: MESSAGE\nNot a new assignment"
    elif problem == "missing-completion":
        rows[-2]["payload"]["type"] = "task_complete"
    elif problem == "wrong-turn":
        rows[-2]["payload"]["turn_id"] = _OLDER
    elif problem == "foreign-marker":
        rows[header["subagent_history_start_ordinal"]]["payload"]["thread_id"] = "parent"
    elif problem == "missing-fork":
        del header["forked_from_id"]
    else:
        rows[-2]["payload"]["thread_id"] = "parent"
    path = _write(tmp_path, rows)
    issues = []
    _, turns = parse_codex_archive_jsonl_session(path, issues=issues)
    assert not turns and issues[0]["code"] == "codex_unverified_inherited_history"
    from harness_mem.search.history import _records

    with pytest.raises(ValueError, match="codex_unverified_inherited_history"):
        codex_history_start(_records(path))
