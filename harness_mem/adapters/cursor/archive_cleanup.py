"""Control a single verified local Cursor store. Never remove a shared database."""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

from harness_mem.adapters.cursor import sqlite_cleanup as native_cleanup
from harness_mem.commands.archive_journal import file_stamp, require


def _plan(item):
    source = SimpleNamespace(
        client="cursor", session_id=item["sid"], project_root=item["workspace"],
        source_uri=item["uri"], metadata={"native_input_sha256": item["revision"],
                                         "cursor_cleanup_primary_sha256": item["primary"]},
    )
    plan = native_cleanup.plan_cursor_cleanup(source)
    require(plan.supported and not plan.retained and not plan.search_database
            and plan.primary_sha256 == item["primary"], "cursor_local_archive_unverified")
    return plan


def capture(native):
    require(native.archive_state == "archived" and native.cursor_cleanup_primary_sha256
            and len(set(native.project_roots or [])) == 1
            and not native.cursor_cleanup_search_sha256, "cursor_other_store_or_unknown_owner")
    item = dict(sid=native.session_id, workspace=native.project_roots[0],
                uri=native.source_uri, revision=native.native_digest,
                primary=native.cursor_cleanup_primary_sha256)
    item["locator"] = _plan(item).locator_sha256
    return item


def delete(item, auth):
    result = native_cleanup.apply_cursor_cleanup(
        _plan(item), data_dir=auth.file.parent, receipt_id=auth.token, recovery=auth)
    require(result["status"] == "deleted", result["reason_codes"][0])


def finish(item, auth):
    require(native_cleanup.cursor_receipt_absence_verified(item["locator"], item["sid"]),
            "cursor_delete_unverified")
    discard_snapshot(item, auth)


def discard_snapshot(item, auth):
    backup = native_cleanup._backup_path(auth.file.parent, auth.token)
    # Only this operation's private snapshot sidecars are eligible. Never
    # unlink a host WAL, an open transaction, or an unverified preimage.
    companions = [Path(str(backup) + suffix) for suffix in ("-wal", "-shm", "-journal")]
    for path in companions:
        if os.path.lexists(path):
            require(file_stamp(path)[2] == 0 or path.name.endswith("-shm"), "cursor_backup_busy")
    if os.path.lexists(backup):
        from contextlib import closing
        import sqlite3
        file_stamp(backup)
        with closing(sqlite3.connect(backup.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            require(native_cleanup.capture_primary_witness(db, item["sid"]) == item["primary"],
                    "cursor_backup_changed")
    for path in companions:
        path.unlink(missing_ok=True)
    backup.unlink(missing_ok=True)
    require(not any(os.path.lexists(p) for p in [backup, *companions]), "cursor_backup_retained")
