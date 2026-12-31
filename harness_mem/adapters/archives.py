"""Archive admission. Never infer archival from inactivity, age, or a missing index."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
import re
import sqlite3

from harness_mem.adapters.codex_rollout import is_compressed_rollout, rollout_files, rollout_stem

_UUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
_CONTINUATION = re.compile(rf"(?:^|-)({_UUID})_{_UUID}$", re.I)
_IDENTITY = re.compile(r"[a-zA-Z0-9_-]+")


def _codex_state(home):
    # A new host schema can be read if all the required columns still exist.
    # Never silently fall back to an older index when the latest is unreadable.
    versions = {int(m[1]): p for p in home.glob("state_*.sqlite")
                if (m := re.fullmatch(r"state_(\d+)\.sqlite", p.name))}
    return versions[max(versions)] if versions else None


def codex_rollout_locations(active, archive, selected):
    """Index names only. The adapter must still check the actual session header."""
    paths = defaultdict(list)
    for base in (active, archive):
        if not base.is_dir():
            continue
        for path in rollout_files(base, recursive=True):
            stem = rollout_stem(path).removeprefix("rollout-")
            # Desktop continuations can end in <original UUID>_<continuation UUID>.
            # This secondary UUID does not own the original thread's conversation.
            if pair := _CONTINUATION.search(stem):
                if pair[1] in selected:
                    paths[pair[1]].append(path)
                continue
            if stem in selected:
                paths[stem].append(path)
            for i, char in enumerate(stem):
                if char == "-" and stem[i + 1:] in selected:
                    paths[stem[i + 1:]].append(path)
    return paths


def codex_archives(adapter, *, issues=None, cleanup_sid=None):
    """Separate read admission from the stricter single-file deletion preflight."""
    from harness_mem.native_source_cleanup import _codex_archive_locator, _codex_archive_path_matches, _probe_activity_lock

    active, archive = adapter.sessions_dir, adapter.archive_dir
    home = archive.parent
    state = _codex_state(home)
    if not archive.is_dir() or active.parent != home:
        return {}
    if state is None or not state.is_file():
        if issues is not None:
            issues.append(dict(level="warning", code="codex_archive_index_missing",
                               message="Codex archive index unavailable"))
        return {}
    if cleanup_sid is not None and state.name != "state_5.sqlite":
        return {}
    with closing(sqlite3.connect(state.absolute().as_uri() + "?mode=ro", uri=True, timeout=.25)) as db:
        db.execute("BEGIN")
        threads = {sid: (archived, pinned, path) for sid, archived, pinned, path in db.execute(
            "SELECT id, archived, is_pinned, rollout_path FROM threads")}
        linked = defaultdict(set)
        for parent, child in db.execute(
                "SELECT parent_thread_id, child_thread_id FROM thread_spawn_edges WHERE lower(status)='open'"):
            linked[parent].add(child)
            linked[child].add(parent)

    selected = {sid for sid, (archived, _, _) in threads.items()
                if archived == 1 and (cleanup_sid is None or sid == cleanup_sid)}
    locators = Counter(_codex_archive_locator(path) for _, _, path in threads.values())
    paths = codex_rollout_locations(active, archive, selected)
    locks = {}

    def writer(sid):
        if sid not in locks:
            locks[sid] = _probe_activity_lock(home / "thread-writer-locks" / (sid + ".lock"))
        return locks[sid]

    def blocked(sid):
        if not isinstance(sid, str) or not _IDENTITY.fullmatch(sid):
            return "invalid_identity"
        if threads[sid][1] != 0:
            return "pinned"
        if not paths[sid]:
            return "missing_file"
        if any(path.parent != archive for path in paths[sid]):
            return "conflicting_location"
        if cleanup_sid is not None and (linked[sid] or len(paths[sid]) != 1):
            return "linked_or_ambiguous"
        if writer(sid) != "inactive":
            return "writer_" + writer(sid)
        # An open edge can survive archiving both endpoints. Never trust it
        # for deletion, and never read while a related task may be writing.
        for other in sorted(linked[sid], key=str):
            if other not in threads or other == sid or not isinstance(other, str) or not _IDENTITY.fullmatch(other):
                return "related_unknown"
            if threads[other][0] != 1:
                return "related_unarchived"
            if writer(other) != "inactive":
                return "related_writer"
        return None

    exclusions = Counter()
    waiting = []
    result = {}
    for sid in sorted(selected, key=str):
        if reason := blocked(sid):
            exclusions[reason] += 1
            if reason == "related_unarchived":
                waiting.append(sid)
            continue
        # Different historical filenames may share an ID. Only the indexed
        # revision is readable. Never choose by mtime or latest filename.
        matches = [p for p in paths[sid] if _codex_archive_path_matches(p, threads[sid][2])]
        if not matches:
            exclusions["path_mismatch"] += 1
            continue
        path = matches[0]
        if sum(rollout_stem(other) == rollout_stem(path) for other in paths[sid]) != 1:
            exclusions["ambiguous_transport"] += 1
            continue
        if path.resolve() != path.absolute():
            exclusions["indirect_path"] += 1
            continue
        # A live thread can still own this exact locator even if its ID is
        # different. Reject both explicit and implicit compression aliases.
        if locators[path] + (locators[path.with_suffix("")] if is_compressed_rollout(path) else 0) != 1:
            exclusions["conflicting_index"] += 1
            continue
        result[path] = sid
    if issues is not None:
        for reason, count in sorted(exclusions.items()):
            issues.append(dict(level="info", code="codex_archive_" + reason, count=str(count),
                               **({"session_ids": ",".join(waiting)} if reason == "related_unarchived" else {}),
                               message="Codex archive records excluded from review"))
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
