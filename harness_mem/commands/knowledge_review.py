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
from harness_mem.commands.claim_integrity import (
    _align_labels, check_default_scope, check_integrity, check_operation, check_results, correction_of, decision_context,
    reuse_check,
)
from harness_mem.commands import knowledge_points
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
_RESULT_BOUNDARY = re.compile(r"[。！？\n，,；;]|[.!?](?=\s|$)")
_CORRECTION = re.compile(r"^\s*(?:actually|correction|instead|change|replace)\b|更正|改成|改为|改用|取消|纠正", re.I)
_DISCOURSE = re.compile(
    r"我觉得|我认为|我希望|我想|你应该|我们|你们|这个|那个|这些|那些|"
    r"而是|不是|但是|还是|或者|然后|所以|因为|可以|应该|需要|请你|不要|以后|今后|一律|统一")
_EDIT_HOLD = re.compile(
    r"^(?:我觉得|我想|我希望)?(?:请)?(?:你)?(?:先)?(?:不要|别)(?:修改|改动|编辑|改)"
    r"(?:我的|我们的|这个|这套|这些)?([\u3400-\u9fffA-Za-z0-9._/-]{3,48}?)(?:吧|了)?[。！! ]*$")
_REVIEW_FIRST = re.compile(
    r"(?:审查|评审|核对|分析|审计|检查)[^！？\n]{0,110}?"
    r"(?:别急着|先别|暂时不要|先不要|暂不)(?:直接)?(?:动|改|修改|编辑)")
_ACCEPT = re.compile(
    r"(?:就|那就|确定|决定|可以[，, ]*|好[的啊]?[，, ]*)?(?:按|照|选|采用|采纳|同意|用|定)"
    r"(?:[定择取了用]|照)?(?:这|那|上面|你|刚才|前面|第|方案|建议|推荐|[A-D1-9])|"
    r"就这么(?:定|做)|就这样(?:定|做)|(?:按|用)你说的|\b(?:go with|adopt|choose|use the proposed)\b", re.I)
_UNCERTAIN = re.compile(
    r"[?？]|是否|要不要|不(?:要|能|用|一定|是|打算|确定|同意|采纳|按|选)|暂不|先不|先别|"
    r"试试|试用|尝试|考虑一下|再说|待定|未定|可不可以|吗[。！! ]*$|\b(?:try|maybe|not|don't|unsure)\b", re.I)
_SELECTOR = re.compile(r"(?:第\s*([一二三四五六七八九1-9])\s*[个版项种套条张步案]|"
                       r"(?:方案|选项|版本|选择?|就用|option)\s*([A-D1-9一二三四五六七八九])(?=[^A-Za-z0-9]|$))", re.I)
_OPTION = re.compile(r"(?:^|[\n。；;]|(?<=\s))\s*(?:[-*#]+\s*)?"
                     r"(?:(?:方案|选项|版本|option)\s*|第)?([一二三四五六七八九A-D1-9])"
                     r"(?:[个版项种套条张步案])?\s*[.．、:：)）](?!\d)", re.I)
_LIVE_RESULT = re.compile(r"(?:已|刚刚|成功)(?:经|完成|成功)?(?:部署|上线|发布|上传|提交|运行|通过|验证|完成|删除|清理)|"
                          r"\b(?:already deployed|has been|was deployed|tests passed)\b", re.I)


def _option(value):
    return value.upper().translate(str.maketrans("一二三四五六七八九", "123456789"))


