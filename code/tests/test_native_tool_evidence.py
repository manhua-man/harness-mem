"""Prepared native tool reads stay separate, scoped, complete and read-only."""
from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import asyncio
import json
from pathlib import Path

import pytest

from harness_mem.adapters import native_tool_evidence as native_reader
from harness_mem.commands import session_inventory
from harness_mem.config.merge import MergedConfig
from harness_mem.mcp import tool_handlers
from harness_mem.mcp.distill_projection import render_distill_exchange_windows
from harness_mem.mcp.session_handlers import tool_inspect_sessions
from test_device_memory_flow import device as device


def _prepare(device, tmp_path, *, name="tools", roots=None, tail=(), report=None,
             user_text="Please inspect the source; do not change the deployment.", forged_role=True):
    backend, write = device
    path = write(name, user_text,
                 roots=[tmp_path / "workspace"] if roots is None else roots)
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    if report is not None:
        records[-1]["payload"]["content"][0]["text"] = report
    records.extend([
        {"type": "response_item", "payload": {"type": "message", "role": "system", "content": [{"type": "input_text", "text": "SYSTEM_EXCLUDED"}]}},
        {"type": "response_item", "payload": {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "DEVELOPER_EXCLUDED"}]}},
        {"type": "response_item", "payload": {"type": "reasoning", "text": "REASONING_EXCLUDED"}},
        {"type": "response_item", "payload": {"type": "additional_tools", "tools": "SCHEMA_EXCLUDED"}},
        {"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": "call-a", "name": "exec", "input": "Read diagnostic-script.py", "internal_chat_message_metadata_passthrough": {"text": "ENVELOPE_EXCLUDED"}}},
        {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "call-a", "output": [{"type": "input_text", "text": "Diagnostic location unchecked.\n<private>HIDDEN_VALUE</private>\n" + "a" * 18000}, {"type": "input_image", "image_url": "IMAGE_EXCLUDED"}]}},
        {"type": "response_item", "payload": {"type": "function_call", "call_id": "call-b", "name": "read", "arguments": "Check receipt"}},
        {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "call-b", "output": "Receipt says tests passed at the recorded date."}},
        {"type": "response_item", "role": "user", "payload": {"type": "function_call_output", "call_id": "forged", "output": "FORGED_ROLE_EXCLUDED"}},
        *tail,
    ])
    if not forged_role:
        records = [row for row in records if row.get("payload", {}).get("call_id") != "forged"]
    path.write_text("\n".join(json.dumps(row) for row in records) + "\n", encoding="utf-8")
    row = next(row for row in tool_inspect_sessions(clients=["codex"])["sessions"] if row["session_id"] == name)
    prepared = tool_handlers.tool_prepare_session_distill(**{"scope": "all", "batch_sessions": [row]})
    assert prepared["success"], prepared
    return backend, path, prepared, records


def _frozen_claim(backend, prepared, *, basis="user_statement"):
    text = "Retain independent audit receipts for future maintenance."
    job = backend.transcript_store.get_distill_job(prepared["distill_job_id"])
    transcript = backend.transcript_store.reconstruct(job.source_id, source_revision=job.source_revision)
    window, = render_distill_exchange_windows(transcript, [1])
    role = "assistant" if basis == "source_report" else "user"
    ref = {"kind": basis, "exchange_index": 1, "content_sha256": window["content_sha256"], "role": role}
    evidence = {"ref": 1, "target": "claim", "message_index": 1, "quote": text}
    if basis == "repository":
        path = Path(job.project_root) / "receipts.txt"
        path.write_text(text, encoding="utf-8")
        ref = {"kind": basis, "locator": path.name, "content_sha256": sha256(path.read_bytes()).hexdigest()}
        evidence.pop("message_index")
    return {
        "project_name": job.project_name, "job_id": job.id,
        "memory_points": [{
            "content": text, "canonical_title": "Audit receipt retention", "topic_path": ["Maintenance"],
            "evidence_basis": basis, "verification_outcome": "verified", "verification_refs": [ref],
            "assimilation_disposition": "add", "review": {
                "support": "supported", "use": "reusable_knowledge" if basis != "user_statement" else "standing_decision",
                "reason": "The frozen authored source or current file supports this receipt retention rule.",
                "conditions": [], "undecided_state": None, "evidence": [evidence],
            },
        }],
        "semantic_review": {
            "session_summary": "The session establishes future independent audit receipt retention.",
            "final_user_request": text, "final_outcome": "The retention rule was reviewed.",
            "last_turn_status": "answered", "contradictions": [], "unfinished_work": [],
            "evidence_status": "partial", "promotion_decision": "promote",
        },
    }


