"""Independent review and discovery are exercised on disposable native archives."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness_mem.batch import agent
from harness_mem.distill import Distill
from harness_mem.search import read_project
from test_distill_omissions import ONE, TWO, _note, _start
from test_distill_project_scope import device as device


def approve(payload):
    return {"items": [[n["n"], "keep", "明确决定"] for n in payload["candidates"]], "missing": []}


def test_questions_reach_middle_and_technical_answers_without_crediting_unread_content(device, tmp_path):
    d, write = device
    write("claims", tmp_path, "把结算单和补打规则分开。")
    import os
    source = Path(os.environ["CODEX_HOME"]) / "archived_sessions/rollout-claims.jsonl"
    header, user, reply = [json.loads(s) for s in source.read_text("utf8").splitlines()]
    rows = [header, json.loads(json.dumps(user))]
    for n in range(18):
        reply["payload"]["content"][0]["text"] = f"根因是第{n}个导出入口重复写入。修复了 sheet.py 的入口。" + "校验" * 500
        rows.append(json.loads(json.dumps(reply)))
    user["payload"]["content"][0]["text"] = "那就按第二版来，保留旧格式。"
    rows.append(user)
    source.write_text("".join(json.dumps(v) + "\n" for v in rows), "utf8")
    os.utime(source, (source.stat().st_mtime - 600,) * 2)
    p = d.open(sessions=d.sessions(clients=["codex"])["sessions"])
    assert p["audit"]["pending_chars"]
    q = p["review_questions"]
    assert q == d.questions(p)
    items = q["items"][:]
    while q["more"] is not None:
        q = d.questions(p, offset=q["more"])
        items.extend(q["items"])
    assert len(items) == q["total"]
    assert {x["kind"] for x in items} >= {"scope", "adoption", "diagnosis", "implementation"}
    assert next(r for r in items if r["kind"] == "adoption")["context_message"] == 19
    assert "sheet.py" not in str(items)
    assert d.save(p, [], outcome="略过。")["error"] == "needs_review"
    assert d.open(batch_id=p["batch_id"])["audit"] == p["audit"]


def test_reviewer_can_catch_a_skipped_decision_even_with_no_candidates(device, tmp_path):
    text = "结算清单用深色表头。"
    d, p = _start(device, tmp_path, turns=(text,))
    calls = []

    def inspect(payload):
        calls.append(payload)
        if not payload["candidates"]:
            return dict(items=[], missing=[[1, "遗漏结算单样式。"]])
        return approve(payload)

    checked = Distill(d.data_dir, reviewer=inspect)
    response = checked.save(p, [], outcome="无新增。", skip_reason="no_change")
    assert response["independent"] and response["missing"][0]["message"] == 1
    assert d.sessions(batch_id=p["batch_id"])["sessions"][0]["status"] == "pending"
    n = dict(_note(text), why="作者独有的判断，不应传给复审。")
    assert checked.review(p, [n])["ready"]
    assert checked.save(p, [n])["saved"] == 1
    assert checked.save(p, [n])["replay"]
    assert len(calls) == 2 and n["why"] not in str(calls)
    result = Distill(d.data_dir).check(p["batch_id"])
    assert result["review_summary"]["independent"] == {"sessions": 1, "candidates": 1, "reviewed": 1, "missing": 0}
    assert "遗漏结算单样式" not in (d.data_dir / "distill-progress.sqlite").read_bytes().decode("utf8", "ignore")


@pytest.mark.parametrize("bad", [
    {}, {"items": [], "missing": []}, {"items": [[1, "ok", "a"]], "missing": []},
    {"items": [[True, "keep", "a"]], "missing": []},
    {"items": [[1, "keep", "a"], [1, "keep", "b"]], "missing": []},
    {"items": [[1, "keep", ""]], "missing": []},
    {"items": [[1, "keep", "a"]], "missing": [[2, "助手不能作为用户来源。"]]},
    {"items": [[1, "keep", "a"]], "missing": [[12345, "不存在。"]]},
    RuntimeError("sensitive exception detail"),
])
def test_malformed_or_failed_review_does_not_save_or_advance(device, tmp_path, bad):
    d, p = _start(device, tmp_path, turns=(ONE,))
    def inspect(_):
        if isinstance(bad, Exception):
            raise bad
        return bad

    pages = agent.Pages(d, p, reviewer=inspect)
    assert pages.call("review", dict(page=p["page"], notes=[_note()]))["ready"]
    for submitted in ("approved", [_note()]):
        response = pages.call("save", dict(page=p["page"], notes=submitted))
        assert response["error"] == "independent_review_unavailable"
        assert "sensitive" not in str(response)
        assert pages.current["page"] == p["page"]
    assert not (d.data_dir / "store_v2/canonical.sqlite").exists()
    assert d.open(batch_id=p["batch_id"])["page"] == p["page"]


def test_only_independently_verified_subset_is_committed(device, tmp_path):
    d, p = _start(device, tmp_path)
    calls = []

    def inspect(payload):
        calls.append(payload)
        decision = approve(payload)
        if len(payload["candidates"]) == 2:
            decision["items"][1][1:] = ["duplicate", "与已核对的旧知识重合。"]
        return decision

    pages = agent.Pages(d, p, reviewer=inspect)
    args = dict(page=p["page"], notes="approved")
    checks = pages.call("review", dict(args, notes=[_note(), _note(TWO, 3)]))["checks"]
    r = pages.call("save", args)
    assert r["saved"]["saved"] == 1 and r["next"]["review_summary"]["independent"]["sessions"] == 1
    assert r["saved"]["independent"]["declined"] == {"2": "duplicate"}
    assert d.check(p["batch_id"])["decisions"][0]["candidates"][checks[1]["candidate_id"]] == "DUPLICATE"
    assert [len(x["candidates"]) for x in calls] == [2]
    assert [m["statement"] for m in read_project(p["project"])["memories"]] == [ONE]
    assert set(d.check(p["batch_id"])["decisions"][0]["points"].values()) == {"covered", "duplicate"}


def test_review_happens_outside_write_lock_and_cannot_change_approved_draft(device, tmp_path):
    d, p = _start(device, tmp_path, turns=(ONE,))
    n = _note()
    def inspect(payload):
        payload["candidates"][0]["text"] = "伪造正文"
        assert Distill(d.data_dir).review(p, [dict(n, why="换一版依据。")])["ready"]
        return approve(payload)

    checked = Distill(d.data_dir, reviewer=inspect)
    assert checked.review(p, [n])["ready"]
    assert not checked.save(p, [n])["success"]
    assert not read_project(p["project"])["memories"]


def test_missing_point_and_explicit_deferral_do_not_call_external_reviewer(device, tmp_path):
    d, p = _start(device, tmp_path)
    checked = Distill(d.data_dir, reviewer=lambda _: pytest.fail("no draft ready"))
    assert checked.review(p, [_note()])["ready"]
    assert checked.save(p, [_note()])["uncovered"][0]["message"] == 3
    assert checked.save(p, [], outcome="暂缓。", skip_reason="unverified")["status"] == "skipped"
    assert checked.check(p["batch_id"])["review_status"] == "needs_attention"


def test_missed_user_message_does_not_discard_verified_knowledge_and_reopens(device, tmp_path):
    extra = "退款时核对原单号。"
    d, p = _start(device, tmp_path, turns=(ONE, extra))
    def first(payload):
        return dict(approve(payload), missing=[[3, "退款原单号"]])

    first_run = Distill(d.data_dir, reviewer=first)
    assert first_run.review(p, [_note()])["ready"]
    saved = first_run.save(p, [_note()])
    assert saved["saved"] == 1 and saved["review_status"] == "needs_attention"
    assert first_run.save(p, [_note()])["replay"]
    checked = Distill(d.data_dir).check(p["batch_id"])
    assert checked["decisions"][0]["review_messages"] == [3]
    assert checked["review_summary"]["independent"]["missing"] == 1
    assert checked["review_status"] == "needs_attention"
    assert d.sessions(clients=["codex"])["sessions"][0]["review_pending"]
    current = Distill(d.data_dir, reviewer=approve)
    again = current.open(batch_id=p["batch_id"], retry_failures=True)
    assert again["retry"]["review_messages"] == [3]
    note = _note(extra, 3)
    assert current.review(again, [note])["ready"]
    assert current.save(again, [note])["saved"] == 1
    final = d.check(p["batch_id"])
    assert final["review_status"] == "passed" and final["review_summary"]["independent"]["candidates"] == 2
    assert {e["statement"] for e in final["entries"]} == {ONE, extra}


@pytest.mark.parametrize("reason", ["revise", "unverified", "transient"])
def test_declined_first_note_does_not_shift_accepted_source_or_cover_a_different_decision(device, tmp_path, reason):
    d, p = _start(device, tmp_path)
    def inspect(_):
        return dict(items=[[1, reason, "不能保留"], [2, "keep", "保留"]], missing=[])

    checked = Distill(d.data_dir, reviewer=inspect)
    notes = [_note(), _note(TWO, 3)]
    assert checked.review(p, notes)["ready"]
    r = checked.save(p, notes)
    assert r["saved"] == 1 and r["knowledge_changes"][0]["statement"] == TWO
    assert checked.save(p, notes)["replay"]
    batch = d.check(p["batch_id"])
    assert batch["review_status"] == ("passed" if reason == "transient" else "needs_attention")
    assert batch["review_summary"]["independent"]["reviewed"] == 2
    assert batch["review_summary"]["independent"]["candidates"] == 1
    assert set(batch["decisions"][0]["points"].values()) == {"covered", reason if reason == "transient" else "unverified"}


def test_consecutive_complete_denials_stop_without_promoting_or_claiming_a_pass(device, tmp_path):
    d, p = _start(device, tmp_path, turns=(ONE,))
    pages = agent.Pages(d, p, reviewer=lambda _: dict(items=[[1, "revise", "不准确"]], missing=[]))
    args = dict(page=p["page"], notes=[_note()])
    assert pages.call("review", args)["ready"]
    assert pages.call("save", args)["error"] == "needs_review"
    r = pages.call("save", args)
    assert r["saved"]["deferred"] and r["next"]["review_status"] == "needs_attention"
    assert r["next"]["review_summary"]["skip_reasons"] == {"unverified": 1}
    assert not read_project(p["project"])["memories"]
    assert d.open(batch_id=p["batch_id"], retry_failures=True)["page"]


def test_windows_cleanup_retries_only_after_model_exit(monkeypatch):
    calls = []
    class BusyDirectory:
        name = "temporary"

        def cleanup(self):
            calls.append("cleanup")
            if len(calls) == 2:
                err = PermissionError()
                err.winerror = 32
                raise err

    monkeypatch.setattr(agent.tempfile, "TemporaryDirectory", BusyDirectory)
    monkeypatch.setattr(agent.time, "sleep", lambda _: None)
    with agent._worker_directory():
        calls.append("turn")
    assert calls == ["turn", "cleanup", "cleanup"]
