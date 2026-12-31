"""Exercise paraphrase review on disposable archives through Distill."""

import json

import pytest

from harness_mem.batch.agent import Pages
from harness_mem.distill import Distill
from harness_mem.search import read_project
from test_distill_project_scope import device as device


ORIGINAL = dict(title="出库清单的复核与签收",
                text="配送员出发前核对出库清单和物品数量。收货人到场签字后打印签收单，退货时保留原始签收单。")
REWORD = dict(title="发货前后由谁检查出库物品和签收",
              text="配送员要在离开仓库之前检查物品数量是否和出库清单一致。拿到收货人签字再打印纸质凭证。若发生退货，最初的签收单也不能丢弃。")


def _page(d, project=None):
    args = dict(project_root=str(project)) if project else {}
    return d.open(sessions=[r for r in d.sessions(clients=["codex"], **args)["sessions"]
                            if r["processing"] == "pending" and r["ownership"] in {"project", "source"}])


def test_rewording_needs_review_and_supports_replacement_and_skip(device, tmp_path):
    d, write = device
    project = tmp_path / "inventory"
    write("first", project, ORIGINAL["text"])
    initial = _page(d)
    assert d.review(initial, [ORIGINAL])["ready"]
    assert d.save(initial, [ORIGINAL])["saved"] == 1
    write("next", project, REWORD["text"])
    page = _page(d)
    preview = d.review(page, [REWORD])
    assert not preview["ready"]
    old, = preview["checks"][0]["existing"]
    assert old["statement"] == ORIGINAL["text"]
    result = d.save(page, [REWORD])
    assert result["error"] == "needs_review" and result["issues"][0]["existing"] == [old]
    assert d.save(page, [], outcome="已有同一规则。")["status"] == "skipped"
    update = dict(REWORD, text=REWORD["text"].replace("打印纸质凭证", "打印两份纸质凭证"))
    write("change", project, update["text"])
    page = _page(d)
    assert d.save(page, [update])["error"] == "needs_review"
    changed = dict(update, replace=old["choice"], why="签收单份数已变更。")
    assert d.review(page, [changed])["checks"][0]["decision"] == "replaced"
    receipt = d.save(page, [changed])
    assert receipt["removed_count"] == 1 and receipt["saved"] == 1
    assert Distill().open(batch_id=page["batch_id"])["readback_verified"]
    assert [m["statement"] for m in read_project(page["project"])["memories"]] == [update["text"]]


@pytest.mark.parametrize("owner", ["INVENTORY", "warehouse"])
def test_device_hints_cannot_replace_another_owners_knowledge(device, tmp_path, owner):
    d, write = device
    initial = tmp_path / "producer"
    write("first", initial, ORIGINAL["text"])
    first = d.open(sessions=d.sessions(clients=["codex"], project_root=str(initial), project_name=owner)["sessions"])
    assert first["project"] == owner
    assert d.review(first, [ORIGINAL])["ready"]
    assert d.save(first, [ORIGINAL])["saved"] == 1
    prior, = d.find(first, "签收单", where="knowledge")["matches"]
    write("second", tmp_path / "inventory", REWORD["text"])
    page = _page(d)
    assert page["project"] == "inventory" and not page["related"]
    preview = d.review(page, [REWORD])
    assert not preview["ready"]
    hints, = preview["issues"]
    assert not hints["existing"] and hints["other_projects"] == [dict(project=owner, title=ORIGINAL["title"])]
    result = d.save(page, [REWORD])
    assert result["error"] == "needs_review"
    assert result["issues"][0]["other_projects"] == hints["other_projects"]
    assert ORIGINAL["text"] not in str(result) and prior["choice"] not in str(result)
    assert d.save(page, [dict(REWORD, replace=prior["choice"])])["error"] == "needs_review"
    assert d.save(page, [dict(REWORD, keep_both=True)])["error"] == "needs_review"
    assert d.review(page, [dict(REWORD, keep_both=True, why="新仓独立维护本地收货规则。")])["ready"]
    assert d.save(page, [dict(REWORD, keep_both=True, why="新仓独立维护本地收货规则。")])["saved"] == 1
    assert read_project(owner)["memories"][0]["statement"] == ORIGINAL["text"]


@pytest.mark.parametrize("background", [False, True])
def test_narrow_or_background_submission_never_reports_foreign_candidates(device, tmp_path, background):
    d, write = device
    write("a", tmp_path / "warehouse", ORIGINAL["text"])
    initial = _page(d)
    assert d.review(initial, [ORIGINAL])["ready"]
    assert d.save(initial, [ORIGINAL])["saved"] == 1
    second = tmp_path / "inventory"
    write("b", second, REWORD["text"])
    page = _page(d, None if background else second)
    if background:
        pages = Pages(d, page)
        assert pages.call("review", dict(page=page["page"], notes=[REWORD]))["ready"]
        result = pages.call("save", dict(page=page["page"], notes=[REWORD]))
        assert result["saved"]["saved"] == 1
    else:
        assert d.review(page, [REWORD])["ready"]
        result = d.save(page, [REWORD])
        assert result["saved"] == 1
        assert not d.check(page["batch_id"])["flagged"]
        audit = d.check(page["batch_id"], cross_project=True)
        assert audit["flagged"] == 1
        assert audit["entries"][0]["other_projects"] == [{"project": "warehouse", "title": ORIGINAL["title"]}]
        assert ORIGINAL["text"] not in str(audit)
    for private in ("warehouse", ORIGINAL["title"], ORIGINAL["text"]):
        assert private not in json.dumps(result, ensure_ascii=False)


def test_same_submission_catches_rewording_but_different_policies_can_share_a_topic(device, tmp_path):
    d, write = device
    other = dict(title="签收单卡纸的处理",
                 text="打印签收单遇到卡纸时，关机取出纸屑，检查滚轴和进纸托盘后重新开机。")
    write("one", tmp_path / "orders", " ".join(n["text"] for n in (ORIGINAL, REWORD, other)))
    page = _page(d)
    notes = [dict(n, why="仓库操作员需要确认交付和异常处理流程。") for n in (ORIGINAL, REWORD, other)]
    preview = d.review(page, notes)
    assert not preview["ready"] and [c["note"] for c in preview["checks"]] == [1, 2, 3]
    assert preview["checks"][1]["other_note"] == 1
    result = d.save(page, notes)
    assert result["error"] == "needs_review" and not result["success"]
    issue, = result["issues"]
    assert issue["note"] == 2 and issue["other_note"] == 1
    retry = d.open(batch_id=page["batch_id"])
    assert d.save(retry, [notes[2], notes[0]])["status"] == "completed"
    assert d.open(batch_id=page["batch_id"])["saved"] == 2
