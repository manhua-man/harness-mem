"""Metadata-only checkpoints. No conversation, excerpts or copies of knowledge."""
from __future__ import annotations

from collections import Counter, defaultdict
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


def version_key(native, project_root):
    """Bind discovery, review and recovery to the same native version."""
    return digest([native.client, native.session_id, project_root, native.source_uri,
                   native.native_digest, native.native_input_digest])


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
            CREATE TABLE IF NOT EXISTS packet_checks (
              job TEXT PRIMARY KEY, covered TEXT DEFAULT '[]', review TEXT DEFAULT '{}');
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


UNRESOLVED = {"UNANSWERED", "PARTIAL", "STALE"}


def review_pending(proof):
    return bool(proof.get("skip_reason") == "unverified"
                or proof.get("independent", {}).get("missing")
                or "unverified" in proof.get("points", {}).values()
                or UNRESOLVED.intersection(proof.get("verdicts", {}).values()))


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


def host_summary(result, clients):
    """Distinguish an empty inventory, a host without archive evidence and a failed scan."""
    from harness_mem.commands.session_inventory import ARCHIVE_CLIENTS, inventory_clients

    processing, issues, reviews = defaultdict(Counter), defaultdict(Counter), Counter()
    for row in result.get("sessions", []):
        if row.get("ownership") in {"project", "source"}:
            processing[row["client"]][row["processing"]] += 1
            if row.get("review_pending"):
                reviews[row["client"]] += 1
    for issue in result.get("issues", []):
        issues[issue["client"]][issue["reason"]] += issue.get("count", 1)
    return {client: dict(archive_supported=client in ARCHIVE_CLIENTS,
                         sessions=sum(processing[client].values()), processing=dict(processing[client]),
                         issues=dict(issues[client]), **({"review_pending": reviews[client]} if reviews[client] else {}))
            for client in inventory_clients(clients)}


_AUTO_EMPTY = digest(dict(outcome="empty_draft", pending=[], conflicts=[], session_notes=[], decisions=None))


def _lookup(root, db, rows):
    """Recheck alternate locators together. Never retain the reread conversation bodies."""
    from harness_mem.commands.session_inventory import collect_session_inventory, resolve_session_scope

    found = {}
    groups = defaultdict(list)
    for row in rows:
        if row["ownership"] not in {"source", "project"} or row["readability"] in {"excluded", "unreadable"}:
            continue
        ref = row["reference_id"]
        item = db.execute("SELECT w.* FROM aliases a JOIN work w ON a.job=w.job WHERE a.ref=?", (ref,)).fetchone()
        # Old automatic skips did not bind an assistant-only answer to its native
        # bytes. An explicit user review (even one called "empty_draft") has a
        # different request digest. Keep broken receipts visible to check().
        if item and not (row["client"] == "codex" and item["state"] == "skipped"
                         and item["request"] == _AUTO_EMPTY and check(root, item) == "skipped"
                         and "review" not in json.loads(item["receipt"])):
            found[ref] = item
            continue
        if row.get("origin") != "native":
            continue
        if item or db.execute("SELECT 1 FROM aliases WHERE ref=?", (locator(row),)).fetchone():
            groups[row["client"], row.get("archive_state") == "archived"].append(row)

    # Each discovery result has a single scope. Recheck admission and the
    # exact metadata reference before using a digest from that scope.
    for (client, archived), selected in groups.items():
        try:
            name, workspace = (("global", None) if selected[0].get("scope") == "all"
                               else resolve_session_scope(root, sessions=selected))
            inventory = collect_session_inventory(
                root, project_root=workspace, project_name=name, clients=[client],
                selected_sessions=selected, archived_only=archived, versions_only=True,
            )
        except (OSError, ValueError):
            continue
        for row in selected:
            ref = row["reference_id"]
            if ref not in inventory.versions:
                continue
            key, owner = inventory.versions[ref]
            item = db.execute("SELECT * FROM work WHERE job=? AND project=?", (key, owner)).fetchone()
            if item:
                found[ref] = item
            else:
                row["processing"] = "pending"
    return found


def annotate(root, result):
    if not result.get("success") or not (root / FILE).is_file():
        return result
    with progress(root, readonly=True) as db:
        if not exists(db, "runs"):
            return result
        active = set()
        rows = result.get("sessions", [])
        jobs = _lookup(root, db, rows)
        for row in rows:
            if row["ownership"] not in {"source", "project"}:
                continue
            item = jobs.get(row["reference_id"])
            if not item:
                continue
            row["processing"] = check(root, item)
            if row["processing"] in {"completed", "skipped"}:
                if review_pending(json.loads(item["receipt"])):
                    row["review_pending"] = True
                    workspace = "" if row.get("scope") == "all" else normalized_root(row["project_root"])
                    row["review_batches"] = [r[0] for r in db.execute("""
                        SELECT DISTINCT r.id FROM selections s JOIN runs r ON s.batch=r.id
                        WHERE s.job=? AND r.root=? AND r.archived=1 AND r.id LIKE 'notes-packet1-%'""",
                        (item["job"], workspace))]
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
