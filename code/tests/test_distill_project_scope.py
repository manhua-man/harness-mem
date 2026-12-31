"""Verify per-source ownership through the public Agent operations on disposable Codex files."""

from contextlib import closing
import json
import os
import sqlite3
import time

import pytest

from harness_mem.adapters.source_inspection import normalized_root
from harness_mem.distill import Distill
from harness_mem.search import search
from test_compressed_codex_evidence import _pure_entries


@pytest.fixture
def device(tmp_path, monkeypatch):
    home = tmp_path / "host"
    sessions = home / ".codex" / "archived_sessions"
    sessions.mkdir(parents=True)
    for key in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(key, str(home))
    monkeypatch.setenv("CODEX_HOME", str(sessions.parent))
    monkeypatch.setenv("HARNESS_MEM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HARNESS_MEM_DISABLE_EMBEDDINGS", "1")
    state = sessions.parent / "state_5.sqlite"
    with closing(sqlite3.connect(state)) as db, db:
        db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, archived INTEGER, is_pinned INTEGER, rollout_path TEXT)")
        db.execute("CREATE TABLE thread_spawn_edges(parent_thread_id TEXT, child_thread_id TEXT, status TEXT)")

    def write(session_id, root, text, *, extra_root=None, file_id=None):
        header = {"id": session_id, "source": "cli"}
        if root:
            header["cwd"] = str(root)
        rows = [{"type": "session_meta", "payload": header}]
        if extra_root:
            rows.append({"type": "turn_context", "payload": {"cwd": str(extra_root)}})
        for role, value in (("user", text), ("assistant", "Understood.")):
            rows.append({"type": "response_item", "payload": {
                "type": "message", "role": role, "content": [
                    {"type": "input_text" if role == "user" else "output_text", "text": value},
                ],
            }})
        path = sessions / f"rollout-{file_id or session_id}.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        os.utime(path, (time.time() - 300,) * 2)
        with closing(sqlite3.connect(state)) as db, db:
            db.execute("INSERT OR REPLACE INTO threads VALUES (?, 1, 0, ?)", (session_id, str(path)))

    return Distill(), write


def _note(color):
    return {"title": "Default dashboard color", "text": f"Use {color} as the default color on the dashboard."}


def _statements(project):
    return [row["statement"] for row in search("", project_name=project, scope="project")["memories"]]


@pytest.mark.parametrize("preview", [False, True])
@pytest.mark.parametrize("same_name", [False, True])
def test_mixed_batch_scopes_recommendations_replacements_and_search(device, tmp_path, preview, same_name):
    d, write = device
    left, right = tmp_path / "one" / "alpha", tmp_path / "two" / ("alpha" if same_name else "beta")
    blue, green, red = map(_note, ("blue", "green", "red"))
    write("a-left", left, blue["text"])
    write("b-right", right, green["text"])
    write("c-left", left, red["text"])
    selected = d.sessions(clients=["codex"])["sessions"]
    if preview:
        selected = [d.source(row)["verified_session"] for row in selected]
    assert not d.data_dir.exists()
    first = d.open(sessions=[dict(item, project_name="untrusted") for item in selected])
    batch = first["batch_id"]
    assert first["project"] == "alpha", first
    assert first == Distill().open(batch_id=batch)
    assert d.review(first, [blue])["ready"]
    saved = d.save(first, [blue])
    assert saved.get("readback_verified"), saved
    old, = d.find(first, "dashboard", where="knowledge")["matches"]
    assert saved["knowledge_changes"][0]["source"] == {"kind": "user_statement", "speaker": "user"}
    assert old["statement"] == blue["text"] and "source" not in old

    second = Distill().open(batch_id=batch)
    other = second["project"]
    assert other.startswith("alpha-") if same_name else other == "beta"
    assert second["related"] == []
    assert not d.find(second, "dashboard", where="knowledge")["matches"]
    forged = dict(green, replace=old["choice"], why="Attempt to replace an unrelated project.")
    assert d.save(second, [forged])["error"] == "needs_review"
    assert d.review(second, [green])["ready"]
    assert d.save(second, [green])["readback_verified"]
    assert _statements("alpha") == [blue["text"]]
    assert _statements(other) == [green["text"]]

    third = Distill().open(batch_id=batch)
    assert third["project"] == "alpha"
    assert third["related"] == [old]
    assert d.find(third, "dashboard", where="knowledge")["matches"] == [old]
    corrected = dict(red, replace=old["choice"], why="The dashboard color changed.")
    assert d.review(third, [corrected])["ready"]
    assert d.save(third, [corrected])["removed_count"] == 1
    assert Distill().open(batch_id=batch)["status"] == "completed"
    assert _statements("alpha") == [red["text"]]
    assert _statements(other) == [green["text"]]
    assert _statements("global") == []
    assert {row["project_name"]: row["statement"] for row in search("dashboard")["memories"]} == {
        "alpha": red["text"], other: green["text"],
    }
    for row in d.sessions(clients=["codex"])["sessions"]:
        identity = d.source(row)["verified_session"]
        name, root = (other, right) if row["session_id"] == "b-right" else ("alpha", left)
        assert identity["project_name"] == name
        assert identity["project_root"] == normalized_root(root)
        assert row["processing"] == "completed"
    entries = _pure_entries(d.data_dir)
    assert {e["project_name"]: e["statement"] for e in entries} == {"alpha": red["text"], other: green["text"]}
    assert len(entries) == 2
    assert d.open(sessions=selected)["status"] == "completed"
    narrowed = d.sessions(project_root=str(right), clients=["codex"])
    assert narrowed["project_name"] == other
    assert d.open(sessions=[row for row in narrowed["sessions"] if row["ownership"] == "project"])["status"] == "completed"


