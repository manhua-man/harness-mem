"""Scope checks and renamed requirements on actual, disposable Distill sessions."""
import json

import pytest

from harness_mem.batch.agent import Pages
from harness_mem.distill import Distill
from harness_mem.search import read_project
from test_distill_omissions import _start
from test_distill_project_scope import device as device


def _note(text, title="交付范围", m=1):
    return dict(title=title, text=text, quote=text, m=m, why="后续交付时核对适用范围。")


STABLE = "以后所有结算单默认保留电子签收记录。"
LIMIT = "本轮交付核对时不要改主分支。"
PAIR = (
    ("门店资料补全包括票据附件与扫描数据", "门店本地资料的补全范围还包括剩余票据附件及扫描相关数据。"),
    ("物料补齐范围包括票据附件和扫描数据", "继续搭建系统时，还需补齐剩余票据附件和扫描相关数据。"),
)


@pytest.mark.parametrize("raw", [
    LIMIT, "这次请先审查接口调用，不要修改接口实现。", "针对这批滞留的订单，验收时核对发货单。",
    "同意在本项目中试用字段核对工具做一次评审。", "把对照图集和细节清单整理成文档，供后续迭代使用。",
    "0.18 版本要跑通完整流程并回写结果。", "For this review, do not edit the source files.",
])
def test_ambiguous_actions_are_reviewed_before_shorthand_save(device, tmp_path, raw):
    d, p = _start(device, tmp_path, turns=(STABLE, raw))
    pages = Pages(d, p)
    args = {"page": p["page"]}
    notes = [_note(STABLE), _note(raw, "任务范围", 3)]
    result = pages.call("review", dict(args, notes=notes))
    good, risk = result["checks"]
    assert result["ready"] and "reuse_check" not in good
    assert risk["reuse_check"] and raw not in str(risk["reuse_check"])
    key = risk["candidate_id"]
    auto = pages.call("save", dict(args, notes="approved"))
    assert auto["error"] == "needs_review" and key in str(auto)
    assert not read_project(p["project"], data_dir=d.data_dir)["memories"]
    reply = pages.call("save", dict(args, notes="approved", dispositions={key: "transient"}))
    assert reply["saved"]["saved"] == 1
    final = Distill(d.data_dir).check(p["batch_id"])
    assert final["review_status"] == "passed"
    assert [x["statement"] for x in final["entries"]] == [STABLE]
    assert final["decisions"][0]["candidates"][key] == "NOT_PROMOTED"
    assert "transient" in final["decisions"][0]["points"].values()


@pytest.mark.parametrize("raw", [
    "以后每次审查接口都不要直接改文件。", "合同每次发布前必须先把变更清单整理成文档。",
    "新用户试用期为七天。", "这次决定以后所有交接都必须附验收表。",
    "这批订单是长期回归样本，每次发布都要验收。", "项目选定新版渲染器作为默认实现。",
    "在测试环境禁用自动发货。", "后续版本继续兼容 0.18 的存档格式。",
    "For every review, do not edit the input.",
])
def test_recurring_requirements_and_product_rules_are_not_task_controls(device, tmp_path, raw):
    d, p = _start(device, tmp_path, turns=(raw,))
    notes = [_note(raw)]
    check, = d.review(p, notes)["checks"]
    assert "reuse_check" not in check and check["verdict"] == "ANSWERED"
    assert d.save(p, notes)["saved"] == 1
    assert not Distill(d.data_dir).check(p["batch_id"])["flagged"]


def test_scoped_citation_cannot_disappear_in_the_summary(device, tmp_path):
    raw = "这次审核只看材料，不要修改订单模板。"
    d, p = _start(device, tmp_path, turns=(raw,))
    n = dict(_note(raw), text="不要修改订单模板。")
    check, = d.review(p, [n])["checks"]
    assert check["verdict"] == "ANSWERED" and check["reuse_check"]


def test_manual_explicit_retention_is_auditable_on_reopen(device, tmp_path):
    d, p = _start(device, tmp_path, turns=(LIMIT,))
    n = _note(LIMIT)
    assert d.review(p, [n])["checks"][0]["reuse_check"]
    assert d.save(p, [n])["saved"] == 1
    checked = Distill(d.data_dir).check(p["batch_id"])
    item, = checked["entries"]
    assert item["attention"] == ["possible_transient"]
    assert checked["review_status"] == "needs_attention" and item["reuse_check"]
    assert read_project(p["project"])["memories"][0]["statement"] == LIMIT


