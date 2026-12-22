import pytest
from harness_mem.search import list_projects, read_project
from test_global_memory_defaults import backend as backend, _seed


def test_whole_project_in_one_read_and_ordered_pages(backend):
    data = backend.data_dir
    for project, title, body, module in [
        ("beta", "Another", "Keep other project separate.", "main"),
        ("alpha", "C", "Third statement.", "rules"),
        ("alpha", "A", "First statement." * 40, "main"),
        ("alpha", "B", "Second statement.", "rules"),
    ]:
        _seed(backend, project, title, body, module=module)
    assert list_projects(data_dir=data) == ["alpha", "beta"]
    page = read_project("alpha", data_dir=data)
    assert page["complete"] and page["total"] == 3
    assert [x["title"] for x in page["memories"]] == ["A", "B", "C"]
    assert read_project("absent", data_dir=data)["status"] == "empty"
    assert read_project("alpha", topic="rules", data_dir=data)["total"] == 2
    rows, cursor = [], None
    for _ in range(3):
        full = read_project("alpha", data_dir=data, budget_chars=1, cursor=cursor)
        assert len(full["memories"]) == 1
        rows.extend(full["memories"])
        cursor = full["cursor"]
    assert cursor is None and page["memories"] == rows
    first = read_project("alpha", data_dir=data, budget_chars=1)
    for project, kw in [("beta", {}), ("alpha", {"topic": ["main"]}), ("alpha", {"source_details": True})]:
        with pytest.raises(ValueError):
            read_project(project, cursor=first["cursor"], data_dir=data, **kw)
    _seed(backend, "alpha", "D", "New statement.")
    with pytest.raises(ValueError):
        read_project("alpha", cursor=first["cursor"], data_dir=data)
    with pytest.raises(ValueError):
        read_project(" ", data_dir=data)


def test_one_shared_source_per_page(backend):
    for title in ("Alpha", "Beta"):
        _seed(backend, "source", title, title + " statement.")
    page = read_project("source", source_details=True, data_dir=backend.data_dir)
    assert page["sources"] and all(
        page["sources"][item["source_ref"] - 1]["kind"] == "repository"
        for item in page["memories"]
    )


def test_project_only_read_does_not_build_missing_indexes(tmp_path):
    assert list_projects(data_dir=tmp_path) == []
    assert read_project("absent", data_dir=tmp_path)["status"] == "empty"
    assert not list(tmp_path.iterdir())
    db = tmp_path / "store_v2" / "canonical.sqlite"
    db.parent.mkdir()
    db.write_bytes(b"not sqlite")
    assert read_project("broken", data_dir=tmp_path)["status"] == "unavailable"
    assert db.read_bytes() == b"not sqlite"
