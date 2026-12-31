"""Recheck file-backed facts against the original project, without changing storage."""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import stat

from harness_mem.core.schemas.knowledge import entry_version_snapshot


def files_digest(files):
    if not files:
        return None
    encoded = json.dumps(files, sort_keys=True, separators=(",", ":"))
    return sha256(encoded.encode()).hexdigest()


def review_version(entry):
    """Bind a visibility decision to the physical row, owner, content and evidence."""
    value = [entry.to_dict(), files_digest(entry._file_dependencies)]
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def attach_files(store, entries):
    """Never inherit an old dependency from a different owner, row or body version."""
    if not entries:
        return
    by_entry = store.knowledge_file_bindings()
    states = store.knowledge_review_states()
    for entry in entries:
        binding = by_entry.get((entry.effective_project, entry.id))
        if (binding and binding.get("storage_project", binding["project"]) == entry.project_name
                and binding["version"] == entry_version_snapshot(entry)["version"]):
            files = binding.get("file_dependencies")
            # A missing or damaged dependency is not an unqualified fact.
            entry._file_dependencies = (files if isinstance(files, dict)
                                        and files_digest(files) == binding.get("file_version") else None)
        state = states.get((entry.project_name, entry.id))
        entry._review_state = (state if state and state["project"] == entry.effective_project
                               and state["version"] == review_version(entry) else None)


def _signature(workspace, relative, content_sha256):
    # A copied namespace or a same-named file in a different workspace must
    # not silently confer verification. Only the digest leaves this function.
    return sha256(f"{os.path.normcase(str(workspace))}\0{relative}\0{content_sha256}".encode()).hexdigest()


def _relative(locator):
    path = Path(locator)
    if (path.anchor or not path.parts or ".." in path.parts or ":" in locator
            or "\x00" in locator or "\n" in locator or "\r" in locator):
        raise ValueError("invalid project dependency")
    return path.as_posix()


def seal_files(checked):
    """Only accept dependencies from the verifier; caller note fields cannot set them."""
    if not checked.get("file_dependencies"):
        return {}
    workspace = checked.get("evidence_root")
    if not workspace or not Path(workspace).is_absolute():
        raise ValueError("missing evidence workspace")
    dependencies = {}
    for item in checked["file_dependencies"]:
        relative = _relative(item["path"])
        dependencies[relative] = _signature(workspace, relative, item["sha256"])
    return dependencies


def _digest_file(root, relative):
    """Never follow a new link or open a non-regular file supplied after verification."""
    try:
        base = Path(root)
        if not base.is_absolute() or base.resolve(strict=True) != base:
            return "unverified_file", None
        file = base / _relative(relative)
        if file.resolve(strict=True) != file:
            return "unverified_file", None
        before = file.lstat()
        if not stat.S_ISREG(before.st_mode) or getattr(before, "st_file_attributes", 0) & 0x400:
            return "unverified_file", None
        digest = sha256()
        with file.open("rb") as handle:
            for block in iter(lambda: handle.read(131072), b""):
                digest.update(block)
        after = file.lstat()
        if not os.path.samestat(before, after) or before.st_mtime_ns != after.st_mtime_ns or before.st_size != after.st_size:
            return "unverified_file", None
        return None, _signature(root, relative, digest.hexdigest())
    except FileNotFoundError:
        return "missing_file", None
    except (OSError, ValueError, RuntimeError):
        return "unverified_file", None


def stale_entries(directory, entries):
    """Return one actionable reason per unavailable fact, reading each dependency once per check."""
    stale, files, dependent = {}, {}, []
    for entry in entries:
        if entry._review_state and entry._review_state["status"] == "demoted":
            stale[entry.id] = "demoted"
        elif entry._file_dependencies != {}:
            dependent.append(entry)
    if not dependent:
        return stale
    from harness_mem.commands.knowledge_progress import namespaces

    try:
        roots = {project: root for root, project in namespaces(Path(directory)).items()} if directory else {}
    except (OSError, ValueError, sqlite3.Error):
        roots = {}
    for entry in dependent:
        root = roots.get(entry.effective_project)
        if not root or entry._file_dependencies is None:
            stale[entry.id] = "unverified_file"
            continue
        for relative, expected in entry._file_dependencies.items():
            key = root, relative
            if key not in files:
                files[key] = _digest_file(root, relative)
            reason, current = files[key]
            if reason or current != expected:
                stale[entry.id] = reason or "stale_file"
                break
    return stale
