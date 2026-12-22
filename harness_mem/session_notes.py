"""Job-bound, user-readable Session Note materialization."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
from typing import Any
from uuid import uuid4

from harness_mem.core.schemas.session_distill import SessionDistillJob


_COMPLETED_MARKER = re.compile(r"completed=([^ ]+)")
UNRECOVERABLE_SESSION_SUMMARY = (
    "The session topic could not be recovered from the available evidence."
)

_ANSWER_STATUS_LABELS = {
    "ANSWERED": "已验证",
    "PARTIAL": "证据不完整",
    "UNANSWERED": "没有充分证据",
    "CONTRADICTED": "证据冲突",
    "STALE": "证据已过期",
    "NOT_APPLICABLE": "不涉及长期记忆",
}
_PROMOTION_STATUS_LABELS = {
    "promoted": "已写入长期记忆",
    "partial": "部分写入长期记忆",
    "not_promoted": "未写入长期记忆",
}
_COMPLETION_LABELS = {
    "promoted": "形成长期记忆",
    "no_candidate": "无需长期记忆",
    "deferred": "暂缓处理",
    "handoff": "保留为未完成事项",
    "conflict": "存在待解决冲突",
}
_EVIDENCE_BASIS_LABELS = {
    "repository": "当前项目文件",
    "user_statement": "用户明确表达",
    "transcript": "会话内容",
}
_USER_VISIBLE_REPLACEMENTS = (
    (re.compile(r"\bjob_bound_truth\b", re.IGNORECASE), "按原处理记录回查"),
    (
        re.compile(r"\bsanitized_project_truth\b", re.IGNORECASE),
        "清理原文后按项目记忆回查",
    ),
    (re.compile(r"\bsemantic memor(?:y|ies)\b", re.IGNORECASE), "长期记忆"),
    (re.compile(r"\boutcome contract\b", re.IGNORECASE), "结果验收"),
    (re.compile(r"\bstop hook\b", re.IGNORECASE), "会话结束自动触发流程"),
    (re.compile(r"\bhook\b", re.IGNORECASE), "自动触发流程"),
    (re.compile(r"\banswer packet\b", re.IGNORECASE), "结果校验"),
    (re.compile(r"\bpromoted_items\b", re.IGNORECASE), "写入的长期记忆列表"),
    (re.compile(r"\bwake/search_memory\b", re.IGNORECASE), "继续任务和记忆检索"),
    (re.compile(r"\brelation\b", re.IGNORECASE), "关系记忆"),
    (re.compile(r"\btruth\b", re.IGNORECASE), "长期记忆"),
    (re.compile(r"\bcandidate\b", re.IGNORECASE), "待审记忆"),
    (re.compile(r"\bfail-closed\b", re.IGNORECASE), "安全性不明时停止操作"),
    (re.compile(r"\bnote\b", re.IGNORECASE), "会话摘要"),
    (re.compile("长期知识"), "长期记忆"),
    (re.compile("可读真值"), "可读长期记忆"),
    (re.compile("真值"), "长期记忆"),
)


def _readable_label(value: Any, labels: dict[str, str], fallback: str) -> str:
    return labels.get(str(value or ""), fallback)


def _readable_evidence_basis(values: Any) -> str:
    labels = [
        _EVIDENCE_BASIS_LABELS.get(str(value), str(value))
        for value in (values or [])
        if str(value).strip()
    ]
    return "、".join(labels) or "无"


def _user_visible_text(value: Any) -> str:
    """Translate known storage and audit jargon at the Note boundary."""

    text = str(value or "").strip()
    if re.search(r"[\u4e00-\u9fff]", text) is None:
        return text
    for pattern, replacement in _USER_VISIBLE_REPLACEMENTS:
        text = pattern.sub(replacement, text)
    return re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", text)


def is_meaningful_session_summary(value: Any) -> bool:
    """Reject empty, underspecified, and renderer-generated summary placeholders."""

    summary = " ".join(str(value or "").split())
    return len(summary) >= 12 and summary != UNRECOVERABLE_SESSION_SUMMARY


def session_note_path(notes_dir: Path, job: SessionDistillJob) -> Path:
    """Return the immutable Note path for one distill job/revision."""

    if not str(job.session_id).strip():
        raise ValueError("session note path requires a non-empty session identity")
    return notes_dir / "revisions" / job.id / f"{job.session_id}.md"


def existing_session_note_path(
    notes_dir: Path,
    job: SessionDistillJob,
) -> tuple[Path | None, str | None]:
    """Resolve one existing immutable Note, including pruned historical jobs."""

    session_id = str(job.session_id or "").strip()
    if session_id:
        expected = notes_dir / "revisions" / job.id / f"{session_id}.md"
        if expected.is_file():
            return expected, session_id
    revision_dir = notes_dir / "revisions" / job.id
    try:
        candidates = [
            path
            for path in revision_dir.glob("*.md")
            if path.is_file()
            and path.name != ".md"
            and not path.name.startswith(".")
            and path.stem.strip()
        ]
    except OSError:
        return None, None
    if len(candidates) != 1:
        return None, None
    return candidates[0], candidates[0].stem


def latest_session_note_path(notes_dir: Path, session_id: str) -> Path:
    """Return the convenient latest-Note path for a user-facing session id."""

    return notes_dir / f"{session_id}.md"


def delete_session_notes(notes_dir: Path, job: SessionDistillJob) -> dict[str, int]:
    """Remove the selected job's Note and latest session view.

    Active user processing is intentionally ephemeral after a successful
    finalize. Dream keeps its Notes as an archive and never calls this helper.
    Only the exact job/session paths are removed; no directory-wide cleanup is
    performed.
    """

    paths = {
        session_note_path(notes_dir, job),
        latest_session_note_path(notes_dir, job.session_id),
    }
    removed = 0
    failed = 0
    for path in paths:
        try:
            if path.is_file():
                path.unlink()
                removed += 1
        except OSError:
            failed += 1
    revision_dir = notes_dir / "revisions" / job.id
    try:
        if revision_dir.is_dir() and not any(revision_dir.iterdir()):
            revision_dir.rmdir()
    except OSError:
        pass
    return {"removed": removed, "failed": failed}


def materialize_session_note(
    job: SessionDistillJob,
    *,
    notes_dir: Path,
) -> dict[str, Any]:
    """Write an immutable job Note and advance the session's latest view safely."""

    content = render_session_note(job)
    immutable_path = session_note_path(notes_dir, job)
    _atomic_write(immutable_path, content)

    latest_path = latest_session_note_path(notes_dir, job.session_id)
    if _should_advance_latest(latest_path, job.completed_at):
        _atomic_write(latest_path, content)

    return {
        "path": str(immutable_path),
        "latest_path": str(latest_path),
        # Receipt hashes must bind the bytes a later verifier actually reads,
        # including the platform's newline behavior.
        "sha256": hashlib.sha256(immutable_path.read_bytes()).hexdigest(),
        "chars": len(content),
        "exists": immutable_path.is_file(),
        "meaningful": len(content.strip()) >= 200 and job.session_id in content,
        "job_binding_valid": job.id in content,
        "materialized_at": _now(),
    }


