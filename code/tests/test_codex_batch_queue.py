"""Offline scheduling, opt-in lifecycle and scoped Agent operations."""

from contextlib import closing
import json
from pathlib import Path

import pytest

from harness_mem.batch import __main__ as cli, agent, queue


@pytest.fixture()
def setup(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    home.mkdir()
    data = tmp_path / "isolated"
    root = home / "harness-mem-batch"
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("HARNESS_MEM_DATA_DIR", str(data))
    monkeypatch.delenv("HARNESS_MEM_BATCH_WORKER", raising=False)
    return home, root, data


def event(home, sid):
    path = home / "sessions" / f"rollout-date-{sid}.jsonl"
    path.parent.mkdir(exist_ok=True)
    path.touch(exist_ok=False)
    return dict(hook_event_name="SessionEnd", session_id=sid, transcript_path=str(path))


def test_opt_in_and_preserve_unrelated_hooks(setup, monkeypatch, capsys):
    home, root, data = setup
    cli.main(["status"])
    assert not json.loads(capsys.readouterr().out)["enabled"]
    assert not root.exists() and not data.exists()
    path = home / "hooks.json"
    original = {"hooks": {"SessionEnd": [{"hooks": [{"type": "command", "command": "other"}]}]}}
    path.write_text(json.dumps(original))
    cli.main(["enable", "--size", "2", "--wait-seconds", "12"])
    cli.main(["enable", "--size", "3", "--wait-seconds", "0"])
    hooks = json.loads(path.read_bytes())["hooks"]
    assert len(hooks["SessionEnd"]) == 2 and len(hooks["SessionStart"]) == 1
    assert "Stop" not in hooks
    calls = []
    monkeypatch.setattr(cli, "spawn", calls.append)
    monkeypatch.setenv("HARNESS_MEM_BATCH_WORKER", "1")
    cli.main(["hook"])
    assert not calls
    cli.main(["disable"])
    assert json.loads(path.read_bytes()) == original
    with closing(queue.connect(root)) as db:
        cfg = queue.settings(db)
        assert cfg["size"] == 3 and cfg["wait"] == 0 and not cfg["enabled"]
    assert not data.exists()


@pytest.mark.parametrize("size,wait", [(0, 1), (-1, 0), (1, -1)])
def test_invalid_config_does_not_create_queue(setup, size, wait):
    home, root, data = setup
    with pytest.raises(ValueError):
        queue.configure(root, data, size, wait, None, None)
    assert not root.exists()


def test_batch_full_oldest_timeout_busy_and_replay(setup, monkeypatch):
    home, root, data = setup
    queue.configure(root, data, 2, 6, None, None)
    with closing(queue.connect(root)) as db:
        clock = [0]
        monkeypatch.setattr(queue.time, "time", lambda: clock[0])

        def tick(seconds):
            clock[0] += seconds
            assert clock[0] <= 6

        monkeypatch.setattr(queue.time, "sleep", tick)
        first = event(home, "a")
        assert not queue.enqueue(db, home, {**first, "hook_event_name": "Stop"})
        assert not queue.enqueue(db, home, {**first, "transcript_path": str(home / "other")})
        assert queue.enqueue(db, home, first)
        clock[0] = 2
        assert queue.enqueue(db, home, first)
        for sid in "bc":
            queue.enqueue(db, home, event(home, sid))
        calls = []

        def accept(cfg, ids, result):
            calls.append((clock[0], ids))
            result["done"] = ids

        def busy(sid):
            return sid == "a" and clock[0] < 4

        with queue.worker_lock(root) as acquired:
            assert acquired
            queue.work(root, accept, busy)
            assert calls == []
        queue.work(root, accept, busy)
        assert calls == [(2, ["b", "c"]), (6, ["a"])]
        queue.enqueue(db, home, first)
        assert not queue.pending(db)
        assert queue.status(db)["counts"] == {"done": 3}


def test_source_change_and_newer_end_during_process(setup):
    home, root, data = setup
    queue.configure(root, data, 1, 0, None, None)
    item = event(home, "a")
    path = Path(item["transcript_path"])
    with closing(queue.connect(root)) as db:
        queue.enqueue(db, home, item)
        path.write_bytes(b"continued")
        calls = []

        def finish(cfg, ids, result):
            calls.append(ids)
            if len(calls) == 1:
                path.write_bytes(b"fresh end")
                queue.enqueue(db, home, item)
            result["done"] = ids

        queue.work(root, finish, lambda _: False)
        assert not calls and queue.status(db)["failures"][0]["error"] == "changed_since_end"
        queue.enqueue(db, home, item)
        queue.work(root, finish, lambda _: False)
        assert calls == [["a"], ["a"]]
        assert queue.status(db)["counts"] == {"done": 1}


def test_retry_preserves_completed_rows(setup, monkeypatch):
    home, root, data = setup
    queue.configure(root, data, 2, 0, None, None)
    with closing(queue.connect(root)) as db:
        for sid in "ab":
            queue.enqueue(db, home, event(home, sid))

        def partial(cfg, ids, result):
            result["done"] = ["a"]
            raise OSError("private source")

        queue.work(root, partial, lambda _: False)
        s = queue.status(db)
        assert s["failures"] == [{"sid": "b", "error": "OSError"}]
        assert "private" not in str(s)
        calls = []
        monkeypatch.setattr(cli, "spawn", calls.append)
        cli.main(["retry"])
        assert calls == [home]
        assert queue.status(db)["counts"] == {"done": 1, "pending": 1}


def test_agent_cannot_access_another_page_or_file():
    class Fake:
        def save(self, page, notes):
            assert page == "current" and notes == []
            return {"success": True}

        def open(self, batch_id):
            assert batch_id == "selected"
            return {"status": "completed"}

    pages = agent.Pages(Fake(), {"page": "current", "batch_id": "selected"})
    assert pages.call("save", dict(page="other", notes=[]))["error"] == "stale_page"
    assert pages.call("cleanup", dict(page="current"))["error"]
    note = {"quote": [{"file": "project/file"}]}
    assert pages.call("save", dict(page="current", notes=[note]))["error"]
    assert pages.call("save", dict(page="current", notes=[]))["next"]["status"] == "completed"
    assert pages.call("save", dict(page="current", notes=[]))["error"] == "stale_page"


def test_archived_primary_and_delegated_sessions_and_verified_completion(monkeypatch):
    class Fake:
        def __init__(self, data):
            assert data == "local"

        def sessions(self, **kw):
            if "batch_id" in kw:
                return {"sessions": [dict(reference_id=s, status="completed") for s in ("a", "b")]}
            assert kw["archived_only"] is True
            rows = [dict(session_id=s, reference_id=s, origin="native",
                         codex_session_origin={"kind": k}) for s, k in
                    [("a", "primary"), ("b", "delegated"), ("unrelated", "primary")]]
            return {"success": True, "sessions": rows}

        def open(self, sessions):
            assert [r["session_id"] for r in sessions] == ["a", "b"]
            return dict(success=True, batch_id="id", status="completed")

    monkeypatch.setattr(agent, "Distill", Fake)
    monkeypatch.setattr(agent, "run_agent", lambda *_: pytest.fail("replayed completed session"))
    result = {}
    agent.process({"data": "local"}, ["a", "b", "missing"], result)
    assert result["done"] == ["a", "b"] and result["failed"] == {"missing": "awaiting_archive"}


def test_batch_waits_for_native_archive_and_cleanup_requires_explicit_opt_in(setup, monkeypatch):
    import io
    import sys

    home, root, data = setup
    spawned = []
    monkeypatch.setattr(cli, "spawn", spawned.append)
    args = ["enable", "--size", "1", "--wait-seconds", "0"]
    cli.main(args)
    with closing(queue.connect(root)) as db:
        assert not queue.settings(db)["cleanup"]
        assert queue.enqueue(db, home, event(home, "active"))
        queue.work(root, agent.process, lambda _: False)
        assert queue.status(db)["counts"] == {"waiting_archive": 1}
        assert not data.exists()
        cli.main([*args, "--cleanup"])
        assert queue.settings(db)["cleanup"]
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"hook_event_name": "SessionStart"})))
        cli.main(["hook"])
        assert spawned == [home]
        assert queue.status(db)["counts"] == {"pending": 1}
        cli.main(args)
        assert not queue.settings(db)["cleanup"]
