"""Compare actual manual and worker reads of the same isolated archive."""

import pytest

from harness_mem.batch import agent
from harness_mem.distill import Distill
from test_authored_distill import _message, _open, _rewrite
from test_compressed_codex_evidence import REPORT, _write, archive as archive


def _short_turns(path):
    # 112 public messages in total. The earliest 48 omitted fragments add up
    # to 10,852 characters, well within one worker response.
    texts = [f"记录{n:03d}。".ljust(227 if n < 4 else 226 if n < 48 else 199, "甲") for n in range(110)]
    _rewrite(path, _write(path), *(_message("user", text) for text in texts))
    return texts


def test_worker_packs_short_gaps_without_changing_manual_reads(archive, tmp_path):
    path, _ = archive
    texts = _short_turns(path)
    d = Distill(tmp_path / "manual")
    p = _open(d)
    assert p["message_count"] == 112 and len(p["content"]) <= 13000
    assert p["audit"]["pending_messages"] == 48 and p["audit"]["pending_chars"] == 10852
    blocks = []
    while True:
        chunk = d.chunk(p)
        assert 0 < len(chunk["messages"]) <= 8
        assert sum(len(m["passage"]) for m in chunk["messages"]) <= 12000
        blocks.append(chunk["messages"])
        if not chunk["audit"]["pending_chars"]:
            break
    assert len(blocks) == 6
    worker = Distill(tmp_path / "worker")
    page = _open(worker)
    assert page["content"] == p["content"]
    pages = agent.Pages(worker, page)
    packed = pages.call("chunk", {"page": page["page"]})
    assert packed["messages"] == [m for block in blocks for m in block]
    assert [m["passage"] for m in packed["messages"]] == texts[:48]
    assert not packed["audit"]["pending_chars"]
    assert Distill(worker.data_dir).chunk(page)["messages"] == []


def test_background_open_fits_whole_small_archive_and_skips_extra_fetch(archive, tmp_path, monkeypatch):
    path, _ = archive
    texts = _short_turns(path)
    data = tmp_path / "batch"
    received = []

    def model(cfg, pages, receipt, *, inspection=None):
        if inspection is not None:
            assert inspection["candidates"] == []
            return {"items": [], "missing": []}
        p = pages.current
        assert p["expanded"] and not p["audit"]["pending_chars"] and len(p["content"]) <= 26000
        assert p["abbreviated"] == 0
        received.extend(line.split("] ", 1)[1] for line in p["content"].splitlines()[2:])
        assert not pages.call("chunk", {"page": p["page"]})["messages"]
        with pytest.raises(ValueError):
            Distill(data).chunk(p)
        assert pages.call("save", {"page": p["page"], "notes": [], "outcome": "合成阅读验证。",
                                   "skip_reason": "transient"})["saved"]["readback_verified"]

    monkeypatch.setattr(agent, "run_agent", model)
    receipt = {}
    agent.process({"data": data}, ["local"], receipt)
    assert received == texts
    assert receipt["done"] == ["local"]


@pytest.mark.parametrize("size", [26000, 26001])
def test_expanded_view_counts_labels_and_excludes_short_progress(archive, tmp_path, monkeypatch, size):
    path, _ = archive
    prefix = "[1 U] Suggest a batch policy.\n[2 A] Use a separate receipt for each batch.\n[4 U] "
    text = "丙" * (size - len(prefix))
    _rewrite(path, _write(path), _message("assistant", "我正在检查进度，请稍候。"), _message("user", text))
    checked = []

    def model(cfg, pages, receipt):
        p = pages.current
        assert "我正在检查进度" not in p["content"]
        if size == 26000:
            assert p["expanded"] and p["content"] == prefix + text
            assert p["omitted"] == 1 and p["audit"]["pending_chars"] == 0
        else:
            assert not p.get("expanded") and len(p["content"]) <= 13000
            expected = text[850:-700]
            assert p["audit"]["pending_chars"] == len(expected)
            first = pages.call("chunk", {"page": p["page"]})
            assert first["messages"][0]["passage"] == expected[:24000]
            second = pages.call("chunk", {"page": p["page"]})
            assert second["messages"][0]["passage"] == expected[24000:]
            assert second["audit"]["pending_chars"] == 0
        checked.append(True)

    monkeypatch.setattr(agent, "run_agent", model)
    agent.process({"data": tmp_path / "batch"}, ["local"], {})
    assert checked


def test_worker_caps_tiny_messages_and_resumes_in_order(archive):
    path, _ = archive
    texts = [f"条目{n:04d}。" for n in range(1100)]
    _rewrite(path, _write(path), *(_message("user", text) for text in texts))
    d = Distill()
    p = _open(d)
    expected = [text for text in [REPORT, *texts] if text not in p["content"]]
    assert len(expected) > 128
    result = agent.Pages(d, p).call("chunk", {"page": p["page"]})
    assert len(result["messages"]) == 128
    actual = [m["passage"] for m in result["messages"]]
    reloaded = Distill().open(batch_id=p["batch_id"])
    pages = agent.Pages(d, reloaded)
    while result["audit"]["pending_chars"]:
        result = pages.call("chunk", {"page": reloaded["page"]})
        assert 0 < len(result["messages"]) <= 128
        actual.extend(m["passage"] for m in result["messages"])
    assert actual == expected


def test_packed_redacted_offsets_can_resume_with_manual_reader(archive):
    path, _ = archive
    marker = "m" * 107
    text = "甲" * 22002 + marker + "乙" * 11004
    _rewrite(path, _write(path), _message("user", text))
    d = Distill()
    p = _open(d)
    assert marker not in str(p)
    first = agent.Pages(d, p).call("chunk", {"page": p["page"]})
    part, = first["messages"]
    assert part["offset"] == 850 and part["more"] == 24850
    assert len(part["passage"]) == 24000 and marker not in str(first)
    rest = Distill().chunk(p)
    tail, = rest["messages"]
    assert tail["offset"] == part["more"] and tail["more"] is None
    assert len(tail["passage"]) <= 12000
    assert part["passage"] + tail["passage"] == text.replace(marker, "[已遮蔽]")[850:-700]
    assert rest["audit"]["pending_chars"] == 0
    assert all(marker.encode() not in f.read_bytes() for f in d.data_dir.rglob("*") if f.is_file())


def test_interrupted_worker_read_does_not_advance_the_checkpoint(archive, monkeypatch):
    from harness_mem.commands import knowledge_packet

    path, _ = archive
    texts = _short_turns(path)
    d = Distill()
    p = _open(d)
    original = knowledge_packet.audit

    def interrupt(review, view, covered=()):
        if covered:
            raise InterruptedError("interrupted before the response was returned")
        return original(review, view, covered)

    with monkeypatch.context() as patch:
        patch.setattr(knowledge_packet, "audit", interrupt)
        with pytest.raises(InterruptedError):
            agent.Pages(d, p).call("chunk", {"page": p["page"]})
    recovered = Distill().open(batch_id=p["batch_id"])
    assert recovered["audit"] == p["audit"]
    retried = agent.Pages(d, recovered).call("chunk", {"page": recovered["page"]})
    assert [m["passage"] for m in retried["messages"]] == texts[:48]
    assert retried["audit"]["pending_chars"] == 0