def test_explicit_owner_survives_new_device_selection_and_pause(device, tmp_path):
    d, write = device
    root = tmp_path / "project"
    blue, green = _note("blue"), _note("green")
    write("first", root, blue["text"])
    selected = d.sessions(clients=["codex"], project_root=str(root), project_name="publisher")["sessions"]
    first = d.open(sessions=selected)
    assert first["project"] == "publisher"
    assert d.review(first, [blue])["ready"]
    assert d.save(first, [blue])["readback_verified"]
    write("second", root, green["text"])
    page = d.open(sessions=d.sessions(clients=["codex"])["sessions"])
    assert page["session"] == "second" and page["project"] == "publisher"
    assert page["related"][0]["statement"] == blue["text"]
    assert d.open(batch_id=page["batch_id"], pause=True)["paused"]
    batch, = Distill().sessions(clients=["codex"])["batches"]
    assert d.open(**batch["resume_arguments"])["paused"]
    assert Distill().open(**batch["continue_arguments"]) == page


def test_unclassified_sources_do_not_share_a_project(device, tmp_path):
    d, write = device
    blue, green = _note("blue"), _note("green")
    write("a-none", None, blue["text"])
    write("b-none", None, green["text"])
    write("c-conflict", tmp_path / "one", blue["text"], extra_root=tmp_path / "two")
    page = d.open(sessions=d.sessions(clients=["codex"])["sessions"])
    owners = set()
    for note in (blue, green, blue):
        assert page["project"].startswith("unassigned-")
        assert page["project"] not in owners
        owners.add(page["project"])
        assert page["related"] == []
        assert not d.find(page, "dashboard", where="knowledge")["matches"]
        assert d.review(page, [note])["ready"]
        saved = d.save(page, [note])
        assert saved.get("readback_verified"), saved
        assert _statements(page["project"]) == [note["text"]]
        page = Distill().open(batch_id=page["batch_id"])
    assert page["status"] == "completed" and not _statements("global")
    rows = d.sessions(clients=["codex"])["sessions"]
    assert {d.source(row)["verified_session"]["project_root"] for row in rows} == {""}
    assert {entry["project_name"] for entry in _pure_entries(d.data_dir)} == owners


def test_equal_dialogue_and_host_id_in_two_roots_do_not_reuse_a_job(device, tmp_path):
    d, write = device
    note = _note("blue")
    for name in ("writer", "reader"):
        write("shared-id", tmp_path / name, note["text"], file_id=name)
    assert not d.sessions(clients=["codex"])["sessions"]  # ambiguous locators are never auto-selected
    d = Distill(archived_only=False)
    selected = [d.source(row)["verified_session"] for row in d.sessions(clients=["codex"])["sessions"]]
    assert len({row["source_id"] for row in selected}) == 2
    assert len({row["source_revision"] for row in selected}) == 1
    page = d.open(sessions=selected)
    for _ in range(2):
        assert not page["related"]
        saved = d.save(page, [note])
        assert saved.get("readback_verified"), saved
        page = Distill().open(batch_id=page["batch_id"])
    assert page["progress"]["completed"] == 2
    assert _statements("reader") == _statements("writer") == [note["text"]]


def test_shared_profile_label_keeps_workspace_identity_after_narrowing(device, tmp_path):
    d, write = device
    profiles = d.data_dir / "profiles"
    profiles.mkdir(parents=True)
    for name in ("left", "right"):
        root = tmp_path / name
        (profiles / f"{name}.json").write_text(json.dumps({
            "project_root": str(root), "project_name": "dashboard",
        }), encoding="utf-8")
        write(name, root, _note("blue")["text"])
    first = d.open(sessions=d.sessions(clients=["codex"])["sessions"])
    assert first["project"] == "dashboard"
    assert d.review(first, [_note("blue")])["ready"]
    assert d.save(first, [_note("blue")])["readback_verified"]
    second = d.open(batch_id=first["batch_id"])
    assert second["project"].startswith("dashboard-") and not second["related"]
    narrowed = d.sessions(project_root=str(tmp_path / "right"), clients=["codex"])
    same = d.open(sessions=[row for row in narrowed["sessions"] if row["ownership"] == "project"])
    assert same["project"] == second["project"] and not same["related"]
