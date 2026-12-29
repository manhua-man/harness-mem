"""Check an inspected conversation in memory. Never create a source or a ledger."""
from __future__ import annotations

from difflib import SequenceMatcher
from functools import cached_property
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
from types import SimpleNamespace

from harness_mem.adapters.codex_rollout import decode_rollout_bytes
from harness_mem.adapters.native_tool_evidence import _activity, _tool_records
from harness_mem.adapters.parser import _render_cursor_content_items, _render_grok_content
from harness_mem.adapters.snapshot import _authored_capture_hashes, _native_claude_rendering
from harness_mem.adapters.source_inspection import InspectedSource, ownership_for, structured_roots
from harness_mem.adapters.source_metadata import codex_history_start, codex_origin_allows_user_statements
from harness_mem.capture_policy import redact_private_text
from harness_mem.commands.evidence_admission import _native_sqlite_conversation, resolve_repository_evidence_path
from harness_mem.commands.manual_condition_review import bind_review_evidence
from harness_mem.commands.note_source import NoteSource, ReviewNeeded, activity_hint, excerpt, prose, show_pair
from harness_mem.core.schemas.assimilation import AgentKnowledgeReview
from harness_mem.core.schemas.evidence import EvidenceRef
from harness_mem.mcp.distill_projection import _ENTRY_RE
from harness_mem.native_source_cleanup import _is_link_or_reparse, path_from_local_file_uri


# These checks catch obvious losses during rewriting. A matching phrase does
# not establish semantic equivalence; the author still reviews the full session.
_QUALIFIERS = [
    re.compile(pattern, re.I) for pattern in (
        r"\b(?:not|never|cannot|don't|no|mustn't)\b|不[得能可要准许]|禁止|不可|未获|尚未|暂不|没有",
        r"\b(?:if|unless|only|except|until|provided that)\b|只有|仅|除非|如果|才可|仅限|否则|例外|除外",
        r"\b(?:pending|undecided|unconfirmed|unapproved|proposed|suggest|tentative)\b|待定|待确认|尚未|未批准|未决定|建议|提议",
        r"\b(?:at most|up to|maximum|no more than)\b|最多|至多|不超过|上限",
        r"\b(?:at least|minimum|no less than)\b|至少|不低于|下限",
    )
]
_NUMBERS = re.compile(r"\d+(?:\.\d+)*%?")
_BOUNDARY = re.compile(r"[。！？\n]|[.!?](?=\s|$)")
_CORRECTION = re.compile(r"^\s*(?:actually|correction|instead|change|replace)\b|更正|改成|改为|改用|取消|纠正", re.I)


def _terms(text):
    words = set(re.findall(r"[a-z][a-z0-9_-]{2,}", text.casefold()))
    words.difference_update({"the", "and", "are", "was", "for", "from", "with", "user", "that", "this",
                             "keep", "use", "after", "before", "only", "must"})
    for run in re.findall(r"[\u3400-\u9fff]{2,}", text):
        words.update(run[i:i + 2] for i in range(len(run) - 1))
    return words


def _sentence(body, quote):
    start = body.index(quote)
    end = start + len(quote)
    before = _BOUNDARY.split(body[:start])[-1]
    after = "" if _BOUNDARY.search(quote[-1:]) else _BOUNDARY.split(body[end:], 1)[0]
    return before + quote + after


