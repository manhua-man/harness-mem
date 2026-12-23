"""Reopen verified Codex turns cited by a current knowledge entry."""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import os
import sqlite3
from urllib.parse import parse_qs, urlsplit

from harness_mem.adapters.parser import render_codex_conversation
from harness_mem.capture_policy import redact_private_text
from harness_mem.commands.manual_condition_review import codex_user_span
from harness_mem.config.errors import ConfigError
from harness_mem.mcp.distill_projection import _parse_exchanges, render_distill_exchange_windows
from harness_mem.search.history import CodexAdapter, _conversation, _dialogue, _digest, _failure_code
from harness_mem.storage.transcript_store import TranscriptStore
from harness_mem.transcript_chunking import source_uri_from_path, transcript_revision, transcript_source_id


def source_cursor(binding, entry, links):
    # Bind even when a citation changed without changing the stored statement.
    return "src." + _digest([binding, entry.model_dump(mode="json"), sorted(
        (link["locator"], link["content_sha256"]) for link in links
    )])


def _references(links):
    # Never open the path embedded in a locator. Only use the caller's store.
    groups = defaultdict(set)
    missing = 0
    for link in links:
        try:
            params = parse_qs(urlsplit(link["locator"]).fragment, strict_parsing=True)
            source, = params["source_id"]
            revision, = params["source_revision"]
            number, = params["exchange"]
            if not source or not revision or not number.isdecimal() or int(number) < 1:
                raise ValueError
            groups[source, revision].add((int(number), link["content_sha256"]))
        except (KeyError, ValueError, TypeError):
            missing += 1
    return groups, missing


def _candidates(directory, entry, source, revision, records, issue_sessions):
    # An archived or relocated session may have a different native path.
    session_id = None
    if (directory / "transcript_ledger.sqlite").is_file():
        with closing(TranscriptStore(directory, read_only=True)) as store:
            frozen = store.get_revision(source, revision)
        if frozen is not None:
            if (frozen.project_name != entry.project_name
                    or frozen.client not in {"codex", "codex-archive"}):
                return
            session_id = frozen.session_id
    report = entry.source_report
    if report and (report.source_id, report.source_revision) == (source, revision):
        if session_id and session_id != report.session_id:
            return
        session_id = report.session_id

    for record in records:
        sid = record["session_id"]
        if sid == os.environ.get("CODEX_THREAD_ID"):
            continue
        if session_id:
            if sid != session_id:
                continue
        elif not any(transcript_source_id(
            client=client, project_name=entry.project_name, session_id=sid,
            source_uri=source_uri_from_path(record["path"]),
        ) == source for client in ("codex", "codex-archive")):
            continue
        try:
            conversation = _conversation(record)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, ConfigError) as exc:
            issue_sessions[_failure_code(exc)].add(sid)
            raise
        if conversation is None:
            continue
        meta, turns, _, private = conversation
        text = render_codex_conversation(turns)
        if private:
            text, _ = redact_private_text(text)
        if transcript_revision(text) == revision:
            yield sid, meta, text, dict(_dialogue(turns, private))


def _turns(candidate, references):
    sid, meta, text, dialogue = candidate
    windows = {w["exchange_index"]: w["content_sha256"]
               for w in render_distill_exchange_windows(text, [i for i, _ in references])}
    exchanges = _parse_exchanges(text)[1]
    for index, digest in sorted(references):
        if windows.get(index) != digest:
            continue
        # Distill may merge exchanges. A matching ordinal alone is insufficient.
        cited = set()
        exchange = exchanges[index - 1]
        for role in ("user", "assistant"):
            for body in exchange[role]:
                if role == "user":
                    body = body[slice(*codex_user_span(body))]
                if body.strip():
                    cited.add((role, body.strip()))
        matches = [n for n, msgs in dialogue.items() if cited and cited.issubset(msgs)]
        if len(matches) == 1:
            number, = matches
            yield {
                "session_id": sid, "time": meta.get("start_timestamp"), "turn": number,
                "origin": meta["codex_session_origin"]["kind"],
                "messages": [{"role": role, "text": body} for role, body in dialogue[number]],
            }


def read_sources(directory, entry, links):
    groups, missing = _references(links)
    originals = []
    issue_sessions = defaultdict(set)
    try:
        records = CodexAdapter(None, scope="all").list_session_metadata(issues=[])
    except (OSError, ValueError, ConfigError):
        records = []
    for (source, revision), references in sorted(groups.items()):
        missing += len(references)
        try:
            candidate, = _candidates(directory, entry, source, revision, records, issue_sessions)
            for item in _turns(candidate, references):
                if item not in originals:
                    originals.append(item)
                missing -= 1
        except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, AttributeError, ConfigError):
            continue
    result = {"status": "available" if originals else "unavailable", "memories": [],
              "original": originals, "unavailable": missing}
    if missing:
        result["incomplete"] = True
    if issue_sessions:
        result["issues"] = {code: len(ids) for code, ids in issue_sessions.items()}
        result["issue_sessions"] = {code: sorted(ids) for code, ids in issue_sessions.items()}
    return result
