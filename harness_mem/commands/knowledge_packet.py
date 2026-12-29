"""In-memory candidate view over the same typed messages used by admission."""

from __future__ import annotations

import re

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
_PROGRESS = re.compile(r"我会|我先|接下来|我现在|我正在|我将|正在")
_CHUNK = 3500


def _clean(text):
    return _SECRET.sub("[已遮蔽]", redact_private_text(text)[0])


def _assistant(text, final):
    if not final and len(text) < 150 and _PROGRESS.match(text) and not _PRIORITY.search(text):
        return ""
    lines = [s.strip() for s in re.split(r"[\n。！？]", text)
             if len(s.strip()) > 5 and not s.strip().startswith(("![", "<"))]
    if not lines:
        return ""
    chosen = [line for line in lines if _SIGNAL.search(line)]
    if final:
        chosen = [lines[0], *chosen, lines[-1]]
    parts = list(dict.fromkeys(line[:270] for line in chosen))
    return "。".join(parts if len(parts) <= 4 else [*parts[:3], parts[-1]])[:620]


def build(review):
    """Keep native order and stable one-based IDs, including gaps for omitted messages."""
    messages = review.messages
    if not messages:
        raise ReviewNeeded("没有可核实角色的对话，保留原件并检查会话格式。")
    users, candidates, seen = [], [], set()
    for i, (_, role, _, raw) in enumerate(messages, 1):
        text = _clean(raw).strip()
        if not text or (role == "assistant" and text in seen):
            continue
        seen.add(text)
        if role == "user":
            excerpt = text if len(text) <= 1600 else text[:850] + " … " + text[-700:]
            users.append((i, "U", excerpt, excerpt != text))
        elif role == "assistant":
            final = i == len(messages) or messages[i][1] == "user"
            excerpt = _assistant(text, final)
            if excerpt:
                candidates.append((i, "A", excerpt, excerpt != text))
    budget = max(3600, 13000 - sum(len(row[2]) for row in users))
    if sum(len(row[2]) for row in candidates) > budget:
        candidates.sort(key=lambda row: ("用户" in row[2], row[0] == len(messages),
                                         bool(_PRIORITY.search(row[2])), len(row[2]), row[0]), reverse=True)
    kept = list(users)
    for row in candidates:
        if len(row[2]) <= budget:
            kept.append(row)
            budget -= len(row[2])
    if not kept:
        kept = [(len(messages), "A", _clean(messages[-1][3])[:620], True)]
    content = "\n".join(f"[{i} {role}{'…' if partial else ''}] {body}"
                        for i, role, body, partial in sorted(kept))
    return dict(content=content, message_count=len(messages), omitted=len(messages) - len(kept),
                abbreviated=sum(row[3] for row in kept))


def read(review, query, offset):
    """Bound the returned excerpt, never the reachable part of a message."""
    if (not isinstance(query, str) or not re.fullmatch(r"[1-9][0-9]{0,8}", query)
            or type(offset) is not int or offset < 0 or int(query) > len(review.messages)):
        raise ValueError("请提供有效的发言编号和非负字符起点。")
    _, role, _, body = review.messages[int(query) - 1]
    body = _clean(body)
    if offset >= len(body):
        raise ValueError("起点超出发言范围。")
    end = offset + _CHUNK
    return dict(success=True, message=int(query), role=role, passage=body[offset:end],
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
