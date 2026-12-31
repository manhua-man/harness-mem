"""A cited instruction can share a message with independent work and binding limits."""
import pytest

from harness_mem.distill import Distill
from test_authored_distill import _message, _open, _rewrite
from test_compressed_codex_evidence import _write, archive as archive


def _start(archive, source, quote, text=None, *, structured=False, later=()):
    path, _ = archive
    _rewrite(path, _write(path), _message("user", source), *[_message("user", value) for value in later])
    d = Distill()
    page = _open(d)
    citation = dict(quote={"user": quote}) if structured else dict(quote=quote, m=3)
    return d, page, dict(title="交付规则", text=text or quote, why="后续交付时逐项核对。", **citation)


@pytest.mark.parametrize("structured", [False, True])
@pytest.mark.parametrize("source,quote", [
    ("8-样册 (3).png 8-封面.png 交付封面用哑光纸。", "交付封面用哑光纸。"),
    ("8-旧稿 (3).png 8-总览.png5-标签.png 嗯，布局沿用旧稿，所以导航按日期、金额、备注排列。",
     "所以导航按日期、金额、备注排列。"),
    ("交付时完成：保留原稿的 9 条脚注，把插图打进离线包，再用完整样书走一遍预览。", "把插图打进离线包"),
    ("交付时完成：保留原稿的 9 条脚注，把插图打进离线包，再用完整样书走一遍预览。",
     "再用完整样书走一遍预览"),
    ("补齐清单，把样例接到验收环境，剩下的 4K 视频也继续补齐。", "补齐清单，把样例接到验收环境"),
    ("补齐清单，把样例接到验收环境，剩下的 4K 视频也继续补齐。", "剩下的 4K 视频也继续补齐"),
    ("先核对旧版本的 ZIP 包，附录要打包到离线版。你看还有遗漏吗？", "附录要打包到离线版。"),
    ("如果需要发票，打印两份，另外封面使用哑光纸。", "另外封面使用哑光纸。"),
    ("不要改动旧目录，另建一个模块，再将插件接入编辑器。", "再将插件接入编辑器。"),
])
def test_independent_requirements_exclude_other_actions_and_file_metadata(archive, source, quote, structured):
    d, page, note = _start(archive, source, quote, structured=structured)
    report = d.review(page, [note])
    assert report["ready"], report
    assert d.save(page, [note])["saved"] == 1


@pytest.mark.parametrize("raw,claim", [
    ("接入paperstudio。", "项目要接入 Paper Studio。"),
    ("接入 Paper Studio 工具。", "集成 PaperStudio 工具。"),
    ("我不打算用WidgetKit。", "项目不使用 WidgetKit。"),
    ("不要修改 base-package。", "保留 base-package 不变。"),
    ("不要对外分享文档。", "禁止对外分享文档。"),
])
def test_equivalent_negation_and_spacing_are_supported(archive, raw, claim):
    d, page, note = _start(archive, raw, raw, claim)
    checked = d.review(page, [note])
    assert checked["ready"], checked
    assert d.save(page, [note])["saved"] == 1


@pytest.mark.parametrize("source,quote", [
    ("未经批准，不得重建索引。", "重建索引"),
    ("如果审批通过，可以发布。", "可以发布"),
    ("仅限审计部门，开放发票记录。", "开放发票记录"),
    ("等访谈结束后，再导出录音。", "再导出录音"),
    ("仅供本次测试，启动共享服务。", "启动共享服务"),
    ("允许导出明细，仅限审计组。", "允许导出明细"),
    ("允许导出明细，只在审批后生效。", "允许导出明细"),
    ("公开日报，离线设备除外。", "公开日报"),
    ("开放接口。仅限测试环境。", "开放接口。"),
    ("开放接口。旧版除外。", "开放接口。"),
    ("开启日志，最多保留 2 天。", "开启日志"),
    ("保留 30 天。", "保留 3"),
    ("禁止开启自动更新。", "开启自动更新"),
    ("我不打算用 WidgetKit。", "用 WidgetKit"),
    ("不要改动 NightConsole。", "改动 NightConsole"),
    ("使用 NoSQL 作为存储。", "SQL 作为存储"),
    ("Use the full export only if users consent.", "Use the full export"),
    ("Keep the log, unless the customer opts out.", "Keep the log"),
    ("Allow the upload, at most 2 times per month.", "Allow the upload"),
    ("确认默认用 PDF。这个决定撤回。", "确认默认用 PDF。"),
    ("旧版布局是否保留？另外注意安全。", "旧版布局是否保留"),
])
def test_short_quotes_never_detach_binding_context(archive, source, quote):
    d, page, note = _start(archive, source, quote)
    assert not d.review(page, [note])["ready"]
    assert d.save(page, [note])["error"] == "needs_review"
    assert not (d.data_dir / "store_v2/canonical.sqlite").exists()


@pytest.mark.parametrize("source,quote,claim", [
    ("接入 Paper Studio 工具。", "接入 Paper Studio 工具。", "接入 Paper Backup 工具。"),
    ("禁止发布离线包，另外核实文件大小。", "禁止发布离线包", "发布离线包。"),
    ("不再使用 WidgetKit。", "不再使用 WidgetKit。", "使用 WidgetKit。"),
    ("导出为 CSV，确认完再交付。", "导出为 CSV", "导出为 XML。"),
])
def test_semantic_changes_still_require_review(archive, source, quote, claim):
    d, page, note = _start(archive, source, quote, claim)
    assert not d.review(page, [note])["ready"]
    assert d.save(page, [note])["error"] == "needs_review"


@pytest.mark.parametrize("later,expected", [
    ("没听懂，你说的不是改字体，而是把背景改成纯色？", True),
    ("我是说把字体改成无衬线，而是这个意思吗？", True),
    ("取消保留 old-layout，改为直接编辑这个模板。", False),
])
def test_later_change_must_name_the_subject_not_just_repeat_a_connective(archive, later, expected):
    source = "可以，但是你不要动 old-layout 而是另做一套。"
    d, page, note = _start(archive, source, source, later=(later,))
    assert d.review(page, [note])["ready"] is expected
    result = d.save(page, [note])
    assert result["success"] is expected
