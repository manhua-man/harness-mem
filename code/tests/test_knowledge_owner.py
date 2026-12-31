"""Check public owner scopes and source-free knowledge in a disposable store."""
from __future__ import annotations

import pytest

from harness_mem.distill import Distill
from harness_mem.search import list_projects, read_project, search
from test_authored_distill import _message, _open, _rewrite
from test_compressed_codex_evidence import REPORT, _pure_entries, _write, archive as archive


def test_several_knowledge_owners_share_one_verified_source(archive):
    path, _ = archive
    rule = "Keep billing exports in local storage until the reviewer approves."
    copies = "Keep a second copy of the render after every colour correction."
    _rewrite(path, _write(path), _message("user", rule), _message("assistant", "Understood."),
             _message("user", copies), _message("assistant", "Done."))
    d = Distill()
    page = _open(d)
    origin = page["project"]
    notes = [
        {"title": "Receipts", "text": REPORT, "owner": "billing", "topic": "Imports",
         "quote": [REPORT, {"call": "Check receipts", "result": "Local result"}]},
        {"title": "Exports", "text": rule, "owner": "billing", "topic": "Access"},
        {"title": "Renders", "text": copies, "owner": "studio", "topic": ["Rendering", "Review"]},
    ]
    assert not d.save(page, [dict(notes[0], owner="../billing"), *notes[1:]])["success"]
    assert list_projects() == []
    assert not d.save(page, notes)["success"]
    owners = ["billing", "studio"]
    assert not d.review(page, notes)["ready"]
    assert d.review(page, notes, allowed_owners=owners)["ready"]
    assert list_projects() == []
    result = Distill().save(page, notes, allowed_owners=owners)
    assert result.get("readback_verified"), result
    assert len(result["knowledge_changes"]) == 3
    receipts, exports, renders = result["knowledge_changes"]
    assert receipts["source"]["speaker"] == "assistant" and receipts["source"]["scope"] == "account_only"
    assert exports["source"] == renders["source"] == {"kind": "user_statement", "speaker": "user"}
    assert Distill().save(page, notes, allowed_owners=owners)["idempotent_replay"]
    assert Distill().open(batch_id=page["batch_id"])["status"] == "completed"
    assert list_projects() == ["billing", "studio"]
    render, = read_project("studio", topic=["Rendering", "Review"])["memories"]
    assert render["statement"] == copies and render["module"] == ["Rendering", "Review"]
    assert read_project("studio", topic=["Rendering", "Other"])["status"] == "empty"
    assert read_project(origin)["status"] == "empty"
    assert search("", scope="project", project_name=origin)["status"] == "empty"
    all_rows = search("", budget_tokens=8000)["memories"]
    assert {r["title"]: r["project_name"] for r in all_rows} == {
        "Receipts": "billing", "Exports": "billing", "Renders": "studio",
    }
    p1 = read_project("billing", budget_chars=1, source_details=True)
    assert p1["total"] == 2 and p1["memories"][0]["title"] == "Exports"
    assert p1["sources"] == [] and "source_ref" not in p1["memories"][0]
    assert p1["memories"][0]["module"] == ["Access"]
    p2 = read_project("billing", cursor=p1["cursor"], source_details=True)
    assert p2["complete"] and p2["memories"][0]["title"] == "Receipts"
    assert p2["sources"] == [] and "source_ref" not in p2["memories"][0]
    assert p2["memories"][0]["module"] == ["Imports"]
    assert "助手当时记述（未独立核实）" in p2["memories"][0]["statement"]
    assert p2["memories"][0]["statement"].endswith(REPORT)
    with pytest.raises(ValueError):
        read_project("studio", cursor=p1["cursor"], source_details=True)
    scoped = dict(query="Exports", scope="project", project_name="billing")
    candidate, = search(**scoped, detail="candidates")["memories"]
    assert candidate["project_name"] == "billing" and "source" not in candidate
    full = search(**scoped, detail="full", read_cursor=candidate["read_cursor"])
    assert full["project_name"] == "billing" and full["memories"][0]["statement"] == rule
    assert "source" not in full["memories"][0] and "source_cursor" not in full["memories"][0]
    assert search("Exports", scope="project", project_name="studio", detail="full",
                  read_cursor=candidate["read_cursor"])["status"] == "invalid"
    entries = _pure_entries(d.data_dir)
    assert len(entries) == 3
    assert {e["title"]: e["project_name"] for e in entries} == {
        "Receipts": "billing", "Exports": "billing", "Renders": "studio",
    }
    assert {e["title"]: e["statement"] for e in entries} == {
        "Receipts": p2["memories"][0]["statement"], "Exports": rule, "Renders": copies,
    }
