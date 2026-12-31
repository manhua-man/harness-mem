"""Current facts depend on the verified workspace, not only on a valid knowledge receipt."""
from contextlib import closing
import json
import os
import sqlite3

import pytest

from harness_mem.commands import knowledge_writer
from harness_mem.distill import Distill
from harness_mem.search import read_project, search
from harness_mem.storage.canonical_store import CanonicalStoreRuntime
from test_distill_project_scope import device as device


def open_page(d, write, root, sid, request="请查导出格式。"):
    root.mkdir(exist_ok=True)
    write(sid, root, request)
    row, = (r for r in d.sessions(clients=["codex"])["sessions"] if r["session_id"] == sid)
    return d.open(sessions=[row])


def policy(fmt):
    statement = f"导出记录采用 {fmt} 格式。"
    return dict(title="导出记录的格式", text=statement, quote={"file": "policy.md", "quote": statement},
                why="核实交付文件格式。")


def save(d, page, note):
    preview = d.review(page, [note])
    assert preview["ready"], preview
    result = d.save(page, [note])
    assert result["readback_verified"], result
    return result


def bindings(d, batch):
    with closing(sqlite3.connect((d.data_dir / "distill-progress.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        proof, = db.execute("SELECT receipt FROM work JOIN selections USING(job) WHERE batch=?", (batch,)).fetchone()
    return json.loads(proof)["bindings"]


@pytest.mark.parametrize("change,flag", [
    ("changed", "stale_file"), ("missing", "missing_file"), ("unsafe", "unverified_file"),
    ("detached", "unverified_file"),
])
def test_stale_evidence_is_not_a_current_fact_and_can_be_replaced(device, tmp_path, change, flag):
    d, write = device
    root = tmp_path / "exports"
    page = open_page(d, write, root, "first")
    batch = page["batch_id"]
    old, new = policy("JSON"), policy("CSV")
    file = root / "policy.md"
    file.write_text(old["text"] + "\nprivate test annotation", "utf8")
    assert save(d, page, old)["saved"] == 1
    assert read_project("exports")["memories"][0]["statement"] == old["text"]
    assert search("导出记录", detail="full")["memories"][0]["statement"] == old["text"]
    proof = bindings(d, batch)
    assert knowledge_writer.can_cleanup(d.data_dir, proof)
    assert Distill().check(batch)["flagged"] == 0
    with closing(CanonicalStoreRuntime(d.data_dir, read_only=True)) as store:
        before, = store.list_payloads("knowledge_entries")
        # Previous readers reject additional payload fields.
        assert set(before) == {"id", "project_name", "module_path", "title", "statement",
                               "verified_at", "created_at", "updated_at"}
        attestation = store.knowledge_file_bindings()[("exports", before["id"])]
        assert list(attestation["file_dependencies"]) == ["policy.md"]
        assert attestation["file_version"] == proof[0]["file_version"]
        assert "file_dependencies" not in proof[0]
        assert "private test annotation" not in str(attestation) and str(root) not in str(attestation)
        assert "private test annotation" not in str(before) and str(root) not in str(before)
        assert store.count("knowledge_sources") == 0
    if change == "changed":
        stat = file.stat()
        file.write_text(new["text"] + "\nprivate test annotation ", "utf8")
        assert file.stat().st_size == stat.st_size
        os.utime(file, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    elif change == "missing":
        file.unlink()
    elif change == "unsafe":
        file.unlink()
        file.mkdir()
    else:
        with closing(sqlite3.connect(d.data_dir / "distill-progress.sqlite")) as db, db:
            db.execute("DELETE FROM namespaces WHERE project='exports'")
    assert not knowledge_writer.can_cleanup(d.data_dir, proof)
    assert not search("导出记录", detail="full")["memories"]
    assert not read_project("exports")["memories"]
    report = Distill().check(batch)
    entry, = report["entries"]
    assert entry["statement"] == old["text"] and flag in entry["attention"]
    assert report["flagged"] == 1 and report["readback_verified"]
    with closing(CanonicalStoreRuntime(d.data_dir, read_only=True)) as store:
        assert store.list_payloads("knowledge_entries") == [before]
    if change == "unsafe":
        file.rmdir()
    file.write_text(new["text"], "utf8")
    follow = open_page(d, write, root, "second")
    match, = d.find(follow, "导出记录", where="knowledge")["matches"]
    assert match["choice"] == entry["choice"] and "stale_file" in match["attention"]
    outdated = d.review(follow, [new])
    assert not outdated["ready"] and outdated["issues"][0]["existing"][0]["choice"] == match["choice"]
    assert outdated["checks"][0]["verdict"] == "STALE"
    assert save(d, follow, dict(new, replace=match["choice"]))["removed_count"] == 1
    assert read_project("exports")["memories"][0]["statement"] == new["text"]
    assert search("导出记录")["memories"][0]["statement"] == new["text"]
    assert Distill().check(follow["batch_id"])["flagged"] == 0
    assert "superseded" in Distill().check(batch)["entries"][0]["attention"]


def test_reverification_rebinds_an_unchanged_statement_without_copying_the_file(device, tmp_path):
    d, write = device
    root = tmp_path / "garden"
    first = open_page(d, write, root, "one")
    file = root / "policy.md"
    note = policy("JSON")
    file.write_text(note["text"], "utf8")
    save(d, first, note)
    file.write_text(note["text"] + "\nAmended structure, verified again.", "utf8")
    item, = d.check(first["batch_id"])["entries"]
    assert "stale_file" in item["attention"]
    second = open_page(d, write, root, "two")
    assert not d.review(second, [dict(note, confirm=item["choice"])])["ready"]
    assert not d.review(second, [note])["ready"]
    result = save(d, second, dict(note, replace=item["choice"]))
    assert result["saved"] == 1 and result["removed_count"] == 1
    assert read_project("garden")["total"] == 1
    assert d.check(second["batch_id"])["flagged"] == 0
    assert d.check(second["batch_id"])["entries"][0]["choice"] != item["choice"]
    assert "superseded" in d.check(first["batch_id"])["entries"][0]["attention"]


def test_same_session_new_revision_reworded_retention_requires_explicit_review(device, tmp_path):
    d, write = device
    root = tmp_path / "exporter"
    old = dict(title="保存期限", text="导出文件默认保留三天。")
    first = open_page(d, write, root, "rev", old["text"])
    save(d, first, old)
    new = dict(title="旧文件何时清空", text="导出文件只保留当天，次日自动清空。")
    second = open_page(d, write, root, "rev", new["text"])
    review = d.review(second, [new])
    assert not review["ready"], review
    previous, = review["issues"][0]["existing"]
    assert previous["statement"] == old["text"]
    save(d, second, dict(new, replace=previous["choice"]))
    assert [entry["statement"] for entry in search("导出文件")["memories"]] == [new["text"]]


def test_same_session_other_topics_can_coexist(device, tmp_path):
    d, write = device
    root = tmp_path / "exporter"
    old = dict(title="保存期限", text="导出文件默认保留三天。")
    first = open_page(d, write, root, "rev", old["text"])
    save(d, first, old)
    new = dict(title="表格编码", text="导出文件统一使用 UTF-8 编码。")
    second = open_page(d, write, root, "rev", new["text"])
    assert save(d, second, new)["saved"] == 1


def test_unrelated_knowledge_remains_searchable_with_a_changed_dependency(device, tmp_path):
    d, write = device
    root = tmp_path / "reports"
    rule = "导出工作流要保留审核记录。"
    page = open_page(d, write, root, "first", rule)
    file = root / "policy.md"
    file.write_text(policy("JSON")["text"], "utf8")
    notes = [policy("JSON"), dict(title="导出工作流", text=rule)]
    assert d.review(page, notes)["ready"]
    assert d.save(page, notes)["saved"] == 2
    file.write_text(policy("CSV")["text"], "utf8")
    assert [m["statement"] for m in read_project("reports")["memories"]] == [rule]
    assert [m["statement"] for m in search("导出工作流")["memories"]] == [rule]
    report = d.check(page["batch_id"])
    assert report["flagged"] == 1 and len(report["entries"]) == 2
    file.write_text(policy("JSON")["text"], "utf8")
    assert read_project("reports")["total"] == 2
    assert not d.check(page["batch_id"])["flagged"]


def test_detached_namespace_cannot_rebind_to_identical_file_elsewhere(device, tmp_path):
    d, write = device
    root = tmp_path / "reports"
    p = open_page(d, write, root, "first")
    sibling = tmp_path / "other"
    sibling.mkdir()
    note = policy("JSON")
    for folder in (root, sibling):
        (folder / "policy.md").write_text(note["text"], "utf8")
    save(d, p, note)
    with closing(sqlite3.connect(d.data_dir / "distill-progress.sqlite")) as db, db:
        db.execute("UPDATE namespaces SET root=? WHERE project='reports'", (str(sibling),))
    assert not read_project("reports")["memories"]
    assert not search("导出记录")["memories"]
    assert d.check(p["batch_id"])["flagged"] == 1


def test_explicit_user_replacement_releases_old_file_binding(device, tmp_path):
    d, write = device
    root = tmp_path / "reports"
    p = open_page(d, write, root, "first")
    file = root / "policy.md"
    old = policy("JSON")
    file.write_text(old["text"], "utf8")
    save(d, p, old)
    previous = d.check(p["batch_id"])["entries"][0]
    file.unlink()
    new = "所有导出记录统一改用 CSV 格式。"
    follow = open_page(d, write, root, "second", new)
    save(d, follow, dict(title=old["title"], text=new, replace=previous["choice"]))
    assert d.check(follow["batch_id"])["flagged"] == 0
    assert "superseded" in d.check(p["batch_id"])["entries"][0]["attention"]
    assert search("导出记录")["memories"][0]["statement"] == new
    with closing(CanonicalStoreRuntime(d.data_dir, read_only=True)) as store:
        assert not store.knowledge_file_bindings()


def test_missing_transaction_evidence_does_not_permit_archive_cleanup(device, tmp_path):
    d, write = device
    root = tmp_path / "reports"
    page = open_page(d, write, root, "first")
    note = policy("JSON")
    (root / "policy.md").write_text(note["text"], "utf8")
    save(d, page, note)
    proof = bindings(d, page["batch_id"])
    with closing(sqlite3.connect(d.data_dir / "store_v2/canonical.sqlite")) as db, db:
        db.execute("""UPDATE canonical_transaction_records
                      SET result_json = json_remove(result_json, '$.knowledge.bindings[0].file_dependencies')""")
    assert not knowledge_writer.can_cleanup(d.data_dir, proof)
    assert not d.check(page["batch_id"])["readback_verified"]
    assert not search("导出记录")["memories"] and not read_project("reports")["memories"]