def test_worker_can_keep_a_real_boundary_or_skip_everything(device, tmp_path):
    d, p = _start(device, tmp_path, turns=(LIMIT,))
    pages = Pages(d, p)
    args = {"page": p["page"], "notes": "approved"}
    item, = pages.call("review", dict(args, notes=[_note(LIMIT)]))["checks"]
    key = item["candidate_id"]
    assert pages.call("save", dict(args, dispositions={"unknown": "keep"}))["error"] == "needs_review"
    assert pages.call("save", dict(args, dispositions={key: "keep"}))["saved"]["saved"] == 1
    assert Distill(d.data_dir).check(p["batch_id"])["flagged"] == 1


def test_reuse_decision_never_covers_an_unrelated_mandatory_point(device, tmp_path):
    raw = "这次验收必须核对打包产物。"
    d, p = _start(device, tmp_path, turns=(raw, STABLE))
    assert len(p["review_points"]) == 2
    pages = Pages(d, p)
    item, = pages.call("review", dict(page=p["page"], notes=[_note(raw)]))["checks"]
    key = item["candidate_id"]
    args = dict(page=p["page"], notes="approved", outcome="这轮的验收已完成。",
                skip_reason="transient", dispositions={key: "transient"})
    r = pages.call("save", args)
    assert [u["message"] for u in r["uncovered"]] == [3]
    args["dispositions"][p["review_points"][1]["id"]] = "duplicate"
    assert pages.call("save", args)["saved"]["status"] == "skipped"
    assert set(d.check(p["batch_id"])["decisions"][0]["points"].values()) == {"transient", "duplicate"}
    assert not read_project(p["project"])["memories"]


@pytest.mark.parametrize("reverse", [False, True])
def test_separate_batches_catch_short_reordered_subjects_without_replacing(device, tmp_path, reverse):
    d, write = device
    first, second = PAIR[::(-1 if reverse else 1)]

    def archive(sid, note):
        write(sid, tmp_path / "inventory", note[1])
        row, = [s for s in d.sessions(clients=["codex"])["sessions"] if s["session_id"] == sid]
        return d.open(sessions=[row]), _note(note[1], note[0])

    p, n = archive("old", first)
    assert d.review(p, [n])["ready"] and d.save(p, [n])["saved"] == 1
    page, more = archive("new", second)
    item, = d.review(page, [more])["checks"]
    assert item["verdict"] == "DUPLICATE" and item["existing"][0]["statement"] == first[1]
    assert d.save(page, [more])["error"] == "needs_review"
    assert d.save(page, [], outcome="内容已经涵盖。", skip_reason="duplicate")["success"]
    assert [m["statement"] for m in read_project(page["project"])["memories"]] == [first[1]]


def test_partial_overlap_preserves_independent_increment_and_audit(device, tmp_path):
    (t1, a), (t2, b) = PAIR
    b = b.rstrip("。") + "，另存仓库编码。"
    d, p = _start(device, tmp_path, turns=(a, b))
    n1, n2 = _note(a, t1), _note(b, t2, 3)
    result = d.review(p, [n1, n2])
    assert result["checks"][1]["verdict"] == "DUPLICATE"
    assert result["checks"][1]["other_note"] == 1
    n2.update(keep_both=True, why="第二条适用于仓库，额外要求保留仓库编码。")
    assert d.review(p, [n1, n2])["ready"]
    assert d.save(p, [n1, n2])["saved"] == 2
    check = d.check(p["batch_id"])
    assert check["flagged"] == 2 and all("possible_duplicate" in e["attention"] for e in check["entries"])
    assert "quote" not in json.dumps(check["decisions"])

@pytest.mark.parametrize("reverse", [False, True])
def test_subject_may_survive_in_only_one_heading_when_two_full_phrases_match(device, tmp_path, reverse):
    records = [("要补齐库存附件及扫码记录", "本地资料需要补齐库存附件，另存顾客扫码记录。"),
               ("订单交接的补齐范围", "补齐剩余库存附件和顾客扫码记录。")]
    if reverse:
        records.reverse()
    d, p = _start(device, tmp_path, turns=tuple(x[1] for x in records))
    notes = [_note(text, title, 2 * i + 1) for i, (title, text) in enumerate(records)]
    result = d.review(p, notes)
    assert [x["verdict"] for x in result["checks"]] == ["ANSWERED", "DUPLICATE"]


