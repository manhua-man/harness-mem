"""In-memory candidate view over the same typed messages used by admission."""

from __future__ import annotations

from collections import defaultdict
import re
from typing import NamedTuple

from harness_mem.capture_policy import redact_private_text
from harness_mem.commands.note_source import ReviewNeeded

_SECRET = re.compile(
    r"(?:sk-|ghp_|github_pat_|xox[baprs]-)[\w-]{13,}|(?<![\w.+-])[\w.+-]+@[\w.-]+\.[a-z]{2,}|"
    r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}|[a-z0-9+/_=-]{80,}", re.I | re.ASCII,
)
_SIGNAL = re.compile(
    r"修复|建议|失败|原因|根因|验收|已验证|只能|限制|取消|应该|结论|关键|必须|同意|决定|确认|采用|改为|需要|最终|"
    r"条件|例外|禁止|放弃|复现|方案|优先|避免|设计|取舍|对照|实测|通过|不再|解决|注意|不支持|"
    r"fixed|verified|instead|only|failed|cause|test|unless|except|must|decided|reverted|"
    r"^(?:use|keep|avoid|do not|always|never)\b", re.I,
)
_PRIORITY = re.compile(r"最终|纠正|已验证|根因|取消|放弃|实测|明确|不再|例外|禁止|改为|作废|unless|except|instead", re.I)
_CORRECTION = re.compile(
    r"更正|改为|改成|改用|撤回|取消|未确认|不一定|暂缓|不要|不再|作废|纠正|放弃|"
    r"\b(?:actually|instead|revert|cancel|correction|superseded|no longer)\b", re.I,
)
_PROGRESS = re.compile(
    r"(?:(?:我会|我先|接下来|我现在|我正在|我将|正在)(?:检查|核对|查看|整理|运行|读取|处理)"
    r"|(?:I will (?:check|review|read|run)|I'm checking|Progress)\b)[^。！？.!?\n]{0,90}[。！.!]?", re.I)
_CHUNK = 3500
_PREVIEW = 13000
_EXPANDED_PREVIEW = 26000
_FOLLOW_UP = (12000, 8)
_BATCH_FOLLOW_UP = (24000, 128)


def _clean(text):
    return _SECRET.sub("[已遮蔽]", redact_private_text(text)[0])


class _Layout(NamedTuple):
    view: dict
    bodies: list[str]
    eligible: list[int]
    gaps: list[tuple[int, int, int]]
    summary: dict


def _layout(review):
    # A Review belongs to one version-checked action. Never cache these strings
    # on the Distill instance, in a module-level cache, or on the progress row.
    if not hasattr(review, "_packet_layout"):
        review._packet_layout = _prepare(review.messages)
    return review._packet_layout


def _prepare(messages):
    """Select exact spans of the redacted messages. Never parse labels back out of model-facing text."""
    if not messages:
        raise ReviewNeeded("没有可核实角色的对话，保留原件并检查会话格式。")
    users = [i for i, (_, role, _, _) in enumerate(messages, 1) if role == "user"]
    last_user = users[-1] if users else None
    last_answer = None
    boundary = {1, len(messages)}
    if users:
        boundary.update((users[0], users[-1]))
    rows, corrections, seen = [], [], set()
    bodies = [_clean(msg[3]) for msg in messages]
    for i, text in enumerate(bodies, 1):
        user = messages[i - 1][1] == "user"
        correction = bool(_CORRECTION.search(text))
        if user and correction:
            corrections.append(i)
        if not user:
            last_answer = i
        if not text or (not user and text in seen):
            continue
        priority = user or not users or correction or bool(_PRIORITY.search(text))
        # Signals affect preview ranking, never whether an unlabelled answer
        # is reachable and accounted for. Only omit short progress updates.
        signal = bool(_SIGNAL.search(text))
        if not priority and not signal and _PROGRESS.fullmatch(text.strip()):
            continue
        seen.add(text)
        limit = 1600 if user else 620
        clipped = len(text) > limit
        if clipped:
            left, right = (850, 700) if user else ((310, 300) if priority else (610, 0))
            end = len(text) - right
            excerpt = text[:left] + " … " + text[end:]
        else:
            left = end = len(text)
            excerpt = text
        label = "U" if user else "A"
        line = f"[{i} {label}{'…' if clipped else ''}] {excerpt}"
        rank = (i in boundary, correction, user, priority, signal, i)
        rows.append((rank, i, line, len(text), left, end))

    kept, gaps = {}, []
    budget = _PREVIEW
    abbreviated = 0
    for _, i, line, size, left, end in sorted(rows, reverse=True):
        cost = len(line) + int(bool(kept))
        if cost <= budget:
            kept[i] = line
            budget -= cost
            abbreviated += int(left < end)
        else:
            left, end = 0, size
        if left < end:
            gaps.append((i, left, end))
    content = "\n".join(kept[i] for i in sorted(kept))
    view = dict(content=content, message_count=len(messages), omitted=len(messages) - len(kept),
                abbreviated=abbreviated)
    summary = dict(last_user=last_user, last_answer=last_answer, last_message=len(messages),
                   correction_count=len(corrections), recent_corrections=corrections[-8:],
                   assistant_only=last_user is None,
                   final_request_unanswered=last_user is not None and (last_answer or 0) < last_user)
    return _Layout(view, bodies, [row[1] for row in rows], sorted(gaps), summary)


