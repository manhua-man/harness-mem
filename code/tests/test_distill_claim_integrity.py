"""Exercise the same evidence checks through manual and queued archive submissions."""
import pytest

from harness_mem.batch.agent import Pages
from harness_mem.distill import Distill
from test_authored_distill import _message, _open, _rewrite
from test_codex_command_execution import _event
from test_compressed_codex_evidence import _write, archive as archive


def _page(archive, *statements):
    path, _ = archive
    _rewrite(path, _write(path), *(_message("user", text) for text in statements))
    d = Distill()
    return d, _open(d)


def _blocked(d, page, note, verdict="CONTRADICTED"):
    report = d.review(page, [note])
    assert not report["ready"] and report["checks"][0]["verdict"] == verdict, report
    result = d.save(page, [note])
    assert result.get("error") == "needs_review", result
    assert d.sessions(batch_id=page["batch_id"])["sessions"][0]["status"] == "pending"
    assert not (d.data_dir / "store_v2/canonical.sqlite").exists()


@pytest.mark.parametrize("raw,claim", [
    ("导出文件的默认格式固定为 CSV。", "导出文件的默认格式固定为 JSON。"),
    ("默认以 TSV 生成交付文件。", "交付文件采用 XML 作为默认格式。"),
    ("默认配色为蓝色。", "默认配色为红色。"),
    ("导出报告默认使用中文。", "导出报告默认使用英文。"),
    ("生产环境允许自动发布。", "测试环境允许自动发布。"),
    ("采购负责核对签收记录。", "销售负责核对签收记录。"),
    ("文件默认导出为 yaml。", "导出文件采用 toml 格式。"),
    ("The preferred file format is yaml.", "The preferred file format is toml."),
    ("Use blue for the default card color.", "Use red for the default card color."),
    ("导出默认采用 CSV。", "导出默认采用 CSV 和 JSON。"),
    ("启用自动发布。", "不要启用自动发布。"),
    ("禁止自动发布。", "启用自动发布。"),
    ("导出缓存保留 30 分钟。", "导出缓存保留 30 天。"),
    ("归档最多保留 3 周。", "归档最多保留 3 个月。"),
    ("导出至少需要 5 份凭证。", "导出最多需要 5 份凭证。"),
    ("The backup timeout is 30 seconds.", "Keep the backup timeout at 30 minutes."),
    ("上线前仅允许管理员导出。", "允许管理员导出。"),
    ("附件上限为 128 MiB。", "附件上限为 128 GiB。"),
    ("导出默认使用 CSV，只有旧版使用 JSON。", "导出默认使用 JSON，只有旧版使用 CSV。"),
    ("审核通过后才可以发布。", "可以发布。"),
    ("文件大小上限为 6 MB。", "文件大小上限为 6 Mb。"),
    ("保留三十分钟。", "保留三十天。"),
    ("草稿保留 5 天，定稿保留 30 天。", "草稿保留 30 天，定稿保留 5 天。"),
])
@pytest.mark.parametrize("structured", [False, True])
def test_rewrites_cannot_change_critical_values(archive, raw, claim, structured):
    d, page = _page(archive, raw)
    ref = {"quote": {"user": raw}} if structured else {"m": 3, "quote": raw}
    _blocked(d, page, dict(title="交付规则", text=claim, why="核对本项目日后的交付设置。", **ref))


@pytest.mark.parametrize("raw", [
    "今天调试用的临时端口是 45213，跑完就关。",
    "为了本次演示仅临时使用 8011 端口，结束后恢复。",
    "仅本次测试使用临时目录。",
    "For this run only, write the report to the scratch folder.",
    "你好啊",
    "Hello there!",
    "今天的测试全部通过。",
    "本轮回归测试 48 项通过，0 项失败。",
    "Tests passed today.",
    "谢谢。",
    "先留个草稿，是否采纳以后再说。",
    "这套画风是候选方案，还没定。",
])
def test_ephemeral_work_is_not_a_reusable_rule(archive, raw):
    d, page = _page(archive, raw)
    _blocked(d, page, dict(title="项目设置", text=raw, why="方便查找。"), "NOT_APPLICABLE")


@pytest.mark.parametrize("title,body", [
    ("默认导出 JSON", "默认导出 CSV。"),
    ("备份保留 30 天", "备份保留 30 分钟。"),
    ("启用自动发布", "不要启用自动发布。"),
    ("禁止自动发布", "启用自动发布。"),
])
def test_heading_cannot_reverse_the_statement(archive, title, body):
    d, page = _page(archive, body)
    _blocked(d, page, dict(title=title, text=body))


def test_correction_before_a_second_anchor_still_counts(archive):
    original = "导出文件默认格式为 CSV。"
    final = "以后导出只要 JSON，不用 CSV 了。"
    extra = "归档文件需要单独签收。"
    d, page = _page(archive, original, final, extra)
    stale = dict(title="导出设置", quote=[{"user": original}, {"user": extra}],
                 text=original + extra, why="确定后续交付。")
    _blocked(d, page, stale)
    _blocked(d, page, dict(title="导出格式", text=original))
    corrected = [dict(title="导出格式", text=final)]
    assert d.review(page, corrected)["ready"]
    old = {point["id"]: "superseded" for point in page["review_points"] if point["message"] == 3}
    assert d.save(page, corrected, dispositions=old)["saved"] == 1


