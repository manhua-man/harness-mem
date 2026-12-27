from copy import deepcopy

import pytest

from harness_mem.commands.session_inventory import completion_proven
from harness_mem.distill import LegacyDistill as Distill
from harness_mem.storage.manual_batch_store import ManualBatchStore
from test_manual_session_flow import manual_fixture as manual_fixture


def _job(packet):
    return packet["page"].rsplit(":", 2)[1]


@pytest.mark.parametrize("scope", ["project", "all"])
def test_saved_handoff_advances_to_next_session_after_restart(manual_fixture, scope):
    backend, root, write = manual_fixture
    write("a")
    write("b")
    agent = Distill(backend.data_dir)
    options = {"project_root": str(root)} if scope == "project" else {}
    rows = agent.sessions(clients=["cursor"], **options)["sessions"]
    first = agent.open(sessions=rows, **options)
    task = "Run the pending validation."
    saved = agent.save(first, [], outcome="Pending verification.", pending=[task])
    assert saved["success"] and saved["organization_status"] == "partial", saved
    assert saved["unfinished_work"] == [task] and not saved["knowledge_changes"]
    batch = first["batch_id"]
    second = Distill(backend.data_dir).open(batch_id=batch)
    assert second["success"] and _job(second) != _job(first), second
    assert agent.save(second, [], outcome="Nothing durable.")["success"]
    result = agent.open(batch_id=batch)
    assert result["progress"]["completed"] == 2 and result["status"] == "completed"
    assert result["organization_status"] == "partial" and result["unfinished_work"] == [task]
    assert not result["knowledge_changes"]
    job = backend.transcript_store.get_distill_job(_job(first))
    assert completion_proven(job, {})
    for change in ({"verified": False}, {"source_revision": "wrong"}, {"handoff_ids": []}):
        damaged = deepcopy(job)
        damaged.promotion_summary["readback"].update(change)
        assert not completion_proven(damaged, {})


@pytest.mark.parametrize("damage", ["none", "missing_task", "other_stop"])
def test_retry_only_reopens_proven_no_write_handoff(manual_fixture, damage):
    backend, root, write = manual_fixture
    write("first")
    agent = Distill(backend.data_dir)
    rows = agent.sessions(clients=["cursor"])["sessions"]
    first = agent.open(sessions=rows)
    task = "Verify the result."
    assert agent.save(first, [], outcome="Pending verification.", pending=[task])["success"]
    batch = first["batch_id"]
    store = ManualBatchStore(backend.data_dir)
    name, _ = store.read_scope(batch)
    ref, = store.load(batch, name, "")["bindings"]
    stop = "job_scope_or_revision_changed" if damage == "other_stop" else "completed_job_needs_verification"
    old = store.record_failure(batch, name, "", ref, stop, stop_batch=True)
    assert agent.open(batch_id=batch)["error"] == "batch_stopped"
    if damage == "missing_task":
        job = backend.transcript_store.get_distill_job(_job(first))
        identity, = job.promotion_summary["readback"]["handoff_ids"]
        assert backend.structured_store.delete_record_payload("task_handoffs", identity)
    if damage == "none":
        other = store.create(name, "", old["sessions"], scope="all")
        store.bind_job(other["batch_id"], name, "", ref, _job(first),
                       source_reference=old["validated"][ref])
        echo = store.record_failure(other["batch_id"], name, "", ref, "manual_batch_stopped", stop_batch=True)
    result = agent.open(batch_id=batch, retry_failures=True)
    if damage == "none":
        assert result["success"] and result["unfinished_work"] == [task], result
        assert store.load(batch, name, "")["bindings"] == old["bindings"]
        assert store.load(other["batch_id"], name, "") == echo
    else:
        assert result["error"] == "batch_stopped"
        assert store.load(batch, name, "") == old