def build(review, *, expanded=False):
    """Use a complete batch preview only if all effective messages and labels fit."""
    layout = _layout(review)
    if expanded:
        lines = []
        budget = _EXPANDED_PREVIEW
        for number in layout.eligible:
            role = "U" if review.messages[number - 1][1] == "user" else "A"
            label = f"[{number} {role}] "
            body = layout.bodies[number - 1]
            budget -= len(label) + len(body) + int(bool(lines))
            if budget < 0:
                break
            lines.append(label + body)
        else:
            return dict(layout.view, content="\n".join(lines), expanded=True, abbreviated=0,
                        omitted=len(layout.bodies) - len(lines))
    return dict(layout.view)


def credit(covered, result):
    """Merge only server-returned message intervals. The stored triples contain no excerpts."""
    spans = [list(span) for span in covered]
    messages = result.get("messages", result.get("context", [result]))
    for part in messages:
        if not isinstance(part, dict) or part.get("role") not in ("user", "assistant"):
            continue
        number, start, body = part.get("message"), part.get("offset"), part.get("passage")
        if type(number) is int and type(start) is int and isinstance(body, str) and body:
            spans.append([number, start, start + len(body)])
    merged = []
    for number, start, end in sorted(spans):
        if merged and merged[-1][0] == number and start <= merged[-1][2]:
            merged[-1][2] = max(merged[-1][2], end)
        else:
            merged.append([number, start, end])
    return merged


def _pending(review, covered):
    seen = defaultdict(list)
    for number, start, end in covered:
        seen[number].append((start, end))
    for number, start, end in _layout(review).gaps:
        for left, right in seen[number]:
            if left >= end:
                break
            if left > start:
                yield number, start, left
            start = max(start, right)
        if start < end:
            yield number, start, end


def audit(review, view, covered=()):
    """Expose final-turn references even when candidate selection omitted their text."""
    partial = bool(view["omitted"] or view["abbreviated"])
    gaps = list(_pending(review, covered)) if partial and not view.get("expanded") else []
    next_read = dict(query=str(gaps[0][0]), where="message", offset=gaps[0][1]) if gaps else None
    return dict(_layout(review).summary, coverage="partial" if partial else "full",
                pending_chars=sum(end - start for _, start, end in gaps),
                pending_messages=len({n for n, _, _ in gaps}), next_read=next_read)


def chunk(review, covered=(), *, packed=False):
    """Pack more short gaps for the batch worker without changing manual read limits."""
    messages = []
    budget, max_spans = _BATCH_FOLLOW_UP if packed else _FOLLOW_UP
    bodies = _layout(review).bodies
    for number, start, end in _pending(review, covered):
        role = review.messages[number - 1][1]
        stop = min(end, start + budget)
        messages.append(dict(message=number, role=role, offset=start, passage=bodies[number - 1][start:stop],
                             more=stop if stop < end else None))
        budget -= stop - start
        if not budget or len(messages) == max_spans:
            break
    return dict(success=True, messages=messages)


def read(review, query, offset):
    """Bound the returned excerpt, never the reachable part of a message."""
    if (not isinstance(query, str) or not re.fullmatch(r"[1-9][0-9]{0,8}", query)
            or type(offset) is not int or offset < 0 or int(query) > len(review.messages)):
        raise ValueError("请提供有效的发言编号和非负字符起点。")
    role = review.messages[int(query) - 1][1]
    body = _layout(review).bodies[int(query) - 1]
    if offset >= len(body):
        raise ValueError("起点超出发言范围。")
    end = offset + _CHUNK
    return dict(success=True, message=int(query), role=role, offset=offset, passage=body[offset:end],
                more=end if end < len(body) else None)


def window(review, start, end):
    """Read up to eight consecutive messages, with a continuation for each long one."""
    if type(start) is not int or type(end) is not int or not 1 <= start <= end <= len(review.messages):
        raise ValueError("请提供有效的起止发言编号。")
    stop = min(start + 7, end)
    messages = [read(review, str(i), 0) for i in range(start, stop + 1)]
    return dict(success=True, messages=messages, next_start=stop + 1 if stop < end else None)


def context(review, query, offset):
    """Show adjacent messages once, in order, without broadening the selected session."""
    hits = [i for i, (_, _, _, body) in enumerate(review.messages, 1) if query in body]
    numbers = {n for i in hits[offset:offset + 8] for n in (i - 1, i, i + 1)
               if 1 <= n <= len(review.messages)}
    return [read(review, str(n), 0) for n in sorted(numbers)]
