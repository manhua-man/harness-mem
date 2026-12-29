"""Delete one archived Hermes session under the same lock that proves it is eligible."""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import re

from harness_mem.adapters.archives import hermes_archive
from harness_mem.adapters.hermes.adapter import _export_state_session_rows, _find_state_db
from harness_mem.adapters.hermes.sqlite_cleanup import (
    _absence_verified, _cleanup_selection, _host_roots, _verify_path,
)
from harness_mem.commands.archive_journal import connection, file_stamp, require
from harness_mem.commands.knowledge_progress import digest


def _path(item):
    db = _find_state_db(Path.home())
    require(db and digest(str(db.absolute())) == item["location"], "hermes_profile_changed")
    _verify_path(db.absolute())
    return db.absolute()


def _companions(path, sid):
    require(re.fullmatch(r"[a-zA-Z0-9_-]+", sid), "invalid_hermes_id")
    result = {}
    for profile in _host_roots() | {path.parent}:
        other = profile / "state.db"
        if other != path and other.is_file():
            with connection(other) as db:
                require(not db.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone(),
                        "hermes_duplicate_profile")
        folder = profile / "sessions"
        names = [folder / (stem + ext) for stem in (sid, "session_" + sid)
                 for ext in (".json", ".jsonl")]
        for candidate in [*names, *folder.glob(f"request_dump_{sid}_*.json")]:
            if not os.path.lexists(candidate):
                continue
            require(profile == path.parent and candidate.parent.resolve() == folder,
                    "hermes_other_profile_copy")
            result[candidate.name] = file_stamp(candidate)
    return result


def _verified_exports(path, sid, messages):
    files = _companions(path, sid)
    contents = {row["content"] for row in messages if isinstance(row.get("content"), str)}
    for name in files:
        # Raw dumps can contain additional, never reviewed data. Only remove a
        # redundant, unambiguously attributed copy of a reviewed message.
        data = json.loads((path.parent / "sessions" / name).read_bytes())
        require(isinstance(data, dict) and data.get("session_id") == sid
                and set(data) <= {"text", "session_id", "cwd"} and data.get("text") in contents,
                "hermes_unreviewed_export")
    return files


def _snapshot(db, path, sid):
    row = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
    require(row and hermes_archive(dict(row)) == "archived", "hermes_not_archived")
    exported = _export_state_session_rows(db, sid)
    proof, ids, _ = _cleanup_selection(db, exported)
    files = _verified_exports(path, sid, exported["messages"])
    return dict(sid=sid, location=digest(str(path)), files=files, proof=proof,
                messages=list(ids), revision=sha256(exported["raw_bytes"]).hexdigest())


def capture(native):
    path = Path(native.record["path"]).absolute()
    _verify_path(path)
    with connection(path) as db:
        db.execute("BEGIN")
        item = _snapshot(db, path, native.session_id)
    require(item["revision"] == native.native_input_digest, "hermes_content_changed")
    return item


def delete(item, auth):
    path, sid = _path(item), item["sid"]
    with connection(path, write=True) as db:
        auth.attach(db)
        db.execute("BEGIN IMMEDIATE")
        require(_snapshot(db, path, sid) == item, "hermes_content_changed")
        require(db.execute("DELETE FROM messages WHERE session_id=?", (sid,)).rowcount
                == len(item["messages"]), "hermes_messages_changed")
        require(db.execute("DELETE FROM sessions WHERE id=? AND archived=1", (sid,)).rowcount == 1,
                "hermes_archive_changed")
        require(_absence_verified(db, sid, tuple(item["messages"])), "hermes_delete_unverified")
        auth.mark(db)


def finish(item, auth):
    path, sid = _path(item), item["sid"]
    with connection(path, write=True) as db:
        db.execute("BEGIN IMMEDIATE")
        require(_absence_verified(db, sid, tuple(item["messages"])), "hermes_delete_unverified")
        remaining = _companions(path, sid)
        require(all(item["files"].get(name) == stamp for name, stamp in remaining.items()),
                "hermes_companions_changed")
        for name, stamp in remaining.items():
            file = path.parent / "sessions" / name
            require(file_stamp(file) == stamp, "hermes_companions_changed")
            file.unlink()
        require(not _companions(path, sid), "hermes_companions_retained")
