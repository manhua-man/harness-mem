"""Independent archived sessions can change one decision without invalidating its neighbours."""
from contextlib import closing

import pytest

from harness_mem.distill import Distill
from harness_mem.search import read_project, search
from harness_mem.storage.canonical_store import CanonicalStoreRuntime
from test_distill_freshness import open_page, save
from test_distill_project_scope import device as device


OLD = dict(title="给财务的账单格式", text="以后导出账单统一使用 CSV 格式。")
NEW = dict(title="对账文件怎么交付", text="之前说的 CSV 作废。现在财务只收 JSON。")
OTHER = dict(title="仓库盘点数据", text="库存清单使用 CSV 格式导入。")


def add(d, write, root, sid, note):
    page = open_page(d, write, root, sid, note["text"])
    save(d, page, note)
    entry, = Distill().check(page["batch_id"])["entries"]
    return page, entry["choice"]


def project_facts(project):
    return {row["statement"] for row in read_project(project)["memories"]}


@pytest.mark.parametrize("short", [False, True])
def test_withdrawal_survives_title_change_and_requires_the_right_local_choice(device, tmp_path, short):
    d, write = device
    root = tmp_path / "finance"
    first, original = add(d, write, root, "a", OLD)
    _, unrelated = add(d, write, root, "warehouse", OTHER)
    page = open_page(d, write, root, "b", NEW["text"])
    note = dict(NEW, text="现在财务只收 JSON。") if short else NEW
    for draft in (note, dict(note, keep_both=True, why="都留着方便查询。"), dict(note, replace=unrelated)):
        preview = d.review(page, [draft])
        assert not preview["ready"], preview
        problem, = preview["checks"]
        assert problem["verdict"] == "CONTRADICTED"
        target, = problem["existing"]
        assert target["statement"] == OLD["text"] and target["choice"] == original
        assert d.save(page, [draft])["error"] == "needs_review"
        assert project_facts("finance") == {OLD["text"], OTHER["text"]}
    result = save(d, page, dict(note, replace=original))
    assert result["removed_count"] == 1 and result["saved"] == 1
    assert result["knowledge_changes"][0]["source"] == {"kind": "user_statement", "speaker": "user"}
    assert project_facts("finance") == {note["text"], OTHER["text"]}
    assert OLD["text"] not in {m["statement"] for m in search("账单", detail="full")["memories"]}
    assert note["text"] in {m["statement"] for m in search("财务", detail="full")["memories"]}
    assert "superseded" in Distill().check(first["batch_id"])["entries"][0]["attention"]
    assert "possible_conflict" not in Distill().check(page["batch_id"])["entries"][0]["attention"]
    if short:
        assert "之前说的" not in str(result)


@pytest.mark.parametrize(("old", "new"), [
    (dict(title="审批收件人", text="以后采购审批单默认发给分店店长。"),
     dict(title="门店采购单流转", text="采购审批单改由区域经理接收，原先发给分店店长的规则作废。")),
    (dict(title="结算记录保留期", text="结算记录默认保留 30 天。"),
     dict(title="自动清理时间", text="结算记录从 30 天改为 7 天。")),
    (OLD, dict(title="新的交接规则", text="财务账单改用 JSON。")),
    (OLD, dict(title="接收约定", text="财务账单的 CSV 作废，改用 JSON。")),
    (OLD, dict(title="格式调整", text="账单 CSV 改为 JSON。")),
    (dict(title="Invoice serialization", text="Use CSV for invoices."),
     dict(title="Shipping invoice data", text="Replace CSV with JSON for invoices.")),
])
def test_explicit_changes_require_comparison_across_sessions(device, tmp_path, old, new):
    d, write = device
    root = tmp_path / "portal"
    _, choice = add(d, write, root, "a", old)
    page = open_page(d, write, root, "b", new["text"])
    report = d.review(page, [new])
    assert not report["ready"], report
    assert report["checks"][0]["verdict"] == "CONTRADICTED"
    assert report["issues"][0]["existing"][0]["choice"] == choice
    assert save(d, page, dict(new, replace=choice))["removed_count"] == 1
    assert project_facts("portal") == {new["text"]}


