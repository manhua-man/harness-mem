"""Read and check one native revision in memory. New archive batches use an ephemeral review packet."""
from __future__ import annotations

from hashlib import sha256
import json
import uuid

from harness_mem.adapters.source_inspection import normalized_root
from harness_mem.commands import knowledge_packet, knowledge_writer
from harness_mem.commands.knowledge_progress import (
    PREFIX, check, digest, locator, members, note_path, old_members, paused, progress, scope,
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
        raise ReviewNeeded("无法核对 state_5.sqlite 归档索引，请修复后继续原批次。")
    verified = []
    for item in sessions:
        matches = [row for row in inventory.rows if row["origin"] == "native"
                   and item["reference_id"] in (row["reference_id"], row.get("metadata_reference_id"))]
        if len(matches) != 1 or matches[0]["ownership"] not in ("source", "project"):
            raise ValueError(_CHANGED)
        row, = matches
        native = inventory.native.get(row["reference_id"])
        if not native or native.readability not in ("readable", "empty_source", "empty_draft"):
            raise ValueError(f"{_CHANGED} ({row['readability']})")
        # A time stamp identifies a selection, never a completed conversation.
        key = digest([native.client, native.session_id, row["project_root"], native.source_uri,
                      native.native_digest, native.native_input_digest])
        verified.append((item["reference_id"], row, native, key))
    return name, normalized_root(workspace) if workspace else "", verified


def _register(root, db, batch, selection, archived):
    name, workspace, verified = selection
    db.execute("INSERT INTO runs(id,root,project,archived) VALUES(?,?,?,?)", (batch, workspace, name, archived))
    for ref, row, native, job in verified:
        owner = row["project_name"]
        if location := row["project_root"]:
            db.execute("INSERT OR IGNORE INTO namespaces VALUES(?,?)", (location, owner))
            if not db.execute("SELECT 1 FROM namespaces WHERE root=? AND project=?", (location, owner)).fetchone():
                raise ValueError("workspace already has a different knowledge owner")
        selector = {k: row[k] for k in (*_KEYS, "scope", "project_root", "project_name",
                                        "reference_id", "metadata_reference_id") if k in row}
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
    return Review(native, row["project"], current["project_root"])


def _blocked(root, review):
    from harness_mem.commands.knowledge_legacy import blocked_by_legacy
    return blocked_by_legacy(root, review.native, review.job.project_name, review.job.project_root)


def _display(root, batch, row, review, *, enrich=True):
    native = review.native
    pos = row["pos"]
    ref = json.loads(row["pending"])["metadata_reference_id"]
    packet = dict(success=True, batch_id=batch, project=row["project"], session=native.session_id,
                  reading_notes=json.loads(row["hints"]))
    if batch.startswith(_PACKET) and native.readability == "readable":
        view = knowledge_packet.build(review)
        packet["origin"] = (native.codex_session_origin or {}).get("kind", "unknown")
        if row["receipt"]:
            partial = json.loads(row["receipt"])
            view["retry"] = dict(rejected=partial["rejected"], saved=row["saved"], attempt=partial["attempt"])
        text = view["content"]
        stamp = digest([batch, ref, view])
        packet.update(view, mode="packet", text=text, last=True, number=1, total=1,
                      total_chars=len(text), offset=0)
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
            packet["related"] = knowledge_writer.related(root, row["project"], native.text, automatic=True)["matches"]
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
            session_notes, decisions, allowed_owners=()):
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
    prior = json.loads(row["receipt"]) if row["receipt"] else {}
    attempt = prior.get("attempt", 0)
    previous = prior.get("bindings", [])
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
                                     validate=review.validate_packet if packet else review.validate)
    if not result.get("success"):
        return result
    bindings = result.pop("bindings")
    saved = row["saved"] + result["saved"]
    if result.get("issues"):
        # Only keep identifiers and ordinals. Reopening always rechecks the source revision.
        rejected = [issue["note"] for issue in result["issues"]]
        partial = dict(attempt=attempt + 1, bindings=previous + bindings, last=bindings, rejected=rejected,
                       pending=pending, conflicts=conflicts, session_notes=session_notes)
        db.execute("UPDATE work SET token=?, request=?, receipt=?, saved=? WHERE job=?",
                   (digest(token), request, json.dumps(partial), saved, row["job"]))
        return dict(result, status="pending", organization_status="partial", batch_id=token.split(":")[0],
                    replay=result["idempotent_replay"], unfinished_work=rejected)
    extra = handoff(root, row["job"], outcome=outcome if not packet or session_notes or pending or conflicts else None,
                    pending=pending, conflicts=conflicts, session_notes=session_notes, saved=saved)
    state = "completed" if bindings or previous else "skipped"
    proof = dict(job=row["job"], state=state, bindings=previous + bindings, explicit_notes=bool(session_notes),
                 skip_verified=packet and state == "skipped" and not extra["note"], pending=len(pending), conflicts=len(conflicts),
                 note=sha256(note_path(root, row["job"]).read_bytes()).hexdigest() if extra["note"] else None)
    if previous:
        proof["last"] = bindings
    db.execute("""UPDATE work SET pending=NULL, hints='[]', state=?, token=?, request=?, receipt=?, saved=?
                  WHERE job=?""", (state, digest(token), request, json.dumps(proof), saved, row["job"]))
    return dict(result, **extra, status=state, batch_id=token.split(":")[0], replay=result["idempotent_replay"])


