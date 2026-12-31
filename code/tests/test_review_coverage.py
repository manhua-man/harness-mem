"""Final manual saves, including recovery of already registered old drafts."""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3

import pytest
import zstandard as zstd

from harness_mem.agent_runtime import agent_backend
from harness_mem.commands.note_source import NoteSource
from harness_mem.distill import Distill
from harness_mem.mcp.distill_handlers import tool_prepare_session_distill
from harness_mem.search import search
from harness_mem.storage.canonical_store import CanonicalStoreRuntime
from test_authored_distill import _message, _open, _rewrite
from test_compressed_codex_evidence import _write, archive as archive

RULE = "Keep approved drafts editable after the editor closes."
ONCE = "Today we rehearsed with three slides."
NOTES = [{"title": "Editable draft", "text": RULE}, {"title": "Slide count", "text": ONCE}]


def start(archive, *, legacy=False, another=False, long=False):
    path, _ = archive
    raw = _rewrite(path, _write(path), _message("user", RULE), _message("assistant", "OK."),
                   _message("user", ONCE), _message("assistant", "Understood."),
                   *([_message("user", "Long reading " * 9200)] if long else []))
    d = Distill()
    if not legacy:
        return _open(d)
    if another:
        second = path.with_name(path.name.replace("local", "second"))
        other = raw.replace(b'"id": "local"', b'"id": "second"').replace(b"editable", b"available")
        second.write_bytes(zstd.ZstdCompressor().compress(other))
        os.utime(second, (path.stat().st_mtime,) * 2)
        with closing(sqlite3.connect(archive[1])) as db, db:
            db.execute("INSERT INTO threads SELECT 'second', 1, 0, replace(rollout_path,'local','second') "
                       "FROM threads WHERE id='local'")
    rows = d.sessions(clients=["codex"], archived_only=True)["sessions"]
    assert len(rows) == 1 + int(another)
    # Seed an actual old manifest and its first frozen job. All subsequent
    # reading, editing, resumption and saving goes through the public entry.
    with agent_backend():
        original = tool_prepare_session_distill(batch_sessions=rows, archived_only=True,
                                                evidence_mode="raw", _manual_pages=True)
    assert original["success"], original
    return d.open(batch_id=original["batch_id"])