def _check_claim(source, text, refs, review):
    claims = [item for item in review["evidence"] if item["target"] == "claim"]
    evidence = " ".join(" ".join(item["quote"].split()) for item in claims)
    if text not in evidence:
        # Near-verbatim substitutions can invert a decision even if almost
        # every token matches. Ask for review instead of accepting a changed value.
        def words(value):
            return re.findall(r"[a-zA-Z0-9_-]+|[\u3400-\u9fff]", value.casefold())
        original, rewritten = words(evidence), words(text)
        if 4 <= len(original) == len(rewritten) and sum(a != b for a, b in zip(original, rewritten)) == 1:
            raise ReviewNeeded("正文改动了原句中的单个取值，请核对最新决定。")
        if not _terms(text).intersection(_terms(evidence)):
            raise ReviewNeeded("正文与所引原话没有可核对的共同内容。请补充依据或调整正文。")
        if re.search(r"用户(?:已)?(?:同意|批准|决定|授权|确认)|\buser (?:approved|authorized|decided)\b", text, re.I):
            if not any(ref["kind"] == "user_statement" for ref in refs):
                raise ReviewNeeded("助手记述不能代替用户授权。")
    contexts = []
    user_claims = []
    for item in claims:
        ref = refs[item["ref"] - 1]
        quote = item["quote"]
        if ref["kind"] == "repository":
            path, _ = resolve_repository_evidence_path(ref["locator"], source.job.project_root)
            try:
                if path is None:
                    raise ReviewNeeded("文件不在可核验范围。")
                raw = path.read_bytes()
                if sha256(raw).hexdigest() != ref["content_sha256"]:
                    raise ReviewNeeded("核对时文件内容已变化。")
                contexts.append(_sentence(raw.decode("utf-8"), quote))
            except (OSError, UnicodeError, ValueError) as error:
                raise ReviewNeeded("请重新核对文件原句。") from error
            continue
        index, role = ref["exchange_index"], ref["role"]
        body = source.bodies[index, role, item["message_index"]]
        contexts.append(_sentence(body, quote))
        if role == "user":
            user_claims.append((index, quote))
    context = " ".join(contexts)
    if any(bool(pattern.search(context)) != bool(pattern.search(text)) for pattern in _QUALIFIERS):
        raise ReviewNeeded("请核对正文中的否定、限制条件或待定状态。")
    if set(_NUMBERS.findall(context)) != set(_NUMBERS.findall(text)):
        raise ReviewNeeded("请核对条件中的数值、版本或期限。")
    if not user_claims:
        return
    # Do not silently promote an earlier near-copy after an explicit correction.
    last = max(index for index, _ in user_claims)
    for index, role, _, later in source.messages:
        if index <= last or role != "user" or later in evidence:
            continue
        for _, claim in user_claims:
            if claim in later and not _CORRECTION.search(later):
                continue
            if (_CORRECTION.search(later) and _terms(later).intersection(_terms(claim))
                    or 8 <= len(claim) <= 2000 and .75 * len(claim) <= len(later) <= 1.25 * len(claim)
                    and SequenceMatcher(None, claim, later).ratio() >= .85):
                raise ReviewNeeded("后文可能已更正这条决定。请核对最新发言并补充依据。")


def _opencode_messages(raw, session_id):
    """Use the selected export's message/part ownership, never display labels or reasoning."""
    from harness_mem.adapters.opencode.adapter import _decode_json, _message_text

    header, *records = [json.loads(line) for line in raw.splitlines() if line.strip()]
    if header.get("format") != "harness-mem-opencode-session-v1" or header.get("session_id") != session_id:
        raise ReviewNeeded("无法核对 OpenCode 导出的会话归属。")
    messages, parts = {}, {}
    for record in records:
        table, row = record["table"], record["row"]
        if table == "session" and row.get("id") == session_id:
            continue
        if table not in {"message", "part"} or row.get("session_id") != session_id:
            raise ReviewNeeded("OpenCode 记录不属于同一会话。")
        payload = _decode_json(row["data"])
        if (not isinstance(payload, dict) or payload.get("sessionID", session_id) != session_id
                or payload.get("id", row["id"]) != row["id"]):
            raise ReviewNeeded("OpenCode 消息内容或身份无法核实。")
        if table == "message":
            if row["id"] in messages:
                raise ReviewNeeded("OpenCode 消息标识重复。")
            messages[row["id"]] = payload
        elif payload.get("type") == "text" and not payload.get("synthetic"):
            key = row["message_id"]
            if key not in messages or payload.get("messageID", key) != key:
                raise ReviewNeeded("OpenCode 内容与发言人无法对应。")
            parts.setdefault(key, []).append(payload)
    for key, message in messages.items():
        yield {"role": message.get("role"), "content": _message_text(message, parts.get(key, []))}


def _antigravity_messages(raw):
    roles = {"USER_INPUT": "user", "PLANNER_RESPONSE": "assistant", "AI_RESPONSE": "assistant"}
    for line in raw.decode("utf-8-sig").splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        role = roles.get(event.get("type"))
        if role:
            if event.get("source") not in (None, "USER" if role == "user" else "MODEL"):
                raise ReviewNeeded("Antigravity 消息类型和发言来源不一致。")
            yield {"role": role, "content": event.get("content")}


