"""Read and check one native revision in memory. New archive batches use an ephemeral review packet."""
from __future__ import annotations

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import uuid

from harness_mem.adapters.source_inspection import normalized_root
from harness_mem.commands import knowledge_gate, knowledge_packet, knowledge_points, knowledge_writer
from harness_mem.commands.knowledge_progress import (
    PREFIX, UNRESOLVED, check, digest, locator, members, note_path, old_members, paused, progress,
    review_pending, scope, version_key,
)
from harness_mem.commands.knowledge_review import Review
from harness_mem.commands.note_source import ReviewNeeded
from harness_mem.commands.session_inventory import collect_session_inventory, resolve_session_scope, session_reference

PAGE_CHARS = 24000
# A batch keeps its original reading contract across upgrades and restarts.
_PACKET = PREFIX + "packet1-"
_CHANGED = "source revision changed, unavailable, or outside project"
_KEYS = ("client", "session_id", "source_id", "source_revision")


def _selection(root, sessions, project_root, archived):
    device = {item.get("scope") == "all" for item in sessions}
    if len(device) != 1 or (True in device and project_root):
        raise ValueError("session outside selected project")
    name, workspace = ("global", None) if True in device else resolve_session_scope(
        root, sessions=sessions, project_root=project_root)
    for item in sessions:
        if (any(not item.get(k) for k in _KEYS)
                or session_reference(*(item[k] for k in _KEYS))["reference_id"] != item.get("reference_id")
                or (workspace and normalized_root(item.get("project_root", "")) != normalized_root(workspace))):
            raise ValueError(_CHANGED)
    inventory = collect_session_inventory(
        root, project_root=workspace, project_name=name, clients=sorted({s["client"] for s in sessions}),
        selected_sessions=sessions, archived_only=archived)
    if archived and any(issue.get("client") == "codex" and issue.get("reason") == "source_scan_failed"
                        for issue in inventory.issues):
        raise ReviewNeeded("无法核对 Codex 当前归档索引（如 state_5.sqlite），请修复后继续原批次。")
    verified = []
    for item in sessions:
        matches = [row for row in inventory.rows if row.get("origin") == "native"
                   and item["reference_id"] in (row["reference_id"], row.get("metadata_reference_id"))]
        if len(matches) != 1 or matches[0]["ownership"] not in ("source", "project"):
            for issue in inventory.issues:
                if (issue.get("session_id") == item["session_id"] and issue.get("client") == item["client"]):
                    raise ValueError(f"{_CHANGED} ({issue['reason']})")
            raise ValueError(_CHANGED)
        row, = matches
        native = inventory.native.get(row["reference_id"])
        if not native or native.readability not in ("readable", "empty_source", "empty_draft"):
            raise ValueError(f"{_CHANGED} ({row['readability']})")
        # A time stamp identifies a selection, never a completed conversation.
        key = version_key(native, row["project_root"])
        verified.append((item["reference_id"], row, native, key))
    return name, normalized_root(workspace) if workspace else "", verified


def _selector(row):
    return {k: row[k] for k in (*_KEYS, "scope", "project_root", "project_name",
                                "reference_id", "metadata_reference_id") if k in row}


