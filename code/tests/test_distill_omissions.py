"""Public packet checks for omissions and re-reading inconclusive work."""
import json
import os
from pathlib import Path

import pytest

from harness_mem.batch.agent import Pages
from harness_mem.distill import Distill
from harness_mem.search import read_project
from test_distill_archive_discovery import _cleanup_layout
from test_distill_project_scope import device as device

ONE = "以后导出账单统一使用 CSV 格式。"
TWO = "以后源文件必须单独备份。"


def _note(text=ONE, m=1):
    return dict(title="账单格式" if text == ONE else "备份要求", text=text, m=m, quote=text, why="交付前核对项目要求。")


def _start(device, root, *, turns=(ONE, TWO), scoped=False):
    d, write = device
    write("policy", root, turns[0])
    path = Path(os.environ["CODEX_HOME"]) / "archived_sessions/rollout-policy.jsonl"
    data = path.read_text("utf8").splitlines()
    for text in turns[1:]:
        user = json.loads(data[1])
        user["payload"]["content"][0]["text"] = text
        data.extend([json.dumps(user), data[2]])
    path.write_text("\n".join(data) + "\n", "utf8")
    os.utime(path, (path.stat().st_mtime - 360,) * 2)
    rows = d.sessions(clients=["codex"], project_root=str(root) if scoped else None)["sessions"]
    return d, d.open(sessions=rows)


@pytest.mark.parametrize("together", [False, True])
def test_discover_unsubmitted_decisions_before_and_after_review(device, tmp_path, together):
    d, p = _start(device, tmp_path, turns=(ONE + TWO,) if together else (ONE, TWO))
    points = p["review_points"]
    assert [x["message"] for x in points] == ([1, 1] if together else [1, 3])
    assert len({x["id"] for x in points}) == 2 and TWO not in str(points)
    assert d.open(batch_id=p["batch_id"])["review_points"] == points
    p["review_points"] = []
    for notes in ([], [_note()]):
        if notes:
            reviewed = d.review(p, notes)
            assert reviewed["uncovered"] == points[1:]
        result = d.save(p, notes, outcome="无新增。", skip_reason=None if notes else "no_change")
        assert result["error"] == "needs_review"
        assert result["uncovered"] == points[len(notes):]
        assert not (d.data_dir / "store_v2/canonical.sqlite").exists()
    notes = [_note(), _note(TWO, 1 if together else 3)]
    assert not d.review(p, notes)["uncovered"]
    assert d.save(p, notes)["saved"] == 2
    result = Distill(d.data_dir).check(p["batch_id"])
    assert result["review_status"] == "passed"
    assert result["review_summary"]["points"] == {"covered": 2}
    assert set(result["decisions"][0]["points"]) == {x["id"] for x in points}


def test_only_dispose_current_points_and_do_not_lose_approved_candidates(device, tmp_path):
    d, p = _start(device, tmp_path)
    pages = Pages(d, p)
    args = dict(page=p["page"], notes=[_note(), _note(TWO, 3)])
    assert pages.call("review", args)["ready"]
    args["notes"] = [_note()]
    blocked = pages.call("save", args)
    assert blocked["error"] == "needs_review"
    point, = blocked["uncovered"]
    for dispositions in ({"arbitrary": "duplicate"}, {point["id"]: "no_change"},
                         {p["review_points"][0]["id"]: "superseded"}):
        assert not pages.call("save", dict(args, dispositions=dispositions)).get("saved")
    result = pages.call("save", dict(args, dispositions={point["id"]: "out_of_scope"}))
    assert result["saved"]["saved"] == 1
    assert result["next"]["review_summary"]["points"] == {"covered": 1, "out_of_scope": 1}
    assert result["next"]["review_status"] == "passed"
    assert all(TWO.encode() not in f.read_bytes() for f in d.data_dir.rglob("*") if f.is_file())


def test_reviewed_approval_cannot_disappear_on_an_empty_save(device, tmp_path):
    d, p = _start(device, tmp_path, turns=("给每张回执留一份签字底稿。",))
    n = _note("给每张回执留一份签字底稿。")
    candidate = d.review(p, [n])["checks"][0]["candidate_id"]
    result = d.save(p, [], outcome="无新增。")
    assert result["error"] == "needs_review" and result["uncovered"][0]["id"] == candidate
    assert d.save(p, [], outcome="业务范围以外。", dispositions={candidate: "out_of_scope"})["success"]


