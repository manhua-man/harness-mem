"""No user profile, host history or pre-existing store is needed for Search."""

import json
from pathlib import Path

import pytest
import zstandard

from harness_mem.search import search
from harness_mem.storage.canonical_store import canonical_store_path
from test_global_memory_defaults import backend as backend, _seed


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("HARNESS_MEM_DATA_DIR", str(tmp_path / "db"))
    monkeypatch.setenv("CODEX_THREAD_ID", "active")


def message(role, text, turn="turn1"):
    content = {"type": "input_text" if role == "user" else "output_text", "text": text}
    return {"type": "response_item", "payload": {"type": "message", "role": role,
            "turn_id": turn, "content": [content]}}


def rollout(tmp, sid, question, answer="OK", *, archived=False, compressed=False,
            project="orchard", extra=(), source="cli"):
    root = tmp / project
    root.mkdir(parents=True, exist_ok=True)
    rows = [
        {"type": "session_meta", "payload": {"id": sid, "source": source, "cwd": str(root),
         "timestamp": "2026-10-22T16:00:00Z"}},
        message("user", question), message("assistant", answer), *extra,
    ]
    folder = "archived_sessions" if archived else "sessions/2026/10/22"
    path = tmp / "codex" / folder / f"rollout-{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = b"".join((json.dumps(item, ensure_ascii=not archived) + "\n").encode() for item in rows)
    if compressed:
        data = zstandard.ZstdCompressor().compress(data)
        path = path.with_suffix(".jsonl.zst")
    path.write_bytes(data)
    return path


def snapshot(root):
    return {f.relative_to(root): f.read_bytes() for f in root.rglob("*") if f.is_file()}


def test_direct_native_recall_without_distill_or_writes(tmp_path):
    rollout(tmp_path, "june", "双货币系统怎么设计？", "工坊币用来强化。")
    rollout(tmp_path, "may", "请继续。", "双货币系统还有园票。", archived=True, compressed=True)
    rollout(tmp_path, "active", "这次刚问到双货币系统。")
    rollout(tmp_path, "noise", "我们以前的那次对话里讨论过数据库系统。")
    before = snapshot(tmp_path)
    q = "我之前在哪次对话里讨论过双货币系统？当时是怎么决定的？"
    assert search(q) == search(q, mode="knowledge")
    assert search(q)["status"] == "empty"
    page = search(q, mode="auto")
    assert page["knowledge_status"] == "empty" and page["memories"] == []
    assert page["total_matches"] == 2 and page["sessions_searched"] == 3
    assert {(m["session_id"], m["role"], m["archived"]) for m in page["history"]} == {
        ("june", "user", False), ("may", "assistant", True),
    }
    for match in page["history"]:
        assert match["project_name"] == "orchard" and "双货币系统" in match["excerpt"]
        assert match["session_time"] == "2026-10-22T16:00:00Z"
        full = search(q, mode="auto", detail="full", read_cursor=match["read_cursor"])
        texts = full["history"][0]["messages"]
        assert [m["role"] for m in texts] == ["user", "assistant"]
        assert texts[-1]["text"] in ("工坊币用来强化。", "双货币系统还有园票。")
    assert snapshot(tmp_path) == before and not (tmp_path / "db").exists()


def test_history_and_knowledge_are_independent_and_read_only(tmp_path, backend, monkeypatch):
    _seed(backend, "orchard", "Cobalt8715", "Use code Cobalt8715.")
    rollout(tmp_path, "may", "Cobalt8715 used to be Violet3419.")
    before = snapshot(backend.data_dir)
    assert search("Violet3419", data_dir=backend.data_dir, mode="auto")["history"]
    assert search("Violet3419", data_dir=backend.data_dir, mode="knowledge")["status"] == "empty"
    assert search("Cobalt8715", data_dir=backend.data_dir, mode="history")["memories"] == []
    assert snapshot(backend.data_dir) == before
    monkeypatch.setattr("harness_mem.search.history.CodexAdapter.list_session_metadata",
                        lambda *a, **kw: pytest.fail("No native read after a knowledge hit"))
    assert search("Cobalt8715", mode="auto", data_dir=backend.data_dir) == search(
        "Cobalt8715", mode="knowledge", data_dir=backend.data_dir)


