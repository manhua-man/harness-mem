"""Readable organization results projected from current knowledge, never drafts."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

from harness_mem.core.schemas.session_distill import RetainedStateRef, SessionDistillJob
from harness_mem.core.schemas.source_report import project_knowledge_content


_NO_WRITE_REASONS = {
    "confirm": "已有相同知识",
    "no_write": "没有需要新增的长期知识",
    "reject": "证据或长期价值不足",
    "handoff": "保留为未完成事项",
    "defer": "暂缓处理",
    "conflict": "存在待解决冲突",
}
DEFERRED_REVIEW_PIPELINE = "lossless-distill-v1-deferred-review:"


def deferred_review(job: SessionDistillJob) -> dict[str, Any]:
    """Project an explicit continuation for unresolved points on retained sources."""
    if (job.status != "completed" or not job.manual_only or not job.retain_source
            or job.source_cleanup_status == "deleted"
            or job.promotion_summary.get("readback", {}).get("verified") is not True):
        return {}
    points = [point for point in job.promotion_summary.get("points") or []
              if point.get("disposition") in {"defer", "conflict"}]
    if not points:
        return {}
    return {
        "resume_deferred": {
            "arguments": {
                "project_name": job.project_name,
                "project_root": getattr(job, "project_root", None),
                "distill_job_id": job.id,
                "run_ingest": False,
                "retry_failures": True,
            },
            "pending": [{"reason": point.get("reason"),
                         "reason_codes": list(point.get("verification_reason_codes") or [])}
                        for point in points],
        },
    }


def _retained_state_items(job: SessionDistillJob) -> set[str]:
    """Use explicit semantic bindings only after their point has been saved.

    Finalization owns validation of the state classification and source binding.
    This projection never infers state/action meaning from the item's wording.
    """
    if (getattr(job, "status", None) != "completed"
            or job.promotion_summary.get("readback", {}).get("verified") is not True):
        return set()
    return retained_state_items(job.semantic_review, job.promotion_summary.get("points") or [])


def retained_state_items(review: Mapping[str, Any], settled_points: Iterable[Mapping[str, Any]]) -> set[str]:
    """Project explicit state bindings after the caller verifies their writes.

    Finalize uses this after its actual commit/readback and before saving the
    original task handoff; completed-result display uses its checked receipt.
    This does not classify prose or establish source/commit evidence.
    """
    points: dict[str, list[Mapping[str, Any]]] = {}
    for point in settled_points:
        if isinstance(point, Mapping):
            points.setdefault(str(point.get("candidate_id") or ""), []).append(point)
    retained: set[str] = set()
    for raw in review.get("retained_state_refs") or []:
        try:
            ref = RetainedStateRef.model_validate(raw)
        except (TypeError, ValueError):
            continue
        candidate_points = points.get(ref.candidate_id) or []
        if candidate_points and all(
            point.get("answer_status") == "ANSWERED"
            and point.get("disposition") in {"add", "confirm", "refine", "replace"}
            and isinstance(point.get("canonical_truth_ids"), list)
            and point["canonical_truth_ids"]
            and all(isinstance(value, str) and value.strip() for value in point["canonical_truth_ids"])
            and not point.get("handoff_id")
            for point in candidate_points
        ):
            retained.add(ref.unfinished_work_item)
    return retained


def distill_unfinished_work(job: SessionDistillJob) -> list[str]:
    """Keep task work separate from explicitly bound, successfully saved states."""
    promotion = job.promotion_summary or {}
    retained = _retained_state_items(job)
    review_work = [
        item for item in job.semantic_review.get("unfinished_work") or []
        if str(item).strip() not in retained
    ]
    items = [
        str(item).strip()
        for item in [*review_work, *(promotion.get("unfinished_work") or [])]
        if str(item).strip()
    ]
    if not items and (
        promotion.get("readback", {}).get("handoff_ids")
        or any(point.get("disposition") in {"defer", "handoff", "conflict"}
               for point in promotion.get("points") or [])
    ):
        question = (promotion.get("answer_packet") or {}).get("question")
        items.append("继续处理：" + str(question or "待验证的会话内容"))
    return list(dict.fromkeys(items))


def distill_display_review(job: SessionDistillJob) -> dict[str, Any]:
    """Never let Agent self-reported success override the runtime evidence gate."""
    review = dict(job.semantic_review or {})
    promotion = job.promotion_summary or {}
    packet = promotion.get("answer_packet") or {}
    unfinished = distill_unfinished_work(job)
    review["unfinished_work"] = unfinished
    blocked = packet.get("answer_status") in {"PARTIAL", "UNANSWERED", "CONTRADICTED", "STALE"}
    unresolved = job.completion_disposition in {"deferred", "handoff", "conflict"} or any(
        point.get("disposition") in {"defer", "handoff", "conflict"}
        for point in promotion.get("points") or []
    )
    if blocked or unresolved:
        outcome = (
            str(packet.get("core_conclusion") or "整理尚未完成，本次未写入长期记忆。")
            if blocked or promotion.get("promoted")
            else "本次内容保留为待处理事项，未写入长期记忆。"
        )
        if unfinished:
            outcome += " 仍有待处理事项。"
        review["final_outcome"] = outcome
        review["evidence_status"] = "partial"
        review["last_turn_status"] = "unfinished" if unfinished else "unknown"
    elif packet.get("answer_status") in {"ANSWERED", "NOT_APPLICABLE"} and not promotion.get("promoted"):
        outcome = review.get("_authored_outcome") if review.get("_authored_digest") else None
        review["final_outcome"] = (f"{outcome}\n\n" if outcome else "") + "本次未新增或替换长期记忆。"
    return review


def project_distill_result(
    points: Iterable[Mapping[str, Any]],
    entries: Mapping[str, Mapping[str, Any]],
    *,
    empty_reasons: Iterable[str] = (),
    unfinished_work: Iterable[str] = (),
    source_review_complete: bool = False,
) -> dict[str, Any]:
    """Use one current snapshot for single-session and batch result prose.

    Replaced entries absent from this snapshot are not reported as new changes.
    Internal identities are used for deduplication only and never returned.
    """
    changes: dict[str, dict[str, Any]] = {}
    removed: set[str] = set()
    no_write: Counter[str] = Counter(empty_reasons)
    unresolved_points = False
    for point in points:
        disposition = str(point.get("disposition") or "")
        unresolved_points = unresolved_points or disposition in {"defer", "handoff", "conflict", "pending"}
        if disposition in {"add", "refine", "replace"}:
            for entry_id in point.get("canonical_truth_ids") or []:
                entry = entries.get(entry_id)
                if entry is None:
                    continue
                changes[entry_id] = {
                    "change": "added" if disposition == "add" else "replaced",
                    **({"knowledge_project": entry["knowledge_project"]}
                       if entry.get("knowledge_project") else {}),
                    "module": list(entry.get("module_path") or []),
                    **project_knowledge_content(
                        str(entry["title"]), str(entry["statement"]), entry.get("source_report"),
                        source_kinds=[point["evidence_basis"]] if point.get("evidence_basis") else (),
                    ),
                }
            removed.update(point.get("replaced_truth_ids") or [])
        else:
            no_write[_NO_WRITE_REASONS.get(disposition, "未写入")] += 1
    unfinished = list(dict.fromkeys(unfinished_work))
    unresolved = bool(unresolved_points or not source_review_complete and (
        unfinished or no_write.get("暂缓处理") or no_write.get("存在待解决冲突")
        or no_write.get("保留为未完成事项")))
    return {
        "organization_status": "partial" if unresolved else "completed",
        "knowledge_changes": sorted(
            changes.values(), key=lambda row: (tuple(row["module"]), row["title"])
        ),
        "removed_count": len(removed),
        "not_written": [
            {"reason": reason, "count": count}
            for reason, count in sorted(no_write.items())
        ],
        "unfinished_work": unfinished,
    }


async def current_distill_result(backend: Any, job: SessionDistillJob) -> dict[str, Any]:
    """Called only after verified completion, including its idempotent replay."""
    entries = {
        entry.id: entry.to_dict()
        for entry in await backend.structured_store.knowledge_store.list_entries(
            job.project_name
        )
    }
    points = job.promotion_summary.get("points") or []
    for point in points:
        if point.get("disposition") not in {"add", "refine", "replace"}:
            continue
        ids = point.get("canonical_truth_ids") or []
        if not ids or any(entry_id not in entries for entry_id in ids):
            raise ValueError("completion result is missing current knowledge")
        if any(entry_id in entries for entry_id in point.get("replaced_truth_ids") or []):
            raise ValueError("completion result still contains replaced knowledge")
    reason = (
        "保留为未完成事项"
        if job.promotion_summary.get("readback", {}).get("handoff_ids")
        else "没有需要长期记住的内容"
    )
    result = project_distill_result(
        points, entries, empty_reasons=[reason] if not points else (),
        unfinished_work=distill_unfinished_work(job),
        source_review_complete=(getattr(job, "status", None) == "completed"
            and job.promotion_summary.get("readback", {}).get("verified") is True
            and job.promotion_summary.get("readback", {}).get("source_revision") == job.source_revision
            and job.semantic_review.get("evidence_status") == "answered"
            and job.semantic_review.get("promotion_decision") == "promote"),
    )
    return {**result, **deferred_review(job)}
