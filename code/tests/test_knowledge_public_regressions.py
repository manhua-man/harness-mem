"""Regression cases exercise the public manual and batch paths against temporary hosts."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3

import pytest

from harness_mem.batch import agent
from harness_mem.distill import Distill
from harness_mem.search import search
from harness_mem.storage.canonical_store import CanonicalStoreRuntime, canonical_store_path
from test_authored_distill import _message, _rewrite
from test_codex_command_execution import _event
from test_compressed_codex_evidence import _write, archive as archive
from test_distill_project_scope import device as device, _note


def _rows(d, root=None):
    return [r for r in d.sessions(clients=["codex"], project_root=str(root) if root else None)["sessions"]
            if r["ownership"] in {"project", "source"}]


def test_identical_content_across_scope_and_mtime_requires_real_completion(device, tmp_path):
    d, write = device
    project = tmp_path / "alpha"
    write("shared", project, _note("blue")["text"])
    row, = _rows(d)
    page = d.open(sessions=[d.source(row)["verified_session"]])
    batch = page["batch_id"]
    for key in (dict(project_root=str(tmp_path / "beta")), dict(project_name="beta")):
        with pytest.raises(ValueError, match="another project"):
            d.sessions(batch_id=batch, **key)
    with pytest.raises(ValueError, match="another project"):
        d.open(batch_id=batch, project_root=str(tmp_path / "beta"))
    assert batch not in str(d.sessions(clients=["codex"], project_root=str(tmp_path / "beta")))
    assert d.review(page, [_note("blue")])["ready"]
    result = d.save(page, [_note("blue")])
    assert result["saved"] == 1 and result["readback_verified"]
    assert _rows(d, project)[0]["processing"] == "completed"
    assert d.open(sessions=_rows(d, project))["status"] == "completed"
    path = Path(os.environ["CODEX_HOME"]) / "archived_sessions/rollout-shared.jsonl"
    os.utime(path, (path.stat().st_mtime + 15,) * 2)
    assert _rows(d)[0]["processing"] == "completed"
    assert d.open(sessions=_rows(d))["status"] == "completed"
    with closing(CanonicalStoreRuntime(d.data_dir)) as store:
        record, = store.list_payloads("knowledge_entries")
        store.delete_payload("knowledge_entries", record["id"])
    assert d.open(batch_id=batch)["reason"] == "needs_verification"
    assert d.sessions(batch_id=batch)["sessions"][0]["status"] == "needs_verification"
    assert _rows(d, project)[0]["processing"] == "needs_verification"
    assert d.open(batch_id=batch, retry_failures=True)["error"] == "batch_stopped"


def test_conflicting_values_duplicate_counts_and_replayed_receipts(device, tmp_path):
    d, write = device
    blue = dict(_note("blue"), topic=["UI", "Dashboard"])
    red = _note("red")
    for sid, note in (("a", blue), ("b", blue), ("c", red)):
        write(sid, tmp_path / "alpha", note["text"])
    rows = {r["session_id"]: r for r in _rows(d)}
    p = d.open(sessions=[rows["a"]])
    mixed = [blue, dict(blue, title="Again")]
    assert not d.review(p, mixed)["ready"]
    blocked = d.save(p, mixed)
    assert blocked["issues"][0]["note"] == 2 and not blocked["success"]
    assert d.save(p, [blue])["status"] == "completed"
    assert d.open(batch_id=p["batch_id"])["saved"] == 1
    q = d.open(sessions=[rows["b"]])
    assert d.review(q, [blue])["ready"]
    second = d.save(q, [blue])
    assert second["confirmed"] == 1 and second["saved"] == 0
    last = d.open(sessions=[rows["c"]])
    old, = last["related"]
    assert old["module"] == ["UI", "Dashboard"]
    assert d.save(last, [red])["error"] == "needs_review"
    changed = dict(red, replace=old["choice"], why="New user choice.")
    assert d.review(last, [changed])["ready"]
    first = d.save(last, [changed], pending=["Check rendering."])
    replay = Distill(d.data_dir).save(last, [dict(reversed(list(changed.items())))], pending=["Check rendering."])
    for key in ("saved", "removed_count", "note", "unfinished_work", "confirmed"):
        assert first[key] == replay[key]
    assert replay["saved"] == replay["removed_count"] == 1
    assert replay["knowledge_changes"][0]["statement"] == red["text"]
    assert d.open(batch_id=p["batch_id"])["status"] == "completed"


def test_new_batch_agent_checks_operation_and_limits_its_access(archive):
    path, _ = archive
    transient = "The tests passed."
    report = "The tests passed with cargo test --locked."
    _rewrite(path, _write(path, delegated=True), _event("local-tools", "24 passed"),
             _message("assistant", transient), _message("assistant", report))
    d = Distill()
    page = d.open(sessions=_rows(d), archived_only=True)
    pages = agent.Pages(d, page)
    assert agent._wire(page).count("The tests passed.") == 1
    token = page["page"]
    match, = pages.call("find", dict(page=token, query="24 passed", where="tools"))["matches"]
    operation = {"call": "cargo test", "result": "24 passed", "for": "tests passed", "as": "execution",
                 "choice": match["choice"]}
    status = dict(title="Test run", text=transient, quote=[transient, operation])
    rejected = pages.call("review", dict(page=token, notes=[status]))
    assert rejected["checks"][0]["verdict"] == "NOT_APPLICABLE"
    note = dict(title="Locked dependency test command", text=report, quote=[report, operation],
                why="Reproduce the test with the project lockfile.")
    spec = next(t["inputSchema"] for t in agent.TOOLS if t["name"] == "save")
    assert set(operation) <= agent.QUOTE["anyOf"][1]["properties"].keys()
    assert {"notes", "outcome", "pending", "session_notes", "conflicts"} <= spec["properties"].keys()
    unsafe = dict(note, quote={"file": "outside", "quote": "private"})
    assert pages.call("save", dict(page=token, notes=[unsafe]))["error"] == "unsupported_arguments"
    bad = dict(note, quote=[report, dict(operation, choice="wrong")])
    assert pages.call("save", dict(page=token, notes=[bad]))["error"] == "needs_review"
    assert pages.call("review", dict(page=token, notes=[note]))["ready"]
    result = pages.call("save", dict(page=token, notes=[note]))
    assert result["saved"]["readback_verified"] and result["next"]["status"] == "completed"
    for f in d.data_dir.rglob("*"):
        if f.is_file():
            assert b"24 passed" not in f.read_bytes()


def test_file_negation_and_invented_quote_do_not_become_facts(archive):
    path, _ = archive
    original = "Use red as the default dashboard color."
    _rewrite(path, _write(path), _message("user", original))
    root = path.parents[2]
    quote = "deploy dashboard to production."
    (root / "policy.txt").write_text("Do not " + quote, encoding="utf8")
    d = Distill()
    page = d.open(sessions=_rows(d, root), archived_only=True)
    bad = [dict(title="Deployment", text=quote, quote={"file": "policy.txt", "quote": quote}),
           dict(title="Dashboard", text=original.replace("red", "green"), quote="Use green as the default dashboard color.")]
    result = d.save(page, bad)
    assert result["error"] == "needs_review" and [x["note"] for x in result["issues"]] == [1, 2]
    assert not canonical_store_path(d.data_dir).exists()
    assert d.review(page, [dict(title="Dashboard", text=original)])["ready"]
    assert d.save(page, [dict(title="Dashboard", text=original)])["saved"] == 1


def test_json_only_and_multiline_fail_before_store_is_changed(device, tmp_path):
    d, write = device
    blue = _note("blue")
    multi = dict(title="Two lines", text="Use separate releases.\nRecheck after deployment.")
    write("a", tmp_path / "alpha", blue["text"])
    write("b", tmp_path / "alpha", multi["text"])
    rows = {r["session_id"]: r for r in _rows(d)}
    old = d.data_dir / "verbatim/legacy.json"
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text('{"id":"legacy"}', encoding="utf8")
    page = d.open(sessions=[rows["a"]])
    assert d.save(page, [blue])["error"] == "legacy_migration_required"
    assert not canonical_store_path(d.data_dir).exists()
    assert json.loads(old.read_bytes())["id"] == "legacy"
    old.unlink()
    assert d.review(page, [blue])["ready"]
    assert d.save(page, [blue])["saved"] == 1
    assert d.save(d.open(sessions=[rows["b"]]), [multi])["error"] == "needs_review"
    assert search("Dashboard", data_dir=d.data_dir)["memories"][0]["statement"] == blue["text"]


def test_process_waits_for_verified_completion_and_replays_without_a_model(device, tmp_path, monkeypatch):
    d, write = device
    blue = _note("blue")
    write("a", tmp_path / "alpha", blue["text"])
    write("b", tmp_path / "alpha", "A short greeting.")
    calls = []

    def model(cfg, pages, receipt, *, inspection=None):
        if inspection is not None:
            return {"items": [[c["n"], "keep", "项目设置"] for c in inspection["candidates"]], "missing": []}
        calls.append(pages.current["batch_id"])
        while pages.current.get("page"):
            p = pages.current
            payload = {"notes": [blue]} if p["session"] == "a" else {"notes": [], "outcome": "Greeting only."}
            if payload["notes"]:
                assert pages.call("review", dict(page=p["page"], notes=payload["notes"]))["ready"]
            result = pages.call("save", dict(page=p["page"], **payload))
            assert result["saved"]["readback_verified"]

    monkeypatch.setattr(agent, "run_agent", model)
    for _ in range(2):
        receipt = {}
        agent.process({"data": d.data_dir}, ["a", "b"], receipt)
        assert receipt["done"] == ["a", "b"] and receipt["failed"] == {}
    assert len(calls) == 1
    assert not (d.data_dir / "transcript_ledger.sqlite").exists()
    with closing(sqlite3.connect(canonical_store_path(d.data_dir))) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)


@pytest.mark.parametrize("host", ["opencode-legacy", "opencode-sqlite", "antigravity"])
def test_preserve_structured_native_user_roles(tmp_path, monkeypatch, host):
    from harness_mem.adapters.opencode.adapter import OpenCodeAdapter
    from harness_mem.commands import session_inventory
    from test_device_source_inspection import json_source
    from test_opencode_legacy_history import _database, _legacy, _records

    rule = "Use independent receipts for export verification."
    project = tmp_path / "workspace"
    project.mkdir()
    if host == "antigravity":
        adapter, record = json_source(tmp_path, host, {}, rule)
        paths = [record["path"]]
        client = host
    else:
        client = "opencode"
        db = tmp_path / "profile/opencode.db"
        records = _records("ses-a", project, rule)
        if host == "opencode-sqlite":
            _database(db, records)
            paths = [db]
        else:
            paths = _legacy(db.parent / "storage", records)
        adapter = OpenCodeAdapter(None, database_path=db)
    original = [p.read_bytes() for p in paths]
    monkeypatch.setattr(session_inventory, "build_inspection_adapter", lambda _: adapter)
    d = Distill(tmp_path / "data", archived_only=False)
    rows = d.sessions(clients=[client])["sessions"]
    page = d.open(sessions=rows)
    assert d.find(page, rule)["matches"] == [{"user": rule}]
    bad = {"title": "Verification", "text": rule, "quote": {"assistant": rule}}
    assert d.save(page, [bad])["error"] == "needs_review"
    saved = d.save(page, [dict(bad, quote={"user": rule})])
    assert saved["readback_verified"] and saved["knowledge_changes"][0]["source"]["speaker"] == "user"
    assert [p.read_bytes() for p in paths] == original
    assert not (d.data_dir / "transcript_ledger.sqlite").exists()