def _conversation(native):
    """Use the inspected, privacy-filtered projection, never labels inside arbitrary JSON."""
    raw = native.captured_bytes or native.text.encode()
    if native.client in {"codex", "codex-archive"}:
        users = native.authored_user_texts or []
        if native.capture_config and native.capture_config.capture_private_tags:
            users = [redact_private_text(value)[0] for value in users]
        if not _authored_capture_hashes(native.text, native.text, users, private_tags=False):
            raise ReviewNeeded("原生用户发言与会话中的角色边界不一致。")
        return native.text
    if native.client == "claude-code":
        return _native_claude_rendering(raw, native.session_id) or ""
    revision = SimpleNamespace(client=native.client, session_id=native.session_id,
                               source_kind=native.record.get("source_kind"))
    typed = _native_sqlite_conversation(revision, raw)
    if typed is not None:
        return typed
    if native.client == "opencode":
        rows = _opencode_messages(raw, native.session_id)
    elif native.client == "antigravity":
        rows = _antigravity_messages(raw)
    elif native.client == "hermes":
        rows = json.loads(raw)["messages"]
    elif native.client == "cursor" and b"cursorDiskKV-v1" in raw[:512]:
        from harness_mem.adapters.cursor.sqlite_history import cursor_export_messages
        rows = cursor_export_messages(raw, native.session_id)
    elif native.client in {"grok", "cursor"}:
        rows = (json.loads(line) for line in raw.split(b"\n") if line.strip())
    else:
        raise ReviewNeeded("无法核实此宿主的原生发言角色。")
    blocks = []
    for row in rows:
        role = row.get("type", row.get("role")) if native.client == "grok" else row.get("role")
        if role not in {"user", "assistant"}:
            continue
        message = row.get("message", row)
        if not isinstance(message, dict) or message.get("role", role) != role:
            raise ReviewNeeded("原生发言角色不一致。")
        content = message.get("content")
        body = (_render_cursor_content_items(content) if native.client == "cursor" and isinstance(content, list)
                else _render_grok_content(content))
        if _ENTRY_RE.search(body):
            raise ReviewNeeded("发言内含有无法区分的角色标记。")
        if body:
            blocks.append(f"{role.title()}: {body}")
    return "\n\n".join(blocks)


def _tool_trace(native, job):
    """Reopen only the selected native revision, excluding inherited parent operations."""
    if native.client not in {"codex", "codex-archive"} or not native.native_input_digest:
        raise ReviewNeeded("此来源没有可核实的 Codex 工具记录。")
    path = path_from_local_file_uri(native.source_uri)
    if any(_is_link_or_reparse(p) for p in (path, *path.parents)):
        raise ReviewNeeded("工具记录路径不可核实。")
    _activity(job, path)
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != native.native_input_digest:
        raise ReviewNeeded("原生工具记录已变化，请重新打开会话。")
    with BytesIO(decode_rollout_bytes(path, raw)) as stream:
        del raw
        numbered = [(i, json.loads(line)) for i, line in enumerate(stream, 1) if line.strip()]
    rows = [row for _, row in numbered]
    start = codex_history_start(rows)
    if start:
        numbered = [numbered[0], *numbered[start:]]
    headers = [row["payload"]["id"] for _, row in numbered if row.get("type") == "session_meta"]
    if not headers or set(headers) != {native.session_id} or not job.project_root or (
            ownership_for(structured_roots(rows, "codex"), Path(job.project_root)) != "project"):
        raise ReviewNeeded("工具记录与所选会话或项目不符。")
    for _, row in reversed(numbered):
        if row.get("type") == "event_msg":
            kind = row["payload"].get("type")
            if kind == "task_started":
                raise ReviewNeeded(activity_hint("native_evidence_source_active"))
            if kind in {"task_complete", "turn_aborted"}:
                break
    records = _tool_records(numbered, private_tags=native.capture_config.capture_private_tags)
    _activity(job, path)
    return {"status": "available", "records": records, "native_sha256": native.native_input_digest}


