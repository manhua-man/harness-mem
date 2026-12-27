"""Map an Agent's words to verified passages in a single frozen conversation."""
from __future__ import annotations

from functools import cached_property
from hashlib import sha256

from harness_mem.adapters.native_tool_evidence import native_tool_evidence, paired_tool_records
from harness_mem.adapters.projection_repair import load_source_observation_projection
from harness_mem.commands.evidence_admission import resolve_repository_evidence_path
from harness_mem.commands.manual_condition_review import codex_user_span
from harness_mem.mcp.distill_projection import _parse_exchanges, render_distill_exchange_windows


def activity_hint(code):
    if code == "native_evidence_liveness_unknown":
        return ("无法确认原会话是否已结束。请检查 Codex 的 state_5.sqlite 是否可读、"
                "会话目录是否对应同一个宿主，以及活动锁是否可检查。确认后用原批次重试。")
    if code == "native_evidence_source_active":
        return "原会话仍有活动任务或写入。请等它结束后用原批次重试。"
    return None


class ReviewNeeded(ValueError):
    def __init__(self, message, **details):
        super().__init__(message)
        self.issue = {"reason": message, **details}


def line(value, field):
    if not isinstance(value, str) or not value.strip() or "\n" in value.strip() or "\r" in value.strip():
        raise ReviewNeeded(f"{field} 需要一段非空的单行文字。")
    return value.strip()


def prose(value, field):
    """Match the canonical statement before binding offsets. Never normalize quotes."""
    return " ".join(line(value, field).split())


def excerpt(text, quote):
    offset = text.index(quote)
    return text[max(0, offset - 90):offset + len(quote) + 90]


def unique(text, quote):
    start = text.find(quote)
    return start >= 0 and text.find(quote, start + 1) == -1


def tool_choice(call):
    key = f"{call['native_sha256']}:{call['native_line']}:{call['call_id']}"
    return sha256(key.encode()).hexdigest()[:16]


def show_pair(call, result, query):
    return {"choice": tool_choice(call), "time": call.get("timestamp"),
            **{key: call[key] for key in ("native_item_type", "status", "exit_code") if key in call},
            "call": excerpt(call["text"], query) if query in call["text"] else call["text"][:300],
            "result": excerpt(result["text"], query) if query in result["text"] else result["text"][:300]}