def test_history_has_role_project_and_policy_boundaries(tmp_path):
    rollout(tmp_path, "private", "VisibleToken <private>SecretToken</private>", extra=[
        message("developer", "SecretToken"), message("system", "SecretToken"),
        {"type": "response_item", "payload": {"type": "function_call_output", "output": "SecretToken"}},
        {"type": "response_item", "payload": {"type": "reasoning", "text": "SecretToken"}},
        message("user", "<private>SecretToken", "turn2"),
        message("assistant", "SecretToken</private>VisibleToken", "turn2"),
    ])
    rollout(tmp_path, "other", "VisibleToken", project="pear")
    rollout(tmp_path, "blocked", "SecretToken", project="excluded")
    (tmp_path / "excluded/.harness-mem.toml").write_text("[capture]\nenabled = false\n", encoding="utf8")
    rollout(tmp_path, "late", "SecretToken", extra=[
        {"type": "turn_context", "payload": {"cwd": str(tmp_path / "excluded")}}])
    rollout(tmp_path, "bot", "VisibleToken", "User: QuotedToken", source="subagent")
    assert not search("SecretToken", mode="history")["history"]
    page = search("VisibleToken", mode="history", scope="project", project_name="orchard")
    assert {m["session_id"] for m in page["history"]} == {"private", "bot"}
    assert "SecretToken" not in str(page)
    row, = search("QuotedToken", mode="history")["history"]
    assert row["role"] == "assistant" and row["origin"] == "delegated"
    assert search("VisibleToken", mode="history", scope="project")["status"] == "invalid"
    assert search("", mode="history")["status"] == "invalid"
    assert search("VisibleToken", mode="other")["status"] == "invalid"


def test_auto_supplements_only_the_missing_part(tmp_path, backend):
    _seed(backend, "orchard", "夜间还书流程", "夜间还书时要去北边的值班室。")
    rollout(tmp_path, "earlier", "夜间还书应该去哪里？", "已经不用原来的柜子。")
    rollout(tmp_path, "other", "双货币系统包含园票和工坊币。")
    q = "夜间还书应该去哪里？双货币系统怎么设计？"
    result = search(q, mode="auto", data_dir=backend.data_dir)
    assert result["memories"][0]["title"] == "夜间还书流程"
    assert result["history_query"] == "双货币系统怎么设计？"
    hit, = result["history"]
    assert hit["session_id"] == "other"
    full = search(result["history_query"], mode="history", detail="full",
                  read_cursor=hit["read_cursor"], data_dir=backend.data_dir)
    assert "园票" in full["history"][0]["messages"][0]["text"]


def test_paginate_expand_and_reject_stale_selection(tmp_path):
    q = "Needle189"
    a = rollout(tmp_path, "a", "start " * 200 + q + " tail")
    b = rollout(tmp_path, "b", q, archived=True)
    page = search(q, mode="history", budget_tokens=100, scope="project", project_name="orchard")
    first, = page["history"]
    args = page["continuation"]["arguments"]
    second = search(**args)
    last, = second["history"]
    assert {first["session_id"], last["session_id"]} == {"a", "b"}
    assert "continuation" not in second
    item = next(x for x in [first, last] if x["session_id"] == "a")
    assert q in item["excerpt"] and len(item["excerpt"]) < 400
    read = dict(mode="history", scope="project", project_name="orchard",
                detail="full", read_cursor=item["read_cursor"])
    assert len(search(q, **read)["history"][0]["messages"][0]["text"]) > 1000
    assert search(q + "X", **read)["status"] == "invalid"
    assert search(q, **{**read, "scope": "all"})["status"] == "invalid"
    a.write_bytes(a.read_bytes().replace(b"tail", b"edit"))
    assert search(q, **read)["status"] == "invalid"
    assert search(**args)["status"] == "invalid"
    b.unlink()
    assert search(q, mode="history")["total_matches"] == 1


def test_broken_sources_and_database_are_not_silent_misses(tmp_path):
    db = canonical_store_path(tmp_path / "db")
    db.parent.mkdir(exist_ok=True, parents=True)
    db.write_bytes(b"corrupt")
    path = rollout(tmp_path, "broken", "sample", compressed=True)
    path.write_bytes(path.read_bytes()[:-3])
    assert search("sample", mode="history")["status"] == "unavailable"
    rollout(tmp_path, "ok", "sample")
    page = search("sample", mode="auto")
    assert page["knowledge_status"] == "unavailable" and page["incomplete"]
    assert page["total_matches"] == 1 and page["history"][0]["session_id"] == "ok"
    assert db.read_bytes() == b"corrupt"


