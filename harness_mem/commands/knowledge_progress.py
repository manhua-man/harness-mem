"""Metadata-only checkpoints. No conversation, excerpts or copies of knowledge."""
from __future__ import annotations

from collections import Counter
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import sqlite3

from harness_mem.adapters.source_inspection import normalized_root
from harness_mem.commands import knowledge_writer

PREFIX = "notes-"
FILE = "distill-progress.sqlite"


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


@contextmanager
def progress(root, *, readonly=False):
    path = root / FILE
    if readonly:
        if not path.is_file():
            raise ValueError("unknown knowledge batch")
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            yield db
        return
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=30)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete=ON")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS runs (
              id TEXT PRIMARY KEY, root TEXT, project TEXT, archived INTEGER, paused INTEGER DEFAULT 0,
              stopped TEXT);
            CREATE TABLE IF NOT EXISTS selections (
              batch TEXT, ref TEXT, job TEXT, client TEXT, PRIMARY KEY(batch,ref));
            CREATE INDEX IF NOT EXISTS shared_job ON selections(job);
            CREATE TABLE IF NOT EXISTS work (
              job TEXT PRIMARY KEY, project TEXT, pending TEXT, pos INTEGER DEFAULT 0,
              hints TEXT DEFAULT '[]', state TEXT DEFAULT 'pending', token TEXT, request TEXT,
              receipt TEXT, saved INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS aliases (ref TEXT PRIMARY KEY, job TEXT);
            CREATE TABLE IF NOT EXISTS cleanup(
              job TEXT PRIMARY KEY, client TEXT NOT NULL, identity TEXT NOT NULL, seal TEXT NOT NULL,
              batch TEXT, token TEXT UNIQUE, intent TEXT, committed INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS namespaces (root TEXT PRIMARY KEY, project TEXT UNIQUE);
        """)
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db


def exists(db, table):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()


def namespaces(root):
    if (root / FILE).is_file():
        with progress(root, readonly=True) as db:
            if exists(db, "namespaces"):
                return dict(db.execute("SELECT root,project FROM namespaces"))
    return {}


def scope(db, batch, project_root=None, project_name=None):
    run = exists(db, "runs") and db.execute("SELECT * FROM runs WHERE id=?", (batch,)).fetchone()
    if not run:
        raise ValueError("unknown knowledge batch")
    if ((project_root and normalized_root(project_root) != run["root"])
            or (project_name and project_name != run["project"])):
        raise ValueError("batch belongs to another project")
    return run


def members(db, batch):
    return db.execute("""SELECT w.*,s.ref,s.client FROM selections s JOIN work w ON s.job=w.job
                         WHERE batch=? ORDER BY s.rowid""", (batch,)).fetchall()


def paused(db, job):
    if exists(db, "batches") and db.execute("""
            SELECT 1 FROM batches b JOIN members m ON m.batch=b.id JOIN aliases a ON a.ref=m.ref
            WHERE b.paused=1 AND a.job=? AND NOT EXISTS (SELECT 1 FROM runs WHERE id=b.id)""",
            (job,)).fetchone():
        return True
    return db.execute("""SELECT 1 FROM selections s JOIN runs r ON r.id=s.batch
                         WHERE s.job=? AND r.paused=1""", (job,)).fetchone() is not None


def note_path(root, job):
    return root / "distill-notes" / (job + ".md")


def check(root, row):
    """Completed jobs must still be provable, including explicit supersession."""
    if row["state"] == "pending":
        return "pending"
    try:
        proof = json.loads(row["receipt"])
        if proof["job"] != row["job"] or proof["state"] != row["state"]:
            return "needs_verification"
        if proof.get("legacy_job"):
            from harness_mem.commands.knowledge_legacy import completed
            return row["state"] if completed(root, proof["legacy_job"]) else "needs_verification"
        if bool(proof["bindings"]) != (row["state"] == "completed"):
            return "needs_verification"
        if proof["bindings"] and not knowledge_writer.verify(root, proof["bindings"]):
            return "needs_verification"
        if proof["note"] and sha256(note_path(root, row["job"]).read_bytes()).hexdigest() != proof["note"]:
            return "needs_verification"
        if not proof["note"]:
            if proof.get("pending") or proof.get("conflicts") or proof.get("explicit_notes"):
                return "needs_verification"
            if not proof["bindings"] and not (proof.get("skip_verified") and row["state"] == "skipped"):
                return "needs_verification"
        return row["state"]
    except (OSError, TypeError, ValueError, KeyError, sqlite3.Error):
        return "needs_verification"


def old_members(db, batch, project_root=None, project_name=None):
    if not exists(db, "batches"):
        raise ValueError("unknown knowledge batch")
    old = db.execute("""SELECT j.ref,j.pending,j.saved,b.paused FROM batches b JOIN members m ON b.id=m.batch
                        JOIN jobs j ON j.ref=m.ref WHERE b.id=? ORDER BY m.rowid""", (batch,)).fetchall()
    if not old:
        raise ValueError("unknown knowledge batch")
    for row in old:
        selected = json.loads(row["pending"]) if row["pending"] else {}
        device = selected.get("scope") == "all"
        if ((project_root and (device or normalized_root(project_root) != normalized_root(selected.get("project_root", ""))))
                or (project_name and project_name != ("global" if device else selected.get("project_name")))):
            raise ValueError("batch belongs to another project")
    return old


def status(root, batch, project_root=None, project_name=None):
    with progress(root, readonly=True) as db:
        if not exists(db, "runs") or not db.execute("SELECT 1 FROM runs WHERE id=?", (batch,)).fetchone():
            old = old_members(db, batch, project_root, project_name)
            return dict(success=True, batch_id=batch, sessions=[
                dict(reference_id=r["ref"], status="pending" if r["pending"] else "needs_verification",
                     saved=r["saved"]) for r in old])
        scope(db, batch, project_root, project_name)
        return dict(success=True, batch_id=batch, sessions=[
            dict(reference_id=r["ref"], status=check(root, r), saved=r["saved"]) for r in members(db, batch)])


def locator(row):
    return digest([row["client"], row["session_id"], normalized_root(row.get("project_root", ""))])


def _lookup(root, db, row):
    item = db.execute("""SELECT w.* FROM aliases a JOIN work w ON a.job=w.job WHERE a.ref=?""",
                      (row["reference_id"],)).fetchone()
    # An alternate scope or a changed mtime invalidates the discovery reference.
    # A locator hit is only a hint. Prove the content again before claiming success.
    if item or row.get("origin") != "native":
        return item
    if not db.execute("SELECT 1 FROM aliases WHERE ref=?", (locator(row),)).fetchone():
        return None
    from harness_mem.commands.knowledge_pages import _selection
    try:
        _, _, verified = _selection(root, [row], None, row.get("archive_state") == "archived")
    except (ValueError, OSError):
        return None
    return db.execute("SELECT * FROM work WHERE job=?", (verified[0][-1],)).fetchone()


def annotate(root, result):
    if not result.get("success") or not (root / FILE).is_file():
        return result
    with progress(root, readonly=True) as db:
        if not exists(db, "runs"):
            return result
        active = set()
        for row in result.get("sessions", []):
            if row["ownership"] not in {"source", "project"}:
                continue
            item = _lookup(root, db, row)
            if not item:
                continue
            row["processing"] = check(root, item)
            if row["processing"] in {"completed", "skipped"}:
                continue
            workspace = "" if row.get("scope") == "all" else normalized_root(row["project_root"])
            for run in db.execute("""SELECT r.* FROM runs r JOIN selections s ON r.id=s.batch
                                  WHERE s.job=? AND r.root=?""", (item["job"], workspace)):
                if run["id"] in active or (workspace and run["project"] != row["project_name"]):
                    continue
                active.add(run["id"])
                args = dict(batch_id=run["id"])
                state = "stopped" if run["stopped"] else "paused" if run["paused"] else "pending"
                result.setdefault("batches", []).append(dict(
                    **args, state=state, status=state, scope="project" if workspace else "all",
                    project_name=run["project"], project_root=workspace, paused=bool(run["paused"]),
                    inspect_arguments=args, resume_arguments=args,
                    continue_arguments=dict(**args, continue_batch=True)))
        if active:
            result["batch_count"] = len(result["batches"])
            continuation = result.setdefault("batch_continuation", {})
            refs = continuation.setdefault("references", [])
            refs.extend(b["resume_arguments"] for b in result["batches"]
                        if b["batch_id"] in active and b["state"] != "stopped")
            continuation.update(candidate_count=len(refs),
                                resolution="unique" if len(refs) == 1 else "ambiguous" if refs else "none")
        if "counts" in result and "processing" in result["counts"]:
            result["counts"]["processing"] = dict(Counter(
                r["processing"] for r in result["sessions"] if r["ownership"] in {"source", "project"}))
        result["unfinished_knowledge_batches"] = sorted(active)
    return result
