"""Resume a pre-existing manual selection without ingesting any more source text."""
from __future__ import annotations

import asyncio
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from harness_mem.agent_runtime import agent_backend
from harness_mem.commands import knowledge_writer
from harness_mem.commands.knowledge_pages import handoff
from harness_mem.commands.knowledge_progress import (
    FILE, PREFIX, check, digest, exists, locator, members, note_path, paused, progress, scope,
)
from harness_mem.commands.knowledge_review import Review
from harness_mem.commands.manual_distill import manual_job_guard, prepare_manual_batch
from harness_mem.commands.manual_notes import _compile, _pages, _resume_legacy, acknowledge, reading_page
from harness_mem.commands.note_source import NoteSource, ReviewNeeded, prose
from harness_mem.commands.session_inventory import completed_job_ids, current_entries, resolve_session_scope
from harness_mem.mcp.distill_handlers import tool_prepare_session_distill
from harness_mem.storage.canonical_store import CanonicalStoreRuntime
from harness_mem.storage.manual_batch_store import ManualBatchStore
from harness_mem.storage.transcript_store import TranscriptStore
from harness_mem.transcript_chunking import transcript_source_id


def blocked_by_legacy(root, native, owner, project_root):
    """Check both frozen revisions and an old, not-yet-opened native selection."""
    store = ManualBatchStore(root)
    manifests = store.list_batches(scope="all")
    if project_root:
        manifests += store.list_batches(project_root=str(project_root))
    for manifest in manifests:
        if manifest["state"] != "paused":
            continue
        for selected in manifest["sessions"]:
            key = selected["reference_id"]
            if key in manifest.get("skipped", {}):
                continue
            ref = manifest.get("validated", {}).get(key, selected)
            if ref["client"] != native.client or ref["session_id"] != native.session_id:
                continue
            metadata = ref["source_revision"].startswith("metadata:")
            if not metadata and ref["source_revision"] != f"sha256:{native.native_digest}":
                continue
            name = "metadata-source" if metadata else manifest["project_name"] if manifest["project_root"] else owner
            source = transcript_source_id(client=native.client, session_id=native.session_id,
                                          project_name=name, source_uri=native.source_uri)
            if source == ref["source_id"]:
                return True
            # A moved archive can keep its old canonical locator. Only the
            # verified revision's own aliases may establish that equivalence.
            job_id = manifest["bindings"].get(key)
            if job_id and not job_id.startswith(PREFIX):
                with closing(TranscriptStore(root, read_only=True)) as ledger:
                    revision = ledger.get_revision(ref["source_id"], ref["source_revision"])
                if revision and native.source_uri in {revision.metadata.get("native_source_uri"),
                                                      *revision.metadata.get("native_source_aliases", [])}:
                    return True
    return False


def blocked_by_current(root, job):
    if not (root / FILE).is_file():
        return False
    key = locator(dict(client=job.client, session_id=job.session_id, project_root=job.project_root))
    with progress(root, readonly=True) as db:
        row = exists(db, "aliases") and db.execute("SELECT job FROM aliases WHERE ref=?", (key,)).fetchone()
        return bool(row and paused(db, row["job"]))


def completed(root, job_id, native=None):
    """Recheck the old receipt in place. Never copy its evidence to a new run."""
    if not (root / "transcript_ledger.sqlite").is_file():
        return False
    try:
        with closing(TranscriptStore(root, read_only=True)) as ledger:
            job = ledger.get_distill_job(job_id)
            if not job or job.status != "completed" or not job.completion_disposition:
                return False
            if native is not None:
                revision = ledger.get_revision(job.source_id, job.source_revision)
                if (not revision or revision.raw_sha256 != native.native_digest
                        or (job.client, job.session_id) != (native.client, native.session_id)
                        or native.native_input_digest and revision.metadata.get("native_input_sha256")
                        != native.native_input_digest):
                    return False
            if job.promotion_summary.get("knowledge_only"):
                return verified(root, job)
            jobs = ledger.list_distill_jobs(project_name=job.project_name)
        entries = current_entries(root, None)
        proven, superseded = completed_job_ids(jobs, entries)
        if job.id not in proven:
            return False
        for point in job.promotion_summary.get("points") or []:
            if point.get("disposition") == "confirm":
                ids = point.get("canonical_truth_ids")
                if not ids or any(key not in entries and key not in superseded for key in ids):
                    return False
        handoffs = job.promotion_summary["readback"].get("handoff_ids") or []
        if handoffs:
            with closing(CanonicalStoreRuntime(root, read_only=True)) as store:
                rows = store.list_payloads("task_handoffs", project_name=job.project_name)
            bound = [row for row in rows if row["id"] in handoffs and
                     (row.get("context") or {}).get("distill_job_id") == job.id]
            if {row["id"] for row in bound} != set(handoffs):
                return False
            work = {step for row in bound for step in row.get("next_steps") or [row.get("summary")]}
            if not set(job.semantic_review.get("unfinished_work") or []) <= work:
                return False
        return True
    except (KeyError, ValueError, OSError, sqlite3.Error, TypeError):
        return False


