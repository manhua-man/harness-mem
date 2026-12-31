"""Flexible source prompts and economical worker submissions through the public archive API."""
from copy import deepcopy
import json

import pytest

from harness_mem.batch import agent
from harness_mem.distill import Distill
from harness_mem.search import read_project
from test_distill_omissions import _start
from test_distill_project_scope import device as device
from test_authored_distill import _message, _open, _rewrite
from test_compressed_codex_evidence import _write, archive as archive


FIRST = "我觉得订单确认页还是沿用旧布局比较好。"
SECOND = "别动终端版，另做一份平板界面。"


def note(text, title, m):
    return dict(title=title, text=text, quote=text, m=m, why="后续界面改版时核对。")


@pytest.mark.parametrize("text", [
    "把外部校对工具接到出片流程里。",
    "我不打算用桌面壳了。",
    "我们应该只保留一个签收入口。",
    "每次打开新工单都扣一张工票。",
    "可以，就按这个来，另外做个夜间版。",
    "文件名和版式都按原来那套走。",
    "不对，我说的不是自动派单，是手工指派。",
    "发货前先复核数量，再用签收联验证原件。",
    "Please keep the current delivery template.",
    "I'd prefer a separate staging workspace.",
])
def test_conversational_hints_do_not_silently_promote_or_force_a_rule(device, tmp_path, text):
    d, p = _start(device, tmp_path, turns=(text,))
    assert not p["review_points"]
    assert {x["message"] for x in p["decision_hints"]} == {1}
    assert text not in str(p["decision_hints"])
    assert d.save(p, [], outcome="示例中的意向未定。", skip_reason="transient")["success"]
    assert not read_project(p["project"], data_dir=d.data_dir)["memories"]


@pytest.mark.parametrize("text", [
    "你觉得应该怎么做？", "这个项目还在吗", "继续吧", "看看现在咋样", "今天先测试一次。",
    "> 我觉得订单确认页还是沿用旧布局比较好。\n你看看别人这么说合理吗？",
    "Could we use a different storage provider?",
])
def test_chatter_and_questions_do_not_create_unnecessary_work(device, tmp_path, text):
    d, p = _start(device, tmp_path, turns=(text,))
    assert not p["decision_hints"]
    assert d.save(p, [], outcome="没有决定。")["status"] == "skipped"


def test_delegated_decisions_are_not_user_prompts(archive):
    path, _ = archive
    _rewrite(path, _write(path, delegated=True), _message("user", FIRST))
    p = _open(Distill())
    assert p["origin"] == "delegated" and not p["decision_hints"]


def test_worker_reuses_only_verified_drafts_without_resending_body(device, tmp_path):
    d, p = _start(device, tmp_path, turns=(FIRST, SECOND))
    pages = agent.Pages(d, p)
    notes = [note(FIRST, "订单确认布局", 1), note(SECOND, "终端保留范围", 3)]
    assert pages.call("save", dict(page=p["page"], notes="approved"))["error"] == "needs_review"
    result = pages.call("review", dict(page=p["page"], notes=notes[:1]))
    assert result["approved_count"] == 1 and result["unaddressed_messages"] == [3]
    notes[0]["text"] = "后来篡改。"
    result = pages.call("review", dict(page=p["page"], notes=notes[1:], keep_approved=True))
    assert result["approved_count"] == 2 and not result["unaddressed_messages"]
    assert not (d.data_dir / "store_v2/canonical.sqlite").exists()
    assert agent.Pages(d, p).call("save", dict(page=p["page"], notes="approved"))["error"] == "needs_review"
    result = pages.call("save", dict(page=p["page"], notes="approved"))
    assert result["saved"]["saved"] == 2 and result["next"]["review_status"] == "passed"
    assert {x["statement"] for x in d.check(p["batch_id"])["entries"]} == {FIRST, SECOND}
    assert pages.call("save", dict(page=p["page"], notes="approved"))["error"] == "stale_page"


def test_approved_shortcut_respects_latest_review_and_never_admits_bad_note(device, tmp_path):
    d, p = _start(device, tmp_path, turns=(FIRST, SECOND))
    pages = agent.Pages(d, p)
    one = note(FIRST, "订单确认布局", 1)
    bad = dict(note(SECOND, "终端保留范围", 3), quote="原话不存在。")
    result = pages.call("review", dict(page=p["page"], notes=[one, bad]))
    assert not result["ready"] and result["approved_count"] == 1
    assert pages.call("save", dict(page=p["page"], notes="approved"))["saved"]["saved"] == 1
    assert d.check(p["batch_id"])["review_status"] == "needs_attention"
    assert [x["statement"] for x in d.check(p["batch_id"])["entries"]] == [FIRST]


def test_expanded_page_requires_its_original_view_and_reopens_without_implicit_read(device, tmp_path):
    body = "发货时请按清单逐项核对。" + "包装" * 7900
    d, p = _start(device, tmp_path, turns=(body,))
    assert p["audit"]["pending_chars"]
    task = Distill(d.data_dir)
    task._background = True
    full = task.open(batch_id=p["batch_id"])
    assert full["expanded"] and body in full["content"]
    assert full["page"] != p["page"] and not full["audit"]["pending_chars"]
    assert task.chunk(full)["messages"] == []
    assert d.open(batch_id=p["batch_id"])["audit"] == p["audit"]
    forged = deepcopy(p)
    forged.update(expanded=True, audit=full["audit"])
    assert task.save(forged, [], outcome="归档。")["error"] == "needs_review"
    with pytest.raises(ValueError):
        d.save(full, [], outcome="归档。")
    assert task.save(full, [], outcome="已核对，属于一次安排。")["readback_verified"]
    assert json.loads(agent._wire(full))["content"] == full["content"]
