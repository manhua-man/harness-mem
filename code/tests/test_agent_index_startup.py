"""Manual Agent calls must not repair a legacy full-text index at startup."""

import asyncio
from contextlib import closing

import pytest

from harness_mem.core.schemas.observation import Observation
from harness_mem.distill import LegacyDistill as Distill
from harness_mem.search import search
from harness_mem.storage.canonical_store import CanonicalStoreRuntime
from harness_mem.storage.local_memory_backend import LocalMemoryBackend
from test_global_memory_defaults import _seed
from test_manual_session_flow import manual_fixture as manual_fixture


@pytest.fixture
def missing_index(manual_fixture, monkeypatch):
    """Simulate a migrated observation and a separate missing trigram posting."""
    monkeypatch.setenv("HARNESS_MEM_DISABLE_EMBEDDINGS", "1")
    backend, _, _ = manual_fixture
    old = Observation(
        id="old", client="codex", session_id="historical",
        content_type="transcript", raw_content="legacy marker from another project",
    )
    store = backend.verbatim_store
    asyncio.run(store.save(old))
    store.index.delete_observation_trigrams(old.id)
    with closing(CanonicalStoreRuntime(backend.data_dir)) as canonical:
        payload = {**old.to_dict(), "id": "migrated", "legacy_extension": "preserve this"}
        before = canonical.upsert_payload("observations", "migrated", payload)
        yield backend, store.index
        assert canonical.get_row("observations", "migrated") == before


def test_search_reopens_current_knowledge_without_replaying_observations(missing_index):
    backend, index = missing_index
    item = _seed(backend, "north", "Library policy", "Keep the atlas upstairs.")
    for _ in range(2):
        result = search("atlas", data_dir=backend.data_dir, detail="full")
        assert result["memories"] == [
            {"title": item.title, "statement": item.statement, "project_name": item.project_name,
             "source": {"kind": "repository"}}
        ]
        assert index.count("observations") == 1
        assert index.observation_ids_with_trigrams() == set()


def test_manual_distill_defers_text_until_requested(missing_index, manual_fixture):
    backend, index = missing_index
    _, root, write = manual_fixture
    write("selected", text="An isolated greeting.")
    d = Distill(backend.data_dir)
    sessions = d.sessions(project_root=str(root), clients=["cursor"])["sessions"]
    packet = d.open(project_root=str(root), sessions=sessions)
    assert "An isolated greeting." in packet["text"]
    receipt = d.save(packet, [], outcome="An isolated greeting was answered.")
    assert receipt["success"], receipt
    assert Distill(backend.data_dir).open(batch_id=packet["batch_id"])["status"] == "completed"
    assert index.observation_ids_with_trigrams() == set()
    assert index.count("observations") == 2
    row, = index.list("observations", "text_pending=1", order_by="id")
    assert row["session_id"] == "selected" and row["raw_content"] == ""
    store = backend.verbatim_store
    assert "isolated" in asyncio.run(store.get(row["id"])).raw_content
    assert asyncio.run(store.list(session_id="selected"))[0].id == row["id"]
    assert row["id"] not in index.observation_ids_with_trigrams()
    # This reader was open before Distill wrote the row.
    hit, = asyncio.run(store.search("isolated", mode="fts"))
    assert hit.id == row["id"]
    assert index.observation_ids_with_trigrams() == {hit.id}
    assert index.get("observations", hit.id)["text_pending"] == 0


def test_manual_replacement_invalidates_old_index_and_reopens_on_demand(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_MEM_DISABLE_EMBEDDINGS", "1")
    full = LocalMemoryBackend(tmp_path)
    asyncio.run(full.init())
    item = Observation(
        id="same", client="codex", session_id="one", metadata={"project_name": "p"},
        content_type="transcript", raw_content="discarded token",
    )
    asyncio.run(full.verbatim_store.save(item))
    asyncio.run(full.close())
    manual = LocalMemoryBackend(tmp_path)
    asyncio.run(manual.init(backfill_verbatim_index=False))
    store = manual.verbatim_store
    try:
        item.raw_content = "replacement token"
        asyncio.run(store.save(item))
        assert not store.index.observation_ids_with_trigrams()
        assert not store.index.search("observations", "discarded")
        assert not store.index.search("observations", "replacement")
        assert store.exact_index_generation_report()["deferred_count"] == 1
        asyncio.run(store.save(item.model_copy(update={"id": "pending-delete"})))
        assert asyncio.run(store.delete("pending-delete"))
        asyncio.run(store.save(item.model_copy(update={"id": "soft-delete"})))
        assert asyncio.run(store.soft_delete("soft-delete"))
    finally:
        asyncio.run(manual.close())
    asyncio.run(full.init())
    store = full.verbatim_store
    try:
        assert not store.index.observation_ids_with_trigrams()
        assert [row.id for row in asyncio.run(store.timeline())] == ["same"]
        hit, = asyncio.run(store.regex_search_observations("replacement", project_name="p"))
        assert hit.observation.id == "same"
        assert not asyncio.run(store.search("discarded", mode="fts"))
        assert store.index.observation_ids_with_trigrams() == {"same"}
        assert not store.exact_index_generation_report()["has_issue"]
    finally:
        asyncio.run(full.close())


def test_full_backend_repairs_legacy_search_without_rewriting_canonical_data(missing_index):
    backend, index = missing_index
    reopened = LocalMemoryBackend(backend.data_dir)
    asyncio.run(reopened.init())
    try:
        hits = asyncio.run(reopened.verbatim_store.regex_search_observations("legacy marker"))
        assert {hit.observation.id for hit in hits} == {"old", "migrated"}
        assert index.observation_ids_with_trigrams() == {"old", "migrated"}
    finally:
        asyncio.run(reopened.close())
