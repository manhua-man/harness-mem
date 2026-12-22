"""Bind explicitly cited claims, conditions and operations to verified source passages."""

from __future__ import annotations

from hashlib import sha256
import json
import re

from harness_mem.commands.evidence_admission import resolve_repository_evidence_path
from harness_mem.core.schemas.assimilation import AgentKnowledgeReview
from harness_mem.core.schemas.evidence import EvidenceBinding, EvidenceRef
from harness_mem.mcp.distill_projection import _parse_exchanges, render_distill_exchange_windows


_UI_ACTION = re.compile(
    r"(?:await\s+)?[\w.\[\]]+(?:\([^\n;]*?\))?\.(?:click|press|fill|tap|selectOption)\([^\n;]*\);?"
)
_SH_ACTION = re.compile(
    r"^(?:(?:\.venv[/\\]Scripts[/\\])?(?:python(?:\.exe)?|uv)\s+(?:-m\s+)?"
    r"[\w./-]+|(?:npx|npm|pnpm|yarn|pytest|node|cargo|cmake|go|dotnet)\s+[\w./-]+|"
    r"git\s+(?:push|clone|commit|checkout|switch|merge|rebase)\b)",
    re.IGNORECASE,
)


def codex_user_span(message: str) -> tuple[int, int]:
    """Restrict both quote discovery and storage to the same original coordinates."""
    body = message.strip()
    for tag in ("environment_context", "in-app-browser-context", "subagent_notification"):
        if body.startswith((f"<{tag}>", f"<{tag} ")):
            _, end, rest = body.partition(f"</{tag}>")
            if not end:
                return 0, 0
            body = rest.strip().removeprefix("## My request:").strip()
    if not body:
        return 0, 0
    start = message.rindex(body)
    if body.startswith("<realtime_delegation"):
        # The transcript can repeat the input and include earlier assistant speech.
        # A tail flush has a separate source tag and no new user request.
        prefix = re.match(r"<realtime_delegation>\s*<input>", body)
        if not prefix or not body.endswith("</realtime_delegation>"):
            return 0, 0
        text, end, tail = body[prefix.end():].partition("</input>")
        if (not end or "<input>" in text or "<transcript_delta>" in text
                or not tail.lstrip().startswith(("<transcript_delta>", "</realtime_delegation>"))):
            return 0, 0
        start += prefix.end()
        return start, start + len(text)
    return start, start + len(body)


def bind_review_evidence(
    *, review: AgentKnowledgeReview, statement: str, refs: list[EvidenceRef],
    transcript: str, project_root: str | None, native: dict | None = None, client: str | None = None,
) -> list[EvidenceRef]:
    """Check exact source text before any candidate can be staged."""
    if review.evidence is None:
        if review.operations:
            raise ValueError("a native operation must also bind the originating knowledge claim")
        return refs
    if not statement or any(phrase not in statement for phrase in review.conditions):
        raise ValueError("review conditions must be present in the submitted knowledge")
    if review.undecided_state and review.undecided_state not in statement:
        raise ValueError("review undecided state must be present in the submitted knowledge")
    required = {("claim", statement), *(("condition", phrase) for phrase in review.conditions)}
    if review.undecided_state:
        required.add(("undecided_state", review.undecided_state))
    covered: set[tuple[str, str]] = set()
    excerpts: dict[tuple[int, int | None], str] = {}
    bindings: list[list[EvidenceBinding]] = [[] for _ in refs]
    for item in review.evidence:
        if item.target == "condition":
            destination = item.condition
        else:
            if item.condition is not None:
                raise ValueError("only a condition binding may name a condition")
            destination = statement if item.target == "claim" else review.undecided_state
        if destination is None or (item.target, destination) not in required or item.ref > len(refs):
            raise ValueError("review evidence must name a submitted claim, condition or state and its typed reference")
        ref = refs[item.ref - 1]
        key = (item.ref, item.message_index)
        if key not in excerpts:
            excerpts[key] = _reference_text(ref, item.message_index, transcript, project_root)
        source = excerpts[key]
        start, end = 0, len(source)
        if client in {"codex", "codex-archive"} and ref.kind == "user_statement":
            start, end = codex_user_span(source)
        offset = source.find(item.quote, start, end)
        if not item.quote.strip() or offset < 0 or source.find(item.quote, offset + 1, end) >= 0:
            raise ValueError(f"review evidence ref {item.ref} needs an exact, uniquely located source quote")
        binding = EvidenceBinding(
            target=item.target, target_sha256=sha256(destination.encode()).hexdigest(),
            quote_sha256=sha256(item.quote.encode()).hexdigest(),
            message_index=item.message_index, start=offset, end=offset + len(item.quote),
        )
        if binding not in bindings[item.ref - 1]:
            bindings[item.ref - 1].append(binding)
        covered.add((item.target, destination))
    if required != covered or any(not items for items in bindings):
        raise ValueError("bind the claim, every retained condition or undecided state, and each cited source")
    if review.operations:
        _bind_operations(review, statement, bindings, native or {})
    return [ref.model_copy(update={"bindings": items}) for ref, items in zip(refs, bindings)]