def _summary(root, batch, rows):
    pending, conflicts = [], []
    for row in rows:
        proof = json.loads(row["receipt"])
        if proof["note"]:
            lines = note_path(root, row["job"]).read_text(encoding="utf8").splitlines()
            boundary = len(lines) - 1 - proof["conflicts"]
            start = boundary - 1 - proof["pending"]
            pending.extend(lines[start + 1:boundary])
            conflicts.extend(lines[boundary + 1:])
    return dict(success=True, batch_id=batch, status="completed", sessions=len(rows),
                progress={"completed": len(rows)}, saved=sum(r["saved"] for r in rows),
                organization_status="partial" if pending or conflicts else "completed",
                unfinished_work=pending, conflicts=conflicts, knowledge_changes=[], readback_verified=True)


def _upgrade(root, db, batch, project_root):
    """Pre-fix checkpoints lack proof of completion and cannot certify any writes."""
    old = old_members(db, batch, project_root)
    if any(not x["pending"] for x in old):
        raise ValueError("unverified old batch, reselect native sessions")
    selection = _selection(root, [json.loads(x["pending"]) for x in old], project_root, False)
    _register(root, db, batch, selection, False)
    db.execute("UPDATE runs SET paused=? WHERE id=?", (old[0]["paused"], batch))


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
        for row in rows:
            if not row["pending"]:
                continue
            if paused(db, row["job"]):
                return dict(success=False, batch_id=batch, error="batch_paused")
            review = _read(root, row, run["archived"])
            if _blocked(root, review):
                return dict(success=False, batch_id=batch, error="batch_paused")
            page = _display(root, batch, row, review)
            if review.native.readability == "readable":
                return page
            kwargs = dict(outcome=review.native.readability, pending=[], conflicts=[], session_notes=[], decisions=None)
            result = _finish(root, db, row, page["page"], digest(kwargs), review, [], **kwargs)
            if not result["success"]:
                return result
        return _summary(root, batch, members(db, batch))


def action(agent, token, *, advance=False, note=None, query=None, where="conversation", offset=0, interval=None, **submission):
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
            if advance or interval is not None or query is not None or row["request"] != request:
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
        page = _display(root, batch, row, review, enrich=False)
        if page["page"] != token:
            if (row["receipt"] and not advance and interval is None and query is None
                    and row["token"] == digest(token) and row["request"] == request):
                partial = json.loads(row["receipt"])
                result = knowledge_writer.replay(root, partial["last"])
                if result["success"]:
                    result.update(status="pending", organization_status="partial", batch_id=batch, replay=True,
                                  issues=[dict(note=i, reason="请重新核对未提交条目。") for i in partial["rejected"]],
                                  partial_count=len(partial["rejected"]), unfinished_work=partial["rejected"])
                return result
            raise ValueError(_CHANGED)
        if interval is not None:
            if page.get("mode") != "packet":
                raise ValueError("连续回读仅支持 Packet 批次。")
            return knowledge_packet.window(review, *interval)
        if query is not None:
            if where == "knowledge":
                return dict(success=True, **knowledge_writer.related(root, row["project"], query, offset=offset))
            if where == "message" and page.get("mode") == "packet":
                return knowledge_packet.read(review, query, offset)
            found = review.find(query, where=where, offset=offset)
            if where == "conversation" and page.get("mode") == "packet":
                found["context"] = knowledge_packet.context(review, query, offset)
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
        return _finish(root, db, row, token, request, review, **submission)
