"""Check explicit user decisions independently of the notes an author chose to submit."""
from __future__ import annotations

import re

from harness_mem.adapters.source_metadata import codex_origin_allows_user_statements
from harness_mem.commands.knowledge_packet import _layout
from harness_mem.commands.knowledge_progress import digest
from harness_mem.commands.note_source import ReviewNeeded

# These are review prompts, never proof that an instruction is current or reusable.
_INTENT = re.compile(
    r"以后|今后|往后|从现在起|默认|必须|一律|不得|禁止|始终|统一(?:用|使|采|按|放|保存)|"
    r"每次.{0,20}(?:都要|都需|必须)|(?:确定|决定|确认)(?:要|用|采|选|按)|"
    r"\b(?:always|never|must|by default|default (?:to|is|format)|from now on|going forward)\b", re.I)
_SEGMENT = re.compile(r"[^。\n；;！？!?]+(?:[。；;！？!?]|(?=\n)|$)")
_SPLIT = re.compile(r"(?<=[，,])(?=\s*(?:另[外有]?|同时|并且|以及|还要|以后|今后|必须|禁止|不得))|(?<=\.)\s+")
POINT_REASONS = ("duplicate", "transient", "out_of_scope", "superseded", "unverified", "not_applicable")


# A prompt calls attention to a passage. Only the validated evidence can support a decision.
_CUES = (
    ("纠正", re.compile(r"不对|说错|搞错|不是.{0,35}(?:而是|意思|是要)|也不是|撤销|撤回|改成|换成|"
                      r"我(?:的)?意[思图]|更正|纠正|\b(?:actually|instead|correction)\b", re.I)),
    ("限制", re.compile(r"不(?:打算|想用|用|要|允许|能|准)|别(?:再|动|用|把|改|做)|只(?:保留|允许|能|做|用)|"
                      r"除非|仅限|每(?:次|当|个).{0,30}(?:都|要|需|扣)|\b(?:do not|don't|only|except|unless)\b", re.I)),
    ("选择", re.compile(r"就(?:按|用|选|这样|这么|照)|(?:可以|好的?)[，, ]+(?:那就|按|就|把)|"
                      r"沿用|选定|还是.{1,32}(?:好|合适)|(?:我|我们)(?:希望|想要|更喜欢|倾向|想看)|"
                      r"\b(?:prefer|go with|stick with|keep|choose)\b", re.I)),
    ("要求", re.compile(r"应该|需要|(?:我|我们|都|还|另外|直接)要|(?:把|将).{1,70}(?:给|放|加|接|落|写|留|"
                      r"做|建|移|存|设|去|撤|打包|整合|调整|同步|替换|改|补|交|归|跑|导|删|拆)|"
                      r"(?:新建|创建|建一|单独做|另做|单独写|落到|放到|补齐|确认并|按.{1,20}(?:走|做|算))|"
                      r"\b(?:should|need to|please (?:add|use|save|create|replace|preserve))\b", re.I)),
    ("验收", re.compile(r"验收|验证|真实跑通|跑通.{1,24}(?:流程|链路)|实测|(?:才算|才可以|前先)|"
                      r"\b(?:acceptance|verify|validate)\b", re.I)),
)
_QUESTION = re.compile(r"[?？]$|(?:吗|么|行不行|要不要|怎么做)[。！!]*$|^(?:能不能|是否|可不可以|要不要|是不是)")


def hints(review):
    """Point to potentially valuable user turns without copying or storing their text."""
    if not codex_origin_allows_user_statements(review.native.codex_session_origin):
        return []
    result = []
    for m, body in review.user_voice.items():
        if body.lstrip().startswith(("<", "This session is being continued from a previous conversation")):
            continue
        signals = {}
        for match in _SEGMENT.finditer(body):
            line = match.group().strip()
            if len(line) < 5 or _QUESTION.search(line) or line.startswith(("http://", "https://")):
                continue
            for kind, pattern in _CUES:
                if kind not in signals and (cue := pattern.search(line)):
                    signals[kind] = match.start() + match.group().index(line) + cue.start()
        if signals:
            result.append(dict(message=m, cues=signals))
    return result