def _bind_operations(review: AgentKnowledgeReview, statement: str,
                     bindings: list[list[EvidenceBinding]], native: dict) -> None:
    from harness_mem.adapters.native_tool_evidence import paired_tool_records

    if native.get("status") != "available":
        raise ValueError("original native call and result could not be reopened")
    pairs = paired_tool_records(native["records"])
    for item in review.operations:
        pair = pairs.get(item.call_id)
        if (item.ref > len(bindings) or item.phrase not in statement
                or not any(binding.target == "claim" for binding in bindings[item.ref - 1])
                or not pair or pair[0]["native_line"] != item.call_line or pair[1]["native_line"] != item.result_line):
            raise ValueError("operation needs the original paired call and result for the submitted claim phrase")
        call, result = pair
        for quote, record in ((item.call_quote, call), (item.result_quote, result)):
            if not quote.strip() or record["text"].count(quote) != 1:
                raise ValueError("operation evidence needs exact, unique call and result passages")
        name = str(call.get("name") or "").casefold()
        command = item.call_quote.strip()
        if call.get("native_item_type") == "CommandExecution":
            arguments = {"command": call["text"]}
        else:
            try:
                arguments = json.loads(call["text"])
            except (TypeError, ValueError):
                arguments = {}
        if not isinstance(arguments, dict):
            arguments = {}
        script = arguments.get("code")
        shell = arguments.get("cmd") or arguments.get("command")
        if item.observed_as == "interaction" and not (
            re.search(r"(?:^|[_.])(?:click|press|fill|tap|select_option)$", name)
            or "node_repl" in name and isinstance(script, str)
            and script.strip() == command and _UI_ACTION.fullmatch(command)
        ):
            raise ValueError("native evidence shows no direct interaction in the cited action")
        if item.observed_as == "execution" and not (
            isinstance(shell, str) and shell.strip().startswith(command) and _SH_ACTION.match(command)
        ):
            raise ValueError("native evidence shows no supported command execution in the cited action")
        offset = result["text"].index(item.result_quote)
        bindings[item.ref - 1].append(EvidenceBinding(
            target="operation", target_sha256=sha256(item.phrase.encode()).hexdigest(),
            quote_sha256=sha256(item.result_quote.encode()).hexdigest(),
            start=offset, end=offset + len(item.result_quote),
            native_trace={
                "observed_as": item.observed_as, "native_sha256": native["native_sha256"],
                "call_line": item.call_line, "result_line": item.result_line,
                "call_quote_sha256": sha256(item.call_quote.encode()).hexdigest(),
                **{key: call[key] for key in ("native_item_type", "status", "exit_code") if key in call},
            },
        ))


def _reference_text(
    ref: EvidenceRef, message_index: int | None, transcript: str, project_root: str | None,
) -> str:
    if ref.kind == "repository" and ref.locator and message_index is None:
        path, _ = resolve_repository_evidence_path(ref.locator, project_root)
        if path is None:
            raise ValueError("review evidence repository path is unavailable")
        try:
            raw = path.read_bytes()
            if sha256(raw).hexdigest() == ref.content_sha256:
                return raw.decode("utf-8")
        except (UnicodeError, OSError) as exc:
            raise ValueError("review evidence repository text is unavailable") from exc
        raise ValueError("review evidence repository version changed")
    if ref.kind in {"source_report", "user_statement"} and ref.exchange_index and message_index:
        windows = render_distill_exchange_windows(transcript, [ref.exchange_index])
        if not windows or windows[0]["content_sha256"] != ref.content_sha256:
            raise ValueError("review evidence exchange version changed")
        role = "user" if ref.kind == "user_statement" else ref.role
        if role in {"user", "assistant"}:
            messages = _parse_exchanges(transcript)[1][ref.exchange_index - 1][role]
            if message_index <= len(messages):
                return str(messages[message_index - 1])
    raise ValueError("review evidence requires a repository file or the cited authored exchange and message index")