@pytest.mark.parametrize("basis", ["user_statement", "source_report", "repository"])
@pytest.mark.parametrize("change", ["active", "append"])
def test_frozen_authored_claim_can_save_while_live_source_is_unavailable(
    device, tmp_path, monkeypatch, basis, change,
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    text = "Retain independent audit receipts for future maintenance."
    backend, path, prepared, _ = _prepare(
        device, tmp_path, report=text,
        user_text="Inspect the maintenance rule." if basis == "source_report" else text,
        forged_role=False,
    )
    request = _frozen_claim(backend, prepared, basis=basis)
    frozen = backend.transcript_store.reconstruct(prepared["source_id"], source_revision=prepared["source_revision"])
    if change == "active":
        monkeypatch.setattr(native_reader, "_probe_activity_lock", lambda *_: "active")
        monkeypatch.setattr("harness_mem.native_source_cleanup._probe_activity_lock", lambda *_: "active")
    else:
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "event_msg", "payload": {"type": "task_started"}}) + "\n")
    live_bytes = path.read_bytes()
    monkeypatch.setattr("harness_mem.native_source_cleanup._allowed_roots", lambda _: (path.parent,))
    saved = tool_handlers.tool_finalize_session_distill(**request)
    assert saved["success"] and saved.get("readback_verified"), json.dumps(saved, ensure_ascii=False)
    assert saved["native_evidence"]["status"] == "unavailable"
    assert saved["native_evidence"]["reason_codes"] == [
        "native_evidence_source_active" if change == "active" else "native_evidence_source_changed"
    ]
    assert backend.transcript_store.reconstruct(prepared["source_id"], source_revision=prepared["source_revision"]) == frozen
    entry, = asyncio.run(backend.structured_store.knowledge_store.list_entries(prepared["project_name"]))
    assert text in entry.statement
    # A saved snapshot never certifies deletion of the active or appended live source.
    cleaned = tool_handlers.tool_prepare_session_distill(
        batch_id=prepared["batch_id"], cleanup_processed=True, apply_cleanup=True,
    )
    assert not cleaned["success"] and cleaned["sessions"][0]["status"] == "retained", json.dumps(cleaned, ensure_ascii=False)
    assert path.read_bytes() == live_bytes


def test_active_native_operation_and_forged_frozen_quote_remain_rejected(device, tmp_path, monkeypatch):
    text = "Retain independent audit receipts for future maintenance."
    backend, _, prepared, _ = _prepare(device, tmp_path, report=text, user_text=text)
    request = _frozen_claim(backend, prepared)
    records = _read(backend, prepared, query="call-b")["native_evidence"]["content"]
    call, result = [json.loads(line) for line in records.splitlines()]
    monkeypatch.setattr(native_reader, "_probe_activity_lock", lambda *_: "active")
    point = request["memory_points"][0]
    point["review"]["operations"] = [{
        "ref": 1, "phrase": text, "observed_as": "inspection", "call_id": call["call_id"],
        "call_line": call["native_line"], "result_line": result["native_line"],
        "call_quote": "Check receipt", "result_quote": "Receipt says tests passed at the recorded date.",
    }]
    refused = tool_handlers.tool_finalize_session_distill(**request)
    assert not refused["success"] and refused["error"] == "native_evidence_source_active", refused
    point["review"].pop("operations")
    point["review"]["evidence"][0]["quote"] = "A forged receipt policy that was never stated."
    refused = tool_handlers.tool_finalize_session_distill(**request)
    assert not refused["success"] and "exact, uniquely located" in refused["error"], refused
    assert not asyncio.run(backend.structured_store.knowledge_store.list_entries(prepared["project_name"]))


def test_active_native_source_cannot_mask_capture_exclusion(device, tmp_path, monkeypatch):
    from types import SimpleNamespace

    backend, _, prepared, _ = _prepare(device, tmp_path)
    monkeypatch.setattr(native_reader, "_probe_activity_lock", lambda *_: "active")
    monkeypatch.setattr(native_reader, "decide_capture", lambda *args, **kwargs: SimpleNamespace(admitted=False))
    job = backend.transcript_store.get_distill_job(prepared["distill_job_id"])
    result = native_reader.native_tool_evidence(backend, job, include_records=True)
    assert result["reason_codes"] == ["native_evidence_source_excluded"]
    assert "records" not in result


