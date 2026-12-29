"""Exercise native archive discovery, content and byte identity separately."""

import asyncio
from contextlib import closing
import sqlite3
import hashlib
import json
from pathlib import Path

import pytest
import zstandard

from harness_mem.adapters.codex.adapter import CodexAdapter
from harness_mem.adapters.codex.archive_adapter import CodexArchiveAdapter
from harness_mem.adapters.codex_rollout import read_rollout_bytes
from harness_mem.adapters.source_inspection import read_native_source
from harness_mem.distill import Distill
from harness_mem.storage.local_memory_backend import LocalMemoryBackend


def _frames(root):
    def frame(value):
        raw = (json.dumps(value, ensure_ascii=False) + "\n").encode()
        return zstandard.ZstdCompressor(write_content_size=False, write_checksum=True).compress(raw)
    return (
        frame({"type": "session_meta", "payload": {
            "id": "unique-id", "source": "cli", "cwd": str(root), "extra": "x" * 70000,
        }}),
        frame({"type": "event_msg", "payload": {"type": "user_message", "message": "明天再复查。"}}),
    )


def test_zstd_inventory_and_distill_read_without_materializing(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    root = tmp_path / "archived_sessions"
    root.mkdir()
    path = root / "rollout-unique-id.jsonl.zst"
    with closing(sqlite3.connect(tmp_path / "state_5.sqlite")) as db, db:
        db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY,archived INTEGER,is_pinned INTEGER,rollout_path TEXT)")
        db.execute("CREATE TABLE thread_spawn_edges(parent_thread_id,child_thread_id,status)")
        db.execute("INSERT INTO threads VALUES ('unique-id',1,0,?)", (str(path),))
    data = b"".join(_frames(tmp_path))
    path.write_bytes(data)
    (root / "rollout-ignore.jsonl.zst.bak").write_bytes(data)
    (root / "rollout-ignore.jsonl.tmp").write_bytes(data)
    client = Distill(tmp_path / "memory")
    rows = client.sessions(clients=["codex"], archived_only=True)["sessions"]
    assert [row["session_id"] for row in rows] == ["unique-id"]
    assert client.source(rows[0])["content"] == "User: 明天再复查。"
    assert read_rollout_bytes(path, limit=31) == read_rollout_bytes(path)[:31]
    assert path.read_bytes() == data and not path.with_suffix("").exists()


@pytest.mark.parametrize("archive", [True, False])
def test_adapter_sync_binds_compressed_bytes(tmp_path, archive):
    root = tmp_path / "archived_sessions"
    root.mkdir()
    path = root / "rollout-a.jsonl.zst"
    data = b"".join(_frames(tmp_path))
    path.write_bytes(data)
    backend = LocalMemoryBackend(tmp_path / "memory")
    asyncio.run(backend.init())
    try:
        adapter = (CodexArchiveAdapter(backend, archive_dir=root) if archive else
                   CodexAdapter(backend, sessions_dir=tmp_path / "sessions", archive_dir=root))
        [record] = adapter.list_sessions()
        assert record["session_id"] == "unique-id" and record["size_bytes"] == len(data)
        exported = read_native_source(adapter, "codex", record)
        assert exported["native_input_digest"] == hashlib.sha256(data).hexdigest()
        assert exported["source_text"] == "User: 明天再复查。"
        assert adapter.session_to_observation(path, "unique-id").raw_content == exported["source_text"]
        with pytest.raises(ValueError, match="selected session"):
            adapter.session_to_observation(path, "wrong-parent-id")
        with pytest.raises(ValueError, match="selected session"):
            read_native_source(adapter, "codex", {**record, "session_id": "wrong-parent-id"})
        asyncio.run(adapter.sync_session(path, "unique-id", "sample"))
        [source] = backend.transcript_store.list_sources()
        assert source.source_uri.endswith(".jsonl.zst")
        assert path.read_bytes() == data
    finally:
        asyncio.run(backend.close())


@pytest.mark.parametrize("mode", ["empty", "truncated", "trailing", "checksum"])
def test_incomplete_transport_cannot_supply_a_valid_prefix_for_capture(tmp_path: Path, mode):
    path = tmp_path / "rollout-b.jsonl.zst"
    data = b"".join(_frames(tmp_path))
    path.write_bytes({"empty": b"", "truncated": data[:-1], "trailing": data + b"garbage",
                      "checksum": data[:-1] + bytes([data[-1] ^ 255])}[mode])
    with pytest.raises(OSError):
        read_rollout_bytes(path)
    with pytest.raises(OSError):
        read_native_source(None, "codex", {"path": path, "session_id": "unique-id"})
