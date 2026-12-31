"""One review contract for human-authored calls and the isolated queue agent."""
from contextlib import closing
import json
import sqlite3

import pytest

from harness_mem.batch import agent, queue
from harness_mem.distill import Distill
from harness_mem.search import search
from test_distill_project_scope import device as device


RULE = "保留每次发货的独立签收记录。"
NOTE = dict(title="签收规则", text=RULE, m=1, quote=RULE, why="核对发货凭据。")


def start(device, tmp_path):
    d, write = device
    write("invoice", tmp_path, RULE)
    return d, d.open(sessions=d.sessions(clients=["codex"])["sessions"])


@pytest.mark.parametrize("background", [True, False])
def test_no_direct_promotion_and_exactly_one_reviewed_version(device, tmp_path, background):
    d, p = start(device, tmp_path)
    pages = agent.Pages(d, p)

    def call(method, notes):
        if background:
            return pages.call(method, dict(page=p["page"], notes=notes))
        return getattr(Distill(d.data_dir), method)(p, notes)

    for _ in range(2):
        blocked = call("save", [NOTE])
        assert blocked["error"] == "needs_review" and blocked["review_required"]
    result = call("review", [NOTE])
    assert result["ready"] and result["checks"][0]["verdict"] == "ANSWERED"
    for altered in ([dict(NOTE, title="其他标题")], [dict(NOTE, why="其他用途。")],
                    [dict(NOTE, quote="保留每次发货")], [NOTE, NOTE]):
        assert call("save", altered)["error"] == "needs_review"
    assert not (d.data_dir / "store_v2/canonical.sqlite").exists()
    assert d.sessions(batch_id=p["batch_id"])["sessions"][0]["status"] == "pending"
    result = call("save", [NOTE])
    done = result["next"] if background else d.open(batch_id=p["batch_id"])
    assert done["review_summary"]["verdicts"] == {"ANSWERED": 1}
    assert done["review_status"] == "passed"
    assert len(search("签收规则")["memories"]) == 1


def test_interrupted_review_resumes_only_for_same_scope_and_page(device, tmp_path):
    d, p = start(device, tmp_path)
    first = d.review(p, [NOTE])
    assert first["ready"]
    assert not agent.Pages(d, p).call("save", dict(page=p["page"], notes=[NOTE]))["success"]
    assert d.save(p, [NOTE], allowed_owners=["finance"])["error"] == "needs_review"
    another = d.open(sessions=d.sessions(clients=["codex"])["sessions"])
    assert not d.save(another, [NOTE])["success"]
    assert not (d.data_dir / "store_v2/canonical.sqlite").exists()
    assert Distill(d.data_dir).save(p, [NOTE])["saved"] == 1
    assert d.save(p, [NOTE])["idempotent_replay"]


def test_unapproved_items_do_not_disappear_from_final_accounting(device, tmp_path):
    d, p = start(device, tmp_path)
    wrong = dict(title="无依据", text="不需要签收记录。", m=1, quote=RULE, why="核对发货凭据。")
    proposals = [wrong, NOTE]
    first = d.review(p, proposals)
    second = d.review(p, list(reversed(proposals)))
    assert not second["ready"]
    assert first["checks"][0]["candidate_id"] == second["checks"][1]["candidate_id"]
    assert second["checks"][1]["verdict"] == "CONTRADICTED"
    assert d.save(p, proposals)["error"] == "needs_review"
    assert not (d.data_dir / "store_v2/canonical.sqlite").exists()
    assert d.save(p, [NOTE])["saved"] == 1
    report = d.check(p["batch_id"])
    assert report["review_summary"]["verdicts"] == {"ANSWERED": 1, "CONTRADICTED": 1}
    assert report["decisions"][0]["candidates"][first["checks"][0]["candidate_id"]] == "CONTRADICTED"
    assert wrong["text"] not in str(report)
    assert all(wrong["text"].encode() not in path.read_bytes() for path in d.data_dir.rglob("*") if path.is_file())


def test_evidence_changed_outside_quote_requires_rechecking(device, tmp_path):
    d, p = start(device, tmp_path)
    path = tmp_path / "rules.md"
    path.write_text(RULE, encoding="utf8")
    note = dict(title="签收规则", text=RULE, quote={"file": "rules.md", "quote": RULE})
    assert d.review(p, [note])["ready"]
    path.write_text(RULE + "\n新增例外条款。", encoding="utf8")
    result = d.save(p, [note])
    assert result["error"] == "needs_review" and result["issues"][0]["verdict"] == "STALE"
    assert not search("签收规则")["memories"]
    assert d.review(p, [note])["ready"]
    assert d.save(p, [note])["saved"] == 1
    path.unlink()
    done = d.open(batch_id=p["batch_id"])
    assert done["review_status"] == "needs_attention"
    assert done["review_summary"]["attention"]["missing_file"] == 1


def test_skip_keeps_only_a_reason_code(device, tmp_path):
    d, p = start(device, tmp_path)
    reason = "等待项目签收方后续核实，讨论内容只供这次审核。"
    assert not d.save(p, [], outcome=reason, skip_reason="arbitrary")["success"]
    assert d.save(p, [], outcome=reason, skip_reason="unverified")["status"] == "skipped"
    report = d.check(p["batch_id"])
    assert report["review_summary"]["skip_reasons"] == {"unverified": 1}
    assert report["review_status"] == "needs_attention"
    assert reason not in str(report)
    assert not (d.data_dir / "store_v2/canonical.sqlite").exists()
    with closing(sqlite3.connect(d.data_dir / "distill-progress.sqlite")) as db:
        assert db.execute("SELECT count(*) FROM packet_checks").fetchone()[0] == 0
        assert reason not in db.execute("SELECT receipt FROM work").fetchone()[0]


def test_queue_reports_actual_review_without_copying_knowledge(device, tmp_path, monkeypatch):
    d, write = device
    write("invoice", tmp_path, RULE)
    base = tmp_path / "queue"
    queue.configure(base, d.data_dir, 1, 0, None, None)

    def run(cfg, pages, receipt, *, inspection=None):
        if inspection is not None:
            assert len(inspection["candidates"]) == 1
            return {"items": [[1, "keep", "明确规则"]], "missing": []}
        args = dict(page=pages.current["page"], notes=[NOTE])
        assert not pages.call("save", args)["success"]
        assert pages.call("review", args)["ready"]
        assert pages.call("save", args)["next"]["review_status"] == "passed"

    monkeypatch.setattr(agent, "run_agent", run)
    with closing(queue.connect(base)) as db:
        queue.dispatch(db, queue.settings(db), [dict(sid="invoice", stamp="v1")], agent.process)
        last = queue.status(db)["last_run"]
    assert last["completed"] == 1 and last["review_summary"]["knowledge"] == {"added": 1}
    assert RULE not in json.dumps(last, ensure_ascii=False)
    assert RULE.encode() not in (base / "queue.sqlite").read_bytes()