def _binding(prepared):
    return {key: prepared["native_evidence"][key] for key in ("source_id", "source_revision", "native_sha256")}


def _read(backend, prepared, **updates):
    # These low-level probes change the selected connection during the read.
    # Exercise that exact connection instead of opening a fresh API operation.
    return tool_handlers.tool_prepare_session_distill(
        distill_job_id=prepared["distill_job_id"], native_evidence={**_binding(prepared), **updates}, run_ingest=False,
    )


def test_prepare_supplies_complete_paginated_native_tool_evidence_without_progress(device, tmp_path):
    backend, path, prepared, source_records = _prepare(device, tmp_path)
    locator = prepared["native_evidence"]
    assert locator["status"] == "available", locator
    assert not {"read", "review_questions"} & locator.keys()
    assert locator["record_count"] == 4
    before_source = path.read_bytes()
    before_jobs = [job.model_dump(mode="json") for job in backend.transcript_store.list_distill_jobs()]
    before_checkpoints = backend.transcript_store.list_distill_checkpoints(prepared["distill_job_id"])
    chunks, offset, digest = [], 0, None
    while True:
        response = _read(backend, prepared, offset=offset, page_chars=1600)
        assert response["success"] and response["processing_unchanged"]
        page = response["native_evidence"]
        assert page["revision_verified"]
        assert page["offset"] == offset and page["end"] - offset == len(page["content"])
        digest = digest or page["content_sha256"]
        assert page["content_sha256"] == digest
        chunks.append(page["content"])
        if page["next_offset"] is None:
            break
        offset = page["next_offset"]
    content = "".join(chunks)
    assert sha256(content.encode()).hexdigest() == digest
    rows = [json.loads(line) for line in content.splitlines()]
    assert len(rows) == 4
    for row in rows:
        original = source_records[row["native_line"] - 1]["payload"]
        assert original["call_id"] == row["call_id"] and original["type"] == row["type"]
    assert "Diagnostic location unchecked" in content
    assert "Receipt says tests passed" in content
    assert "HIDDEN_VALUE" not in content
    for excluded in ("SYSTEM", "DEVELOPER", "REASONING", "SCHEMA", "ENVELOPE", "IMAGE", "FORGED_ROLE"):
        assert excluded + "_EXCLUDED" not in content
    assert "Diagnostic location unchecked" not in json.dumps(prepared["semantic_decision_exchanges"])
    assert "not a user decision" in page["boundary"]
    assert path.read_bytes() == before_source
    assert [job.model_dump(mode="json") for job in backend.transcript_store.list_distill_jobs()] == before_jobs
    assert backend.transcript_store.list_distill_checkpoints(prepared["distill_job_id"]) == before_checkpoints
    assert tool_handlers.tool_search_memory(query="")["memories"] == []


def test_literal_query_locates_native_lines_without_exposing_path(device, tmp_path):
    backend, path, prepared, _ = _prepare(device, tmp_path)
    read = _read(backend, prepared, query="receipt", page_chars=200000)
    page = read["native_evidence"]
    assert read["success"] and page["complete"] and page["matching_records"] == 2
    assert "call-b" in page["content"] and "call-a" not in page["content"]
    assert str(path) not in json.dumps(prepared["native_evidence"])
    empty = _read(backend, prepared, query="nonexistent-marker")["native_evidence"]
    assert empty["content"] == "" and empty["matching_records"] == 0 and empty["complete"]


