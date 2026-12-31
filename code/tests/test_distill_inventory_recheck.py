"""Exercise revision rechecks via Distill, with only synthetic hosts and receipts."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3

import pytest

from harness_mem.commands import session_inventory
from harness_mem.distill import Distill
from test_distill_project_scope import device as device, _note


def _archive(sid):
    return Path(os.environ["CODEX_HOME"]) / "archived_sessions" / f"rollout-{sid}.jsonl"


def _states(d, **kwargs):
    result = d.sessions(clients=["codex"], **kwargs)
    assert result["success"], result
    return {row["session_id"]: row["processing"] for row in result["sessions"]}


def _old_receipts(d):
    # Simulate a pre-review release that did not record a review category.
    with closing(sqlite3.connect(d.data_dir / "distill-progress.sqlite")) as db, db:
        for job, raw in db.execute("SELECT job, receipt FROM work").fetchall():
            receipt = json.loads(raw)
            del receipt["review"]
            db.execute("UPDATE work SET receipt=? WHERE job=?", (json.dumps(receipt), job))


def test_only_previously_hidden_finals_are_reopened(device, tmp_path, monkeypatch):
    d, write = device
    root = tmp_path / "alpha"
    host = "# AGENTS.md instructions for Example\n<INSTRUCTIONS>Only host context</INSTRUCTIONS>"
    for sid, phase in (("assistant", "final_answer"), ("empty", "commentary")):
        write(sid, root, host)
        path = _archive(sid)
        messages = [json.loads(s) for s in path.read_text(encoding="utf8").splitlines()]
        messages[-1]["payload"]["phase"] = phase
        messages[-1]["payload"]["content"][0]["text"] = "Result only, no user turn."
        path.write_text("".join(json.dumps(m) + "\n" for m in messages), encoding="utf8")
    write("manual", root, "Ordinary request")
    previous = session_inventory.inspect_native_source

    def legacy(*args, **kwargs):
        native = previous(*args, **kwargs)
        if native.readability == "empty_draft":
            native.review_finals = ()
            native.native_input_digest = None
        return native

    with monkeypatch.context() as old:
        old.setattr(session_inventory, "inspect_native_source", legacy)
        page = d.open(sessions=d.sessions(clients=["codex"])["sessions"])
        assert page["session"] == "manual"
        assert d.save(page, [], outcome="empty_draft")["status"] == "skipped"
    _old_receipts(d)
    reads = []

    def track(*args, **kwargs):
        native = previous(*args, **kwargs)
        reads.append(native.session_id)
        return native

    monkeypatch.setattr(session_inventory, "inspect_native_source", track)
    database = d.data_dir / "distill-progress.sqlite"
    before = database.read_bytes()
    assert _states(d) == {"assistant": "pending", "empty": "skipped", "manual": "skipped"}
    assert sorted(reads) == ["assistant", "empty"]
    assert database.read_bytes() == before
    row, = [r for r in d.sessions(clients=["codex"])["sessions"] if r["processing"] == "pending"]
    page = d.open(sessions=[row])
    assert page["audit"]["assistant_only"] and "Result only" in page["content"]
    assert d.save(page, [], outcome="No independently verified decision.")["status"] == "skipped"
    reads.clear()
    assert set(_states(Distill(d.data_dir)).values()) == {"skipped"}
    assert reads == ["empty"]
    assert b"Result only" not in database.read_bytes()


@pytest.mark.parametrize("scope", ["all", "project"])
def test_changed_metadata_reuses_one_inventory_and_rechecks_each_version(device, tmp_path, monkeypatch, scope):
    d, write = device
    root = tmp_path / "alpha"
    root.mkdir()
    ids = ["archived-" + str(i) for i in range(8)]
    for sid in ids:
        write(sid, root, _note("blue")["text"])
    page = d.open(sessions=d.sessions(clients=["codex"])["sessions"])
    for sid in ids:
        assert page["session"] == sid
        notes = [_note("blue")] if sid == ids[0] else []
        if notes:
            assert d.review(page, notes)["ready"]
        assert d.save(page, notes, outcome=None if notes else "Already covered.")["readback_verified"]
        page = d.open(batch_id=page["batch_id"])
    for sid in ids:
        path = _archive(sid)
        t = path.stat().st_mtime - 30
        os.utime(path, (t, t))
    write(ids[-1], root, _note("green")["text"])
    # One unreadable archive must not invalidate its neighbours.
    with _archive(ids[-2]).open("a", encoding="utf8") as handle:
        handle.write("{invalid json\n")

    scans, snapshots = [], []
    scan = session_inventory._inventory_records
    collect = session_inventory.collect_session_inventory

    def track_scan(*args, **kwargs):
        scans.append(True)
        return scan(*args, **kwargs)

    def track_versions(*args, **kwargs):
        result = collect(*args, **kwargs)
        if kwargs.get("versions_only"):
            snapshots.append((len(result.versions), len(result.native)))
        return result

    monkeypatch.setattr(session_inventory, "_inventory_records", track_scan)
    monkeypatch.setattr(session_inventory, "collect_session_inventory", track_versions)
    args = {"project_root": str(root)} if scope == "project" else {}
    states = _states(d, **args)
    assert states[ids[0]] == "completed"
    assert all(states[sid] == "skipped" for sid in ids[1:-2])
    assert states[ids[-1]] == states[ids[-2]] == "pending"
    assert len(scans) == 2
    assert snapshots == [(7, 0)]

    (root / ".harness-mem.toml").write_text("[capture]\nenabled = false\n", encoding="utf8")
    scans.clear()
    assert set(_states(d, **args).values()) == {"skipped"}
    assert len(scans) == 1