def _register(root, db, batch, selection, archived):
    name, workspace, verified = selection
    db.execute("INSERT INTO runs(id,root,project,archived) VALUES(?,?,?,?)", (batch, workspace, name, archived))
    for ref, row, native, job in verified:
        owner = row["project_name"]
        if location := row["project_root"]:
            db.execute("INSERT OR IGNORE INTO namespaces VALUES(?,?)", (location, owner))
            if not db.execute("SELECT 1 FROM namespaces WHERE root=? AND project=?", (location, owner)).fetchone():
                raise ValueError("workspace already has a different knowledge owner")
        selector = _selector(row)
        if archived:
            previous = db.execute("""SELECT w.* FROM aliases a JOIN work w ON w.job=a.job
                                     WHERE a.ref=? AND w.project=?""", (locator(row), owner)).fetchone()
            if previous and previous["pending"]:
                prior_ids = json.loads(previous["pending"]).get("prior_ids", [])
            elif previous and previous["job"] != job and check(root, previous) in {"completed", "skipped"}:
                proof = json.loads(previous["receipt"])
                prior_ids = [b["id"] for b in proof["bindings"] if b["project"] == owner]
                prior_ids.extend(proof.get("prior_ids", []))
            else:
                prior_ids = []
            if prior_ids:
                selector["prior_ids"] = sorted(set(prior_ids))
        db.execute("INSERT OR IGNORE INTO work(job,project,pending) VALUES(?,?,?)",
                   (job, owner, json.dumps(selector)))
        if archived and db.execute("SELECT changes()").fetchone()[0]:
            from harness_mem.commands.archive_cleanup import bind
            bind(db, native, job)
        current = db.execute("SELECT pending FROM work WHERE job=?", (job,)).fetchone()[0]
        if current and row.get("job_id") and row["processing"] == "completed":
            from harness_mem.commands.knowledge_legacy import completed
            if completed(root, row["job_id"], native):
                proof = dict(job=job, state="completed", legacy_job=row["job_id"], note=None, bindings=[])
                db.execute("UPDATE work SET pending=NULL,hints='[]',state='completed',receipt=? WHERE job=?",
                           (json.dumps(proof), job))
                current = None
        if current and json.loads(current).get("scope") == selector.get("scope") and not paused(db, job):
            db.execute("UPDATE work SET pending=? WHERE job=?", (json.dumps(selector), job))
        db.execute("INSERT OR IGNORE INTO selections VALUES(?,?,?,?)", (batch, ref, job, native.client))
        for alias in {ref, row["metadata_reference_id"], row["reference_id"], locator(row)}:
            db.execute("INSERT OR REPLACE INTO aliases VALUES(?,?)", (alias, job))


def _read(root, row, archived):
    selector = json.loads(row["pending"])
    _, _, verified = _selection(root, [selector], None, archived)
    _, current, native, job = verified[0]
    if (job != row["job"] or current["metadata_reference_id"] != selector["metadata_reference_id"]
            or current["project_name"] != row["project"]):
        raise ValueError(_CHANGED)
    if current.get("job_id") and current["processing"] == "completed":
        from harness_mem.commands.knowledge_legacy import completed
        if completed(root, current["job_id"], native):
            raise ValueError("stale page，旧批次已完成，请重新选择核对。")
    reviewed = Review(native, row["project"], current["project_root"])
    if archived and native.review_finals:
        reviewed.messages = [(i, "assistant", 1, body)
                             for i, body in enumerate(native.review_finals, 1)]
    return reviewed


def _blocked(root, review):
    from harness_mem.commands.knowledge_legacy import blocked_by_legacy
    return blocked_by_legacy(root, review.native, review.job.project_name, review.job.project_root)