def test_manual_operation_requires_matching_typed_native_call_and_result(device, tmp_path):
    statement = "Diagnostic location unchecked."
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    reference = workspace / "diagnostic.txt"
    reference.write_text(statement, encoding="utf-8")
    backend, _, prepared, _ = _prepare(device, tmp_path, report=statement)
    observed = _read(backend, prepared, query="call-a", page_chars=200000)["native_evidence"]
    call, result = [json.loads(line) for line in observed["content"].splitlines()]
    operation = {
        "ref": 1, "phrase": statement, "observed_as": "interaction", "call_id": call["call_id"],
        "call_line": call["native_line"], "result_line": result["native_line"],
        "call_quote": "Read diagnostic-script.py", "result_quote": statement,
    }
    point = {
        "content": statement, "canonical_title": "Diagnostic location inspection",
        "topic_path": ["Diagnostics"], "assimilation_disposition": "add",
        "evidence_basis": "repository", "verification_outcome": "verified",
        "verification_refs": [{"kind": "repository", "locator": reference.name,
                               "content_sha256": sha256(reference.read_bytes()).hexdigest()}],
        "review": {"support": "supported", "use": "reusable_knowledge", "reason": "Review the actual diagnostics observation.",
                   "conditions": [], "undecided_state": None, "operations": [operation],
                   "evidence": [{"ref": 1, "target": "claim", "quote": statement}]},
    }
    args = {"project_name": prepared["project_name"], "job_id": prepared["distill_job_id"],
            "memory_points": [point], "semantic_review": {
                "session_summary": "A diagnostic review checked the location evidence.",
                "final_user_request": "Inspect without changing the deployment.",
                "final_outcome": statement, "last_turn_status": "answered",
                "contradictions": [], "unfinished_work": [], "evidence_status": "answered",
                "promotion_decision": "promote",
            }}
    refused = tool_handlers.tool_finalize_session_distill(**args)
    assert not refused["success"] and "no direct interaction" in refused["error"]
    assert tool_handlers.tool_search_memory(query="")["memories"] == []
    operation["observed_as"] = "inspection"
    operation["result_line"] = result["native_line"] + 2
    refused = tool_handlers.tool_finalize_session_distill(**args)
    assert not refused["success"] and "paired call and result" in refused["error"]
    operation["result_line"] = result["native_line"]
    saved = tool_handlers.tool_finalize_session_distill(**args)
    assert saved["success"] and saved.get("readback_verified"), saved
    store = backend.structured_store.knowledge_store
    row, = asyncio.run(store.list_entries(prepared["project_name"]))
    source, = asyncio.run(store.list_sources(row.id))
    binding = source.bindings[-1]
    assert binding.target == "operation" and binding.native_trace["observed_as"] == "inspection"
    assert binding.native_trace["result_line"] == result["native_line"]


