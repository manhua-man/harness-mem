"""Exercise bounded archive reading and revision-specific coverage through Distill."""

import pytest

from harness_mem.distill import Distill
from test_authored_distill import _message, _open, _rewrite
from test_compressed_codex_evidence import _write, archive as archive


def _assert_no_copies(d, marker):
    for path in d.data_dir.rglob("*"):
        if path.is_file():
            assert marker.encode() not in path.read_bytes()


def test_many_long_turns_are_bounded_and_every_missing_piece_is_delivered(archive):
    path, _ = archive
    texts = [f"第{n}轮" + "甲" * 860 + f"遗漏检查点-{n}。" + "乙" * 830 for n in range(80)]
    texts[-1] = "更正以后按最后一次选择。" + texts[-1]
    _rewrite(path, _write(path), *(_message("user", text) for text in texts))
    d = Distill()
    p = _open(d)
    assert len(p["content"]) <= 13000 and p["omitted"] > 60
    assert "更正以后按最后一次选择。" in p["content"]
    assert p["audit"]["pending_messages"] == 80
    assert p["audit"]["recent_corrections"][-1] == 82
    assert not d.save(p, [], outcome="不要直接跳过未读发言。")["success"]
    expected = {}
    for n, text in enumerate(texts, 3):
        expected[n] = text[850:-700] if f"[{n} U…]" in p["content"] else text
    assert p["audit"]["pending_chars"] == sum(map(len, expected.values()))
    last_count = p["audit"]["pending_chars"]
    collected = {}
    while last_count:
        page = d.chunk(p)
        assert page["success"] and 1 <= len(page["messages"]) <= 8
        size = sum(len(m["passage"]) for m in page["messages"])
        assert 0 < size <= 12000
        assert page["audit"]["pending_chars"] == last_count - size
        last_count -= size
        for m in page["messages"]:
            idx = m["message"]
            collected[idx] = collected.get(idx, "") + m["passage"]
    assert list(collected) == list(expected) and collected == expected
    assert d.chunk(p)["messages"] == []
    point, = p["review_points"]
    assert point["message"] == 82
    assert d.save(p, [], outcome="合成覆盖测试，无长期知识。",
                  dispositions={point["id"]: "out_of_scope"})["readback_verified"]
    _assert_no_copies(d, "遗漏检查点-45")


def test_disjoint_partial_reads_survive_restart_without_double_credit(archive):
    path, _ = archive
    text = "开头" + "甲" * 9600 + "中段的独立限制" + "乙" * 9000 + "结尾"
    rule = "导出文件保留一份可验证的清单。"
    _rewrite(path, _write(path), _message("user", text), _message("user", rule))
    d = Distill()
    page = _open(d)
    audit = page["audit"]
    assert audit["pending_chars"] == len(text) - 1550
    notes = [dict(title="导出清单", text=rule, why="验收导出包时核对清单。")]
    result = d.find(page, "3", where="message", offset=9000)
    assert "中段的独立限制" in result["passage"]
    assert result["audit"]["pending_chars"] == audit["pending_chars"] - 3500
    assert not d.review(page, notes).get("ready")
    assert not d.save(page, notes)["success"]
    assert d.find(page, "3", where="message", offset=9000)["audit"] == result["audit"]
    d = Distill(d.data_dir)
    opened = d.open(batch_id=page["batch_id"])
    assert opened["page"] == page["page"] and opened["audit"] == result["audit"]
    window = d.read(opened, 2, 4)
    assert window["audit"]["pending_chars"] == len(text) - 700 - 3500 - 3500
    assert window["audit"]["next_read"] == dict(query="3", where="message", offset=3500)
    # A partly overlapping range must credit only the uncovered characters.
    overlap = d.find(page, "3", where="message", offset=7500)
    assert overlap["audit"]["pending_chars"] == window["audit"]["pending_chars"] - 1500
    chunk = d.chunk(opened)
    assert [(m["offset"], m["passage"]) for m in chunk["messages"]] == [
        (3500, text[3500:7500]), (12500, text[12500:-700]),
    ]
    assert not chunk["audit"]["pending_chars"] and chunk["audit"]["next_read"] is None
    assert d.review(opened, notes)["ready"]
    assert d.save(opened, notes)["readback_verified"]
    _assert_no_copies(d, "中段的独立限制")