def test_identically_named_projects_are_separate_and_scoped(tmp_path):
    rollout(tmp_path, "first", "Orchid205", project="a/garden")
    rollout(tmp_path, "second", "Orchid205", project="b/garden")
    all_rows = search("Orchid205", mode="history")["history"]
    assert len({m["project_name"] for m in all_rows}) == 2
    for item in all_rows:
        scoped = search("Orchid205", mode="history", project_name=item["project_name"], scope="project")
        assert [row["session_id"] for row in scoped["history"]] == [item["session_id"]]


def test_monitoring_events_do_not_become_chat_and_policy_change_blocks_reread(tmp_path):
    rollout(tmp_path, "old", "Find Crimson915", extra=[
        {"type": "event_msg", "payload": {"type": "user_message", "message": "OldPrompt234"}},
        {"type": "event_msg", "payload": {"type": "agent_message", "phase": "final_answer",
                                         "message": "OldAnswer457"}},
        {"type": "response_item", "payload": {"type": "custom_tool_call_output", "output": "Hidden111"}},
        {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "Hidden111"}},
    ])
    assert not search("Hidden111", mode="history")["history"]
    assert search("OldAnswer457", mode="history")["history"][0]["role"] == "assistant"
    cursor = search("OldPrompt234", mode="history")["history"][0]["read_cursor"]
    (tmp_path / "orchard/.harness-mem.toml").write_text('[capture]\nignore_session_ids=["old"]\n', encoding="utf8")
    assert not search("OldPrompt234", mode="history", detail="full", read_cursor=cursor)["history"]


def _cite(backend, entry, path, sid, question, answer, *, digest=None):
    from contextlib import closing
    from urllib.parse import urlencode
    from uuid import uuid4

    from harness_mem.mcp.distill_projection import render_distill_exchange_windows
    from harness_mem.storage.canonical_store import CanonicalStoreRuntime
    from harness_mem.transcript_chunking import transcript_revision, transcript_source_id

    text = f"User: {question}\n\nAssistant: {answer}"
    source_id = transcript_source_id(client="codex", project_name=entry.project_name,
                                     session_id=sid, source_uri=path.as_uri())
    ref = urlencode(dict(source_id=source_id, source_revision=transcript_revision(text), exchange=1))
    link = dict(id=str(uuid4()), project_name=entry.project_name, knowledge_id=entry.id,
                source_kind="user_statement", locator="file:///unused/transcript_ledger.sqlite#" + ref,
                content_sha256=digest or render_distill_exchange_windows(text, [1])[0]["content_sha256"],
                verified_at="2026-10-22T16:00:00Z")
    with closing(CanonicalStoreRuntime(backend.data_dir)) as store:
        store.upsert_payload("knowledge_sources", link["id"], link)


def test_source_read_is_explicit_bound_and_read_only(tmp_path, backend, monkeypatch):
    entry = _seed(backend, "orchard", "Cobalt8715", "Use code Cobalt8715.")
    path = rollout(tmp_path, "old", "Use blue", "Only in May.", archived=True, compressed=True)
    _cite(backend, entry, path, "old", "Use blue", "Only in May.")
    rollout(tmp_path, "elsewhere", "Use blue", "Wrong answer.")
    before = snapshot(backend.data_dir)
    args = dict(query="Cobalt8715", mode="auto", data_dir=backend.data_dir,
                project_name="orchard", scope="project")
    assert "source_cursor" not in search("Cobalt8715", data_dir=backend.data_dir)["memories"][0]
    item, = search(**args)["memories"]
    assert "original" not in item and item["statement"] == entry.statement
    read = dict(args, detail="full", read_cursor=item["source_cursor"])
    reply = search(**read)
    turn, = reply["original"]
    assert reply["status"] == "available" and reply["unavailable"] == 0
    assert turn["session_id"] == "old" and turn["origin"] == "primary"
    assert turn["messages"] == [{"role": "user", "text": "Use blue"},
                                {"role": "assistant", "text": "Only in May."}]
    for change in (dict(query="Cobalt"), dict(scope="all"), dict(detail="auto"),
                   dict(mode="knowledge"), dict(read_cursor=item["source_cursor"] + "x")):
        assert search(**{**read, **change})["status"] == "invalid"
    monkeypatch.setenv("CODEX_THREAD_ID", "old")
    assert search(**read)["status"] == "unavailable"
    monkeypatch.setenv("CODEX_THREAD_ID", "active")
    (tmp_path / "orchard/.harness-mem.toml").write_text('[capture]\nignore_session_ids=["old"]\n')
    assert search(**read)["original"] == []
    # SQLite readers may advance a WAL read mark in shared memory. Check
    # the actual ledger, WAL and all other persisted bytes, plus file names.
    after = snapshot(backend.data_dir)
    assert before.keys() == after.keys()
    shm = Path("transcript_ledger.sqlite-shm")
    assert all(after[p] == before[p] for p in before if p != shm)