@pytest.mark.parametrize("raw", [
    "演示场用 4.5 秒循环，普通实战另行验收。",
    "本次没有收益。核对动作次数时还需计算消费。",
    "试用版可以导入本地图片。",
])
def test_measurements_and_ui_states_do_not_define_a_task_lifetime(device, tmp_path, raw):
    d, p = _start(device, tmp_path, turns=(raw,))
    check, = d.review(p, [_note(raw)])["checks"]
    assert check["verdict"] == "ANSWERED" and "reuse_check" not in check


def test_dropped_candidate_cannot_hide_an_unverified_outcome_or_write_on_empty_selection(device, tmp_path):
    raw = "本次审核必须核对项目目录。"
    d, p = _start(device, tmp_path, turns=(raw,))
    pages = Pages(d, p)
    check, = pages.call("review", dict(page=p["page"], notes=[_note(raw)]))["checks"]
    key = check["candidate_id"]
    point, = check["point_ids"]
    args = dict(page=p["page"], notes="approved", outcome="缺少独立核对结果。", skip_reason="unverified")
    invalid = dict(args, dispositions={key: "unverified", point: "transient"})
    assert pages.call("save", invalid)["error"] == "needs_review"
    assert pages.call("save", dict(args, dispositions={key: "unverified"}))["saved"]["status"] == "skipped"
    assert d.check(p["batch_id"])["review_status"] == "needs_attention"
    assert not read_project(p["project"])["memories"]


@pytest.mark.parametrize("raw,text", [
    ("升级后确认客户端默认仍是蓝色。", "客户端默认仍应是蓝色。"),
    ("删完确认工具默认还是 B。", "清理后工具默认仍应是 B。"),
    ("After the migration, check that the default is still blue.", "The default is still blue."),
])
@pytest.mark.parametrize("structured", [False, True])
def test_post_operation_recheck_does_not_assign_a_default(device, tmp_path, raw, text, structured):
    d, p = _start(device, tmp_path, turns=(raw,))
    draft = dict(_note(raw), text=text)
    if structured:
        draft.pop("m")
        draft["quote"] = {"user": raw}
    check, = d.review(p, [draft])["checks"]
    assert check["verdict"] == "PARTIAL" and "默认" in check["reason"]
    assert d.save(p, [draft])["error"] == "needs_review"
    assert not read_project(p["project"])["memories"]
    rule = _note(raw)
    assert d.review(p, [rule])["ready"]
    assert d.save(p, [rule])["readback_verified"]


def test_an_earlier_assignment_is_still_valid_when_a_later_turn_only_verifies_it(device, tmp_path):
    original = "带插图的导出任务默认用蓝色。"
    later = "升级后确认应用默认还是蓝色。"
    d, p = _start(device, tmp_path, turns=(original, later))
    note = dict(title="带插图的导出任务", quote=[{"user": original}, {"user": later}],
                text=original, why="维护带插图时的导出设置。")
    assert d.review(p, [note])["ready"]
    assert d.save(p, [note])["saved"] == 1


@pytest.mark.parametrize("raw", ["不要在正式库做。", "审核工作不得在主分支进行。"])
def test_bare_workspace_controls_warrant_a_lifetime_check(device, tmp_path, raw):
    d, p = _start(device, tmp_path, turns=(raw,))
    item, = d.review(p, [_note(raw)])["checks"]
    assert item["verdict"] == "ANSWERED" and item["reuse_check"]


@pytest.mark.parametrize("raw,text", [
    ("我确认导出默认还是蓝色。", "导出默认还是蓝色。"),
    ("I confirm the default is still blue.", "The default is still blue."),
    ("升级后确认客户端默认仍是蓝色。", "升级后核验客户端默认颜色是否为蓝色。"),
])
def test_default_confirmation_and_rephrased_checks_remain_usable(device, tmp_path, raw, text):
    d, p = _start(device, tmp_path, turns=(raw,))
    n = dict(_note(raw), text=text)
    assert d.review(p, [n])["ready"]
    assert d.save(p, [n])["readback_verified"]