def user_voice(review):
    """Keep quotations readable without attributing them to the person quoting them."""
    previous, authored = set(), {}
    for m, body in enumerate(_layout(review).bodies, 1):
        assistant = review.messages[m - 1][1] == "assistant"
        spans, matches = [], []
        pasted = body.lstrip().startswith("# Files pasted by the user:")
        if pasted:
            marker = re.search(r"(?m)^## My request:[ \t]*", body)
            spans.append((0, marker.end() if marker else len(body)))
        for sentence in _SEGMENT.finditer(body):
            key = _clean(sentence.group().lstrip(" \t-*#>"))
            if len(key) < 8:
                continue
            if assistant:
                previous.add(key)
            elif key in previous:
                matches.append((key, sentence.span()))
        if assistant:
            continue
        spans.extend(match.span() for match in re.finditer(r"(?m)^[ \t]*>.*$", body))
        if pasted or len({key for key, _ in matches}) >= 2:
            spans.extend(span for _, span in matches)
        if spans:
            # Preserve the offsets in the redacted read() and chunk() results.
            chars = list(body)
            for start, end in spans:
                chars[start:end] = "\n" * (end - start)
            body = "".join(chars)
        authored[m] = body
    return authored


def points(review, job):
    if not codex_origin_allows_user_statements(review.native.codex_session_origin):
        return []
    result = []
    for m, body in review.user_voice.items():
        for segment in _SEGMENT.finditer(body):
            start = segment.start()
            for part in _SPLIT.split(segment.group()):
                end = body.find(part, start) + len(part)
                statement = part.strip()
                if (_INTENT.search(statement) and not statement.endswith(("?", "？"))
                        and not statement.startswith(("<system_notification>", "<task-notification>"))):
                    result.append(dict(id=digest([job, m, start, end])[:20], message=m, start=start, end=end))
                start = end
    return result


def _clean(value):
    return re.sub(r"[\s，。！？,.;；!?*]", "", value).casefold()


def linked(review, points, body):
    """Match the validated anchor, not a caller-supplied message number or label."""
    result = set()
    for number, quote in review.decision_anchors:
        anchor = _clean(quote)
        if not anchor:
            continue
        original = _layout(review).bodies[number - 1]
        hits = []
        for point in points:
            if point["message"] != number:
                continue
            fragment = _clean(original[point["start"]:point["end"]])
            if fragment and (anchor in fragment or fragment in anchor):
                hits.append((point["id"], fragment))
        for key, fragment in hits:
            # A quote spanning two decisions cannot account for both by itself.
            if len(hits) == 1 or fragment in _clean(body):
                result.add(key)
    return sorted(result)


def reconcile(page, proof, submitted, prior, *, dispositions=None, skip_reason=None):
    """Account for the source independently and catch dropped, previously approved drafts."""
    choices = {} if dispositions is None else dispositions
    if not isinstance(choices, dict) or any(v not in POINT_REASONS for v in choices.values()):
        raise ReviewNeeded("请为每个未采用的核对项填写有效的原因代码。")
    links = proof.get("point_links", {})
    covered = {key for candidate in submitted for key in links.get(candidate, [])}
    records = {k: v for k, v in prior.get("points", {}).items() if v != "unverified"}
    records.update(dict.fromkeys(covered, "covered"))
    remaining = {p["id"]: p for p in page["review_points"] if p["id"] not in records}
    for candidate, status in proof.get("decisions", {}).items():
        if status == "ANSWERED" and candidate not in submitted and not links.get(candidate):
            remaining[candidate] = dict(id=candidate, kind="approved_candidate")
    if choices.keys() - remaining.keys():
        raise ReviewNeeded("核对项已经处理或不属于当前会话，请核对未处理清单。")
    for key in list(remaining):
        reason = choices.get(key) or ("unverified" if skip_reason == "unverified" else None)
        if reason:
            records[key] = reason
            del remaining[key]
    return records, list(remaining.values())