def test_source_read_revalidates_links_content_and_surviving_turns(tmp_path, backend):
    entry = _seed(backend, "orchard", "Cobalt8715", "Use code Cobalt8715.")
    args = dict(query="Cobalt8715", mode="auto", data_dir=backend.data_dir)
    first = rollout(tmp_path, "first", "First citation", "One.")
    _cite(backend, entry, first, "first", "First citation", "One.")
    old = search(**args)["memories"][0]["source_cursor"]
    second = rollout(tmp_path, "second", "Second citation", "Two.")
    _cite(backend, entry, second, "second", "Second citation", "Two.")
    assert search(**args, detail="full", read_cursor=old)["status"] == "invalid"
    current = search(**args)["memories"][0]["source_cursor"]
    read = dict(args, detail="full", read_cursor=current)
    assert {t["session_id"] for t in search(**read)["original"]} == {"first", "second"}
    first.write_bytes(first.read_bytes().replace(b"One.", b"Changed."))
    partial = search(**read)
    assert partial["incomplete"] and partial["unavailable"] == 1
    assert [t["session_id"] for t in partial["original"]] == ["second"]
    second.unlink()
    assert search(**read)["status"] == "unavailable"
    _cite(backend, entry, first, "first", "First citation", "Changed.", digest="a" * 64)
    read["read_cursor"] = search(**args)["memories"][0]["source_cursor"]
    assert search(**read)["original"] == []


def test_history_reports_causes_without_returning_exception_text(tmp_path):
    rollout(tmp_path, "good", "UsableProof")
    bad = rollout(tmp_path, "bad", "DoNotLeak")
    bad.write_bytes(bad.read_bytes() + b'{"private":BadSensitiveInput}\n')
    corrupt = rollout(tmp_path, "compressed", "DoNotLeak", compressed=True)
    corrupt.write_bytes(corrupt.read_bytes()[:-3])
    rollout(tmp_path, "broken", "DoNotLeak", extra=[["not", "a", "record"]])
    rollout(tmp_path, "unverified", "DoNotLeak",
            extra=[{"type": "session_meta", "payload": {"id": "foreign"}}])
    empty = rollout(tmp_path, "blank", "DoNotLeak")
    empty.write_bytes(b"")
    before = snapshot(tmp_path)
    result = search("UsableProof", mode="history")
    assert result["incomplete"] and result["status"] == "available"
    assert result["sessions_searched"] == 1 and result["total_matches"] == 1
    assert result["issues"] == {
        "invalid_jsonl": 1, "invalid_compression": 1, "invalid_rollout_record": 1,
        "codex_unverified_inherited_history": 1, "empty_session": 1,
    }
    assert result["issue_sessions"]["codex_unverified_inherited_history"] == ["unverified"]
    assert result["issue_sessions"]["invalid_jsonl"] == ["bad"]
    assert "BadSensitiveInput" not in str(result) and str(tmp_path) not in str(result)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("unfinished", [False, True])
