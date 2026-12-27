"""Bind completed desktop commands to their own line in a disposable rollout."""
from __future__ import annotations

import asyncio
from hashlib import sha256
import json

from harness_mem.adapters.native_tool_evidence import _tool_records, paired_tool_records
from harness_mem.agent_runtime import agent_backend
from harness_mem.distill import LegacyDistill as Distill
from test_authored_distill import _message, _open, _rewrite
from test_compressed_codex_evidence import PERIOD, _write, archive as archive


def _event(key, output, *, thread="local", **fields):
    return {"timestamp": PERIOD, "type": "event_msg", "payload": {
        "type": "item_completed", "thread_id": thread, "item": {
            "type": "CommandExecution", "id": key, "command": ["cargo", "test", "--locked"],
            "aggregated_output": output, "status": "completed", "exit_code": 0, **fields,
        },
    }}


def test_find_save_and_reopen_same_line_command_results(archive):
    path, _ = archive
    report = "The tests passed and the ribbon completed at 98.5%."
    output = "test result: ok. 24 passed; 0 failed\r\n"
    probe = '{"pull":0.985,"progress":100,"phase":"solved"}'
    raw = _write(path, delegated=True)
    first = len(raw.splitlines()) + 1
    _rewrite(path, raw, _event("exec-tests", output),
             _event("exec-probe", probe, command=["pwsh.exe", "-Command", "node inspect.js"]),
             _message("assistant", report))
    digest = sha256(path.read_bytes()).hexdigest()
    d = Distill()
    page = _open(d)
    assert "24 passed" not in page["text"] and report in page["text"]
    assert not d.find(page, "98.5%", where="tools")["matches"]
    test, = d.find(page, "24 passed", where="tools")["matches"]
    assert test["call"] == "cargo test --locked" and test["result"] == output
    assert test["native_item_type"] == "CommandExecution" and test["exit_code"] == 0
    probe_row, = d.find(page, "0.985", where="tools")["matches"]
    assert probe_row["result"] == probe and probe_row["choice"] != test["choice"]
    op = {"result": "24 passed", "for": "tests passed", "as": "execution", "call": "cargo test"}
    note = {"title": "Ribbon test result", "text": report, "quote": [
        report, op, {"result": probe, "for": "completed at 98.5%", "choice": probe_row["choice"]},
    ]}
    op["choice"] = probe_row["choice"]
    assert d.save(page, [note])["error"] == "needs_review"
    op["choice"] = test["choice"]
    result = Distill().save(page, [note])
    assert result["success"] and result["readback_verified"], result
    assert Distill().save(page, [note])["idempotent_replay"]
    with agent_backend(d.data_dir) as backend:
        store = backend.structured_store.knowledge_store
        entry, = asyncio.run(store.list_entries(page["project"]))
        source, = asyncio.run(store.list_sources(entry.id))
        operations = [binding for binding in source.bindings if binding.target == "operation"]
        assert len(operations) == 2
        for line, binding, quote in zip((first, first + 1), operations, ("24 passed", probe)):
            trace = binding.native_trace
            assert trace["native_sha256"] == digest
            assert trace["call_line"] == trace["result_line"] == line
            assert trace["native_item_type"] == "CommandExecution"
            assert trace["status"] == "completed" and trace["exit_code"] == 0
            assert binding.quote_sha256 == sha256(quote.encode()).hexdigest()
        assert operations[0].start == output.index("24 passed")
        assert operations[0].native_trace["observed_as"] == "execution"
        assert operations[1].native_trace["observed_as"] == "inspection"


def test_ineligible_events_and_ambiguous_ids_do_not_supply_evidence(archive):
    path, _ = archive
    failed = _event("failed", "build failed: <private>secret</private>",
                    status="failed", exit_code=1, command=["pytest", "<private>token</private>"])
    _rewrite(path, _write(path), failed, failed,
             _event("agent", "excluded", type="AgentMessage"),
             _event("unrelated", "excluded", thread="parent"),
             _event("role", "excluded", role="user"),
             _event("pending", "excluded", status="in_progress"),
             _event("empty", "excluded", command=[]),
             _event("missing", None), _event("", "excluded"),
             _event("ambiguous", "excluded one"), _event("ambiguous", "excluded two"))
    d = Distill()
    page = _open(d)
    assert not d.find(page, "excluded", where="tools")["matches"]
    match, = d.find(page, "build failed", where="tools")["matches"]
    assert match["status"] == "failed" and match["exit_code"] == 1
    assert "secret" not in str(match) and "token" not in str(match)


def test_wrapper_mirrors_are_distinct_from_repeated_commands_and_truncated_results():
    output = 'verified "branch"\n'
    rows = [
        {"type": "response_item", "payload": {"type": "custom_tool_call", "name": "exec",
                                               "call_id": "wrapper", "input": "Run checks"}},
        _event("mirrored", output),
        _event("truncated", "more details from another check"),
        {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "wrapper",
                                               "output": json.dumps({"output": output})}},
        _event("wrapper", output), _event("retry", output),
    ]
    header = {"type": "session_meta", "payload": {"id": "local"}}
    records = _tool_records(list(enumerate([header, *rows], 1)), private_tags=True)
    pairs = paired_tool_records(records)
    assert list(pairs) == ["wrapper", "truncated", "retry"]
    assert pairs["wrapper"][0]["native_line"] == 2 and pairs["wrapper"][1]["native_line"] == 5
    call, result = pairs["truncated"]
    assert not paired_tool_records([call, dict(result, native_line=5)])
    assert not paired_tool_records([dict(call, native_item_type=None), result])
    call, result = pairs["wrapper"]
    assert not paired_tool_records([call, dict(result, native_line=2)])
    assert not paired_tool_records([call, dict(result, type="function_call_output")])
