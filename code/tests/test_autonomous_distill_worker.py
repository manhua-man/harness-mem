from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

import pytest

from harness_mem.adapters.snapshot import persist_session_snapshot
from harness_mem.autonomous.models import (
    AssimilationDecision,
    AutonomousDecision,
    CandidateVerificationDecision,
    DistillCandidate,
)
from harness_mem.autonomous.provider import (
    ProviderError,
    ProviderResult,
)
from harness_mem.autonomous.worker import (
    _build_candidate_verification_manifest,
    _candidate_statement_from_arguments,
    _decide_with_candidate_retry,
    _assimilate_prepared_in_bounded_batches,
    _assimilate_with_schema_retry,
    _govern_unfinished_handoff,
    _normalize_zero_candidate_signal_labels,
    _zero_candidate_validation_errors,
    _preferred_job_is_eligible,
    autonomous_receipt_path,
    autonomous_config_fingerprint,
    record_post_turn_preflight_failure,
    record_post_turn_retry_backoff,
    read_autonomous_receipt,
    normalize_provider_review_state,
    _required_confidence,
    _normalize_rule_candidate_fields,
    _split_verified_source_clauses,
    _verify_candidates,
    provider_candidate_control_reason,
    run_autonomous_distill_batch,
)
from harness_mem.core.schemas.session_distill import SessionDistillJob
from harness_mem.config.merge import MergedConfig, load_merged_config
from harness_mem.commands.separated_assimilation import (
    SeparatedPreparedAssimilation,
    validate_knowledge_module_path,
    validate_separated_assimilation_decision,
)
from harness_mem.core.schemas.observation import Observation
from harness_mem.outcome_probe import inspect_autonomous_outcome
from harness_mem.hook_receipts import record_hook_execution
from harness_mem.storage.local_memory_backend import LocalMemoryBackend