def native_status(root, manifest, reference):
    """A formerly unread member now has one checked, knowledge-only selection."""
    ref = reference["reference_id"]
    batch = manifest["bindings"][ref]
    with progress(root, readonly=True) as db:
        run = scope(db, batch, manifest["project_root"], manifest["project_name"])
        row, = members(db, batch)
        expected = manifest.get("validated", {}).get(ref, reference)
        if (row["ref"] != expected["reference_id"] or row["client"] != reference["client"]
                or bool(run["archived"]) != manifest.get("archived_only", False)):
            raise ValueError("旧批次与续读会话不符。")
        return check(root, row)


def set_native_pause(root, manifest, pause):
    with_native = [key for key in manifest["bindings"].values() if key.startswith(PREFIX)]
    if with_native:
        with progress(root) as db:
            db.executemany("UPDATE runs SET paused=? WHERE id=?", [(pause, key) for key in with_native])


def native_page(root, manifest, reference, retry):
    from harness_mem.distill import Distill
    if native_status(root, manifest, reference) in {"completed", "skipped"}:
        return None
    child = manifest["bindings"][reference["reference_id"]]
    result = Distill(root).open(batch_id=child, retry_failures=retry)
    return {**result, "batch_id": manifest["batch_id"]}


def bind_native(root, manifest, reference, row):
    from harness_mem.distill import Distill
    result = Distill(root).open(sessions=[row], project_root=manifest["project_root"] or None,
                                archived_only=manifest.get("archived_only", False))
    if not result.get("success"):
        return {**result, "batch_id": manifest["batch_id"]}
    validated = {key: row[key] for key in ("client", "session_id", "source_id", "source_revision", "reference_id")}
    ManualBatchStore(root).bind_job(manifest["batch_id"], manifest["project_name"], manifest["project_root"],
                                    reference["reference_id"], result["batch_id"], source_reference=validated)
    if result.get("status") != "completed":
        return {**result, "batch_id": manifest["batch_id"]}


class _FrozenReview(Review):
    """Read an existing checked projection. Only native tools require a live reopen."""
    def __init__(self, source):
        NoteSource.__init__(self, source.backend, source.job)
        self.original = source
        self.transcript = source.transcript
        meta = source.backend.transcript_store.get_revision(self.job.source_id, self.job.source_revision).metadata
        self.native = SimpleNamespace(codex_session_origin=meta.get("codex_session_origin"),
                                      project_roots=meta.get("source_context_roots") or [self.job.project_root])

    @property
    def tool_trace(self):
        return self.original.tool_trace


def verified(root, job):
    try:
        proof = job.semantic_review["_knowledge_receipt"]
        if proof["note"]:
            if sha256(note_path(root, digest(job.id)).read_bytes()).hexdigest() != proof["note"]:
                return False
        return bool(proof["bindings"] or proof["note"]) and knowledge_writer.verify(root, proof["bindings"])
    except (KeyError, TypeError, OSError):
        return False


def finish_receipt(ledger, job):
    proof = job.semantic_review["_knowledge_receipt"]
    operations = {"added": "add", "confirmed": "confirm", "replaced": "replace"}
    points = [{"canonical_truth_ids": [binding["id"]], "disposition": operations[binding["change"]]}
              for binding in proof["bindings"]]
    ledger.record_distill_completion_outcome(
        job.id, disposition="promoted" if points else "no_candidate", reason_codes=[],
        promotion_summary={"knowledge_only": True, "points": points, "readback": {"verified": True}},
        source_cleanup_status="retained")


