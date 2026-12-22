"""Manual reading and authoring, backed only by the existing batch and job ledger."""
from __future__ import annotations

import asyncio
from difflib import SequenceMatcher
from hashlib import sha256
import json
import re
from uuid import uuid4

from harness_mem.commands.note_source import NoteSource, ReviewNeeded, activity_hint, excerpt, line, prose, show_pair
from harness_mem.core.schemas.knowledge import entry_version_snapshot
from harness_mem.mcp.distill_handlers import tool_finalize_session_distill, tool_submit_distill_chunk
from harness_mem.mcp.read_projection import project_memory_entries
from harness_mem.read_knowledge import search_current_knowledge


def _choice(entry):
    version = entry_version_snapshot(entry)["version"]
    return sha256(f"{entry.id}:{version}".encode()).hexdigest()[:16]


def _show(entry, source_kinds=None):
    row, = project_memory_entries([entry], include_modules=True, source_kinds=source_kinds)
    return {**row, "choice": _choice(entry)}


def _shared_phrases(text):
    # Rankers can match incidental words in a whole conversation. Only put
    # a suggestion on the reading page if it shares a longer literal phrase.
    phrases = set(re.findall(r"[a-z][a-z0-9_-]{6,}", text.casefold()))
    for run in re.findall(r"[\u3400-\u9fff]{5,}", text):
        phrases.update(run[i:i + 5] for i in range(len(run) - 4))
    return phrases


def _related(source, query, limit, *, automatic=False):
    kinds: dict[str, tuple[str, ...]] = {}
    entries = asyncio.run(search_current_knowledge(
        source.backend, project_name=source.job.project_name, query=query,
        limit=limit * 4 if automatic else limit, source_context=automatic, source_kinds=kinds,
    ))
    if automatic:
        phrases = _shared_phrases(query)
        entries = [entry for entry in entries
                   if (entry.source_report and entry.source_report.source_id == source.job.source_id)
                   or entry.title in query or _body(entry) in query
                   or phrases.intersection(_shared_phrases(entry.title + " " + _body(entry)))]
    return [_show(entry, kinds) for entry in entries[:limit]]


def _pages(source):
    job = source.job
    rows = source.backend.transcript_store.list_distill_checkpoints(job.id)
    remaining = [row for row in rows if row.status != "completed"]
    if len(rows) != job.expected_chunk_count or not rows:
        raise ValueError("冻结的原文页与进度不符。")
    return rows, remaining


def reading_page(source, batch_id):
    job = source.job
    rows, remaining = _pages(source)
    current = remaining[0] if remaining else rows[-1]
    index = current.chunk_index
    result = {"success": True, "batch_id": batch_id, "page": f"{batch_id}:{job.id}:{index}",
              "project": job.project_name, "session": job.session_id,
              "number": index + 1, "total": len(rows), "last": len(remaining) <= 1}
    chunks = source.backend.transcript_store.list_chunks(job.source_id, source_revision=job.source_revision)
    chunk = chunks[index]
    if (chunk.id != current.chunk_id or sha256(chunk.raw_content.encode()).hexdigest() != chunk.content_sha256):
        raise ValueError("原文页已变化。")
    # For host formats storing JSONL, prefer their authored conversation
    # projection on a single page. Never cut or omit an earlier assistant message.
    result["text"] = source.transcript if len(rows) == 1 and source.messages else chunk.raw_content
    previous = [row.result["summary"] for row in rows if row.status == "completed"
                and row.result.get("summary")]
    if previous:
        result["reading_notes"] = previous
    if result["last"] and getattr(job, "manual_review", None):
        result["legacy_review"] = job.manual_review
    if not index or result["last"]:
        query = "\n".join(body for *_, body in source.messages) or result["text"]
        result["related"] = _related(source, query, 5, automatic=True)
    return result