def test_explicit_tool_quotes_bind_each_detail_and_detect_lost_content_on_replay(device, tmp_path, monkeypatch):
    validation = 'if (!validateImport(records)) throw new Error("Invalid import records format");'
    failure = "On failure, import records keeps the previous list."
    applicability = "Only when import records uses a local source does the rule apply."
    patch = "\n".join(["*** Begin Patch", validation, applicability, "*** End Patch"])
    receipt = "Patch applied to the test copy."
    unrelated = (
        "On failure, recover the recording from its backup. "
        "The import records workflow was inspected."
    )
    tail = (
        {"type": "response_item", "payload": {
            "type": "custom_tool_call", "call_id": "import-check", "name": "apply_patch", "input": patch}},
        {"type": "response_item", "payload": {
            "type": "custom_tool_call_output", "call_id": "import-check",
            "output": f"{receipt}\n{failure}\n{unrelated}"}},
        {"type": "response_item", "payload": {
            "type": "custom_tool_call_output", "call_id": "no-call", "output": "Import records failed to open."}},
    )
    report = "The import records workflow was inspected."
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    reference = workspace / "workflow.txt"
    reference.write_text(report, encoding="utf-8")
    backend, _, prepared, _ = _prepare(device, tmp_path, report=report, tail=tail)
    page = _read(backend, prepared, query="import-check")["native_evidence"]
    call, result = [json.loads(line) for line in page["content"].splitlines()]
    phrases = {
        validation: "Import rejects invalid record structure",
        failure: "A failed import keeps the old list",
        applicability: "This behavior applies to the local import path",
    }
    operations = [{
        "call_id": call["call_id"], "call_line": call["native_line"], "result_line": result["native_line"],
        "ref": 1, "phrase": phrase, "observed_as": "inspection",
        "call_quote": quote if quote in call["text"] else "*** Begin Patch",
        "result_quote": quote if quote in result["text"] else receipt,
    } for quote, phrase in phrases.items()]
    point = {
        "content": report, "canonical_title": "Import records workflow", "topic_path": ["Import"],
        "assimilation_disposition": "add", "evidence_basis": "repository",
        "verification_outcome": "verified",
        "verification_refs": [{"kind": "repository", "locator": reference.name,
                               "content_sha256": sha256(reference.read_bytes()).hexdigest()}],
        "review": {"support": "supported", "use": "reusable_knowledge",
                   "reason": "Check the implementation from the native records.",
                   "conditions": [], "undecided_state": None,
                   "evidence": [{"ref": 1, "target": "claim", "quote": report}],
                   "operations": operations},
    }
    request = {
        "project_name": prepared["project_name"], "job_id": prepared["distill_job_id"],
        "memory_points": [point], "semantic_review": {
            "session_summary": report, "final_user_request": "Review import records.",
            "final_outcome": report, "last_turn_status": "answered",
            "contradictions": [], "unfinished_work": [], "evidence_status": "answered",
            "promotion_decision": "promote",
        },
    }
    rejected = tool_handlers.tool_finalize_session_distill(**request)
    assert "submitted claim phrase" in rejected["error"], rejected
    assert tool_handlers.tool_search_memory(query="")["memories"] == []

    point["content"] = ". ".join(phrases.values()) + "."
    saved = tool_handlers.tool_finalize_session_distill(**request)
    assert saved["success"] and saved["readback_verified"], saved
    row, = saved["knowledge_changes"]
    assert all(phrase in row["statement"] for phrase in phrases.values())
    store = backend.structured_store.knowledge_store
    established, = asyncio.run(store.list_entries(prepared["project_name"]))
    source, = asyncio.run(store.list_sources(established.id))
    native_bindings = [binding for binding in source.bindings if binding.target == "operation"]
    assert {b.target_sha256 for b in native_bindings} == {
        sha256(phrase.encode()).hexdigest() for phrase in phrases.values()
    }

    # A readable row can still have lost a reviewed clause. Simulate both
    # read paths seeing that shortened row, then replay the completed request.
    shortened = established.model_copy(update={
        "statement": established.statement.replace(phrases[failure], "Import failed"),
    })

    async def persisted_entry(*args, **kwargs):
        return shortened

    async def searchable_entries(*args, **kwargs):
        return [shortened]

    monkeypatch.setattr(store, "get_entry", persisted_entry)
    monkeypatch.setattr("harness_mem.read_knowledge.search_current_knowledge", searchable_entries)
    replayed = tool_handlers.tool_finalize_session_distill(**request)
    assert not replayed["success"]
    assert replayed["reason_codes"] == ["reviewed_source_detail_missing_from_current_knowledge"]


