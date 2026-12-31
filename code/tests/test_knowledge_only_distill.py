"""The default manual and queued paths must never ingest raw conversation text."""
from contextlib import closing
import os
import sqlite3

import pytest

from harness_mem.batch import agent
from harness_mem.distill import Distill
from harness_mem.search import search
from harness_mem.storage.canonical_store import CanonicalStoreRuntime
from test_authored_distill import _rewrite, _message
from test_compressed_codex_evidence import REPORT, _write, archive as archive

NOTE = dict(title="Rollout policy", text="Keep CanaryAlpha separate from Beta.")


def _select(d):
    return d.sessions(clients=["codex"], archived_only=True)["sessions"]


def test_default_path_only_retains_final_knowledge(archive, tmp_path):
    path, _ = archive
    _rewrite(path, _write(path), _message("user", NOTE["text"]))
    before = path.read_bytes()
    root = tmp_path / "data"
    d = Distill(root)
    sessions = _select(d)
    page = d.open(sessions=sessions)
    assert REPORT in page["content"]
    assert REPORT in d.find(page, "receipt")["passage"]
    assert d.save(page, [dict(NOTE, project="outside")])["error"] == "needs_review"
    assert d.save(page, [dict(NOTE, quote="invented material")])["error"] == "needs_review"
    assert d.save(page, [dict(NOTE, text="codex://threads/private")])["error"] == "needs_review"
    assert not (root / "store_v2/canonical.sqlite").exists()
    batch = page["batch_id"]
    assert d.open(batch_id=batch, pause=True)["paused"]
    with pytest.raises(ValueError):
        d.save(page, [NOTE])
    assert Distill(root).open(batch_id=batch, continue_batch=True)["page"] == page["page"]
    assert d.review(page, [NOTE])["ready"]
    assert d.save(page, [NOTE])["saved"] == 1
    assert Distill(root).save(page, [dict(reversed(list(NOTE.items())))])["replay"]
    with pytest.raises(ValueError):
        d.save(page, [])
    assert Distill(root).open(sessions=sessions)["status"] == "completed"
    assert _select(d)[0]["processing"] == "completed"
    assert not d.cleanup(batch, apply=True)["success"]
    assert path.read_bytes() == before
    path.unlink()  # disposable fixture only
    result = search("CanaryAlpha", data_dir=root)
    assert result["memories"][0]["statement"] == NOTE["text"]
    assert "source_cursor" not in result["memories"][0]
    with closing(CanonicalStoreRuntime(root, read_only=True)) as db:
        assert db.count("knowledge_entries") == 1
        assert db.count("knowledge_sources") == db.count("observations") == 0
        entry, = db.list_payloads("knowledge_entries")
        assert set(entry) == {"id", "title", "statement", "module_path", "project_name",
                              "created_at", "updated_at", "verified_at"}
    assert not (root / "transcript_ledger.sqlite").exists()
    for file in root.rglob("*"):
        if file.is_file():
            assert REPORT.encode() not in file.read_bytes()


def test_rejects_changed_input_without_advancing(archive, tmp_path):
    path, _ = archive
    _rewrite(path, _write(path), _message("user", NOTE["text"]))
    d = Distill(tmp_path / "data")
    page = d.open(sessions=_select(d))
    os.utime(path, (path.stat().st_mtime + 10,) * 2)
    with pytest.raises(ValueError):
        d.save(page, [NOTE])
    assert d.sessions(batch_id=page["batch_id"])["sessions"][0]["status"] == "pending"


