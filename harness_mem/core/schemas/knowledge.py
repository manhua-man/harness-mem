"""Schemas for current knowledge and short-lived processing material.

``KnowledgeEntry`` is the only durable memory row used by normal retrieval.
Sources support revalidation of that current row. Candidates, evidence, and
decisions exist only while a job is unfinished.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field, PrivateAttr, field_validator, model_validator

from harness_mem.core.schemas.assimilation import AssimilationDisposition
from harness_mem.core.schemas.evidence import EvidenceBasis, EvidenceBinding, EvidenceRef, VerificationOutcome
from harness_mem.core.schemas.source_report import ReportTopicJudgment, SourceReport, source_report_snapshot


KnowledgeCandidateStatus = Literal[
    "pending", "deferred", "conflict", "rejected", "assimilated"
]
KnowledgeCandidateType = Literal["memory", "rule", "relation"]
ClaimKind = Literal[
    "design_requirement",
    "implementation_fact",
    "durable_preference",
    "procedure",
    "source_report",
]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _deserialize_datetimes(data: dict, *names: str) -> dict:
    normalized = dict(data)
    for name in names:
        value = normalized.get(name)
        if isinstance(value, str):
            normalized[name] = datetime.fromisoformat(value)
    return normalized


def _single_line(value: str, *, field_name: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field_name} must not be empty")
    if "\n" in normalized or "\r" in normalized:
        raise ValueError(f"{field_name} must be a single line")
    return normalized


class KnowledgeEntry(BaseModel):
    """One current, independently retrievable project-knowledge statement."""

    id: str = Field(default_factory=lambda: str(uuid4()))
    project_name: str = Field(min_length=1)
    # The original project still owns the job, source locators and transaction.
    knowledge_project: str | None = None
    module_path: list[str] = Field(min_length=1)
    title: str = Field(min_length=1)
    statement: str = Field(min_length=1)
    source_report: SourceReport | None = None
    # Transient join from the transaction receipt. The canonical knowledge
    # payload and its version remain readable by earlier clients.
    _file_dependencies: dict[str, str] | None = PrivateAttr(default_factory=dict)
    _review_state: dict | None = PrivateAttr(default=None)
    verified_at: datetime | None = None
    created_at: datetime = Field(default_factory=_utc_now)
    updated_at: datetime = Field(default_factory=_utc_now)

    model_config = {"extra": "forbid"}

    @property
    def effective_project(self) -> str:
        return self.knowledge_project or self.project_name

    @field_validator("knowledge_project")
    @classmethod
    def normalize_owner(cls, value: str | None) -> str | None:
        return _single_line(value, field_name="knowledge_project") if value is not None else None

    @model_validator(mode="after")
    def retain_report_boundary(self) -> "KnowledgeEntry":
        if self.source_report is not None and (
            self.statement != self.source_report.render_statement()
            or self.title != self.source_report.render_title()
        ):
            raise ValueError("source-report knowledge must retain its attribution boundary")
        return self

    @field_validator("project_name", "title", "statement")
    @classmethod
    def normalize_single_line(cls, value: str, info) -> str:
        return _single_line(value, field_name=info.field_name)

    @field_validator("module_path")
    @classmethod
    def normalize_module_path(cls, value: list[str]) -> list[str]:
        return [_single_line(part, field_name="module_path") for part in value]

    def to_dict(self) -> dict:
        """Return the complete persistence payload, including hidden controls."""

        payload: dict[str, Any] = {
            "id": self.id,
            "project_name": self.project_name,
            "module_path": list(self.module_path),
            "title": self.title,
            "statement": self.statement,
            "verified_at": self.verified_at.isoformat() if self.verified_at else None,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }
        if self.knowledge_project is not None:
            payload["knowledge_project"] = self.knowledge_project
        if self.source_report is not None:
            payload["source_report"] = self.source_report.model_dump(mode="json")
        return payload

    @classmethod
    def from_dict(cls, data: dict) -> "KnowledgeEntry":
        normalized = _deserialize_datetimes(
            data, "verified_at", "created_at", "updated_at"
        )
        # Read rows from the abandoned Markdown-authority worktree long enough
        # to rewrite them in the clean shape. New writes never emit these keys.
        if "module_path" not in normalized and "topic_path" in normalized:
            normalized["module_path"] = normalized.pop("topic_path")
        for obsolete in ("source_refs", "claim_kind", "validity", "revision"):
            normalized.pop(obsolete, None)
        return cls(**normalized)


class KnowledgeSource(BaseModel):
    """Minimal locator used to revalidate one current knowledge statement."""

    id: str = Field(default_factory=lambda: str(uuid4()))
    knowledge_id: str = Field(min_length=1)
    project_name: str = Field(min_length=1)
    source_kind: str = Field(min_length=1)
    locator: str = Field(min_length=1)
    content_sha256: str | None = None
    verified_at: datetime
    bindings: list[EvidenceBinding] = Field(default_factory=list)

    model_config = {"extra": "forbid"}

    @field_validator("knowledge_id", "project_name", "source_kind", "locator")
    @classmethod
    def normalize_single_line(cls, value: str, info) -> str:
        return _single_line(value, field_name=info.field_name)

    @field_validator("content_sha256")
    @classmethod
    def normalize_digest(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().lower()
        if len(normalized) != 64 or any(
            character not in "0123456789abcdef" for character in normalized
        ):
            raise ValueError("content_sha256 must be 64 hexadecimal characters")
        return normalized

    def to_dict(self) -> dict:
        result: dict = {
            "id": self.id,
            "knowledge_id": self.knowledge_id,
            "project_name": self.project_name,
            "source_kind": self.source_kind,
            "locator": self.locator,
            "content_sha256": self.content_sha256,
            "verified_at": self.verified_at.isoformat(),
        }
        if self.bindings:
            result["bindings"] = [binding.to_dict() for binding in self.bindings]
        return result

    @classmethod
    def from_dict(cls, data: dict) -> "KnowledgeSource":
        return cls(**_deserialize_datetimes(data, "verified_at"))


class KnowledgeCandidate(BaseModel):
    """Job-scoped proposed knowledge that is never current project truth.

    The optional assimilation fields are an Agent proposal consumed by the
    trusted finalizer.  They are not an applied decision and disappear with the
    candidate workspace after a proved terminal result.
    """

    id: str = Field(default_factory=lambda: str(uuid4()))
    project_name: str
    candidate_type: KnowledgeCandidateType
    statement: str = Field(min_length=1)
    source_report: SourceReport | None = None
    status: KnowledgeCandidateStatus = "pending"
    assimilation_disposition: AssimilationDisposition | None = None
    assimilation_reason: str | None = None
    assimilation_target_ids: list[str] = Field(default_factory=list)
    assimilation_targets: list[dict[str, Any]] = Field(default_factory=list)
    canonical_title: str | None = None
    topic_path: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=_utc_now)
    updated_at: datetime = Field(default_factory=_utc_now)

    model_config = {"extra": "forbid"}

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "project_name": self.project_name,
            "candidate_type": self.candidate_type,
            "statement": self.statement,
            **({"source_report": self.source_report.model_dump(mode="json")}
               if self.source_report is not None else {}),
            "status": self.status,
            "assimilation_disposition": self.assimilation_disposition,
            "assimilation_reason": self.assimilation_reason,
            "assimilation_target_ids": list(self.assimilation_target_ids),
            "assimilation_targets": [dict(item) for item in self.assimilation_targets],
            "canonical_title": self.canonical_title,
            "topic_path": list(self.topic_path),
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "KnowledgeCandidate":
        normalized = _deserialize_datetimes(data, "created_at", "updated_at")
        # Candidates are temporary work material and may survive a code
        # upgrade while a job is waiting.  Older records used one optional
        # target id; the current model uses a list so one candidate can name
        # the exact current entries it is refining or replacing.  Normalize
        # that old shape on read instead of letting one stale file block all
        # archive processing.  A null old value carries no information.
        legacy_target = normalized.pop("assimilation_target_id", None)
        if "assimilation_target_ids" not in normalized:
            normalized["assimilation_target_ids"] = (
                [str(legacy_target).strip()]
                if str(legacy_target or "").strip()
                else []
            )
        elif normalized.get("assimilation_target_ids") is None:
            normalized["assimilation_target_ids"] = []
        return cls(**normalized)


class KnowledgeEvidence(BaseModel):
    """Job-scoped verification material for one proposed knowledge point."""

    id: str = Field(default_factory=lambda: str(uuid4()))
    project_name: str
    candidate_id: str
    distill_job_id: str | None = None
    evidence_basis: EvidenceBasis
    verification_outcome: VerificationOutcome
    verification_refs: list[EvidenceRef] = Field(default_factory=list)
    verification_reason_codes: list[str] = Field(default_factory=list)
    verified_at: datetime | None = None
    created_at: datetime = Field(default_factory=_utc_now)

    model_config = {"extra": "forbid"}

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "project_name": self.project_name,
            "candidate_id": self.candidate_id,
            "distill_job_id": self.distill_job_id,
            "evidence_basis": self.evidence_basis,
            "verification_outcome": self.verification_outcome,
            "verification_refs": [item.to_dict() for item in self.verification_refs],
            "verification_reason_codes": list(self.verification_reason_codes),
            "verified_at": self.verified_at.isoformat() if self.verified_at else None,
            "created_at": self.created_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "KnowledgeEvidence":
        normalized = _deserialize_datetimes(data, "verified_at", "created_at")
        normalized["verification_refs"] = [
            item if isinstance(item, EvidenceRef) else EvidenceRef.from_dict(item)
            for item in normalized.get("verification_refs") or []
        ]
        return cls(**normalized)


class AssimilationDecision(BaseModel):
    """Job-scoped assimilation result kept only for its processing lifetime."""

    id: str = Field(default_factory=lambda: str(uuid4()))
    project_name: str
    candidate_id: str
    disposition: AssimilationDisposition
    canonical_truth_ids: list[str] = Field(default_factory=list)
    predecessor_truth_ids: list[str] = Field(default_factory=list)
    predecessor_entries: list[KnowledgeEntry] = Field(default_factory=list)
    report_topic_judgment: ReportTopicJudgment | None = None
    report_topic_judgments: list[ReportTopicJudgment] = Field(default_factory=list)
    report_split: dict[str, Any] | None = None
    reason: str = Field(min_length=1)
    decided_at: datetime = Field(default_factory=_utc_now)

    model_config = {"extra": "forbid"}

    def to_dict(self) -> dict:
        payload = {
            "id": self.id,
            "project_name": self.project_name,
            "candidate_id": self.candidate_id,
            "disposition": self.disposition,
            "canonical_truth_ids": list(self.canonical_truth_ids),
            "predecessor_truth_ids": list(self.predecessor_truth_ids),
            "predecessor_entries": [item.to_dict() for item in self.predecessor_entries],
            "reason": self.reason,
            "decided_at": self.decided_at.isoformat(),
        }
        if self.report_topic_judgment is not None:
            payload["report_topic_judgment"] = self.report_topic_judgment.model_dump(mode="json")
        if self.report_topic_judgments:
            payload["report_topic_judgments"] = [item.model_dump(mode="json") for item in self.report_topic_judgments]
        if self.report_split is not None:
            payload["report_split"] = dict(self.report_split)
        return payload

    @classmethod
    def from_dict(cls, data: dict) -> "AssimilationDecision":
        normalized = _deserialize_datetimes(data, "decided_at")
        normalized["predecessor_entries"] = [
            item if isinstance(item, KnowledgeEntry) else KnowledgeEntry.from_dict(item)
            for item in normalized.get("predecessor_entries") or []
        ]
        raw_judgment = normalized.get("report_topic_judgment")
        if raw_judgment is None:
            normalized["report_topic_judgment"] = None
        elif not isinstance(raw_judgment, ReportTopicJudgment):
            normalized["report_topic_judgment"] = ReportTopicJudgment.model_validate(raw_judgment)
        normalized["report_topic_judgments"] = [
            item if isinstance(item, ReportTopicJudgment) else ReportTopicJudgment.model_validate(item)
            for item in normalized.get("report_topic_judgments") or []
        ]
        if normalized.get("report_split") is None:
            normalized["report_split"] = None
        return cls(**normalized)


def target_version(snapshot: Mapping[str, Any]) -> str:
    """Hash the offered title, statement, module and report authority."""

    body = {
        "title": snapshot.get("title"),
        "statement": snapshot.get("statement"),
        "topic_path": list(snapshot.get("topic_path") or []),
        "source_report": snapshot.get("source_report"),
    }
    encoded = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def entry_version_snapshot(entry: KnowledgeEntry) -> dict[str, Any]:
    snapshot = {
        "id": entry.id,
        "title": entry.title,
        "statement": entry.statement,
        "topic_path": list(entry.module_path),
        "source_report": source_report_snapshot(entry.source_report),
    }
    snapshot["version"] = target_version(snapshot)
    return snapshot


__all__ = [
    "target_version",
    "entry_version_snapshot",
    "AssimilationDecision",
    "ClaimKind",
    "KnowledgeCandidate",
    "KnowledgeCandidateStatus",
    "KnowledgeCandidateType",
    "KnowledgeEntry",
    "KnowledgeEvidence",
    "KnowledgeSource",
]
