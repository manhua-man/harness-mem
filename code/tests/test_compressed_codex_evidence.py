"""Exercise compressed source proofs and cleanup in a disposable Codex home."""
from __future__ import annotations

from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import time

import pytest
import zstandard as zstd

from harness_mem.adapters.parser import parse_codex_archive_jsonl_session
from harness_mem.distill import Distill
from harness_mem.native_source_cleanup import apply_native_source_cleanup, plan_native_source_cleanup
from harness_mem.search import search
from harness_mem.storage.canonical_store import CanonicalStoreRuntime
from test_native_source_cleanup import _source


REPORT = "Use a separate receipt for each batch."
PERIOD = "2026-01-02T12:34:56Z"


def _pure_entries(directory):
    """Inspect disk without creating a backend or an empty evidence ledger."""
    assert not (directory / "transcript_ledger.sqlite").exists()
    with closing(CanonicalStoreRuntime(directory, read_only=True)) as db:
        assert db.count("knowledge_sources") == db.count("observations") == 0
        entries = db.list_payloads("knowledge_entries")
        for entry in entries:
            assert not {"source", "source_report", "quote", "session_id", "source_revision"} & entry.keys()
        return entries


@pytest.fixture
def archive(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    root = tmp_path / ".codex"
    monkeypatch.setenv("CODEX_HOME", str(root))
    monkeypatch.setenv("HARNESS_MEM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HARNESS_MEM_DISABLE_EMBEDDINGS", "1")
    directory = root / "archived_sessions"
    directory.mkdir(parents=True)
    path = directory / "rollout-2026-01-02-local.jsonl.zst"
    indexed = str(path.with_suffix(""))
    if os.name == "nt":
        indexed = "\\\\?\\" + indexed
    db = root / "state_5.sqlite"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, archived INTEGER, is_pinned INTEGER, rollout_path TEXT)")
        conn.execute("INSERT INTO threads VALUES ('local', 1, 0, ?)", (indexed,))
        conn.execute("CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT, status TEXT)")
    return path, db


def _write(path: Path, *, delegated=False):
    header = {"id": "local", "cwd": str(path.parents[2]), "source": "cli", "timestamp": PERIOD}
    rows = [{"type": "session_meta", "payload": header}]
    if delegated:
        header.update(source={"subagent": {"thread_spawn": {"parent_thread_id": "parent"}}},
                      parent_thread_id="parent", forked_from_id="parent", subagent_history_start_ordinal=4)
        rows += [
            {"type": "session_meta", "payload": {"id": "parent", "cwd": str(path.parent), "source": "cli"}},
            {"type": "response_item", "payload": {"type": "function_call", "name": "inherited", "call_id": "1",
                                                  "arguments": "Parent operation"}},
            {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "1",
                                                  "output": "Parent result"}},
            {"type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_id": "local"}},
        ]
    rows += [
        {"type": "response_item", "payload": {"type": "message", "role": "user",
                                              "content": [{"type": "input_text", "text": "Suggest a batch policy."}]}},
        {"type": "response_item", "payload": {"type": "function_call", "name": "inspect", "call_id": "1",
                                              "arguments": "Check receipts"}},
        {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "1",
                                              "output": "Local result: " + REPORT}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                              "content": [{"type": "output_text", "text": REPORT}]}},
    ]
    raw = "".join(json.dumps(row) + "\n" for row in rows).encode()
    path.write_bytes(zstd.ZstdCompressor().compress(raw))
    old = time.time() - 300
    os.utime(path, (old, old))
    return raw


@pytest.mark.parametrize("delegated", [False, True])
def test_compressed_evidence_is_local_and_bound_to_the_file(archive, tmp_path, delegated):
    path, _db = archive
    raw = _write(path, delegated=delegated)
    digest = sha256(path.read_bytes()).hexdigest()
    agent = Distill(tmp_path / "data")
    inventory = agent.sessions(clients=["codex"], archived_only=True)
    row, = inventory["sessions"]
    packet = agent.open(sessions=[row], archived_only=True)
    assert packet["success"], packet
    metadata, _ = parse_codex_archive_jsonl_session(path)
    assert metadata["start_timestamp"] == PERIOD
    assert row["codex_session_origin"] == metadata["codex_session_origin"]
    assert row["codex_session_origin"]["kind"] == ("delegated" if delegated else "primary")
    assert not (agent.data_dir / "transcript_ledger.sqlite").exists()
    assert REPORT in packet["text"] and "result" not in packet["text"]
    match, = agent.find(packet, "Local result", where="tools")["matches"]
    assert match["call"] == "Check receipts"
    call_line, = [i for i, line in enumerate(raw.splitlines(), 1) if b"Check receipts" in line]
    assert match["choice"] == sha256(f"{digest}:{call_line}:1".encode()).hexdigest()[:16]
    assert not agent.find(packet, "Parent operation", where="tools")["matches"]
    notes = [{
        "title": "Separate batch receipts", "text": REPORT, "topic": "Maintenance",
        "quote": [REPORT, {"result": "Local result"}],
    }]
    assert agent.review(packet, notes)["ready"]
    saved = agent.save(packet, notes)
    assert saved["success"] and saved["readback_verified"], saved
    batch = packet["batch_id"]
    denied = {"success": False, "error": "no_source_deletion_for_knowledge_batches"}
    assert agent.cleanup(batch) == denied
    assert agent.cleanup(batch, apply=True) == denied
    assert sha256(path.read_bytes()).hexdigest() == digest
    if delegated:
        # Even recompressing identical JSONL cannot confer a deletion permit.
        stat = path.stat()
        changed = zstd.ZstdCompressor(write_checksum=True).compress(raw)
        assert sha256(changed).hexdigest() != digest
        path.write_bytes(changed)
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        assert Distill(agent.data_dir).cleanup(batch, apply=True) == denied
        assert path.read_bytes() == changed
    entry, = _pure_entries(agent.data_dir)
    assert entry["module_path"] == ["Maintenance"]
    found = search("Separate batch receipts", detail="full", data_dir=agent.data_dir)
    memory, = found["memories"]
    assert REPORT in memory["statement"] == entry["statement"]
    assert "source" not in memory and "source_cursor" not in memory


@pytest.mark.parametrize("change", ["unarchive", "pin", "different", "duplicate", "child", "parent"])
def test_native_cleanup_rechecks_archive_index_before_claim(archive, change):
    path, db = archive
    raw = _write(path)
    before = path.read_bytes()
    source = _source(path, path.parent, client="codex", session_id="local", source_kind="codex-archive")
    plan = plan_native_source_cleanup(source)
    assert plan.supported and not plan.retained and plan.expected_native_sha256 == sha256(before).hexdigest()
    with closing(sqlite3.connect(db)) as conn, conn:
        if change == "unarchive":
            conn.execute("UPDATE threads SET archived=0")
        elif change == "pin":
            conn.execute("UPDATE threads SET is_pinned=1")
        elif change == "different":
            conn.execute("UPDATE threads SET rollout_path=?", (str(path.with_name("rollout-other.jsonl")),))
        elif change == "duplicate":
            path.with_suffix("").write_bytes(raw)
        elif change == "child":
            conn.execute("INSERT INTO thread_spawn_edges VALUES ('local', 'child', 'open')")
        else:
            conn.execute("INSERT INTO thread_spawn_edges VALUES ('parent', 'local', 'open')")
    assert plan_native_source_cleanup(source).retained
    assert apply_native_source_cleanup(plan)["status"] == "retained"
    assert path.read_bytes() == before
