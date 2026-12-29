"""Archive admission. Never infer archival from inactivity, age, or a missing index."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import sqlite3

from harness_mem.adapters.codex_rollout import rollout_files, rollout_stem


def codex_archives(adapter):
    """Find unambiguous archived paths without opening any rollout."""
    from harness_mem.native_source_cleanup import _codex_archive_path_matches, _probe_activity_lock

    active, archive = adapter.sessions_dir, adapter.archive_dir
    home = archive.parent
    state = home / "state_5.sqlite"
    if not state.is_file() or not archive.is_dir() or active.parent != home:
        return {}
    with closing(sqlite3.connect(state.absolute().as_uri() + "?mode=ro", uri=True, timeout=.25)) as db:
        db.execute("BEGIN")
        rows = db.execute("SELECT id, rollout_path FROM threads WHERE archived=1 AND is_pinned=0").fetchall()
        busy = {x for pair in db.execute(
            "SELECT parent_thread_id, child_thread_id FROM thread_spawn_edges WHERE lower(status)='open'"
        ) for x in pair}
    paths = defaultdict(list)
    for base in (active, archive):
        if not base.is_dir():
            continue
        for path in rollout_files(base, recursive=True):
            stem = rollout_stem(path).removeprefix("rollout-")
            # Filenames can include a timestamp or just the native id.
            paths[stem].append(path)
            for i, char in enumerate(stem):
                if char == "-":
                    paths[stem[i + 1:]].append(path)
    result = {}
    for sid, indexed in rows:
        if not isinstance(sid, str) or not sid or sid in busy or len(paths[sid]) != 1:
            continue
        path = paths[sid][0]
        if (path.parent == archive and path.resolve() == path.absolute()
                and _codex_archive_path_matches(path, indexed)
                and _probe_activity_lock(home / "thread-writer-locks" / (sid + ".lock")) == "inactive"):
            result[path] = sid
    return result


def hermes_archive(row):
    state = row.get("archived")
    if type(state) is not int or state not in (0, 1):
        return "unknown"
    if not state:
        return "not_archived"
    if (not row.get("ended_at") or row.get("end_reason") in (None, "", "compression")
            or row.get("pinned") or row.get("handoff_state")):
        return "unknown"
    return "archived"


def opencode_archive(row):
    stamp = row.get("time_archived")
    if stamp is None:
        return "not_archived" if "time_archived" in row else "unknown"
    if type(stamp) is not int or stamp <= 0:
        return "unknown"
    busy, idle = row.get("time_busy"), row.get("time_idle")
    if any(x is not None and type(x) is not int for x in (busy, idle)):
        return "unknown"
    if (busy or 0) > (idle or 0):
        return "unknown"
    return "archived"