@pytest.fixture(autouse=True)
def isolated_worker_host_state(tmp_path, monkeypatch):
    """Every worker here consumes fictional sources and in-process providers."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "isolated-home")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "isolated-codex-home"))

    class ForbiddenPopen:
        def __init__(self, *_args, **_kwargs):
            pytest.fail("deterministic worker tests must not dispatch a native host")

        def __class_getitem__(cls, _item):
            return cls

    monkeypatch.setattr("harness_mem.autonomous.executors.host_structured_cli.subprocess.Popen", ForbiddenPopen)
    monkeypatch.setattr("harness_mem.autonomous.executors.codex_app_server.CodexAppServer.run", ForbiddenPopen)
    # Host Hook execution is separately owned. These worker consumers test a
    # declared fake preflight rather than dispatching a real Hook event.
    monkeypatch.setattr("harness_mem.autonomous.worker.challenge_hook_reentry_guard", lambda *_args, **_kwargs: {
        "all_blocked": True, "downstream_jobs_created": 0, "actions": {},
        "fixture_boundary": "no-host-event-dispatched",
    })



async def persist_fixture_snapshot(backend, observation, **kwargs):
    source = Path(kwargs["project_root"]) / "fixture-sources" / (kwargs["session_id"] + ".txt")
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(kwargs["source_text"], encoding="utf-8")
    kwargs["source_uri"] = source.resolve().as_uri()
    return await persist_session_snapshot(backend, observation, **kwargs)


def _verify_all_candidates(self, manifest, *, runtime_dir, heartbeat=None):
    del runtime_dir
    if heartbeat is not None:
        heartbeat()
    return ProviderResult(
        decision=CandidateVerificationDecision.model_validate(
            {
                "points": [
                    {
                        "candidate_index": item["candidate_index"],
                        "semantic_support": "supported",
                        "future_scope": "durable", "source_use": "reusable_knowledge",
                        "scope_segments": [{"text": item.get("scope_text", item["statement"]),
                            "source_use": "reusable_knowledge", "future_scope": "durable",
                            "standalone": True, "content_role": "claim", "source_support": "supported"}],
                        "reason": "The complete fixture source supports this reusable project point.",
                    }
                    for item in manifest["candidates"]
                ]
            }
        ),
        provider=self.name,
        model="deterministic-test",
        duration_seconds=0.01,
        input_sha256="e" * 64,
        response_sha256="f" * 64,
        input_tokens=20,
        output_tokens=10,
        total_tokens=30,
        event_count=1,
    )


def test_disabled_background_returns_setup_required_without_running(
    tmp_path: Path,
) -> None:
    backend = LocalMemoryBackend(tmp_path / "data")
    asyncio.run(backend.init())
    try:
        result = run_autonomous_distill_batch(
            backend,
            project_name="demo",
            project_root=tmp_path,
            config=load_merged_config(tmp_path),
            trigger_id=None,
            client="codex",
        )
    finally:
        asyncio.run(backend.close())

    assert result["state"] == "setup_required"
    assert "disabled" in result["reason"].casefold()


def test_completed_maintenance_session_cannot_start_the_ordinary_worker(
    tmp_path: Path,
) -> None:
    from harness_mem.maintenance_lock import exclusive_maintenance_run

    backend = LocalMemoryBackend(tmp_path / "data")
    asyncio.run(backend.init())
    project_root = tmp_path / "project"
    project_root.mkdir()
    try:
        with exclusive_maintenance_run(
            backend.data_dir,
            run_id="archive-run",
            operation="archive-distill",
            owner_session_ids=["maintenance-session"],
        ):
            pass
        result = run_autonomous_distill_batch(
            backend,
            project_name="demo",
            project_root=project_root,
            config=MergedConfig(distill_autonomous_enabled=True),
            trigger_id="maintenance-session",
            client="codex",
            launch_source="ide_hook",
        )
    finally:
        asyncio.run(backend.close())

    assert result == {
        "success": False,
        "state": "busy",
        "reason": "exclusive_maintenance_run_active",
        "outcomes": [],
    }


def test_explicit_worker_does_not_require_profile_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HARNESS_MEM_CODEX_EXECUTABLE", "codex-bin")
    backend = LocalMemoryBackend(tmp_path / "data")
    asyncio.run(backend.init())
    project_root = tmp_path / "project"
    project_root.mkdir()
    try:
        result = run_autonomous_distill_batch(
            backend,
            project_name="demo",
            project_root=project_root,
            config=MergedConfig(
                distill_autonomous_enabled=True,
            ),
            trigger_id="session-profile-error",
            client="codex",
            dispatch_generation="generation-profile-error",
            launch_source="manual",
        )
    finally:
        asyncio.run(backend.close())

    assert result["state"] == "idle"


def test_hook_dream_disabled_writes_a_waitable_terminal_receipt(
    tmp_path: Path,
) -> None:
    from harness_mem.commands.dream import dream_auto_tick
    import harness_mem.host_entry.__main__ as host_entry

    backend = LocalMemoryBackend(tmp_path / "data")
    asyncio.run(backend.init())
    project_root = tmp_path / "project"
    project_root.mkdir()
    try:
        result = asyncio.run(
            dream_auto_tick(
                backend,
                project_name="demo",
                project_root=str(project_root),
                config=MergedConfig(
                    distill_autonomous_enabled=False,
                ),
                source="ide_hook",
                trigger_id="session-disabled",
                trigger_job_id="job-disabled",
            )
        )
        receipt_path = autonomous_receipt_path(
            backend.data_dir,
            project_name="demo",
            project_root=project_root,
        )
        receipt = read_autonomous_receipt(
            backend.data_dir,
            project_name="demo",
            project_root=project_root,
        )
        exit_code, output = host_entry._wait_for_autonomous_receipt(
            data_dir=backend.data_dir,
            project_root=project_root,
            project_name="demo",
            trigger_id="session-disabled",
            dispatch_generation=None,
            receipt_path=receipt_path,
            initial_receipt=None,
            timeout_seconds=1,
            monotonic=lambda: 0.0,
            sleep=lambda _seconds: pytest.fail("matching failure receipt was ignored"),
        )
    finally:
        asyncio.run(backend.close())

    assert result["status"] == "failed"
    assert receipt is not None
    assert receipt["state"] == "failed"
    assert receipt["trigger_id"] == "session-disabled"
    assert receipt["error"]["kind"] == "setup_required"
    assert exit_code != 0
    assert json.loads(output)["state"] == "failed"


def test_autonomous_config_fingerprint_binds_authorization_and_cli() -> None:
    base = MergedConfig(
        distill_autonomous_enabled=True,
    )
    changed_enabled = MergedConfig(
        distill_autonomous_enabled=False,
    )
    changed_cli = MergedConfig(
        distill_autonomous_enabled=True,
        distill_autonomous_cli="hermes",
    )

    base_fingerprint = autonomous_config_fingerprint(base)
    assert base_fingerprint != autonomous_config_fingerprint(changed_enabled)
    assert base_fingerprint != autonomous_config_fingerprint(changed_cli)


def test_post_turn_preflight_failure_writes_terminal_nonsemantic_receipt(
    tmp_path: Path,
) -> None:
    receipt = record_post_turn_preflight_failure(
        tmp_path / "data",
        project_name="demo",
        project_root=tmp_path,
        trigger_id="session-unavailable",
        client="codex",
        dispatch_generation="generation-1",
        error={
            "kind": "evidence_staging_failed",
            "message": "session_id is not available for this project",
        },
    )

    assert receipt["state"] == "failed"
    assert receipt["trigger_id"] == "session-unavailable"
    assert receipt["dispatch_generation"] == "generation-1"
    assert receipt["execution_source"] == "hook_background"
    assert receipt["job_id"] is None
    assert receipt["provider"] is None
    assert receipt["error"] == {
        "kind": "evidence_staging_failed",
        "message": "session_id is not available for this project",
    }
    assert read_autonomous_receipt(
        tmp_path / "data", project_name="demo", project_root=tmp_path
    ) == receipt


def test_post_turn_retry_backoff_writes_deferred_nonsemantic_receipt(
    tmp_path: Path,
) -> None:
    receipt = record_post_turn_retry_backoff(
        tmp_path / "data",
        project_name="demo",
        project_root=tmp_path,
        trigger_id="session-retryable",
        client="codex",
        dispatch_generation="generation-1",
        job_id="job-retryable",
        retry_after="2026-08-20T09:00:00+00:00",
    )

    assert receipt["state"] == "deferred"
    assert receipt["trigger_id"] == "session-retryable"
    assert receipt["job_id"] == "job-retryable"
    assert receipt["provider"] is None
    assert receipt["batch"]["deferred"] == 1
    assert receipt["error"] == {
        "kind": "retry_backoff",
        "message": "distill job is waiting for its scheduled retry",
        "retry_after": "2026-08-20T09:00:00+00:00",
    }


def test_trigger_receipt_stays_bound_to_preferred_job_when_backlog_finishes_later(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    project = tmp_path / "project"
    project.mkdir()
    backend = LocalMemoryBackend(data_dir)
    asyncio.run(backend.init())
    preferred = SessionDistillJob(
        id="preferred-job",
        idempotency_key="preferred-key",
        project_name="demo",
        project_root=str(project),
        client="codex",
        session_id="trigger-session",
        source_id="preferred-source",
        source_revision="sha256:" + "a" * 64,
    )
    backlog = SessionDistillJob(
        id="backlog-job",
        idempotency_key="backlog-key",
        project_name="demo",
        project_root=str(project),
        client="codex",
        session_id="backlog-session",
        source_id="backlog-source",
        source_revision="sha256:" + "b" * 64,
    )

    class _Provider:
        name = "deterministic"

    monkeypatch.setattr(
        backend.transcript_store,
        "get_distill_job",
        lambda job_id: preferred if job_id == preferred.id else None,
    )
    monkeypatch.setattr(
        "harness_mem.autonomous.worker.pending_distill_jobs",
        lambda *_args, **_kwargs: [backlog],
    )

    def fake_run_one(_backend, *, job_id, **_kwargs):
        session_id = (
            preferred.session_id if job_id == preferred.id else backlog.session_id
        )
        return {
            "status": "completed",
            "job_id": job_id,
            "session_id": session_id,
            "provider": {"job_id": job_id, "total_tokens": 1},
            "note": {"path": str(tmp_path / f"{job_id}.md"), "sha256": "c" * 64},
            "last_semantic_success_at": "2026-08-19T00:00:00+00:00",
            "last_job_completed_at": "2026-08-19T00:00:01+00:00",
            "last_note_materialized_at": "2026-08-19T00:00:02+00:00",
            "error": None,
        }

    monkeypatch.setattr("harness_mem.autonomous.worker._run_one", fake_run_one)
    try:
        result = run_autonomous_distill_batch(
            backend,
            project_name="demo",
            project_root=project,
            config=load_merged_config(project),
            trigger_id=preferred.session_id,
            client="codex",
            provider=_Provider(),
            max_jobs=2,
            preferred_job_id=preferred.id,
            launch_source="ide_hook",
            dispatch_generation="preferred-generation",
        )
        receipt = result["receipt"]
        assert [item["job_id"] for item in result["outcomes"]] == [
            preferred.id,
            backlog.id,
        ]
        assert receipt["state"] == "succeeded"
        assert receipt["trigger_id"] == preferred.session_id
        assert receipt["dispatch_generation"] == "preferred-generation"
        assert receipt["job_id"] == preferred.id
        assert receipt["session_id"] == preferred.session_id
        assert receipt["provider"]["job_id"] == preferred.id
        assert receipt["batch"]["jobs"][-1]["job_id"] == backlog.id
    finally:
        asyncio.run(backend.close())


def test_assimilation_retries_one_invalid_knowledge_item_shape(tmp_path: Path) -> None:
    attempts: list[dict] = []

    class _Provider:
        name = "schema-retry-provider"

        def assimilate(self, manifest, *, runtime_dir, heartbeat=None):
            del runtime_dir
            attempts.append(manifest)
            if heartbeat is not None:
                heartbeat()
            if len(attempts) == 1:
                raise ProviderError(
                    "Responses provider returned invalid assimilation JSON: missing title",
                    kind="unrecoverable",
                    failure_reason="decision_schema",
                )
            return ProviderResult(
                decision=AssimilationDecision.model_validate({"points": []}),
                provider=self.name,
                model="deterministic-test",
                duration_seconds=0.01,
                input_sha256="a" * 64,
                response_sha256="b" * 64,
                input_tokens=10,
                output_tokens=10,
                total_tokens=20,
                event_count=1,
            )

    result = _assimilate_with_schema_retry(
        _Provider(),
        manifest={"verified_candidates": []},
        runtime_dir=tmp_path,
        heartbeat=None,
    )

    assert isinstance(result.decision, AssimilationDecision)
    assert len(attempts) == 2
    feedback = attempts[1]["assimilation_validation_feedback"]
    assert "missing title" in feedback["errors"][0]
    assert "split the offending statement" in feedback["instruction"]
    assert "Do not repeat or lightly rephrase" in feedback["instruction"]
    assert "matched_truth_handles=[] for add" in feedback["instruction"]


def test_assimilation_preserves_unique_atomic_source_clause_after_lossy_retries(
    tmp_path: Path,
) -> None:
    attempts: list[dict] = []
    candidate_id = "candidate-revision-identity"

    class _Provider:
        name = "lossy-provider"

        def assimilate(self, manifest, *, runtime_dir, heartbeat=None):
            del runtime_dir, heartbeat
            attempts.append(manifest)
            return ProviderResult(
                decision=AssimilationDecision.model_validate(
                    {
                        "points": [
                            {
                                "candidate_id": candidate_id,
                                "disposition": "add",
                                "matched_truth_handles": [],
                                "canonical_title": None,
                                "canonical_statement": None,
                                "topic_path": [],
                                "knowledge_items": [
                                    {
                                        "title": "Appended content creates revision",
                                        "statement": "追加内容必须创建新 revision。",
                                        "topic_path": ["Revision identity"],
                                        "claim_kind": "design_requirement",
                                    },
                                    {
                                        "title": "Content-hash revision identity",
                                        "statement": "revision 身份由内容哈希确定。",
                                        "topic_path": ["Revision identity"],
                                        "claim_kind": "design_requirement",
                                    }
                                ],
                                "reason": "This verified project rule remains durable.",
                            }
                        ]
                    }
                ),
                provider=self.name,
                model="deterministic-test",
                duration_seconds=0.01,
                input_sha256="a" * 64,
                response_sha256="b" * 64,
                input_tokens=10,
                output_tokens=10,
                total_tokens=20,
                event_count=1,
            )

    prepared = SeparatedPreparedAssimilation(
        project_name="demo",
        project_root=str(tmp_path),
        candidate_ids=(candidate_id,),
        eligible_candidate_ids=(candidate_id,),
        automatic_points=(),
        answer_status_by_candidate={candidate_id: "ANSWERED"},
        truth_by_handle={},
        manifest={
            "verified_candidates": [
                {
                    "candidate_id": candidate_id,
                    "statement": (
                        "revision 身份应由内容哈希确定，而不能只依赖 session_id、"
                        "mtime 和 size；同一会话追加内容时必须创建新 revision。"
                    ),
                }
            ]
        },
    )

    result = _assimilate_prepared_in_bounded_batches(
        _Provider(),
        prepared=prepared,
        runtime_dir=tmp_path,
        heartbeat=None,
    )

    assert len(attempts) == 3
    assert result.provider.endswith("->runtime_source_clause")
    items = result.decision.points[0].knowledge_items
    assert [item.title for item in items] == [
        "revision 身份 由内容哈希确定",
        "同一会话追加内容时 创建新 revision",
    ]
    assert all(item.topic_path == ["Revision identity"] for item in items)
    assert items[0].statement == (
        "revision 身份应由内容哈希确定，而不能只依赖 session_id、mtime 和 size"
    )
    assert items[1].statement == "同一会话追加内容时必须创建新 revision"


@pytest.mark.parametrize("correct_on_retry", [False, True])
@pytest.mark.parametrize(
    "source_clauses",
    [
        [
            "revision 身份应由内容哈希确定",
            "同一会话追加内容时必须创建新 revision",
        ],
        [
            "Revision identity should derive from content hashes",
            "Appended content must create a new revision",
        ],
    ],
)
def test_assimilation_repairs_combined_provider_item_from_verified_source(
    tmp_path: Path, correct_on_retry: bool, source_clauses: list[str],
) -> None:
    candidate_id = "candidate-combined-revision"
    attempts: list[dict] = []
    source = "；".join(source_clauses) + "。"

    class _Provider:
        name = "combined-provider"

        def assimilate(self, manifest, *, runtime_dir, heartbeat=None):
            del runtime_dir, heartbeat
            attempts.append(manifest)
            statements = source_clauses if correct_on_retry and len(attempts) > 1 else [source]
            return ProviderResult(
                decision=AssimilationDecision.model_validate(
                    {
                        "points": [
                            {
                                "candidate_id": candidate_id,
                                "disposition": "add",
                                "matched_truth_handles": [],
                                "knowledge_items": [
                                    {
                                        "title": "Revision identity and growth",
                                        "statement": statement,
                                        "topic_path": ["Revision identity"],
                                        "claim_kind": "design_requirement",
                                    }
                                    for statement in statements
                                ],
                                "reason": "The provider combined two durable obligations.",
                            }
                        ]
                    }
                ),
                provider=self.name,
                model="deterministic-test",
                duration_seconds=0.01,
                input_sha256="a" * 64,
                response_sha256="b" * 64,
                input_tokens=10,
                output_tokens=10,
                total_tokens=20,
                event_count=1,
            )

    prepared = SeparatedPreparedAssimilation(
        project_name="demo",
        project_root=str(tmp_path),
        candidate_ids=(candidate_id,),
        eligible_candidate_ids=(candidate_id,),
        automatic_points=(),
        answer_status_by_candidate={candidate_id: "ANSWERED"},
        truth_by_handle={},
        manifest={
            "verified_candidates": [
                {
                    "candidate_id": candidate_id,
                    "statement": source,
                }
            ]
        },
    )

    result = _assimilate_prepared_in_bounded_batches(
        _Provider(), prepared=prepared, runtime_dir=tmp_path, heartbeat=None
    )

    assert len(attempts) == (2 if correct_on_retry else 3)
    assert "independent obligations" in attempts[1]["assimilation_validation_feedback"]["errors"][0]
    assert result.provider == (
        "combined-provider" if correct_on_retry else "combined-provider->runtime_source_clause"
    )
    items = result.decision.points[0].knowledge_items
    assert [item.statement for item in items] == source_clauses
    assert all(item.topic_path == ["Revision identity"] for item in items)
    assert all(item.claim_kind == "design_requirement" for item in items)
    assert result.decision.points[0].matched_truth_handles == []
    validate_separated_assimilation_decision(prepared, result.decision)


@pytest.mark.parametrize("canonical_fields", [False, True])
@pytest.mark.parametrize(
    "statement",
    [
        "适配器必须通过增长测试与零丢失重建测试。",
        "Adapter qualification must include growth and lossless reconstruction tests.",
        "适配器必须具备真实路径、真实样本、项目匹配规则和支持声明。",
        "适配器必须具备真实路径、真实样本和 hook/transcript 能力三者之一。",
        "缓存记录必须一起发布；缓存记录必须属于同一事务。",
        "如果缓存失效，必须重新读取；否则必须复用现有内容。",
        "If the cache is stale, it must be refreshed; otherwise it must be reused.",
        "缓存必须重新读取或者复用；调用方必须选择其中一种方式。",
        "Cache records must be published together; cache records must share one transaction.",
        "The parser preserves content; the worker must validate it.",
    ],
)
def test_assimilation_preserves_related_or_conditional_source_clauses(
    tmp_path: Path, canonical_fields: bool, statement: str,
) -> None:
    attempts: list[dict] = []
    candidate_id = "related-obligation"
    knowledge = {
        "title": "Verified contract",
        "statement": statement,
        "topic_path": ["Runtime contract"],
        "claim_kind": "design_requirement",
    }
    point = {
        "candidate_id": candidate_id,
        "disposition": "add",
        "reason": "The related clauses describe one verified contract.",
        **(
            {
                "canonical_title": knowledge["title"],
                "canonical_statement": statement,
                "topic_path": knowledge["topic_path"],
            }
            if canonical_fields
            else {"knowledge_items": [knowledge]}
        ),
    }

    class _Provider:
        name = "related-provider"

        def assimilate(self, manifest, *, runtime_dir, heartbeat=None):
            del runtime_dir, heartbeat
            attempts.append(manifest)
            return ProviderResult(
                decision=AssimilationDecision.model_validate({"points": [point]}),
                provider=self.name,
                model="deterministic-test",
                duration_seconds=0.01,
                input_sha256="a" * 64,
                response_sha256="b" * 64,
                input_tokens=10,
                output_tokens=10,
                total_tokens=20,
                event_count=1,
            )

    prepared = SeparatedPreparedAssimilation(
        project_name="demo",
        project_root=str(tmp_path),
        candidate_ids=(candidate_id,),
        eligible_candidate_ids=(candidate_id,),
        automatic_points=(),
        answer_status_by_candidate={candidate_id: "ANSWERED"},
        truth_by_handle={},
        manifest={
            "verified_candidates": [
                {"candidate_id": candidate_id, "statement": statement}
            ]
        },
    )
    result = _assimilate_prepared_in_bounded_batches(
        _Provider(), prepared=prepared, runtime_dir=tmp_path, heartbeat=None
    )

    assert len(attempts) == 1
    assert result.provider == "related-provider"
    assert result.schema_valid is True
    accepted = result.decision.points[0]
    assert accepted.disposition == "add"
    assert (
        accepted.canonical_statement if canonical_fields
        else accepted.knowledge_items[0].statement
    ) == statement


def test_verified_source_split_preserves_adapter_subject_for_three_points() -> None:
    clauses = _split_verified_source_clauses(
        "七个平台适配器都必须具备真实路径、真实样本和项目匹配规则，"
        "并通过增长测试与零丢失重建测试；"
        "Hook 支持和 transcript 支持必须分开声明。"
    )

    assert clauses == [
        "七个平台适配器都必须具备真实路径、真实样本和项目匹配规则",
        "七个平台适配器都必须通过增长测试与零丢失重建测试",
        "Hook 支持和 transcript 支持必须分开声明",
    ]


def test_rule_candidate_fields_swap_only_obvious_action_condition_reversal() -> None:
    assert _normalize_rule_candidate_fields(
        "已标记 distilled 的会话继续增长时",
        "创建新的蒸馏任务并重新处理新增 revision。",
    ) == (
        "创建新的蒸馏任务并重新处理新增 revision。",
        "已标记 distilled 的会话继续增长时",
    )
    assert _normalize_rule_candidate_fields(
        "创建新的蒸馏任务并重新处理新增 revision。",
        "已标记 distilled 的会话继续增长时",
    ) == (
        "创建新的蒸馏任务并重新处理新增 revision。",
        "已标记 distilled 的会话继续增长时",
    )


def test_assimilation_does_not_recover_ambiguous_source_clauses(
    tmp_path: Path,
) -> None:
    candidate_id = "candidate-ambiguous"

    class _Provider:
        name = "lossy-provider"

        def assimilate(self, manifest, *, runtime_dir, heartbeat=None):
            del manifest, runtime_dir, heartbeat
            return ProviderResult(
                decision=AssimilationDecision.model_validate(
                    {
                        "points": [
                            {
                                "candidate_id": candidate_id,
                                "disposition": "add",
                                "matched_truth_handles": [],
                                "canonical_title": None,
                                "canonical_statement": None,
                                "topic_path": [],
                                "knowledge_items": [
                                    {
                                        "title": "Adapter qualification",
                                        "statement": "适配器必须通过验证。",
                                        "topic_path": ["Adapters"],
                                        "claim_kind": "design_requirement",
                                    }
                                ],
                                "reason": "This verified project rule remains durable.",
                            }
                        ]
                    }
                ),
                provider=self.name,
                model="deterministic-test",
                duration_seconds=0.01,
                input_sha256="a" * 64,
                response_sha256="b" * 64,
                input_tokens=10,
                output_tokens=10,
                total_tokens=20,
                event_count=1,
            )

    prepared = SeparatedPreparedAssimilation(
        project_name="demo",
        project_root=str(tmp_path),
        candidate_ids=(candidate_id,),
        eligible_candidate_ids=(candidate_id,),
        automatic_points=(),
        answer_status_by_candidate={candidate_id: "ANSWERED"},
        truth_by_handle={},
        manifest={
            "verified_candidates": [
                {
                    "candidate_id": candidate_id,
                    "statement": (
                        "适配器必须声明 hook 与 transcript 支持，并具备 path、"
                        "sample 和 test；适配器还必须验证 path、sample 和 test。"
                    ),
                }
            ]
        },
    )

    result = _assimilate_prepared_in_bounded_batches(
        _Provider(),
        prepared=prepared,
        runtime_dir=tmp_path,
        heartbeat=None,
    )

    assert result.decision.points[0].disposition == "defer"
    assert result.schema_valid is False


@pytest.mark.parametrize(("batch_size", "effective_size"), [(None, 16), (1, 1), (8, 8), (16, 16)])
def test_assimilation_batches_large_verified_sets_and_revalidates_full_coverage(
    tmp_path: Path,
    batch_size: int | None,
    effective_size: int,
) -> None:
    from harness_mem.core.schemas.source_report import SourceReport

    candidate_ids = tuple(f"candidate-{index}" for index in range(19))
    report = SourceReport(speaker="assistant", period="unknown source-session timestamp",
        session_id="session", source_id="source", source_revision="sha256:source",
        exchange_indexes=[1], text="This bounded diagnostic did not establish deployment.")
    current_truth = [
        {"handle": "T1", "kind": "knowledge_entry", "title": "Ordinary scope",
         "statement": "An unrelated fact retains its scope.", "topic_path": ["scope"]},
        {"handle": "T2", "kind": "knowledge_entry", "title": report.render_title(),
         "statement": report.render_statement(), "topic_path": ["scope"],
         "source_report": report.model_dump(mode="json", exclude={"text"})},
    ]
    prepared = SeparatedPreparedAssimilation(
        project_name="demo",
        project_root=str(tmp_path),
        candidate_ids=candidate_ids,
        eligible_candidate_ids=candidate_ids,
        automatic_points=(),
        answer_status_by_candidate={
            candidate_id: "ANSWERED" for candidate_id in candidate_ids
        },
        truth_by_handle={"T1": "truth-1", "T2": "truth-2"},
        manifest={
            "contract_version": "separated-knowledge-assimilation-v1",
            "project_name": "demo",
            "current_modules": [],
            "current_truth": current_truth,
            "verified_candidates": [
                {
                    "candidate_id": candidate_id,
                    "statement": f"Verified project rule {index}.",
                }
                for index, candidate_id in enumerate(candidate_ids)
            ],
        },
    )
    original_manifest = json.loads(json.dumps(prepared.manifest))

    class _Provider:
        name = "bounded-batch-provider"

        def __init__(self) -> None:
            self.batches: list[list[str]] = []
            self.prior_counts: list[int] = []

        def assimilate(self, manifest, *, runtime_dir, heartbeat=None):
            del runtime_dir
            assert manifest["current_truth"] == current_truth
            batch = [
                item["candidate_id"] for item in manifest["verified_candidates"]
            ]
            self.batches.append(batch)
            self.prior_counts.append(len(manifest.get("prior_batch_knowledge") or []))
            if heartbeat is not None:
                heartbeat()
            return ProviderResult(
                decision=AssimilationDecision.model_validate(
                    {
                        "points": [
                            {
                                "candidate_id": candidate_id,
                                "disposition": "add",
                                "matched_truth_handles": [],
                                "canonical_title": None,
                                "canonical_statement": None,
                                "topic_path": [],
                                "knowledge_items": [
                                    {
                                        "title": f"Verified rule {candidate_id}",
                                        "statement": (
                                            "Verified project rule "
                                            f"{candidate_id.rsplit('-', 1)[-1]}."
                                        ),
                                        "topic_path": ["verified rules"],
                                        "claim_kind": "procedure",
                                    }
                                ],
                                "reason": "This verified point is durable project knowledge.",
                            }
                            for candidate_id in batch
                        ]
                    }
                ),
                provider=self.name,
                model="deterministic-test",
                duration_seconds=0.01,
                input_sha256=str(len(self.batches)) * 64,
                response_sha256="f" * 64,
                input_tokens=10,
                output_tokens=10,
                total_tokens=20,
                event_count=1,
            )

    provider = _Provider()
    result = _assimilate_prepared_in_bounded_batches(
        provider,
        prepared=prepared,
        runtime_dir=tmp_path,
        heartbeat=None,
        _batch_size=batch_size,
    )

    expected = [list(candidate_ids[offset:offset + effective_size])
                for offset in range(0, len(candidate_ids), effective_size)]
    assert provider.batches == expected
    assert provider.prior_counts == list(range(0, len(candidate_ids), effective_size))
    assert prepared.manifest == original_manifest
    assert [point.candidate_id for point in result.decision.points] == list(
        candidate_ids
    )
    assert result.attempt_count == len(expected)
    assert result.total_tokens == 20 * len(expected)


def test_assimilation_hides_truth_retired_by_an_earlier_batch(tmp_path: Path) -> None:
    candidate_ids = ("candidate-refine", "candidate-overlap")
    prepared = SeparatedPreparedAssimilation(
        project_name="demo",
        project_root=str(tmp_path),
        candidate_ids=candidate_ids,
        eligible_candidate_ids=candidate_ids,
        automatic_points=(),
        answer_status_by_candidate={candidate_id: "ANSWERED" for candidate_id in candidate_ids},
        truth_by_handle={"T1": "truth-1"},
        manifest={
            "verified_candidates": [
                {
                    "candidate_id": "candidate-refine",
                    "statement": "candidate-one mechanism remains current.",
                },
                {
                    "candidate_id": "candidate-overlap",
                    "statement": "candidate-two overlaps the refined truth.",
                },
            ],
            "current_truth": [
                {
                    "handle": "T1",
                    "kind": "knowledge_entry",
                    "title": "Old truth",
                    "statement": "Old project mechanism.",
                    "topic_path": ["demo"],
                }
            ],
        },
    )

    class _Provider:
        name = "retired-handle-provider"

        def assimilate(self, manifest, *, runtime_dir, heartbeat=None):
            del runtime_dir, heartbeat
            candidate_id = manifest["verified_candidates"][0]["candidate_id"]
            if candidate_id == "candidate-refine":
                assert [item["handle"] for item in manifest["current_truth"]] == ["T1"]
                point = {
                    "candidate_id": candidate_id,
                    "disposition": "refine",
                    "matched_truth_handles": ["T1"],
                    "canonical_title": None,
                    "canonical_statement": None,
                    "topic_path": [],
                    "knowledge_items": [
                        {
                            "title": "Current mechanism",
                            "statement": "candidate-one mechanism remains current.",
                            "topic_path": ["demo"],
                            "claim_kind": "implementation_fact",
                        }
                    ],
                    "reason": "The current truth needs this verified wording correction.",
                }
            else:
                assert manifest["current_truth"] == []
                assert len(manifest["prior_batch_knowledge"]) == 1
                point = {
                    "candidate_id": candidate_id,
                    "disposition": "no_write",
                    "matched_truth_handles": [],
                    "canonical_title": None,
                    "canonical_statement": None,
                    "topic_path": [],
                    "knowledge_items": [],
                    "reason": "The earlier batch already retains the overlapping durable truth.",
                }
            return ProviderResult(
                decision=AssimilationDecision.model_validate({"points": [point]}),
                provider=self.name,
                model="deterministic-test",
                duration_seconds=0.01,
                input_sha256="a" * 64,
                response_sha256="b" * 64,
                input_tokens=10,
                output_tokens=10,
                total_tokens=20,
                event_count=1,
            )

    result = _assimilate_prepared_in_bounded_batches(
        _Provider(), prepared=prepared, runtime_dir=tmp_path, heartbeat=None
    )

    assert [point.disposition for point in result.decision.points] == [
        "refine",
        "no_write",
    ]


@pytest.mark.parametrize("disposition", ["refine", "replace"])
def test_assimilation_normalizes_identical_mutation_to_confirm(
    tmp_path: Path,
    disposition: str,
) -> None:
    prepared = SeparatedPreparedAssimilation(
        project_name="demo",
        project_root=str(tmp_path),
        candidate_ids=("candidate-1",),
        eligible_candidate_ids=("candidate-1",),
        automatic_points=(),
        answer_status_by_candidate={"candidate-1": "ANSWERED"},
        truth_by_handle={"T1": "truth-1"},
        manifest={
            "verified_candidates": [
                {
                    "candidate_id": "candidate-1",
                    "statement": "The current mechanism remains authoritative.",
                }
            ],
            "current_truth": [
                {
                    "handle": "T1",
                    "kind": "knowledge_entry",
                    "title": "Current mechanism",
                    "statement": "The current mechanism remains authoritative.",
                    "topic_path": ["demo"],
                }
            ]
        },
    )

    class _Provider:
        name = "identical-mutation-provider"

        def assimilate(self, manifest, *, runtime_dir, heartbeat=None):
            del manifest, runtime_dir, heartbeat
            return ProviderResult(
                decision=AssimilationDecision.model_validate(
                    {
                        "points": [
                            {
                                "candidate_id": "candidate-1",
                                "disposition": disposition,
                                "matched_truth_handles": ["T1"],
                                "knowledge_items": [
                                    {
                                        "title": "Current mechanism",
                                        "statement": (
                                            "The current mechanism remains authoritative."
                                        ),
                                        "topic_path": ["demo"],
                                        "claim_kind": "implementation_fact",
                                    }
                                ],
                                "reason": (
                                    "The verified point exactly matches the current knowledge."
                                ),
                            }
                        ]
                    }
                ),
                provider=self.name,
                model="deterministic-test",
                duration_seconds=0.01,
                input_sha256="a" * 64,
                response_sha256="b" * 64,
                input_tokens=10,
                output_tokens=10,
                total_tokens=20,
                event_count=1,
            )

    result = _assimilate_prepared_in_bounded_batches(
        _Provider(), prepared=prepared, runtime_dir=tmp_path, heartbeat=None
    )

    point = result.decision.points[0]
    assert point.disposition == "confirm"
    assert point.matched_truth_handles == ["T1"]
    assert point.knowledge_items == []
    plan = validate_separated_assimilation_decision(prepared, result.decision)
    assert plan["points"][0]["disposition"] == "confirm"
    assert plan["points"][0]["matched_truth_ids"] == ["truth-1"]


def test_assimilation_does_not_normalize_multi_item_replace(tmp_path: Path) -> None:
    prepared = SeparatedPreparedAssimilation(
        project_name="demo",
        project_root=str(tmp_path),
        candidate_ids=("candidate-1",),
        eligible_candidate_ids=("candidate-1",),
        automatic_points=(),
        answer_status_by_candidate={"candidate-1": "ANSWERED"},
        truth_by_handle={"T1": "truth-1"},
        manifest={
            "verified_candidates": [
                {
                    "candidate_id": "candidate-1",
                    "statement": (
                        "The current mechanism remains authoritative; "
                        "The independent mechanism has its own contract."
                    ),
                }
            ],
            "current_truth": [
                {
                    "handle": "T1",
                    "kind": "knowledge_entry",
                    "title": "Current mechanism",
                    "statement": "The current mechanism remains authoritative.",
                    "topic_path": ["demo"],
                }
            ]
        },
    )

    class _Provider:
        name = "split-replace-provider"

        def assimilate(self, manifest, *, runtime_dir, heartbeat=None):
            del manifest, runtime_dir, heartbeat
            return ProviderResult(
                decision=AssimilationDecision.model_validate(
                    {
                        "points": [
                            {
                                "candidate_id": "candidate-1",
                                "disposition": "replace",
                                "matched_truth_handles": ["T1"],
                                "knowledge_items": [
                                    {
                                        "title": "Current mechanism",
                                        "statement": (
                                            "The current mechanism remains authoritative."
                                        ),
                                        "topic_path": ["demo"],
                                        "claim_kind": "implementation_fact",
                                    },
                                    {
                                        "title": "Independent mechanism",
                                        "statement": (
                                            "The independent mechanism has its own contract."
                                        ),
                                        "topic_path": ["demo"],
                                        "claim_kind": "implementation_fact",
                                    },
                                ],
                                "reason": (
                                    "The current entry must split into independent knowledge."
                                ),
                            }
                        ]
                    }
                ),
                provider=self.name,
                model="deterministic-test",
                duration_seconds=0.01,
                input_sha256="a" * 64,
                response_sha256="b" * 64,
                input_tokens=10,
                output_tokens=10,
                total_tokens=20,
                event_count=1,
            )

    result = _assimilate_prepared_in_bounded_batches(
        _Provider(), prepared=prepared, runtime_dir=tmp_path, heartbeat=None
    )

    point = result.decision.points[0]
    assert point.disposition == "replace"
    assert len(point.knowledge_items) == 2


def test_assimilation_allows_multi_point_split_for_one_candidate(tmp_path: Path) -> None:
    prepared = SeparatedPreparedAssimilation(
        project_name="demo",
        project_root=str(tmp_path),
        candidate_ids=("candidate-1",),
        eligible_candidate_ids=("candidate-1",),
        automatic_points=(),
        answer_status_by_candidate={"candidate-1": "ANSWERED"},
        truth_by_handle={"T1": "truth-1", "T2": "truth-2"},
        manifest={
            "verified_candidates": [
                {
                    "candidate_id": "candidate-1",
                    "statement": (
                        "The current mechanism remains authoritative and "
                        "the independent mechanism has its own contract."
                    ),
                }
            ],
            "current_truth": [
                {
                    "handle": "T1",
                    "kind": "knowledge_entry",
                    "title": "Current mechanism",
                    "statement": "The current mechanism remains authoritative.",
                    "topic_path": ["demo"],
                },
                {
                    "handle": "T2",
                    "kind": "knowledge_entry",
                    "title": "Independent mechanism",
                    "statement": "The independent mechanism has its own contract.",
                    "topic_path": ["demo"],
                },
            ],
        },
    )

    class _Provider:
        name = "split-points-provider"

        def assimilate(self, manifest, *, runtime_dir, heartbeat=None):
            del manifest, runtime_dir, heartbeat
            return ProviderResult(
                decision=AssimilationDecision.model_validate(
                    {
                        "points": [
                            {
                                "candidate_id": "candidate-1",
                                "disposition": "refine",
                                "matched_truth_handles": ["T1"],
                                "knowledge_items": [
                                    {
                                        "title": "Current mechanism contract",
                                        "statement": "The current mechanism remains authoritative.",
                                        "topic_path": ["demo"],
                                        "claim_kind": "implementation_fact",
                                    }
                                ],
                                "reason": "The first item re-asserts the current mechanism.",
                            },
                            {
                                "candidate_id": "candidate-1",
                                "disposition": "replace",
                                "matched_truth_handles": ["T2"],
                                "knowledge_items": [
                                    {
                                        "title": "Independent mechanism contract",
                                        "statement": "The independent mechanism has its own contract.",
                                        "topic_path": ["demo"],
                                        "claim_kind": "procedure",
                                    }
                                ],
                                "reason": "The independent mechanism replaces legacy overlap guidance.",
                            },
                        ]
                    }
                ),
                provider=self.name,
                model="deterministic-test",
                duration_seconds=0.01,
                input_sha256="a" * 64,
                response_sha256="b" * 64,
                input_tokens=10,
                output_tokens=10,
                total_tokens=20,
                event_count=1,
            )

    result = _assimilate_prepared_in_bounded_batches(
        _Provider(), prepared=prepared, runtime_dir=tmp_path, heartbeat=None
    )

    assert len(result.decision.points) == 2
    assert [point.candidate_id for point in result.decision.points] == [
        "candidate-1",
        "candidate-1",
    ]
    assert [point.disposition for point in result.decision.points] == [
        "refine",
        "replace",
    ]
    plan = validate_separated_assimilation_decision(prepared, result.decision)
    assert len(plan["points"]) == 2
    assert [point["candidate_id"] for point in plan["points"]] == [
        "candidate-1",
        "candidate-1",
    ]
    assert plan["point_count"] == 2


def test_invalid_assimilation_point_defers_without_blocking_other_points(
    tmp_path: Path,
) -> None:
    candidate_ids = ("bad-point", "good-point")
    prepared = SeparatedPreparedAssimilation(
        project_name="demo",
        project_root=str(tmp_path),
        candidate_ids=candidate_ids,
        eligible_candidate_ids=candidate_ids,
        automatic_points=(),
        answer_status_by_candidate={candidate_id: "ANSWERED" for candidate_id in candidate_ids},
        truth_by_handle={},
        manifest={
            "verified_candidates": [
                {"candidate_id": candidate_id, "statement": candidate_id}
                for candidate_id in candidate_ids
            ]
        },
    )

    class _Provider:
        name = "point-isolation-provider"
        model = "extract-model"
        assimilation_model = "assimilation-model"

        def __init__(self):
            self.calls = 0

        def assimilate(self, manifest, *, runtime_dir, heartbeat=None):
            del runtime_dir, heartbeat
            self.calls += 1
            candidate_id = manifest["verified_candidates"][0]["candidate_id"]
            if candidate_id == "bad-point":
                raise ProviderError(
                    "Responses provider returned invalid assimilation JSON: bad point",
                    kind="unrecoverable",
                    failure_reason="decision_schema",
                )
            return ProviderResult(
                decision=AssimilationDecision.model_validate(
                    {
                        "points": [
                            {
                                "candidate_id": candidate_id,
                                "disposition": "no_write",
                                "matched_truth_handles": [],
                                "canonical_title": None,
                                "canonical_statement": None,
                                "topic_path": [],
                                "knowledge_items": [],
                                "reason": "This point does not need a durable truth write.",
                            }
                        ]
                    }
                ),
                provider=self.name,
                model=self.assimilation_model,
                duration_seconds=0.01,
                input_sha256="a" * 64,
                response_sha256="b" * 64,
                input_tokens=10,
                output_tokens=10,
                total_tokens=20,
                event_count=1,
            )

    provider = _Provider()
    result = _assimilate_prepared_in_bounded_batches(
        provider,
        prepared=prepared,
        runtime_dir=tmp_path,
        heartbeat=None,
    )

    assert [point.disposition for point in result.decision.points] == [
        "defer",
        "no_write",
    ]
    assert result.provider == "point-isolation-provider"
    assert result.schema_valid is False
    assert result.attempt_count == provider.calls == 7
    assert result.input_tokens is result.output_tokens is result.total_tokens is None


def test_transient_assimilation_failure_keeps_job_retryable(tmp_path: Path) -> None:
    prepared = SeparatedPreparedAssimilation(
        project_name="demo",
        project_root=str(tmp_path),
        candidate_ids=("candidate-1",),
        eligible_candidate_ids=("candidate-1",),
        automatic_points=(),
        answer_status_by_candidate={"candidate-1": "ANSWERED"},
        truth_by_handle={},
        manifest={
            "verified_candidates": [
                {"candidate_id": "candidate-1", "statement": "Current rule."}
            ]
        },
    )

    class _Provider:
        name = "transient-provider"

        def assimilate(self, manifest, *, runtime_dir, heartbeat=None):
            del manifest, runtime_dir, heartbeat
            raise ProviderError("provider unavailable", kind="transient")

    with pytest.raises(ProviderError, match="provider unavailable"):
        _assimilate_prepared_in_bounded_batches(
            _Provider(),
            prepared=prepared,
            runtime_dir=tmp_path,
            heartbeat=None,
        )


def test_assimilation_retries_invalid_runtime_truth_target(tmp_path: Path) -> None:
    attempts: list[dict] = []

    def reject_unknown_handle(decision: AssimilationDecision) -> None:
        if decision.points[0].matched_truth_handles:
            raise ValueError("unavailable truth handle")

    class _Provider:
        name = "target-retry-provider"

        def assimilate(self, manifest, *, runtime_dir, heartbeat=None):
            del runtime_dir
            attempts.append(manifest)
            if heartbeat is not None:
                heartbeat()
            point = {
                "candidate_id": "candidate-1",
                "disposition": "confirm" if len(attempts) == 1 else "no_write",
                "matched_truth_handles": ["missing-handle"] if len(attempts) == 1 else [],
                "canonical_title": None,
                "canonical_statement": None,
                "topic_path": [],
                "knowledge_items": [],
                "reason": "The candidate is already represented by current truth.",
            }
            return ProviderResult(
                decision=AssimilationDecision.model_validate({"points": [point]}),
                provider=self.name,
                model="deterministic-test",
                duration_seconds=0.01,
                input_sha256="a" * 64,
                response_sha256="b" * 64,
                input_tokens=10,
                output_tokens=10,
                total_tokens=20,
                event_count=1,
            )

    result = _assimilate_with_schema_retry(
        _Provider(),
        manifest={"verified_candidates": [{"candidate_id": "candidate-1"}]},
        runtime_dir=tmp_path,
        heartbeat=None,
        validate_decision=reject_unknown_handle,
    )

    assert result.decision.points[0].disposition == "no_write"
    assert len(attempts) == 2
    feedback = attempts[1]["assimilation_validation_feedback"]
    assert feedback["errors"] == ["unavailable truth handle"]
    assert "matched_truth_handles=[] for add" in feedback["instruction"]


def test_assimilation_retries_non_writing_canonical_payload(tmp_path: Path) -> None:
    attempts: list[dict] = []
    prepared = SeparatedPreparedAssimilation(
        project_name="demo",
        project_root="demo",
        candidate_ids=("candidate-1",),
        eligible_candidate_ids=("candidate-1",),
        automatic_points=(),
        answer_status_by_candidate={"candidate-1": "ANSWERED"},
        truth_by_handle={"truth-1": "current-knowledge-1"},
        manifest={},
    )

    class _Provider:
        name = "non-writing-retry-provider"

        def assimilate(self, manifest, *, runtime_dir, heartbeat=None):
            del runtime_dir
            attempts.append(manifest)
            if heartbeat is not None:
                heartbeat()
            invalid = len(attempts) == 1
            return ProviderResult(
                decision=AssimilationDecision.model_validate(
                    {
                        "points": [
                            {
                                "candidate_id": "candidate-1",
                                "disposition": "confirm",
                                "matched_truth_handles": ["truth-1"],
                                "canonical_title": "Duplicate current knowledge" if invalid else None,
                                "canonical_statement": (
                                    "This statement must not be written again." if invalid else None
                                ),
                                "topic_path": ["review"] if invalid else [],
                                "knowledge_items": [],
                                "reason": "The supplied current truth already represents this point.",
                            }
                        ]
                    }
                ),
                provider=self.name,
                model="deterministic-test",
                duration_seconds=0.01,
                input_sha256="a" * 64,
                response_sha256="b" * 64,
                input_tokens=10,
                output_tokens=10,
                total_tokens=20,
                event_count=1,
            )

    result = _assimilate_with_schema_retry(
        _Provider(),
        manifest=prepared.manifest,
        runtime_dir=tmp_path,
        heartbeat=None,
        validate_decision=lambda decision: validate_separated_assimilation_decision(
            prepared, decision
        ),
    )

    assert result.decision.points[0].disposition == "confirm"
    assert result.decision.points[0].canonical_title is None
    assert result.decision.points[0].topic_path == []
    assert len(attempts) == 2
    feedback = attempts[1]["assimilation_validation_feedback"]
    assert "non-writing" in feedback["errors"][0]
    assert "leave canonical_title" in feedback["instruction"]


@pytest.mark.parametrize("initial_path", [["candidate promotion"], ["稳定操作规则"], [], ["   "]])
def test_assimilation_allows_internal_label_words_and_retries_empty_module(tmp_path: Path, initial_path: list[str]) -> None:
    attempts: list[dict] = []

    def validate_module(decision: AssimilationDecision) -> None:
        validate_knowledge_module_path(decision.points[0].topic_path)

    class _Provider:
        name = "module-retry-provider"

        def assimilate(self, manifest, *, runtime_dir, heartbeat=None):
            del runtime_dir
            attempts.append(manifest)
            if heartbeat is not None:
                heartbeat()
            module_path = initial_path if len(attempts) == 1 else ["revision identity"]
            return ProviderResult(
                decision=AssimilationDecision.model_validate(
                    {
                        "points": [
                            {
                                "candidate_id": "candidate-1",
                                "disposition": "add",
                                "matched_truth_handles": [],
                                "canonical_title": "Content-hash revision identity",
                                "canonical_statement": (
                                    "A changed session must receive a content-hash revision."
                                ),
                                "topic_path": module_path,
                                "knowledge_items": [],
                                "reason": "The verified point is durable project knowledge.",
                            }
                        ]
                    }
                ),
                provider=self.name,
                model="deterministic-test",
                duration_seconds=0.01,
                input_sha256="a" * 64,
                response_sha256="b" * 64,
                input_tokens=10,
                output_tokens=10,
                total_tokens=20,
                event_count=1,
            )

    result = _assimilate_with_schema_retry(
        _Provider(),
        manifest={"verified_candidates": [{"candidate_id": "candidate-1"}]},
        runtime_dir=tmp_path,
        heartbeat=None,
        validate_decision=validate_module,
    )

    invalid_structure = not initial_path or not any(part.strip() for part in initial_path)
    assert result.decision.points[0].topic_path == (["revision identity"] if invalid_structure else initial_path)
    assert len(attempts) == (2 if invalid_structure else 1)
    if invalid_structure:
        assert "natural project module" in attempts[1][
            "assimilation_validation_feedback"
        ]["errors"][0]
    else:
        assert "assimilation_validation_feedback" not in attempts[0]


def test_assimilation_model_requires_a_target_for_refine() -> None:
    with pytest.raises(ValueError, match="refine requires at least one current truth handle"):
        AssimilationDecision.model_validate(
            {
                "points": [
                    {
                        "candidate_id": "candidate-1",
                        "disposition": "refine",
                        "matched_truth_handles": [],
                        "canonical_title": "Updated rule",
                        "canonical_statement": "Use the corrected current project rule.",
                        "topic_path": ["governance"],
                        "knowledge_items": [],
                        "reason": "The new fact would revise existing current truth.",
                    }
                ]
            }
        )


def test_bounded_assimilation_resolves_points_that_reuse_a_mutating_truth_target(
    tmp_path: Path,
) -> None:
    """A bounded collision receives one joint semantic decision, never defer."""

    candidate_ids = ("candidate-confirm", "candidate-refine")
    prepared = SeparatedPreparedAssimilation(
        project_name="demo",
        project_root=str(tmp_path),
        candidate_ids=candidate_ids,
        eligible_candidate_ids=candidate_ids,
        automatic_points=(),
        answer_status_by_candidate={candidate_id: "ANSWERED" for candidate_id in candidate_ids},
        truth_by_handle={"T1": "truth-1"},
        manifest={
            "contract_version": "separated-knowledge-assimilation-v1",
            "project_name": "demo",
            "current_modules": ["governance"],
            "verified_candidates": [
                {
                    "candidate_id": "candidate-confirm",
                    "statement": "Historical data changes require explicit operator authorization.",
                    "required_terms": [],
                },
                {
                    "candidate_id": "candidate-refine",
                    "statement": "Historical data may be changed only with explicit operator authorization.",
                    "required_terms": [],
                },
            ],
            "current_truth": [
                {
                    "handle": "T1",
                    "kind": "knowledge_entry",
                    "title": "Historical data protection",
                    "statement": "Historical data changes require operator authorization.",
                    "topic_path": ["governance"],
                }
            ],
        },
    )

    class _Provider:
        name = "truth-target-resolution-provider"

        def __init__(self) -> None:
            self.batches: list[list[str]] = []
            self.resolution_manifest: dict | None = None

        def assimilate(self, manifest, *, runtime_dir, heartbeat=None):
            del runtime_dir
            batch = [item["candidate_id"] for item in manifest["verified_candidates"]]
            self.batches.append(batch)
            if heartbeat is not None:
                heartbeat()
            if manifest.get("truth_target_resolution"):
                self.resolution_manifest = manifest
                points = [
                    {
                        "candidate_id": "candidate-confirm",
                        "disposition": "no_write",
                        "matched_truth_handles": [],
                        "canonical_title": None,
                        "canonical_statement": None,
                        "topic_path": [],
                        "knowledge_items": [],
                        "reason": "The joint comparison retains the more precise verified refinement.",
                    },
                    {
                        "candidate_id": "candidate-refine",
                        "disposition": "refine",
                        "matched_truth_handles": ["T1"],
                        "canonical_title": "Historical data authorization",
                        "canonical_statement": "Historical data may be changed only with explicit operator authorization.",
                        "topic_path": ["governance"],
                        "knowledge_items": [],
                        "reason": "The joint comparison supports this precise current-knowledge correction.",
                    },
                ]
            elif batch == ["candidate-confirm"]:
                points = [
                    {
                        "candidate_id": "candidate-confirm",
                        "disposition": "confirm",
                        "matched_truth_handles": ["T1"],
                        "canonical_title": None,
                        "canonical_statement": None,
                        "topic_path": [],
                        "knowledge_items": [],
                        "reason": "The point confirms the current knowledge.",
                    }
                ]
            else:
                points = [
                    {
                        "candidate_id": "candidate-refine",
                        "disposition": "refine",
                        "matched_truth_handles": ["T1"],
                        "canonical_title": "Historical data authorization",
                        "canonical_statement": "Historical data may be changed only with explicit operator authorization.",
                        "topic_path": ["governance"],
                        "knowledge_items": [],
                        "reason": "The point proposes a more precise current-knowledge correction.",
                    }
                ]
            return ProviderResult(
                decision=AssimilationDecision.model_validate({"points": points}),
                provider=self.name,
                model="deterministic-test",
                duration_seconds=0.01,
                input_sha256="a" * 64,
                response_sha256="b" * 64,
                input_tokens=10,
                output_tokens=10,
                total_tokens=20,
                event_count=1,
            )

    provider = _Provider()
    result = _assimilate_prepared_in_bounded_batches(
        provider,
        prepared=prepared,
        runtime_dir=tmp_path,
        heartbeat=None,
        _batch_size=1,
    )

    assert provider.batches == [
        ["candidate-confirm"],
        ["candidate-refine"],
        ["candidate-confirm", "candidate-refine"],
    ]
    assert provider.resolution_manifest is not None
    assert provider.resolution_manifest["truth_target_resolution"]["truth_handles"] == ["T1"]
    assert [point.disposition for point in result.decision.points] == [
        "no_write",
        "refine",
    ]
    assert result.attempt_count == 3


def test_assimilation_model_drops_redundant_legacy_canonical_fields() -> None:
    decision = AssimilationDecision.model_validate(
        {
            "points": [
                {
                    "candidate_id": "candidate-1",
                    "disposition": "add",
                    "matched_truth_handles": [],
                    "canonical_title": "Legacy title",
                    "canonical_statement": "Legacy statement.",
                    "topic_path": ["legacy-module"],
                    "knowledge_items": [
                        {
                            "title": "Current module",
                            "statement": "Use one canonical module path per knowledge item.",
                            "topic_path": ["current-module"],
                            "claim_kind": "procedure",
                        }
                    ],
                    "reason": "The verified point is durable project knowledge.",
                }
            ]
        }
    )

    assert decision.points[0].canonical_title is None
    assert decision.points[0].canonical_statement is None
    assert decision.points[0].topic_path == []
    assert decision.points[0].knowledge_items[0].topic_path == ["current-module"]


def test_missing_legacy_confidence_uses_neutral_non_truth_default() -> None:
    candidate = DistillCandidate.model_validate(
        {
            "kind": "memory",
            "category": "decision",
            "content": "The project retains this verified decision.",
            "evidence_basis": "user_statement",
            "verification_outcome": "verified",
            "verification_refs": [],
            "verification_reason_codes": [],
        }
    )

    assert _required_confidence(candidate) == 0.5


def test_assimilation_atomic_validation_allows_checklists_commas_and_clauses() -> None:
    decision = AssimilationDecision.model_validate(
        {
            "points": [
                {
                    "candidate_id": "broad-point",
                    "disposition": "add",
                    "matched_truth_handles": [],
                    "canonical_title": None,
                    "canonical_statement": None,
                    "topic_path": [],
                    "knowledge_items": [
                        {
                            "title": "Whole pipeline",
                            "statement": (
                                "Capture source data、preserve immutable evidence、"
                                "normalize candidates、validate protocol、publish atomically."
                            ),
                            "topic_path": ["ingestion"],
                            "claim_kind": "design_requirement",
                        }
                    ],
                    "reason": "The candidate needs an atomic output.",
                }
            ]
        }
    )
    prepared = SeparatedPreparedAssimilation(
        project_name="demo",
        project_root="demo",
        candidate_ids=("broad-point",),
        eligible_candidate_ids=("broad-point",),
        automatic_points=(),
        answer_status_by_candidate={"broad-point": "ANSWERED"},
        truth_by_handle={},
        manifest={},
    )
    plan = validate_separated_assimilation_decision(prepared, decision)
    assert plan["points"][0]["knowledge_items"][0]["statement"] == decision.points[0].knowledge_items[0].statement

    relational = AssimilationDecision.model_validate(
        {
            "points": [
                {
                    "candidate_id": "relational-title-point",
                    "disposition": "add",
                    "matched_truth_handles": [],
                    "canonical_title": "Structure validation and business admission",
                    "canonical_statement": "Keep structure validation separate from business admission.",
                    "topic_path": ["ingestion"],
                    "knowledge_items": [],
                    "reason": "The relationship is one independently searchable principle.",
                }
            ]
        }
    )
    assert relational.points[0].canonical_title == "Structure validation and business admission"

    comma_title = AssimilationDecision.model_validate(
        {
            "points": [
                {
                    "candidate_id": "combined-title-point",
                    "disposition": "add",
                    "matched_truth_handles": [],
                    "canonical_title": "Capture, normalization, and publication",
                    "canonical_statement": "Validate the final API output.",
                    "topic_path": ["ingestion"],
                    "knowledge_items": [],
                    "reason": "The candidate needs one independently searchable fact.",
                }
            ]
        }
    )
    assert comma_title.points[0].canonical_title == "Capture, normalization, and publication"

    combined_clauses = AssimilationDecision.model_validate(
        {
            "points": [
                {
                    "candidate_id": "combined-obligation-point",
                    "disposition": "add",
                    "matched_truth_handles": [],
                    "canonical_title": "Publication and output validation",
                    "canonical_statement": (
                        "Must publish related records in one transaction; "
                        "must validate the final public API output."
                    ),
                    "topic_path": ["publication"],
                    "knowledge_items": [],
                    "reason": "The Agent determines the useful canonical grouping.",
                }
            ]
        }
    )
    assert combined_clauses.points[0].canonical_statement == (
        "Must publish related records in one transaction; must validate the final public API output."
    )


def test_distill_candidate_allows_broad_discovery_for_later_atomic_split() -> None:
    candidate = DistillCandidate.model_validate(
        {
            "kind": "memory",
            "category": "architecture",
            "content": (
                "Capture the source、preserve immutable evidence、normalize candidates、"
                "validate the protocol、publish transactionally."
            ),
            "evidence_basis": "user_statement",
            "verification_outcome": "verified",
            "verification_refs": [],
            "verification_reason_codes": [],
        }
    )

    assert candidate.content is not None
    assert "publish transactionally" in candidate.content


def test_canonical_knowledge_allows_one_obligation_with_required_field_list() -> None:
    decision = AssimilationDecision.model_validate(
        {
            "points": [
                {
                    "candidate_id": "final-review-fields",
                    "disposition": "add",
                    "matched_truth_handles": [],
                    "canonical_title": "Final review completeness",
                    "canonical_statement": (
                        "The final review must record the user request、actual result、"
                        "last-turn status、contradictions、unfinished work、evidence "
                        "status and promotion eligibility."
                    ),
                    "topic_path": ["session review"],
                    "knowledge_items": [],
                    "reason": "The listed fields form one completeness obligation.",
                }
            ]
        }
    )

    assert decision.points[0].canonical_statement is not None


def test_per_point_verifier_blocks_unsupported_and_session_only_candidates(
    tmp_path: Path,
) -> None:
    candidates = [
        DistillCandidate.model_validate(
            {
                "kind": "memory",
                "category": "status",
                "content": "The implementation is complete.",
                "confidence": 0.9,
                "evidence_basis": "user_statement",
                "verification_outcome": "verified",
                "verification_refs": [],
                "verification_reason_codes": [],
            }
        ),
        DistillCandidate.model_validate(
            {
                "kind": "memory",
                "category": "request",
                "content": "Show the current result now.",
                "confidence": 0.9,
                "evidence_basis": "user_statement",
                "verification_outcome": "verified",
                "verification_refs": [],
                "verification_reason_codes": [],
            }
        ),
    ]
    validated = [
        (candidate, {"kind": "memory", "content": candidate.content})
        for candidate in candidates
    ]

    class _Verifier:
        name = "semantic-verifier-test"

        def verify(self, manifest, *, runtime_dir, heartbeat=None):
            del manifest, runtime_dir, heartbeat
            return ProviderResult(
                decision=CandidateVerificationDecision.model_validate(
                    {
                        "points": [
                            {
                                "candidate_index": 0,
                                "semantic_support": "partial",
                                "future_scope": "unclear", "source_use": "task_context",
                                "scope_segments": [{"text": "The implementation is complete.",
                                    "source_use": "task_context", "future_scope": "session_only", "standalone": False,
                                    "content_role": "temporary_context", "source_support": "unclear"}],
                                "reason": "The source does not prove completion.",
                            },
                            {
                                "candidate_index": 1,
                                "semantic_support": "supported",
                                "future_scope": "session_only", "source_use": "task_context",
                                "scope_segments": [{"text": "Show the current result now.",
                                    "source_use": "task_context", "future_scope": "session_only", "standalone": False,
                                    "content_role": "temporary_context", "source_support": "supported"}],
                                "reason": "This is only a one-off display request.",
                            },
                        ]
                    }
                ),
                provider=self.name,
                model="test",
                duration_seconds=0.01,
                input_sha256="a" * 64,
                response_sha256="b" * 64,
                input_tokens=10,
                output_tokens=10,
                total_tokens=20,
                event_count=1,
            )

    _result, verified = _verify_candidates(
        _Verifier(),
        manifest={"candidates": []},
        validated_candidates=validated,
        runtime_dir=tmp_path,
        heartbeat=None,
    )

    assert verified[0][1]["verification_outcome"] == "unverified"
    assert "semantic_support_incomplete" in verified[0][1][
        "verification_reason_codes"
    ]
    assert verified[1][1]["verification_outcome"] == "not_applicable"
    assert "session_only_not_durable" in verified[1][1][
        "verification_reason_codes"
    ]


def test_rule_verification_statement_does_not_add_a_second_condition_prefix() -> None:
    statement = _candidate_statement_from_arguments(
        {
            "kind": "rule",
            "trigger": "Whenever creating a release verification record.",
            "pattern": "Every record must include a unique run identifier.",
        }
    )

    assert statement == (
        "Whenever creating a release verification record: "
        "Every record must include a unique run identifier."
    )


def test_per_point_verifier_blocks_unfinished_task_envelope_even_if_model_marks_durable(
    tmp_path: Path,
) -> None:
    candidate = DistillCandidate.model_validate(
        {
            "kind": "memory",
            "category": "task",
            "content": "Before a benchmark, verify every read target exists.",
            "confidence": 0.8,
            "evidence_basis": "user_statement",
            "verification_outcome": "verified",
            "verification_refs": [],
            "verification_reason_codes": [],
        }
    )
    validated = [(candidate, {"kind": "memory", "content": candidate.content})]
    manifest = {
        "candidates": [
            {
                "candidate_index": 0,
                "sources": [
                    {
                        "kind": "user_statement",
                        "content": (
                            "User: Goal: inspect a benchmark. Working directory: demo. "
                            "Read: runtime.py. Write: none. Acceptance: report the path. "
                            "Preflight: verify the target exists. Hard boundary: no edits."
                        ),
                    }
                ],
            }
        ]
    }

    class _OvereagerVerifier:
        name = "semantic-verifier-test"

        def verify(self, manifest, *, runtime_dir, heartbeat=None):
            del manifest, runtime_dir, heartbeat
            return ProviderResult(
                decision=CandidateVerificationDecision.model_validate(
                    {
                        "points": [
                            {
                                "candidate_index": 0,
                                "semantic_support": "supported",
                                "future_scope": "durable", "source_use": "reusable_knowledge",
                                "scope_segments": [{"text": "Before a benchmark, verify every read target exists.",
                                    "source_use": "reusable_knowledge", "future_scope": "durable", "standalone": True,
                                    "content_role": "claim", "source_support": "supported"}],
                                "reason": "Incorrectly treats task instructions as a rule.",
                            }
                        ]
                    }
                ),
                provider=self.name,
                model="test",
                duration_seconds=0.01,
                input_sha256="a" * 64,
                response_sha256="b" * 64,
                input_tokens=10,
                output_tokens=10,
                total_tokens=20,
                event_count=1,
            )

    _result, verified = _verify_candidates(
        _OvereagerVerifier(),
        manifest=manifest,
        validated_candidates=validated,
        runtime_dir=tmp_path,
        heartbeat=None,
    )

    assert verified[0][1]["verification_outcome"] == "not_applicable"
    assert "session_only_not_durable" in verified[0][1]["verification_reason_codes"]
    assert "unfinished_task_envelope" in verified[0][1]["verification_reason_codes"]


@pytest.mark.parametrize(
    "statement",
    [
        "The current package version is 2.4.6.",
        "这个工具的版本为 3.5.7。",
    ],
)
def test_per_point_verifier_requires_repository_evidence_for_current_version_claim(
    tmp_path: Path,
    statement: str,
) -> None:
    candidate = DistillCandidate.model_validate(
        {
            "kind": "memory",
            "category": "status",
            "content": statement,
            "confidence": 0.9,
            "evidence_basis": "user_statement",
            "verification_outcome": "verified",
            "verification_refs": [],
            "verification_reason_codes": [],
        }
    )
    manifest = {
        "candidates": [
            {
                "candidate_index": 0, "statement": statement,
                "sources": [{"kind": "user_statement", "content": statement}],
            }
        ]
    }

    class _Verifier:
        name = "semantic-verifier-test"
        verify = _verify_all_candidates

    _result, verified = _verify_candidates(
        _Verifier(),
        manifest=manifest,
        validated_candidates=[(candidate, {"kind": "memory", "content": statement})],
        runtime_dir=tmp_path,
        heartbeat=None,
    )

    assert verified[0][1]["verification_outcome"] == "not_applicable"
    assert verified[0][1]["verification_reason_codes"] == [
        "source_use_reusable_knowledge", "future_scope_durable", "autonomous_final_scope_required", "source_scope_durable",
        "session_only_not_durable",
        "current_version_requires_repository_evidence",
    ]


def test_per_point_verifier_accepts_current_version_with_repository_evidence(
    tmp_path: Path,
) -> None:
    statement = "The current version is 4.6.8."
    candidate = DistillCandidate.model_validate(
        {
            "kind": "memory",
            "category": "status",
            "content": statement,
            "confidence": 0.9,
            "evidence_basis": "repository",
            "verification_outcome": "unverified",
            "verification_refs": [],
            "verification_reason_codes": [],
        }
    )
    manifest = {
        "candidates": [
            {
                "candidate_index": 0, "statement": statement,
                "sources": [
                    {
                        "kind": "repository",
                        "locator": "pyproject.toml",
                        "content": "version = '4.6.8'",
                        "current_content_sha256": "c" * 64,
                    }
                ],
            }
        ]
    }

    class _Verifier:
        name = "semantic-verifier-test"
        verify = _verify_all_candidates

    _result, verified = _verify_candidates(
        _Verifier(),
        manifest=manifest,
        validated_candidates=[(candidate, {"kind": "memory", "content": statement})],
        runtime_dir=tmp_path,
        heartbeat=None,
    )

    assert verified[0][1]["verification_outcome"] == "verified"
    assert "current_version_requires_repository_evidence" not in verified[0][1][
        "verification_reason_codes"
    ]


def test_semantic_reverification_rebinds_repository_ref_to_current_digest(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    source = project / "runtime.py"
    source.write_text("REVISION_ID = 'content-hash'\n", encoding="utf-8")
    locator = "runtime.py"
    candidate = DistillCandidate.model_validate(
        {
            "kind": "memory",
            "category": "architecture",
            "content": "Revision identity uses a content hash.",
            "confidence": 0.95,
            "evidence_basis": "repository",
            "verification_outcome": "unverified",
            "verification_refs": [
                {
                    "kind": "repository",
                    "locator": locator,
                    "content_sha256": "a" * 64,
                }
            ],
            "verification_reason_codes": [],
        }
    )
    arguments = {
        "kind": "memory",
        "content": candidate.content,
        "evidence_basis": "repository",
        "verification_outcome": "unverified",
        "verification_refs": [
            ref.model_dump(mode="json", exclude_none=True)
            for ref in candidate.verification_refs
        ],
        "verification_reason_codes": [],
    }
    manifest = _build_candidate_verification_manifest(
        packet={"project_name": "demo", "semantic_decision_exchanges": []},
        validated_candidates=[(candidate, arguments)],
        project_root=project,
    )

    class _Verifier:
        name = "semantic-verifier-test"

        def verify(self, manifest, *, runtime_dir, heartbeat=None):
            del runtime_dir, heartbeat
            assert manifest["candidates"][0]["sources"][0]["content"]
            return ProviderResult(
                decision=CandidateVerificationDecision.model_validate(
                    {
                        "points": [
                            {
                                "candidate_index": 0,
                                "semantic_support": "supported",
                                "future_scope": "durable", "source_use": "reusable_knowledge",
                                "scope_segments": [{"text": "Revision identity uses a content hash.",
                                    "source_use": "reusable_knowledge", "future_scope": "durable", "standalone": True,
                                    "content_role": "claim", "source_support": "supported"}],
                                "reason": "The current file still supports the claim.",
                            }
                        ]
                    }
                ),
                provider=self.name,
                model="test",
                duration_seconds=0.01,
                input_sha256="a" * 64,
                response_sha256="b" * 64,
                input_tokens=10,
                output_tokens=10,
                total_tokens=20,
                event_count=1,
            )

    _result, verified = _verify_candidates(
        _Verifier(),
        manifest=manifest,
        validated_candidates=[(candidate, arguments)],
        runtime_dir=tmp_path,
        heartbeat=None,
    )

    current_digest = hashlib.sha256(source.read_bytes()).hexdigest()
    assert verified[0][1]["verification_outcome"] == "verified"
    assert verified[0][1]["verification_refs"][0]["content_sha256"] == current_digest
    assert "repository_ref_rebound_to_current" in verified[0][1][
        "verification_reason_codes"
    ]


class _DeterministicProvider:
    name = "codex_cli"
    verify = _verify_all_candidates

    def decide(self, manifest, *, runtime_dir, heartbeat=None):
        assert manifest["coverage"] == "complete_indexed_semantic_projection"
        assert (
            manifest["semantic_projection"]["chunks"]
            or manifest["semantic_decision_exchanges"]
        )
        refs = manifest["zero_candidate_exchange_refs"]
        assert refs
        if heartbeat is not None:
            heartbeat()
        exchange = refs[0]
        decision = AutonomousDecision.model_validate(
            {
                "semantic_review": {
                    "session_summary": "The user established a durable SQLite storage preference for this project.",
                    "final_user_request": "Always use SQLite for local indexes in this project.",
                    "final_outcome": "The assistant acknowledged the project-level storage preference.",
                    "last_turn_status": "answered",
                    "contradictions": [],
                    "unfinished_work": [],
                    "evidence_status": "answered",
                    "promotion_decision": "promote",
                    "zero_candidate_challenge": None,
                },
                "candidates": [
                    {
                        "kind": "memory",
                        "category": "decision",
                        "content": "The project uses SQLite for local derived indexes.",
                        "confidence": 0.95,
                        "tags": ["sqlite", "storage"],
                        "evidence_basis": "user_statement",
                        "verification_outcome": "verified",
                        "verification_refs": [
                            {
                                "kind": "user_statement",
                                "exchange_index": exchange["exchange_index"],
                                "role": "user",
                                "content_sha256": exchange["content_sha256"],
                            }
                        ],
                        "verification_reason_codes": [],
                    }
                ],
            }
        )
        return ProviderResult(
            decision=decision,
            provider=self.name,
            model="deterministic-test",
            duration_seconds=0.01,
            input_sha256="a" * 64,
            response_sha256="b" * 64,
            input_tokens=800,
            output_tokens=200,
            total_tokens=1000,
            event_count=3,
            host_client="codex",
        )

    def assimilate(self, manifest, *, runtime_dir, heartbeat=None):
        del runtime_dir
        if heartbeat is not None:
            heartbeat()
        points = [
            {
                "candidate_id": item["candidate_id"],
                "disposition": "add",
                "matched_truth_handles": [],
                "canonical_title": "Local index storage",
                "canonical_statement": item["statement"],
                "topic_path": ["storage"],
                "reason": "New durable project decision.",
            }
            for item in manifest["verified_candidates"]
        ]
        return ProviderResult(
            decision=AssimilationDecision.model_validate({"points": points}),
            provider=self.name,
            model="deterministic-test",
            duration_seconds=0.01,
            input_sha256="c" * 64,
            response_sha256="d" * 64,
            input_tokens=100,
            output_tokens=50,
            total_tokens=150,
            event_count=1,
            host_client="codex",
        )


class _BlockedVerificationProvider(_DeterministicProvider):
    def __init__(self, *, semantic_support: str, future_scope: str) -> None:
        self.semantic_support = semantic_support
        self.future_scope = future_scope

    def verify(self, manifest, *, runtime_dir, heartbeat=None):
        del runtime_dir
        if heartbeat is not None:
            heartbeat()
        return ProviderResult(
            decision=CandidateVerificationDecision.model_validate(
                {
                    "points": [
                        {
                            "candidate_index": item["candidate_index"],
                            "semantic_support": self.semantic_support,
                            "future_scope": self.future_scope,
                            "source_use": "task_context" if self.future_scope == "session_only" else "unclear",
                            "scope_segments": [{"text": item.get("scope_text", item["statement"]),
                                "source_use": "task_context" if self.future_scope == "session_only" else "unclear",
                                "future_scope": self.future_scope, "standalone": False,
                                "content_role": "temporary_context" if self.future_scope == "session_only" else "claim",
                                "source_support": "supported" if self.semantic_support == "supported" else "contradicted" if self.semantic_support == "contradicted" else "unclear"}],
                            "reason": "The extracted claim must not reach current knowledge.",
                        }
                        for item in manifest["candidates"]
                    ]
                }
            ),
            provider=self.name,
            model="deterministic-test",
            duration_seconds=0.01,
            input_sha256="e" * 64,
            response_sha256="f" * 64,
            input_tokens=20,
            output_tokens=10,
            total_tokens=30,
            event_count=1,
        )

    def assimilate(self, manifest, *, runtime_dir, heartbeat=None):
        del manifest, runtime_dir, heartbeat
        raise AssertionError("blocked verification points must not reach assimilation")


class _TransientProvider:
    name = "transient-test"

    def decide(self, manifest, *, runtime_dir, heartbeat=None):
        del manifest, runtime_dir, heartbeat
        raise ProviderError("timed out", kind="transient")


def test_autonomous_worker_adds_missing_exact_signal_labels_to_real_rationale() -> None:
    decision = AutonomousDecision.model_validate(
        {
            "semantic_review": {
                "session_summary": "The session only contained transient execution detail.",
                "final_user_request": "Run the requested maintenance workflow.",
                "final_outcome": "The workflow detail was useful only in this session.",
                "last_turn_status": "answered",
                "contradictions": [],
                "unfinished_work": [],
                "evidence_status": "not_applicable",
                "promotion_decision": "no_promotion",
                "zero_candidate_challenge": {
                    "version": "v1",
                    "source_revision": "sha256:" + "a" * 64,
                    "evidence_fidelity": "complete",
                    "future_utility": "session_only",
                    "checks": {
                        "user_correction": "absent",
                        "explicit_decision": "absent",
                        "successful_solution": "absent",
                        "repeated_failure": "absent",
                        "rule_or_preference": "not_durable",
                        "reusable_workflow_or_fact": "not_durable",
                        "version_or_migration": "absent",
                        "unfinished_handoff": "absent",
                    },
                    "inspected_exchange_refs": [
                        {"exchange_index": 1, "content_sha256": "b" * 64}
                    ],
                    "conclusion": "no_durable_candidate",
                    "rationale": (
                        "The detected details describe only this run and do not "
                        "establish a stable preference or reusable verified result."
                    ),
                },
            },
            "candidates": [],
        }
    )
    normalized = _normalize_zero_candidate_signal_labels(
        decision,
        packet={
            "zero_candidate_challenge_template": {
                "checks": {
                    "rule_or_preference": "candidate_required",
                    "reusable_workflow_or_fact": "candidate_required",
                }
            }
        },
    )

    rationale = normalized.semantic_review.zero_candidate_challenge.rationale
    assert "rule_or_preference" in rationale
    assert "reusable_workflow_or_fact" in rationale
    assert rationale.startswith("The detected details describe only this run")


def test_autonomous_worker_retries_inconsistent_zero_candidate_decision(
    tmp_path: Path,
) -> None:
    source_revision = "sha256:" + "a" * 64
    exchange_ref = {"exchange_index": 1, "content_sha256": "b" * 64}

    def decision(*, corrected: bool) -> AutonomousDecision:
        return AutonomousDecision.model_validate(
            {
                "semantic_review": {
                    "session_summary": "The session described a potentially reusable workflow.",
                    "final_user_request": "Review the workflow for durable utility.",
                    "final_outcome": "The workflow was reviewed.",
                    "last_turn_status": "answered",
                    "contradictions": [],
                    "unfinished_work": [],
                    "evidence_status": "not_applicable",
                    "promotion_decision": "no_promotion",
                    "zero_candidate_challenge": {
                        "version": "v1",
                        "source_revision": source_revision,
                        "evidence_fidelity": "complete",
                        "future_utility": "session_only" if corrected else "durable",
                        "checks": {
                            "user_correction": "absent",
                            "explicit_decision": "absent",
                            "successful_solution": "absent",
                            "repeated_failure": "absent",
                            "rule_or_preference": "not_durable"
                            if corrected
                            else "absent",
                            "reusable_workflow_or_fact": "not_durable"
                            if corrected
                            else "absent",
                            "version_or_migration": "absent",
                            "unfinished_handoff": "absent",
                        },
                        "inspected_exchange_refs": [exchange_ref],
                        "conclusion": "no_durable_candidate",
                        "rationale": (
                            "rule_or_preference and reusable_workflow_or_fact are "
                            "specific to this completed run and not stable project truth."
                            if corrected
                            else "The workflow appears durable but no candidate was returned."
                        ),
                    },
                },
                "candidates": [],
            }
        )

    class RetryProvider:
        name = "zero-retry-test"

        def __init__(self) -> None:
            self.manifests: list[dict] = []

        def decide(self, manifest, *, runtime_dir, heartbeat=None):
            del runtime_dir, heartbeat
            self.manifests.append(manifest)
            chosen = decision(corrected=len(self.manifests) == 2)
            return ProviderResult(
                decision=chosen,
                provider=self.name,
                model="test",
                duration_seconds=0.1,
                input_sha256=str(len(self.manifests)) * 64,
                response_sha256="f" * 64,
                input_tokens=100,
                output_tokens=20,
                total_tokens=120,
                event_count=1,
            )

    provider = RetryProvider()
    job = SessionDistillJob(
        id="job-zero",
        idempotency_key="key-zero",
        project_name="demo",
        project_root="F:/demo",
        client="codex",
        session_id="session-zero",
        source_id="source-zero",
        source_revision=source_revision,
        status="reviewing",
        phase="review",
        expected_chunk_count=1,
        completed_chunk_count=1,
    )
    result, final, validated, warnings = _decide_with_candidate_retry(
        provider,
        manifest={"contract_version": "test"},
        packet={
            "zero_candidate_challenge_template": {
                "checks": {
                    "rule_or_preference": "candidate_required",
                    "reusable_workflow_or_fact": "candidate_required",
                }
            }
        },
        job=job,
        runtime_dir=tmp_path,
        heartbeat=None,
    )

    assert len(provider.manifests) == 2
    feedback = provider.manifests[1]["candidate_validation_feedback"]
    assert "schema inconsistent" in " ".join(feedback["errors"])
    assert "cannot be marked absent" in " ".join(feedback["errors"])
    assert (
        final.semantic_review.zero_candidate_challenge.future_utility == "session_only"
    )
    assert validated == []
    assert warnings == []
    assert result.attempt_count == 2


def test_zero_candidate_validation_rejects_a_still_required_signal() -> None:
    source_revision = "sha256:" + "a" * 64
    decision = AutonomousDecision.model_validate(
        {
            "semantic_review": {
                "session_summary": "The session contains a durable project decision.",
                "final_user_request": "Remember the project decision.",
                "final_outcome": "No candidate was returned for the decision.",
                "last_turn_status": "answered",
                "contradictions": [],
                "unfinished_work": [],
                "evidence_status": "not_applicable",
                "promotion_decision": "no_promotion",
                "zero_candidate_challenge": {
                    "version": "v1",
                    "source_revision": source_revision,
                    "evidence_fidelity": "complete",
                    "future_utility": "durable",
                    "checks": {
                        "user_correction": "absent",
                        "explicit_decision": "candidate_required",
                        "successful_solution": "absent",
                        "repeated_failure": "absent",
                        "rule_or_preference": "absent",
                        "reusable_workflow_or_fact": "absent",
                        "version_or_migration": "absent",
                        "unfinished_handoff": "absent",
                    },
                    "inspected_exchange_refs": [
                        {"exchange_index": 1, "content_sha256": "b" * 64}
                    ],
                    "conclusion": "candidate_required",
                    "rationale": "The runtime detected a durable decision that still needs a candidate.",
                },
            },
            "candidates": [],
        }
    )
    job = SessionDistillJob(
        id="job-required",
        idempotency_key="key-required",
        project_name="demo",
        project_root="F:/demo",
        client="codex",
        session_id="session-required",
        source_id="source-required",
        source_revision=source_revision,
        status="reviewing",
        phase="review",
        expected_chunk_count=1,
        completed_chunk_count=1,
    )

    errors = _zero_candidate_validation_errors(
        decision,
        packet={
            "zero_candidate_exchange_refs": [
                {"exchange_index": 1, "content_sha256": "b" * 64}
            ],
            "zero_candidate_challenge_template": {
                "checks": {"explicit_decision": "candidate_required"}
            },
        },
        job=job,
    )

    assert "still require a candidate" in " ".join(errors)


def test_autonomous_worker_retries_unjustified_zero_candidate_downgrade(
    tmp_path: Path,
) -> None:
    source_revision = "sha256:" + "c" * 64
    exchange_ref = {"exchange_index": 1, "content_sha256": "d" * 64}

    def decision(*, corrected: bool) -> AutonomousDecision:
        rationale = (
            "rule_or_preference is a one-time request for this smoke check, not a "
            "stable project rule."
            if corrected
                else "rule_or_preference oneoff"
        )
        return AutonomousDecision.model_validate(
            {
                "semantic_review": {
                    "session_summary": "The session only asked for a one-time smoke response.",
                    "final_user_request": "Reply with one fixed sentence.",
                    "final_outcome": "The requested smoke response was returned.",
                    "last_turn_status": "answered",
                    "contradictions": [],
                    "unfinished_work": [],
                    "evidence_status": "not_applicable",
                    "promotion_decision": "no_promotion",
                    "zero_candidate_challenge": {
                        "version": "v1",
                        "source_revision": source_revision,
                        "evidence_fidelity": "complete",
                        "future_utility": "session_only",
                        "checks": {
                            "user_correction": "absent",
                            "explicit_decision": "absent",
                            "successful_solution": "absent",
                            "repeated_failure": "absent",
                            "rule_or_preference": "not_durable",
                            "reusable_workflow_or_fact": "absent",
                            "version_or_migration": "absent",
                            "unfinished_handoff": "absent",
                        },
                        "inspected_exchange_refs": [exchange_ref],
                        "conclusion": "no_durable_candidate",
                        "rationale": rationale,
                    },
                },
                "candidates": [],
            }
        )

    class RetryProvider:
        name = "rationale-retry-test"

        def __init__(self) -> None:
            self.manifests: list[dict] = []

        def decide(self, manifest, *, runtime_dir, heartbeat=None):
            del runtime_dir, heartbeat
            self.manifests.append(manifest)
            return ProviderResult(
                decision=decision(corrected=len(self.manifests) == 2),
                provider=self.name,
                model="test",
                duration_seconds=0.1,
                input_sha256=str(len(self.manifests)) * 64,
                response_sha256="e" * 64,
                input_tokens=100,
                output_tokens=20,
                total_tokens=120,
                event_count=1,
            )

    provider = RetryProvider()
    job = SessionDistillJob(
        id="job-rationale",
        idempotency_key="key-rationale",
        project_name="demo",
        project_root="F:/demo",
        client="codex",
        session_id="session-rationale",
        source_id="source-rationale",
        source_revision=source_revision,
        status="reviewing",
        phase="review",
        expected_chunk_count=1,
        completed_chunk_count=1,
    )

    _result, final, validated, warnings = _decide_with_candidate_retry(
        provider,
        manifest={"contract_version": "test"},
        packet={
            "zero_candidate_challenge_template": {
                "checks": {"rule_or_preference": "candidate_required"}
            }
        },
        job=job,
        runtime_dir=tmp_path,
        heartbeat=None,
    )

    assert len(provider.manifests) == 2
    feedback = provider.manifests[1]["candidate_validation_feedback"]
    assert "substantive session-only rationale" in " ".join(feedback["errors"])
    assert final.semantic_review.zero_candidate_challenge.rationale.startswith(
        "rule_or_preference"
    )
    assert validated == []
    assert warnings == []


def test_zero_candidate_validation_requires_exact_exchange_proof() -> None:
    source_revision = "sha256:" + "f" * 64
    decision = AutonomousDecision.model_validate(
        {
            "semantic_review": {
                "session_summary": "The complete review found no durable project knowledge.",
                "final_user_request": "Return a fixed smoke response.",
                "final_outcome": "The fixed response was returned.",
                "last_turn_status": "answered",
                "contradictions": [],
                "unfinished_work": [],
                "evidence_status": "not_applicable",
                "promotion_decision": "no_promotion",
                "zero_candidate_challenge": {
                    "version": "v1",
                    "source_revision": source_revision,
                    "evidence_fidelity": "complete",
                    "future_utility": "session_only",
                    "checks": {
                        "user_correction": "absent",
                        "explicit_decision": "absent",
                        "successful_solution": "absent",
                        "repeated_failure": "absent",
                        "rule_or_preference": "absent",
                        "reusable_workflow_or_fact": "absent",
                        "version_or_migration": "absent",
                        "unfinished_handoff": "absent",
                    },
                    "inspected_exchange_refs": [
                        {"exchange_index": 1, "content_sha256": "b" * 64}
                    ],
                    "conclusion": "no_durable_candidate",
                    "rationale": "The complete smoke exchange is only a one-time response check.",
                },
            },
            "candidates": [],
        }
    )
    job = SessionDistillJob(
        id="job-proof",
        idempotency_key="key-proof",
        project_name="demo",
        project_root="F:/demo",
        client="codex",
        session_id="session-proof",
        source_id="source-proof",
        source_revision=source_revision,
        status="reviewing",
        phase="review",
        expected_chunk_count=1,
        completed_chunk_count=1,
    )

    errors = _zero_candidate_validation_errors(
        decision,
        packet={
            "zero_candidate_exchange_refs": [
                {"exchange_index": 1, "content_sha256": "a" * 64}
            ]
        },
        job=job,
    )

    assert errors == [
        "zero-candidate exchange proof incomplete or does not match the "
        "required semantic exchanges"
    ]


def test_autonomous_worker_retries_partial_zero_candidate_before_finalization(
    tmp_path: Path,
) -> None:
    source_revision = "sha256:" + "d" * 64
    exchange_ref = {"exchange_index": 1, "content_sha256": "e" * 64}

    def decision(*, corrected: bool) -> AutonomousDecision:
        return AutonomousDecision.model_validate(
            {
                "semantic_review": {
                    "session_summary": "The session has no durable result after the complete review.",
                    "final_user_request": "Review the session for a durable conclusion.",
                    "final_outcome": "The work was reviewed without a durable conclusion.",
                    "last_turn_status": "answered",
                    "contradictions": [],
                    "unfinished_work": [],
                    "evidence_status": "not_applicable",
                    "promotion_decision": "no_promotion",
                    "zero_candidate_challenge": {
                        "version": "v1",
                        "source_revision": source_revision,
                        "evidence_fidelity": "complete" if corrected else "partial",
                        "future_utility": "session_only",
                        "checks": {
                            "user_correction": "absent",
                            "explicit_decision": "absent",
                            "successful_solution": "absent",
                            "repeated_failure": "absent",
                            "rule_or_preference": "absent",
                            "reusable_workflow_or_fact": "absent",
                            "version_or_migration": "absent",
                            "unfinished_handoff": "absent",
                        },
                        "inspected_exchange_refs": [exchange_ref],
                        "conclusion": "no_durable_candidate",
                        "rationale": "Every required exchange was reviewed and contains no durable conclusion.",
                    },
                },
                "candidates": [],
            }
        )

    class RetryProvider:
        name = "partial-zero-retry-test"

        def __init__(self) -> None:
            self.manifests: list[dict] = []

        def decide(self, manifest, *, runtime_dir, heartbeat=None):
            del runtime_dir, heartbeat
            self.manifests.append(manifest)
            return ProviderResult(
                decision=decision(corrected=len(self.manifests) == 2),
                provider=self.name,
                model="test",
                duration_seconds=0.1,
                input_sha256=str(len(self.manifests)) * 64,
                response_sha256="f" * 64,
                input_tokens=100,
                output_tokens=20,
                total_tokens=120,
                event_count=1,
            )

    provider = RetryProvider()
    job = SessionDistillJob(
        id="job-partial-zero",
        idempotency_key="key-partial-zero",
        project_name="demo",
        project_root="F:/demo",
        client="codex",
        session_id="session-partial-zero",
        source_id="source-partial-zero",
        source_revision=source_revision,
        status="reviewing",
        phase="review",
        expected_chunk_count=1,
        completed_chunk_count=1,
    )
    _result, final, validated, warnings = _decide_with_candidate_retry(
        provider,
        manifest={"contract_version": "test"},
        packet={"zero_candidate_challenge_template": {"checks": {}}},
        job=job,
        runtime_dir=tmp_path,
        heartbeat=None,
    )

    assert len(provider.manifests) == 2
    assert "complete evidence fidelity" in " ".join(
        provider.manifests[1]["candidate_validation_feedback"]["errors"]
    )
    assert (
        final.semantic_review.zero_candidate_challenge.evidence_fidelity == "complete"
    )
    assert validated == []
    assert warnings == []


def test_reconciled_reviewing_trigger_job_remains_preferred() -> None:
    job = SessionDistillJob(
        id="job-1",
        idempotency_key="key-1",
        project_name="demo",
        project_root="F:/demo",
        client="codex",
        session_id="session-1",
        source_id="source-1",
        source_revision="sha256:" + "a" * 64,
        status="reviewing",
        phase="review",
        expected_chunk_count=1,
        completed_chunk_count=1,
    )

    assert _preferred_job_is_eligible(
        job,
        project_name="demo",
        trigger_id="session-1",
    )


def test_completed_preferred_job_replays_without_provider_or_deferred_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    project = tmp_path / "project"
    project.mkdir()
    backend = LocalMemoryBackend(data_dir)
    asyncio.run(backend.init())
    completed_at = datetime(2026, 8, 20, tzinfo=timezone.utc)
    job = SessionDistillJob(
        id="completed-preferred",
        idempotency_key="completed-preferred-key",
        project_name="demo",
        project_root=str(project),
        client="codex",
        session_id="completed-trigger",
        source_id="completed-source",
        source_revision="sha256:" + "a" * 64,
        status="completed",
        phase="done",
        completed_at=completed_at,
    )
    note = {
        "path": str(tmp_path / "completed-trigger.md"),
        "sha256": "a" * 64,
        "materialized_at": "2026-08-20T00:00:01+00:00",
    }
    receipt_path = autonomous_receipt_path(
        data_dir,
        project_name="demo",
        project_root=project,
    )
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(
        json.dumps(
            {
                "schema_version": 4,
                "last_verified_completion": {
                    "trigger_id": job.session_id,
                    "job_id": job.id,
                    "session_id": job.session_id,
                    "provider": {"name": "responses_api", "total_tokens": 7},
                    "note": note,
                    "last_semantic_success_at": "2026-08-20T00:00:00+00:00",
                    "last_job_completed_at": completed_at.isoformat(),
                    "last_note_materialized_at": note["materialized_at"],
                },
            }
        ),
        encoding="utf-8",
    )

    class _Provider:
        name = "must-not-run"

        def decide(self, *_args, **_kwargs):
            raise AssertionError("a completed preferred job must not call the provider")

    monkeypatch.setattr(backend.transcript_store, "get_distill_job", lambda _job_id: job)
    monkeypatch.setattr(
        "harness_mem.autonomous.worker.pending_distill_jobs",
        lambda *_args, **_kwargs: [],
    )
    monkeypatch.setattr(
        "harness_mem.autonomous.worker._materialize_note",
        lambda *_args, **_kwargs: note,
    )
    try:
        result = run_autonomous_distill_batch(
            backend,
            project_name="demo",
            project_root=project,
            config=load_merged_config(project),
            trigger_id=job.session_id,
            client="codex",
            provider=_Provider(),
            preferred_job_id=job.id,
            max_jobs=1,
            launch_source="ide_hook",
            dispatch_generation="replay-generation",
        )
        assert result["state"] == "succeeded"
        assert result["outcomes"] == []
        assert result["receipt"]["state"] == "succeeded"
        assert result["receipt"]["job_id"] == job.id
        assert result["receipt"]["note"] == note
        assert result["receipt"]["error"] is None
        assert result["receipt"]["last_verified_completion"]["job_id"] == job.id
    finally:
        asyncio.run(backend.close())


def test_autonomous_worker_persists_job_bound_handoff_for_partial_review() -> None:
    job = SessionDistillJob(
        id="job-partial",
        idempotency_key="key-partial",
        project_name="demo",
        project_root="F:/demo",
        client="codex",
        session_id="session-partial",
        source_id="source-partial",
        source_revision="sha256:" + "a" * 64,
        status="reviewing",
        phase="review",
        expected_chunk_count=1,
        completed_chunk_count=1,
    )
    decision = AutonomousDecision.model_validate(
        {
            "semantic_review": {
                "session_summary": "The preference was answered while follow-up work remained.",
                "final_user_request": "Keep quality while reducing cost.",
                "final_outcome": "The preference was verified and follow-up remains.",
                "last_turn_status": "unfinished",
                "contradictions": [],
                "unfinished_work": ["Measure the next fixed model sample."],
                "evidence_status": "partial",
                "promotion_decision": "partial",
                "zero_candidate_challenge": None,
            },
            "candidates": [
                {
                    "kind": "memory",
                    "category": "preference",
                    "content": "Reduce time and tokens without lowering result quality.",
                    "confidence": 0.99,
                    "tags": ["performance"],
                    "evidence_basis": "user_statement",
                    "verification_outcome": "verified",
                    "verification_refs": [],
                    "verification_reason_codes": [],
                }
            ],
        }
    )

    class _Tools:
        def __init__(self) -> None:
            self.calls = []

        def tool_govern_memory(self, *, action, arguments):
            self.calls.append((action, arguments))
            return {"success": True, "handoff_id": "handoff-partial"}

    tools = _Tools()
    result = _govern_unfinished_handoff(tools, job=job, decision=decision)

    assert result == {"success": True, "handoff_id": "handoff-partial"}
    assert tools.calls == [
        (
            "handoff",
            {
                "project_name": "demo",
                "task_id": "distill-follow-up-job-partial",
                "summary": "The preference was verified and follow-up remains.",
                "status": "in_progress",
                "next_steps": ["Measure the next fixed model sample."],
                "blockers": [],
                "distill_job_id": "job-partial",
            },
        )
    ]


def test_autonomous_worker_filters_handoff_not_replacement_semantics() -> None:
    decision = AutonomousDecision.model_validate(
        {
            "semantic_review": {
                "session_summary": "A durable preference was answered while fixed measurement remained.",
                "final_user_request": "Reduce cost and measure one fixed sample.",
                "final_outcome": "The older approach was replaced; measurement remains.",
                "last_turn_status": "unfinished",
                "contradictions": [],
                "unfinished_work": ["Measure one fixed model sample."],
                "evidence_status": "partial",
                "promotion_decision": "partial",
                "zero_candidate_challenge": None,
            },
            "candidates": [
                {
                    "kind": "memory",
                    "category": "preference",
                    "content": "Use fewer tokens without reducing quality.",
                    "confidence": 0.99,
                    "evidence_basis": "user_statement",
                    "verification_outcome": "verified",
                    "verification_refs": [],
                    "verification_reason_codes": [],
                },
                {
                    "kind": "memory",
                    "category": "approach_decision",
                    "content": "The older truncate-first approach is replaced.",
                    "confidence": 0.99,
                    "evidence_basis": "user_statement",
                    "verification_outcome": "verified",
                    "verification_refs": [],
                    "verification_reason_codes": [],
                },
                {
                    "kind": "memory",
                    "category": "unfinished_handoff",
                    "content": "The next task remains unfinished.",
                    "confidence": 0.99,
                    "evidence_basis": "user_statement",
                    "verification_outcome": "verified",
                    "verification_refs": [],
                    "verification_reason_codes": [],
                },
                {
                    "kind": "memory",
                    "category": "后续事项",
                    "content": "需要测量一个固定模型样本。",
                    "confidence": 0.99,
                    "evidence_basis": "user_statement",
                    "verification_outcome": "verified",
                    "verification_refs": [],
                    "verification_reason_codes": [],
                },
                {
                    "kind": "memory",
                    "category": "procedure",
                    "content": "When validation remains unfinished, retain the source and defer migration.",
                    "confidence": 0.99,
                    "evidence_basis": "user_statement",
                    "verification_outcome": "verified",
                    "verification_refs": [],
                    "verification_reason_codes": [],
                },
            ],
        }
    )

    reasons = [
        provider_candidate_control_reason(candidate, decision=decision)
        for candidate in decision.candidates
    ]

    assert reasons == [
        None,
        None,
        "unfinished work belongs to the job-bound handoff",
        "unfinished work belongs to the job-bound handoff",
        None,
    ]


@pytest.mark.parametrize(
    "statement",
    [
        "Aster Harbor 正式导出仅支持TSV，CSV不得继续开放，csv_allowed=false；此前试点支持CSV的选择已被替代。",
        "The formal route is the primary route; the pilot route was superseded.",
        "The old interface was replaced in the supported migration.",
        "旧接口被替代；调用者必须使用带校验的新接口。",
    ],
)
def test_replacement_wording_reaches_semantic_verification(statement: str) -> None:
    candidate = DistillCandidate.model_validate(
        {
            "kind": "memory",
            "category": "knowledge",
            "content": statement,
            "confidence": 0.5,
            "evidence_basis": "user_statement",
            "verification_outcome": "unverified",
            "verification_refs": [],
            "verification_reason_codes": [],
        }
    )
    decision = AutonomousDecision.model_validate(
        {
            "semantic_review": {
                "session_summary": "A source describes a bounded replacement.",
                "final_user_request": "Retain the supported decision.",
                "final_outcome": "The candidate still requires semantic verification.",
                "last_turn_status": "answered",
                "contradictions": [],
                "unfinished_work": [],
                "evidence_status": "partial",
                "promotion_decision": "partial",
                "zero_candidate_challenge": None,
            },
            "candidates": [candidate.model_dump()],
        }
    )
    # This is only routing to the existing evidence/durable-value stages,
    # never an assertion that the point is supported or should be written.
    assert provider_candidate_control_reason(candidate, decision=decision) is None


def test_autonomous_worker_normalizes_unfinished_promote_to_partial() -> None:
    decision = AutonomousDecision.model_validate(
        {
            "semantic_review": {
                "session_summary": "A durable preference exists while measurement remains unfinished.",
                "final_user_request": "Preserve the preference and measure a sample.",
                "final_outcome": "The preference was identified but measurement did not run.",
                "last_turn_status": "unfinished",
                "contradictions": [],
                "unfinished_work": ["Measure one fixed sample."],
                "evidence_status": "partial",
                "promotion_decision": "promote",
                "zero_candidate_challenge": None,
            },
            "candidates": [
                {
                    "kind": "memory",
                    "category": "preference",
                    "content": "Use fewer tokens without reducing quality.",
                    "confidence": 0.99,
                    "evidence_basis": "user_statement",
                    "verification_outcome": "verified",
                    "verification_refs": [],
                    "verification_reason_codes": [],
                }
            ],
        }
    )

    normalized = normalize_provider_review_state(decision)

    assert normalized.semantic_review.promotion_decision == "partial"
    assert normalized.semantic_review.evidence_status == "partial"
    assert normalized.semantic_review.last_turn_status == "unfinished"


def test_autonomous_worker_retries_when_every_candidate_has_invalid_shape(
    tmp_path: Path,
) -> None:
    base_review = {
        "session_summary": "The session contains one potentially durable project rule.",
        "final_user_request": "Preserve the project workflow rule.",
        "final_outcome": "The workflow rule was identified for review.",
        "last_turn_status": "answered",
        "contradictions": [],
        "unfinished_work": [],
        "evidence_status": "answered",
        "promotion_decision": "promote",
        "zero_candidate_challenge": None,
    }
    decisions = [
        AutonomousDecision.model_validate(
            {
                "semantic_review": base_review,
                "candidates": [
                    {
                        "kind": "rule",
                        "pattern": None,
                        "trigger": "When the workflow runs",
                        "examples": [],
                        "evidence_basis": "transcript",
                        "verification_outcome": "unverified",
                        "verification_refs": [],
                        "verification_reason_codes": ["test-invalid-shape"],
                    }
                ],
            }
        ),
        AutonomousDecision.model_validate(
            {
                "semantic_review": base_review,
                "candidates": [
                    {
                        "kind": "rule",
                        "pattern": "Run the verified workflow before release.",
                        "trigger": "When the workflow runs",
                        "examples": [],
                        "evidence_basis": "transcript",
                        "verification_outcome": "unverified",
                        "verification_refs": [],
                        "verification_reason_codes": [],
                    }
                ],
            }
        ),
    ]

    class _RetryProvider:
        name = "retry-test"

        def __init__(self):
            self.manifests = []

        def decide(self, manifest, *, runtime_dir, heartbeat=None):
            self.manifests.append(manifest)
            decision = decisions[len(self.manifests) - 1]
            return ProviderResult(
                decision=decision,
                provider=self.name,
                model="test",
                duration_seconds=0.1,
                input_sha256=str(len(self.manifests)) * 64,
                response_sha256="f" * 64,
                input_tokens=100,
                output_tokens=20,
                total_tokens=120,
                event_count=1,
            )

    provider = _RetryProvider()
    job = SessionDistillJob(
        id="job-1",
        idempotency_key="key-1",
        project_name="demo",
        project_root="F:/demo",
        client="codex",
        session_id="session-1",
        source_id="source-1",
        source_revision="sha256:" + "a" * 64,
        status="reviewing",
        phase="review",
        expected_chunk_count=1,
        completed_chunk_count=1,
    )
    result, decision, validated, warnings = _decide_with_candidate_retry(
        provider,
        manifest={"contract_version": "test"},
        packet={"zero_candidate_exchange_refs": []},
        job=job,
        runtime_dir=tmp_path,
        heartbeat=None,
    )

    assert len(provider.manifests) == 2
    assert provider.manifests[1]["candidate_validation_feedback"]["errors"]
    assert decision.candidates[0].pattern
    assert len(validated) == 1
    assert warnings == []
    assert result.attempt_count == 2
    assert result.total_tokens == 240


@pytest.mark.parametrize(
    ("semantic_support", "future_scope"),
    [
        ("partial", "unclear"),
        ("supported", "session_only"),
        ("contradicted", "unclear"),
    ],
)
def test_worker_never_promotes_points_blocked_by_semantic_verification(
    tmp_path: Path,
    monkeypatch,
    semantic_support: str,
    future_scope: str,
) -> None:
    project = tmp_path / f"project-{semantic_support}-{future_scope}"
    project.mkdir()
    (project / ".harness-mem.toml").write_text(
        "[distill.autonomous]\nenabled = false\n\n[dream.auto]\nenabled = false\n",
        encoding="utf-8",
    )
    hook_manifest = project / ".codex" / "hooks.json"
    hook_manifest.parent.mkdir()
    hook_manifest.write_text(
        '{"hooks":{"SessionStart":[{"command":"harness-mem-hook"}],'
        '"Stop":[{"command":"harness-mem-hook"}]}}\n',
        encoding="utf-8",
    )
    backend = LocalMemoryBackend(tmp_path / f"data-{semantic_support}-{future_scope}")
    asyncio.run(backend.init())
    session_id = f"blocked-{semantic_support}-{future_scope}"
    source_text = (
        "User: Always use SQLite for local indexes in this project.\n\n"
        "Assistant: I will preserve that project storage decision.\n"
    )
    snapshot = asyncio.run(
        persist_fixture_snapshot(
            backend,
            Observation(
                session_id=session_id,
                client="codex",
                raw_content=source_text,
                content_type="transcript",
                timestamp=datetime.now(timezone.utc),
                metadata={},
            ),
            project_name="demo",
            project_root=str(project),
            client="codex",
            session_id=session_id,
            source_kind="jsonl",
            source_uri=f"file:///{session_id}.jsonl",
            source_text=source_text,
        )
    )
    assert snapshot.distill_job_id is not None
    monkeypatch.setattr(
        "harness_mem.autonomous.worker.pending_distill_jobs",
        lambda *_args, **_kwargs: [],
    )

    result = run_autonomous_distill_batch(
        backend,
        project_name="demo",
        project_root=project,
        config=load_merged_config(project),
        trigger_id=session_id,
        client="codex",
        provider=_BlockedVerificationProvider(
            semantic_support=semantic_support,
            future_scope=future_scope,
        ),
        notes_dir=tmp_path / f"notes-{semantic_support}-{future_scope}",
        max_jobs=1,
        preferred_job_id=snapshot.distill_job_id,
        launch_source="ide_hook",
        dispatch_generation=f"dispatch-{session_id}",
    )

    assert result["state"] == "succeeded", result
    store = backend.structured_store.knowledge_store
    assert asyncio.run(store.list_entries("demo")) == []
    stored = backend.transcript_store.get_distill_job(snapshot.distill_job_id)
    assert stored is not None and stored.status == "completed"
    assert stored.promotion_summary["answer_packet"]["promoted_items"] == []


def test_autonomous_worker_completes_job_materializes_note_and_receipt(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    user_config = tmp_path / "home" / ".harness-mem" / "config.toml"
    user_config.parent.mkdir(parents=True)
    user_config.write_text("", encoding="utf-8")
    (project / ".harness-mem.toml").write_text(
        "[distill.autonomous]\nenabled = true\n\n"
        "[dream.auto]\nenabled = false\n",
        encoding="utf-8",
    )
    hook_manifest = project / ".codex" / "hooks.json"
    hook_manifest.parent.mkdir()
    hook_manifest.write_text(
        '{"hooks":{"SessionStart":[{"command":"harness-mem-hook"}],'
        '"Stop":[{"command":"harness-mem-hook"}]}}\n',
        encoding="utf-8",
    )
    data_dir = tmp_path / "data"
    notes_dir = tmp_path / "notes"
    monkeypatch.setenv("HARNESS_MEM_SESSION_NOTES_DIR", str(notes_dir))
    backend = LocalMemoryBackend(data_dir)
    asyncio.run(backend.init())
    commit_evidence = {}
    actual_apply = backend.structured_store.knowledge_store.apply_current_change

    async def observe_actual_commit(*args, **kwargs):
        candidate_id = kwargs["candidate_before"].id
        evidence = await backend.structured_store.knowledge_store.list_evidence(candidate_id)
        commit_evidence[candidate_id] = [code for row in evidence for code in row.verification_reason_codes]
        return await actual_apply(*args, **kwargs)

    monkeypatch.setattr(backend.structured_store.knowledge_store, "apply_current_change", observe_actual_commit)
    receipt_path = autonomous_receipt_path(
        data_dir,
        project_name="demo",
        project_root=project,
    )
    receipt_path.parent.mkdir(parents=True)
    receipt_path.write_text(
        '{"schema_version":1,"batch":{"jobs":[{"job_id":"stale"}]}}\n',
        encoding="utf-8",
    )
    snapshot = asyncio.run(
        persist_fixture_snapshot(
            backend,
            Observation(
                session_id="autonomous-session",
                client="codex",
                raw_content=(
                    "User: Always use SQLite for local indexes in this project.\n\n"
                    "Assistant: I will preserve that project storage decision.\n"
                ),
                content_type="transcript",
                timestamp=datetime.now(timezone.utc),
                metadata={},
            ),
            project_name="demo",
            project_root=str(project),
            client="codex",
            session_id="autonomous-session",
            source_kind="jsonl",
            source_uri="file:///autonomous-session.jsonl",
            source_text=(
                "User: Always use SQLite for local indexes in this project.\n\n"
                "Assistant: I will preserve that project storage decision.\n"
            ),
        )
    )
    assert snapshot.distill_job_id is not None
    monkeypatch.setattr(
        "harness_mem.autonomous.worker.pending_distill_jobs",
        lambda *_args, **_kwargs: [],
    )

    result = run_autonomous_distill_batch(
        backend,
        project_name="demo",
        project_root=project,
        config=load_merged_config(project),
        trigger_id="autonomous-session",
        client="codex",
        provider=_DeterministicProvider(),
        max_jobs=1,
        preferred_job_id=snapshot.distill_job_id,
        launch_source="ide_hook",
        dispatch_generation="dispatch-autonomous-session",
    )

    assert result["state"] == "succeeded", result
    stored = backend.transcript_store.get_distill_job(snapshot.distill_job_id)
    assert stored is not None and stored.status == "completed"
    # The new autonomous path is physically separated: this fresh session must
    # not create a compatibility candidate or promote a legacy MemoryEntry.
    legacy_entries = asyncio.run(
        backend.structured_store.list_memory_entries("demo", limit=20)
    )
    legacy_rules = asyncio.run(backend.structured_store.list_confirmed_rules("demo"))
    knowledge_store = backend.structured_store.knowledge_store
    separated_candidates = asyncio.run(knowledge_store.list_candidates("demo"))
    separated_entries = asyncio.run(knowledge_store.list_entries("demo"))
    assert legacy_entries == []
    assert legacy_rules == []
    assert separated_candidates == []
    assert [(entry.title, entry.statement) for entry in separated_entries] == [
        ("Local index storage", "The project uses SQLite for local derived indexes.")
    ]
    assert len(stored.output_candidate_ids) == 1
    from harness_mem.commands.separated_assimilation import final_scope_proof, prove_supplied_final_scope
    point = stored.semantic_review["assimilation"]["points"][0]
    actual_items = point["knowledge_items"] or [{
        "title": point["canonical_title"], "statement": point["canonical_statement"],
        "topic_path": point["topic_path"], "claim_kind": point.get("claim_kind") or "procedure",
    }]
    assert actual_items == [{"title": "Local index storage", "statement": "The project uses SQLite for local derived indexes.",
                             "topic_path": ["storage"], "claim_kind": "procedure"}]
    payload = {"candidate_id": point["candidate_id"], "disposition": point["disposition"],
               "knowledge_items": actual_items, "targets": []}
    judgment = CandidateVerificationDecision.model_validate(stored.semantic_review["final_scope_judgment"][point["candidate_id"]])
    expected_proof = prove_supplied_final_scope(payload=payload, judgment=judgment)
    assert expected_proof == final_scope_proof(payload)
    assert expected_proof in commit_evidence[point["candidate_id"]]
    assert judgment.points[0].scope_segments[0].text == "Local index storage\nThe project uses SQLite for local derived indexes."
    assert stored.promotion_summary["answer_packet"]["promoted_items"] == [
        {
            "title": "Local index storage",
            "fact": "The project uses SQLite for local derived indexes.",
            "kind": "knowledge",
            "category": "storage",
        }
    ]
    knowledge_path = project / ".harness-mem" / "session-knowledge-base.md"
    assert not knowledge_path.exists()
    knowledge_text = asyncio.run(
        knowledge_store.render_markdown("demo", include_details=True)
    )
    assert "## storage" in knowledge_text
    assert backend.transcript_store.db_path.resolve().as_uri() in knowledge_text
    assert f"source_id={snapshot.source.id}" in knowledge_text
    assert "source_revision=sha256%3A" in knowledge_text
    assert (project / "fixture-sources" / "autonomous-session.txt").resolve().as_uri() not in knowledge_text
    assert stored.review_execution_source == "autonomous_worker"
    assert stored.semantic_review["session_summary"].startswith("The user established")
    latest_note_path = notes_dir / "autonomous-session.md"
    note_path = notes_dir / "revisions" / stored.id / "autonomous-session.md"
    note = note_path.read_text(encoding="utf-8")
    assert latest_note_path.read_text(encoding="utf-8") == note
    assert stored.id in note
    assert "## 最终结果" in note
    assert "## 记忆治理结果" in note

    receipt = read_autonomous_receipt(
        data_dir,
        project_name="demo",
        project_root=project,
    )
    assert receipt is not None
    assert receipt["schema_version"] == 4
    assert receipt["hook_launch_verified"] is True
    assert receipt["hook_guard_check"]["fixture_boundary"] == "no-host-event-dispatched"
    assert receipt["hook_config_fingerprint"]
    assert receipt["last_semantic_success_at"]
    assert receipt["last_job_completed_at"]
    assert receipt["last_note_materialized_at"]
    assert receipt["provider"]["total_tokens"] == 1000
    verified_completion = receipt["last_verified_completion"]
    assert verified_completion["trigger_id"] == "autonomous-session"
    assert verified_completion["dispatch_generation"] == "dispatch-autonomous-session"
    assert verified_completion["job_id"] == stored.id
    assert verified_completion["provider"]["total_tokens"] == 1000
    assert verified_completion["note"]["sha256"]
    job_receipt = receipt["batch"]["jobs"][0]
    assert job_receipt["job_id"] == stored.id
    assert job_receipt["selection_reason"] == "trigger_session"
    assert job_receipt["provider"]["total_tokens"] == 1000
    assert job_receipt["provider"]["job_id"] == stored.id
    assert job_receipt["provider"]["source_revision"] == stored.source_revision
    assert job_receipt["provider"]["session_id_sha256"].startswith("sha256:")
    assert (
        job_receipt["provider"]["trigger_id_sha256"]
        == job_receipt["provider"]["session_id_sha256"]
    )
    assert job_receipt["provider"]["project_root_sha256"].startswith("sha256:")
    assert job_receipt["note"]["sha256"]

    # A later batch-level projection must never be used to fill evidence for
    # the trigger job. The verifier reads one complete batch.jobs[] record.
    receipt["provider"] = {**receipt["provider"], "total_tokens": 9999}
    receipt["note"] = {"path": str(notes_dir / "unrelated-session.md")}
    receipt_path.write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    record_hook_execution(
        data_dir,
        project_root=project,
        project_name="demo",
        client="codex",
        action="post-turn-maintenance",
        source="ide_hook",
        trigger_id="autonomous-session",
    )

    outcome = inspect_autonomous_outcome(
        data_dir,
        project_name="demo",
        project_root=project,
        jobs=[stored],
    )
    assert outcome["provider_isolated"] is True
    assert outcome["current_scheduling_ready"] is True
    assert outcome["current_scheduling_reason"] == "ok"
    assert outcome["provider"]["total_tokens"] == 1000
    assert outcome["note_verified"] is True
    assert outcome["durable_hook_binding"] is True
    assert outcome["dispatch_generation_bound"] is True
    assert outcome["lifecycle_verified"] is True, outcome

    # A later revision gets its own immutable Note and cannot invalidate the
    # receipt-bound artifact for this completed job.
    later = stored.model_copy(
        update={
            "id": "later-job",
            "completed_at": datetime.now(timezone.utc),
        }
    )
    from harness_mem.session_notes import materialize_session_note

    later_note = materialize_session_note(later, notes_dir=notes_dir)
    assert Path(later_note["path"]).is_file()
    assert Path(outcome["note"]["path"]).read_text(encoding="utf-8") == note
    repeated = inspect_autonomous_outcome(
        data_dir,
        project_name="demo",
        project_root=project,
        jobs=[stored],
    )
    assert repeated["note_verified"] is True

    # A later Desktop Stop may overwrite the global latest hook receipt. The
    # autonomous receipt keeps its launch binding, so historical health stays
    # valid instead of turning red during normal interleaved tasks.
    record_hook_execution(
        data_dir,
        project_root=project,
        project_name="demo",
        client="codex",
        action="post-turn-maintenance",
        source="ide_hook",
        trigger_id="later-session",
    )
    interleaved = inspect_autonomous_outcome(
        data_dir,
        project_name="demo",
        project_root=project,
        jobs=[stored],
    )
    assert interleaved["latest_trigger_matches_hook"] is False
    assert interleaved["durable_hook_binding"] is True
    assert interleaved["lifecycle_verified"] is True

    # A complete v3 success is lazily migrated before the next mutable attempt.
    legacy = dict(receipt)
    legacy["schema_version"] = 3
    legacy.pop("last_verified_completion", None)
    receipt_path.write_text(
        json.dumps(legacy, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # A later attempt with no eligible work updates current attempt state but
    # must not erase the last complete success evidence.
    idle = run_autonomous_distill_batch(
        backend,
        project_name="demo",
        project_root=project,
        config=load_merged_config(project),
        trigger_id="idle-session",
        client="codex",
        provider=_DeterministicProvider(),
        notes_dir=notes_dir,
        max_jobs=1,
        launch_source="ide_hook",
    )
    assert idle["state"] == "idle"
    preserved = read_autonomous_receipt(
        data_dir,
        project_name="demo",
        project_root=project,
    )
    assert preserved is not None
    assert preserved["state"] == "idle"
    assert preserved["job_id"] is None
    assert preserved["last_verified_completion"] == verified_completion
    after_idle = inspect_autonomous_outcome(
        data_dir,
        project_name="demo",
        project_root=project,
        jobs=[stored],
    )
    assert after_idle["state"] == "idle"
    assert after_idle["latest_attempt_trigger_id"] == "idle-session"
    assert after_idle["trigger_id"] == "autonomous-session"
    assert after_idle["verified_completion_preserved"] is True
    assert after_idle["lifecycle_verified"] is True

    # A later provider timeout remains visible as the latest attempt while the
    # independently verified prior completion remains valid.
    deferred_snapshot = asyncio.run(
        persist_fixture_snapshot(
            backend,
            Observation(
                session_id="deferred-session",
                client="codex",
                raw_content="User: remember this timeout test\nAssistant: acknowledged\n",
                content_type="transcript",
            ),
            project_name="demo",
            project_root=str(project),
            client="codex",
            session_id="deferred-session",
            source_kind="jsonl",
            source_uri="file:///deferred-session.jsonl",
            source_text="User: remember this timeout test\nAssistant: acknowledged\n",
        )
    )
    assert deferred_snapshot.distill_job_id is not None
    deferred = run_autonomous_distill_batch(
        backend,
        project_name="demo",
        project_root=project,
        config=load_merged_config(project),
        trigger_id="deferred-session",
        client="codex",
        provider=_TransientProvider(),
        notes_dir=notes_dir,
        max_jobs=1,
        preferred_job_id=deferred_snapshot.distill_job_id,
        launch_source="ide_hook",
    )
    assert deferred["state"] == "deferred"
    after_deferred = inspect_autonomous_outcome(
        data_dir,
        project_name="demo",
        project_root=project,
        jobs=[stored],
    )
    assert after_deferred["state"] == "deferred"
    assert after_deferred["latest_attempt_trigger_id"] == "deferred-session"
    assert after_deferred["trigger_id"] == "autonomous-session"
    assert after_deferred["lifecycle_verified"] is True

    preserved = read_autonomous_receipt(
        data_dir,
        project_name="demo",
        project_root=project,
    )
    assert preserved is not None
    preserved["last_verified_completion"]["provider"] = None
    receipt_path.write_text(
        json.dumps(preserved, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    incomplete = inspect_autonomous_outcome(
        data_dir,
        project_name="demo",
        project_root=project,
        jobs=[stored],
    )
    assert incomplete["provider_metrics_bound"] is False
    assert incomplete["lifecycle_verified"] is False
    committed_rows = [entry.to_dict() for entry in asyncio.run(knowledge_store.list_entries("demo"))]
    asyncio.run(backend.close())
    reopened = LocalMemoryBackend(data_dir)
    asyncio.run(reopened.init())
    from harness_mem.mcp import tool_handlers
    from harness_mem.commands.evidence_admission import reopen_knowledge_sources
    monkeypatch.setattr(tool_handlers, "_backend_provider", lambda: reopened)
    monkeypatch.setattr(tool_handlers, "_observer_data_dir_provider", lambda: reopened.data_dir)
    try:
        fresh_rows = asyncio.run(reopened.structured_store.knowledge_store.list_entries("demo"))
        assert [entry.to_dict() for entry in fresh_rows] == committed_rows
        recalled = tool_handlers.tool_search_memory(query="Local index storage", project_name="demo", scope="project")
        assert recalled["memories"] == [{
            "title": "Local index storage",
            "statement": "The project uses SQLite for local derived indexes.",
            "source": {"kind": "user_statement", "speaker": "user"},
        }]
        sources = asyncio.run(reopened.structured_store.knowledge_store.list_sources(fresh_rows[0].id))
        validation, complete = asyncio.run(reopen_knowledge_sources(reopened, project_name="demo", sources=sources, project_root=str(project)))
        assert validation.verification_outcome == "verified"
        assert len(complete) == len(sources) > 0
        assert all(row.content and not row.truncated for row in complete)
        assert "Always use SQLite" in complete[0].content
    finally:
        asyncio.run(reopened.close())


def test_note_io_failure_preserves_all_native_paid_stage_journal(tmp_path, monkeypatch):
    from dataclasses import replace
    from harness_mem.autonomous import worker as owner

    project = tmp_path / 'project'
    project.mkdir()
    monkeypatch.setattr(Path, 'home', lambda: tmp_path / 'home')
    (project / '.harness-mem.toml').write_text('[distill.autonomous]\nenabled=true\n', encoding='utf-8')
    backend = LocalMemoryBackend(tmp_path / 'data')
    asyncio.run(backend.init())
    text = 'User: Always use SQLite for local indexes in this project.\n\nAssistant: I will preserve that project storage decision.\n'
    provider = _DeterministicProvider()
    provider._native_results = []
    for name in ('decide', 'verify', 'assimilate'):
        method = getattr(provider, name)
        def observed(manifest, *, runtime_dir, heartbeat=None, _method=method, _name=name):
            result = _method(manifest, runtime_dir=runtime_dir, heartbeat=heartbeat)
            usage = {key: getattr(result, key) for key in ('input_tokens', 'output_tokens', 'total_tokens')}
            result = replace(result, native_attempts=({'call_id': _name + '-' + str(len(provider._native_results) + 1), 'model_dispatched': True,
                'usage': usage, 'known_usage_subtotal': usage},))
            provider._native_results.append(replace(result, decision=None))
            return result
        setattr(provider, name, observed)
    def failed_note(*_args, **_kwargs):
        raise OSError('fixture Note disk failure after four simulated paid calls')
    actual_note = owner._materialize_note
    monkeypatch.setattr(owner, '_materialize_note', failed_note)
    monkeypatch.setattr(owner, 'pending_distill_jobs', lambda *_args, **_kwargs: [])
    try:
        snapshot = asyncio.run(persist_fixture_snapshot(backend,
            Observation(session_id='note-failure', client='codex', raw_content=text,
                        content_type='transcript', timestamp=datetime.now(timezone.utc), metadata={}),
            project_name='demo', project_root=str(project), client='codex', session_id='note-failure',
            source_kind='jsonl', source_uri='file:///fictional-note-failure.jsonl', source_text=text))
        result = run_autonomous_distill_batch(backend, project_name='demo', project_root=project,
            config=load_merged_config(project), trigger_id='note-failure', client='codex', provider=provider,
            max_jobs=1, preferred_job_id=snapshot.distill_job_id, notes_dir=tmp_path / 'notes')
        outcome = result['outcomes'][0]
        assert outcome['status'] == 'deferred'
        assert 'Note disk failure' in outcome['error']['message']
        assert [row['call_id'] for row in outcome['provider']['native_attempts']] == ['decide-1', 'verify-2', 'assimilate-3', 'verify-4']
        assert outcome['provider']['total_tokens'] == 1210
        receipt = read_autonomous_receipt(backend.data_dir, project_name='demo', project_root=project)
        # The top-level compatibility provider remains a verified-completion
        # field; the deferred job's paid history is in batch.jobs, not promoted
        # into a successful-completion record.
        assert receipt['provider'] is None
        assert receipt['batch']['jobs'][0]['provider']['total_tokens'] == 1210
        assert receipt['batch']['total_tokens'] == 1210
        assert receipt['batch']['known_usage_subtotal']['total_tokens'] == 1210
        assert len(receipt['batch']['jobs'][0]['provider']['native_attempts']) == 4
        store = backend.structured_store.knowledge_store
        committed = [row.to_dict() for row in asyncio.run(store.list_entries('demo'))]
        assert len(committed) == 1
        monkeypatch.setattr(owner, '_materialize_note', actual_note)

        class NoNewCalls:
            name = 'codex_cli'

            def decide(self, *_args, **_kwargs):
                pytest.fail('Note retry must not dispatch any new model decision')

            verify = assimilate = decide

        async def no_reapply(*_args, **_kwargs):
            pytest.fail('Note retry must not apply already committed knowledge again')

        monkeypatch.setattr(store, 'apply_current_change', no_reapply)
        recovered = run_autonomous_distill_batch(backend, project_name='demo', project_root=project,
            config=load_merged_config(project), trigger_id='note-failure', client='codex', provider=NoNewCalls(),
            max_jobs=1, preferred_job_id=snapshot.distill_job_id, notes_dir=tmp_path / 'notes')
        assert recovered['state'] == 'succeeded', recovered
        assert recovered['outcomes'] == []
        assert [row.to_dict() for row in asyncio.run(store.list_entries('demo'))] == committed
        assert recovered['receipt']['provider']['total_tokens'] == 1210
        assert len(recovered['receipt']['provider']['native_attempts']) == 4
        note = recovered['receipt']['note']
        assert hashlib.sha256(Path(note['path']).read_bytes()).hexdigest() == note['sha256']
    finally:
        asyncio.run(backend.close())


def test_missing_summary_repair_uses_job_bound_note_after_identity_pruning(
    tmp_path: Path,
) -> None:
    from harness_mem.autonomous.worker import _repair_missing_notes
    from harness_mem.session_notes import materialize_session_note

    backend = LocalMemoryBackend(tmp_path / "data")
    asyncio.run(backend.init())
    notes_dir = tmp_path / "notes"
    snapshot = asyncio.run(
        persist_fixture_snapshot(
            backend,
            Observation(
                session_id="pruned-session",
                client="codex",
                raw_content="User: Preserve the historical topic.\nAssistant: Preserved.\n",
                content_type="transcript",
            ),
            project_name="demo",
            project_root=str(tmp_path / "project"),
            client="codex",
            session_id="pruned-session",
            source_kind="jsonl",
            source_uri="file:///pruned-session.jsonl",
            source_text="User: Preserve the historical topic.\nAssistant: Preserved.\n",
        )
    )
    assert snapshot.distill_job_id is not None
    queued = backend.transcript_store.get_distill_job(snapshot.distill_job_id)
    assert queued is not None
    original = queued.model_copy(
        update={
            "status": "completed",
            "phase": "done",
            "semantic_review": {
                "session_summary": (
                    "The immutable Note preserves the historical session topic."
                ),
                "final_user_request": "Preserve the historical topic.",
                "final_outcome": "The topic was preserved.",
                "last_turn_status": "answered",
                "contradictions": [],
                "unfinished_work": [],
                "evidence_status": "answered",
                "promotion_decision": "no_promotion",
            },
            "completed_at": datetime.now(timezone.utc),
        }
    )
    backend.transcript_store._distill._upsert_job_locked(original)
    backend.transcript_store._conn.commit()
    materialize_session_note(original, notes_dir=notes_dir)
    pruned = original.model_copy(
        update={
            "project_root": "",
            "session_id": "",
            "semantic_review": {
                "session_summary": (
                    "The session topic could not be recovered from the available evidence."
                ),
                "last_turn_status": "answered",
                "evidence_status": "answered",
                "promotion_decision": "no_promotion",
                "evidence_state": "source_pruned",
            },
        }
    )
    backend.transcript_store._distill._upsert_job_locked(pruned)
    backend.transcript_store._conn.commit()

    _repair_missing_notes(
        backend,
        project_name="demo",
        project_root=tmp_path / "project",
        notes_dir=notes_dir,
    )

    repaired = backend.transcript_store.get_distill_job(original.id)
    assert repaired is not None
    assert repaired.semantic_review["session_summary"] == (
        "The immutable Note preserves the historical session topic."
    )
    asyncio.run(backend.close())


def test_missing_summary_repair_marks_pruned_job_without_note_unavailable(
    tmp_path: Path,
) -> None:
    from harness_mem.autonomous.worker import _repair_missing_notes

    backend = LocalMemoryBackend(tmp_path / "data")
    asyncio.run(backend.init())
    snapshot = asyncio.run(
        persist_fixture_snapshot(
            backend,
            Observation(
                session_id="missing-note-session",
                client="codex",
                raw_content="User: transient task\nAssistant: done\n",
                content_type="transcript",
            ),
            project_name="demo",
            project_root=str(tmp_path / "project"),
            client="codex",
            session_id="missing-note-session",
            source_kind="jsonl",
            source_uri="file:///missing-note-session.jsonl",
            source_text="User: transient task\nAssistant: done\n",
        )
    )
    assert snapshot.distill_job_id is not None
    queued = backend.transcript_store.get_distill_job(snapshot.distill_job_id)
    assert queued is not None
    pruned = queued.model_copy(
        update={
            "status": "completed",
            "phase": "done",
            "project_root": "",
            "session_id": "",
            "semantic_review": {
                "session_summary": (
                    "The session topic could not be recovered from the available evidence."
                ),
                "last_turn_status": "answered",
                "evidence_status": "not_applicable",
                "promotion_decision": "no_promotion",
                "evidence_state": "source_pruned",
            },
            "completed_at": datetime.now(timezone.utc),
        }
    )
    backend.transcript_store._distill._upsert_job_locked(pruned)
    backend.transcript_store._conn.commit()

    _repair_missing_notes(
        backend,
        project_name="demo",
        project_root=tmp_path / "project",
        notes_dir=tmp_path / "notes",
    )

    repaired = backend.transcript_store.get_distill_job(pruned.id)
    assert repaired is not None
    assert repaired.semantic_review["historical_summary_status"] == "unavailable"
    assert repaired.semantic_review["historical_summary_reason"] == (
        "immutable_note_missing_after_source_pruned"
    )
    assert not (tmp_path / "notes" / ".md").exists()
    asyncio.run(backend.close())
