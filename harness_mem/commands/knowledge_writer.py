"""Compare authored notes with current knowledge, then commit one verified decision."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
import sqlite3

from harness_mem.commands.manual_notes import _body, _choice, _shared_phrases, _show, _similar
from harness_mem.commands.note_source import ReviewNeeded, line
from harness_mem.core.schemas.knowledge import KnowledgeEntry, entry_version_snapshot
from harness_mem.read_knowledge import rank_current_knowledge
from harness_mem.search.project import read_current_rows
from harness_mem.storage.canonical_store import (
    CanonicalStoreRuntime, CanonicalTransactionError, canonical_store_path,
)
from harness_mem.storage.store_v2_migration import _legacy_json_paths

_PRIVATE = re.compile(
    r"(?i)\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b|rollout-[^\s]*\.jsonl|"
    r"codex://threads/|(?:sk-|ghp_|github_pat_|xox[baprs]-)[\w-]{13,}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
_FIELDS = {"title", "text", "quote", "m", "owner", "project", "topic", "why", "replace", "confirm", "keep_both"}


def related(root, project, query, *, automatic=False, offset=0):
    if type(offset) is not int or offset < 0 or not isinstance(query, str) or not (automatic or query.strip()):
        raise ValueError("请提供非空查询和有效起点。")
    entries, kinds = read_current_rows(root, project)
    if automatic and len(entries) <= 8 and sum(len(e.title) + len(_body(e)) for e in entries) <= 8000:
        return dict(matches=[_show(e, kinds) for e in entries], more=None)
    ranked = rank_current_knowledge(entries, query=query, project_name=project, data_dir=root,
                                    source_context=automatic, source_kinds=kinds)
    if automatic:
        phrases = _shared_phrases(query)
        ranked = [e for e in ranked if e.title in query or _body(e) in query
                  or phrases.intersection(_shared_phrases(e.title + " " + _body(e)))]
    end = offset + (5 if automatic else 8)
    return dict(matches=[_show(e, kinds) for e in ranked[offset:end]], more=end if len(ranked) > end else None)


def _clean(value, field, session_id):
    text = line(value, field)
    if (re.search(r"[\x00-\x1f\x7f\x85\u2028\u2029]", value) or _PRIVATE.search(value)
            or (len(session_id) >= 8 and session_id in value)):
        raise ReviewNeeded(f"{field} 需要单行文字，不可包含会话标识、来源路径或凭据。")
    return text


def _prepare(item, project, validate, session_id, packet, allowed_owners):
    if not isinstance(item, dict) or set(item) - _FIELDS or type(item.get("keep_both", False)) is not bool:
        raise ReviewNeeded("检查笔记字段和 keep_both 类型。")
    owner = _clean(item.get("owner", item.get("project", project)), "owner", session_id)
    if "project" in item and owner != _clean(item["project"], "project", session_id):
        raise ReviewNeeded("project 与 owner 需要指定同一归属。")
    if re.search(r"[\\/:]", owner) or owner in {".", ".."}:
        raise ReviewNeeded("owner 应为知识归属名称，不接受路径。")
    title = _clean(item.get("title"), "title", session_id)
    text = _clean(item.get("text"), "text", session_id)
    path = item.get("topic", [title])
    if isinstance(path, str):
        path = [path]
    if not isinstance(path, list) or not path:
        raise ReviewNeeded("topic 需要一个主题或一组层级名称。")
    path = [_clean(part, "topic", session_id) for part in path]
    if "why" in item and (not packet or item["why"] != ""):
        _clean(item["why"], "why", session_id)
    if packet and owner != project and owner not in allowed_owners:
        raise ReviewNeeded("知识必须属于已选项目。")
    if not packet and "replace" in item and "why" not in item:
        raise ReviewNeeded("替换时需要通过 why 说明理由。")
    if sum(("replace" in item, "confirm" in item, item.get("keep_both", False))) > 1:
        raise ReviewNeeded("replace、confirm 和 keep_both 只能选择一种。")
    checked = validate(item, owner)
    text = _clean(checked.get("text", text), "text", session_id)
    now = datetime.now(timezone.utc)
    entry = KnowledgeEntry(project_name=owner, title=title, statement=" ".join(text.split()),
                           module_path=path, verified_at=now, created_at=now, updated_at=now)
    return entry, checked.get("source")


def _same(left, right):
    return " ".join(left.split()) == " ".join(right.split())


def _compare_notes(item, entry, previous, packet):
    for index, other in previous.items():
        same_title = entry.title.casefold() == other.title.casefold()
        if entry.project_name != other.project_name:
            if same_title:
                raise ReviewNeeded("请用不同标题区分跨项目的知识。", other_note=index)
            continue
        if _same(entry.statement, other.statement):
            raise ReviewNeeded("同一次提交中已有相同正文。", other_note=index)
        if (same_title or (not packet and (_similar(entry.statement, other.statement) or _review_overlap(item, other)))) and not item.get("keep_both"):
            raise ReviewNeeded("同次提交中已有同名或近似笔记，请合并或明确 keep_both。", other_note=index)


def _review_overlap(item, old):
    # Recall candidates only. A matching passage is not proof of equivalence.
    body = _body(old).strip()
    quotes = item.get("quote", ())
    if isinstance(quotes, str):
        quotes = [quotes]
    if isinstance(quotes, (list, tuple)):
        # Count distinct matched positions. Repeating a short quote cannot inflate coverage.
        covered = set()
        reference = " ".join(body.casefold().split())
        for q in quotes:
            if not isinstance(q, str):
                continue
            excerpt = " ".join(q.casefold().split())
            if not excerpt:
                continue
            if excerpt == reference or (len(reference) >= 32 and reference in excerpt):
                return True
            offset = reference.find(excerpt)
            if offset >= 0 and len(excerpt) >= 6:
                covered.update(range(offset, offset + len(excerpt)))
        if len(covered) >= 32 or (len(covered) >= 12 and len(covered) >= 0.55 * len(reference)):
            return True
    def terms(value):
        tokens = set(re.findall(r"[a-z0-9][a-z0-9_-]{2,}", value.casefold()))
        tokens -= {"the", "and", "with", "for", "this", "that", "from", "are", "can", "each"}
        for run in re.findall(r"[\u3400-\u9fff]{3,}", value):
            tokens.update(run[i:i+3] for i in range(len(run)-2))
        return tokens
    a, b = terms(item["text"]), terms(body)
    return len(a & b) >= 5 and len(a & b) / max(len(a), len(b)) >= 0.60


def _decision(item, entry, current, kinds, source, packet):
    # Old reports embed attribution in a separate object. The new statement
    # carries it as prose. Compare the authored body only for the same speaker.
    def identical(old):
        if old.source_report:
            return ((source or {}).get("kind") == "source_report"
                    and source.get("speaker") == old.source_report.speaker
                    and _same(item["text"], _body(old)))
        return _same(entry.statement, old.statement)

    if "replace" in item or "confirm" in item:
        selected = [e for e in current if _choice(e) == item.get("replace", item.get("confirm"))]
        if len(selected) != 1:
            raise ReviewNeeded("请核对归属和旧知识版本，重新选取当前 choice。")
        target, = selected
        if "confirm" in item:
            if not identical(target):
                raise ReviewNeeded("确认需要正文一致。", existing=[_show(target, kinds)])
            return "confirmed", target
        if any(e is not target and identical(e) for e in current):
            raise ReviewNeeded("替换后的正文与另一条旧知识重复。")
        return "replaced", target
    if packet:
        same = next((e for e in current if identical(e)), None)
        if same:
            return "confirmed", same
        # An exact previous decision quoted verbatim (also in multiple fragments)
        # is an identifiable target. Never infer equivalence from a similarity score.
        anchor = item.get("quote")

        def cites(old):
            body = _body(old)
            if isinstance(anchor, str):
                return _same(anchor, body)
            return (isinstance(anchor, list) and len(anchor) > 1
                    and all(isinstance(q, str) and q.strip() and q in body for q in anchor))

        existing = [e for e in current if e.title.casefold() == entry.title.casefold() or cites(e)]
        if existing and not item.get("keep_both"):
            raise ReviewNeeded("标题或引用原句对应已有知识，请核对后确认、替换或明确并存。", existing=[_show(e, kinds) for e in existing])
        return "added", None
    matches = [e for e in current if e.title.casefold() == entry.title.casefold() or identical(e)
               or _similar(entry.statement, _body(e)) or _similar(item["text"], _body(e))]
    exact = [e for e in matches if identical(e)]
    if len(matches) == len(exact) == 1 and not item.get("keep_both"):
        return "confirmed", exact[0]
    if not matches and not item.get("keep_both"):
        possible = [old for old in current if _review_overlap(item, old)]
        if possible:
            raise ReviewNeeded("候选与已有知识共享引文或多项内容，请核对限制和适用范围。", existing=[_show(e, kinds) for e in possible[:5]])
    if exact or (matches and not item.get("keep_both")):
        raise ReviewNeeded("已存在同名或近似知识，请核对后确认、替换或分别保留不同结论。",
                           existing=[_show(e, kinds) for e in matches])
    return "added", None


def _version(entry):
    return entry_version_snapshot(entry)["version"]


def _plan(store, drafts, items, sources, packet):
    entries, kinds = read_current_rows(store.data_dir, None)
    changes, bindings, issues = [], [], []
    for index, entry in drafts.items():
        item = items[index - 1]
        owner = entry.project_name
        try:
            current = [e for e in entries if e.effective_project == owner]
            action, target = _decision(item, entry, current, kinds, sources[index], packet)
            if target and any(b["id"] == target.id and b["project"] == owner for b in bindings):
                raise ReviewNeeded("同一旧知识只能处理一次。")
        except ReviewNeeded as exc:
            issues.append(dict(note=index, **exc.issue))
            continue
        mutation = dict(operation="upsert", collection="knowledge_entries", expected_sha256=None)
        if target:
            row = store.get_row("knowledge_entries", target.id, project_name=target.project_name)
            if row is None:
                raise CanonicalTransactionError("knowledge target disappeared")
            mutation.update(expected_sha256=row.payload_sha256, project_name=target.project_name)
            if action == "confirmed":
                entry = target
                mutation.update(operation="assert")
            else:
                entry = entry.model_copy(update=dict(id=target.id, project_name=target.project_name,
                                                     knowledge_project=target.knowledge_project,
                                                     created_at=target.created_at))
                if "topic" not in item:
                    entry.module_path = target.module_path
                # Old evidence is authoritative only for the old statement.
                links = [r for r in store.list_rows("knowledge_sources", project_name=target.project_name)
                         if json.loads(r.payload_json)["knowledge_id"] == target.id]
                mutation.update(expected_source_ids=[r.entity_id for r in links])
                changes.extend(dict(operation="delete", collection="knowledge_sources", entity_id=r.entity_id,
                                    project_name=target.project_name, expected_sha256=r.payload_sha256)
                               for r in links)
        if action != "confirmed":
            mutation["payload"] = entry.to_dict()
        changes.append(dict(mutation, entity_id=entry.id))
        binding = dict(id=entry.id, project=owner, version=_version(entry), change=action)
        if entry.project_name != owner:
            binding["storage_project"] = entry.project_name
        if action == "replaced":
            binding["prior"] = _version(target)
        bindings.append(binding)
    return changes, bindings, issues


def _readback(store, bindings, *, allow_replacements):
    # Inventory may check hundreds of completed jobs. Look up only the bound
    # rows, in one read snapshot, with the same model used by ordinary Search.
    verified = []
    replacements = None
    for binding in bindings:
        row = store.get_row("knowledge_entries", binding["id"],
                            project_name=binding.get("storage_project", binding["project"]))
        if row is None:
            raise ValueError("knowledge entry missing")
        entry = KnowledgeEntry.from_dict(json.loads(row.payload_json))
        if entry.effective_project != binding["project"] or entry.id != binding["id"]:
            raise ValueError("knowledge ownership changed")
        version = binding["version"]
        current = _version(entry)
        if allow_replacements and version != current:
            if replacements is None:
                replacements = store.knowledge_replacements()
            for row in replacements:
                if row["id"] == entry.id and row["project"] == entry.effective_project and row["prior"] == version:
                    version = row["version"]
        if version != current:
            raise ValueError("knowledge version changed")
        verified.append(entry)
    return verified


def verify(root, bindings):
    """A completed version must be present or have an explicit, committed successor."""
    if bindings == []:
        return True
    try:
        with closing(CanonicalStoreRuntime(root, read_only=True)) as store:
            _readback(store, bindings, allow_replacements=True)
        return True
    except (OSError, sqlite3.Error, TypeError, ValueError, KeyError, AttributeError):
        return False


def _receipt(root, bindings, sources, replay):
    changes = []
    entries = []
    if bindings:
        with closing(CanonicalStoreRuntime(root, read_only=True)) as store:
            entries = _readback(store, bindings, allow_replacements=False)
    for binding, entry, source in zip(bindings, entries, sources):
        row = _show(entry)
        if binding["change"] != "confirmed":
            change = dict(change=binding["change"], module=row["module"], title=row["title"],
                          statement=row["statement"], project=entry.effective_project)
            if source:
                change["source"] = source
            changes.append(change)
    confirmed = len(bindings) - len(changes)
    result = dict(success=True, saved=len(changes), confirmed=confirmed, knowledge_changes=changes,
                  removed_count=sum(c["change"] == "replaced" for c in changes),
                  bindings=bindings, readback_verified=True, idempotent_replay=replay)
    if confirmed:
        result["message"] = f"已有相同知识，确认 {confirmed} 条。"
    return result


def replay(root, bindings):
    """Rebuild visible changes without retaining quotes, source metadata or old bodies."""
    try:
        result = _receipt(root, bindings, [None] * len(bindings), True)
        result.pop("bindings")
        return result
    except (OSError, sqlite3.Error, TypeError, ValueError, KeyError):
        return dict(success=False, error="knowledge_version_changed", readback_verified=False)


def submit(root, project, notes, *, transaction_id, validate, session_id, request_digest=None,
           packet=False, allowed_owners=()):
    """Commit admissible Packet entries once. Legacy batches still require an all-valid request."""
    if not isinstance(notes, list):
        raise ValueError("notes 需要列表。")
    drafts, sources, issues = {}, {}, []
    for index, item in enumerate(notes, 1):
        try:
            entry, source = _prepare(item, project, validate, session_id, packet, allowed_owners)
            _compare_notes(item, entry, drafts, packet)
            drafts[index] = entry
            sources[index] = source
        except ReviewNeeded as exc:
            issues.append(dict(note=index, **exc.issue))
    if issues and (not packet or not drafts):
        return dict(success=False, error="needs_review", issues=issues)
    key = "distill:" + sha256(transaction_id.encode()).hexdigest()
    request = sha256(json.dumps([project, notes, request_digest], sort_keys=True, ensure_ascii=False,
                                separators=(",", ":")).encode()).hexdigest()
    if not canonical_store_path(root).exists():
        if not drafts:
            return _receipt(root, [], [], False)
        if _legacy_json_paths(root):
            return dict(success=False, error="legacy_migration_required")
    try:
        with closing(CanonicalStoreRuntime(root)) as store:
            before = store.data_version()
            previous = store.payload_transaction_result(key)
            if previous:
                if previous["knowledge"]["request"] != request:
                    return dict(success=False, error="different_committed_request")
                bindings = previous["knowledge"]["bindings"]
                issues = [dict(note=i, reason="请重新核对未提交条目。")
                          for i in previous["knowledge"].get("rejected", [])]
            elif not drafts:
                return _receipt(root, [], [], False)
            else:
                mutations, bindings, blocked = _plan(store, drafts, notes, sources, packet)
                issues.extend(blocked)
                if not bindings or (issues and not packet):
                    return dict(success=False, error="needs_review", issues=issues)
                store.apply_payload_transaction(idempotency_key=key, mutations=mutations,
                                                expected_data_version=before,
                                                knowledge_receipt=dict(request=request, bindings=bindings,
                                                                       rejected=[i["note"] for i in issues]))
        rejected = {i["note"] for i in issues}
        result = _receipt(root, bindings, [src for i, src in sources.items() if i not in rejected], bool(previous))
        if issues:
            result.update(issues=issues, partial_count=len(issues))
        return result
    except CanonicalTransactionError:
        return dict(success=False, error="needs_review", issues=[dict(reason="知识已变化，请重新核对。")])
    except (OSError, sqlite3.Error, TypeError, ValueError, KeyError):
        return dict(success=False, error="knowledge_readback_failed", readback_verified=False)
