"""Checkpoint native reading without persisting conversation text or evidence."""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import uuid

from harness_mem.storage.canonical_store import CanonicalStoreRuntime

PREFIX = "notes-"
PAGE_CHARS = 56000
_FIELDS = ("client", "session_id", "source_id", "source_revision", "reference_id", "scope",
           "project_root", "project_name")
_PRIVATE = re.compile(
    r"(?i)\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b|rollout-[^\s]*\.jsonl|"
    r"codex://threads/|(?:sk-|ghp_|xox[baprs]-)[\w-]{18,}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)


def _digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _notes(values, project, sid):
    if not isinstance(values, list):
        raise ValueError("notes must be a list")
    entries = {}
    for note in values:
        if not isinstance(note, dict) or set(note) - {"title", "text", "project"}:
            raise ValueError("use only project, title and text; omit quotes and source references")
        fields = (note.get("project", project), note.get("title"), note.get("text"))
        if not all(isinstance(x, str) and x.strip() for x in fields):
            raise ValueError("project, title and text must be nonempty strings")
        owner, title, text = (x.strip() for x in fields)
        if any(_PRIVATE.search(x) or (len(sid) >= 8 and sid in x) for x in fields):
            raise ValueError("remove session identifiers, source paths and credentials")
        key = str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(
            [owner, title, text], ensure_ascii=False, separators=(",", ":"))))
        entries[key] = dict(id=key, project_name=owner, module_path=[title], title=title, statement=text)
    return entries


def _commit(root, entries):
    if not entries:
        return
    # Content-addressed inserts. If a crash occurs before the offset is advanced,
    # re-reading the same page can never create another copy of a saved entry.
    with closing(CanonicalStoreRuntime(root)) as store:
        changes = []
        stamp = datetime.now(timezone.utc).isoformat()
        for key, entry in entries.items():
            if store.get_payload("knowledge_entries", key) is None:
                payload = dict(entry, created_at=stamp, updated_at=stamp, verified_at=stamp)
                changes.append(dict(operation="upsert", collection="knowledge_entries",
                                    entity_id=key, payload=payload, expected_sha256=None))
        if changes:
            store.apply_payload_transaction(idempotency_key=str(uuid.uuid4()), mutations=changes)
        for key, entry in entries.items():
            actual = store.get_payload("knowledge_entries", key)
            if not actual or not all(actual.get(k) == v for k, v in entry.items()):
                raise RuntimeError("knowledge readback failed")


