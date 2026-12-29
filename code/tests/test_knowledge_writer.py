"""Exercise the knowledge-only writer with disposable canonical stores."""
from contextlib import closing
import json

import pytest

from harness_mem.commands import knowledge_writer as writer
from harness_mem.commands.note_source import ReviewNeeded
from harness_mem.core.schemas.knowledge import KnowledgeEntry
from harness_mem.search import read_project, search
from harness_mem.storage.canonical_store import CanonicalStoreRuntime, canonical_store_path

BLUE = dict(title="Dashboard", text="Use blue as the default dashboard colour.")
RED = dict(BLUE, text="Use red as the default dashboard colour.")


@pytest.fixture
def root(tmp_path, monkeypatch):
    for name in ("HOME", "USERPROFILE", "CODEX_HOME", "HARNESS_MEM_DATA_DIR"):
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.setenv("HARNESS_MEM_DISABLE_EMBEDDINGS", "1")
    return tmp_path / "data"


def _submit(root, *notes, key="one", validate=None, digest=None):
    return writer.submit(root, "editor", list(notes), transaction_id=key, session_id="private-session",
                         request_digest=digest, validate=validate or (lambda item, owner: {}))


@pytest.mark.parametrize("bad", [
    dict(text="one\ntwo"), dict(title="two\r"), dict(topic=["Access", "bad\npath"]),
    dict(project="C:\\escape"), dict(owner=".."), dict(owner="reader", project="writer"),
    dict(owner="private-session"), dict(topic=[]), dict(keep_both="false"),
    dict(text="codex://threads/private"), dict(text="a\u2028b"), dict(quoteX="no"),
])
def test_reject_invalid_batch_before_any_write(root, bad):
    result = _submit(root, BLUE, dict(RED, **bad))
    assert result["error"] == "needs_review" and result["issues"][0]["note"] == 2
    assert not canonical_store_path(root).exists()


def test_validation_and_conflicts_are_all_or_nothing(root):
    def validate(item, owner):
        if owner != "editor":
            raise ReviewNeeded("wrong project")
        return {"text": "error\nfrom validation"}

    bad = _submit(root, BLUE, dict(RED, owner="other"), validate=validate)
    assert [issue["note"] for issue in bad["issues"]] == [1, 2]
    for other in (dict(BLUE, title="Changed"), dict(RED, project="reader"), RED,
                  dict(BLUE, text=BLUE["text"].replace("blue", "glue"), title="Other")):
        result = _submit(root, BLUE, other)
        assert result["error"] == "needs_review"
        assert result["issues"][0]["other_note"] == 1
    assert not canonical_store_path(root).exists()
    both = _submit(root, BLUE, dict(RED, keep_both=True))
    assert both["saved"] == 2


def test_legacy_directory_remains_authoritative(root):
    file = root / "structured/knowledge_entries/old.json"
    file.parent.mkdir(parents=True)
    old = KnowledgeEntry(project_name="editor", title="Old", statement="Old policy", module_path=["Topic"])
    file.write_text(json.dumps(old.to_dict()), encoding="utf-8")
    before = file.read_bytes()
    assert _submit(root, BLUE)["error"] == "legacy_migration_required"
    assert file.read_bytes() == before and not canonical_store_path(root).exists()


def test_confirmation_replacement_and_missing_or_tampered_knowledge(root):
    first = _submit(root, dict(BLUE, topic=["UI", "Palette"]))
    assert first["saved"] == 1
    same = _submit(root, dict(BLUE, title="New heading"), key="2")
    assert same["saved"] == 0 and same["confirmed"] == 1 and not same["knowledge_changes"]
    conflict = _submit(root, RED, key="3")
    existing, = conflict["issues"][0]["existing"]
    assert existing["module"] == ["UI", "Palette"]
    choice = existing["choice"]
    assert _submit(root, dict(BLUE, confirm=choice), key="3")["confirmed"] == 1
    for invalid in (dict(RED, confirm=choice), dict(RED, replace=choice),
                    dict(RED, replace=choice, why="Change", owner="other")):
        assert _submit(root, invalid, key="4")["error"] == "needs_review"
    change = dict(RED, replace=choice, why="Updated colour")
    replaced = _submit(root, change, key="4")
    assert replaced["saved"] == replaced["removed_count"] == 1
    assert replaced["knowledge_changes"][0]["module"] == ["UI", "Palette"]
    assert _submit(root, change, key="4")["knowledge_changes"] == replaced["knowledge_changes"]
    assert _submit(root, change, key="5")["error"] == "needs_review"
    assert writer.verify(root, first["bindings"]) and writer.verify(root, same["bindings"])
    current, = read_project("editor", data_dir=root)["memories"]
    assert current["statement"] == RED["text"]
    with closing(CanonicalStoreRuntime(root)) as store:
        row, = store.list_payloads("knowledge_entries")
        store.upsert_payload("knowledge_entries", row["id"], dict(row, statement="Unreviewed"))
        assert not writer.verify(root, first["bindings"])
        assert not writer.verify(root, replaced["bindings"])
        store.delete_payload("knowledge_entries", row["id"])
        assert not writer.verify(root, first["bindings"])


