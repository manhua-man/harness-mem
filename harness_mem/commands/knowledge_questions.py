"""Locate questions in the selected transcript, independently of authored notes."""
from __future__ import annotations

import re

from harness_mem.adapters.source_metadata import codex_origin_allows_user_statements
from harness_mem.commands import knowledge_packet, knowledge_points

# The offsets address the redacted native text. These prompts have no authority
# to promote a suggestion, change a user's decision, or establish current facts.
_USER = (
    ("revision", r"撤回|改成|换成|取消|不再|不是.{0,40}而是|纠正|改用|撤销|\b(?:instead|revert|no longer)\b",
     "修正了哪个旧决定？旧值、适用范围和例外分别是什么？"),
    ("scope", r"不要|不能|不许|保留|例外|仅限|除了|除非|不动|不改|别动|\b(?:except|unless|only|do not)\b",
     "哪部分必须保留或排除？限制在本轮后还适用吗？"),
    ("acceptance", r"验收|实测|核对|跑通|才算|确认.{1,30}(?:能|仍|还是)|\b(?:acceptance|verify|validate)\b",
     "什么结果才算通过？这是长期验收标准、一次核对，还是已经验证的结果？"),
    ("adoption", r"(?:就|那就|可以|同意|确认|好)[，, ]*(?:按|照|用|选|这么|这样)|选第|第二[个版]|照这个|"
                 r"\b(?:go with|agreed|the (?:first|second|third) one)\b",
     "具体采纳了前文哪一个选项？有没有把其他建议也误算为决定？"),
    ("decision", r"沿用|确定|决定|选定|默认|需要|统一|必须|每次|指定|应该|\b(?:default|must|prefer|always)\b",
     "用户确定了什么？还需要哪些条件、版本、对象或数值才能独立回答？"),
)
_ASSISTANT = (
    ("diagnosis", r"根因|原因是|复现条件|排查发现|问题出在|修复方法|\b(?:root cause|caused by|workaround)\b",
     "根因在什么条件下可复现？哪条操作结果或当前文件能独立证明？"),
    ("implementation", r"(?:修复|补丁|改动|修改|新增|实现|回滚|迁移|已接入|已部署|已上线).{0,110}"
                       r"(?:路径|接口|函数|入口|配置|\.[a-z]{1,8}\b|通过|验证)|"
                       r"(?:\.[a-z]{1,8}\b|接口|函数|配置).{0,90}(?:修复|变更|改为|新增|改动)|"
                       r"\b(?:fixed|deployed|migrated|implemented)\b",
     "这项改动改变了什么行为？查当前项目文件或成对操作记录，区分计划、执行和验收。"),
    ("verification", r"尚未验证|未验收|还没验证|未覆盖|未上线|待确认|未实测|无法验证|\b(?:not verified|untested)\b",
     "缺少哪项证据？后文是否补齐？未核实的结果不能写成事实。"),
)
_PATTERNS = {role: [(kind, re.compile(pattern, re.I), question) for kind, pattern, question in rules]
             for role, rules in (("user", _USER), ("assistant", _ASSISTANT))}
_ASSENT = re.compile(r"(?:可以|好的?|同意|行|没问题|就这样|ok|yes|agreed)[。.!！]*", re.I)
_PROPOSAL = re.compile(
    r"我(?:的)?(?:建议|推荐|提议)|(?:所以|因此|第一版|起步|初期)我会(?:把|让|用|将|选|保留|采用)|"
    r"建议(?:是|按|采用|让|保留|将|把)|\b(?:I recommend|I propose|my recommendation is)\b", re.I)
_ALTERNATIVES = re.compile(
    r"(?:方案|选项|备选|选择|option)\s*[A-D一二三四五六七八九1-9]\s*[:：、.)）]|"
    r"(?:还是|或者|二选一|任选其一|选哪个|你想选|你更喜欢)|\b(?:either|which one|or should)\b", re.I)


def assent_proposals(user, previous):
    """A short reply can point only to an explicit proposal, never a general report."""
    if not _ASSENT.fullmatch(user.strip()):
        return []
    # An example inside quotation marks is not a second offer. Still reject
    # explicit option lists, even when their labels have been quoted.
    narrative = re.sub(r"“[^”\n]*”|「[^」\n]*」", "", previous)
    if (_ALTERNATIVES.search(narrative)
            or re.search(r"(?:方案|选项|备选|option)\s*[A-D一二三四五六七八九1-9]\s*[:：、.)）]", previous, re.I)):
        return []
    result = []
    for part in re.finditer(r"[^\n]+", previous):
        paragraph = part.group()
        if paragraph.lstrip().startswith((">", "|", "<", "http")) or not _PROPOSAL.search(paragraph):
            continue
        if len(paragraph.strip()) >= 10 and not re.search(r"[？?]", paragraph):
            result.append(part.span())
    return result


def questions(review, offset=0, *, limit=12):
    """Surface independent questions, with a bounded view and full continuation."""
    if type(offset) is not int or offset < 0:
        raise ValueError("问题起点需要非负整数。")
    layout = knowledge_packet._layout(review)
    primary = codex_origin_allows_user_statements(review.native.codex_session_origin)
    rows, seen = [], set()
    last_answer = None
    for m in layout.eligible:
        role = review.messages[m - 1][1]
        if role == "user" and not primary:
            continue
        body = review.user_voice[m] if role == "user" else layout.bodies[m - 1]
        if role == "user" and last_answer == m - 1:
            for start, end in assent_proposals(body, layout.bodies[m - 2]):
                rows.append(dict(message=m, role=role, start=0, end=len(body), kind="adoption",
                                 context_message=last_answer, context_start=start, context_end=end,
                                 question="短答对应上文哪项明确建议？查是否有歧义、其他选项或后续撤回。"))
        for span in knowledge_points._SEGMENT.finditer(body):
            value = span.group().strip()
            if len(value) < 4 or value.startswith(("<", "http://", "https://")):
                continue
            for kind, pattern, prompt in _PATTERNS[role]:
                if not pattern.search(value):
                    continue
                key = kind, value, last_answer if kind == "adoption" else None
                if key in seen:
                    continue
                seen.add(key)
                item = dict(message=m, role=role, start=span.start(), end=span.end(), kind=kind, question=prompt)
                if kind == "adoption" and last_answer is not None:
                    item["context_message"] = last_answer
                rows.append(item)
        if role == "assistant":
            last_answer = m
    # Prefer human decisions and corrections, while keeping technical leads visible.
    rows.sort(key=lambda r: (r["kind"] not in {"revision", "adoption", "diagnosis"}, r["message"], r["start"]))
    stop = offset + limit
    return dict(success=True, items=rows[offset:stop], total=len(rows), more=stop if stop < len(rows) else None)