def test_an_older_decision_read_out_of_order_cannot_reappear_silently(device, tmp_path):
    d, write = device
    root = tmp_path / "portal"
    _, choice = add(d, write, root, "new", NEW)
    page = open_page(d, write, root, "older", OLD["text"])
    report = d.review(page, [OLD])
    assert not report["ready"] and report["checks"][0]["existing"][0]["choice"] == choice
    assert project_facts("portal") == {NEW["text"]}
    duplicate = open_page(d, write, root, "repeat", NEW["text"])
    assert save(d, duplicate, NEW)["confirmed"] == 1


def test_save_rechecks_decisions_committed_by_another_batch_after_preview(device, tmp_path):
    d, write = device
    root = tmp_path / "portal"
    page = open_page(d, write, root, "a", NEW["text"])
    assert d.review(page, [NEW])["ready"]
    _, target = add(Distill(), write, root, "b", OLD)
    rejected = d.save(page, [NEW])
    assert rejected["error"] == "needs_review"
    issue, = rejected["issues"]
    assert issue["verdict"] == "CONTRADICTED" and issue["existing"][0]["choice"] == target
    assert project_facts("portal") == {OLD["text"]}
    assert save(d, page, dict(NEW, replace=target))["removed_count"] == 1
    assert project_facts("portal") == {NEW["text"]}


def test_same_value_different_subject_and_owner_are_not_replacement_targets(device, tmp_path):
    d, write = device
    _, foreign = add(d, write, tmp_path / "left", "a", OLD)
    _, local = add(d, write, tmp_path / "right", "b", OTHER)
    page = open_page(d, write, tmp_path / "right", "c", NEW["text"])
    for target in (foreign, local):
        report = d.review(page, [dict(NEW, replace=target)])
        assert not report["ready"] and foreign not in str(report)
    assert save(d, page, NEW)["saved"] == 1
    assert project_facts("left") == {OLD["text"]}
    assert project_facts("right") == {NEW["text"], OTHER["text"]}
    assert "possible_conflict" not in Distill().check(page["batch_id"], cross_project=True)["entries"][0]["attention"]


def test_changed_scope_can_preserve_an_explicit_exception(device, tmp_path):
    d, write = device
    root = tmp_path / "portal"
    old = dict(title=OLD["title"], text="旧版财务账单统一使用 CSV 格式。")
    add(d, write, root, "a", old)
    new = dict(title=OLD["title"], text="新版财务账单改用 JSON，旧版仍用 CSV。")
    page = open_page(d, write, root, "b", new["text"])
    assert save(d, page, dict(new, keep_both=True, why="两个版本使用各自的格式。"))["saved"] == 1
    assert project_facts("portal") == {old["text"], new["text"]}


@pytest.mark.parametrize(("old", "new"), [
    (dict(title="预约保留时长", text="未付款预约默认保留 30 分钟。"),
     dict(title="问卷填写时长", text="问卷从 30 分钟改为 10 分钟。")),
    (dict(title="用户注册", text="注册名单统一使用 CSV 格式。"),
     dict(title="账单交接", text="账单的 CSV 作废，统一使用 JSON 格式。")),
    (dict(title="库存清单", text="库存清单可以使用 CSV 或 JSON。"), NEW),
])
def test_shared_units_and_boilerplate_are_not_independent_subjects(device, tmp_path, old, new):
    d, write = device
    root = tmp_path / "portal"
    add(d, write, root, "a", old)
    page = open_page(d, write, root, "b", new["text"])
    assert save(d, page, new)["saved"] == 1
    assert project_facts("portal") == {old["text"], new["text"]}


@pytest.mark.parametrize(("one", "other"), [(OLD, NEW), (NEW, OLD)])
def test_batch_audit_surfaces_preexisting_conflicts_in_either_direction(device, tmp_path, one, other):
    d, write = device
    page, _ = add(d, write, tmp_path / "portal", "a", one)
    # Older installations could already have both statements as active facts.
    with closing(CanonicalStoreRuntime(d.data_dir)) as store:
        original, = store.list_payloads("knowledge_entries")
        legacy = dict(original, id="legacy-contradiction", title=other["title"], statement=other["text"])
        store.upsert_payload("knowledge_entries", legacy["id"], legacy)
    report = Distill().check(page["batch_id"])
    assert report["review_status"] == "needs_attention"
    entry, = report["entries"]
    assert "possible_conflict" in entry["attention"]
    target, = entry["existing"]
    assert target["statement"] == other["text"] and target["choice"]
    assert project_facts("portal") == {OLD["text"], NEW["text"]}
