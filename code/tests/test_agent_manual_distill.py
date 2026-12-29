import json

import pytest

from harness_mem.commands import knowledge_pages
from harness_mem.distill import Distill
from test_manual_session_flow import manual_fixture as manual_fixture


@pytest.mark.parametrize("device_scope", [False, True])
def test_retry_after_native_binding_failed_owns_its_checkpoints(manual_fixture, monkeypatch, device_scope):
    backend, root, write = manual_fixture
    write("retry-binding")
    agent = Distill(backend.data_dir, archived_only=False)
    scope = {} if device_scope else {"project_root": str(root)}
    rows = agent.sessions(clients=["cursor"], **scope)["sessions"]
    existing = agent.open(sessions=rows, **scope)
    original = knowledge_pages._read

    def fail_binding(*args, **kwargs):
        original(*args, **kwargs)
        raise ValueError("native file changed during inspection")

    with monkeypatch.context() as patch:
        patch.setattr(knowledge_pages, "_read", fail_binding)
        with pytest.raises(ValueError, match="changed during inspection"):
            agent.open(sessions=rows, **scope)
    # Binding and registration are atomic. A failed selection must not
    # create a second stoppage or claim any prior progress.
    assert agent.sessions(**scope, clients=["cursor"])["unfinished_knowledge_batches"] == [existing["batch_id"]]
    retry = agent.open(sessions=rows, **scope)
    assert retry["success"] and retry["batch_id"] != existing["batch_id"]
    receipt = agent.save(retry, [], outcome="Reviewed the source.")
    assert receipt["success"], receipt
    assert agent.open(batch_id=retry["batch_id"])["status"] == "completed"
    with pytest.raises(ValueError, match="stale page"):
        agent.save(existing, [], outcome="stale")
    assert agent.open(batch_id=existing["batch_id"], retry_failures=True)["status"] == "completed"
    assert not (backend.data_dir / "transcript_ledger.sqlite").exists() or not backend.transcript_store.list_distill_jobs()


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
    agent = Distill(backend.data_dir, archived_only=False)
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
            agent = Distill(backend.data_dir, archived_only=False)
            assert agent.open(batch_id=batch_id)["paused"]
            packet = agent.open(batch_id=batch_id, continue_batch=True)
        else:
            packet = agent.open(batch_id=batch_id)
        assert packet["success"] and packet["batch_id"] == batch_id, packet
    assert "".join(pages).encode("utf-8") == path.read_bytes()
    assert packet["reading_notes"] == [f"Read page {i}" for i in range(1, len(pages))]
    assert agent.save(packet, [], outcome="Reviewed the complete history.")["success"]