def _adopted_scope(review, note, m, statement, text):
    """A proposal can resolve a reference, never supply the user's assent."""
    ref = note["adopt"]
    if (not isinstance(ref, dict) or set(ref) != {"m", "quote"} or type(ref["m"]) is not int
            or ref["m"] != m - 1 or m < 2 or review.messages[m - 2][1] != "assistant"
            or not isinstance(ref["quote"], str) or not ref["quote"].strip()):
        raise ReviewNeeded("请引用用户明确采纳前紧邻的助手方案，核对双方编号及原句。")
    proposal = review.messages[m - 2][3]
    excerpt = ref["quote"].strip()
    if proposal.count(excerpt) != 1 or len(excerpt) < 5 or len(excerpt) > 1600:
        raise ReviewNeeded("请在紧邻的助手回复中唯一定位被选中的方案原句。")
    start = proposal.index(excerpt)
    implicit = not _ACCEPT.search(statement)
    if implicit:
        from harness_mem.commands.knowledge_questions import assent_proposals
        spans = assent_proposals(review.user_voice[m], proposal)
        if not any(left <= start and start + len(excerpt) <= right for left, right in spans):
            raise ReviewNeeded("短答不能定位到紧邻回复的明确建议，或仍有多个备选项。", verdict="NOT_APPLICABLE")
    if _UNCERTAIN.search(statement) or _UNCERTAIN.search(review.user_voice[m]):
        raise ReviewNeeded("选择不明确，或仍在试用、询问、否定，不能据助手方案推断采纳。", verdict="NOT_APPLICABLE")
    selected = {_option(a or b) for a, b in _SELECTOR.findall(statement)}
    options = [] if implicit else list(_OPTION.finditer(proposal))
    if options:
        indexes = [i for i, option in enumerate(options) if option.start() <= start]
        if not indexes:
            raise ReviewNeeded("引文没有落在所选方案内。")
        i = indexes[-1]
        label = _option(options[i][1])
        end = options[i + 1].start() if i + 1 < len(options) else len(proposal)
        if (len(options) > 1 and not selected or selected and selected != {label}
                or start + len(excerpt) > end or sum(_option(o[1]) == label for o in options) != 1):
            raise ReviewNeeded("选项不唯一或引文与用户所选版本不一致。", verdict="CONTRADICTED")
        proposal = proposal[options[i].end():end]
        excerpt = ref["quote"].strip()[max(0, options[i].end() - start):].strip()
    elif selected:
        raise ReviewNeeded("找不到与版本对应的选项标识，请回查上下文。")
    if not excerpt or excerpt not in proposal:
        raise ReviewNeeded("引文未包含选项正文。")
    scope = decision_context(proposal, excerpt)
    if (_LIVE_RESULT.search(text + " " + note["title"] + " " + scope)
            or re.search(r"还是|或者|二选一|待选择|\bor\b", scope, re.I)):
        raise ReviewNeeded("方案采纳不能证明执行结果，或该段仍有多个备选项。", verdict="NOT_APPLICABLE")
    if len(_terms(scope) & _terms(text)) < 2:
        raise ReviewNeeded("没有保留所选方案可核对的具体内容。")
    # Drop only the pointer, not a limit, exception or version in the proposal.
    pointer = "" if implicit else _SELECTOR.sub("", statement)
    return re.sub(r"^(?:我(?:的)?)?(?:建议|推荐)", "", scope.strip(" *")) + "。" + pointer


def _terms(text):
    words = set(re.findall(r"[a-z][a-z0-9_-]{2,}", text.casefold()))
    words.difference_update({"the", "and", "are", "was", "for", "from", "with", "user", "that", "this",
                             "keep", "use", "after", "before", "only", "must"})
    for run in re.findall(r"[\u3400-\u9fff]{2,}", text):
        words.update(run[i:i + 2] for i in range(len(run) - 1))
    return words


def _sentence(body, quote, boundary=_BOUNDARY):
    start = body.index(quote)
    end = start + len(quote)
    before = boundary.split(body[:start])[-1]
    after = "" if boundary.search(quote[-1:]) else boundary.split(body[end:], 1)[0]
    return before + quote + after


