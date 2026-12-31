"""Distill must reopen an exact archived revision, even after a storage layout change."""
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3

import pytest

from harness_mem.adapters.codex.adapter import CodexAdapter
from harness_mem.adapters.snapshot import persist_inspected_session
from harness_mem.adapters.source_inspection import inspect_native_source
from harness_mem.config.merge import MergedConfig
from harness_mem.distill import Distill
from harness_mem.storage.local_memory_backend import LocalMemoryBackend
from test_archived_history_selection import native_archives as native_archives
from test_distill_project_scope import device as device, _note


@pytest.fixture
def prior_capture(device, tmp_path):
    """Seed a legacy ledger while the file is still at its original locator."""
    d, write = device
    root = tmp_path / "alpha"
    write("local", root, _note("blue")["text"])
    adapter = CodexAdapter(None, scope="all")
    record, = adapter.list_session_metadata()
    config = MergedConfig()
    native = inspect_native_source(adapter, "codex", record, project_root=None, config=config)

    async def seed():
        backend = LocalMemoryBackend(d.data_dir)
        await backend.init()
        try:
            return await persist_inspected_session(
                backend, native, project_name="alpha", project_root=str(root), capture_config=config,
            )
        finally:
            await backend.close()

    old = asyncio.run(seed())
    record["path"].rename(tmp_path / "previous.jsonl")
    write("local", root, _note("blue")["text"], file_id="moved-local")
    path = Path(os.environ["CODEX_HOME"]) / "archived_sessions/rollout-moved-local.jsonl"
    return d, write, old.source.id, path


@pytest.mark.parametrize("preview", [True, False])
def test_device_reopens_same_project_moved_capture(prior_capture, preview):
    d, _, old_id, _path = prior_capture
    row, = d.sessions(clients=["codex"])["sessions"]
    verified = d.source(row)["verified_session"]
    assert verified["source_id"] == old_id
    page = d.open(sessions=[verified if preview else row])
    assert page["project"] == "alpha"
    assert Distill(d.data_dir).open(batch_id=page["batch_id"])["page"] == page["page"]
    assert d.review(page, [_note("blue")])["ready"]
    assert d.save(page, [_note("blue")])["readback_verified"]
    assert d.open(batch_id=page["batch_id"])["status"] == "completed"


def test_same_visible_prose_cannot_mask_native_input_change(prior_capture):
    d, _, _, path = prior_capture
    page = d.open(sessions=d.sessions(clients=["codex"])["sessions"])
    stamp = path.stat()
    raw = path.read_bytes()
    changed = raw.replace(b'"source": "cli"', b'"source":\t"cli"')
    assert raw != changed and len(raw) == len(changed)
    path.write_bytes(changed)
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    with pytest.raises(ValueError, match="source revision changed"):
        d.save(page, [_note("blue")])
    assert d.sessions(batch_id=page["batch_id"])["sessions"][0]["status"] == "pending"


def test_moved_capture_does_not_follow_another_workspace(prior_capture, tmp_path):
    d, write, old_id, _ = prior_capture
    row, = d.sessions(clients=["codex"])["sessions"]
    verified = d.source(row)["verified_session"]
    assert verified["source_id"] == old_id
    write("local", tmp_path / "other" / "alpha", _note("blue")["text"], file_id="moved-local")
    with pytest.raises(ValueError, match="source revision changed"):
        d.open(sessions=[verified])
    page = d.open(sessions=d.sessions(clients=["codex"])["sessions"])
    assert page["project"].startswith("alpha-")


@pytest.fixture
def compound_cursor(native_archives, tmp_path):
    _, path, _, _ = native_archives
    d = Distill(tmp_path / "notes")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE cursorDiskKV SET value=? WHERE key='composerData:closed'",
                   (json.dumps({"composerId": "closed", "fullConversationHeadersOnly": []}),))
        db.execute("DELETE FROM cursorDiskKV WHERE key='bubbleId:closed:b'")
        for seq, (key, author, text) in enumerate([
            ("z", 1, "Use blue."), ("y:0", 2, "Acknowledged."), ("b", 1, "Use green instead."),
            ("a:0", 2, "Green it is."),
        ]):
            bubble = dict(bubbleId=key, type=author, text=text, createdAt=f"2026-01-02T03:04:0{seq}.000Z")
            db.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", ("bubbleId:closed:" + key, json.dumps(bubble)))
    return d, path


def test_cursor_composite_bubbles_use_exact_identity_and_time(compound_cursor):
    d, path = compound_cursor
    page = d.open(sessions=d.sessions(clients=["cursor"])["sessions"])
    msgs = d.read(page, 1, 4)["messages"]
    assert [(m["role"], m["passage"]) for m in msgs] == [
        ("user", "Use blue."), ("assistant", "Acknowledged."),
        ("user", "Use green instead."), ("assistant", "Green it is."),
    ]
    assert d.open(batch_id=page["batch_id"])["page"] == page["page"]
    assert d.save(page, [], outcome="Synthetic sample.")["readback_verified"]
    assert d.cleanup(page["batch_id"])["error"] == "no_source_deletion_for_knowledge_batches"
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM cursorDiskKV WHERE key LIKE 'bubbleId:closed:%'").fetchone() == (4,)


@pytest.mark.parametrize("change", [
    {"bubbleId": "wrong:0"}, {"createdAt": None}, {"createdAt": "2026-01-02T03:04:00.000Z"},
    {"createdAt": "2026-02-30T03:04:06.000Z"},
])
def test_cursor_cannot_guess_bubble_identity_or_order(compound_cursor, change):
    d, path = compound_cursor
    with closing(sqlite3.connect(path)) as db, db:
        value, = db.execute("SELECT value FROM cursorDiskKV WHERE key='bubbleId:closed:a:0'").fetchone()
        db.execute("UPDATE cursorDiskKV SET value=? WHERE key='bubbleId:closed:a:0'",
                   (json.dumps({**json.loads(value), **change}),))
    with pytest.raises(ValueError):
        d.open(sessions=d.sessions(clients=["cursor"])["sessions"])
    assert not (d.data_dir / "store_v2/canonical.sqlite").exists()


@pytest.mark.parametrize("ordered", [True, False])
def test_cursor_partial_headers_must_agree_with_native_time(compound_cursor, ordered):
    d, path = compound_cursor
    ids = ["y:0", "a:0"] if ordered else ["a:0", "y:0"]
    value = {"composerId": "closed", "fullConversationHeadersOnly": [{"bubbleId": key} for key in ids]}
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE cursorDiskKV SET value=? WHERE key='composerData:closed'", (json.dumps(value),))
    rows = d.sessions(clients=["cursor"])["sessions"]
    if not ordered:
        with pytest.raises(ValueError):
            d.open(sessions=rows)
        return
    page = d.open(sessions=rows)
    assert page["message_count"] == 4
    assert d.find(page, "3", where="message")["passage"] == "Use green instead."
