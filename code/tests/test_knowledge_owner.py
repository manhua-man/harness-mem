"""Check public owner scopes and physical source proofs in a disposable store."""
from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from harness_mem.agent_runtime import agent_backend
from harness_mem.distill import LegacyDistill as Distill
from harness_mem.search import list_projects, read_project, search
from test_authored_distill import _message, _open, _rewrite
from test_compressed_codex_evidence import REPORT, _write, archive as archive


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
        {"title": "Receipts", "text": REPORT, "owner": "billing", "topic": "Imports"},
        {"title": "Exports", "text": rule, "owner": "billing", "topic": "Access"},
        {"title": "Renders", "text": copies, "owner": "studio"},
    ]
    assert not d.save(page, [dict(notes[0], owner="../billing"), *notes[1:]])["success"]
    assert list_projects() == []
    result = Distill().save(page, notes)
    assert result.get("readback_verified"), result
    assert len(result["knowledge_changes"]) == 3
    note = Path(result["note"]["path"]).read_text(encoding="utf-8")
    assert f"会话来源项目：{origin}" in note and "记忆归属项目：billing、studio" in note
    assert "【billing】**Exports**" in note and "【studio】**Renders**" in note
    assert Distill().save(page, notes)["idempotent_replay"]
    assert Distill().open(batch_id=page["batch_id"])["status"] == "completed"
    assert list_projects() == ["billing", "studio"]
    assert read_project(origin)["status"] == "empty"
    assert search("", scope="project", project_name=origin)["status"] == "empty"
    all_rows = search("", budget_tokens=8000)["memories"]
    assert {r["title"]: r["project_name"] for r in all_rows} == {
        "Receipts": "billing", "Exports": "billing", "Renders": "studio",
    }
    p1 = read_project("billing", budget_chars=1, source_details=True)
    assert p1["total"] == 2 and p1["memories"][0]["title"] == "Exports"
    assert p1["sources"][0]["kind"] == "user_statement"
    assert p1["sources"][0]["project_name"] == origin
    p2 = read_project("billing", cursor=p1["cursor"], source_details=True)
    assert p2["complete"] and p2["memories"][0]["title"] == "Receipts"
    assert p2["sources"][0]["kind"] == "source_report"
    assert p2["sources"][0]["project_name"] == origin
    with pytest.raises(ValueError):
        read_project("studio", cursor=p1["cursor"], source_details=True)
    scoped = dict(query="Exports", scope="project", project_name="billing")
    candidate, = search(**scoped, detail="candidates")["memories"]
    assert candidate["project_name"] == "billing" and "project_name" not in candidate["source"]
    full = search(**scoped, detail="full", read_cursor=candidate["read_cursor"])
    assert full["project_name"] == "billing" and full["memories"][0]["statement"] == rule
    assert full["memories"][0]["source"] == p1["sources"][0]
    assert search("Exports", scope="project", project_name="studio", detail="full",
                  read_cursor=candidate["read_cursor"])["status"] == "invalid"
    with agent_backend() as backend:
        store = backend.structured_store.knowledge_store
        entries = asyncio.run(store.list_entries(origin))
        assert len(entries) == 3 and not asyncio.run(store.list_entries("billing"))
        job = backend.transcript_store.get_distill_job(page["page"].split(":")[-2])
        assert job.project_name == origin
        assert {p["knowledge_project"] for p in job.promotion_summary["points"]} == {"billing", "studio"}
        for entry in entries:
            assert entry.project_name == origin
            assert entry.knowledge_project == ("studio" if entry.title == "Renders" else "billing")
            sources = asyncio.run(store.list_sources(entry.id))
            assert sources
            for source in sources:
                assert source.project_name == origin and source.knowledge_id == entry.id
                query = parse_qs(urlparse(source.locator).fragment)
                assert query["source_id"] == [job.source_id]
                assert query["source_revision"] == [job.source_revision]
