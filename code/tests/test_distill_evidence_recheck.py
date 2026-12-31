"""A native operation must support the cited fact, and a withdrawal must win."""
import pytest

from harness_mem.batch.agent import Pages
from harness_mem.distill import Distill
from harness_mem.search import search
from test_authored_distill import _message, _open, _rewrite
from test_codex_command_execution import _event
from test_compressed_codex_evidence import _write, archive as archive


POLICY = "以后导出账单统一使用 CSV 格式。"
MEASURED = "缓存实际保留 30 分钟。"


def _review_archive(archive, *rows):
    path, _ = archive
    _rewrite(path, _write(path), *rows)
    d = Distill()
    return d, _open(d)


def _not_saved(d, page, note, verdict):
    preview = d.review(page, [note])
    assert not preview["ready"] and preview["checks"][0]["verdict"] == verdict, preview
    assert d.save(page, [note])["error"] == "needs_review"
    assert not (d.data_dir / "store_v2/canonical.sqlite").exists()


def _inspection(archive, claim, *, output=MEASURED, quote=None, phrase=None):
    command = "python inspect_cache.py"
    d, page = _review_archive(archive, _event("probe-cache", output, command=command.split()),
                              _message("assistant", claim))
    match, = d.find(page, quote or output, where="tools")["matches"]
    op = {"call": command, "result": quote or output, "as": "execution", "choice": match["choice"]}
    if phrase is not None:
        op["for"] = phrase
    return d, page, dict(title="运行参数", text=claim, quote=[{"assistant": claim}, op])


@pytest.mark.parametrize("claim,verdict", [
    ("缓存实际保留 30 天。", "CONTRADICTED"),
    ("缓存实际保留 15 分钟。", "CONTRADICTED"),
    ("应用已成功部署到生产环境。", "UNANSWERED"),
    ("日志实际保留 30 分钟。", "UNANSWERED"),
    ("缓存已成功部署到生产环境。", "UNANSWERED"),
])
def test_paired_execution_needs_matching_measurement_and_subject(archive, claim, verdict):
    d, page, note = _inspection(archive, claim)
    _not_saved(d, page, note, verdict)


def test_short_result_quote_does_not_hide_a_conflicting_unit(archive):
    d, page, note = _inspection(archive, "缓存实际保留 30 天。", quote="缓存实际保留 30")
    _not_saved(d, page, note, "CONTRADICTED")


@pytest.mark.parametrize("output,claim,quote", [
    ("默认导出格式 CSV", "默认导出格式 JSON", None),
    ("默认导出格式为红色。", "默认导出格式为蓝色。", None),
    ("缓存保留 30 分钟，日志保留 30 天。", "缓存保留 30 天。", "缓存保留 30 分钟"),
    ("缓存未启用自动回收。", "缓存启用自动回收。", "启用自动回收"),
    ("The winter palette fails contrast checks.", "The winter palette passes contrast checks.", None),
])
def test_matching_topic_cannot_override_a_conflicting_value_or_outcome(archive, output, claim, quote):
    d, page, note = _inspection(archive, claim, output=output, quote=quote)
    _not_saved(d, page, note, "CONTRADICTED")


def test_matching_format_can_be_kept(archive):
    d, page, note = _inspection(archive, "默认导出格式 CSV", output="默认导出格式 CSV")
    assert d.review(page, [note])["ready"]
    assert d.save(page, [note])["saved"] == 1


def test_an_operation_for_one_phrase_does_not_prove_an_unrelated_claim(archive):
    d, page, note = _inspection(archive, MEASURED + "应用已成功部署到生产环境。", phrase=MEASURED)
    _not_saved(d, page, note, "PARTIAL")


@pytest.mark.parametrize("claim", [MEASURED, "缓存保留时间为 30 分钟。"])
def test_measurement_can_be_retained_with_a_supported_paraphrase(archive, claim):
    d, page, note = _inspection(archive, claim)
    pages = Pages(d, page)
    args = dict(page=page["page"], notes=[note])
    assert pages.call("review", args)["ready"]
    saved = pages.call("save", args)
    assert saved["saved"]["saved"] == 1 and saved["next"]["readback_verified"]
    assert search("缓存", data_dir=d.data_dir)["memories"][0]["statement"].endswith(claim)


@pytest.mark.parametrize("later", [
    "这条先作废。",
    "这条撤销。",
    "先别做了，这个决定撤回。",
    "算了，今后给财务的账单一律用 JSON。",
    "今后账单一律使用 JSON。",
    "取消。",
])
@pytest.mark.parametrize("replies", [0, 2])
def test_short_withdrawal_or_changed_policy_supersedes_the_original(archive, later, replies):
    d, page = _review_archive(archive, _message("user", POLICY),
                              *[_message("assistant", f"收到，第 {i} 次确认。") for i in range(replies)],
                              _message("user", later))
    note = dict(title="账单导出", text=POLICY)
    _not_saved(d, page, note, "CONTRADICTED")
    assert d.review(page, [note])["issues"][0]["correction"] == page["audit"]["last_user"]


@pytest.mark.parametrize("other", [
    ["取消下周培训。"],
    ["上次说的培训先取消。"],
    ["算了，今后给财务的发票一律用 JSON。"],
    ["以后封面统一使用 PNG。"],
    ["以后打印合同用双面。", "这条先作废。"],
])
def test_unrelated_topic_and_its_withdrawal_leave_an_earlier_decision_intact(archive, other):
    d, page = _review_archive(archive, _message("user", POLICY), _message("assistant", "收到。"),
                              *[_message("user", body) for body in other])
    note = dict(title="账单导出", text=POLICY)
    assert d.review(page, [note])["ready"]
    # Other topics were deliberately left out of this export-only verification.
    other_points = {p["id"]: "out_of_scope" for p in page["review_points"] if p["message"] > 3}
    assert d.save(page, [note], dispositions=other_points)["saved"] == 1
