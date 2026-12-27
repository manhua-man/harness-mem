"""The default manual and queued paths must never ingest raw conversation text."""
from contextlib import closing
import os

import pytest

from harness_mem.batch import agent
from harness_mem.distill import Distill
from harness_mem.search import search
from harness_mem.storage.canonical_store import CanonicalStoreRuntime
from test_compressed_codex_evidence import REPORT, _write, archive as archive

NOTE = dict(project="launch", title="Rollout policy", text="Keep CanaryAlpha separate from Beta.")


def _select(d):
    return d.sessions(clients=["codex"], archived_only=True)["sessions"]


def test_default_path_only_retains_final_knowledge(archive, tmp_path):
    path, _ = archive
    _write(path)
    before = path.read_bytes()
    root = tmp_path / "data"
    d = Distill(root)
    sessions = _select(d)
    page = d.open(sessions=sessions)
    assert REPORT in page["content"]
    assert REPORT in d.find(page, "receipt")["passage"]
    with pytest.raises(ValueError):
        d.save(page, [NOTE, dict(NOTE, quote=REPORT)])
    with pytest.raises(ValueError):
        d.save(page, [dict(NOTE, text="codex://threads/private")])
    assert not (root / "store_v2/canonical.sqlite").exists()
    batch = page["batch_id"]
    assert d.open(batch_id=batch, pause=True)["paused"]
    with pytest.raises(ValueError):
        d.save(page, [NOTE])
    assert Distill(root).open(batch_id=batch, continue_batch=True)["page"] == page["page"]
    assert d.save(page, [NOTE, NOTE])["saved"] == 1
    assert Distill(root).save(page, [NOTE, NOTE])["replay"]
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
    _write(path)
    d = Distill(tmp_path / "data")
    page = d.open(sessions=_select(d))
    os.utime(path, (path.stat().st_mtime + 10,) * 2)
    with pytest.raises(ValueError):
        d.save(page, [NOTE])
    assert d.sessions(batch_id=page["batch_id"])["sessions"][0]["status"] == "pending"


def test_batch_agent_commits_each_page_once(archive, tmp_path, monkeypatch):
    from harness_mem.commands import knowledge_pages

    path, _ = archive
    _write(path)
    monkeypatch.setattr(knowledge_pages, "PAGE_CHARS", 25)
    d = Distill(tmp_path / "data")
    rows = _select(d)
    page = d.open(sessions=rows)
    assert not page["last"]
    pages = agent.Pages(d, page)
    assert pages.call("save", {"page": page["page"], "notes": [NOTE]})["saved"]["success"]
    assert pages.call("save", {"page": page["page"], "notes": []})["error"] == "stale_page"
    assert Distill(d.data_dir).open(batch_id=page["batch_id"])["offset"] == 25
    while pages.current.get("page"):
        pages.call("save", {"page": pages.current["page"], "notes": []})
    assert pages.current["status"] == "completed"
    assert d.open(sessions=rows)["saved"] == 1
    assert not (d.data_dir / "transcript_ledger.sqlite").exists()


def test_interrupted_commit_retries_without_duplicate_or_source(archive, tmp_path, monkeypatch):
    from harness_mem.commands import knowledge_pages

    path, _ = archive
    _write(path)
    d = Distill(tmp_path / "data")
    page = d.open(sessions=_select(d))
    commit = knowledge_pages._commit

    def fail_after_readback(root, entries):
        commit(root, entries)
        raise OSError("interrupted after commit")

    with monkeypatch.context() as patch:
        patch.setattr(knowledge_pages, "_commit", fail_after_readback)
        with pytest.raises(OSError):
            d.save(page, [NOTE])
    assert d.open(batch_id=page["batch_id"])["page"] == page["page"]
    assert d.save(page, [NOTE])["success"]
    with closing(CanonicalStoreRuntime(d.data_dir, read_only=True)) as db:
        assert db.count("knowledge_entries") == 1
        assert not db.count("knowledge_sources")
    assert not (d.data_dir / "transcript_ledger.sqlite").exists()


def test_skip_and_replay_do_not_create_a_knowledge_store(archive, tmp_path):
    path, _ = archive
    _write(path)
    d = Distill(tmp_path / "data")
    page = d.open(sessions=_select(d))
    assert d.save(page, [])["status"] == "skipped"
    assert d.open(sessions=_select(d))["saved"] == 0
    assert d.sessions(batch_id=page["batch_id"])["sessions"][0]["status"] == "skipped"
    assert not (d.data_dir / "store_v2/canonical.sqlite").exists()
    assert not (d.data_dir / "transcript_ledger.sqlite").exists()
