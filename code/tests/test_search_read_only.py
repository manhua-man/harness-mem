"""The ordinary host search must work with just the current SQLite file."""

from contextlib import closing
from hashlib import sha256
from pathlib import Path
import sqlite3

import pytest

from harness_mem.search import read_project, search
from harness_mem.storage.canonical_store import canonical_store_path
from test_global_memory_defaults import backend as backend, _seed


def _files(path: Path):
    return {p.relative_to(path): sha256(p.read_bytes()).hexdigest()
            for p in path.rglob("*") if p.is_file()}


def test_current_search_is_read_only_and_does_not_need_the_other_stores(backend, tmp_path, monkeypatch):
    expected = _seed(backend, "alpha", "Travel limit", "Keep one ticket per traveller.")
    _seed(backend, "beta", "Ticket price", "List the ticket price before payment.")
    data = tmp_path / "snapshot"
    db = canonical_store_path(data)
    db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db)) as snapshot:
        backend.structured_store._canonical._conn.backup(snapshot)
    before = _files(data)

    def reject_writer(*args, **kwargs):
        pytest.fail("A host search must not open the backend or record feedback")

    monkeypatch.setattr(type(backend), "init", reject_writer)
    monkeypatch.setattr("harness_mem.mcp.read_search_handlers._record_search_quality_signals", reject_writer)
    monkeypatch.setenv("HARNESS_MEM_DATA_DIR", str(data))
    assert len(search("")["memories"]) == 2
    candidates = search("ticket", detail="candidates", data_dir=data)["memories"]
    assert {row["project_name"] for row in candidates} == {"alpha", "beta"}
    selected = next(row for row in candidates if row["project_name"] == "alpha")
    opened = search("ticket", detail="full", read_cursor=selected["read_cursor"])["memories"]
    assert opened[0]["statement"] == expected.statement
    assert opened[0]["source"]["kind"] == "repository"
    assert search("price", scope="project", project_name="alpha")["status"] == "empty"
    assert _files(data) == before


def test_empty_broken_and_legacy_databases_are_never_initialized(tmp_path):
    missing = tmp_path / "new"
    assert search("anything", data_dir=missing)["status"] == "empty"
    assert not missing.exists()
    corrupt = canonical_store_path(tmp_path / "broken")
    corrupt.parent.mkdir(parents=True)
    corrupt.write_bytes(b"not a database")
    legacy = tmp_path / "legacy" / "structured" / "knowledge_entries"
    legacy.mkdir(parents=True)
    (legacy / "entry.json").write_text('{"id": "test"}', encoding="utf-8")
    before = _files(tmp_path)
    for folder in ("broken", "legacy"):
        assert search("anything", data_dir=tmp_path / folder)["status"] == "unavailable"
        assert read_project("test", data_dir=tmp_path / folder)["status"] == "unavailable"
    assert _files(tmp_path) == before


def test_natural_questions_allow_two_topic_pairs_without_promoting_a_single_pair(backend):
    entry = _seed(backend, "notebook", "摘要与指代", "先从摘要识别指代。")
    _seed(backend, "other", "摘要显示", "这里用粗体。")
    query = "如何处理摘要中的模糊指代？"
    assert [row["title"] for row in search(query, data_dir=backend.data_dir)["memories"]] == [entry.title]
    assert search("摘要与指代", data_dir=backend.data_dir)["memories"][0]["statement"] == entry.statement


def test_question_adverb_is_not_a_second_topic(backend):
    _seed(backend, "printing", "打印记录", "文件已经打印完毕，随后提示消失。")
    assert search("保管柜的标记是否已经消失？", data_dir=backend.data_dir)["status"] == "empty"
