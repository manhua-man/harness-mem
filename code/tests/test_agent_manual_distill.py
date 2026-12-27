import json

import pytest

from harness_mem.commands import manual_distill
from harness_mem.distill import LegacyDistill as Distill
from harness_mem.storage.manual_batch_store import ManualBatchStore
from test_manual_session_flow import manual_fixture as manual_fixture


@pytest.mark.parametrize("device_scope", [False, True])
def test_retry_after_native_binding_failed_owns_its_checkpoints(manual_fixture, monkeypatch, device_scope):
    backend, root, write = manual_fixture
    write("retry-binding")
    agent = Distill(backend.data_dir)
    scope = {} if device_scope else {"project_root": str(root)}
    rows = agent.sessions(clients=["cursor"], **scope)["sessions"]
    persist = manual_distill.persist_inspected_session

    async def fail_binding(*args, **kwargs):
        if kwargs.get("expected_source_revision"):
            raise ValueError("native file changed during inspection")
        return await persist(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(manual_distill, "persist_inspected_session", fail_binding)
        failed = agent.open(sessions=rows, **scope)
    assert failed["error"] == "selected_native_binding_failed"
    store = ManualBatchStore(backend.data_dir)
    scope_name, scope_root = store.read_scope(failed["batch_id"])
    original = store.load(failed["batch_id"], scope_name, str(scope_root or ""))
    assert (original.get("scope") == "all") == device_scope
    old_job, = original["bindings"].values()
    if not device_scope:
        # A pre-fix retry could record the earlier stop as a failure of its own.
        propagated = store.create(scope_name, str(scope_root), original["sessions"])
        ref, = original["bindings"]
        store.bind_job(propagated["batch_id"], scope_name, str(scope_root), ref, old_job)
        store.record_failure(propagated["batch_id"], scope_name, str(scope_root), ref,
                             "manual_batch_stopped", stop_batch=True)
    retry = agent.open(sessions=rows, **scope)
    assert retry["success"], retry
    job_id = retry["page"].rsplit(":", 2)[1]
    assert job_id != old_job
    receipt = agent.save(retry, [], outcome="Reviewed the source.")
    assert receipt["success"], receipt
    assert agent.open(batch_id=retry["batch_id"])["status"] == "completed"
    with pytest.raises(ValueError, match="manual_batch_stopped"):
        agent.save(f'{failed["batch_id"]}:{old_job}:0', [], outcome="stale")
    assert agent.open(batch_id=failed["batch_id"], retry_failures=True)["error"] == "batch_stopped"
    assert store.load(failed["batch_id"], scope_name, str(scope_root or "")) == original


def test_default_manual_reading_resumes_from_the_next_complete_chunk(manual_fixture):
    backend, root, write = manual_fixture
    path = write("long-reading", text="Review this project's records.")
    turns = ["".join(f"Length regression record {turn}-{line}.\n" for line in range(50)).rstrip()
             for turn in range(70)]
    assert sum(map(len, turns)) > 96000
    with path.open("a", encoding="utf-8") as stream:
        for body in turns:
            for role, content in (("user", body), ("assistant", "Received.")):
                stream.write("\n" + json.dumps({
                    "role": role, "message": {"content": [{"type": "text", "text": content}]},
                }))
    agent = Distill(backend.data_dir)
    inventory = agent.sessions(project_root=str(root), clients=["cursor"])
    packet = agent.open(sessions=inventory["sessions"], project_root=str(root))
    assert packet["success"] and packet["total"] >= 4, packet
    batch_id = packet["batch_id"]
    pages = []
    while True:
        assert packet["number"] == len(pages) + 1
        pages.append(packet["text"])
        if packet["last"]:
            break
        packet = agent.advance(packet, note=f"Read page {len(pages)}")
        if len(pages) == 1:
            assert agent.open(batch_id=batch_id, pause=True)["paused"]
            agent = Distill(backend.data_dir)
            assert agent.open(batch_id=batch_id)["paused"]
            packet = agent.open(batch_id=batch_id, continue_batch=True)
        else:
            packet = agent.open(batch_id=batch_id)
        assert packet["success"] and packet["batch_id"] == batch_id, packet
    assert "".join(pages).encode("utf-8") == path.read_bytes()
    assert packet["reading_notes"] == [f"Read page {i}" for i in range(1, len(pages))]
    assert agent.save(packet, [], outcome="Reviewed the complete history.")["success"]