class NoteSource:
    def __init__(self, backend, job):
        self.backend = backend
        self.job = job

    @cached_property
    def transcript(self):
        observation = load_source_observation_projection(
            self.backend, source_id=self.job.source_id, source_revision=self.job.source_revision,
        )
        if observation is None or not observation.raw_content:
            raise ReviewNeeded("无法重开冻结的原文。")
        return observation.raw_content

    @cached_property
    def messages(self):
        exchanges = _parse_exchanges(self.transcript)[1]
        messages = []
        for index, exchange in enumerate(exchanges, 1):
            for role in ("user", "assistant"):
                for number, message in enumerate(exchange[role], 1):
                    if role == "user" and self.job.client in {"codex", "codex-archive"}:
                        start, end = codex_user_span(message)
                        message = message[start:end].strip()
                    if message:
                        messages.append((index, role, number, message))
        return messages

    @cached_property
    def digests(self):
        indexes = {index for index, *_ in self.messages}
        return {window["exchange_index"]: window["content_sha256"]
                for window in render_distill_exchange_windows(self.transcript, indexes)}

    def matches(self, quote, role=None):
        return [(index, author, number, message)
                for index, author, number, message in self.messages
                if (not role or author == role) and quote in message]

    def locate(self, quote, role=None, near=None):
        matches = self.matches(quote, role)
        if near:
            matches = [row for row in matches if near in row[-1]]
        if len(matches) != 1 or not unique(matches[0][-1], quote):
            raise ReviewNeeded("找不到原话。" if not matches else "原话有多处，请补长引文或限定说话人和附近原文。",
                               quote=quote, matches=len(matches),
                               contexts=[{r: excerpt(text, quote)} for _, r, _, text in matches[:4]])
        index, author, number, _ = matches[0]
        return ({"kind": "user_statement" if author == "user" else "source_report",
                 "exchange_index": index, "role": author, "content_sha256": self.digests[index]}, number)

    def repository(self, locator, quote):
        path, _ = resolve_repository_evidence_path(locator, self.job.project_root)
        if path is None:
            raise ReviewNeeded("文件不在可核验的项目范围内。", file=locator)
        try:
            raw = path.read_bytes()
            if not unique(raw.decode("utf-8"), quote):
                raise ReviewNeeded("文件中没有唯一匹配的原话。", file=locator, quote=quote)
        except (OSError, UnicodeError) as exc:
            raise ReviewNeeded("无法读取证据文件。", file=locator) from exc
        return {"kind": "repository", "locator": locator, "content_sha256": sha256(raw).hexdigest()}

    @cached_property
    def pairs(self):
        trace = self.tool_trace
        if trace.get("status") != "available":
            codes = trace.get("reason_codes") or []
            hint = next((value for code in codes if (value := activity_hint(code))), None)
            raise ReviewNeeded(hint or "无法重开原始工具记录。", reasons=codes)
        return [({**call, "native_sha256": trace["native_sha256"]}, result)
                for call, result in paired_tool_records(trace["records"]).values()]

    @cached_property
    def tool_trace(self):
        return native_tool_evidence(self.backend, self.job, include_records=True)

    def operation(self, item, statement, ref):
        value = item["result"]
        command = item.get("call")
        if not isinstance(value, str) or not value.strip() or (
                command is not None and (not isinstance(command, str) or not command.strip())):
            raise ReviewNeeded("请给出工具返回的原话和可选的调用片段。")
        matches = [(call, result) for call, result in self.pairs if value in result["text"]
                   and ("choice" not in item or item["choice"] == tool_choice(call))
                   and (not command or command in call["text"])]
        if len(matches) != 1 or not unique(matches[0][1]["text"], value):
            raise ReviewNeeded("无法唯一定位调用和返回，请补充调用片段或更长的结果原文。", result=value,
                               matches=len(matches), calls=[show_pair(*pair, value) for pair in matches[:3]])
        call, result = matches[0]
        command = command or call["text"][:2000]
        if not unique(call["text"], command):
            raise ReviewNeeded("请给出能唯一定位的调用片段。", result=value)
        return {"ref": ref, "phrase": prose(item.get("for", statement), "for"),
                "observed_as": item.get("as", "inspection"), "call_id": call["call_id"],
                "call_line": call["native_line"], "result_line": result["native_line"],
                "call_quote": command, "result_quote": value}

    def bind(self, quotes, text):
        refs, evidence, operations, conditions = [], [], [], []
        state = None
        for raw in quotes if isinstance(quotes, list) else [quotes]:
            item = {"quote": raw} if isinstance(raw, str) else raw
            if not isinstance(item, dict):
                raise ReviewNeeded("需要一段可在原文定位的引文。")
            if "result" in item and not set(item) - {"result", "call", "for", "as", "choice"}:
                operations.append(item)
                continue
            keys = set(item) & {"quote", "user", "assistant"}
            if len(keys) != 1 or set(item) - keys - {"near", "for", "open", "file"}:
                raise ReviewNeeded("引文请使用原话，或用 user、assistant、quote 其中之一限定来源。")
            key = keys.pop()
            quote = item[key]
            if not isinstance(quote, str) or not quote.strip():
                raise ReviewNeeded("引文不能为空。")
            if "file" in item:
                if key != "quote" or "near" in item:
                    raise ReviewNeeded("文件证据请使用 file 和 quote。")
                ref = self.repository(line(item["file"], "file"), quote)
                number = None
            else:
                near = line(item["near"], "near") if "near" in item else None
                ref, number = self.locate(quote, None if key == "quote" else key, near)
            if ref not in refs:
                refs.append(ref)
            citation = {"ref": refs.index(ref) + 1, "quote": quote, "message_index": number}
            evidence.append({**citation, "target": "claim"})
            if "for" in item:
                phrase = prose(item["for"], "for")
                if phrase not in text:
                    raise ReviewNeeded("需要保留的条件须出现在正文中。", condition=phrase)
                conditions.append(phrase)
                evidence.append({**citation, "target": "condition", "condition": phrase})
            if "open" in item:
                phrase = prose(item["open"], "open")
                if phrase not in text or state and state != phrase:
                    raise ReviewNeeded("请在正文中写明同一个未决状态。")
                state = phrase
                evidence.append({**citation, "target": "undecided_state"})
        if not refs:
            raise ReviewNeeded("请提供支持正文的会话原话或项目文件原文。")
        kinds = {ref["kind"] for ref in refs}
        if "repository" in kinds and len(kinds) != 1:
            raise ReviewNeeded("请将当前文件事实和历史陈述分开保存。")
        basis = "source_report" if "source_report" in kinds else refs[0]["kind"]
        anchor = next(i for i, ref in enumerate(refs, 1) if ref["kind"] == basis)
        return {"verification_refs": refs, "evidence_basis": basis,
                "verification_outcome": "verified",
                "review": {"evidence": evidence, "conditions": list(dict.fromkeys(conditions)),
                           "undecided_state": state,
                           "operations": [self.operation(item, text, anchor) for item in operations]}}
