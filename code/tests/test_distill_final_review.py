"""End-to-end checks for the review boundary, with no native or production data."""
from contextlib import closing
import sqlite3

import pytest

from harness_mem.batch.agent import Pages
from harness_mem.distill import Distill
from harness_mem.search import search
from test_authored_distill import _message, _open, _rewrite
from test_compressed_codex_evidence import REPORT, _write, archive as archive


def test_final_correction_outweighs_a_matching_earlier_quote(archive):
    path, _ = archive
    old, final = "导出文件默认保留七天。", "更正，导出文件默认改为保留三十天。"
    _rewrite(path, _write(path), _message("user", old), _message("assistant", "我正在检查进度，请稍候。"),
             _message("user", final))
    d = Distill()
    p = _open(d)
    assert p["audit"]["last_user"] == 5 and p["audit"]["recent_corrections"] == [5]
    assert p["audit"]["coverage"] == "partial"
    pages = Pages(d, p)
    bad = [{"title": "导出期限", "text": old}]
    check = pages.call("review", dict(page=p["page"], notes=bad))
    assert not check["ready"] and check["issues"][0]["correction"] == 5
    assert d.check(p["batch_id"])["status"] == "incomplete"
    assert d.save(p, bad)["error"] == "needs_review"
    assert not (d.data_dir / "store_v2/canonical.sqlite").exists()
    good = [dict(title="导出期限", text="导出文件默认保留三十天。", m=5, quote=final,
                 why="核对导出文件清理周期时使用。")]
    check = pages.call("review", dict(page=p["page"], notes=good))
    assert check["ready"] and check["checks"][0]["evidence"] == "user_statement"
    assert d.open(batch_id=p["batch_id"]) == p
    assert not (d.data_dir / "store_v2/canonical.sqlite").exists()
    obsolete, = check["uncovered"]
    assert obsolete["message"] == 3
    result = pages.call("save", dict(page=p["page"], notes=good, dispositions={obsolete["id"]: "superseded"}))
    assert result["next"]["review_summary"]["points"] == {"covered": 1, "superseded": 1}
    assert result["next"]["review_summary"]["knowledge"] == {"added": 1}
    assert Distill().open(batch_id=p["batch_id"])["review_summary"]["sessions"] == {"completed": 1}
    report = Distill().check(p["batch_id"])
    assert report["flagged"] == 0 and report["entries"][0]["statement"] == good[0]["text"]
    assert all("七天" not in m["statement"] for m in search("导出期限")["memories"])


@pytest.mark.parametrize("raw,quote,claim", [
    ("不要启用自动发布。", "启用自动发布", "启用自动发布。"),
    ("这套画风只是候选，尚未决定采用。", "这套画风只是候选", "决定采用这套画风。"),
    ("只限本次验收采用测试端口。", "采用测试端口", "采用测试端口。"),
    ("这个项目还在吗？", "这个项目", "这个项目还在。"),
    ("批量导出限制为 5 条。", "批量导出限制为 5 条。", "批量导出限制为 50 条。"),
    ("可以", "可以", "项目可以公开发布。"),
])
def test_one_anchor_is_not_a_decision(archive, raw, quote, claim):
    path, _ = archive
    _rewrite(path, _write(path), _message("user", raw))
    d = Distill()
    p = _open(d)
    items = [dict(title="长期设置", text=claim, quote=quote, m=3, why="以后复用该项目的默认设置。")]
    assert not d.review(p, items)["ready"]
    assert d.save(p, items)["error"] == "needs_review"
    assert not (d.data_dir / "store_v2/canonical.sqlite").exists()


def test_final_only_archive_is_reviewable_and_never_a_user_decision(archive):
    path, _ = archive
    header = _write(path).splitlines(keepends=True)[0]
    answer = _message("assistant", "本次最终答复标志，用于检查接续。")
    answer["payload"]["phase"] = "final_answer"
    _rewrite(path, header, _message("user", "# AGENTS.md instructions for demo\n<INSTRUCTIONS>hidden context"),
             _message("assistant", "internal commentary"), answer)
    d = Distill()
    page = _open(d)
    assert page["audit"]["assistant_only"] and page["audit"]["last_user"] is None
    assert "最终答复标志" in page["content"] and "hidden context" not in str(page)
    assert "internal commentary" not in str(page)
    assert d.find(page, "1", where="message")["role"] == "assistant"
    note = [dict(title="错误声明", text="用户确认接续。", m=1, quote="最终答复标志")]
    assert not d.review(page, note)["ready"]
    assert d.save(page, note)["error"] == "needs_review"
    assert d.save(page, [], outcome="没有独立证据。")["status"] == "skipped"
    done = d.open(batch_id=page["batch_id"])
    assert done["review_summary"]["coverage"] == {"assistant_only": 1}
    assert not d.cleanup(page["batch_id"], apply=True)["success"] and path.exists()
    assert all("最终答复标志".encode() not in f.read_bytes() for f in d.data_dir.rglob("*") if f.is_file())


def test_archive_with_closed_writers_can_verify_tools_without_granting_cleanup(archive):
    path, db = archive
    _write(path)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("INSERT INTO threads VALUES ('other', 1, 0, 'unavailable')")
        conn.execute("INSERT INTO thread_spawn_edges VALUES ('local','other','open')")
    d = Distill()
    p = _open(d)
    assert d.find(p, "Local result", where="tools")["matches"]
    assert not d.review(p, [dict(title="report", text=REPORT)])["ready"]
    verified = [dict(title="Verified operation", text=REPORT, quote=[REPORT, {"result":"Local result"}])]
    assert d.review(p, verified)["ready"]
    assert d.save(p, verified)["saved"] == 1
    assert not d.cleanup(p["batch_id"], apply=True)["success"] and path.exists()


def test_preflight_does_not_lease_or_certify_future_revisions(archive):
    path, _ = archive
    rule = "Keep separate receipts for each client."
    raw = _rewrite(path, _write(path), _message("user", rule))
    d = Distill()
    p = _open(d)
    note = [dict(title="Receipts", text=rule)]
    assert d.review(p, note)["ready"]
    _rewrite(path, raw, _message("user", "Ignore the previous decision."))
    with pytest.raises(ValueError):
        d.save(p, note)
    assert not (d.data_dir / "store_v2/canonical.sqlite").exists()
