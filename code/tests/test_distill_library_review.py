"""Portfolio review never deletes knowledge and cannot invalidate an unrelated owner."""
from contextlib import closing
import json
import sqlite3

import pytest

from harness_mem.batch import agent
from harness_mem.distill import Distill
from harness_mem.search import read_project, search
from harness_mem.storage.canonical_store import CanonicalStoreRuntime, canonical_store_path
from test_distill_project_scope import device as device
from test_distill_freshness import open_page, policy, save

TEXT = "签收回执要保留核对编号。"
TRIAL = "同意在本项目试用对账工具做一次评审。"


def add(device, parent, sid="seed", project="receipts", text=TEXT, **kw):
    d, write = device
    page = open_page(d, write, parent / project, sid, text)
    save(d, page, dict(title="结算 " + sid, text=text, **kw))
    return page


def only(d, project="receipts"):
    entry, = d.audit_knowledge(project)["entries"]
    return entry


def set_state(d, item, status):
    return d.set_knowledge_status(item["project"], item["review_key"], status=status,
                                  reason="verified" if status == "active" else "transient")


def test_empty_review_is_read_only_and_does_not_bootstrap_storage(device):
    d, _ = device
    assert d.audit_knowledge("empty")["entries"] == []
    assert not d.data_dir.exists()
    with pytest.raises(ValueError):
        d.set_knowledge_status("empty", "bad", status="demoted", reason="duplicate")
    assert not d.data_dir.exists()


def test_demote_and_restore_by_fresh_choice_survive_reopen_and_retain_every_byte_of_knowledge(device, tmp_path):
    d, _ = device
    p = add(device, tmp_path)
    add(device, tmp_path, "peer", "other", keep_both=True, why="不同仓库独立操作。")
    before = only(d)
    with closing(CanonicalStoreRuntime(d.data_dir, read_only=True)) as r:
        original = r.list_payloads("knowledge_entries")
    assert set_state(d, before, "demoted")["readback_verified"]
    d = Distill(d.data_dir)
    assert read_project("receipts")["memories"] == []
    assert not search("核对编号", scope="project", project_name="receipts")["memories"]
    assert len(search("核对编号", detail="full")["memories"]) == 1
    assert read_project("other")["memories"][0]["statement"] == TEXT
    check = d.check(p["batch_id"])
    assert check["readback_verified"] and "demoted" in check["entries"][0]["attention"]
    hidden = only(d)
    assert hidden["review_key"] != before["review_key"] and hidden["status"] == "demoted"
    assert hidden["reason"] == "transient" and hidden["statement"] == TEXT
    with pytest.raises(ValueError):
        set_state(d, before, "active")
    with pytest.raises(ValueError):
        set_state(d, dict(hidden, project="other"), "active")
    assert set_state(d, hidden, "active")["readback_verified"]
    restored = Distill(d.data_dir).check(p["batch_id"])["entries"][0]
    assert restored["attention"] == ["possible_duplicate"]  # The other project's copy still exists.
    assert only(d)["review_key"] not in {before["review_key"], hidden["review_key"]}
    assert read_project("receipts")["memories"][0]["statement"] == TEXT
    assert search("核对编号", scope="project", project_name="receipts", detail="full")["memories"]
    with closing(CanonicalStoreRuntime(d.data_dir, read_only=True)) as r:
        assert original == r.list_payloads("knowledge_entries")
    with closing(sqlite3.connect(canonical_store_path(d.data_dir))) as db:
        history = [json.loads(x[0]) for x in db.execute(
            "SELECT result_json FROM canonical_transaction_records WHERE idempotency_key GLOB 'knowledge-visibility:*'")]
    assert len(history) == 2 and TEXT not in str(history)


def test_already_demoted_statement_is_not_silently_resurrected(device, tmp_path):
    d, write = device
    add(device, tmp_path)
    set_state(d, only(d), "demoted")
    p = open_page(d, write, tmp_path / "receipts", "another", TEXT)
    assert not p["related"]
    for extra in ({}, {"replace": only(d)["choice"]}, {"confirm": only(d)["choice"]},
                  {"keep_both": True, "why": "另一个仓库。"}):
        n = dict(title="签收核对", text=TEXT, **extra)
        assert d.review(p, [n])["checks"][0]["verdict"] == "STALE"
        assert not d.save(p, [n])["success"]
    assert not read_project("receipts")["memories"]


def test_demotion_can_never_restore_a_file_that_changed(device, tmp_path):
    d, write = device
    root = tmp_path / "receipts"
    p = open_page(d, write, root, "first")
    note = policy("CSV")
    path = root / "policy.md"
    path.write_text(note["text"], "utf8")
    save(d, p, note)
    set_state(d, only(d), "demoted")
    hidden = only(d)
    path.write_text(policy("JSON")["text"], "utf8")
    with pytest.raises(ValueError, match="文件"):
        set_state(d, hidden, "active")
    assert only(d)["status"] == "demoted"
    assert not read_project("receipts")["memories"]
    path.write_text(note["text"], "utf8")
    assert set_state(d, hidden, "active")["success"]