def acknowledge(source, index, *, note=None, last=False):
    rows, remaining = _pages(source)
    if index < 0 or index >= len(rows):
        raise ValueError("请使用原文页返回的 page。")
    if not remaining and last and index == rows[-1].chunk_index:
        return
    if not remaining or remaining[0].chunk_index != index:
        raise ValueError("这一页的进度已变化，请用原批次重新打开。")
    if last != (len(remaining) == 1):
        raise ValueError("请先读完剩余页。" if last else "已到最后一页，请直接保存。")
    result = {"summary": line(note, "note")} if note else {"read": True}
    owner = f"read:{uuid4()}"
    chunk_id = remaining[0].chunk_id
    claimed = source.backend.transcript_store.claim_distill_chunks(
        source.job.id, lease_owner=owner, limit=1, expected_chunk_id=chunk_id,
    )
    if not claimed:
        raise ValueError("原文页已被领取或进度已变化，请从原批次恢复。")
    receipt = tool_submit_distill_chunk(source.job.id, chunk_id, owner, result)
    if not receipt.get("success"):
        raise ValueError(receipt["error"])


def find_passages(source, query, where, offset):
    if not isinstance(query, str) or not query.strip() or offset < 0:
        raise ValueError("请提供非空查询和有效起点。")
    if where == "knowledge":
        rows = _related(source, query, offset + 9)
    elif where == "conversation":
        rows = [{role: excerpt(body, query)} for _, role, _, body in source.matches(query)]
    elif where == "tools":
        rows = [show_pair(call, result, query)
                for call, result in source.pairs if query in call["text"] or query in result["text"]]
    else:
        raise ValueError("where 需要 conversation、knowledge 或 tools。")
    return {"success": True, "matches": rows[offset:offset + 8],
            "more": offset + 8 if len(rows) > offset + 8 else None}


def _body(entry):
    return entry.source_report.text if entry.source_report else entry.statement


def _similar(left, right):
    # This only asks the author to compare near copies. No fuzzy match
    # constitutes proof of equivalence or permission to mutate a target.
    if left == right:
        return True
    if min(len(left), len(right)) < 24 or min(len(left), len(right)) < max(len(left), len(right)) * .84:
        return False
    matcher = SequenceMatcher(None, left, right, autojunk=False)
    return matcher.quick_ratio() >= .91 and matcher.ratio() >= .91


def _decision(source, entries, item, point):
    text, title = point["content"], point["canonical_title"]
    target = None
    if "replace" in item:
        choice = item["replace"]
        selected = [entry for entry in entries if _choice(entry) == choice]
        if len(selected) != 1 or "why" not in item or item.get("keep_both"):
            raise ReviewNeeded("请重新核对旧知识，指定要替换的版本和保留原意的理由。")
        target = selected[0]
        point["review"].update(preserves_meaning=True, same_topic=True)
        action = "replace"
    else:
        matches = [entry for entry in entries if entry.title.casefold() == title.casefold()
                   or _similar(_body(entry), text)]
        identical = [entry for entry in matches if _body(entry) == text
                     and (entry.source_report is None and point["evidence_basis"] == "user_statement"
                          or entry.source_report is not None and point["evidence_basis"] == "source_report"
                          and entry.source_report.source_id == source.job.source_id
                          and entry.source_report.speaker == "assistant")]
        if len(identical) == len(matches) == 1 and not item.get("keep_both"):
            target, action = identical[0], "confirm"
        elif matches and not item.get("keep_both"):
            raise ReviewNeeded("存在同名或高度相似的旧知识。请决定保留两条、替换，或从本次整理中去掉这一条。",
                               existing=[_show(entry) for entry in matches])
        else:
            action = "add"
    if target:
        if target.project_name != source.job.project_name:
            raise ReviewNeeded("已有知识来自其他工程，请比对原文；需要独立保留时用 keep_both。")
        point["assimilation_target_ids"] = [target.id]
        point["review"]["reviewed_version"] = entry_version_snapshot(target)["version"]
    point["assimilation_disposition"] = action


