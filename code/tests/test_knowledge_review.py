"""Ephemeral source review with synthetic native files and no storage backend."""
from __future__ import annotations

import pytest

from harness_mem.adapters.source_inspection import inspect_native_source
from harness_mem.commands.knowledge_review import Review, ReviewNeeded
from harness_mem.config.merge import MergedConfig
from test_authored_distill import _message, _rewrite
from test_codex_command_execution import _event
from test_compressed_codex_evidence import REPORT, _write, archive as archive


def _review(path):
    root = path.parents[2]
    native = inspect_native_source(None, "codex", {"path": path, "session_id": "local"},
                                   project_root=root, config=MergedConfig())
    return Review(native, "sandbox", root)


def test_role_quote_rewrite_conditions_and_scope(archive):
    path, _ = archive
    rule = "Allow local exports for at most 30 days after approval."
    _rewrite(path, _write(path), _message("user", rule), _message("assistant", "I suggest a trial."))
    source = _review(path)
    result = source.validate({"text": REPORT}, "sandbox")
    assert result == {"text": "助手当时记述（未独立核实） " + REPORT,
                      "source": {"kind": "source_report", "speaker": "assistant", "scope": "account_only"}}
    for note in ({"text": "Deploy to production."},
                 {"text": "Deploy to production.", "quote": rule},
                 {"text": "The user approved a separate receipt for each batch.", "quote": REPORT},
                 {"text": rule, "quote": {"assistant": rule}},
                 {"text": rule.replace("30", "60"), "quote": rule},
                 {"text": rule.replace("at most", "at least"), "quote": rule},
                 {"text": "Allow local exports", "quote": "Allow local exports"},
                 {"text": rule, "quote": {"user": rule, "for": "unlimited"}},
                 {"text": rule, "quote": {"user": rule, "open": "undecided"}}):
        with pytest.raises(ReviewNeeded):
            source.validate(note, "sandbox")
    text = "After approval, local exports are allowed for at most 30 days."
    assert source.validate({"text": text, "quote": {"user": rule, "for": "at most 30 days"}}, "sandbox") == {
        "text": text, "source": {"kind": "user_statement", "speaker": "user"}}


def test_find_reads_all_messages_and_rejects_stale_decision(archive):
    path, _ = archive
    first = "Use blue as the default color on the dashboard."
    last = first.replace("blue", "green")
    _rewrite(path, _write(path), _message("user", first),
             *(_message("user", f"Other discussion {i}. " + "x" * 7000) for i in range(10)),
             _message("user", last))
    source = _review(path)
    page = source.find("discussion")
    assert page["more"] == 8 and len(page["matches"]) == 8
    tail = source.find("discussion", offset=page["more"])
    assert len(tail["matches"]) == 2 and "discussion 9" in tail["passage"] and tail["more"] is None
    assert first in source.find("blue")["passage"]
    with pytest.raises(ReviewNeeded, match="更正"):
        source.validate({"text": first}, "sandbox")
    assert source.validate({"text": last}, "sandbox")["text"] == last


def test_tool_pair_reopened_only_in_memory(archive):
    path, _ = archive
    report = "The tests passed."
    raw = _rewrite(path, _write(path, delegated=True), _event("local-tools", "24 passed"),
                   _message("assistant", report))
    source = _review(path)
    assert not source.find("Parent operation", "tools")["matches"]
    match, = source.find("24 passed", "tools")["matches"]
    operation = {"call": "cargo test", "result": "24 passed", "for": "tests passed", "as": "execution",
                 "choice": match["choice"]}
    result = source.validate({"text": report, "quote": [report, operation]}, "sandbox")
    assert "24 passed" not in str(result) and "choice" not in str(result)
    for invalid in (dict(operation, choice="wrong"), dict(operation, **{"as": "interaction"}),
                    dict(operation, **{"for": "published"})):
        with pytest.raises(ReviewNeeded):
            source.validate({"text": report, "quote": [report, invalid]}, "sandbox")
    with pytest.raises(ReviewNeeded, match="委派"):
        source.validate({"text": "Suggest a batch policy."}, "sandbox")
    stale = _review(path)
    _rewrite(path, raw, _event("extra", "a different run"))
    with pytest.raises(ReviewNeeded, match="变化"):
        stale.find("24 passed", "tools")
    assert not (path.parents[2] / "data").exists()


def test_file_must_be_relative_and_owner_bound(archive):
    path, _ = archive
    _write(path)
    root = path.parents[2]
    policy = "Use independent receipts for project releases."
    file = root / "policy.txt"
    file.write_text(policy, encoding="utf-8")
    source = _review(path)
    note = {"text": policy, "quote": {"file": "policy.txt", "quote": policy}}
    assert source.validate(note, "sandbox") == {"text": policy, "source": {"kind": "repository"}}
    with pytest.raises(ReviewNeeded):
        source.validate(note, "other")
    for locator in ("../policy.txt", str(file), "missing.txt"):
        with pytest.raises(ReviewNeeded):
            source.validate({"text": policy, "quote": {"file": locator, "quote": policy}}, "sandbox")