def _keep(source, notes, decisions, pending, remarks, request):
    """Use the original proposal digest, decision vocabulary and target versions."""
    if not getattr(source.job, "manual_review", None):
        if decisions is not None:
            raise ReviewNeeded("decisions 仅用于接续旧版提名。")
        return notes
    if (notes != source.job.manual_review.get("notes") or not isinstance(decisions, list)
            or len(decisions) != len(notes)):
        raise ReviewNeeded("请提交原批次完整提名和对应 decisions。")
    # After a crash between the knowledge transaction and the old checkpoint,
    # the original target version may already have been replaced. Reconstruct
    # the exact submitted selection and accept only the committed request hash.
    key = "distill:" + sha256(digest(source.job.id).encode()).hexdigest()
    with closing(CanonicalStoreRuntime(source.backend.data_dir, read_only=True)) as db:
        prior = db.payload_transaction_result(key)
    if prior:
        selected = {row["id"]: row for row in decisions
                    if isinstance(row, dict) and isinstance(row.get("id"), str)}
        kept = []
        for note, row in zip(notes, source.job.manual_review["candidates"]):
            decision = selected.get(row["id"], {})
            action, why = decision.get("action"), prose(decision.get("why"), "why")
            if action in ("decision", "fact", "history"):
                kept.append(dict(note, topic=row["topic"]))
            elif action == "note":
                remarks.append(f"{row['title']}。{row['text']}（{why}）")
            elif action == "pending":
                pending.append(f"{row['title']}。{why}")
        if prior["knowledge"]["request"] != digest([source.job.project_name, kept, request]):
            raise ReviewNeeded("本次提交与已写入的旧提名不符。")
        return kept
    store = source.backend.structured_store.knowledge_store
    entries = {}
    points = []
    for item in notes:
        owner = item.get("owner", source.job.project_name)
        if owner not in entries:
            entries[owner] = asyncio.run(store.list_owned_entries(owner))
        points.append(_compile(source, entries[owner], item))
    kept = _resume_legacy(source.job, notes, points, decisions, pending, remarks)
    return [dict(note, topic=point["topic_path"]) for note, point in zip(notes, points) if point in kept]