def _compile(source, entries, item):
    if not isinstance(item, dict) or set(item) - {
        "title", "text", "quote", "topic", "why", "replace", "keep_both", "owner",
    } or "keep_both" in item and type(item["keep_both"]) is not bool:
        raise ReviewNeeded("请检查笔记字段，必填 title 和 text，改写时还需 quote。")
    title, text = prose(item.get("title"), "title"), prose(item.get("text"), "text")
    owner = line(item.get("owner", source.job.project_name), "owner")
    if re.search(r"[\\/:\x00-\x1f]", owner) or owner in (".", ".."):
        raise ReviewNeeded("owner 应为知识归属名称，不接受路径。")
    path = item.get("topic", [owner])
    if isinstance(path, str):
        path = [path]
    if not isinstance(path, list) or not path:
        raise ReviewNeeded("topic 需要一个主题或一组层级名称。")
    point = source.bind(item.get("quote", item["text"].strip()), text)
    if owner != source.job.project_name:
        if point["evidence_basis"] == "repository":
            raise ReviewNeeded("当前文件事实只能在所核对的工程下保存。")
        point["review"]["knowledge_project"] = owner
    point.update(canonical_title=title, content=text, topic_path=[line(part, "topic") for part in path])
    _decision(source, entries, item, point)
    if not getattr(source.job, "manual_review", None):
        # Describe the submitted action and source. No inferred usefulness or second reviewer.
        kind = {"user_statement": "用户原话", "source_report": "助手记述", "repository": "项目文件"}
        action = {"add": "新增", "confirm": "确认", "replace": "替换"}[point["assimilation_disposition"]]
        why = prose(item["why"], "why") if "why" in item else ""
        reason = f"手工{action}《{title[:100]}》，依据{len(point['verification_refs'])}处{kind[point['evidence_basis']]}。"
        if len(reason + why) > 1000:
            raise ReviewNeeded("请精简改动说明。")
        point["review"]["reason"] = reason + why
    return point


def _receipt(result):
    if not result.get("success"):
        hint = activity_hint(result.get("error"))
        return {**result, "message": hint} if hint else result
    keys = ("success", "organization_status", "knowledge_changes", "removed_count",
            "unfinished_work", "not_written", "readback_verified", "note", "idempotent_replay")
    return {key: result[key] for key in keys if key in result}


def _resume_legacy(job, notes, points, decisions, pending, remarks):
    """Finish only an existing old draft. Its IDs include the original evidence and target version."""
    draft = job.manual_review
    if (notes != draft.get("notes") or not isinstance(decisions, list)
            or len(decisions) != len(points) or len(points) != len(draft.get("candidates", []))):
        raise ReviewNeeded("此批次含旧版提名，请从最后一页的 legacy_review 取回原笔记并传入对应 decisions。")
    selected = {d["id"]: d for d in decisions if isinstance(d, dict) and isinstance(d.get("id"), str)}
    kept = []
    for item, point, row in zip(notes, points, draft["candidates"]):
        value = [job.id, job.source_revision, job.project_name, item, point]
        token = sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        if row["id"] != token or token not in selected:
            raise ReviewNeeded("旧提名对应的来源或知识版本已变化，请核实原批次。")
        decision = selected[token]
        why = prose(decision.get("why"), "why")
        action = decision.get("action")
        if action == "note":
            remarks.append(f"{row['title']}。{row['text']}（{why}）")
        elif action == "pending":
            pending.append(f"{row['title']}。{why}")
        elif action == "merge":
            target = selected.get(decision.get("into"), {})
            if target.get("action") not in ("decision", "fact", "history") or target.get("project") != row["owner"]:
                raise ReviewNeeded("旧合并目标没有在同一项目中保留。")
        elif action != "drop":
            expected = {"user_statement": "decision", "repository": "fact", "source_report": "history"}
            if action != expected[point["evidence_basis"]] or decision.get("project") != row["owner"]:
                raise ReviewNeeded("旧决定与来源类型或知识归属不符。")
            point["review"]["reason"] = why
            kept.append(point)
    return kept