@pytest.mark.parametrize("later", [
    "做另一轮导出对比，先别改工具默认。",
    "我们再看一批图片，先别改默认设置。",
])
def test_later_comparison_freezes_the_current_default_instead_of_revoking_it(device, tmp_path, later):
    original = "工具的插图导出默认用蓝色。"
    d, p = _start(device, tmp_path, turns=(original, "给我看前几张预览。", later))
    assert d.review(p, [_note(original)])["ready"]


@pytest.mark.parametrize("followups", [
    ("先别改工具默认。",),
    ("看看预览。", "先别改工具默认，取消默认蓝色的决定。"),
    ("看看预览。", "先别改成蓝色，工具默认先不动。"),
    ("看看预览。", "先别改工具默认。工具默认改用紫色。"),
])
def test_an_immediate_pause_or_real_correction_is_still_reviewed(device, tmp_path, followups):
    original = "工具的插图导出默认用蓝色。"
    d, p = _start(device, tmp_path, turns=(original, *followups))
    assert d.review(p, [_note(original)])["checks"][0]["verdict"] == "CONTRADICTED"


@pytest.mark.parametrize("text", [
    "本轮结算服务的接入和报表补齐工作不要在主分支做。",
    "针对这次工具维护审查，要求不要改动任何模板。",
    "本次审查中先不要修改现有配置。",
])
def test_prohibitions_explicitly_limited_to_this_review_stay_out_of_long_term_knowledge(device, tmp_path, text):
    d, p = _start(device, tmp_path, turns=(text,))
    pages = Pages(d, p)
    args = dict(page=p["page"], notes=[_note(text)])
    check, = pages.call("review", args)["checks"]
    assert check["verdict"] == "NOT_APPLICABLE"
    assert not d.save(p, args["notes"])["success"]
    assert not read_project(p["project"])["memories"]


@pytest.mark.parametrize("text", [
    "这次审查决定以后不要修改源文件。",
    "本轮交付后，每次审核都不要直接改模板。",
    "客户审查中不要修改已签字的单据。",
    "本轮工作保留旧版导出入口，另外开发新的预览功能。",
])
def test_ongoing_policy_is_not_a_scoped_ban(device, tmp_path, text):
    d, p = _start(device, tmp_path, turns=(text,))
    assert d.review(p, [_note(text)])["ready"]


@pytest.mark.parametrize("later,ok", [
    ("先别动当前的库存。\n报价表里还有默认结算选项。", True),
    ("明天再继续，先别跑结算。", True),
    ("月底任务先别用蓝色。", False),
    ("先别改默认。改为红色。", False),
])
def test_later_pause_must_target_the_default_not_an_unrelated_operation(device, tmp_path, later, ok):
    original = "结算工具的单据默认用蓝色。"
    d, p = _start(device, tmp_path, turns=(original, "先核对总金额。", later))
    assert d.review(p, [_note(original)])["ready"] is ok


@pytest.mark.parametrize("structured", [False, True])
def test_repeating_a_review_hold_without_its_time_limit_does_not_make_it_permanent(device, tmp_path, structured):
    first = "审查报价模板的字段和布局。先给我审查结论，别急着改文件。"
    hold = "我觉得你不要改我的报价模板吧"
    d, p = _start(device, tmp_path, turns=(first, "只读预览是什么意思？", hold))
    n = dict(_note(hold, "报价模板", 5), text="用户要求不要修改报价模板。")
    if structured:
        n.pop("m")
        n["quote"] = {"user": hold}
    assert d.review(p, [n])["checks"][0]["verdict"] == "NOT_APPLICABLE"
    assert not d.save(p, [n])["success"]
    assert not read_project(p["project"])["memories"]


@pytest.mark.parametrize("prior,later", [
    ("审查报价模板，先别改文件。", "以后不要改我的报价模板。"),
    ("审查物流清单，先别改文件。", "不要改我的报价模板。"),
    ("报价模板要保留。手续费不调整。\\n审查物流清单，先别改文件。", "不要改我的报价模板。"),
    ("请列一下报价模板的目录。", "不要改我的报价模板。"),
])
def test_a_distinct_policy_or_reviewed_object_is_not_a_repeated_hold(device, tmp_path, prior, later):
    d, p = _start(device, tmp_path, turns=(prior, later))
    assert d.review(p, [_note(later, m=3)])["ready"]
