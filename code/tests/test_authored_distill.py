"""Exercise the authored-note interface through disposable native sessions."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest
import zstandard as zstd

from harness_mem.distill import Distill
from harness_mem.search import search
from test_compressed_codex_evidence import REPORT, _pure_entries, _write, archive as archive
from test_manual_session_flow import manual_fixture as manual_fixture


def _open(d):
    sessions = d.sessions(clients=["codex"], archived_only=True)["sessions"]
    return d.open(sessions=sessions, archived_only=True)


def _rewrite(path, raw, *extra):
    raw += b"".join((json.dumps(item) + "\n").encode() for item in extra)
    path.write_bytes(zstd.ZstdCompressor().compress(raw))
    os.utime(path, (time.time() - 600,) * 2)
    return raw


def _message(role, text):
    return {"type": "response_item", "payload": {"type": "message", "role": role,
            "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}]}}


def test_manual_save_does_not_load_dream_or_automatic_execution(archive):
    path, _ = archive
    policy = "Retain a receipt for every batch."
    _rewrite(path, _write(path), _message("user", policy))
    # Other tests import workers at collection time. Check the actual host path
    # in a clean process, including the first callback through the MCP facade.
    subprocess.run([sys.executable, "-c", """
import sys
from harness_mem.distill import Distill
d = Distill()
rows = d.sessions(clients=["codex"], archived_only=True)["sessions"]
page = d.open(sessions=rows, archived_only=True)
assert d.review(page, [{"title": "Batch policy", "text": sys.argv[1]}])["ready"]
result = d.save(page, [{"title": "Batch policy", "text": sys.argv[1]}])
assert result["readback_verified"], result
assert not {"harness_mem.commands.dream", "harness_mem.commands.dream_assimilation",
            "harness_mem.autonomous.worker", "harness_mem.autonomous.provider"} & sys.modules.keys()