def _source_counts(root):
    file = root / "transcript_ledger.sqlite"
    with closing(sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        frozen = [db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                  for table in ("transcript_sources", "transcript_source_revisions", "transcript_chunks")]
    with closing(CanonicalStoreRuntime(root, read_only=True)) as store:
        return (*frozen, store.count("knowledge_sources"), store.count("observations"))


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
    p = start(archive, legacy=True)
    draft = _legacy_draft(p, sealed=sealed)
    d = Distill()
    before = _source_counts(d.data_dir)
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
    assert Distill().open(batch_id=p["batch_id"], retry_failures=True)["status"] == "completed"
    assert Distill().sessions(batch_id=p["batch_id"])["status"] == "completed"
    assert _source_counts(d.data_dir) == before
    assert search("Editable draft")["memories"][0]["statement"] == RULE


def test_old_batch_resumes_unopened_member_without_capturing_it(archive):
    first = start(archive, legacy=True, another=True)
    d = Distill()
    before = _source_counts(d.data_dir)
    batch = first["batch_id"]
    assert first["session"] == "local"
    assert d.open(batch_id=batch, pause=True)["paused"]
    with pytest.raises(ValueError, match="paused"):
        d.save(first, NOTES[:1])
    assert Distill().open(batch_id=batch, continue_batch=True)["page"] == first["page"]
    assert d.save(first, NOTES[:1])["readback_verified"]
    path = archive[0].with_name(archive[0].name.replace("local", "second"))
    missing = path.with_suffix(".missing")
    path.rename(missing)
    try:
        assert d.open(batch_id=batch)["progress"]["states"]["blocked"] == 1
    finally:
        missing.rename(path)
    assert d.open(batch_id=batch)["progress"]["states"]["blocked"] == 1
    second = Distill().open(batch_id=batch, retry_failures=True)
    assert second["session"] == "second" and second["batch_id"] == batch
    assert "available" in d.find(second, "available")["passage"]
    assert d.open(batch_id=batch, pause=True)["paused"]
    with pytest.raises(ValueError, match="paused"):
        d.save(second, [], outcome="No new decision.")
    assert d.open(batch_id=batch, continue_batch=True)["page"] == second["page"]
    assert d.save(second, [], outcome="No new decision.")["success"]
    assert Distill().sessions(batch_id=batch)["status"] == "completed"
    assert Distill().open(batch_id=batch)["progress"]["remaining"] == 0
    assert _source_counts(d.data_dir) == before


def test_interrupted_legacy_proposal_only_replays_identical_decisions(archive, monkeypatch):
    page = start(archive, legacy=True)
    draft = _legacy_draft(page, sealed=True)
    first, second = draft["candidates"]
    decisions = [dict(id=first["id"], action="decision", project=page["project"], why="Keep the drafts."),
                 dict(id=second["id"], action="note", why="Only today's rehearsal.")]

    def crash(*args, **kwargs):
        raise OSError("interrupted after knowledge commit")

    with monkeypatch.context() as patch:
        patch.setattr("harness_mem.commands.knowledge_legacy.handoff", crash)
        with pytest.raises(OSError, match="interrupted"):
            Distill().save(page, NOTES, decisions=decisions)
    changed = [decisions[0], dict(decisions[1], action="drop")]
    assert not Distill().save(page, NOTES, decisions=changed)["success"]
    receipt = Distill().save(page, NOTES, decisions=decisions)
    assert receipt["idempotent_replay"] and receipt["readback_verified"]
    assert ONCE in Path(receipt["note"]["path"]).read_text(encoding="utf-8")
    assert len(search("Editable draft")["memories"]) == 1
    assert Distill().open(batch_id=page["batch_id"])["status"] == "completed"


def test_old_batch_reads_all_frozen_pages_before_writing_any_knowledge(archive):
    page = start(archive, legacy=True, long=True)
    d = Distill()
    before = _source_counts(d.data_dir)
    assert not page["last"]
    with pytest.raises(ValueError, match="剩余页"):
        d.save(page, NOTES[:1])
    while not page["last"]:
        page = d.advance(page, note="Reviewed earlier remarks.")
        assert Distill().open(batch_id=page["batch_id"])["page"] == page["page"]
        assert "Reviewed earlier remarks." in page["reading_notes"]
    assert RULE in str(d.find(page, RULE)["matches"])
    assert not search("Editable draft")["memories"]
    assert d.save(page, NOTES[:1])["readback_verified"]
    assert Distill().open(batch_id=page["batch_id"])["status"] == "completed"
    assert _source_counts(d.data_dir) == before


def test_cross_generation_pause_and_verified_completion(archive):
    old = start(archive, legacy=True, another=True)
    d = Distill()
    before = _source_counts(d.data_dir)
    rows = {r["session_id"]: r for r in d.sessions(clients=["codex"], archived_only=True)["sessions"]}
    current = d.open(sessions=[rows["local"]])
    assert d.open(batch_id=old["batch_id"], pause=True)["paused"]
    for sid in ("local", "second"):
        assert d.open(sessions=[rows[sid]])["error"] == "batch_paused"
    with pytest.raises(ValueError, match="paused"):
        d.save(current, NOTES[:1])
    assert d.open(batch_id=old["batch_id"], continue_batch=True)["page"] == old["page"]
    assert d.open(batch_id=current["batch_id"], pause=True)["paused"]
    assert d.open(batch_id=old["batch_id"])["error"] == "batch_paused"
    with pytest.raises(ValueError, match="paused"):
        d.save(old, NOTES[:1])
    assert d.open(batch_id=current["batch_id"], continue_batch=True)["page"] == current["page"]
    result = d.save(old, NOTES[:1], pending=["Check the export format."])
    assert result["readback_verified"], result
    with pytest.raises(ValueError, match="stale page"):
        d.save(current, NOTES[1:])
    reused = Distill().open(sessions=[rows["local"]])
    assert reused["status"] == "completed" and not reused.get("page")
    assert d.sessions(batch_id=reused["batch_id"])["sessions"][0]["status"] == "completed"
    assert _source_counts(d.data_dir) == before
    Path(result["note"]["path"]).unlink()  # only the disposable fixture's handoff
    assert d.sessions(batch_id=reused["batch_id"])["sessions"][0]["status"] == "needs_verification"
    assert d.sessions(batch_id=old["batch_id"])["sessions"][0]["status"] == "needs_verification"


def test_one_save_binds_conditions_and_uses_no_draft_or_question_replay(archive, monkeypatch):
    page = start(archive)
    d = Distill()

    queries = []

    def checked(*args, **kwargs):
        queries.append(kwargs["query"])
        return search(*args, **kwargs)

    monkeypatch.setattr("harness_mem.search.search", checked)
    note = dict(NOTES[0], quote={"user": RULE, "for": "after the editor closes"})
    missing = dict(note, text="Keep approved drafts editable.")
    assert not d.save(page, [missing])["success"]
    assert not d.save(page, [note], decisions=[])["success"]
    assert "legacy_review" not in Distill().open(batch_id=page["batch_id"])
    assert d.review(page, [note])["ready"]
    result = d.save(page, [note], session_notes=[ONCE])
    assert result["readback_verified"] and result["knowledge_changes"][0]["statement"] == RULE
    assert ONCE in Path(result["note"]["path"]).read_text(encoding="utf-8")
    assert not queries  # readback uses a new database connection
    assert any(x["statement"] == RULE for x in search(RULE, data_dir=d.data_dir)["memories"])
    assert not (d.data_dir / "transcript_ledger.sqlite").exists()


def test_long_last_message_does_not_break_the_receipt_after_commit(archive):
    path, _ = archive
    request = "Opening " + "rehearsal " * 230 + " closing request."
    _rewrite(path, _write(path), _message("user", request), _message("assistant", "OK."))
    d = Distill()
    page = _open(d)
    outcome = "The long request only concerns this rehearsal."
    assert not d.save(page, [], outcome=outcome)["success"]
    assert not d.chunk(page)["audit"]["pending_chars"]
    result = d.save(page, [], outcome=outcome)
    assert result["success"] and not result["knowledge_changes"], result
    assert result["note"] is None
    assert not (d.data_dir / "distill-notes").exists()
    assert d.open(batch_id=page["batch_id"])["status"] == "completed"