def test_older_owner_and_sources_are_not_misattributed(root):
    with closing(CanonicalStoreRuntime(root)) as store:
        previous = KnowledgeEntry(id="old", project_name="origin", knowledge_project="editor",
                                  title=BLUE["title"], statement=BLUE["text"], module_path=["UI"])
        store.upsert_payload("knowledge_entries", previous.id, previous.to_dict())
        for key in ("old", "other"):
            store.upsert_payload("knowledge_sources", key, dict(id=key, knowledge_id=key,
                                 project_name="origin", source_kind="user_statement", locator="legacy"))
    assert _submit(root, BLUE)["confirmed"] == 1
    old, = writer.related(root, "editor", "Dashboard")["matches"]
    assert old["source"]["kind"] == "user_statement"
    update = dict(RED, replace=old["choice"], why="Updated")
    assert _submit(root, update, key="2")["removed_count"] == 1
    with closing(CanonicalStoreRuntime(root, read_only=True)) as store:
        assert store.count("knowledge_entries") == 1
        assert [row["id"] for row in store.list_payloads("knowledge_sources")] == ["other"]
    assert "source" not in writer.related(root, "editor", "Dashboard")["matches"][0]
    assert read_project("origin", data_dir=root)["status"] == "empty"


def test_readback_failure_then_same_request_replays_actual_counts(root, monkeypatch):
    def validate(item, owner):
        return dict(source={"speaker": "user"}, text=item["text"])

    def unavailable(*args, **kwargs):
        raise OSError("read-only store unavailable after commit")

    note = dict(BLUE, quote="discardable quote")
    with monkeypatch.context() as patch:
        patch.setattr(writer, "_readback", unavailable)
        assert _submit(root, note, validate=validate, digest="same")["error"] == "knowledge_readback_failed"
    assert _submit(root, RED, digest="same")["error"] == "different_committed_request"
    assert _submit(root, note, digest="different")["error"] == "different_committed_request"
    result = _submit(root, dict(reversed(list(note.items()))), digest="same", validate=validate)
    assert result["idempotent_replay"] and result["readback_verified"] and result["saved"] == 1
    assert result["knowledge_changes"][0]["source"] == {"speaker": "user"}
    assert search("dashboard", data_dir=root)["memories"][0]["statement"] == BLUE["text"]
    with closing(CanonicalStoreRuntime(root, read_only=True)) as store:
        assert store.count("knowledge_entries") == 1
        assert store.count("knowledge_sources") == store.count("observations") == 0
        tx = store.payload_transaction_result("distill:" + writer.sha256(b"one").hexdigest())
        assert BLUE["text"] not in str(tx) and "speaker" not in str(tx)
    assert b"discardable quote" not in canonical_store_path(root).read_bytes()


def test_concurrent_add_detected_before_commit(root, monkeypatch):
    original = CanonicalStoreRuntime.apply_payload_transaction

    def race(store, **kwargs):
        with closing(CanonicalStoreRuntime(root)) as other:
            row = KnowledgeEntry(project_name="editor", module_path=["UI"], title=RED["title"],
                                 statement=RED["text"])
            other.upsert_payload("knowledge_entries", row.id, row.to_dict())
        return original(store, **kwargs)

    monkeypatch.setattr(CanonicalStoreRuntime, "apply_payload_transaction", race)
    assert _submit(root, BLUE)["error"] == "needs_review"
    rows = read_project("editor", data_dir=root)["memories"]
    assert [row["statement"] for row in rows] == [RED["text"]]


def test_scoped_related_automatic_and_paging(root):
    notes = [dict(title=f"Dashboard {i}", text=f"Policy {i}", topic=["UI", str(i)]) for i in range(11)]
    assert _submit(root, *notes)["saved"] == 11
    assert _submit(root, dict(BLUE, owner="other"), key="2")["saved"] == 1
    page = writer.related(root, "editor", "dashboard")
    tail = writer.related(root, "editor", "dashboard", offset=page["more"])
    assert page["more"] == 8 and tail["more"] is None
    assert {r["statement"] for r in page["matches"] + tail["matches"]} == {n["text"] for n in notes}
    assert len(writer.related(root, "editor", "dashboard", automatic=True)["matches"]) == 5
    assert writer.related(root, "other", "dashboard")["matches"][0]["statement"] == BLUE["text"]


def test_legacy_assistant_account_is_never_confirmed_as_a_user_decision(root):
    from harness_mem.core.schemas.source_report import SourceReport

    report = SourceReport(speaker="assistant", period="unknown", session_id="legacy", source_id="fixture",
                          source_revision="old", exchange_indexes=[1], text=BLUE["text"], topic_title=BLUE["title"])
    entry = KnowledgeEntry(project_name="editor", module_path=["UI"], source_report=report,
                           title=report.render_title(), statement=report.render_statement())
    with closing(CanonicalStoreRuntime(root)) as store:
        store.upsert_payload("knowledge_entries", entry.id, entry.to_dict())
    assert _submit(root, BLUE)["error"] == "needs_review"

    def account(item, owner):
        return dict(source=dict(kind="source_report", speaker="assistant"),
                    text="助手当时记述（未独立核实） " + item["text"])

    same = _submit(root, dict(BLUE, title="Changed heading"), validate=account)
    assert same["confirmed"] == 1 and not same["saved"]
    with closing(CanonicalStoreRuntime(root, read_only=True)) as store:
        assert store.list_payloads("knowledge_entries") == [entry.to_dict()]