def _display(root, batch, row, review, *, enrich=True, covered=(), expanded=False):
    native = review.native
    pos = row["pos"]
    ref = json.loads(row["pending"])["metadata_reference_id"]
    packet = dict(success=True, batch_id=batch, project=row["project"], session=native.session_id,
                  reading_notes=json.loads(row["hints"]))
    if batch.startswith(_PACKET) and (native.readability == "readable" or native.review_finals):
        view = knowledge_packet.build(review, expanded=expanded)
        packet["origin"] = (native.codex_session_origin or {}).get("kind", "unknown")
        if row["receipt"]:
            partial = json.loads(row["receipt"])
            view["retry"] = dict(rejected=partial["rejected"], saved=row["saved"], attempt=partial["attempt"])
            if partial.get("retry_candidates"):
                view["retry"]["candidates"] = partial["retry_candidates"]
            if partial.get("review_messages"):
                view["retry"]["review_messages"] = partial["review_messages"]
        text = view["content"]
        stamp = ("full-" if view.get("expanded") else "") + digest([batch, ref, view])
        packet.update(view, mode="packet", text=text, last=True, number=1, total=1,
                      total_chars=len(text), offset=0)
        packet["audit"] = knowledge_packet.audit(review, view, covered)
        packet["review_points"] = knowledge_points.points(review, row["job"])
        if enrich:
            from harness_mem.commands.knowledge_questions import questions
            packet["decision_hints"] = knowledge_points.hints(review)
            packet["review_questions"] = questions(review)
    else:
        body = native.text
        if native.client == "cursor" and native.captured_bytes:
            body = native.captured_bytes.decode("utf-8")
        text = body[pos:pos + PAGE_CHARS]
        total = max(1, (len(body) + PAGE_CHARS - 1) // PAGE_CHARS)
        stamp = digest([batch, ref, text])
        packet.update(content=text, text=text, offset=pos, total_chars=len(body),
                      last=pos + len(text) >= len(body), number=pos // PAGE_CHARS + 1, total=total)
    packet["page"] = f"{batch}:{row['job']}:{pos}:{stamp}"
    if enrich and (not pos or packet["last"]):
        try:
            related = knowledge_writer.related(root, row["project"], native.text or text, automatic=True)
            packet["related"] = related["matches"]
            if related.get("more") is not None:
                packet["related_truncated"] = True
        except ValueError as exc:
            if "explicit migration" not in str(exc):
                raise
            packet.update(related=[], warning="legacy_migration_required")
    return packet


def handoff(root, job, *, outcome, pending, conflicts, session_notes, saved):
    """Keep explicitly requested session remarks and pending work outside knowledge."""
    result = dict(organization_status="partial" if pending or conflicts else "completed",
                  unfinished_work=pending, conflicts=conflicts, note=None)
    if outcome or pending or conflicts or session_notes:
        path = note_path(root, job)
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = ["# 会话备注", *session_notes, "## 最终结果"]
        if outcome:
            lines.append(outcome)
        if not saved:
            lines.append("本次未新增或替换长期记忆。")
        lines.extend(["## 待办", *pending, "## 待核对", *conflicts])
        body = ("\n".join(lines) + "\n").encode()
        tmp = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
        try:
            tmp.write_bytes(body)
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
        if path.read_bytes() != body:
            raise OSError("handoff readback failed")
        result["note"] = {"path": str(path)}
    return result


def _finish(root, db, row, token, request, review, notes, *, outcome, pending, conflicts,
            session_notes, decisions, allowed_owners=(), cross_project=False, skip_reason=None,
            approval=None, prior_ids=frozenset(), dispositions=None, page=None, inspected=None):
    if decisions is not None:
        raise ReviewNeeded("decisions 仅用于接续旧版提名。")
    if not all(isinstance(items, list) for items in (notes, pending, conflicts, session_notes)):
        raise ValueError("provide lists of notes, pending, conflicts and session_notes")
    if not (notes or outcome or session_notes or pending or conflicts):
        raise ReviewNeeded("本次不保存知识，请用 outcome 简述原因。")
    sid = review.native.session_id
    if outcome is not None:
        outcome = knowledge_writer._clean(outcome, "outcome", sid)
    for group in (pending, conflicts, session_notes):
        for value in group:
            knowledge_writer._clean(value, "handoff", sid)
    packet = token.startswith(_PACKET)
    if skip_reason is not None and (notes or not packet or skip_reason not in knowledge_gate.SKIP_REASONS):
        raise ReviewNeeded("skip_reason 仅用于无新增的归档复审，请选用支持的原因。")
    prior = json.loads(row["receipt"]) if row["receipt"] else {}
    attempt = prior.get("attempt", 0)
    previous = prior.get("bindings", [])
    if dispositions is not None and not packet:
        raise ReviewNeeded("逐项核对仅支持归档整理包。")
    points = {}
    if packet and page is not None:
        submitted = {knowledge_gate.candidate_id(row["job"], n, row["project"]) for n in notes}
        points, uncovered = knowledge_points.reconcile(page, approval or {}, submitted, prior,
                                                      dispositions=dispositions, skip_reason=skip_reason)
        if uncovered:
            if knowledge_gate.already_committed(root, row):
                return dict(success=False, error="different_committed_request")
            return dict(success=False, error="needs_review", uncovered=uncovered,
                        issues=[dict(reason="仍有未处理的决定或遗漏的候选，请补审或逐项说明不采用原因。", verdict="PARTIAL")])
    # Explicit handoffs must survive a partial retry. They never enter the knowledge store.
    if prior:
        pending = list(dict.fromkeys(prior.get("pending", []) + pending))
        conflicts = list(dict.fromkeys(prior.get("conflicts", []) + conflicts))
        session_notes = list(dict.fromkeys(prior.get("session_notes", []) + session_notes))
    if previous and not knowledge_writer.verify(root, previous):
        raise ReviewNeeded("上次已写入的知识无法核实，保留原件。")
    key = row["job"] if not attempt else f"{row['job']}:{attempt}"
    result = knowledge_writer.submit(root, row["project"], notes, transaction_id=key, packet=packet,
                                     request_digest=request, session_id=sid, allowed_owners=allowed_owners,
                                     cross_project=cross_project, prior_ids=prior_ids, inspection=inspected,
                                     validate=knowledge_gate.validator(review, approval or {}) if packet else review.validate)
    if packet:
        for issue in result.get("issues", []):
            if "note" in issue:
                item = notes[issue["note"] - 1]
                issue.update(candidate_id=knowledge_gate.candidate_id(row["job"], item, row["project"]),
                             verdict=knowledge_writer.verdict(issue))
    if not result.get("success"):
        return result
    bindings = result.pop("bindings")
    saved = row["saved"] + result["saved"]
    verdicts = knowledge_gate.final_decisions(
        prior.get("verdicts", {}), approval or {}, row["job"], row["project"], notes,
        {i["note"]: i["verdict"] for i in result.get("issues", [])})
    # A completed review may return both useful knowledge and unrelated gaps.
    # Only actual write failures remain on this page for transaction recovery.
    inspected = result.pop("inspection", inspected)
    independent = prior.get("independent")
    if inspected:
        declined = inspected["declined"]
        retained = {knowledge_gate.candidate_id(row["job"], n, row["project"])
                    for i, n in enumerate(notes, 1) if str(i) not in declined}
        links = (approval or {}).get("point_links", {})
        covered = {p for k in retained for p in links.get(k, ())}
        for i, code in declined.items():
            candidate = knowledge_gate.candidate_id(row["job"], notes[int(i) - 1], row["project"])
            for point in links.get(candidate, ()):
                if point not in covered:
                    points[point] = code if code in ("duplicate", "transient") else "unverified"
        independent = dict(checked=len(bindings) + (independent or {}).get("checked", 0),
                           reviewed=inspected["reviewed"] + (independent or {}).get("reviewed", 0),
                           seal=inspected["seal"], missing=inspected["missing"])
        if declined or inspected["missing"]:
            result["independent"] = dict(retained=len(bindings), declined=declined,
                                         review_messages=inspected["missing"])
        if declined:
            failures = [x for x in result.pop("issues", []) if str(x["note"]) not in declined]
            result.pop("partial_count", None)
            if failures:
                result.update(issues=failures, partial_count=len(failures))
    if result.get("issues"):
        db.execute("UPDATE packet_checks SET review='{}' WHERE job=?", (row["job"],))
        # Keep stable identities on reorder and the ordinal for older clients.
        rejected = [issue["note"] for issue in result["issues"]]
        retry_candidates = [{k: issue[k] for k in ("note", "candidate_id", "verdict")} for issue in result["issues"]]
        for issue in retry_candidates:
            for point in approval.get("point_links", {}).get(issue["candidate_id"], []):
                points.pop(point, None)
        partial = dict(attempt=attempt + 1, bindings=previous + bindings, last=bindings, rejected=rejected, verdicts=verdicts,
                       pending=pending, conflicts=conflicts, session_notes=session_notes, retry_candidates=retry_candidates,
                       points=points)
        if independent:
            partial["independent"] = independent
        db.execute("UPDATE work SET token=?, request=?, receipt=?, saved=? WHERE job=?",
                   (digest(token), request, json.dumps(partial), saved, row["job"]))
        return dict(result, status="pending", organization_status="partial", batch_id=token.split(":")[0],
                    replay=result["idempotent_replay"], unfinished_work=rejected)
    db.execute("DELETE FROM packet_checks WHERE job=?", (row["job"],))
    extra = handoff(root, row["job"], outcome=outcome if not packet or session_notes or pending or conflicts else None,
                    pending=pending, conflicts=conflicts, session_notes=session_notes, saved=saved)
    state = "completed" if bindings or previous else "skipped"
    proof = dict(job=row["job"], state=state, bindings=previous + bindings, explicit_notes=bool(session_notes),
                 skip_verified=packet and state == "skipped" and not extra["note"], pending=len(pending), conflicts=len(conflicts),
                 note=sha256(note_path(root, row["job"]).read_bytes()).hexdigest() if extra["note"] else None)
    if packet:
        proof["review"] = ("assistant_only" if review.native.review_finals else
                           "dialogue" if review.native.readability == "readable" else review.native.readability)
        proof["verdicts"] = verdicts
        proof["points"] = points
        proof["attempt"] = attempt
        if independent:
            proof["independent"] = independent
            if review_pending(proof):
                result["review_status"] = "needs_attention"
        if prior_ids:
            proof["prior_ids"] = sorted(prior_ids)
        if not notes:
            unresolved = pending or conflicts or review_pending(proof)
            proof["skip_reason"] = skip_reason or ("unverified" if unresolved else "no_change")
    if previous:
        proof["last"] = bindings
    db.execute("""UPDATE work SET pending=NULL, hints='[]', state=?, token=?, request=?, receipt=?, saved=?
                  WHERE job=?""", (state, digest(token), request, json.dumps(proof), saved, row["job"]))
    return dict(result, **extra, status=state, batch_id=token.split(":")[0], replay=result["idempotent_replay"])


def _summary(root, batch, rows):
    pending, conflicts = [], []
    counts, changes, coverage, verdicts, skips, points = (Counter() for _ in range(6))
    for row in rows:
        proof = json.loads(row["receipt"])
        counts[row["state"]] += 1
        coverage[proof.get("review", "earlier_review")] += 1
        changes.update(b["change"] for b in proof["bindings"])
        verdicts.update(proof.get("verdicts", {}).values())
        points.update(proof.get("points", {}).values())
        if proof.get("skip_reason"):
            skips[proof["skip_reason"]] += 1
        if proof["note"]:
            lines = note_path(root, row["job"]).read_text(encoding="utf8").splitlines()
            boundary = len(lines) - 1 - proof["conflicts"]
            start = boundary - 1 - proof["pending"]
            pending.extend(lines[start + 1:boundary])
            conflicts.extend(lines[boundary + 1:])
    return dict(success=True, batch_id=batch, status="completed", sessions=len(rows),
                review_summary=dict(sessions=dict(counts), knowledge=dict(changes), coverage=dict(coverage),
                                    verdicts=dict(verdicts), skip_reasons=dict(skips), points=dict(points)),
                progress={"completed": len(rows)}, saved=sum(r["saved"] for r in rows),
                organization_status="partial" if pending or conflicts else "completed",
                unfinished_work=pending, conflicts=conflicts, knowledge_changes=[], readback_verified=True)


def _final_review(root, batch, rows, *, cross_project=False, detail=False):
    """Completion must include an independent pass over the actual committed versions."""
    report = _summary(root, batch, rows)
    proofs = [json.loads(row["receipt"]) for row in rows]
    reviews = [p["independent"] for p in proofs if p.get("independent")]
    if reviews:
        report["review_summary"]["independent"] = dict(sessions=len(reviews),
                                                       candidates=sum(r["checked"] for r in reviews),
                                                       reviewed=sum(r.get("reviewed", r["checked"]) for r in reviews),
                                                       missing=sum(len(r.get("missing", [])) for r in reviews))
    bindings = [b for proof in proofs for b in proof["bindings"]]
    entries = knowledge_writer.review_saved(root, bindings, cross_project=cross_project) if bindings else []
    flags = Counter(issue for item in entries for issue in item["attention"])
    if report["unfinished_work"] or report["conflicts"]:
        flags["open_items"] = len(report["unfinished_work"]) + len(report["conflicts"])
    for proof in proofs:
        if review_pending(proof):
            flags["unverified"] += 1
    report["review_summary"]["attention"] = dict(flags)
    report["review_status"] = "needs_attention" if flags else "passed"
    if detail:
        report["entries"] = entries
        report["flagged"] = sum(bool(item["attention"]) for item in entries)
        report["decisions"] = [
            dict(reference_id=row["ref"], status=row["state"], skip_reason=proof.get("skip_reason"),
                 candidates=proof.get("verdicts", {}), points=proof.get("points", {}),
                 **({"review_messages": proof["independent"]["missing"]}
                    if proof.get("independent", {}).get("missing") else {})) for row, proof in zip(rows, proofs)]
    return report


def check_work(root, batch, *, cross_project=False):
    """Inspect committed entries, including later replacements, without replaying a write."""
    if not isinstance(batch, str) or not batch.startswith(PREFIX):
        raise ValueError("请使用知识整理批次号。")
    with progress(root, readonly=True) as db:
        run = scope(db, batch)
        rows = members(db, batch)
    states = Counter(check(root, row) for row in rows)
    if states["pending"] or states["needs_verification"]:
        return dict(success=False, status="incomplete", sessions=dict(states), readback_verified=False)
    return _final_review(root, batch, rows, cross_project=cross_project or not run["root"], detail=True)


def _upgrade(root, db, batch, project_root):
    """Pre-fix checkpoints lack proof of completion and cannot certify any writes."""
    old = old_members(db, batch, project_root)
    if any(not x["pending"] for x in old):
        raise ValueError("unverified old batch, reselect native sessions")
    selection = _selection(root, [json.loads(x["pending"]) for x in old], project_root, False)
    _register(root, db, batch, selection, False)
    db.execute("UPDATE runs SET paused=? WHERE id=?", (old[0]["paused"], batch))


def _revisit(root, db, run, rows):
    """Reopen only inconclusive results. Verify every selected native version before resetting progress."""
    targets = {}
    for row in rows:
        if row["pending"]:
            continue
        proof = json.loads(row["receipt"])
        if not review_pending(proof):
            continue
        if paused(db, row["job"]) or db.execute(
                "SELECT 1 FROM cleanup WHERE job=? AND token IS NOT NULL", (row["job"],)).fetchone():
            raise ValueError("batch paused or cleanup in progress")
        targets[row["job"]] = proof
    if not targets:
        return
    workspace = Path(run["root"]) if run["root"] else None
    inventory = collect_session_inventory(
        root, project_root=workspace, project_name=run["project"], lightweight=True, archived_only=True,
        clients=sorted({r["client"] for r in rows if r["job"] in targets}))
    aliases = {r["ref"]: r["job"] for r in db.execute(
        "SELECT a.* FROM aliases a JOIN selections s ON s.job=a.job WHERE s.batch=?", (run["id"],))
        if r["job"] in targets}
    selected = [r for r in inventory.rows if r.get("origin") == "native" and
                (r["reference_id"] in aliases or locator(r) in aliases)]
    if len(selected) != len(targets):
        raise ValueError(_CHANGED)
    _, _, verified = _selection(root, selected, workspace, True)
    if {item[3] for item in verified} != targets.keys():
        raise ValueError(_CHANGED)
    for _, current, _, job in verified:
        proof = targets[job]
        selector = _selector(current)
        if proof.get("prior_ids"):
            selector["prior_ids"] = proof["prior_ids"]
        # A fresh attempt cannot replay the previous transaction or approval.
        partial = dict(attempt=proof.get("attempt", 0) + 1, bindings=proof["bindings"], last=[], rejected=[],
                       points=proof.get("points", {}), verdicts={k: v for k, v in proof.get("verdicts", {}).items()
                                                               if v not in UNRESOLVED})
        if proof.get("independent"):
            partial["independent"] = proof["independent"]
            partial["review_messages"] = proof["independent"].get("missing", [])
        if proof["note"]:
            lines = note_path(root, job).read_text(encoding="utf8").splitlines()
            boundary = len(lines) - 1 - proof["conflicts"]
            start = boundary - 1 - proof["pending"]
            partial.update(pending=lines[start + 1:boundary], conflicts=lines[boundary + 1:],
                           session_notes=lines[1:lines.index("## 最终结果")])
        db.execute("""UPDATE work SET pending=?,state='pending',pos=0,token=NULL,request=NULL,receipt=?
                      WHERE job=?""", (json.dumps(selector), json.dumps(partial), job))
        db.execute("DELETE FROM packet_checks WHERE job=?", (job,))


def open_batch(agent, sessions, batch, project_root, archived_only, pause, resume, retry):
    if bool(sessions) == bool(batch) or (pause and resume):
        raise ValueError("provide a session selection or one existing batch and one action")
    root = agent.data_dir
    with progress(root) as db:
        if sessions:
            batch = (_PACKET if archived_only else PREFIX) + uuid.uuid4().hex
            _register(root, db, batch, _selection(root, sessions, project_root, archived_only), archived_only)
        elif not db.execute("SELECT 1 FROM runs WHERE id=?", (batch,)).fetchone():
            _upgrade(root, db, batch, project_root)
        run = scope(db, batch, project_root)
        if pause or resume:
            db.execute("UPDATE runs SET paused=? WHERE id=?", (int(pause), batch))
        if pause or (run["paused"] and not resume):
            return dict(success=True, batch_id=batch, paused=True)
        rows = members(db, batch)
        if run["stopped"] and (not retry or run["stopped"] != "needs_verification"):
            return dict(success=False, batch_id=batch, error="batch_stopped", reason=run["stopped"])
        if any(check(root, r) == "needs_verification" for r in rows):
            db.execute("UPDATE runs SET stopped='needs_verification' WHERE id=?", (batch,))
            return dict(success=False, batch_id=batch, error="batch_stopped", reason="needs_verification")
        if run["stopped"]:
            db.execute("UPDATE runs SET stopped=NULL WHERE id=?", (batch,))
        if retry and batch.startswith(_PACKET):
            _revisit(root, db, run, rows)
            rows = members(db, batch)
        for row in rows:
            if not row["pending"]:
                continue
            if paused(db, row["job"]):
                return dict(success=False, batch_id=batch, error="batch_paused")
            review = _read(root, row, run["archived"])
            if _blocked(root, review):
                return dict(success=False, batch_id=batch, error="batch_paused")
            covered, _ = knowledge_gate.checkpoint(db, row["job"])
            page = _display(root, batch, row, review, covered=covered, expanded=getattr(agent, "_background", False))
            if review.native.readability == "readable" or page.get("mode") == "packet":
                return page
            kwargs = dict(outcome=review.native.readability, pending=[], conflicts=[], session_notes=[], decisions=None)
            result = _finish(root, db, row, page["page"], digest(kwargs), review, [], **kwargs)
            if not result["success"]:
                return result
        completed = members(db, batch)
        if batch.startswith(_PACKET):
            return _final_review(root, batch, completed,
                                 cross_project=not run["root"] and not getattr(agent, "_background", False))
        return _summary(root, batch, completed)


def action(agent, token, *, advance=False, note=None, query=None, where="conversation", offset=0, interval=None,
           preview=False, chunk=False, questions=False, inspect_only=False, inspected=None, **submission):
    batch, job, pos, _ = token.split(":")
    root = agent.data_dir
    with progress(root) as db:
        run = scope(db, batch)
        rows = members(db, batch)
        row = next((r for r in rows if r["job"] == job), None)
        if not row:
            raise ValueError("此页不属于当前批次")
        if paused(db, job):
            raise ValueError("batch paused")
        if run["stopped"]:
            raise ValueError("batch stopped")
        request = digest(submission)
        if not row["pending"]:
            if row["token"] != digest(token) or check(root, row) == "needs_verification":
                raise ValueError("stale page")
            if query is not None and where == "knowledge":
                return dict(success=True, **knowledge_writer.related(root, row["project"], query, offset=offset))
            if preview or chunk or advance or questions or interval is not None or query is not None or row["request"] != request:
                raise ValueError("stale page，新的内容与上次提交不同")
            receipt = json.loads(row["receipt"])
            summary = _summary(root, batch, [row])
            proof = receipt.get("last", receipt["bindings"])
            result = knowledge_writer.replay(root, proof)
            if not result["success"]:
                return result
            return dict(result, batch_id=batch, status=row["state"], replay=True,
                        note={"path": str(note_path(root, job))} if receipt["note"] else None,
                        unfinished_work=summary["unfinished_work"], conflicts=summary["conflicts"],
                        organization_status=summary["organization_status"])
        if int(pos) != row["pos"] or next(r for r in rows if r["pending"])["job"] != job:
            raise ValueError("stale page，进度已变化")
        review = _read(root, row, run["archived"])
        if _blocked(root, review):
            raise ValueError("batch paused")
        covered, approval = knowledge_gate.checkpoint(db, job)
        background = getattr(agent, "_background", False)
        page = _display(root, batch, row, review, enrich=False, covered=covered,
                        expanded=background and token.rsplit(":", 1)[1].startswith("full-"))
        if page["page"] != token:
            if (row["receipt"] and not preview and not chunk and not advance and interval is None and query is None
                    and row["token"] == digest(token) and row["request"] == request):
                partial = json.loads(row["receipt"])
                result = knowledge_writer.replay(root, partial["last"])
                if result["success"]:
                    rejected = partial.get("retry_candidates") or [dict(note=i) for i in partial["rejected"]]
                    result.update(status="pending", organization_status="partial", batch_id=batch, replay=True,
                                  issues=[dict(item, reason="请重新核对未提交条目。") for item in rejected],
                                  partial_count=len(partial["rejected"]), unfinished_work=partial["rejected"])
                return result
            raise ValueError(_CHANGED)
        if questions:
            from harness_mem.commands.knowledge_questions import questions as prompts
            if page.get("mode") != "packet":
                raise ValueError("仅归档整理包支持复核问题。")
            return prompts(review, offset)
        if interval is not None or chunk:
            if page.get("mode") != "packet":
                raise ValueError("连续回读仅支持 Packet 批次。")
            if chunk:
                result = (knowledge_packet.chunk(review, covered, packed=background)
                          if page["audit"]["pending_chars"] else dict(success=True, messages=[]))
            else:
                result = knowledge_packet.window(review, *interval)
            return knowledge_gate.record_read(db, job, review, page, covered, result)
        if query is not None:
            if where == "knowledge":
                return dict(success=True, **knowledge_writer.related(root, row["project"], query, offset=offset))
            if where == "message" and page.get("mode") == "packet":
                result = knowledge_packet.read(review, query, offset)
                return knowledge_gate.record_read(db, job, review, page, covered, result)
            found = review.find(query, where=where, offset=offset)
            if where == "conversation" and page.get("mode") == "packet":
                found["context"] = knowledge_packet.context(review, query, offset)
                return knowledge_gate.record_read(db, job, review, page, covered, found)
            return found
        if advance:
            if page["last"]:
                raise ValueError("已到最后一页，请直接保存。")
            hints = page["reading_notes"]
            if note is not None:
                hints.append(knowledge_writer._clean(note, "note", review.native.session_id))
            db.execute("UPDATE work SET pos=?, hints=? WHERE job=?",
                       (row["pos"] + len(page["text"]), json.dumps(hints), job))
            return _display(root, batch, next(r for r in members(db, batch) if r["job"] == job), review)
        if not page["last"]:
            raise ValueError("请先读完剩余页，再保存整场会话。")
        cross_project = not run["root"] and not getattr(agent, "_background", False)
        prior_ids = frozenset()
        if page.get("mode") == "packet":
            if page["audit"]["pending_chars"]:
                issue = dict(reason="仍有未读的必要原文，请用 chunk 继续回读。", verdict="PARTIAL")
                return dict(success=False, ready=False, error="needs_review", issues=[issue], audit=page["audit"])
            prior_ids = frozenset(json.loads(row["pending"]).get("prior_ids", ()))
            notes, owners = submission["notes"], submission.get("allowed_owners", ())
            if (not getattr(agent, "_reviewer", None) and isinstance(notes, list)
                    and any(isinstance(n, dict) and "adopt" in n for n in notes)):
                raise ReviewNeeded("引用上文解释采纳决定需要独立复核。请配置 reviewer 或提交可独立举证的用户原话。")
            if preview:
                return knowledge_gate.examine(root, db, row, review, page, notes, owners,
                                              cross_project, prior_ids, record=True)
            if not knowledge_gate.authorised(approval, page, notes, owners, cross_project):
                return knowledge_gate.missing_review(root, db, row, review, page, notes, owners,
                                                     cross_project, prior_ids)
            if inspect_only or inspected is not None:
                from harness_mem.commands import knowledge_second_review
                if inspect_only:
                    if knowledge_gate.already_committed(root, row):
                        # Reconstruct an interrupted receipt through the normal idempotent writer.
                        return dict(resume_commit=True)
                    submitted = {knowledge_gate.candidate_id(job, n, row["project"]) for n in notes}
                    _, missing = knowledge_points.reconcile(
                        page, approval, submitted, json.loads(row["receipt"] or "{}"),
                        dispositions=submission.get("dispositions"), skip_reason=submission.get("skip_reason"))
                    if missing:
                        return dict(success=False, error="needs_review", uncovered=missing,
                                    issues=[dict(reason="请先处理未覆盖的决定或候选。")])
                    return knowledge_second_review.prepare(root, row, review, page, notes, submission, approval)
                if inspected["seal"] != knowledge_second_review.seal(page, submission, approval):
                    raise ReviewNeeded("独立复核后原稿或审核状态发生变化，请重新复核。")
        elif preview:
            raise ValueError("仅归档整理包支持提交前复审。")
        return _finish(root, db, row, token, request, review, cross_project=cross_project,
                       approval=approval, prior_ids=prior_ids, page=page, inspected=inspected, **submission)