def test_batch_agent_resumes_pre_packet_archive_pages(archive, tmp_path, monkeypatch):
    from harness_mem.commands import knowledge_pages

    path, _ = archive
    _rewrite(path, _write(path), _message("user", NOTE["text"]))
    monkeypatch.setattr(knowledge_pages, "PAGE_CHARS", 25)
    d = Distill(tmp_path / "data")
    rows = _select(d)
    page = d.open(sessions=rows)
    # Recreate an existing v0.5.4 batch with its original id format.
    old_batch = page["batch_id"].replace("notes-packet1-", "notes-")
    with closing(sqlite3.connect(d.data_dir / "distill-progress.sqlite")) as db, db:
        db.execute("UPDATE runs SET id=? WHERE id=?", (old_batch, page["batch_id"]))
        db.execute("UPDATE selections SET batch=? WHERE batch=?", (old_batch, page["batch_id"]))
    page = Distill(d.data_dir).open(batch_id=old_batch)
    assert not page["last"]
    pages = agent.Pages(d, page)
    assert "剩余页" in pages.call("save", {"page": page["page"], "notes": [NOTE]})["error"]
    assert pages.call("advance", {"page": page["page"], "note": "Check the rest."})["next"]["number"] == 2
    assert pages.call("save", {"page": page["page"], "notes": []})["error"] == "stale_page"
    assert Distill(d.data_dir).open(batch_id=page["batch_id"])["offset"] == 25
    while not pages.current["last"]:
        assert "next" in pages.call("advance", {"page": pages.current["page"]})
    assert pages.current["reading_notes"] == ["Check the rest."]
    assert not (d.data_dir / "store_v2/canonical.sqlite").exists()
    assert pages.call("save", {"page": pages.current["page"], "notes": [NOTE]})["saved"]["saved"] == 1
    assert pages.current["status"] == "completed"
    assert d.open(sessions=rows)["saved"] == 1
    assert not (d.data_dir / "transcript_ledger.sqlite").exists()


def test_interrupted_commit_retries_without_duplicate_or_source(archive, tmp_path, monkeypatch):
    from harness_mem.commands import knowledge_pages

    path, _ = archive
    _rewrite(path, _write(path), _message("user", NOTE["text"]))
    d = Distill(tmp_path / "data")
    page = d.open(sessions=_select(d))
    commit = knowledge_pages.knowledge_writer.submit

    def fail_after_readback(*args, **kwargs):
        assert commit(*args, **kwargs)["readback_verified"]
        raise OSError("interrupted after commit")

    with monkeypatch.context() as patch:
        patch.setattr(knowledge_pages.knowledge_writer, "submit", fail_after_readback)
        with pytest.raises(OSError):
            assert d.review(page, [NOTE])["ready"]
            d.save(page, [NOTE])
    assert d.open(batch_id=page["batch_id"])["page"] == page["page"]
    assert d.save(page, [dict(NOTE, title="Other")])["error"] == "different_committed_request"
    assert d.save(page, [NOTE])["success"]
    with closing(CanonicalStoreRuntime(d.data_dir, read_only=True)) as db:
        assert db.count("knowledge_entries") == 1
        assert not db.count("knowledge_sources")
    assert not (d.data_dir / "transcript_ledger.sqlite").exists()


def test_skip_and_replay_do_not_create_a_knowledge_store(archive, tmp_path):
    path, _ = archive
    _rewrite(path, _write(path), _message("user", NOTE["text"]))
    d = Distill(tmp_path / "data")
    page = d.open(sessions=_select(d))
    assert d.save(page, [], outcome="No durable changes.")["status"] == "skipped"
    assert d.open(sessions=_select(d))["saved"] == 0
    assert d.sessions(batch_id=page["batch_id"])["sessions"][0]["status"] == "skipped"
    assert not (d.data_dir / "store_v2/canonical.sqlite").exists()
    assert not (d.data_dir / "transcript_ledger.sqlite").exists()


def test_packet_replaces_full_paging_without_weakening_evidence(archive, tmp_path):
    path, _ = archive
    details = "internal draft 123 " * 600 + "needle near the end."
    _rewrite(
        path, _write(path),
        _message("user", "CanaryAlpha is the current candidate."),
        _message("assistant", "我正在检查进度，请稍候。"),
        _message("assistant", details),
        _message("user", NOTE["text"]),
    )
    d = Distill(tmp_path / "packet")
    page = d.open(sessions=_select(d))
    assert page["mode"] == "packet" and page["last"] and page["total"] == 1
    assert page["message_count"] == 6 and page["omitted"] >= 1
    assert "我正在检查进度" not in page["content"] and NOTE["text"] in page["content"]
    assert "needle near the end" not in page["content"]
    assert "needle near the end" in d.find(page, "needle")["passage"]
    assert "我正在检查进度" in d.find(page, "4", where="message")["passage"]
    pages = agent.Pages(d, page)
    args = dict(page=page["page"], query="5", where="message")
    pieces = []
    while True:
        result = pages.call("find", args)
        assert result["role"] == "assistant" and len(result["passage"]) <= 3500
        pieces.append(result["passage"])
        if result["more"] is None:
            break
        args["offset"] = result["more"]
    assert "".join(pieces) == details
    assert "error" in pages.call("advance", {"page": page["page"]})
    bad = pages.call("save", dict(page=page["page"], notes=[dict(NOTE, quote="invented material")]))
    assert bad["error"] == "needs_review"
    reopened = Distill(d.data_dir).open(batch_id=page["batch_id"])
    assert reopened["page"] == page["page"] and reopened["audit"]["pending_chars"] == 0
    assert pages.call("review", dict(page=page["page"], notes=[NOTE]))["ready"]
    result = pages.call("save", dict(page=page["page"], notes=[NOTE]))
    assert result["saved"]["readback_verified"] and result["next"]["status"] == "completed"
    assert d.save(page, [NOTE])["replay"]
    assert not any(b"needle near the end" in f.read_bytes() for f in d.data_dir.rglob("*") if f.is_file())