def _save(source, index, batch, notes, *, outcome, pending, conflicts, session_notes, decisions):
    job, root, ledger = source.job, source.backend.data_dir, source.backend.transcript_store
    if not all(isinstance(items, list) for items in (notes, pending, conflicts, session_notes)):
        raise ReviewNeeded("notes、pending、conflicts 和 session_notes 需要列表。")
    inputs = [notes, outcome, pending, conflicts]
    if decisions is not None:
        inputs.append(decisions)
    if session_notes:
        inputs.append({"session_notes": session_notes})
    request = sha256(json.dumps(inputs, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    rows, remaining = _pages(source)
    if len(remaining) > 1 or index != rows[-1].chunk_index:
        raise ValueError("请先读完剩余页，再保存整场会话。")
    if job.status == "completed":
        if job.semantic_review.get("_authored_digest") != request:
            raise ValueError("该会话已整理，新的内容与上次提交不同。")
        if "_knowledge_receipt" not in job.semantic_review:
            from harness_mem.commands.distill_result import current_distill_result
            result = asyncio.run(current_distill_result(source.backend, job))
        else:
            if not verified(root, job):
                raise ValueError("旧批次的知识或交接已不可读。")
            if not job.completion_disposition:
                finish_receipt(ledger, job)
            proof = job.semantic_review["_knowledge_receipt"]
            result = knowledge_writer.replay(root, proof["bindings"])
            if not result.get("success"):
                return result
            result.update(note={"path": str(note_path(root, digest(job.id)))} if proof["note"] else None,
                          unfinished_work=job.semantic_review["unfinished_work"])
        return {**result, "success": True, "batch_id": batch, "idempotent_replay": True, "replay": True}
    pending, remarks = list(pending), list(session_notes)
    selected = _keep(source, notes, decisions, pending, remarks, request)
    if not (selected or outcome or pending or conflicts or remarks):
        raise ReviewNeeded("本次不保存知识，请用 outcome 简述原因。")
    for value in [*pending, *remarks, *conflicts, *([outcome] if outcome is not None else [])]:
        knowledge_writer._clean(value, "handoff", job.session_id)
    key = digest(job.id)
    if reason := manual_job_guard(source.backend, job, batch_id=batch):
        raise ValueError(reason)
    result = knowledge_writer.submit(root, job.project_name, selected, transaction_id=key,
                                     session_id=job.session_id, request_digest=request, validate=source.validate)
    if not result.get("success"):
        return result
    extra = handoff(root, key, outcome=outcome, pending=pending, conflicts=conflicts,
                    session_notes=remarks, saved=result["saved"])
    proof = {"bindings": result.pop("bindings"),
             "note": sha256(note_path(root, key).read_bytes()).hexdigest() if extra["note"] else None}
    acknowledge(source, index, last=True)
    sealed = ledger.finalize_distill_job(job.id, semantic_review={
        "_authored_digest": request, "_knowledge_receipt": proof,
        "session_summary": "旧批次已按最终知识和会话交接分开整理。",
        "final_user_request": "", "final_outcome": outcome or "", "last_turn_status": "unknown",
        "contradictions": conflicts, "unfinished_work": pending, "evidence_status": "answered",
        "promotion_decision": "promote" if selected else "no_promotion"})
    if sealed.status != "completed" or sealed.semantic_review.get("_authored_digest") != request:
        raise ValueError("旧批次进度已变化。")
    finish_receipt(ledger, sealed)
    return dict(result, **extra, batch_id=batch, status="completed", replay=result["idempotent_replay"])


class Resume:
    def __init__(self, data_dir):
        from harness_mem.distill import LegacyDistill
        self.data_dir = Path(data_dir)
        legacy = LegacyDistill(self.data_dir)
        self.sessions = legacy.sessions
        self._legacy = legacy

    def advance(self, page, *, note=None):
        result = self._legacy.advance(page, note=note)
        return dict(result, content=result["text"])

    def find(self, page, query, *, where="conversation", offset=0):
        result = self._legacy.find(page, query, where=where, offset=offset)
        if where != "knowledge" and result.get("success"):
            result["passage"] = "\n\n".join(value for row in result["matches"]
                                            for key, value in row.items() if key in {"user", "assistant", "call", "result"})
        return result

    def open(self, *, batch_id, sessions=None, project_root=None, archived_only=False, pause=False,
             continue_batch=False, retry_failures=False):
        from harness_mem.distill import _manual_job
        if not batch_id or sessions is not None:
            raise ValueError("旧批次只能用原 batch_id 接续。")
        try:
            project, root = resolve_session_scope(self.data_dir, project_root=project_root, batch_id=batch_id)
        except (ValueError, OSError) as exc:
            return dict(success=False, error=str(exc))
        with agent_backend(self.data_dir) as backend:
            result = prepare_manual_batch(
                backend, project_name=project, project_root=root, batch_id=batch_id, sessions=None,
                archived_only=archived_only, pause=pause, continue_batch=continue_batch, retry_failures=retry_failures,
                prepare=tool_prepare_session_distill, prepare_options={"_manual_pages": True, "evidence_mode": "raw"},
                knowledge_only=True)
            if not result.get("success") or not result.get("distill_job_id") or result.get("paused"):
                return result
            job = _manual_job(backend, result["distill_job_id"], batch_id)
            page = reading_page(NoteSource(backend, job), batch_id)
            return dict(page, content=page["text"])

    def save(self, page, notes, *, outcome=None, pending=None, conflicts=None, session_notes=None, decisions=None):
        from harness_mem.distill import _page
        with agent_backend(self.data_dir) as backend:
            source, index, batch = _page(backend, page)
            try:
                return _save(_FrozenReview(source), index, batch, notes, outcome=outcome,
                             pending=[] if pending is None else pending, conflicts=[] if conflicts is None else conflicts,
                             session_notes=[] if session_notes is None else session_notes, decisions=decisions)
            except ReviewNeeded as error:
                return {"success": False, "error": "needs_review", "issues": [error.issue]}