class Review(NoteSource):
    def __init__(self, native: InspectedSource, project: str, project_root: str | Path | None):
        super().__init__(None, SimpleNamespace(client=native.client, project_name=project,
                                             project_root=project_root, session_id=native.session_id, metadata={}))
        self.native = native

    @cached_property
    def transcript(self):
        try:
            return _conversation(self.native)
        except (TypeError, KeyError, AttributeError, ValueError) as error:
            raise ReviewNeeded("无法核实会话发言及其角色。") from error

    @cached_property
    def bodies(self):
        return {(index, role, number): body for index, role, number, body in self.messages}

    @cached_property
    def tool_trace(self):
        try:
            return _tool_trace(self.native, self.job)
        except ReviewNeeded:
            raise
        except (OSError, TypeError, KeyError, AttributeError, ValueError) as error:
            raise ReviewNeeded(activity_hint(str(error)) or "无法核对原生工具记录。") from error

    def repository(self, locator, quote):
        path = Path(locator)
        root = self.job.project_root
        if (not root or path.anchor or ".." in path.parts or ":" in locator or "\x00" in locator
                or ownership_for(self.native.project_roots or [], Path(root)) != "project"):
            raise ReviewNeeded("文件须位于会话所属的项目内，并使用相对路径。")
        return super().repository(locator, quote)

    def find(self, query, where="conversation", offset=0):
        if not isinstance(query, str) or not query.strip() or type(offset) is not int or offset < 0:
            raise ValueError("请提供非空查询和有效起点。")
        if where == "conversation":
            rows = [{role: excerpt(body, query)} for _, role, _, body in self.matches(query)]
        elif where == "tools":
            rows = [show_pair(call, result, query) for call, result in self.pairs
                    if query in call["text"] or query in result["text"]]
        else:
            raise ValueError("请选择 conversation 或 tools。")
        matches = rows[offset:offset + 8]
        passage = "\n\n".join(str(value) for row in matches for key, value in row.items()
                              if key in {"user", "assistant", "call", "result"})
        return {"success": True, "matches": matches, "passage": passage,
                "more": offset + 8 if len(rows) > offset + 8 else None}

    def validate_packet(self, item, owner):
        """Locate a temporary anchor. Semantic support and recency are reviewed by the author."""
        text = prose(item.get("text"), "text")
        quote = item.get("quote", item["text"].strip())
        if not isinstance(quote, str):
            if "m" in item:
                raise ReviewNeeded("m 只与单段文字引文配合使用。")
            return self.validate(item, owner, packet=True)

        def clean(value):
            return re.sub(r"\s+", "", value).strip("。；，.*")

        key = clean(quote)
        number = item.get("m")
        if not key or ("m" in item and (type(number) is not int or number < 1)):
            raise ReviewNeeded("请提供原话和有效发言编号。")
        hits = {i: role for i, (_, role, _, body) in enumerate(self.messages, 1)
                if (key in clean(body) if number else quote in body)}
        if number not in hits:
            if len(hits) != 1:
                raise ReviewNeeded("原话缺失或有多处，请核对发言编号和原句。", matches=len(hits))
            number, = hits
        return self._attribution(text, hits[number])

    def _attribution(self, text, role):
        if not codex_origin_allows_user_statements(self.native.codex_session_origin):
            if re.search(r"用户(?:已|明确)?(?:要求|决定|偏好|确认|授权|同意|批准)|明确要求|\buser (?:approved|decided|requested)\b", text, re.I):
                raise ReviewNeeded("委派或未知来源不能证明用户决定。")
            if role == "user":
                return {"text": text, "source": {"kind": "task_instruction"}}
        if role == "assistant":
            if re.search(r"用户(?:已|明确)?(?:批准|同意|授权|确认)|\buser (?:approved|authorized)\b", text, re.I):
                raise ReviewNeeded("助手记述不能代替用户授权。")
            if not text.startswith("助手当时记述（未独立核实）"):
                text = "助手当时记述（未独立核实） " + text
            return {"text": text, "source": dict(kind="source_report", speaker=role, scope="account_only")}
        return {"text": text, "source": dict(kind="user_statement", speaker=role)}

    def validate(self, item, owner, *, packet=False):
        text = prose(item.get("text"), "text")
        quotes = item.get("quote", item["text"].strip())
        if owner != self.job.project_name and any(isinstance(q, dict) and "file" in q
                                                  for q in (quotes if isinstance(quotes, list) else [quotes])):
            raise ReviewNeeded("文件事实只能保存到核对过的项目。")
        point = self.bind(quotes, text)
        basis, refs = point["evidence_basis"], point["verification_refs"]
        review = point["review"]
        if any(ref["kind"] == "user_statement" for ref in refs) and not codex_origin_allows_user_statements(
                self.native.codex_session_origin):
            raise ReviewNeeded("不能把委派任务或来历不明的输入当成用户决定。")
        if review["operations"] or basis == "repository":
            try:
                checked = AgentKnowledgeReview(**review, support="supported",
                    use="explicit_undecided" if review["undecided_state"] else "reusable_knowledge",
                    reason="临时核对所选会话中的操作或项目文件，不保存引用。")
                bind_review_evidence(review=checked, statement=text, refs=[EvidenceRef(**ref) for ref in refs],
                    transcript=self.transcript if basis != "repository" else "", project_root=self.job.project_root,
                    native=self.tool_trace if review["operations"] else None, client=self.job.client)
            except ValueError as error:
                raise ReviewNeeded("请核对文件内容、工具调用类型、结果与正文中对应的表述。") from error
        if packet and basis in {"source_report", "user_statement"} and not review["operations"]:
            return self._attribution(text, "assistant" if basis == "source_report" else "user")
        _check_claim(self, text, refs, review)
        source = {"kind": basis}
        if basis == "source_report":
            source.update(speaker="assistant", scope="account_only")
            text = "助手当时记述（未独立核实） " + text
        elif basis == "user_statement":
            source.update(speaker="user")
        return {"text": text, "source": source}
