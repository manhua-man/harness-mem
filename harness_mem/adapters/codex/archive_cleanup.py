"""Verified Codex archive deletion for the tested state and history layouts."""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import re

from harness_mem.adapters.archives import codex_archives
from harness_mem.adapters.codex.adapter import CodexAdapter
from harness_mem.commands.archive_journal import (
    connection, file_stamp, regular_database, require, schema_digest,
)
from harness_mem.commands.knowledge_progress import digest

# DDL of 0.179.0 and desktop 0.180.0-alpha.5.1. A new schema may add
# relationships or delete triggers. Reading it never implies deletion support.
_LAYOUT = {
    "main": ("state_5.sqlite", "d4b9a07d1336c7140d1997bd73e28669e53c1b8575377b96e0bc7b56c312eac3"),
    "history": ("thread_history_1.sqlite", "67cfabf21801861001ee8c5d87c91b5eaff6a798ac8c5b66c9f7752f62850d5d"),
    "turns_db": ("turn_metadata_1.sqlite", "f484f4f682bf5456656d316d6e9435febd9ea08d46f4a7f16667f6f3aca92d15"),
}
_PROJECTIONS = ("thread_realtime_items", "thread_items", "thread_turns", "thread_history_projection_state")


def _home():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().absolute()


def _path(item):
    name = item["name"]
    require(Path(name).name == name and name.startswith("rollout-")
            and name.endswith("-" + item["sid"] + ".jsonl"), "unsupported_rollout")
    path = _home() / "archived_sessions" / name
    require(digest(str(path)) == item["location"], "profile_changed")
    return path


def _attach(db, *, readonly=False):
    for alias, (name, expected) in _LAYOUT.items():
        if alias != "main":
            path = _home() / name
            regular_database(path)
            mode = "ro" if readonly else "rw"
            db.execute(f"ATTACH DATABASE ? AS {alias}", (path.as_uri() + "?mode=" + mode,))
        require(schema_digest(db, alias) == expected, "unsupported_codex_schema")


def _detail(db, sid):
    row = db.execute("SELECT * FROM threads WHERE id=?", (sid,)).fetchone()
    require(row and row["archived"] == 1 and row["is_pinned"] == 0
            and not row["attached_thread_parent_id"], "codex_not_archived")
    for sql, args in (
        ("SELECT 1 FROM threads WHERE attached_thread_parent_id=?", (sid,)),
        ("SELECT 1 FROM thread_spawn_edges WHERE parent_thread_id=? OR child_thread_id=?", (sid, sid)),
        ("SELECT 1 FROM guardian_review_feedback WHERE thread_id=?", (sid,)),
    ):
        require(not db.execute(sql, args).fetchone(), "codex_linked")
    attachments = db.execute("SELECT * FROM thread_attachments WHERE thread_id=? ORDER BY id", (sid,))
    return digest([dict(row), [dict(x) for x in attachments]])


def capture(native):
    path = Path(native.record["path"]).absolute()
    sid = native.session_id
    require(re.fullmatch(r"[a-zA-Z0-9_-]+", sid) and path.parent == _home() / "archived_sessions"
            and path.name.endswith("-" + sid + ".jsonl"), "unsupported_rollout")
    stamp = file_stamp(path)
    require(stamp[-1] == native.native_input_digest, "codex_source_changed")
    with connection(_home() / "state_5.sqlite") as db:
        _attach(db, readonly=True)
        details = _detail(db, sid)
        require(codex_archives(CodexAdapter(None), cleanup_sid=sid).get(path) == sid,
                "codex_archive_not_unique")
    return dict(name=path.name, location=digest(str(path)), sid=sid, stamp=stamp, details=details)


def _claim(path, auth):
    return path.with_name(".pending-" + auth.token)


def has_claim(item, auth):
    return os.path.lexists(_claim(_path(item), auth))


def restore(item, auth):
    path = _path(item)
    claim = _claim(path, auth)
    if not claim.exists():
        return
    with connection(_home() / "state_5.sqlite", write=True) as db:
        db.execute("BEGIN IMMEDIATE")
        require(not os.path.lexists(path) and file_stamp(claim) == item["stamp"]
                and _detail(db, item["sid"]) == item["details"], "codex_restore_uncertain")
        claim.rename(path)


def delete(item, auth):
    sid, path = item["sid"], _path(item)
    claim = _claim(path, auth)
    with connection(_home() / "state_5.sqlite", write=True) as db:
        _attach(db)
        auth.attach(db)
        db.execute("BEGIN IMMEDIATE")
        require(_detail(db, sid) == item["details"]
                and codex_archives(CodexAdapter(None), cleanup_sid=sid).get(path) == sid
                and not os.path.lexists(claim) and file_stamp(path) == item["stamp"], "codex_source_changed")
        path.rename(claim)
        require(file_stamp(claim) == item["stamp"], "codex_claim_changed")
        for table in _PROJECTIONS:
            db.execute(f"DELETE FROM history.{table} WHERE thread_id=?", (sid,))
        db.execute("DELETE FROM turns_db.turns WHERE rollout=?", (sid,))
        for table in ("thread_read_receipts", "thread_attachments", "thread_dynamic_tools"):
            db.execute(f"DELETE FROM {table} WHERE thread_id=?", (sid,))
        require(db.execute("DELETE FROM threads WHERE id=? AND archived=1 AND is_pinned=0",
                           (sid,)).rowcount == 1, "codex_archive_changed")
        auth.mark(db)


def _remove_index_entry(sid, token):
    index = _home() / "session_index.jsonl"
    if not index.is_file():
        return
    lock = index.with_name(index.name + ".lock")
    file_stamp(lock)
    with lock.open("r+b") as stream:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _rewrite_index(index, sid, token)


def _rewrite_index(index, sid, token):
    before = file_stamp(index)
    data = index.read_bytes()
    keep = b"".join(line for line in data.splitlines(keepends=True)
                    if not line.strip() or json.loads(line)["id"] != sid)
    if data == keep:
        return
    stage = index.with_name(".index-" + token)
    if os.path.lexists(stage):
        require(file_stamp(stage)[-1] == sha256(keep).hexdigest(), "index_stage_changed")
    else:
        with stage.open("xb") as stream:
            stream.write(keep)
            stream.flush()
            os.fsync(stream.fileno())
    require(file_stamp(index) == before, "codex_index_changed")
    os.replace(stage, index)


def finish(item, auth):
    path, sid = _path(item), item["sid"]
    with connection(_home() / "state_5.sqlite", write=True) as db:
        _attach(db)
        db.execute("BEGIN IMMEDIATE")
        for table, key in (("threads", "id"), ("thread_attachments", "thread_id"),
                           ("thread_read_receipts", "thread_id"), ("turns_db.turns", "rollout"),
                           *(("history." + table, "thread_id") for table in _PROJECTIONS)):
            require(not db.execute(f"SELECT 1 FROM {table} WHERE {key}=?", (sid,)).fetchone(),
                    "codex_delete_unverified")
        require(not os.path.lexists(path) and not any(
            p for folder in ("sessions", "archived_sessions")
            for pattern in (f"rollout-*{sid}.jsonl*", f"rollout-*{sid}_*.jsonl*")
            for p in (_home() / folder).rglob(pattern)), "codex_reappeared")
        _remove_index_entry(sid, auth.token)
        claim = _claim(path, auth)
        if os.path.lexists(claim):
            require(file_stamp(claim) == item["stamp"], "codex_claim_changed")
            claim.unlink()