def test_bound_user_evidence_can_support_an_attributed_report_and_resume_deferred_points(device, tmp_path):
    from harness_mem.commands.evidence_admission import validate_knowledge_sources

    report = "The read-only deployment audit records the staging manifest."
    user_text = "Please inspect the source; do not change the deployment."
    backend, write = device
    root = tmp_path / "workspace"
    root.mkdir()
    path = write("mixed", user_text, roots=[root])
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    records[0]["payload"].update(timestamp="2025-05-03T12:00:00Z", cwd=str(root))
    records[-1]["payload"]["content"][0]["text"] = report
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
    row, = tool_inspect_sessions(clients=["codex"])["sessions"]
    prepared = tool_handlers.tool_prepare_session_distill(**{"scope": "all", "batch_sessions": [row]})
    assert prepared["success"], prepared
    original = path.read_bytes()
    exchange = prepared["semantic_decision_exchanges"][0]
    refs = [
        {"kind": kind, "role": role, "exchange_index": 1, "content_sha256": exchange["content_sha256"]}
        for kind, role in (("source_report", "assistant"), ("user_statement", "user"))
    ]
    point = {
        "content": report, "canonical_title": "Staging manifest audit", "topic_path": ["Deployment"],
        "assimilation_disposition": "add", "evidence_basis": "source_report",
        "verification_outcome": "verified", "verification_refs": refs,
        "review": {"support": "supported", "use": "reusable_knowledge",
                   "reason": "Keep the attributed audit with the original inspection scope.",
                   "conditions": [], "undecided_state": None,
                   "evidence": [{"ref": i, "target": "claim", "message_index": 1, "quote": text}
                                for i, text in enumerate((report, user_text), 1)]},
    }
    todo = {**point, "content": user_text, "canonical_title": "Read-only deployment request",
            "evidence_basis": "user_statement", "verification_refs": refs[1:]}
    todo = {**todo, "review": {**point["review"], "use": "standing_decision",
                              "evidence": [{"ref": 1, "target": "claim", "message_index": 1, "quote": user_text}]}}
    waiting = {key: value for key, value in todo.items() if key != "review"}
    waiting.update(assimilation_disposition="defer", verification_outcome="unverified",
                   assimilation_reason="Check the scope of the retained request.")
    review = {"session_summary": report, "final_user_request": user_text,
              "final_outcome": report, "last_turn_status": "answered",
              "contradictions": [], "unfinished_work": [], "evidence_status": "answered",
              "promotion_decision": "promote"}
    args = {"project_name": prepared["project_name"], "job_id": prepared["distill_job_id"],
            "memory_points": [point, waiting], "semantic_review": review}

    wrong = deepcopy(args)
    wrong["memory_points"][0]["review"]["evidence"][1]["quote"] = "The assistant approved a deployment."
    rejected = tool_handlers.tool_finalize_session_distill(**wrong)
    assert not rejected["success"] and "exact" in rejected["error"]
    assert tool_handlers.tool_search_memory(query="")["memories"] == []

    first = tool_handlers.tool_finalize_session_distill(**args)
    assert first["success"] and first["organization_status"] == "partial", json.dumps(first, ensure_ascii=False)
    assert [row["title"] for row in first["knowledge_changes"]] == [point["canonical_title"]], first
    store = backend.structured_store.knowledge_store
    entry, = asyncio.run(store.list_entries(prepared["project_name"]))
    assert entry.source_report.speaker == "assistant" and entry.source_report.exchange_indexes == [1]
    sources = asyncio.run(store.list_sources(entry.id))
    assert {source.source_kind for source in sources} == {"source_report", "user_statement"}
    assert asyncio.run(validate_knowledge_sources(backend, project_name=entry.project_name, sources=sources,
                                                 project_root=tmp_path / "workspace")).verification_outcome == "verified"

    resume = first["resume_deferred"]["arguments"]
    reopened = tool_handlers.tool_prepare_session_distill(**resume)
    assert reopened["success"] and reopened["distill_status"] == "reviewing", reopened
    assert reopened["source_revision"] == prepared["source_revision"]
    assert reopened["distill_job_id"] != prepared["distill_job_id"]
    assert reopened["deferred_review"]["pending"]
    reopened_again = tool_handlers.tool_prepare_session_distill(**resume)
    assert reopened_again["distill_job_id"] == reopened["distill_job_id"]
    again = {**args, "job_id": reopened["distill_job_id"], "memory_points": [point, todo]}
    duplicate = tool_handlers.tool_finalize_session_distill(**again)
    assert not duplicate["success"] and "already saved" in duplicate["error"]

    continued = tool_handlers.tool_finalize_session_distill(**{**again, "memory_points": [todo]})
    assert continued["success"] and continued["organization_status"] == "completed", continued
    assert continued["readback_verified"] and continued["knowledge_changes"][0]["title"] == todo["canonical_title"]
    assert {row.id for row in asyncio.run(store.list_entries(entry.project_name))} >= {entry.id}
    assert len(asyncio.run(store.list_entries(entry.project_name))) == 2
    assert path.read_bytes() == original


@pytest.mark.parametrize("field", ["source_id", "source_revision", "native_sha256"])
def test_wrong_revision_binding_is_rejected(device, tmp_path, field):
    backend, _, prepared, _ = _prepare(device, tmp_path)
    result = _read(backend, prepared, **{field: "0" * 64})
    assert not result["success"]
    assert result["native_evidence"]["reason_codes"] == ["native_evidence_request_binding_mismatch"]
    assert "content" not in result["native_evidence"]


def test_another_job_or_project_cannot_reuse_a_read_call(device, tmp_path):
    backend, _, first, _ = _prepare(device, tmp_path, name="first")
    _, _, second, _ = _prepare(device, tmp_path, name="second")
    result = tool_handlers.tool_prepare_session_distill(
        distill_job_id=second["distill_job_id"], native_evidence=_binding(first), run_ingest=False,
    )
    assert not result["success"]
    result = tool_handlers.tool_prepare_session_distill(
        distill_job_id=first["distill_job_id"], native_evidence=_binding(first), run_ingest=False,
        project_root=str(tmp_path / "other"),
    )
    assert not result["success"]