@contextmanager
def _progress(root):
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / "distill-progress.sqlite", timeout=30)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete=ON")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS batches (id TEXT PRIMARY KEY, paused INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS members (batch TEXT, ref TEXT, PRIMARY KEY(batch,ref));
            CREATE TABLE IF NOT EXISTS jobs (
              ref TEXT PRIMARY KEY, pending TEXT, pos INTEGER DEFAULT 0, state TEXT DEFAULT 'pending',
              last_page TEXT, last_request TEXT, saved INTEGER DEFAULT 0);
        """)
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db


def _rows(db, batch):
    return db.execute("""SELECT j.* FROM members m JOIN jobs j ON j.ref=m.ref
                        WHERE m.batch=? ORDER BY m.rowid""", (batch,)).fetchall()


def status(root, batch):
    file = root / "distill-progress.sqlite"
    if not file.is_file():
        raise ValueError("unknown knowledge batch")
    with closing(sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = _rows(db, batch)
        if not rows:
            raise ValueError("unknown knowledge batch")
        return dict(success=True, batch_id=batch, sessions=[
            dict(reference_id=r["ref"], status=r["state"], saved=r["saved"]) for r in rows])


def annotate(root, result):
    file = root / "distill-progress.sqlite"
    if not result.get("success") or not file.is_file():
        return result
    with closing(sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        done = dict(db.execute("SELECT ref,state FROM jobs WHERE pending IS NULL"))
        for row in result.get("sessions", []):
            if row.get("reference_id") in done:
                row["processing"] = done[row["reference_id"]]
        if "counts" in result and "processing" in result["counts"]:
            from collections import Counter
            result["counts"]["processing"] = dict(Counter(
                r["processing"] for r in result["sessions"] if r["ownership"] in {"source", "project"}))
        active = db.execute("""SELECT DISTINCT m.batch FROM members m JOIN jobs j
                               ON j.ref=m.ref WHERE j.pending IS NOT NULL""")
        result["unfinished_knowledge_batches"] = [r[0] for r in active]
    return result


def _read(agent, row):
    selected = json.loads(row["pending"])
    root = None if selected.get("scope") == "all" else selected.get("project_root")
    page = agent.source(selected, project_root=root, offset=row["pos"], page_chars=PAGE_CHARS)
    if not page.get("success") or not page.get("revision_verified"):
        raise ValueError(page.get("error") or "native session changed or unavailable")
    return page


def _display(batch, row, page):
    return dict(success=True, batch_id=batch, page=f"{batch}:{row['ref']}:{row['pos']}:{page['content_sha256']}",
                project=page["verified_session"]["project_name"], content=page["content"],
                offset=row["pos"], total_chars=page["total_chars"], last=page["next_offset"] is None)


def open_batch(agent, sessions, batch, project_root, archived_only, pause, resume):
    if bool(sessions) == bool(batch) or (pause and resume):
        raise ValueError("provide a session selection or one existing batch and one action")
    with _progress(agent.data_dir) as db:
        if sessions:
            if any(r.get("origin") != "native" or not r.get("source_revision", "").startswith("metadata:")
                   or r.get("ownership") not in {"source", "project"}
                   or (archived_only and r.get("archive_state") != "archived") for r in sessions):
                raise ValueError("select eligible native sessions from the inventory")
            if project_root and any(r.get("scope") == "all" or
                                    Path(r["project_root"]).resolve() != Path(project_root).resolve()
                                    for r in sessions):
                raise ValueError("session outside selected project")
            batch = PREFIX + _digest([r["reference_id"] for r in sessions])
            db.execute("INSERT OR IGNORE INTO batches(id) VALUES(?)", (batch,))
            for r in sessions:
                pending = json.dumps({k: r[k] for k in _FIELDS if k in r})
                db.execute("INSERT OR IGNORE INTO jobs(ref,pending) VALUES(?,?)", (r["reference_id"], pending))
                db.execute("INSERT OR IGNORE INTO members VALUES(?,?)", (batch, r["reference_id"]))
        if pause or resume:
            db.execute("UPDATE batches SET paused=? WHERE id=?", (int(pause), batch))
        state = db.execute("SELECT paused FROM batches WHERE id=?", (batch,)).fetchone()
        if not state:
            raise ValueError("unknown knowledge batch")
        if state[0]:
            return dict(success=True, batch_id=batch, paused=True)
        rows = _rows(db, batch)
        row = next((r for r in rows if r["pending"]), None)
        if row is None:
            return dict(success=True, batch_id=batch, status="completed", sessions=len(rows),
                        saved=sum(r["saved"] for r in rows))
    return _display(batch, row, _read(agent, row))


def action(agent, token, *, notes=None, query=None, where="conversation", offset=0):
    batch, ref, pos, digest = token.split(":")
    with _progress(agent.data_dir) as db:
        row = db.execute("""SELECT j.* FROM jobs j JOIN members m ON m.ref=j.ref
                            JOIN batches b ON b.id=m.batch WHERE m.batch=? AND j.ref=? AND NOT b.paused""",
                         (batch, ref)).fetchone()
        if not row:
            raise ValueError("unknown or paused page")
        if query is None and row["last_page"] == token and row["last_request"] == _digest(notes):
            return dict(success=True, batch_id=batch, replay=True, saved=row["saved"])
        if not row["pending"] or row["pos"] != int(pos):
            raise ValueError("stale page")
        page = _read(agent, row)
        if page["content_sha256"] != digest:
            raise ValueError("native session changed; inspect again")
        if query is not None:
            if not query.strip() or offset < 0:
                raise ValueError("provide a nonempty query and a nonnegative offset")
            if where == "knowledge":
                from harness_mem.search import search
                return search(query, mode="knowledge", data_dir=agent.data_dir)
            if where != "conversation":
                raise ValueError("choose conversation or knowledge")
            body = page["content"]
            at = body.find(query, offset)
            return dict(success=True, passage=body[max(0, at-300):at+len(query)+300] if at >= 0 else "",
                        more=at+len(query) if at >= 0 else None)
        source = page["verified_session"]
        entries = _notes(notes, source["project_name"], source["session_id"])
        _commit(agent.data_dir, entries)
        last = page["next_offset"] is None
        count = row["saved"] + len(entries)
        state = ("completed" if count else "skipped") if last else "pending"
        db.execute("""UPDATE jobs SET pending=?, pos=?, state=?, last_page=?, last_request=?, saved=?
                      WHERE ref=?""", (None if last else row["pending"], page["end"], state, token,
                                      _digest(notes), count, ref))
        return dict(success=True, batch_id=batch, saved=len(entries), status=state)