def render_session_note(job: SessionDistillJob) -> str:
    from harness_mem.commands.distill_result import distill_display_review

    review = distill_display_review(job)
    summary = _user_visible_text(
        review.get("session_summary") or review.get("final_user_request") or ""
    )
    outcome = _user_visible_text(
        review.get("final_outcome") or "No final outcome was recorded."
    )
    # The runtime replaces the displayed outcome when nothing is promoted.
    # Keep explicit session-only remarks separate from that authoritative status.
    remarks = review.get("_authored_notes") if review.get("_authored_digest") else None
    unfinished = [
        _user_visible_text(item)
        for item in review.get("unfinished_work", [])
        if str(item).strip()
    ]
    promotion = dict(job.promotion_summary or {})
    packet = dict(promotion.get("answer_packet") or {})
    promoted_items = list(packet.get("promoted_items") or [])
    owners = sorted({item.get("project_name") or job.project_name for item in promoted_items})
    completion_label = _readable_label(job.completion_disposition, _COMPLETION_LABELS, "状态未知")
    if packet.get("answer_status") in {"PARTIAL", "UNANSWERED", "CONTRADICTED", "STALE"}:
        if promotion.get("promoted"):
            completion_label = "部分写入，仍需处理" if unfinished else "部分内容写入长期记忆"
        else:
            completion_label = "未写入，仍需处理" if unfinished else "未写入长期记忆"
    elif unfinished:
        completion_label = "已写入，仍有未完成事项" if promotion.get("promoted") else "保留为未完成事项"
    elif promotion.get("points") and not promotion.get("promoted"):
        completion_label = "未新增长期记忆"
    completed = job.completed_at or datetime.now(timezone.utc)
    completed_iso = completed.isoformat()
    lines = [
        f"# {summary[:80] or 'Session Note'}",
        "",
        "> 历史会话记录（Note）：用于说明这次会话做了什么，不代表当前项目真相。",
        "",
        "## 会话主题",
        "",
        summary or UNRECOVERABLE_SESSION_SUMMARY,
        "",
        *(["## 仅供本场回顾", "", *[f"- {_user_visible_text(s)}" for s in remarks], ""]
          if isinstance(remarks, list) and remarks else []),
        "## 最终结果",
        "",
        outcome,
        "",
        "## 未完成工作",
        "",
    ]
    lines.extend(f"- {item}" for item in unfinished)
    if not unfinished:
        lines.append("- 无。")
    lines.extend(
        [
            "",
            "## 记忆治理结果",
            "",
            "- 结果："
            + completion_label,
            f"- 形成长期记忆：{int(promotion.get('promoted') or 0)} 条",
            "",
            "## 记忆整理与来源核验",
            "",
            "> 此处说明记忆内容和来源是否核对通过；原任务的执行与验收状态见“最终结果”和“未完成工作”。",
            "",
            f"- 会话末次请求：{_user_visible_text(packet.get('question') or '未记录。')}",
            "- 记忆内容与来源核验："
            + _readable_label(
                packet.get("answer_status"),
                _ANSWER_STATUS_LABELS,
                "没有充分证据",
            ),
            "- 整理结论："
            + _user_visible_text(
                packet.get("core_conclusion") or "未形成可验证结论。"
            ),
            f"- 证据来源：{_readable_evidence_basis(packet.get('evidence_basis'))}",
            f"- 来源核验时间：{packet.get('verified_at') or '无'}",
            "- 写入状态："
            + _readable_label(
                packet.get("promotion_status"),
                _PROMOTION_STATUS_LABELS,
                "未写入长期记忆",
            ),
            f"- 会话来源项目：{job.project_name}",
            f"- 记忆归属项目：{'、'.join(owners) or '本次无新增或替换'}",
            "",
            "### 写入的长期记忆",
            "",
            "",
            (
                "<!-- harness-mem audit: "
                f"session={job.session_id} job={job.id} completed={completed_iso} "
                f"disposition={job.completion_disposition or 'unknown'} -->"
            ),
            "",
        ]
    )
    insertion = len(lines) - 2
    references: dict[tuple[str, str], int] = {}
    rendered_items = []
    for item in promoted_items:
        source = item.get("source") or {}
        marker = ""
        if source.get("scope") == "account_only":
            speaker = {"user": "用户", "assistant": "助手"}.get(source.get("speaker"), "未知")
            key = (speaker, source.get("period", "时间不详"))
            marker = f"〔{references.setdefault(key, len(references) + 1)}〕"
        owner = f"【{item.get('project_name') or job.project_name}】" if len(owners) > 1 else ""
        rendered_items.append(f"- {owner}**{item.get('title') or '长期记忆'}**{marker}　{item.get('fact') or ''}")
    if references:
        rendered_items.extend(["", "以下来源仅支持当时的记述，不能据此认定当前事实或用户授权。", ""])
        for (speaker, period), index in references.items():
            rendered_items.append(f"- 〔{index}〕{period} · {speaker}记述")
    lines[insertion:insertion] = (rendered_items or ["- 无。"]) + [""]
    return "\n".join(lines)


def _should_advance_latest(path: Path, completed_at: datetime | None) -> bool:
    if not path.is_file():
        return True
    try:
        existing = path.read_text(encoding="utf-8")
    except OSError:
        return True
    match = _COMPLETED_MARKER.search(existing)
    if match is None:
        return True
    try:
        prior = datetime.fromisoformat(match.group(1).replace("Z", "+00:00"))
    except ValueError:
        return True
    current = completed_at or datetime.now(timezone.utc)
    if prior.tzinfo is None:
        prior = prior.replace(tzinfo=timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current >= prior


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid4().hex}.tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


__all__ = [
    "existing_session_note_path",
    "latest_session_note_path",
    "materialize_session_note",
    "render_session_note",
    "session_note_path",
]
