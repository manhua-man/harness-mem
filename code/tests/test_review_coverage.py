"""Final manual saves, including recovery of already registered old drafts."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

import pytest

from harness_mem.agent_runtime import agent_backend
from harness_mem.commands.note_source import NoteSource
from harness_mem.distill import LegacyDistill as Distill
from harness_mem.search import search
from test_authored_distill import _message, _open, _rewrite
from test_compressed_codex_evidence import _write, archive as archive

RULE = "Keep approved drafts editable after the editor closes."
ONCE = "Today we rehearsed with three slides."
NOTES = [{"title": "Editable draft", "text": RULE}, {"title": "Slide count", "text": ONCE}]


def start(archive):
    path, _ = archive
    _rewrite(path, _write(path), _message("user", RULE), _message("assistant", "OK."),
             _message("user", ONCE), _message("assistant", "Understood."))
    return _open(Distill())


def _legacy_draft(page, *, sealed):
    # Reproduce the previous release's persisted format without a live review API.
    with agent_backend() as backend:
        job = backend.transcript_store.get_distill_job(page["page"].split(":")[-2])
        source = NoteSource(backend, job)
        candidates = []
        for note in NOTES:
            point = source.bind(note["text"], note["text"])
            point.update(canonical_title=note["title"], content=note["text"], topic_path=[job.project_name],
                         assimilation_disposition="add")
            key = [job.id, job.source_revision, job.project_name, note, point]
            token = sha256(json.dumps(key, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            candidates.append(dict(id=token, owner=job.project_name, source="user_statement",
                                   topic=[job.project_name], quote=note["text"], change="add", **note))
        draft = dict(notes=NOTES, candidates=candidates, checks=[], revisions=[])
        if sealed:
            draft["sealed"] = True
    # Load a prior-version job exactly as an upgraded store would see it.
    with closing(sqlite3.connect(backend.data_dir / "transcript_ledger.sqlite")) as db, db:
        row, = db.execute("SELECT data FROM distill_jobs WHERE id=?", (job.id,)).fetchone()
        payload = dict(json.loads(row), manual_review=draft)
        db.execute("UPDATE distill_jobs SET data=? WHERE id=?", (json.dumps(payload), job.id))
    return draft


@pytest.mark.parametrize("sealed", [False, True])
def test_preexisting_proposals_require_explicit_disposition_and_resume_after_restart(archive, sealed):
    p = start(archive)
    draft = _legacy_draft(p, sealed=sealed)
    d = Distill()
    p = d.open(batch_id=p["batch_id"])
    assert p["legacy_review"] == draft
    assert not d.save(p, NOTES)["success"]
    a, b = draft["candidates"]
    first = dict(id=a["id"], action="decision", project=p["project"], why="Protect saved drafts after restart.")
    second = dict(id=b["id"], action="note", why="This describes only one rehearsal.")
    assert not d.save(p, NOTES[:1], decisions=[first])["success"]
    assert not d.save(p, NOTES, decisions=[first, dict(second, id="changed")])["success"]
    assert not d.save(p, NOTES, decisions=[dict(first, action="fact"), second])["success"]
    assert not search("Editable draft")["memories"]
    result = d.save(p, NOTES, decisions=[first, second], outcome="Draft retention.")
    assert result["readback_verified"], result
    assert [r["statement"] for r in result["knowledge_changes"]] == [RULE]
    assert ONCE in Path(result["note"]["path"]).read_text(encoding="utf-8")
    assert Distill().save(p, NOTES, decisions=[first, second], outcome="Draft retention.")["idempotent_replay"]


def test_one_save_binds_conditions_and_uses_no_draft_or_question_replay(archive, monkeypatch):
    page = start(archive)
    d = Distill()

    def unused(*args, **kwargs):
        pytest.fail("A direct save should not create drafts or call public search.")

    monkeypatch.setattr("harness_mem.search.search", unused)
    note = dict(NOTES[0], quote={"user": RULE, "for": "after the editor closes"})
    missing = dict(note, text="Keep approved drafts editable.")
    assert not d.save(page, [missing])["success"]
    assert not d.save(page, [note], decisions=[])["success"]
    assert "legacy_review" not in Distill().open(batch_id=page["batch_id"])
    result = d.save(page, [note], session_notes=[ONCE])
    assert result["readback_verified"] and result["knowledge_changes"][0]["statement"] == RULE
    assert ONCE in Path(result["note"]["path"]).read_text(encoding="utf-8")
    with agent_backend() as backend:
        job = backend.transcript_store.get_distill_job(page["page"].split(":")[-2])
        assert not getattr(job, "manual_review", None)


def test_long_last_message_does_not_break_the_receipt_after_commit(archive):
    path, _ = archive
    request = "Opening " + "x" * 2300 + " closing request."
    _rewrite(path, _write(path), _message("user", request), _message("assistant", "OK."))
    d = Distill()
    page = _open(d)
    outcome = "The long request only concerns this rehearsal."
    result = d.save(page, [], outcome=outcome)
    assert result["success"] and not result["knowledge_changes"], result
    assert outcome in Path(result["note"]["path"]).read_text(encoding="utf8")
    assert d.open(batch_id=page["batch_id"])["status"] == "completed"