def test_replacement_invalidates_old_review_key_and_does_not_inherit_demotion(device, tmp_path):
    d, write = device
    add(device, tmp_path)
    set_state(d, only(d), "demoted")
    hidden = only(d)
    text = "签收回执明确同时保留编号和签字。"
    p = open_page(d, write, tmp_path / "receipts", "replacement", text)
    save(d, p, dict(title="结算回执", text=text, replace=hidden["choice"], why="新增签字要求。"))
    assert only(d)["status"] == "active"
    assert read_project("receipts")["memories"][0]["statement"] == text
    with pytest.raises(ValueError):
        set_state(d, hidden, "active")


def test_portfolio_review_paginates_and_invalidates_cursor_after_visibility_change(device, tmp_path):
    d, _ = device
    add(device, tmp_path)
    add(device, tmp_path, sid="trial", text=TRIAL)
    first = d.audit_knowledge("receipts", limit=1)
    assert first["total"] == 2 and not first["complete"]
    second = d.audit_knowledge("receipts", cursor=first["cursor"], limit=1)
    assert second["complete"] and second["cursor"] is None
    rows = first["entries"] + second["entries"]
    assert set(x["statement"] for x in rows) == {TRIAL, TEXT}
    trial, = [x for x in rows if x["statement"] == TRIAL]
    assert trial["attention"] == ["possible_transient"]
    assert len(read_project("receipts")["memories"]) == 2
    set_state(d, trial, "demoted")
    for owner in ("receipts", "other"):
        with pytest.raises(ValueError):
            d.audit_knowledge(owner, cursor=first["cursor"], limit=1)
    assert len(read_project("receipts")["memories"]) == 1


def test_actual_queue_summary_includes_old_project_entries_and_a_separate_review(device, tmp_path, monkeypatch):
    d, write = device
    add(device, tmp_path, sid="old", text=TRIAL)
    write("new", tmp_path / "receipts", TEXT)
    calls = []
    def run(cfg, pages, receipt, *, inspection=None):
        if inspection is not None:
            calls.append(inspection)
            receipt["usage"] = {"totalTokens": 53}
            return dict(items=[[1, "keep", "有明确要求。"]], missing=[])
        receipt["usage"] = {"totalTokens": 91}
        token = pages.current["page"]
        assert pages.call("review", {"page": token, "notes": [dict(title="签收操作", text=TEXT)]})["ready"]
        assert pages.call("save", {"page": token, "notes": "approved"})["saved"]["saved"] == 1
    monkeypatch.setattr(agent, "run_agent", run)
    result = {}
    agent.process({"data": d.data_dir}, ["new"], result)
    assert len(calls) == 1 and result["done"] == ["new"]
    assert result["usage"]["reviews"] == [{"totalTokens": 53}]
    assert result["review_summary"]["independent"] == dict(sessions=1, candidates=1, reviewed=1, missing=0)
    library = result["review_summary"]["library"]["receipts"]
    assert library["total"] == 2 and library["attention"]["possible_transient"] == 1
    assert len(read_project("receipts")["memories"]) == 2


@pytest.mark.parametrize("prior,other", [
    ("没有修改成功时保留客户资料。终端接口使用 XML。", "终端接口使用 CSV。"),
    ("在「设置 → 发票归档」中打开新入口。导出任务支持 PNG。", "导出任务支持 JPG。"),
    ("先核对重复票号，防止复用失效坐标。上传凭证使用 XML。", "上传凭证接收 CSV。"),
    ("发货通知正文改为 120 字。签名图片采用 PNG。", "签名图片另存为 JPG。"),
    ("应用提供标签、撤销与存档。单据预览可导出 PDF。", "单据预览可导出 PNG。"),
])
def test_review_does_not_join_change_words_and_settings_from_different_sentences(device, tmp_path, prior, other):
    d, write = device
    first = open_page(d, write, tmp_path / "receipts", "narrative", prior)
    save(d, first, dict(title="使用说明", text=prior))
    # Older installations could already contain unrelated descriptions with common terms.
    with closing(CanonicalStoreRuntime(d.data_dir)) as store:
        template, = store.list_payloads("knowledge_entries")
        other_entry = dict(template, id="earlier-record", title="另一项设置", statement=other)
        store.upsert_payload("knowledge_entries", other_entry["id"], other_entry)
    audit = d.audit_knowledge("receipts")
    assert all("possible_conflict" not in x["attention"] for x in audit["entries"])
    assert "possible_conflict" not in d.check(first["batch_id"])["entries"][0]["attention"]
