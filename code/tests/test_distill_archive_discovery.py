"""Read admission and deletion have different evidence requirements."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3

import pytest
import zstandard

from harness_mem import native_source_cleanup
from harness_mem.adapters.codex import archive_cleanup
from harness_mem.commands.archive_journal import schema_digest
from harness_mem.distill import Distill
from harness_mem.search import search
from test_distill_project_scope import device as device


def _home():
    return Path(os.environ["CODEX_HOME"])


def _db(sql, args=()):
    with closing(sqlite3.connect(_home() / "state_5.sqlite")) as db, db:
        db.execute(sql, args)


def _inventory(d):
    result = d.sessions(clients=["codex"])
    assert result["success"]
    counts = {item["reason"]: item.get("count") for item in result.get("issues", [])}
    return {r["session_id"]: r for r in result["sessions"]}, counts


def _cleanup_layout(monkeypatch):
    """Allowlist only this disposable schema to exercise the real cleanup checks."""
    _db("ALTER TABLE threads ADD COLUMN attached_thread_parent_id TEXT")
    _db("CREATE TABLE guardian_review_feedback(thread_id TEXT)")
    _db("CREATE TABLE thread_attachments(id INTEGER,thread_id TEXT)")
    for alias, (name, _) in archive_cleanup._LAYOUT.items():
        with closing(sqlite3.connect(_home() / name)) as db, db:
            db.row_factory = sqlite3.Row
            if alias != "main":
                db.execute("CREATE TABLE unused(dummy)")
            monkeypatch.setitem(archive_cleanup._LAYOUT, alias, (name, schema_digest(db)))


def test_host_counts_distinguish_unsupported_missing_and_completed(device, tmp_path):
    d, write = device
    write("known", tmp_path, "Keep every shipping receipt.")
    for sid in ("lost1", "lost2"):
        _db("INSERT INTO threads VALUES (?, 1, 0, ?)", (sid, str(_home() / (sid + ".jsonl"))))
    inventory = d.sessions(clients=["codex-archive", "claude-code"])
    assert set(inventory["hosts"]) == {"codex", "claude-code"}
    assert inventory["hosts"]["claude-code"] == dict(archive_supported=False, sessions=0, processing={}, issues={})
    host = inventory["hosts"]["codex"]
    assert host["sessions"] == 1 and host["archive_supported"]
    assert host["processing"] == {"pending": 1}
    assert host["issues"] == {inventory["issues"][0]["reason"]: 2}
    page = d.open(sessions=inventory["sessions"])
    assert d.save(page, [], outcome="Duplicate.", skip_reason="duplicate")["success"]
    assert d.sessions(clients=["codex"])["hosts"]["codex"]["processing"] == {"skipped": 1}


def test_open_edge_between_archives_allows_review_but_not_cleanup(device, tmp_path, monkeypatch):
    d, write = device
    write("parent", tmp_path, "Keep the original invoice.")
    write("child", tmp_path, "Record the tax separately.")
    _cleanup_layout(monkeypatch)
    _db("INSERT INTO thread_spawn_edges VALUES ('parent','child','open')")
    rows, issues = _inventory(d)
    assert set(rows) == {"parent", "child"} and not issues
    page = d.open(sessions=list(rows.values()))
    batch = page["batch_id"]
    for _ in rows:
        assert d.save(page, [], outcome="Only an example.")["readback_verified"]
        page = Distill(d.data_dir).open(batch_id=batch)
    assert page["sessions"] == 2 and page["readback_verified"]
    assert not d.cleanup(batch, apply=True)["success"]
    assert len(list((_home() / "archived_sessions").glob("*.jsonl"))) == 2


@pytest.mark.parametrize("mutation,reason", [
    ("missing", "related_unknown"), ("active", "related_unarchived"),
    ("writer", "related_writer"), ("unknown_lock", "related_writer"),
])
def test_changed_relation_blocks_next_save(device, tmp_path, monkeypatch, mutation, reason):
    d, write = device
    for sid in ("parent", "child"):
        write(sid, tmp_path, "Keep all invoices.")
    _db("INSERT INTO thread_spawn_edges VALUES ('parent','child','open')")
    rows, _ = _inventory(d)
    page = d.open(sessions=[rows["parent"]])
    if mutation == "missing":
        _db("DELETE FROM threads WHERE id='child'")
    elif mutation == "active":
        _db("UPDATE threads SET archived=0 WHERE id='child'")
    else:
        state = "active" if mutation == "writer" else "unknown"
        monkeypatch.setattr(native_source_cleanup, "_probe_activity_lock",
                            lambda path: state if path.stem == "child" else "inactive")
    rows, issues = _inventory(d)
    assert not rows and issues["codex_archive_" + reason] == 1
    if mutation == "active":
        global_report = d.sessions(clients=["codex"])
        assert global_report["issues"][0]["session_ids"] == ["parent"]
        scoped = d.sessions(clients=["codex"], project_root=str(tmp_path))
        assert all("session_ids" not in issue for issue in scoped["issues"])
    with pytest.raises(ValueError, match="source revision changed"):
        d.save(page, [], outcome="Skip.")
    assert d.sessions(batch_id=page["batch_id"])["sessions"][0]["status"] == "pending"


@pytest.mark.parametrize("suffix", [".jsonl", ".jsonl.zst", ".jsonl.zstd"])
def test_continuation_uses_original_header_and_current_index(device, tmp_path, suffix):
    d, write = device
    sid = "019e35f0-7000-7000-8000-000000000001"
    tail = "01a14b43-7000-7000-8000-000000000002"
    stem = f"2026-01-07T00-00-00-{sid}_{tail}"
    write(sid, tmp_path, "Retain every Lotus invoice.", file_id=stem)
    plain = _home() / "archived_sessions" / f"rollout-{stem}.jsonl"
    path = plain.with_suffix(suffix)
    if path != plain:
        path.write_bytes(zstandard.ZstdCompressor().compress(plain.read_bytes()))
        plain.unlink()
    rows, issues = _inventory(d)
    assert list(rows) == [sid] and not issues
    page = d.open(sessions=[rows[sid]])
    assert "Lotus invoice" in page["content"]
    assert search("Lotus invoice", mode="history")["history"][0]["session_id"] == sid
    assert d.save(page, [], outcome="Already known.")["readback_verified"]
    assert not d.cleanup(page["batch_id"], apply=True)["success"]
    assert path.is_file()


def test_historical_copy_never_displaces_indexed_revision_or_enables_cleanup(device, tmp_path, monkeypatch):
    d, write = device
    write("local", tmp_path, "Keep the indexed revision.", file_id="2026-local")
    _cleanup_layout(monkeypatch)
    rows, _ = _inventory(d)
    page = d.open(sessions=[rows["local"]])
    assert d.save(page, [], outcome="Review complete.")["readback_verified"]
    batch = page["batch_id"]
    assert d.cleanup(batch)["counts"] == {"ready": 1}
    directory = _home() / "archived_sessions"
    original = directory / "rollout-2026-local.jsonl"
    stale = directory / "rollout-2025-local.jsonl"
    stale.write_bytes(original.read_bytes().replace(b"indexed revision", b"stale revision"))
    rows, _ = _inventory(d)
    assert list(rows) == ["local"]
    assert "indexed revision" in d.source(rows["local"])["content"]
    assert d.cleanup(batch, apply=True)["counts"] == {"retained": 1}
    assert stale.is_file() and original.is_file()


def test_conflicting_transport_and_live_copy_disallow_read(device, tmp_path):
    d, write = device
    write("other", tmp_path, "Archive only.")
    original = _home() / "archived_sessions" / "rollout-other.jsonl"
    compressed = original.with_suffix(".jsonl.zstd")
    compressed.write_bytes(zstandard.ZstdCompressor().compress(original.read_bytes()))
    assert _inventory(d) == ({}, {"codex_archive_ambiguous_transport": 1})
    compressed.unlink()
    active = _home() / "sessions" / original.name
    active.parent.mkdir()
    active.write_bytes(original.read_bytes())
    assert _inventory(d) == ({}, {"codex_archive_conflicting_location": 1})


def test_live_index_owner_of_compressed_archive_blocks_selection(device, tmp_path):
    d, write = device
    write("local", tmp_path, "Do not share a locator.")
    plain = _home() / "archived_sessions" / "rollout-local.jsonl"
    packed = plain.with_suffix(".jsonl.zst")
    packed.write_bytes(zstandard.ZstdCompressor().compress(plain.read_bytes()))
    plain.unlink()
    _db("INSERT INTO threads VALUES ('active',0,0,?)", (str(packed),))
    assert _inventory(d) == ({}, {"codex_archive_conflicting_index": 1})


def test_distinct_exclusion_counts_and_real_header_required(device, tmp_path):
    d, write = device
    for sid in ("missing", "vanished", "pinned", "wrong", "context", "conflict"):
        write(sid, tmp_path, "Do not admit.")
    directory = _home() / "archived_sessions"
    for sid in ("missing", "vanished"):
        (directory / f"rollout-{sid}.jsonl").unlink()
    _db("UPDATE threads SET is_pinned=1 WHERE id='pinned'")
    _db("UPDATE threads SET rollout_path='unverified' WHERE id='wrong'")
    for sid in ("context", "conflict"):
        path = directory / f"rollout-{sid}.jsonl"
        header = {"type": "turn_context", "payload": {"id": sid, "cwd": str(tmp_path)}}
        if sid == "conflict":
            header.update(type="session_meta", payload={"id": "unrelated"})
        path.write_text(json.dumps(header) + "\n", encoding="utf8")
    assert _inventory(d) == ({}, {"codex_archive_missing_file": 2, "codex_archive_pinned": 1,
                                 "codex_archive_header_mismatch": 2, "codex_archive_path_mismatch": 1})


def test_latest_native_index_wins_and_unreadable_schema_stops_selection(device, tmp_path):
    d, write = device
    write("local", tmp_path, "Keep the original invoice.")
    latest = _home() / "state_10.sqlite"
    latest.write_bytes((_home() / "state_5.sqlite").read_bytes())
    with closing(sqlite3.connect(latest)) as db, db:
        db.execute("UPDATE threads SET archived=0")
    assert not _inventory(d)[0]
    with closing(sqlite3.connect(latest)) as db, db:
        db.execute("DROP TABLE threads")
    assert _inventory(d) == ({}, {"source_scan_failed": None})
