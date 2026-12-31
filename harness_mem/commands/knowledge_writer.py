"""Compare authored notes with current knowledge, then commit one verified decision."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from difflib import SequenceMatcher
from hashlib import sha256
import json
from math import sqrt
import re
import sqlite3

from harness_mem.commands.claim_integrity import reuse_check
from harness_mem.commands.knowledge_supersession import revision
from harness_mem.commands.manual_notes import _body, _choice as _plain_choice, _shared_phrases, _show, _similar
from harness_mem.commands.note_source import ReviewNeeded, line
from harness_mem.core.schemas.knowledge import KnowledgeEntry, entry_version_snapshot
from harness_mem.knowledge_freshness import attach_files, files_digest, seal_files, stale_entries
from harness_mem.read_knowledge import _ENGLISH_QUESTION_WORDS, _term_counts, rank_current_knowledge
from harness_mem.search.project import read_current_rows
from harness_mem.storage.canonical_store import (
    CanonicalStoreRuntime, CanonicalTransactionError, canonical_store_path,
)
from harness_mem.storage.store_v2_migration import _legacy_json_paths

_PRIVATE = re.compile(
    r"(?i)\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b|rollout-[^\s]*\.jsonl|"
    r"codex://threads/|(?:sk-|ghp_|github_pat_|xox[baprs]-)[\w-]{13,}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
_FIELDS = {"title", "text", "quote", "m", "owner", "project", "topic", "why", "replace", "confirm", "keep_both", "adopt"}


VERDICTS = ("ANSWERED", "PARTIAL", "UNANSWERED", "CONTRADICTED", "STALE", "NOT_APPLICABLE", "DUPLICATE")


def verdict(item):
    if "decision" in item:
        return "ANSWERED"
    if item.get("verdict") in VERDICTS[1:]:
        return item["verdict"]
    if item.get("existing") or item.get("other_projects") or item.get("other_note"):
        return "DUPLICATE"
    if item.get("correction"):
        return "CONTRADICTED"
    return "UNANSWERED"


def _terms(text):
    # Count distinct terms in the authored text. Repeated status boilerplate and
    # the attribution added by the Packet writer are not evidence of overlap.
    text = text.removeprefix("助手当时记述（未独立核实）")
    return {word for word in _term_counts(text)
            if len(word) > 1 and not word.isnumeric() and word not in _ENGLISH_QUESTION_WORDS}


def _overlap(heading, body, other, *, statement=""):
    """Retrieve possible rewrites, never infer that a value or condition is unchanged."""
    reference = _terms(_body(other))
    shared = len(body & reference)
    if shared < 6:
        return 0
    similarity = shared / sqrt(len(body) * len(reference))
    if similarity >= .60:
        return similarity
    # A renamed requirement can be more specific in one heading than the
    # other. In that case require two longer shared passages in the bodies.
    # A lone filename or common subject is not enough. Compare local drafts only.
    if statement and shared >= 8 and similarity >= .35:
        common = body & reference
        a, b = heading & common, _terms(other.title) & common
        if a and b and max(len(a), len(b)) >= 4:
            minimum = 3 if len(a & b) >= 4 else 4
            left, right = sorted((statement[:2048].casefold(), _body(other)[:2048].casefold()))
            spans = {left[m.a:m.a + m.size].strip(" ，。,.") for m in
                     SequenceMatcher(None, left, right).get_matching_blocks() if m.size >= minimum}
            parts = [_terms(s) for s in spans if sum(c.isalnum() for c in s) >= minimum]
            if any(sum(bool(title & part) for part in parts) >= 2 for title in (a, b)):
                return similarity
    # Longer paraphrases can rearrange most words. Require several content
    # matches and independent support for the subject of either title.
    if shared >= 12 and similarity >= .22:
        title = _terms(other.title)
        if len((heading & (title | reference)) | (title & body)) >= 3:
            return similarity
    return 0


def _choice(entry):
    plain = _plain_choice(entry)
    if entry._review_state:
        plain = sha256(f"{plain}:{entry._review_state['revision']}".encode()).hexdigest()[:16]
    version = files_digest(entry._file_dependencies)
    return sha256(f"{plain}:{version}".encode()).hexdigest()[:16] if version else plain


def _review_row(entry, kinds, stale):
    row = _show(entry, kinds)
    row["choice"] = _choice(entry)
    if entry.id in stale:
        row["attention"] = [stale[entry.id]]
    return row


def related(root, project, query, *, automatic=False, offset=0):
    if type(offset) is not int or offset < 0 or not isinstance(query, str) or not (automatic or query.strip()):
        raise ValueError("请提供非空查询和有效起点。")
    stale = {}
    entries, kinds = read_current_rows(root, project, stale=stale)
    entries = [e for e in entries if stale.get(e.id) != "demoted"]
    if automatic and len(entries) <= 8 and sum(len(e.title) + len(_body(e)) for e in entries) <= 8000:
        return dict(matches=[_review_row(e, kinds, stale) for e in entries], more=None)
    ranked = rank_current_knowledge(entries, query=query, project_name=project, data_dir=root,
                                    source_context=automatic, source_kinds=kinds)
    if automatic:
        phrases = _shared_phrases(query)
        terms = _terms(query)
        ranked = [e for e in ranked if e.title in query or _body(e) in query
                  or phrases.intersection(_shared_phrases(e.title + " " + _body(e)))
                  or _overlap(set(), terms, e)]
    end = offset + (5 if automatic else 8)
    return dict(matches=[_review_row(e, kinds, stale) for e in ranked[offset:end]], more=end if len(ranked) > end else None)


def _clean(value, field, session_id):
    text = line(value, field)
    if (re.search(r"[\x00-\x1f\x7f\x85\u2028\u2029]", value) or _PRIVATE.search(value)
            or (len(session_id) >= 8 and session_id in value)):
        raise ReviewNeeded(f"{field} 需要单行文字，不可包含会话标识、来源路径或凭据。")
    return text


def _prepare(item, project, validate, session_id, packet, allowed_owners):
    if not isinstance(item, dict) or set(item) - _FIELDS or type(item.get("keep_both", False)) is not bool:
        raise ReviewNeeded("检查笔记字段和 keep_both 类型。")
    if "adopt" in item and not packet:
        raise ReviewNeeded("只有归档整理包可以核对明确采纳的上文。")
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
    if packet and item.get("keep_both") and not item.get("why"):
        raise ReviewNeeded("保留两条时，请用 why 写清适用范围或结论有何区别。")
    if packet and owner != project and owner not in allowed_owners:
        raise ReviewNeeded("知识必须属于已选项目。")
    if not packet and "replace" in item and "why" not in item:
        raise ReviewNeeded("替换时需要通过 why 说明理由。")
    if sum(("replace" in item, "confirm" in item, item.get("keep_both", False))) > 1:
        raise ReviewNeeded("replace、confirm 和 keep_both 只能选择一种。")
    checked = validate(item, owner)
    text = _clean(checked.get("text", text), "text", session_id)
    try:
        files = seal_files(checked)
    except (KeyError, TypeError, ValueError) as exc:
        raise ReviewNeeded("请重新核对项目内文件路径和所属工作区。") from exc
    now = datetime.now(timezone.utc)
    entry = KnowledgeEntry(project_name=owner, title=title, statement=" ".join(text.split()),
                           module_path=path, verified_at=now, created_at=now, updated_at=now)
    entry._file_dependencies = files
    # Parse adjacent withdrawal evidence in memory. Only the public source
    # descriptor can appear in a write receipt.
    change = revision(entry, checked.get("previous_sentence", "")) if packet else None
    return entry, checked.get("source"), change


def _same(left, right):
    return " ".join(left.split()) == " ".join(right.split())


def _conflict(entry, change, other, other_change):
    # Archive discovery order is not decision order. An older session may be
    # read after the session which revoked it.
    if not (change or other_change) or entry.effective_project != other.effective_project:
        return False
    return not _same(entry.statement, other.statement) and (
        change is not None and change.contradicts(other)
        or other_change is not None and other_change.contradicts(entry))


def _compare_notes(item, entry, previous, packet, change, sources):
    for index, other in previous.items():
        same_title = entry.title.casefold() == other.title.casefold()
        same_owner = entry.project_name == other.project_name
        if not same_owner and same_title:
            raise ReviewNeeded("请用不同标题区分跨项目的知识。", other_note=index)
        if not same_owner and not packet:
            continue
        if same_owner and _same(entry.statement, other.statement):
            raise ReviewNeeded("同一次提交中已有相同正文。", other_note=index)
        if _conflict(entry, change, other, sources[index][1]):
            raise ReviewNeeded("同次提交中有一条决定已被撤回，请只保留核实后的现行决定。",
                               verdict="CONTRADICTED", other_note=index)
        if not item.get("keep_both") and (same_title or _similar(entry.statement, other.statement)
                                          or _review_overlap(item, other)
                                          or (packet and _overlap(_terms(entry.title), _terms(item["text"]), other,
                                                                  statement=item["text"] if same_owner else ""))):
            raise ReviewNeeded("同次提交中已有同名或近似笔记，请合并或明确 keep_both 和 why。", other_note=index)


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


def _prior_overlap(text, previous, terms):
    """A renamed decision needs an independent common action as well as the subject."""
    common = terms & _terms(previous)
    if len(common) < 3:
        return False
    if len([word for word in common if word.isascii() and len(word) >= 4]) >= 3:
        return True
    if len(common) < 4:
        return False
    # A single long shared noun (e.g. an export filename) is insufficient.
    blocks = SequenceMatcher(None, text[:2048], previous[:2048]).get_matching_blocks()
    spans = [m.size for m in blocks if m.size >= 2 and re.search(r"[\u3400-\u9fff]", text[m.a:m.a+m.size])]
    return len(spans) >= 2 and sum(spans) >= 6


def _candidates(item, owner, entries, kinds, cross_project, *, prior_ids=frozenset(), stale=None):
    """Cross-project hits are hints. A candidate is never a foreign write target."""
    heading, body = _terms(item["title"]), _terms(item["text"])
    quotes = item.get("quote")
    same, foreign = [], []
    for old in entries:
        project = old.effective_project
        local = project == owner
        if not local and (not cross_project or owner.startswith("unassigned-")
                          or project.startswith("unassigned-")):
            continue
        text = _body(old)
        if _same(item["text"], text):
            score = 3
        elif (local or owner.casefold() == project.casefold()) and item["title"].casefold() == old.title.casefold():
            score = 2
        elif local and (isinstance(quotes, list) and len(quotes) > 1
                        and all(isinstance(q, str) and q.strip() and q in text for q in quotes)):
            score = 1
        elif local and (_similar(item["text"], text) or _review_overlap(item, old)):
            score = 1
        elif local and old.id in prior_ids and _prior_overlap(item["text"], text, body):
            score = 1
        else:
            score = _overlap(heading, body, old, statement=item["text"] if local else "")
        if score:
            (same if local else foreign).append((score, old))

    def best(hits):
        return [e for _, e in sorted(hits, key=lambda pair: -pair[0])[:5]]

    return dict(existing=[_review_row(e, kinds, stale or {}) for e in best(same)],
                other_projects=[dict(project=e.effective_project, title=e.title) for e in best(foreign)])


def _decision(item, entry, current, kinds, evidence, packet, *, revisions, all_projects=None,
              prior_ids=frozenset(), stale=None):
    source, change = evidence

    # Old reports embed attribution in a separate object. The new statement
    # carries it as prose. Compare the authored body only for the same speaker.
    def identical(old):
        if old.source_report:
            return ((source or {}).get("kind") == "source_report"
                    and source.get("speaker") == old.source_report.speaker
                    and _same(item["text"], _body(old)))
        return _same(entry.statement, old.statement)

    conflicts = [old for old in current if _conflict(entry, change, old, revisions.get((old.effective_project, old.id)))]
    if conflicts and not any(_choice(e) == item.get("replace") for e in conflicts):
        raise ReviewNeeded("同一项目的决定存在明确撤回或变更。请核对适用范围与先后，跳过旧决定或用列出的 choice 显式 replace。",
                           verdict="CONTRADICTED", existing=[_review_row(e, kinds, stale or {}) for e in conflicts[:5]])
    if "replace" in item or "confirm" in item:
        selected = [e for e in current if _choice(e) == item.get("replace", item.get("confirm"))]
        if len(selected) != 1:
            raise ReviewNeeded("请核对归属和旧知识版本，重新选取当前 choice。")
        target, = selected
        if stale and stale.get(target.id) == "demoted" and identical(target):
            raise ReviewNeeded("相同内容已经降级，请在存量复核中核实后恢复。", verdict="STALE")
        if ("replace" in item and change and (change.retired or change.retired_words)
                and not conflicts and not identical(target)):
            raise ReviewNeeded("所选旧知识与撤回的主题或取值不符，请核对后重新选择。", verdict="CONTRADICTED")
        if "confirm" in item:
            if stale and target.id in stale:
                raise ReviewNeeded("原文件依据已失效，请核实后用 replace 更新。", verdict="STALE",
                                   existing=[_review_row(target, kinds, stale)])
            if not identical(target):
                raise ReviewNeeded("确认需要正文一致。", existing=[_review_row(target, kinds, stale or {})])
            return "confirmed", target
        if any(e is not target and identical(e) for e in current):
            raise ReviewNeeded("替换后的正文与另一条旧知识重复。")
        return "replaced", target
    if packet:
        same = next((e for e in current if identical(e)), None)
        if same:
            if stale and same.id in stale:
                if stale[same.id] == "demoted":
                    raise ReviewNeeded("相同内容已经降级，不能直接重新晋升。", verdict="STALE")
                raise ReviewNeeded("相同正文的旧依据已失效，请核实后用 replace 更新。", verdict="STALE",
                                   existing=[_review_row(same, kinds, stale)])
            return "confirmed", same
        if not item.get("keep_both"):
            candidates = _candidates(item, entry.project_name, current if all_projects is None else all_projects,
                                     kinds, all_projects is not None, prior_ids=prior_ids, stale=stale)
            if any("attention" in row for row in candidates["existing"]):
                raise ReviewNeeded("旧条目的文件依据已失效。核对后用本项目 choice 更新。", verdict="STALE",
                                   **candidates)
            if candidates["existing"] or candidates["other_projects"]:
                raise ReviewNeeded("可能已有相同主题。核实后跳过、用本项目 choice 更新，或以 keep_both 和 why 说明区别。",
                                   **candidates)
        return "added", None
    matches = [e for e in current if e.title.casefold() == entry.title.casefold() or identical(e)
               or _similar(entry.statement, _body(e)) or _similar(item["text"], _body(e))]
    exact = [e for e in matches if identical(e)]
    if len(matches) == len(exact) == 1 and not item.get("keep_both"):
        return "confirmed", exact[0]
    if not matches and not item.get("keep_both"):
        possible = [old for old in current if _review_overlap(item, old)]
        if possible:
            raise ReviewNeeded("候选与已有知识共享引文或多项内容，请核对限制和适用范围。", existing=[_review_row(e, kinds, stale or {}) for e in possible[:5]])
    if exact or (matches and not item.get("keep_both")):
        raise ReviewNeeded("已存在同名或近似知识，请核对后确认、替换或分别保留不同结论。",
                           existing=[_review_row(e, kinds, stale or {}) for e in matches])
    return "added", None


def _version(entry):
    return entry_version_snapshot(entry)["version"]


def _resolve(root, drafts, items, sources, packet, cross_project, prior_ids=frozenset()):
    owners = {entry.project_name for entry in drafts.values()}
    scope = next(iter(owners)) if not cross_project and len(owners) == 1 else None
    stale = {}
    entries, kinds = read_current_rows(root, scope, stale=stale)
    revisions = {(e.effective_project, e.id): revision(e) for e in entries if packet and e.effective_project in owners}
    changed = stale_entries(root, drafts.values())
    choices, issues, selected = {}, [], set()
    for index, entry in drafts.items():
        item = items[index - 1]
        owner = entry.project_name
        try:
            if entry.id in changed:
                raise ReviewNeeded("文件依据已变化或无法核实，请重新查阅。", verdict="STALE", attention=[changed[entry.id]])
            current = [e for e in entries if e.effective_project == owner]
            action, target = _decision(item, entry, current, kinds, sources[index], packet,
                                       all_projects=entries if cross_project else None, prior_ids=prior_ids,
                                       stale=stale, revisions=revisions)
            if target:
                if (owner, target.id) in selected:
                    raise ReviewNeeded("同一旧知识只能处理一次。")
                selected.add((owner, target.id))
            choices[index] = (action, target)
        except ReviewNeeded as exc:
            issues.append(dict(note=index, **exc.issue))
    return choices, issues


def _plan(store, drafts, items, sources, packet, cross_project, prior_ids=frozenset()):
    choices, issues = _resolve(store.data_dir, drafts, items, sources, packet, cross_project, prior_ids)
    changes, bindings = [], []
    for index, (action, target) in choices.items():
        item, entry = items[index - 1], drafts[index]
        owner = entry.project_name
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
        if entry._file_dependencies:
            binding["file_version"] = files_digest(entry._file_dependencies)
        if action != "confirmed" and (entry._file_dependencies or target and target._file_dependencies != {}):
            # A subsequent non-file decision explicitly releases the old dependency.
            binding["file_dependencies"] = dict(entry._file_dependencies or {})
        if entry.project_name != owner:
            binding["storage_project"] = entry.project_name
        if action == "replaced":
            binding["prior"] = _version(target)
            if target._file_dependencies:
                binding["prior_file_version"] = files_digest(target._file_dependencies)
        bindings.append(binding)
    return changes, bindings, issues


def _readback(store, bindings, *, allow_replacements, include_files=False):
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
        verified.append(entry)
    # Most historical entries have no file support. Preserve their cheap
    # comparison while also proving any new attestation survived the commit.
    if include_files or any(b.get("file_version") for b in bindings):
        attach_files(store, verified)
    for binding, entry in zip(bindings, verified):
        version = binding["version"], binding.get("file_version")
        current = _version(entry), files_digest(entry._file_dependencies)
        if allow_replacements and version != current:
            if replacements is None:
                replacements = store.knowledge_replacements()
            for row in replacements:
                if (row["id"] == entry.id and row["project"] == entry.effective_project
                        and (row["prior"], row.get("prior_file_version")) == version):
                    version = row["version"], row.get("file_version")
            if version[1] and not entry._file_dependencies:
                attach_files(store, [entry])
                current = _version(entry), files_digest(entry._file_dependencies)
        if version != current:
            raise ValueError("knowledge version changed")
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


def can_cleanup(root, bindings):
    """A valid transaction receipt alone cannot authorize removal of changed evidence."""
    if not bindings:
        return bindings == []
    try:
        with closing(CanonicalStoreRuntime(root, read_only=True)) as store:
            entries = _readback(store, bindings, allow_replacements=True, include_files=True)
        return not stale_entries(root, entries)
    except (OSError, sqlite3.Error, TypeError, ValueError, KeyError, AttributeError):
        return False


def review_saved(root, bindings, *, cross_project=False):
    """Inspect current versions only. Never grant a write choice for another project."""
    owners = {b["project"] for b in bindings}
    project = next(iter(owners)) if not cross_project and len(owners) == 1 else None
    stale = {}
    rows, kinds = read_current_rows(root, project, stale=stale)
    return inspect_entries(rows, kinds, stale, bindings, cross_project=cross_project)


def inspect_entries(rows, kinds, stale, bindings, *, cross_project=False):
    """Compare the chosen current versions against one snapshot of their peers."""
    owners = {b["project"] for b in bindings}
    by_id = {(e.effective_project, e.id): e for e in rows}
    revisions = {key: revision(e) for key, e in by_id.items() if key[0] in owners}
    result, seen = [], set()
    for b in bindings:
        key = b["project"], b["id"]
        if key in seen:
            continue
        seen.add(key)
        entry = by_id.get(key)
        if entry is None:
            raise ValueError("知识版本在复审期间发生变化，请重新核对。")
        item = dict(title=entry.title, text=_body(entry))
        others = [e for e in rows if e.id != entry.id and stale.get(e.id) != "demoted"]
        candidates = _candidates(item, entry.effective_project, others, kinds, cross_project, stale=stale)
        conflicts = [e for e in others if _conflict(entry, revisions[key], e, revisions.get((e.effective_project, e.id)))]
        attention = []
        if entry.id in stale:
            attention.append(stale[entry.id])
        if _version(entry) != b["version"] or files_digest(entry._file_dependencies) != b.get("file_version"):
            attention.append("superseded")
        if entry.source_report or entry.statement.startswith("助手当时记述（未独立核实）"):
            attention.append("historical_report")
        if question := reuse_check(entry.title, _body(entry)):
            attention.append("possible_transient")
            candidates["reuse_check"] = question
        if candidates["existing"] or candidates["other_projects"]:
            attention.append("possible_duplicate")
        if conflicts:
            attention.append("possible_conflict")
            conflicts = [_review_row(e, kinds, stale) for e in conflicts[:5]]
            candidates["existing"] = (conflicts + [e for e in candidates["existing"] if e not in conflicts])[:5]
        result.append(dict(project=entry.effective_project, title=entry.title, statement=entry.statement,
                           choice=_choice(entry),
                           attention=attention, **candidates))
    return result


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
    # Keep locators in the canonical receipt only. Batch progress carries a digest.
    proof = [{k: v for k, v in binding.items() if k != "file_dependencies"} for binding in bindings]
    result = dict(success=True, saved=len(changes), confirmed=confirmed, knowledge_changes=changes,
                  removed_count=sum(c["change"] == "replaced" for c in changes),
                  bindings=proof, readback_verified=True, idempotent_replay=replay)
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


def _drafts(project, notes, validate, session_id, packet, allowed_owners):
    if not isinstance(notes, list):
        raise ValueError("notes 需要列表。")
    drafts, sources, issues = {}, {}, []
    for index, item in enumerate(notes, 1):
        try:
            entry, source, change = _prepare(item, project, validate, session_id, packet, allowed_owners)
            _compare_notes(item, entry, drafts, packet, change, sources)
            drafts[index] = entry
            sources[index] = source, change
        except ReviewNeeded as exc:
            issues.append(dict(note=index, **exc.issue))
    return drafts, sources, issues


def preflight(root, review, notes, *, cross_project=False, allowed_owners=(), prior_ids=frozenset(), validate=None):
    """Check the current snapshot. Saving always revalidates the source and the chosen targets."""
    drafts, sources, issues = _drafts(review.job.project_name, notes, validate or review.validate_packet,
                                     review.native.session_id, True, allowed_owners)
    checks = []
    if drafts and not canonical_store_path(root).exists() and _legacy_json_paths(root):
        issues.extend(dict(note=i, reason="legacy_migration_required") for i in drafts)
    elif drafts:
        choices, blocked = _resolve(root, drafts, notes, sources, True, cross_project, prior_ids)
        issues.extend(blocked)
        for i, (action, _) in choices.items():
            check = dict(note=i, decision=action, evidence=(sources[i][0] or {}).get("kind"))
            if drafts[i]._file_dependencies:
                check["evidence_digest"] = files_digest(drafts[i]._file_dependencies)
            checks.append(check)
    issues.sort(key=lambda row: row["note"])
    return dict(success=True, checks=sorted(checks + issues, key=lambda row: row["note"]),
                ready=bool(checks) and not issues, issues=issues)


def submit(root, project, notes, *, transaction_id, validate, session_id, request_digest=None,
           packet=False, allowed_owners=(), cross_project=False, prior_ids=frozenset(), inspection=None):
    """Commit admissible Packet entries once. Legacy batches still require an all-valid request."""
    drafts, sources, issues = _drafts(project, notes, validate, session_id, packet, allowed_owners)
    if inspection:
        for index, code in inspection["declined"].items():
            i = int(index)
            if i in drafts:
                del drafts[i], sources[i]
                issues.append(dict(note=i, reason="独立复核未采纳此项。", verdict={
                    "revise": "PARTIAL", "transient": "NOT_APPLICABLE",
                    "duplicate": "DUPLICATE", "unverified": "UNANSWERED"}[code]))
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
                inspection = previous["knowledge"].get("inspection")
                verdicts = previous["knowledge"].get("rejection_verdicts", {})
                issues = [dict(note=i, reason="请重新核对未提交条目。", verdict=verdicts.get(str(i), "UNANSWERED"))
                          for i in previous["knowledge"].get("rejected", [])]
            elif not drafts:
                return _receipt(root, [], [], False)
            else:
                mutations, bindings, blocked = _plan(store, drafts, notes, sources, packet, cross_project, prior_ids)
                issues.extend(blocked)
                if not bindings or (issues and not packet):
                    return dict(success=False, error="needs_review", issues=issues)
                receipt = dict(request=request, bindings=bindings, rejected=[i["note"] for i in issues])
                if inspection:
                    receipt["inspection"] = inspection
                if issues:
                    receipt["rejection_verdicts"] = {str(i["note"]): verdict(i) for i in issues}
                store.apply_payload_transaction(idempotency_key=key, mutations=mutations,
                                                expected_data_version=before,
                                                knowledge_receipt=receipt)
        rejected = {i["note"] for i in issues}
        result = _receipt(root, bindings, [src for i, (src, _) in sources.items() if i not in rejected], bool(previous))
        if inspection:
            result["inspection"] = inspection
        if issues:
            result.update(issues=issues, partial_count=len(issues))
        return result
    except CanonicalTransactionError:
        return dict(success=False, error="needs_review", issues=[dict(reason="知识已变化，请重新核对。")])
    except (OSError, sqlite3.Error, TypeError, ValueError, KeyError):
        return dict(success=False, error="knowledge_readback_failed", readback_verified=False)