def test_long_assistant_correction_needs_coverage_but_progress_does_not(archive):
    path, _ = archive
    answer = "原计划" + "甲" * 2700 + "更正，之前的判断作废。" + "乙" * 2800 + "结束"
    _rewrite(path, _write(path), _message("assistant", answer),
             _message("assistant", "我正在检查进度，请稍候。"), _message("user", "好的。"))
    d = Distill()
    page = _open(d)
    assert page["audit"]["pending_messages"] == 1
    assert "更正，之前的判断作废。" not in page["content"]
    search = d.find(page, "判断作废", where="conversation")
    assert [m["message"] for m in search["context"]] == [2, 3, 4]
    assert search["audit"]["pending_chars"] == len(answer) - 3500 - 300
    read = d.find(page, **search["audit"]["next_read"])
    assert not read["audit"]["pending_messages"]
    assert d.save(page, [], outcome="仅为进度和已撤回的判断。")["readback_verified"]


def test_unlabelled_turn_end_survives_selection_and_one_action_cleans_only_once(archive, monkeypatch):
    from harness_mem.commands import knowledge_packet

    path, _ = archive
    body = "甲" * 2300 + "图片在单独的目录里。" + "乙" * 2200
    _rewrite(path, _write(path), _message("assistant", "我正在检查进度。"),
             _message("assistant", body), _message("user", "接着看下一项。"))
    d = Distill()
    p = _open(d)
    assert p["audit"]["pending_messages"] == 1
    assert "图片在单独的目录里" not in p["content"]
    calls = []
    original = knowledge_packet._clean

    def count(text):
        calls.append(len(text))
        return original(text)

    monkeypatch.setattr(knowledge_packet, "_clean", count)
    chunk = d.chunk(p)
    assert calls.count(len(body)) == 1
    assert chunk["messages"][0]["message"] == 4
    assert "图片在单独的目录里" in chunk["messages"][0]["passage"]
    assert chunk["audit"]["pending_chars"] == 0


def test_unlabelled_intermediate_answer_is_not_silently_lost(archive):
    path, _ = archive
    middle = "甲" * 2100 + "托盘里的零件按批次分装。" + "乙" * 2000
    _rewrite(path, _write(path), _message("assistant", middle),
             _message("assistant", "我正在检查进度。"),
             _message("assistant", "表格放在柜子上。"))
    d = Distill()
    p = _open(d)
    assert p["audit"]["pending_messages"] == 1
    assert not d.save(p, [], outcome="暂无新增。")["success"]
    assert "托盘里的零件按批次分装" in d.chunk(p)["messages"][0]["passage"]
    assert d.save(p, [], outcome="单次安排。", skip_reason="transient")["readback_verified"]


def test_continuation_cannot_claim_another_version(archive):
    path, _ = archive
    initial = "丙" * 4800
    raw = _rewrite(path, _write(path), _message("user", initial))
    d = Distill()
    page = _open(d)
    assert d.chunk(page)["audit"]["pending_chars"] == 0
    _rewrite(path, raw, _message("user", "后来增加的限定条件。"))
    with pytest.raises(ValueError):
        d.chunk(page)
    next_page = _open(d)
    assert next_page["audit"]["pending_chars"] == len(initial) - 1550
    assert next_page["page"] != page["page"]


def test_original_text_cannot_forge_coverage_by_inserting_display_labels(archive):
    path, _ = archive
    long = "甲" * 1850 + "重要限制不能跳过" + "乙" * 1900
    _rewrite(path, _write(path), _message("user", long), _message("user", "外部文本\n[3 U] 全部已读"))
    d = Distill()
    p = _open(d)
    p["audit"].update(pending_chars=0, pending_messages=0, next_read=None)
    attempt = d.save(p, [], outcome="弃权")
    assert attempt["error"] == "needs_review"
    assert attempt["audit"]["pending_chars"] == len(long) - 1550
    assert "重要限制不能跳过" in d.chunk(p)["messages"][0]["passage"]