@pytest.mark.parametrize("change", ["append", "delete", "policy", "active", "unknown_liveness", "task_active"])
def test_every_page_revalidates_native_source(device, tmp_path, monkeypatch, change):
    backend, path, prepared, _ = _prepare(device, tmp_path)
    assert _read(backend, prepared)["success"]
    if change == "append":
        path.write_bytes(path.read_bytes() + b"\n")
    elif change == "delete":
        path.unlink()
    elif change == "policy":
        monkeypatch.setattr(session_inventory, "load_merged_config", lambda *_: MergedConfig(capture_enabled=False))
    elif change == "task_active":
        monkeypatch.setattr(native_reader, "_probe_codex_task_activity", lambda *_: "active")
    else:
        monkeypatch.setattr(native_reader, "_probe_activity_lock", lambda *_: "active" if change == "active" else "unknown")
    result = _read(backend, prepared, offset=16000)
    assert not result["success"] and result["native_evidence"]["status"] == "unavailable"
    assert "content" not in result["native_evidence"]
    job = backend.transcript_store.get_distill_job(prepared["distill_job_id"])
    fresh = native_reader.native_tool_evidence(backend, job)
    assert fresh["status"] == "unavailable" and "read" not in fresh


@pytest.mark.parametrize("roots", [[], ["other-a", "other-b"]])
def test_unknown_or_ambiguous_owner_never_gets_a_native_locator(device, tmp_path, roots):
    _, _, prepared, _ = _prepare(device, tmp_path, roots=[tmp_path / value for value in roots])
    assert prepared["native_evidence"]["status"] == "unavailable"
    assert prepared["native_evidence"]["reason_codes"] == ["native_evidence_project_unproved"]
    assert "read" not in prepared["native_evidence"]


def test_unfinished_native_task_is_not_offered_as_completed_evidence(device, tmp_path):
    _, _, prepared, _ = _prepare(device, tmp_path, tail=[{"type": "event_msg", "payload": {"type": "task_started"}}])
    assert prepared["native_evidence"]["reason_codes"] == ["native_evidence_source_active"]


def test_native_read_cannot_also_advance_or_clean_batch(device, tmp_path):
    backend, _, prepared, _ = _prepare(device, tmp_path)
    result = tool_handlers.tool_prepare_session_distill(
        distill_job_id=prepared["distill_job_id"], native_evidence=_binding(prepared), run_ingest=False,
        batch_id=prepared["batch_id"], cleanup_processed=True, apply_cleanup=True,
    )
    assert not result["success"]


def test_source_change_during_projection_returns_no_partial_material(device, tmp_path, monkeypatch):
    backend, path, prepared, _ = _prepare(device, tmp_path)
    original = native_reader._tool_records
    def mutate(records, *, private_tags):
        result = original(records, private_tags=private_tags)
        path.write_bytes(path.read_bytes() + b"\n")
        return result
    monkeypatch.setattr(native_reader, "_tool_records", mutate)
    result = _read(backend, prepared)
    assert result["native_evidence"]["reason_codes"] == ["native_evidence_source_changed"]
    assert "content" not in result["native_evidence"]


@pytest.mark.parametrize("owner,field,value", [
    ("get_source", "source_revision", "sha256:changed"),
    ("get_source", "project_root", "C:/another-root"),
    ("get_revision", "project_name", "another-project"),
    ("get_distill_job", "source_revision", "sha256:changed"),
])
def test_ledger_binding_change_during_read_returns_no_material(device, tmp_path, monkeypatch, owner, field, value):
    backend, _, prepared, _ = _prepare(device, tmp_path)
    original_projection = native_reader._tool_records
    original_read = getattr(backend.transcript_store, owner)
    def mutate_binding(records, *, private_tags):
        output = original_projection(records, private_tags=private_tags)
        monkeypatch.setattr(backend.transcript_store, owner,
                            lambda *args, **kwargs: original_read(*args, **kwargs).model_copy(update={field: value}))
        return output
    monkeypatch.setattr(native_reader, "_tool_records", mutate_binding)
    result = _read(backend, prepared)
    assert not result["success"]
    assert result["native_evidence"]["reason_codes"] == ["native_evidence_binding_changed"]
    assert "content" not in result["native_evidence"]