def test_active_append_is_not_reported_as_broken_json(tmp_path, monkeypatch, unfinished):
    from harness_mem.search import history

    path = rollout(tmp_path, "writing", "GrowingProof")
    match, = search("GrowingProof", mode="history")["history"]
    original = history._records

    def append_then_read(p):
        assert p == path
        with p.open("ab") as stream:
            stream.write(b'{"type":' if unfinished else b"{}\n")
        return original(p)

    monkeypatch.setattr(history, "_records", append_then_read)
    result = search("GrowingProof", mode="history", detail="full", read_cursor=match["read_cursor"])
    assert result["status"] == "invalid" and result["incomplete"]
    assert result["issues"] == {"session_changed": 1}
    assert result["issue_sessions"] == {"session_changed": ["writing"]}
    assert not result["history"]


@pytest.mark.parametrize("error,code", [
    (PermissionError("private path"), "session_io_error"),
    (ValueError("private parser text"), "unreadable_session"),
])
def test_history_safe_error_labels(tmp_path, monkeypatch, error, code):
    from harness_mem.search import history

    rollout(tmp_path, "err", "PrivateProbe")

    def fail(_):
        raise error

    monkeypatch.setattr(history, "_records", fail)
    reply = search("PrivateProbe", mode="history")
    assert reply["issues"] == {code: 1} and reply["status"] == "unavailable"
    assert str(error) not in str(reply)


def test_mismatching_native_session_is_classified(tmp_path, monkeypatch):
    from harness_mem.search import history

    rollout(tmp_path, "mismatch", "MismatchProbe")
    original = history.parse_codex_archive_jsonl_session

    def mismatched(*args, **kwargs):
        meta, turns = original(*args, **kwargs)
        return {**meta, "native_session_id": "unrelated"}, turns

    monkeypatch.setattr(history, "parse_codex_archive_jsonl_session", mismatched)
    result = search("MismatchProbe", mode="auto")
    assert result["issues"] == {"session_id_mismatch": 1} and not result["history"]


def test_citation_read_reports_only_selected_session_failure(tmp_path, backend):
    entry = _seed(backend, "orchard", "Cobalt8715", "Use code Cobalt8715.")
    path = rollout(tmp_path, "cited", "Use blue", "Only in May.")
    _cite(backend, entry, path, "cited", "Use blue", "Only in May.")
    args = dict(query="Cobalt8715", mode="auto", data_dir=backend.data_dir)
    cursor = search(**args)["memories"][0]["source_cursor"]
    unrelated = rollout(tmp_path, "another", "No citation")
    for target in (path, unrelated):
        with target.open("ab") as stream:
            stream.write(b"invalid JSON\n")
    result = search(**args, detail="full", read_cursor=cursor)
    assert result["unavailable"] == 1 and not result["original"]
    assert result["issues"] == {"invalid_jsonl": 1}
    assert result["issue_sessions"] == {"invalid_jsonl": ["cited"]}


def _split_citation(tmp_path, *, compressed=False, fault=None):
    from types import SimpleNamespace
    from urllib.parse import urlencode

    from harness_mem.search import sources
    from harness_mem.transcript_chunking import source_uri_from_path, transcript_revision, transcript_source_id

    def event(name, **kwargs):
        return {"type": "event_msg", "payload": {"type": name, "turn_id": "real", **kwargs}}

    def completed(author, **kwargs):
        return event("item_completed", thread_id="split", item={"type": author, **kwargs})

    env = "<environment_context>workspace</environment_context>"
    prompt = message("user", "What shipped?", None)
    context = {"type": "turn_context", "payload": {"turn_id": "real"}}
    proof = completed("AgentMessage")
    end = event("task_complete")
    if fault == "thread":
        proof["payload"]["thread_id"] = "foreign"
    if fault == "task":
        proof["payload"]["turn_id"] = "other"
    if fault == "aborted":
        end = event("turn_aborted")
    if fault == "missing":
        proof = event("token_count")
    if fault == "another_user":
        proof = completed("UserMessage", content=prompt["payload"]["content"])
    rows = [
        event("task_started"), context, prompt, completed("UserMessage", content=prompt["payload"]["content"]),
        completed("AgentMessage"), message("assistant", "Checking.", None),
        {"type": "compacted", "payload": {}}, context, message("user", env, None),
        completed("AgentMessage"), message("assistant", "Checked.", None), proof,
        message("assistant", "The preview shipped.", None), end,
        message("user", "The preview shipped.", "later"), message("assistant", "Correct.", "later"),
    ]
    path = rollout(tmp_path, "split", "Intro", "Hello", extra=rows, compressed=compressed)
    entry = SimpleNamespace(project_name="orchard", source_report=None)
    source = transcript_source_id(client="codex", project_name=entry.project_name, session_id="split",
                                  source_uri=source_uri_from_path(path))
    text = ("User: Intro\n\nAssistant: Hello\n\nUser: What shipped?\n\nAssistant: Checking.\n\n"
            f"User: {env}\n\nAssistant: Checked.\n\nAssistant: The preview shipped.\n\n"
            "User: The preview shipped.\n\nAssistant: Correct.")
    links = []
    for window in sources.render_distill_exchange_windows(text, [2, 3, 4]):
        ref = urlencode(dict(source_id=source, source_revision=transcript_revision(text),
                             exchange=window["exchange_index"]))
        links.append(dict(locator="file:///unused#" + ref, content_sha256=window["content_sha256"]))
    return entry, links