def _check_claim(source, text, refs, review, *, title=None):
    claims = [item for item in review["evidence"] if item["target"] == "claim"]
    evidence = " ".join(" ".join(item["quote"].split()) for item in claims)
    if text not in evidence:
        # Near-verbatim substitutions can invert a decision even if almost
        # every token matches. Ask for review instead of accepting a changed value.
        def words(value):
            return re.findall(r"[a-zA-Z0-9_-]+|[\u3400-\u9fff]", value.casefold())
        original, rewritten = words(evidence), words(text)
        if 4 <= len(original) == len(rewritten) and sum(a != b for a, b in zip(original, rewritten)) == 1:
            raise ReviewNeeded("正文改动了原句中的单个取值，请核对最新决定。", verdict="CONTRADICTED")
        if not _terms(text).intersection(_terms(evidence)):
            raise ReviewNeeded("正文与所引原话没有可核对的共同内容。请补充依据或调整正文。")
    if text not in evidence or title is not None:
        attribution = r"用户(?:已)?(?:同意|批准|决定|授权|确认)|\buser (?:approved|authorized|decided)\b"
        if (not any(ref["kind"] == "user_statement" for ref in refs)
                and re.search(attribution, (title or "") + " " + text, re.I)):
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
        contexts.append(decision_context(body, quote) if title is not None and role == "user"
                        else _sentence(body, quote))
        if role == "user":
            user_claims.append((index, quote))
    context = " ".join(contexts)
    if title is not None:
        observed = []
        if review["operations"]:
            pairs = {call["call_id"]: (call, result) for call, result in source.pairs}
            for operation in review["operations"]:
                call, result = pairs[operation["call_id"]]
                check_operation(operation["phrase"], call, result)
                observed.append((operation["phrase"], call["text"],
                                 _sentence(result["text"], operation["result_quote"], _RESULT_BOUNDARY)))
        check_integrity(title, text, contexts, project=source.job.project_name)
        if observed:
            check_results(text, observed)
    elif any(bool(pattern.search(context)) != bool(pattern.search(text)) for pattern in _QUALIFIERS):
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
    def check_activity():
        try:
            _activity(job, path)
        except ValueError:
            # An open link may survive archiving both endpoints. A read still
            # needs fresh, independent archive and writer checks at each end.
            from harness_mem.adapters.archives import codex_archives
            if (native.record.get("source_kind") != "codex-archive"
                    or codex_archives(native.adapter).get(path) != native.session_id):
                raise

    check_activity()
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
    check_activity()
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
    def user_voice(self):
        return knowledge_points.user_voice(self)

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
        """Require a durable decision or corroborated fact, even on direct save."""
        self.decision_anchors = []
        text = prose(item.get("text"), "text")
        quote = item.get("quote", item["text"].strip())
        if "adopt" in item and ("m" not in item or "quote" not in item or not isinstance(quote, str)
                                or owner != self.job.project_name):
            raise ReviewNeeded("采纳上文时请明确给出本项目用户原话的 m 和 quote。")
        if self.native.review_finals:
            if not isinstance(quote, dict) or not quote.get("file"):
                raise ReviewNeeded("仅有助手终答，不能推断用户意图。请用项目文件独立核验，或不晋升。")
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
        if "adopt" in item and number not in hits:
            raise ReviewNeeded("采纳语句与所给用户发言编号不一致。")
        if number not in hits:
            if len(hits) != 1:
                raise ReviewNeeded("原话缺失或有多处，请核对发言编号和原句。", matches=len(hits))
            number, = hits
        if self.messages[number - 1][3].count(quote) > 1:
            raise ReviewNeeded("本段中有多处相同引文，请补充上下文。")
        return self._check_decision(item, text, [(number, quote)])

    def _check_decision(self, item, text, anchors):
        """Check the complete cited user messages and the final state, not just a short match."""
        if not codex_origin_allows_user_statements(self.native.codex_session_origin):
            raise ReviewNeeded("派工或未知来源不构成用户决定，请核实项目文件或工具结果。")
        if any(self.messages[n - 1][1] != "user" for n, _ in anchors):
            raise ReviewNeeded("助手报告不能单独晋升，请核对用户决定、项目文件或成对的工具记录。")
        bodies = [self.user_voice[n].strip() for n, _ in anchors]
        for body, (_, quote) in zip(bodies, anchors):
            if quote not in body and knowledge_points._clean(quote) not in knowledge_points._clean(body):
                raise ReviewNeeded("引文来自粘贴材料、转述或遮蔽内容，不能证明用户采纳。请核对本人新写的决定。",
                                   verdict="NOT_APPLICABLE")
        if any(body.startswith(("<system_notification>", "<task-notification>", "<teammate-message",
                               "This session is being continued from a previous conversation"))
               or "<system_notification>" in body for body in bodies):
            raise ReviewNeeded("宿主通知和接续摘要不能用作用户决定。")
        contexts = [decision_context(body, q) for body, (_, q) in zip(bodies, anchors)]
        if "adopt" in item:
            contexts = [_adopted_scope(self, item, anchors[0][0], contexts[0], text)]
        if re.fullmatch(r"(?:可以|继续|好[的]?|同意|是[的]?|确认|收到|行|ok|yes|thanks|go ahead)[.。！! ]*",
                        " ".join(contexts), re.I):
            raise ReviewNeeded("孤立确认或疑问不构成可独立使用的决定，请补充上下文或跳过。")
        check_default_scope(text, contexts)
        if len(anchors) == 1 and (hold := _EDIT_HOLD.fullmatch(contexts[0])):
            # A short follow-up may repeat an earlier review-only instruction
            # without repeating its time limit. Use the nearest mention of the
            # same object, never the draft's title or an assistant's summary.
            subject = hold[1]
            earlier = (value for m, value in reversed(self.user_voice.items())
                       if m < anchors[0][0] and subject in value)
            prior = next(earlier, "")
            if any(subject in _BOUNDARY.split(prior[:pause.start()])[-1][-32:] + pause.group()
                   for pause in _REVIEW_FIRST.finditer(prior)):
                raise ReviewNeeded("前文要求先审查同一对象并暂缓修改。若另有长期规则，请引用其适用依据。",
                                   verdict="NOT_APPLICABLE")
        check_integrity(item["title"], text, contexts, project=self.job.project_name)
        verbatim = any(text in " ".join(body.split()) for body in bodies)
        if not verbatim:
            if not (isinstance(item.get("why"), str) and item["why"].strip()):
                raise ReviewNeeded("概括用户决定时请用 why 说明将来在什么场景会用到它。")
            quotes = " ".join(q for _, q in anchors)
            if "adopt" in item:
                quotes += " " + item["adopt"]["quote"]
            if not _terms(_align_labels(text, quotes)).intersection(_terms(_align_labels(quotes, text))):
                raise ReviewNeeded("正文与引文没有可核实的共同内容。")
        if verbatim and not any(" ".join(q.split()) in text or text in " ".join(q.split())
                                for _, q in anchors):
            raise ReviewNeeded("正文和所引原话不是同一个决定。")
        self._check_recency(anchors, contexts)
        self.decision_anchors = list(anchors)
        previous = ""
        if len(anchors) == 1 and anchors[0][1] in bodies[0]:
            prefix = bodies[0].split(anchors[0][1], 1)[0]
            previous = next((s.strip() for s in reversed(_BOUNDARY.split(prefix)[:-1]) if s.strip()), "")
        return {"text": text, "source": dict(kind="user_statement", speaker="user"),
                "previous_sentence": previous, "reuse_check": reuse_check(item["title"], text, contexts)}

    def _check_recency(self, anchors, contexts):
        # A newer, unrelated quote must not shield an earlier, superseded decision.
        for (n, _), sentence in zip(anchors, contexts):
            # Shared conjunctions or requests alone do not identify what was changed.
            topics = _terms(_DISCOURSE.sub(" ", sentence))
            next_user = True
            for number, body in self.user_voice.items():
                if number <= n or not body.strip():
                    continue
                adjacent, next_user = next_user, False
                if body.strip() == sentence:
                    continue
                similar = (10 <= len(sentence) <= 2000 and .75 * len(sentence) <= len(body) <= 1.25 * len(sentence)
                           and sentence not in body and SequenceMatcher(None, sentence, body).ratio() >= .85)
                if similar or correction_of(body, topics, adjacent, sentence):
                    raise ReviewNeeded("后文可能已更正此决定，请核对并引用最终决定。",
                                       correction=number, verdict="CONTRADICTED")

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
        if packet and basis in {"source_report", "user_statement"}:
            anchors = []
            for evidence in review["evidence"]:
                if evidence["target"] == "claim":
                    ref = refs[evidence["ref"] - 1]
                    key = ref["exchange_index"], ref["role"], evidence["message_index"]
                    n = next(i for i, msg in enumerate(self.messages, 1) if msg[:3] == key)
                    anchors.append((n, evidence["quote"]))
            if not review["operations"]:
                return self._check_decision(item, text, anchors)
            if basis == "user_statement":
                self._check_decision(item, text, anchors)
            else:
                self._check_recency(anchors, [_sentence(self.messages[n - 1][3], q) for n, q in anchors])
        _check_claim(self, text, refs, review, title=item["title"] if packet else None)
        source = {"kind": basis}
        if basis == "source_report":
            source.update(speaker="assistant", scope="account_only")
            text = "助手当时记述（未独立核实） " + text
        elif basis == "user_statement":
            source.update(speaker="user")
        result = {"text": text, "source": source}
        if packet and basis == "repository":
            result["evidence_root"] = self.job.project_root
            result["file_dependencies"] = [{"path": ref["locator"], "sha256": ref["content_sha256"]}
                                           for ref in refs if ref["kind"] == "repository"]
        return result
