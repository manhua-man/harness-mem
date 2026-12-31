"""Read-only portfolio review and reversible, exact-version changes to default recall."""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from uuid import uuid4

from harness_mem.commands import knowledge_writer
from harness_mem.commands.knowledge_progress import digest, members, progress
from harness_mem.knowledge_freshness import files_digest, review_version, stale_entries
from harness_mem.search.project import read_current_rows
from harness_mem.storage.canonical_store import CanonicalStoreRuntime, CanonicalTransactionError, canonical_store_path

REASONS = ("stale", "superseded", "duplicate", "transient", "incorrect", "unverified")


def _key(entry):
    return digest([review_version(entry), (entry._review_state or {}).get("revision")])[:32]


def _owner(project):
    if not isinstance(project, str) or not project.strip():
        raise ValueError("请指定实际知识归属。")
    return project.strip()


def audit(root, project, *, cursor=None, limit=50):
    """Inspect a bounded page. The same comparison is used by post-commit batch checks."""
    project = _owner(project)
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("每页请选取 1 至 200 条。")
    unavailable = {}
    entries, kinds = read_current_rows(root, project, stale=unavailable)
    version = digest([project, [(_key(e), unavailable.get(e.id)) for e in entries]])
    start = 0
    if cursor is not None:
        stamp, _, offset = cursor.partition(":") if isinstance(cursor, str) else ("", "", "")
        if stamp != version or not offset.isdecimal() or len(offset) > 12 or not 0 < int(offset) < len(entries):
            raise ValueError("复核清单或项目已变化，请重新读取第一页。")
        start = int(offset)
    selected = entries[start:start + limit]
    bindings = [dict(id=e.id, project=project, version=knowledge_writer._version(e),
                     file_version=files_digest(e._file_dependencies)) for e in selected]
    rows = knowledge_writer.inspect_entries(entries, kinds, unavailable, bindings)
    for item, entry in zip(rows, selected):
        state = entry._review_state or {}
        item.update(review_key=_key(entry), status=state.get("status", "active"),
                    reason=state.get("reason"), topic=list(entry.module_path),
                    verified_at=entry.verified_at.isoformat() if entry.verified_at else None)
    end = start + len(selected)
    return dict(project=project, entries=rows, total=len(entries), complete=end == len(entries),
                flagged=sum(bool(x["attention"]) for x in rows),
                attention=dict(Counter(reason for x in rows for reason in x["attention"])),
                cursor=f"{version}:{end}" if end < len(entries) else None)


def set_status(root, project, key, *, status, reason):
    """An assertion-only transaction cannot overwrite a knowledge body or its source links."""
    project = _owner(project)
    if not isinstance(key, str) or not key or not canonical_store_path(root).is_file():
        raise ValueError("请使用存量复核清单中的当前 review_key。")
    if status not in ("active", "demoted") or (reason not in REASONS if status == "demoted" else reason != "verified"):
        raise ValueError("降级需要明确原因，恢复需要 verified。")
    with closing(CanonicalStoreRuntime(root)) as store:
        version = store.data_version()
        rows, _ = read_current_rows(root, project, stale={})
        matches = [e for e in rows if _key(e) == key]
        if len(matches) != 1:
            raise ValueError("归属、正文或复核状态已变化，请重新核对。")
        entry, = matches
        if (entry._review_state or {}).get("status", "active") == status:
            raise ValueError("该条目已经处于指定状态。")
        if status == "active":
            entry._review_state = None
            if stale_entries(root, [entry]):
                raise ValueError("文件依据已失效，请先核实当前文件并修订知识。")
        current = store.get_row("knowledge_entries", entry.id, project_name=entry.project_name)
        if current is None:
            raise ValueError("该版本已不存在，请重新核对。")
        nonce = uuid4().hex
        state = dict(project=project, storage_project=entry.project_name, id=entry.id, version=review_version(entry),
                     status=status, reason=reason, revision=nonce)
        try:
            store.apply_payload_transaction(
                idempotency_key="knowledge-visibility:" + nonce, expected_data_version=version,
                mutations=[dict(collection="knowledge_entries", operation="assert", entity_id=entry.id,
                                project_name=entry.project_name, expected_sha256=current.payload_sha256)],
                knowledge_receipt=dict(visibility=state))
        except CanonicalTransactionError as exc:
            raise ValueError("复核期间知识已变化，请重读清单。") from exc
    rows, _ = read_current_rows(root, project, stale={})
    if not any(e.id == entry.id and e._review_state == state for e in rows):
        raise ValueError("无法确认复核结果，请重读清单。")
    return dict(success=True, project=project, status=status, reason=reason, readback_verified=True)


def summary(root, batch):
    """Revisit older rows of touched projects at batch completion, without mutating them."""
    with progress(root, readonly=True) as db:
        projects = {r["project"] for r in members(db, batch)}
    report = {}
    for project in sorted(projects):
        counts, flagged, cursor = Counter(), 0, None
        while True:
            page = audit(root, project, cursor=cursor, limit=200)
            counts.update(page["attention"])
            flagged += page["flagged"]
            cursor = page["cursor"]
            if not cursor:
                break
        report[project] = dict(total=page["total"], flagged=flagged, attention=dict(counts))
    return report
