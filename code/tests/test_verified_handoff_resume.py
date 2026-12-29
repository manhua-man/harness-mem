from pathlib import Path
import json

import pytest

from harness_mem.commands.knowledge_progress import progress
from harness_mem.distill import Distill
from test_manual_session_flow import manual_fixture as manual_fixture


def _job(packet):
    return packet["page"].split(":")[1]


@pytest.mark.parametrize("scope", ["project", "all"])
def test_saved_handoff_advances_to_next_session_after_restart(manual_fixture, scope):
    backend, root, write = manual_fixture
    write("a")
    write("b")
    agent = Distill(backend.data_dir, archived_only=False)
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
    path = Path(saved["note"]["path"])
    original = path.read_bytes()
    assert task.encode() in original
    with progress(backend.data_dir) as db:
        row = db.execute("SELECT receipt FROM work WHERE job=?", (_job(first),)).fetchone()
        proof = json.loads(row[0])
        assert proof["job"] == _job(first) and proof["note"] and task not in row[0]
    for change in ({"state": "pending"}, {"job": "wrong"}, {"note": None}):
        with progress(backend.data_dir) as db:
            db.execute("UPDATE work SET receipt=? WHERE job=?", (json.dumps(proof | change), _job(first)))
        assert agent.sessions(batch_id=batch)["sessions"][0]["status"] == "needs_verification"
    with progress(backend.data_dir) as db:
        db.execute("UPDATE work SET receipt=? WHERE job=?", (row[0], _job(first)))
    assert agent.open(batch_id=batch)["status"] == "completed"


@pytest.mark.parametrize("damage", ["none", "missing_task", "other_stop"])
def test_retry_only_reopens_proven_no_write_handoff(manual_fixture, damage):
    backend, root, write = manual_fixture
    write("first")
    agent = Distill(backend.data_dir, archived_only=False)
    rows = agent.sessions(clients=["cursor"])["sessions"]
    first = agent.open(sessions=rows)
    task = "Verify the result."
    assert agent.save(first, [], outcome="Pending verification.", pending=[task])["success"]
    batch = first["batch_id"]
    path = backend.data_dir / "distill-notes" / (_job(first) + ".md")
    before = path.read_bytes()
    other = agent.open(sessions=rows)["batch_id"]
    with progress(backend.data_dir) as db:
        stop = "job_scope_or_revision_changed" if damage == "other_stop" else "needs_verification"
        db.execute("UPDATE runs SET stopped=? WHERE id=?", (stop, batch))
        db.execute("UPDATE runs SET stopped='manual_batch_stopped' WHERE id=?", (other,))
        original = list(map(tuple, db.execute("SELECT * FROM selections")))
    assert agent.open(batch_id=batch)["error"] == "batch_stopped"
    if damage == "missing_task":
        path.unlink()
    result = agent.open(batch_id=batch, retry_failures=True)
    if damage == "none":
        assert result["success"] and result["unfinished_work"] == [task], result
    else:
        assert result["error"] == "batch_stopped"
        if damage == "missing_task":
            assert not path.exists()
            path.write_bytes(before)
            assert agent.open(batch_id=batch, retry_failures=True)["unfinished_work"] == [task]
    assert agent.open(batch_id=other, retry_failures=True)["error"] == "batch_stopped"
    with progress(backend.data_dir, readonly=True) as db:
        assert list(map(tuple, db.execute("SELECT * FROM selections"))) == original