""", policy], cwd=Path(__file__).resolve().parents[2], check=True)


def test_short_notes_resolve_earlier_messages_and_paired_tool_records(archive, monkeypatch):
    path, _ = archive
    _rewrite(path, _write(path, delegated=True), _message("assistant", "I have another idea."))
    d = Distill()
    page = _open(d)
    assert REPORT in page["text"] and "I have another idea" in page["text"]
    assert not {"chunks", "native_evidence", "lease_owner", "finalize_contract"} & page.keys()
    assert not d.find(page, "Parent operation", where="tools")["matches"]
    pair, = d.find(page, "Local result", where="tools")["matches"]
    assert pair["call"] == "Check receipts"
    note = {"title": "Separate batch receipts", "text": REPORT,
            "quote": [REPORT, {"result": "Local result"}]}
    bad = d.save(page, [dict(note, quote={"user": REPORT})])
    assert bad["error"] == "needs_review" and bad["issues"][0]["note"] == 1
    assert not d.find(page, "batch", where="knowledge")["matches"]
    bad = d.save(page, [dict(note, quote=[REPORT, {"call": "Parent operation", "result": "Local result"}])])
    assert bad["error"] == "needs_review"
    from harness_mem import search as search_api

    reads = []

    def record_search(*args, **kwargs):
        reads.append(kwargs)
        return search(*args, **kwargs)

    monkeypatch.setattr(search_api, "search", record_search)
    assert Distill().review(page["page"], [note])["ready"]
    result = Distill().save(page["page"], [note])
    assert not reads  # Ordinary retrieval is exercised separately below.
    assert result["success"] and result["readback_verified"], result
    change, = result["knowledge_changes"]
    assert change["statement"].endswith(REPORT) and "助手当时记述（未独立核实）" in change["statement"]
    assert change["source"]["speaker"] == "assistant" and change["source"]["scope"] == "account_only"
    assert change["statement"].count(REPORT) == 1
    replay = Distill().save(page, [dict(reversed(note.items()))])
    assert replay["idempotent_replay"] and replay["saved"] == result["saved"] == 1
    with pytest.raises(ValueError, match="提交不同"):
        d.save(page, [dict(note, text="Changed conclusion.")])
    assert Distill().open(batch_id=page["batch_id"])["status"] == "completed"
    listed, = search("Separate batch receipts")["memories"]
    assert listed["statement"] == change["statement"] and "source" not in listed
    preview, = search("Separate batch receipts", detail="candidates")["memories"]
    assert "source" not in preview and "statement" not in preview
    readback, = search("Separate batch receipts", detail="full", read_cursor=preview["read_cursor"])["memories"]
    entry, = _pure_entries(d.data_dir)
    assert readback["statement"] == entry["statement"] == change["statement"]
    assert "source" not in readback and "source_cursor" not in readback
    for artifact in d.data_dir.rglob("*"):
        if artifact.is_file():
            raw = artifact.read_bytes()
            assert b"Local result" not in raw and b"I have another idea" not in raw


def test_ambiguous_words_and_unrelated_heuristics(archive):
    path, _ = archive
    decision = "Enable export only if the user approves."
    _rewrite(path, _write(path), _message("assistant", decision),
             _message("user", decision + " Do not change the archive."))
    d = Distill()
    page = _open(d)
    note = {"title": "Export policy", "text": decision, "quote": decision}
    conflict = d.save(page, [note])
    assert conflict["issues"][0]["matches"] == 2
    assert len(d.find(page, decision)["matches"]) == 2
    note["quote"] = {"user": decision, "for": "only if the user approves"}
    assert d.review(page, [note])["ready"]
    result = d.save(page, [note])
    assert result["success"] and result["knowledge_changes"][0]["statement"] == decision, result
    assert result["knowledge_changes"][0]["source"] == {"kind": "user_statement", "speaker": "user"}
    readback, = search("Export policy", detail="full")["memories"]
    entry, = _pure_entries(d.data_dir)
    assert "source" not in readback and entry["statement"] == readback["statement"] == decision


def test_changed_archive_cannot_be_silently_accepted(archive):
    path, _ = archive
    raw = _write(path)
    d = Distill()
    page = _open(d)
    _rewrite(path, raw, _message("user", "Actually, wait."))
    with pytest.raises(ValueError, match="source revision changed"):
        d.save(page, [{"title": "Receipt advice", "text": REPORT, "quote": REPORT}])
    assert not search("Receipt advice", data_dir=d.data_dir)["memories"]
    assert not (d.data_dir / "transcript_ledger.sqlite").exists()


def test_no_write_and_pending_work(archive):
    path, _ = archive
    _write(path)
    d = Distill()
    page = _open(d)
    assert d.save(page, [])["error"] == "needs_review"
    result = d.save(page, [], outcome="Discussion only.", pending=["Request a second opinion."])
    assert result["success"] and result["organization_status"] == "partial", result
    assert result["unfinished_work"] == ["Request a second opinion."] and not result["knowledge_changes"]
    handoff = Path(result["note"]["path"]).read_text(encoding="utf-8")
    assert "Discussion only." in handoff and "Request a second opinion." in handoff
    assert not search("", data_dir=d.data_dir)["memories"]
    assert d.open(batch_id=page["batch_id"])["progress"]["completed"] == 1


def test_final_items_and_session_only_remarks_take_one_submission(archive):
    path, _ = archive
    rule = "A cancelled video must be shown as cancelled, never as a failed render."
    once = "For today's smoke test use two clips only."
    _rewrite(path, _write(path), _message("user", rule), _message("assistant", "OK."),
             _message("user", once), _message("assistant", "Done."))
    d = Distill()
    p = _open(d)
    notes = [{"title": "Cancellation", "text": rule}]
    assert Distill().review(p, notes)["ready"]
    result = Distill().save(p, notes, session_notes=[once])
    assert result["success"] and result["readback_verified"], result
    assert [r["statement"] for r in result["knowledge_changes"]] == [rule]
    assert once in Path(result["note"]["path"]).read_text(encoding="utf-8")
    assert result["knowledge_changes"][0]["source"] == {"kind": "user_statement", "speaker": "user"}
    entry, = _pure_entries(d.data_dir)
    assert entry["title"] == "Cancellation" and entry["statement"] == rule
    assert once not in str(search("", detail="full")["memories"])
    assert Distill().save(p, notes, session_notes=[once])["idempotent_replay"]
    with pytest.raises(ValueError, match="提交不同"):
        d.save(p, notes)


def test_session_only_decision_survives_zero_promotions_without_becoming_knowledge(archive):
    path, _ = archive
    once = "Only this draft has an eight-page limit."
    _rewrite(path, _write(path), _message("user", once), _message("assistant", "OK."))
    d = Distill()
    p = _open(d)
    result = d.save(p, [], session_notes=[once])
    assert result["success"] and result["knowledge_changes"] == []
    text = Path(result["note"]["path"]).read_text(encoding="utf-8")
    assert once in text.split("## 最终结果")[0]
    assert "本次未新增或替换长期记忆。" in text
    assert not search("Draft length")["memories"]
    assert not search(once)["memories"]
    assert not (d.data_dir / "transcript_ledger.sqlite").exists()


def test_historical_claim_cannot_become_current_fact(archive):
    path, _ = archive
    _write(path)
    d = Distill()
    p = _open(d)
    notes = [{"title": "Old deployment report", "text": REPORT}]
    assert not d.save(p, [dict(notes[0], action="fact")])["success"]
    assert not d.save(p, [dict(notes[0], quote={"user": REPORT})])["success"]
    result = d.save(p, [], pending=["Check current deployment before use."])
    assert result["success"] and result["unfinished_work"] and not result["knowledge_changes"]


def test_pages_resume_without_a_lease_or_lost_notes(manual_fixture):
    backend, root, write = manual_fixture
    path = write("reading", text="Review these records.")
    with path.open("a", encoding="utf-8") as stream:
        for index in range(200):
            stream.write("\n" + json.dumps({"role": "user", "message": {
                "content": [{"type": "text", "text": f"Source {index} " * 80}]}}))
    d = Distill(backend.data_dir, archived_only=False)
    page = d.open(sessions=d.sessions(project_root=str(root), clients=["cursor"])["sessions"])
    batch = page["batch_id"]
    assert not page["last"] and page == Distill(backend.data_dir).open(batch_id=batch)
    assert page["number"] == 1 and page["total"] > 1
    with pytest.raises(ValueError, match="剩余页"):
        d.save(page, [], outcome="Nothing durable.")
    assert d.open(batch_id=batch, pause=True)["paused"]
    with pytest.raises(ValueError, match="paused"):
        d.advance(page)
    assert d.open(batch_id=batch, continue_batch=True)["page"] == page["page"]
    first = page
    texts = []
    while not page["last"]:
        texts.append(page["text"])
        page = d.advance(page["page"], note="Read this part.")
        assert page["reading_notes"] == ["Read this part."] * len(texts)
        assert page["number"] == len(texts) + 1 and page["total"] == first["total"]
        assert not search("", data_dir=d.data_dir)["memories"]
        assert page == Distill(backend.data_dir).open(batch_id=batch)
    assert page["number"] == first["total"]
    assert d.find(page, "Review these records.")["matches"] == [{"user": "Review these records."}]
    with pytest.raises(ValueError, match="stale page"):
        d.advance(first)
    assert "".join([*texts, page["text"]]).encode() == path.read_bytes()
    assert d.save(page, [], outcome="No lasting conclusions.")["success"]
    assert d.open(batch_id=batch)["progress"]["completed"] == 1


def test_pausing_a_shared_session_does_not_permanently_stop_another_batch(manual_fixture):
    backend, root, write = manual_fixture
    write("shared", text="Read this session in two batches.")
    d = Distill(backend.data_dir, archived_only=False)
    first, second = [
        d.open(sessions=d.sessions(project_root=str(root), clients=["cursor"])["sessions"])
        for _ in range(2)
    ]
    assert first["batch_id"] != second["batch_id"]
    assert d.open(batch_id=first["batch_id"], pause=True)["paused"]
    blocked = d.open(batch_id=second["batch_id"])
    assert not blocked["success"] and blocked["error"] == "batch_paused"
    assert d.open(batch_id=first["batch_id"], continue_batch=True)["page"] == first["page"]
    assert d.open(batch_id=second["batch_id"])["page"] == second["page"]


def test_current_version_selection_and_confirmation(archive):
    path, _ = archive
    blue = "Use blue as the default color on the dashboard."
    green = "Use green as the default color on the dashboard."
    red = "Use red as the default color on the dashboard."
    raw = _rewrite(path, _write(path), _message("user", blue), _message("assistant", "Understood."))
    d = Distill()
    note = {"title": "Default dashboard color", "text": blue, "quote": blue}
    initial = _open(d)
    assert d.review(initial, [note])["ready"]
    first = d.save(initial, [note])
    assert first["readback_verified"], first
    raw = _rewrite(path, raw, _message("user", "Thanks!"), _message("assistant", "Welcome."))
    page = _open(d)
    assert blue in str(page["related"]), page
    assert d.review(page, [note])["ready"]
    confirmed = d.save(page, [note])
    assert confirmed["success"] and not confirmed["knowledge_changes"], confirmed
    assert confirmed["saved"] == 0 and confirmed["confirmed"] == 1
    assert "已有相同知识" in str(confirmed), confirmed
    raw = _rewrite(path, raw, _message("user", green), _message("assistant", "OK."))
    page = _open(d)
    note.update(text=green, quote=green)
    issue = d.save(page, [note])["issues"][0]
    old, = issue["existing"]
    assert old["statement"] == blue
    note.update(replace=old["choice"], why="New user choice for the dashboard only.")
    assert d.review(page, [note])["ready"]
    result = d.save(page, [note])
    assert result["success"] and result["removed_count"] == 1, result
    assert result["knowledge_changes"][0]["statement"] == green
    _rewrite(path, raw, _message("user", red), _message("assistant", "OK."))
    page = _open(d)
    assert d.save(page, [dict(note, text=red, quote=red)])["error"] == "needs_review"
    assert green in str(d.find(page, "Default dashboard color", where="knowledge"))


def test_reading_page_cannot_cross_batches_and_literal_note_needs_no_quote(archive):
    path, _ = archive
    policy = "Retain a receipt for every batch."
    _rewrite(path, _write(path), _message("user", policy))
    d = Distill()
    page = _open(d)
    with pytest.raises(ValueError, match="不属于"):
        d.save(page["page"].replace(page["batch_id"], "another"), [])
    assert not (d.data_dir / "transcript_ledger.sqlite").exists()
    assert d.save(page, [{"title": "Separate batch receipts", "text": REPORT}])["error"] == "needs_review"
    assert d.review(page, [{"title": "Separate batch receipts", "text": policy}])["ready"]
    result = d.save(page, [{"title": "Separate batch receipts", "text": policy}])
    assert result["success"] and policy in str(result["knowledge_changes"]), result
    assert len(_pure_entries(d.data_dir)) == 1


def test_project_file_quotes_are_checked_in_scope(manual_fixture):
    backend, root, write = manual_fixture
    policy = "Use a separate release receipt for each project."
    (root / "policy.txt").write_text(policy, encoding="utf-8")
    write("policy", text="Check the release policy.")
    d = Distill(backend.data_dir, archived_only=False)
    sessions = d.sessions(project_root=str(root), clients=["cursor"])["sessions"]
    page = d.open(sessions=sessions, project_root=str(root))
    note = {"title": "Release policy", "text": policy, "quote": {"file": "../other.txt", "quote": policy}}
    assert d.save(page, [note])["error"] == "needs_review"
    note["quote"]["file"] = "policy.txt"
    assert d.save(page, [dict(note, project="unrelated")])["error"] == "needs_review"
    result = d.save(page, [note])
    assert result["success"] and result["readback_verified"], result
    assert result["knowledge_changes"][0]["statement"] == policy
    assert result["knowledge_changes"][0]["source"] == {"kind": "repository"}
    full, = search("Release policy", data_dir=d.data_dir, detail="full")["memories"]
    assert full["statement"] == policy and "source" not in full


def test_matching_tool_results_do_not_select_an_arbitrary_call(archive):
    path, _ = archive
    _rewrite(path, _write(path),
             {"type": "response_item", "payload": {"type": "function_call", "name": "inspect",
                                                    "call_id": "2", "arguments": "Second receipt"}},
             {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "2",
                                                    "output": "Local result: " + REPORT}})
    d = Distill()
    page = _open(d)
    op = {"result": "Local result"}
    note = {"title": "Separate batch receipts", "text": REPORT, "quote": [REPORT, op]}
    issue, = d.save(page, [note])["issues"]
    assert issue["matches"] == 2
    op["choice"] = next(row["choice"] for row in issue["calls"] if row["call"] == "Second receipt")
    assert d.review(page, [note])["ready"]
    assert d.save(page, [note])["readback_verified"]


def test_changed_condition_is_not_confirmed_by_similarity(archive):
    path, _ = archive
    before = "Allow local exports for at most 30 days after approval."
    after = before.replace("30 days", "60 days")
    raw = _rewrite(path, _write(path), _message("user", before), _message("assistant", "OK."))
    d = Distill()
    initial = _open(d)
    assert d.review(initial, [{"title": "Receipt retention", "text": before}])["ready"]
    assert d.save(initial, [{"title": "Receipt retention", "text": before}])["success"]
    _rewrite(path, raw, _message("user", after), _message("assistant", "OK."))
    page = _open(d)
    candidate = {"title": "Different export title", "text": after}
    old, = page["related"]
    assert old["statement"] == before
    result = d.save(page, [dict(candidate, confirm=old["choice"])])
    assert result["error"] == "needs_review" and before in str(result["issues"])
    assert after not in str(d.find(page, "export", where="knowledge")["matches"])
    assert d.review(page, [dict(candidate, replace=old["choice"])])["ready"]
    result = d.save(page, [dict(candidate, replace=old["choice"])])
    assert result["removed_count"] == 1 and result["knowledge_changes"][0]["statement"] == after


def test_claim_digest_covers_stored_text_and_quote_keeps_original_spacing(archive):
    path, _ = archive
    original = "Please archive    only the approved reports."
    canonical = "Please archive only the approved reports."
    _rewrite(path, _write(path),
             _message("user", "<environment_context>powershell</environment_context>"),
             _message("user", "<subagent_notification>review passed</subagent_notification>"),
             _message("user", '<in-app-browser-context source="ambient-ui-state">active tab'
                      '</in-app-browser-context>\n## My request:\n' + original),
             _message("assistant", "OK."))
    d = Distill()
    page = _open(d)
    for synthetic in ("powershell", "review passed", "active tab"):
        assert not d.find(page, synthetic)["matches"]
    assert d.find(page, original)["matches"] == [{"user": original}]
    wrong_quote = {"title": "Archive scope", "text": canonical, "quote": canonical}
    assert d.save(page, [wrong_quote])["error"] == "needs_review"
    assert d.review(page, [{"title": "Archive scope", "text": original}])["ready"]
    result = d.save(page, [{"title": "Archive scope", "text": original}])
    assert result["success"] and result["knowledge_changes"][0]["statement"] == canonical, result
    entry, = _pure_entries(d.data_dir)
    memory, = search("Archive scope", detail="full")["memories"]
    assert memory["statement"] == entry["statement"] == canonical
    for artifact in d.data_dir.rglob("*"):
        if artifact.is_file():
            assert original.encode() not in artifact.read_bytes()


def test_realtime_input_is_not_duplicated_by_transcript_or_confused_with_assistant(archive):
    path, _ = archive
    decision = "Use the same voice across shots."
    envelope = (f"<realtime_delegation>\n  <input>{decision}</input>\n"
                f"  <transcript_delta>assistant: Try the studio preset.\nuser: {decision}</transcript_delta>\n"
                "</realtime_delegation>")
    tail = ("<realtime_delegation><source>transcript_tail_flush</source>"
            "<input>Session ended.</input><transcript_delta>assistant: Stop now.</transcript_delta>"
            "</realtime_delegation>")
    _rewrite(path, _write(path), _message("user", envelope), _message("assistant", "OK."),
             _message("user", tail), _message("assistant", "Done."))
    d = Distill()
    page = _open(d)
    for quote in ("Try the studio preset.", "Session ended.", "Stop now."):
        assert not d.find(page, quote)["matches"]
        assert d.save(page, [{"title": "Voice", "text": quote}])["error"] == "needs_review"
    assert d.find(page, decision)["matches"] == [{"user": decision}]
    assert d.review(page, [{"title": "Voice continuity", "text": decision}])["ready"]
    result = d.save(page, [{"title": "Voice continuity", "text": decision}])
    assert result["readback_verified"] and result["knowledge_changes"][0]["statement"] == decision
    assert result["knowledge_changes"][0]["source"] == {"kind": "user_statement", "speaker": "user"}
    entry, = _pure_entries(d.data_dir)
    assert entry["statement"] == decision
    assert not any(quote in str(entry) for quote in ("transcript_delta", "Try the studio preset.", "Stop now."))


def test_missing_host_activity_proof_explains_both_tool_lookup_and_save(monkeypatch):
    from harness_mem.commands import note_source
    from harness_mem.commands.manual_notes import _receipt

    code = "native_evidence_liveness_unknown"
    trace = {"status": "unavailable", "reason_codes": [code]}
    monkeypatch.setattr(note_source, "native_tool_evidence", lambda *args, **kwargs: trace)
    source = note_source.NoteSource(None, None)
    with pytest.raises(note_source.ReviewNeeded, match="state_5.sqlite") as failure:
        _ = source.pairs
    receipt = _receipt({"success": False, "error": code, "native_evidence": trace})
    assert not receipt["success"] and receipt["error"] == code
    assert "state_5.sqlite" in receipt["message"] and "原批次" in receipt["message"]
    assert failure.value.issue["reasons"] == receipt["native_evidence"]["reason_codes"]


def test_tool_check_retries_after_host_activity_index_is_repaired(archive):
    from contextlib import closing
    import sqlite3

    path, db = archive
    _write(path)
    agent = Distill()
    page = _open(agent)
    note = {"title": "Batch policy", "text": REPORT, "quote": [REPORT, {"result": "Local result"}]}
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("ALTER TABLE thread_spawn_edges RENAME TO unavailable")
    for result in (agent.find(page, "Local result", where="tools"), agent.save(page, [note])):
        assert not result["success"] and result["error"] == "needs_review"
        issue, = result["issues"]
        assert "state_5.sqlite" in issue["reason"] and "原批次" in issue["reason"]
    assert not search("", data_dir=agent.data_dir)["memories"]
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("ALTER TABLE unavailable RENAME TO thread_spawn_edges")
    assert Distill().open(batch_id=page["batch_id"])["page"] == page["page"]
    assert agent.review(page, [note])["ready"]
    assert agent.save(page, [note])["readback_verified"]
    assert len(_pure_entries(agent.data_dir)) == 1
