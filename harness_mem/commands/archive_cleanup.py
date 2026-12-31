"""Authorized cleanup for completed, archive-bound knowledge jobs."""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from harness_mem.adapters.codex import archive_cleanup as codex
from harness_mem.adapters.cursor import archive_cleanup as cursor
from harness_mem.adapters.hermes import archive_cleanup as hermes
from harness_mem.commands.archive_journal import Authorization, Retain, require
from harness_mem.commands import knowledge_writer
from harness_mem.commands.knowledge_progress import (
    FILE, check, digest, exists, members, note_path, paused, progress, review_pending, scope,
)

# OpenCode's native event writer can acknowledge a concurrent unarchive after
# deletion. Never create a deletion authorization for it, even on manual apply.
_HANDLERS = {"codex": codex, "cursor": cursor, "hermes": hermes}
_ERRORS = (OSError, ValueError, TypeError, KeyError, sqlite3.Error)
_DENIED = {"success": False, "error": "no_source_deletion_for_knowledge_batches"}


def bind(db, native, job):
    """Bind metadata at selection. A later request must rediscover the same input."""
    handler = _HANDLERS.get(native.client)
    if not handler or native.readability != "readable":
        return
    try:
        item = handler.capture(native)
    except _ERRORS:
        return  # An unsupported deletion layout must never prevent reading.
    db.execute("""INSERT OR IGNORE INTO cleanup(job,client,identity,seal)
                  VALUES(?,?,?,?)""", (job, native.client, digest(native.session_id), digest(item)))


def _eligible(root, db, batch, row):
    run = scope(db, batch)
    require(run["archived"] and not run["stopped"] and not paused(db, row["job"]), "not_an_active_archive_batch")
    require(check(root, row) in {"completed", "skipped"}, "review_incomplete")
    proof = json.loads(row["receipt"])
    require(not proof.get("legacy_job") and not proof.get("pending") and not proof.get("conflicts"),
            "review_incomplete")
    require(not review_pending(proof), "review_incomplete")
    require(knowledge_writer.can_cleanup(root, proof["bindings"]), "knowledge_evidence_changed")
    require(row["client"] in _HANDLERS, "host_retained")
    grant = db.execute("SELECT * FROM cleanup WHERE job=? AND client=?", (row["job"], row["client"])).fetchone()
    require(grant is not None, "archive_not_proven")
    return grant


def _current(root, grant, handler):
    from harness_mem.commands.knowledge_pages import _selection
    from harness_mem.commands.session_inventory import collect_session_inventory

    rows = collect_session_inventory(root, clients=[grant["client"]], lightweight=True, archived_only=True).rows
    selected = [r for r in rows if r.get("origin") == "native" and digest(r["session_id"]) == grant["identity"]]
    require(len(selected) == 1, "archive_missing_changed_or_ambiguous")
    _, _, verified = _selection(root, selected, None, True)
    _, _, native, job = verified[0]
    require(job == grant["job"], "reviewed_revision_changed")
    item = handler.capture(native)
    require(digest(item) == grant["seal"], "cleanup_inputs_changed")
    return item


def _retire(root, db, job, batch, proof):
    # A shared job can belong to several unfinished batches. Retain their
    # completion summaries and explicit handoffs until those batches finish.
    db.execute("DELETE FROM cleanup WHERE job=?", (job,))
    db.execute("DELETE FROM selections WHERE job=? AND batch=?", (job, batch))
    if not db.execute("SELECT 1 FROM selections WHERE batch=?", (batch,)).fetchone():
        db.execute("DELETE FROM runs WHERE id=?", (batch,))
    if db.execute("SELECT 1 FROM selections WHERE job=?", (job,)).fetchone():
        return
    if proof.get("note") and not proof.get("explicit_notes"):
        note_path(root, job).unlink(missing_ok=True)
    db.execute("DELETE FROM aliases WHERE job=?", (job,))
    db.execute("DELETE FROM work WHERE job=?", (job,))