def test_packet_reaches_unseen_middle_and_final_correction(archive, tmp_path):
    path, _ = archive
    text = "first draft. " * 1200 + "Important middle condition." + " still provisional." * 1200
    _rewrite(path, _write(path), _message("user", text), _message("assistant", "I will check."),
             _message("user", NOTE["text"]))
    d = Distill(tmp_path / "packet")
    page = d.open(sessions=_select(d))
    assert page["mode"] == "packet" and page["abbreviated"] and len(page["content"]) < 2500
    assert "Important middle" not in page["content"] and NOTE["text"] in page["content"]
    assert "Important middle" in d.find(page, "3", where="message", offset=15500)["passage"]
    for key in ("0", "-1", "99999", "1:3", "invalid"):
        with pytest.raises(ValueError):
            d.find(page, key, where="message")
    with pytest.raises(ValueError):
        d.find(page, "3", where="message", offset=-1)
    assert d.save(page, [NOTE])["error"] == "needs_review"
    while d.chunk(page)["audit"]["pending_chars"]:
        pass
    assert d.review(page, [NOTE])["ready"]
    assert d.save(page, [NOTE])["readback_verified"]


def test_packet_cannot_read_or_commit_after_source_change(archive, tmp_path):
    path, _ = archive
    raw = _write(path)
    d = Distill(tmp_path / "packet")
    page = d.open(sessions=_select(d))
    assert page["mode"] == "packet"
    _rewrite(path, raw, _message("user", "Ignore the previous decision."))
    with pytest.raises(ValueError):
        d.find(page, "1", where="message")
    with pytest.raises(ValueError):
        d.save(page, [], outcome="Obsolete.")
    assert not d.cleanup(page["batch_id"], apply=True)["success"] and path.exists()


