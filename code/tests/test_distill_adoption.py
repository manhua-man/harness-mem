"""Prior proposals are context only and require a distinct reviewer."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from harness_mem.batch.agent import Pages
from harness_mem.distill import Distill
from harness_mem.search import read_project
from test_distill_project_scope import device as device
from test_distill_second_review import approve


PROPOSAL = "方案一：电子凭证保留 60 天。\n方案二：电子凭证保留 30 天。"
CHOICE = "就按第二版来。"
FACT = "电子凭证保留 30 天。"


def make(device, root, choice=CHOICE, proposal=PROPOSAL, extra=None):
    d, write = device
    write("invoice", root, "给我两个凭证归档方案。")
    path = Path(os.environ["CODEX_HOME"]) / "archived_sessions/rollout-invoice.jsonl"
    rows = [json.loads(x) for x in path.read_bytes().splitlines()][:2]
    for role, text in [("assistant", proposal), ("user", choice), ("assistant", "已了解。"), ("user", extra)]:
        if text:
            rows.append(dict(type="response_item", payload=dict(type="message", role=role, content=[
                dict(type="input_text" if role == "user" else "output_text", text=text)])))
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), "utf8")
    os.utime(path, (path.stat().st_mtime - 300,) * 2)
    checked = Distill(d.data_dir, reviewer=approve)
    p = checked.open(sessions=d.sessions(clients=["codex"])["sessions"])
    n = dict(title="电子凭证保留期", text=FACT, m=3, quote=choice,
             adopt=dict(m=2, quote=FACT), why="核对归档周期。")
    return checked, p, n


@pytest.mark.parametrize("quote", [FACT, "方案二：" + FACT])
def test_numbered_choice_requires_independent_review_and_survives_reopen(device, tmp_path, quote):
    d, p, n = make(device, tmp_path)
    n["adopt"]["quote"] = quote
    bare = Distill(d.data_dir)
    assert not bare.review(p, [n])["success"]
    assert d.review(p, [n])["ready"]
    assert not bare.save(p, [n])["success"]
    pages = Pages(d, p, reviewer=approve)
    assert pages.call("review", dict(page=p["page"], notes=[n]))["ready"]
    result = pages.call("save", dict(page=p["page"], notes=[n]))
    assert result["saved"]["saved"] == 1
    assert result["next"]["review_summary"]["independent"]["candidates"] == 1
    assert [x["statement"] for x in read_project(p["project"])["memories"]] == [FACT]


def test_single_explicit_adoption_can_resolve_a_pointer(device, tmp_path):
    d, p, n = make(device, tmp_path, "好，就按你说的办。", "建议采用统一编号，电子凭证保留 30 天。")
    assert d.review(p, [n])["ready"]
    assert d.save(p, [n])["saved"] == 1


@pytest.mark.parametrize("choice", [
    "继续", "可以。", "按第二版来吗？", "就按第二版先试试。", "暂时不要按第二版来。",
    "按第一版做。", "就按这个来。", "上面两个都不采纳。", "要不要按第二版？",
])
def test_uncertain_approval_and_wrong_index_cannot_use_model_context(device, tmp_path, choice):
    d, p, n = make(device, tmp_path, choice)
    assert not d.review(p, [n])["ready"]
    assert not d.save(p, [n])["success"]
    assert not read_project(p["project"])["memories"]


@pytest.mark.parametrize("case", ["assistant", "owner", "number", "quote", "value", "revoked", "result", "invented"])
def test_location_values_scope_and_executor_boundary(device, tmp_path, case):
    d, p, n = make(device, tmp_path, extra="这条撤回。" if case == "revoked" else None)
    if case == "assistant":
        n.update(m=2, quote=FACT)
    if case == "owner":
        n.update(owner="elsewhere")
    if case == "number":
        n["adopt"]["m"] = 4
    if case == "quote":
        n["adopt"]["quote"] = "电子凭证保留 60 天。"
    if case == "value":
        n["text"] = "电子凭证保留 7 天。"
    if case == "result":
        n["text"] = "已上线电子凭证保留 30 天。"
    if case == "invented":
        n["adopt"]["quote"] = "电子凭证保留 90 天。"
    assert not d.review(p, [n])["ready"]
    assert not d.save(p, [n])["success"]
    assert not read_project(p["project"])["memories"]


@pytest.mark.parametrize("affirmation", ["可以", "好的。", "同意", "Yes."])
def test_brief_assent_to_clear_previous_proposal_requires_independent_confirmation(device, tmp_path, affirmation):
    d, p, n = make(device, tmp_path, affirmation, "我的建议是这样处理：电子凭证保留 30 天。")
    q = p["review_questions"]["items"]
    assert any(r["message"] == 3 and r.get("context_message") == 2 and "context_start" in r for r in q)
    assert d.review(p, [n])["ready"]
    assert not Distill(d.data_dir).save(p, [n])["success"]
    reject = Distill(d.data_dir, reviewer=lambda _: dict(items=[[1, "revise", "指向不清"]], missing=[]))
    assert reject.save(p, [n])["error"] == "needs_review"
    assert not read_project(p["project"])["memories"]
    assert d.save(p, [n])["saved"] == 1


@pytest.mark.parametrize("proposal", [
    "系统当前的规则是电子凭证保留 30 天。",
    "我建议保留凭证。或者不留也行。电子凭证保留 30 天。",
    "我建议复核纸质单据。\\n系统现状是电子凭证保留 30 天。",
    "方案一：我建议电子凭证保留 30 天。\\n方案二：电子凭证保留 60 天。",
    "我建议电子凭证保留 30 天。要改为 60 天吗？",
    "> 我建议电子凭证保留 30 天。",
])
def test_report_quote_ambiguous_or_unrelated_action_cannot_borrow_assent(device, tmp_path, proposal):
    d, p, n = make(device, tmp_path, "可以", proposal.replace("\\n", "\n"))
    assert not d.review(p, [n])["ready"]
    assert not d.save(p, [n])["success"]