@pytest.mark.parametrize("scoped", [False, True])
def test_retry_only_inconclusive_same_version_with_fresh_approval(device, tmp_path, scoped):
    d, p = _start(device, tmp_path, turns=(ONE,), scoped=scoped)
    batch = p["batch_id"]
    assert d.save(p, [], outcome="没有可核实的依据。", skip_reason="unverified")["status"] == "skipped"
    assert d.check(batch)["review_status"] == "needs_attention"
    assert d.open(batch_id=batch)["status"] == "completed"
    inventory = d.sessions(clients=["codex"], project_root=str(tmp_path) if scoped else None)
    assert inventory["hosts"]["codex"]["review_pending"] == 1
    session, = inventory["sessions"]
    assert session["review_pending"]
    assert batch in session["review_batches"]
    d = Distill(d.data_dir)
    retry = d.open(batch_id=batch, retry_failures=True)
    assert retry["page"] != p["page"] and retry["batch_id"] == batch
    assert d.open(batch_id=batch, retry_failures=True)["page"] == retry["page"]
    with pytest.raises(ValueError):
        d.save(p, [], outcome="没有可核实的依据。", skip_reason="unverified")
    assert not d.save(retry, [_note()])["success"]
    assert d.review(retry, [_note()])["ready"]
    assert d.save(retry, [_note()])["saved"] == 1
    assert d.open(batch_id=batch, retry_failures=True)["review_status"] == "passed"
    assert not d.sessions(clients=["codex"])["sessions"][0].get("review_pending")


def test_mixed_unanswered_cannot_get_a_clean_bill_and_retry_does_not_rewrite_first(device, tmp_path):
    d, p = _start(device, tmp_path)
    notes = [_note(), dict(_note(TWO, 3), quote="证据不在这里")]
    report = d.review(p, notes)
    assert report["verdicts"]["UNANSWERED"] == 1
    assert d.save(p, notes[:1], dispositions={p["review_points"][1]["id"]: "unverified"})["saved"] == 1
    batch = p["batch_id"]
    report = d.check(batch)
    assert report["review_status"] == "needs_attention"
    retry = d.open(batch_id=batch, retry_failures=True)
    notes = [_note(TWO, 3)]
    assert d.review(retry, notes)["uncovered"] == []
    assert d.save(retry, notes)["saved"] == 1
    assert d.save(retry, notes)["replay"]
    report = d.check(batch)
    assert report["review_status"] == "passed" and report["saved"] == 2
    assert report["review_summary"]["points"] == {"covered": 2}
    assert len(read_project(p["project"], data_dir=d.data_dir)["memories"]) == 2


def test_failed_retry_leaves_prior_receipt_and_other_batch_members_intact(device, tmp_path):
    d, write = device
    write("a", tmp_path, ONE)
    write("b", tmp_path, TWO)
    p = d.open(sessions=d.sessions(clients=["codex"])["sessions"])
    batch = p["batch_id"]
    original = p["session"]
    assert d.save(p, [], outcome="待核实。", skip_reason="unverified")["success"]
    second = d.open(batch_id=batch)
    text = TWO if original == "a" else ONE
    assert d.review(second, [_note(text)])["ready"]
    assert d.save(second, [_note(text)])["saved"] == 1
    before = d.check(batch)
    write(original, tmp_path, "已经改变的版本。")
    with pytest.raises(ValueError, match="source revision"):
        d.open(batch_id=batch, retry_failures=True)
    assert d.check(batch) == before


def test_implicit_rejection_in_mixed_receipt_requires_attention(device, tmp_path, monkeypatch):
    d, write = device
    write("policy", tmp_path, ONE, file_id="2026-policy")
    _cleanup_layout(monkeypatch)
    p = d.open(sessions=d.sessions(clients=["codex"])["sessions"])
    wrong = dict(title="证据不足的决定", text="快递只发到自提柜。", quote="缺少的原话")
    assert d.review(p, [_note(), wrong])["verdicts"] == {"ANSWERED": 1, "UNANSWERED": 1}
    assert d.save(p, [_note()])["saved"] == 1
    report = d.check(p["batch_id"])
    assert report["review_status"] == "needs_attention"
    assert report["review_summary"]["attention"] == {"unverified": 1}
    preview = d.cleanup(p["batch_id"])
    assert preview["counts"] == {"retained": 1}
    assert preview["sessions"][0]["reason"] == "review_incomplete"


def test_repeated_deferral_preserves_handoff_and_other_session(device, tmp_path):
    d, write = device
    write("a", tmp_path, ONE)
    write("b", tmp_path, TWO)
    p = d.open(sessions=d.sessions(clients=["codex"])["sessions"])
    batch = p["batch_id"]
    original = p["session"]
    result = d.save(p, [], outcome="待核对。", skip_reason="unverified",
                    pending=["等待财务样表。"], session_notes=["保留签字凭据。"])
    path = Path(result["note"]["path"])
    other = d.open(batch_id=batch)
    n = _note(TWO if original == "a" else ONE)
    assert d.review(other, [n])["ready"] and d.save(other, [n])["saved"] == 1
    retry = d.open(batch_id=batch, retry_failures=True)
    assert retry["session"] == original
    assert d.save(retry, [], outcome="需要额外依据。", skip_reason="unverified")["success"]
    again = Distill(d.data_dir).open(batch_id=batch, retry_failures=True)
    assert again["page"] != retry["page"] and again["session"] == original
    n = _note(ONE if original == "a" else TWO)
    assert d.review(again, [n])["ready"] and d.save(again, [n])["saved"] == 1
    done = d.open(batch_id=batch, retry_failures=True)
    assert done["saved"] == 2 and done["unfinished_work"] == ["等待财务样表。"]
    assert done["review_summary"]["attention"] == {"open_items": 1}
    assert path.read_text("utf8").count("保留签字凭据。") == 1