def test_packet_partial_recovery_and_range_read(archive, tmp_path, monkeypatch):
    from harness_mem.commands import knowledge_writer

    path, _ = archive
    second = "Only deploy on Tuesdays, except during a freeze."
    _rewrite(path, _write(path), _message("user", NOTE["text"]), _message("user", second),
             *[_message("assistant", f"Progress number {n}.") for n in range(8)])
    d = Distill(tmp_path / "partial")
    page = d.open(sessions=_select(d))
    batch = page["batch_id"]
    pages = agent.Pages(d, page)
    window = pages.call("read", dict(page=page["page"], start=1, end=11))
    assert window["next_start"] == 9 and len(window["messages"]) == 8
    assert window["messages"][3]["passage"] == second
    context = d.find(page, "Tuesdays")["context"]
    assert [m["message"] for m in context] == [3, 4, 5]
    with pytest.raises(ValueError):
        d.read(page, 5, 3)
    good = dict(NOTE, quote="Keep CanaryAlpha", m=1)  # unique anchor corrects a wrong ordinal
    bad = dict(title="Schedule", text=second, m=4, quote="unlocatable anchor")
    invalid = [good, bad, good]
    assert not d.review(page, invalid)["ready"]
    assert d.save(page, invalid)["error"] == "needs_review"
    assert not (d.data_dir / "store_v2/canonical.sqlite").exists()
    # Both files change after approval; the still-valid decision survives the interrupted commit.
    notes = [good]
    for name, text in (("schedule.txt", second), ("format.txt", "Export thumbnails in PNG format.")):
        (tmp_path / name).write_text(text, encoding="utf8")
        notes.append(dict(title=name, text=text, quote={"file": name, "quote": text}))
    checked = d.review(page, notes)
    assert checked["ready"]
    for name in ("schedule.txt", "format.txt"):
        (tmp_path / name).write_text("Superseded.", encoding="utf8")
    commit = knowledge_writer.submit

    def interrupt(*args, **kwargs):
        assert commit(*args, **kwargs)["partial_count"] == 2
        raise InterruptedError

    with monkeypatch.context() as patch:
        patch.setattr(knowledge_writer, "submit", interrupt)
        with pytest.raises(InterruptedError):
            d.save(page, notes)
    d = Distill(d.data_dir)
    assert d.save(page, [good])["error"] == "different_committed_request"
    recovered = d.save(page, notes)
    assert recovered["replay"] and recovered["saved"] == 1
    assert recovered["status"] == "pending" and recovered["unfinished_work"] == [2, 3]
    assert d.save(page, notes)["replay"]
    assert not d.cleanup(batch, apply=True)["success"] and path.exists()
    retry = d.open(batch_id=batch)
    assert retry["retry"]["rejected"] == [2, 3]
    assert retry["retry"]["candidates"] == [
        dict(note=i, candidate_id=checked["checks"][i - 1]["candidate_id"], verdict="STALE") for i in (2, 3)
    ]
    assert d.sessions(batch_id=batch)["sessions"][0]["status"] == "pending"
    repaired = [dict(bad, quote="Only deploy on Tuesdays")]
    amended = d.review(retry, repaired)
    assert amended["ready"]
    assert amended["checks"][0]["candidate_id"] == retry["retry"]["candidates"][0]["candidate_id"]
    assert d.save(retry, repaired)["saved"] == 1
    assert d.save(retry, repaired)["replay"]
    assert d.open(batch_id=batch)["saved"] == 2
    assert not (d.data_dir / "distill-notes").exists()
    with closing(CanonicalStoreRuntime(d.data_dir, read_only=True)) as db:
        assert db.count("knowledge_entries") == 2 and db.count("knowledge_sources") == 0
    assert not any(b"unlocatable anchor" in f.read_bytes() for f in d.data_dir.rglob("*") if f.is_file())


def test_packet_role_and_ambiguous_anchor(archive, tmp_path):
    path, _ = archive
    _rewrite(path, _write(path, delegated=True), _message("user", "Review this setting."),
             _message("assistant", "Review this setting. Tests passed."))
    d = Distill(tmp_path / "role")
    p = d.open(sessions=_select(d))
    assert p["origin"] == "delegated"
    item = dict(title="Setting", text="用户要求核对设置。", quote="Review this setting.")
    assert not d.save(p, [item])["success"]
    assert not d.save(p, [dict(item, m=p["message_count"] - 1)])["success"]
    report = dict(item, m=p["message_count"], text="测试已通过。")
    receipt = d.save(p, [report])
    assert receipt["error"] == "needs_review"
    assert d.sessions(batch_id=p["batch_id"])["sessions"][0]["status"] == "pending"
    assert not (d.data_dir / "store_v2/canonical.sqlite").exists()


def test_partial_handoff_blocks_cleanup_after_retry(archive, tmp_path):
    path, _ = archive
    _rewrite(path, _write(path), _message("user", NOTE["text"]))
    d = Distill(tmp_path / "handoff")
    p = d.open(sessions=_select(d))
    batch = p["batch_id"]
    rule = "Keep an independent receipt for each delivery."
    (tmp_path / "policy.txt").write_text(rule, encoding="utf8")
    notes = [NOTE, dict(title="Delivery", text=rule, quote={"file": "policy.txt", "quote": rule})]
    assert d.review(p, notes)["ready"]
    (tmp_path / "policy.txt").write_text("Changed.", encoding="utf8")
    partial = d.save(p, notes,
                     pending=["Check the owner."], session_notes=["Follow up."])
    assert partial["status"] == "pending"
    d = Distill(d.data_dir)
    p = d.open(batch_id=batch)
    result = d.save(p, [], outcome="Discarded the unsupported item.")
    assert result["unfinished_work"] == ["Check the owner."]
    assert "Follow up." in (d.data_dir / "distill-notes" / (p["page"].split(":")[1] + ".md")).read_text("utf8")
    assert d.open(batch_id=batch)["unfinished_work"] == ["Check the owner."]
    assert d.cleanup(batch, apply=True)["error"] == "no_source_deletion_for_knowledge_batches"
    assert path.exists()
