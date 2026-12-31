"""Version-bound reading and decision metadata. No quotations, answers or draft text."""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
import unicodedata

from harness_mem.commands import knowledge_packet, knowledge_points, knowledge_writer
from harness_mem.commands.knowledge_progress import digest
from harness_mem.commands.note_source import ReviewNeeded
from harness_mem.storage.canonical_store import CanonicalStoreRuntime, canonical_store_path

SKIP_REASONS = ("duplicate", "transient", "unverified", "superseded", "out_of_scope", "no_change")


def checkpoint(db, job):
    row = db.execute("SELECT covered,review FROM packet_checks WHERE job=?", (job,)).fetchone()
    return (json.loads(row[0]), json.loads(row[1])) if row else ([], {})


def record_read(db, job, review, page, covered, result):
    """Credit only the actual ranges returned by a server-side read of this revision."""
    if page["audit"]["pending_chars"]:
        merged = knowledge_packet.credit(covered, result)
        if merged != covered:
            db.execute("""INSERT INTO packet_checks(job,covered) VALUES(?,?)
                          ON CONFLICT(job) DO UPDATE SET covered=excluded.covered""",
                       (job, json.dumps(merged)))
        result["audit"] = knowledge_packet.audit(review, page, merged)
    else:
        result["audit"] = page["audit"]
    return result


def candidate_id(job, note, project):
    # Keep the identity on reorder or a better citation. A new value is a new claim.
    if not isinstance(note, dict):
        return digest([job, note])[:24]
    text = " ".join(unicodedata.normalize("NFKC", str(note.get("text", ""))).split())
    return digest([job, note.get("owner", note.get("project", project)), text])[:24]


def _scope(page, owners, cross_project):
    # A different batch, retry, source revision or authorisation requires a new review.
    return digest(["review-v1", page["page"], owners, cross_project])


def examine(root, db, row, review, page, notes, owners, cross_project, prior_ids, *, record):
    links, messages, reuse = {}, {}, {}

    def validate(note, owner):
        checked = review.validate_packet(note, owner)
        key = digest(note)
        links[key] = knowledge_points.linked(review, page["review_points"], checked["text"])
        messages[key] = {m for m, _ in review.decision_anchors}
        if checked.get("reuse_check"):
            reuse[key] = checked["reuse_check"]
        return checked

    result = knowledge_writer.preflight(root, review, notes, cross_project=cross_project,
                                        allowed_owners=owners, prior_ids=prior_ids, validate=validate)
    approved = []
    files = {}
    decisions = {}
    active = {}
    for item in result["checks"]:
        note = notes[item["note"] - 1]
        key = candidate_id(row["job"], note, row["project"])
        status = knowledge_writer.verdict(item)
        item.update(candidate_id=key, verdict=status)
        if status == "ANSWERED":
            version = digest(note)
            approved.append(version)
            active[key] = links[version]
            if active[key]:
                item["point_ids"] = active[key]
            if version in reuse and item["decision"] != "confirmed":
                item["reuse_check"] = reuse[version]
            if item.get("evidence_digest"):
                files[version] = item["evidence_digest"]
        # A repeated draft cannot demote its own accepted original.
        if decisions.get(key) != "ANSWERED":
            decisions[key] = status
    _, previous = checkpoint(db, row["job"])
    scope = _scope(page, owners, cross_project)
    if previous.get("scope") != scope:
        previous = {}
    history = {**previous.get("decisions", {}), **decisions}
    proof = dict(scope=scope, approved=approved, files=files, decisions=history,
                 point_links={**previous.get("point_links", {}), **active})
    _, uncovered = knowledge_points.reconcile(page, proof, active, json.loads(row["receipt"] or "{}"))
    if record:
        db.execute("""INSERT INTO packet_checks(job,review) VALUES(?,?)
                      ON CONFLICT(job) DO UPDATE SET review=excluded.review""",
                   (row["job"], json.dumps(proof)))
    touched = {m for key in approved for m in messages[key]}
    remaining = [hint["message"] for hint in knowledge_points.hints(review) if hint["message"] not in touched]
    return dict(result, audit=page["audit"], verdicts=dict(Counter(decisions.values())), uncovered=uncovered,
                unaddressed_messages=remaining)


def validator(review, approval):
    def validate(note, owner):
        expected = approval.get("files", {}).get(digest(note))
        try:
            checked = review.validate_packet(note, owner)
        except ReviewNeeded as exc:
            if expected:
                raise ReviewNeeded("复审时的项目文件依据已无法核实，请重新查阅。", verdict="STALE") from exc
            raise
        if checked.get("file_dependencies"):
            from harness_mem.knowledge_freshness import files_digest, seal_files
            if not expected or files_digest(seal_files(checked)) != expected:
                raise ReviewNeeded("项目文件已在复审后改变，请重新核对。", verdict="STALE")
        return checked
    return validate


def authorised(proof, page, notes, owners, cross_project):
    """Permit a reordered subset of passed drafts, never a new draft or an extra copy."""
    if not isinstance(notes, list):
        raise ValueError("notes 需要列表。")
    if not notes:
        return True
    if proof.get("scope") != _scope(page, owners, cross_project):
        return False
    return not (Counter(map(digest, notes)) - Counter(proof["approved"]))


def already_committed(root, row):
    # A crash can leave a committed write ahead of its progress receipt.
    # A changed draft must not displace that transaction or reset the review.
    if canonical_store_path(root).is_file():
        attempt = json.loads(row["receipt"] or "{}").get("attempt", 0)
        tx = row["job"] if not attempt else f"{row['job']}:{attempt}"
        with closing(CanonicalStoreRuntime(root, read_only=True)) as store:
            return bool(store.payload_transaction_result("distill:" + sha256(tx.encode()).hexdigest()))
    return False


def missing_review(root, db, row, review, page, notes, owners, cross_project, prior_ids):
    if already_committed(root, row):
        return dict(success=False, error="different_committed_request")
    # Explain an invalid anchor or stale choice on the first call, but this
    # diagnostic is deliberately not an approval for a subsequent write.
    report = examine(root, db, row, review, page, notes, owners, cross_project, prior_ids, record=False)
    issues = report["issues"] or [dict(reason="请先用 review 核对当前候选，再原样提交通过的条目。")]
    if any(i["reason"] == "legacy_migration_required" for i in issues):
        return dict(success=False, error="legacy_migration_required")
    return dict(success=False, error="needs_review", issues=issues, checks=report["checks"],
                audit=page["audit"], review_required=True)


def final_decisions(previous, proof, job, project, notes, rejected):
    """Persist decisions, never the draft. Partial retries keep the original candidate identity."""
    results = dict(previous)
    results.update(proof.get("decisions", {}))
    for index, note in enumerate(notes, 1):
        key = candidate_id(job, note, project)
        results[key] = rejected.get(index, "ANSWERED")
    submitted = {candidate_id(job, note, project) for note in notes}
    for key, status in proof.get("decisions", {}).items():
        if status == "ANSWERED" and key not in submitted and key not in previous:
            results[key] = "NOT_PROMOTED"
    return results