@pytest.mark.parametrize("compressed", [False, True])
def test_only_missing_citation_recovers_same_task_after_environment(tmp_path, monkeypatch, compressed):
    from harness_mem.search import sources

    entry, links = _split_citation(tmp_path, compressed=compressed)
    before = snapshot(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(sources, "_continuation", lambda *_: pytest.fail("unexpected fallback"))
        normal = sources.read_sources(tmp_path, entry, links[:1])
        assert normal["unavailable"] == 0
        bad = sources.read_sources(tmp_path, entry, [{**links[1], "content_sha256": "wrong"}])
        assert bad["unavailable"] == 1
    result = sources.read_sources(tmp_path, entry, links)
    assert not result["unavailable"]
    first, recovered, last = result["original"]
    assert [first] == normal["original"] and [first["turn"], recovered["turn"], last["turn"]] == [2, 2, 4]
    assert [m["text"] for m in first["messages"]] == ["What shipped?", "Checking."]
    assert recovered["messages"] == [
        {"role": "user", "text": "What shipped?"}, {"role": "assistant", "text": "Checking."},
        {"role": "assistant", "text": "Checked."}, {"role": "assistant", "text": "The preview shipped."},
    ]
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("fault", ["thread", "task", "aborted", "missing", "another_user"])
def test_unproven_continuation_keeps_other_citations(tmp_path, fault):
    from harness_mem.search import sources

    entry, links = _split_citation(tmp_path, fault=fault)
    result = sources.read_sources(tmp_path, entry, links)
    assert result["unavailable"] == 1 and result["incomplete"]
    assert [item["turn"] for item in result["original"]] == [2, 4]


def test_ambiguous_sources_never_use_continuation(tmp_path, monkeypatch):
    from harness_mem.search import sources

    entry, links = _split_citation(tmp_path)
    normal = sources._dialogue

    def repeated(turns, private):
        yield from normal(turns, private)
        for number in (5, 6):
            yield number, [("assistant", "Checked."), ("assistant", "The preview shipped.")]

    monkeypatch.setattr(sources, "_dialogue", repeated)
    monkeypatch.setattr(sources, "_continuation", lambda *_: pytest.fail("ambiguous match"))
    result = sources.read_sources(tmp_path, entry, links[1:2])
    assert result["unavailable"] == 1 and not result["original"]


def test_continuation_requires_unchanged_source(tmp_path, monkeypatch):
    from harness_mem.search import sources

    entry, links = _split_citation(tmp_path)
    original = sources._same_task

    def changed(record, previous, fragment):
        with record["path"].open("ab") as stream:
            stream.write(b"{}\n")
        return original(record, previous, fragment)

    monkeypatch.setattr(sources, "_same_task", changed)
    result = sources.read_sources(tmp_path, entry, links)
    assert result["unavailable"] == 1 and [item["turn"] for item in result["original"]] == [2, 4]


def test_continuation_read_failure_is_local(tmp_path, monkeypatch):
    from harness_mem.search import sources

    entry, links = _split_citation(tmp_path, compressed=True)

    def unreadable(path):
        raise PermissionError("private path")

    monkeypatch.setattr(sources, "read_rollout_bytes", unreadable)
    result = sources.read_sources(tmp_path, entry, links)
    assert result["unavailable"] == 1 and [item["turn"] for item in result["original"]] == [2, 4]
    assert "private path" not in str(result)
