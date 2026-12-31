"""Read a project's SQLite knowledge in topic order with no relevance cutoff."""
from __future__ import annotations

from contextlib import closing
import sqlite3
from hashlib import sha256
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from harness_mem.core.schemas.knowledge import KnowledgeEntry


def _directory(data_dir):
    from harness_mem.storage.local_memory_backend import resolve_default_data_dir

    return Path(data_dir) if data_dir is not None else resolve_default_data_dir()


def list_projects(*, data_dir: str | Path | None = None) -> list[str]:
    """Discover actual knowledge owners, including historical or detached projects."""
    from harness_mem.storage.canonical_store import CanonicalStoreRuntime, canonical_store_path

    directory = _directory(data_dir)
    if not canonical_store_path(directory).is_file():
        return []
    with closing(CanonicalStoreRuntime(directory, read_only=True)) as store:
        return sorted({item.get("knowledge_project") or item["project_name"]
                       for item in store.list_payloads("knowledge_entries")})


def _encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def read_current_rows(
    directory: Path, owner: str | None, topic: list[str] | None = None,
    *, sources: dict[str, list[dict]] | None = None, stale: dict[str, str] | None = None,
) -> tuple[list[KnowledgeEntry], dict[str, tuple[str, ...]]]:
    """Read knowledge and provenance in one snapshot, without bootstrapping a writer."""
    from harness_mem.core.schemas.knowledge import KnowledgeEntry
    from harness_mem.knowledge_freshness import attach_files, stale_entries
    from harness_mem.storage.canonical_store import CanonicalStoreRuntime, canonical_store_path
    from harness_mem.storage.knowledge_store import KnowledgeStore

    database = canonical_store_path(directory)
    if not database.exists():
        from harness_mem.storage.store_v2_migration import _legacy_json_paths

        if _legacy_json_paths(directory):
            raise ValueError("Legacy data requires explicit migration before Search.")
        return [], {}
    with closing(CanonicalStoreRuntime(directory, read_only=True)) as store:
        payloads = (store.list_owned_knowledge(owner) if owner is not None
                    else store.list_payloads("knowledge_entries"))
        entries = [
            KnowledgeEntry.from_dict(v) for v in payloads
            if not topic or v["module_path"][:len(topic)] == topic
        ]
        attach_files(store, entries)
        outdated = stale_entries(directory, entries)
        if stale is None:
            entries = [entry for entry in entries if entry.id not in outdated]
        else:
            # Only explicit review callers receive obsolete bodies and choices.
            stale.update(outdated)
        wanted = {e.id: e.project_name for e in entries if e.source_report is None}
        origins = {e.project_name for e in entries} if sources is not None else set(wanted.values())
        links = store.list_payloads(
            "knowledge_sources", project_name=next(iter(origins)) if len(origins) == 1 else None,
        ) if origins else []
        kinds = KnowledgeStore.group_source_kinds(wanted, links)
        if sources is not None:
            owners = {e.id: e.project_name for e in entries}
            for link in links:
                if (link.get("source_kind") in {"user_statement", "source_report"}
                        and owners.get(link["knowledge_id"]) == link["project_name"]):
                    sources.setdefault(link["knowledge_id"], []).append(link)
    entries.sort(key=lambda e: (e.effective_project, e.module_path, e.title, e.id))
    return entries, kinds


def read_project(
    project_name: str, *, topic: str | list[str] | None = None, budget_chars: int = 24000,
    cursor: str | None = None, source_details: bool = False, data_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Read whole entries. One oversized entry is always delivered intact.

    The character target covers the compact rows including their source data.
    Bind the continuation to this exact projection so edits cannot skip rows.
    """
    from harness_mem.mcp.read_projection import project_memory_entries

    if not isinstance(project_name, str) or not project_name.strip():
        raise ValueError("请指定一个项目，可用 list_projects() 查找。")
    project_name = project_name.strip()
    path = [] if topic is None else [topic] if isinstance(topic, str) else topic
    if not isinstance(path, list) or any(not isinstance(p, str) or not p.strip() for p in path):
        raise ValueError("topic 需要主题名称或从上到下的主题路径。")
    path = [part.strip() for part in path]
    if type(budget_chars) is not int or budget_chars <= 0:
        raise ValueError("budget_chars must be a positive integer")
    try:
        entries, kinds = read_current_rows(_directory(data_dir), project_name, path)
        rows = project_memory_entries(entries, include_modules=True, source_kinds=kinds,
                                      source_details=source_details)
    except (sqlite3.Error, OSError, KeyError, TypeError, ValueError):
        return {"status": "unavailable", "project_name": project_name}
    # Only the continuation carries the fingerprint. Do not expose database IDs.
    key = sha256(_encode([project_name, path, source_details, rows]).encode()).hexdigest()[:24]
    start = 0
    if cursor is not None:
        try:
            stamp, position = cursor.split(":")
            start = int(position)
        except (AttributeError, TypeError, ValueError):
            raise ValueError("invalid project cursor") from None
        if stamp != key or not 0 < start < len(rows):
            raise ValueError("项目、主题或库内容已变化，请从首页重读。")
    size = 0
    page: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []
    refs: dict[str, int] = {}
    for item in rows[start:]:
        source = item.pop("source", None)
        encoded = _encode(source) if source else ""
        if source:
            item["source_ref"] = refs.get(encoded, len(sources) + 1)
        cost = len(_encode(item)) + (len(encoded) if encoded not in refs else 0)
        if page and size + cost > budget_chars:
            break
        if source and encoded not in refs:
            sources.append(source)
            refs[encoded] = len(sources)
        size += cost
        page.append(item)
    end = start + len(page)
    return {
        "status": "ok" if page else "empty", "project_name": project_name,
        "total": len(rows), "memories": page, "sources": sources,
        "complete": end == len(rows), "cursor": f"{key}:{end}" if end < len(rows) else None,
    }