def test_unrelated_correction_does_not_revoke_a_decision(archive):
    original = "默认以 CSV 保存导出数据。"
    d, page = _page(archive, original, "取消下周培训。")
    note = [dict(title="导出格式", text=original)]
    assert d.review(page, note)["ready"]
    assert d.save(page, note)["saved"] == 1


def test_queue_does_not_accept_unit_swap_on_direct_save(archive):
    raw = "备份最多保留 30 天。"
    d, page = _page(archive, raw)
    args = dict(page=page["page"], notes=[dict(title="备份规则", text="备份最多保留 30 年。",
                                           m=3, quote=raw, why="决定备份清理周期。")])
    result = Pages(d, page).call("save", args)
    assert result["error"] == "needs_review" and result["checks"][0]["verdict"] == "CONTRADICTED"
    assert not (d.data_dir / "store_v2/canonical.sqlite").exists()


def test_file_and_tool_claims_follow_the_same_unit_checks(archive):
    path, _ = archive
    raw = "默认缓存保留 30 分钟。"
    _rewrite(path, _write(path), _message("assistant", raw))
    (path.parents[2] / "policy.md").write_text(raw, encoding="utf8")
    d = Distill()
    page = _open(d)
    base = dict(title="缓存期限", text="默认缓存保留 30 天。")
    _blocked(d, page, dict(base, quote={"file": "policy.md", "quote": raw}))
    _blocked(d, page, dict(base, quote=[{"assistant": raw}, {"result": "Local result"}]))
    verified = [dict(base, text=raw, quote={"file": "policy.md", "quote": raw})]
    assert d.review(page, verified)["ready"]
    assert d.save(page, verified)["saved"] == 1


def test_successful_report_cannot_cite_a_failed_command(archive):
    path, _ = archive
    report = "All tests passed."
    _rewrite(path, _write(path), _event("run", "test result: FAILED. 2 passed; 1 failed", exit_code=1, status="failed"),
             _message("assistant", report))
    d = Distill()
    _blocked(d, _open(d), dict(title="Test outcome", text=report,
                               quote=[report, {"call": "cargo test", "result": "2 passed", "as": "execution"}]))


def test_operation_does_not_override_a_later_user_correction(archive):
    path, _ = archive
    original = "导出文件默认格式为 CSV。"
    _rewrite(path, _write(path), _message("user", original), _message("user", "以后导出只要 JSON，不用 CSV 了。"))
    d = Distill()
    _blocked(d, _open(d), dict(title="导出格式", text=original,
                               quote=[{"user": original}, {"result": "Local result"}]))


def test_a_real_operation_does_not_corroborate_approval(archive):
    path, _ = archive
    report = "用户已授权首次发布。"
    _rewrite(path, _write(path), _message("assistant", report))
    d = Distill()
    _blocked(d, _open(d), dict(title="发布决定", text=report,
                               quote=[{"assistant": report}, {"result": "Local result"}]), "UNANSWERED")


@pytest.mark.parametrize("raw,claim", [
    ("以后默认使用 CSV 格式导出文件。", "导出文件的默认格式为 CSV。"),
    ("导出缓存最多保留 30 分钟。", "缓存的保留上限为 30 分钟。"),
    ("导出缓存不得超过 30 分钟。", "缓存的保留上限为 30 分钟。"),
    ("不允许自动发布。", "禁止自动发布。"),
    ("只有审核通过后才可以导出。", "仅在审核通过后允许导出。"),
    ("默认使用 CSV，离线交付除外。", "默认交付格式为 CSV，离线交付除外。"),
    ("临时端口应始终由操作系统分配。", "临时端口由操作系统统一分配。"),
    ("请将缓存保留 30 分钟。", "缓存保留时间为 30 min。"),
    ("导出采用 CSV 格式。", "以 csv 格式导出。"),
    ("导出文件统一使用 UTF-8 编码。", "导出使用 UTF-8 编码。"),
    ("发布前必须等回归测试全部通过。", "回归测试全部通过后才能发布。"),
    ("导出默认使用中文。", "导出预设使用中文。"),
    ("项目里的素材默认由平台提供。", "项目素材默认由平台提供。"),
    ("每个提案必须附上两套候选方案。", "每个提案必须附上两套候选方案。"),
    ("Keep receipts for at most 30 days.", "Receipt retention is limited to a maximum of 30 days."),
])
def test_supported_paraphrases_still_pass(archive, raw, claim):
    d, page = _page(archive, raw)
    note = dict(title="后续交付规则", quote=raw, text=claim, why="后续交付时核对规则。")
    assert d.review(page, [note])["ready"]
    assert d.save(page, [note])["readback_verified"]