def save_notes(source: NoteSource, index, notes, *, outcome, pending, conflicts, session_notes, decisions=None):
    """Submit final items together. No proposal ledger or second pass for new jobs."""
    job = source.job
    if not all(isinstance(items, list) for items in (notes, pending, conflicts, session_notes)):
        raise ValueError("notes、pending、conflicts 和 session_notes 需要列表。")
    inputs = [notes, outcome, pending, conflicts]
    if decisions is not None:
        inputs.append(decisions)
    if session_notes:
        inputs.append({"session_notes": session_notes})
    digest = sha256(json.dumps(inputs, sort_keys=True,
                                ensure_ascii=False).encode()).hexdigest()
    if job.status == "completed":
        if job.semantic_review.get("_authored_digest") != digest:
            raise ValueError("该会话已整理，新的内容与上次提交不同。")
        return _receipt(tool_finalize_session_distill(job.project_name, job.id, job.semantic_review))
    pending = [line(value, "pending") for value in pending]
    conflicts = [line(value, "conflicts") for value in conflicts]
    remarks = [line(value, "session_notes") for value in session_notes]
    if decisions is not None and not getattr(job, "manual_review", None):
        raise ReviewNeeded("decisions 仅用于接续旧版提名。请直接提交要保存的知识。")
    if outcome is not None:
        outcome = line(outcome, "outcome")
    rows, remaining = _pages(source)
    if len(remaining) > 1 or index != (remaining or rows[-1:])[0].chunk_index:
        raise ValueError("请先读完剩余页，再保存整场会话。")
    store = source.backend.structured_store.knowledge_store
    owner_entries = {}
    issues, points = [], []
    for number, item in enumerate(notes, 1):
        try:
            owner = line(item.get("owner", job.project_name), "owner") if isinstance(item, dict) else job.project_name
            if owner not in owner_entries:
                owner_entries[owner] = asyncio.run(store.list_owned_entries(owner))
            point = _compile(source, owner_entries[owner], item)
            if any(old["content"] == point["content"] and
                   old["review"].get("knowledge_project", job.project_name) == owner for old in points):
                raise ReviewNeeded("同一批笔记中已有相同正文，请合并引文。")
            for i, previous in enumerate(points, 1):
                if previous["review"].get("knowledge_project", job.project_name) != owner:
                    if previous["canonical_title"] == point["canonical_title"]:
                        raise ReviewNeeded("请用不同标题区分跨项目的知识。", other_note=i)
                    continue
                same_topic = previous["topic_path"] == point["topic_path"]
                same_title = previous["canonical_title"].casefold() == point["canonical_title"].casefold()
                if same_topic and (same_title or _similar(previous["content"], point["content"])) and not item.get("keep_both"):
                    raise ReviewNeeded(
                        "同一主题下已有同名或近似笔记。合并同一结论的条件与引文，或确认两条各有用途后用 keep_both。",
                        other_note=i,
                    )
            points.append(point)
        except ReviewNeeded as exc:
            issues.append({"note": number, **exc.issue})
    if issues:
        return {"success": False, "error": "needs_review", "issues": issues}
    if getattr(job, "manual_review", None):
        points = _resume_legacy(job, notes, points, decisions, pending, remarks)
    if not points and not outcome and not remarks and not pending:
        raise ReviewNeeded("本次不保存知识，请用 outcome 简述原因。")
    owners = {}
    for point in points:
        review = point["review"]
        if owner := review.get("knowledge_project"):
            owners[point["canonical_title"]] = owner
        review.update(support="supported",
                      use="explicit_undecided" if review["undecided_state"] else "reusable_knowledge")
    request = next((body for _, role, _, body in reversed(source.messages) if role == "user"), "")
    summary = "、".join(dict.fromkeys(point["topic_path"][-1] for point in points))
    if not summary or summary == job.project_name:
        summary = "、".join(point["canonical_title"] for point in points) or "本场仅留会话记录"
    if len(summary) < 12:
        summary = "本次会话整理的相关主题为 " + summary
    review = {
        "_authored_digest": digest,
        **({"_authored_decisions": decisions} if decisions is not None else {}),
        "_authored_outcome": outcome,
        "_authored_owners": owners,
        "_authored_notes": remarks,
        "session_summary": summary[:2000],
        "final_user_request": request, "final_outcome": outcome or "原任务结果未另行判定。",
        "last_turn_status": "unknown", "contradictions": conflicts, "unfinished_work": pending,
        "evidence_status": "answered",
        "promotion_decision": ("partial" if pending or (conflicts and points)
                               else "promote" if points else "no_promotion"),
    }
    acknowledge(source, index, last=True)
    return _receipt(tool_finalize_session_distill(
        job.project_name, job.id, review, memory_points=points,
    ))