def _apply(root, batch, row, grant, handler):
    job = row["job"]
    if grant["token"]:
        item = json.loads(grant["intent"])
        require(grant["batch"] == batch and digest(item) == grant["seal"], "recovery_scope_changed")
        auth = Authorization(root, job, grant["token"])
    else:
        item = _current(root, grant, handler)
        auth = Authorization(root, job, str(uuid4()))
        with progress(root) as db:
            _eligible(root, db, batch, row)
            changed = db.execute("""UPDATE cleanup SET batch=?,token=?,intent=?
                                    WHERE job=? AND token IS NULL AND seal=?""",
                                 (batch, auth.token, json.dumps(item), job, grant["seal"])).rowcount
            require(changed == 1, "already_claimed")
    if not grant["committed"]:
        if handler is codex:
            codex.restore(item, auth)
        # Revalidate the host version, identity and the completed knowledge
        # before opening the conditional native write transaction.
        try:
            _current(root, grant, handler)
            handler.delete(item, auth)
        except Retain:
            # Do not replay a revoked request after a later re-archive. Keep
            # the journal if rollback left an exact file claim to reconcile.
            if handler is cursor:
                # The original may have been reopened after a rolled-back
                # transaction left the private preimage on disk.
                cursor.discard_snapshot(item, auth)
            if not (handler is codex and codex.has_claim(item, auth)):
                with progress(root) as db:
                    db.execute("""UPDATE cleanup SET batch=NULL,token=NULL,intent=NULL
                                  WHERE job=? AND token=? AND committed=0""", (job, auth.token))
            raise
    with progress(root, readonly=True) as db:
        current = _eligible(root, db, batch, row)
        require(current["token"] == auth.token and current["committed"], "commit_unverified")
    handler.finish(item, auth)
    with progress(root) as db:
        current = _eligible(root, db, batch, row)
        require(current["token"] == auth.token and current["committed"], "commit_unverified")
        _retire(root, db, job, batch, json.loads(row["receipt"]))


def _one(root, batch, row, apply):
    base = dict(client=row["client"], reference_id=row["ref"])
    if row["client"] == "opencode":
        return dict(base, status="retained", reason="opencode_distill_only")
    try:
        with progress(root, readonly=True) as db:
            grant = _eligible(root, db, batch, row)
        handler = _HANDLERS[row["client"]]
        if not apply:
            if not grant["token"]:
                _current(root, grant, handler)
            return dict(base, status="recoverable" if grant["token"] else "ready")
        _apply(root, batch, row, grant, handler)
        return dict(base, status="deleted")
    except _ERRORS as exc:
        reason = str(exc) if isinstance(exc, Retain) else "cleanup_requires_review"
        return dict(base, status="retained", reason=reason)


def cleanup(root: Path, batch, *, apply=False):
    """No batch means resume only previously authorized, unfinished deletions."""
    # No progress database (or one from before cleanup was supported)
    # means there is no interrupted operation to resume on first use.
    empty = dict(success=True, applied=apply, counts={}, sessions=[])
    if not (root / FILE).is_file():
        return empty if batch is None else _DENIED.copy()
    with progress(root, readonly=True) as db:
        if not exists(db, "cleanup"):
            return empty if batch is None else _DENIED.copy()
        if batch is None:
            targets = [(item["batch"], row) for item in db.execute(
                "SELECT batch,job FROM cleanup WHERE token IS NOT NULL"
            ) for row in members(db, item["batch"]) if row["job"] == item["job"]]
        else:
            run = scope(db, batch)
            if not run["archived"]:
                return _DENIED.copy()
            targets = [(batch, row) for row in members(db, batch)]
            if not any(row["client"] == "opencode" or db.execute(
                "SELECT 1 FROM cleanup WHERE job=?", (row["job"],)).fetchone() for _, row in targets):
                return _DENIED.copy()
            if any(check(root, row) not in {"completed", "skipped"} for _, row in targets):
                return {"success": False, "error": "batch_not_verified"}
    results = [_one(root, key, row, apply) for key, row in targets]
    counts = dict(Counter(row["status"] for row in results))
    return dict(success=not counts.get("retained"), applied=apply, counts=counts, sessions=results)
