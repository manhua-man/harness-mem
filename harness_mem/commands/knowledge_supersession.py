"""Find explicit changes of an existing decision. A match never authorizes a write."""
from __future__ import annotations

from dataclasses import dataclass
import re

from harness_mem.commands.claim_integrity import _QUANTITY, _quantities, _symbols
from harness_mem.commands.manual_notes import _body
from harness_mem.read_knowledge import _term_counts


_WITHDRAW = re.compile(
    r"作废|废止|失效(?=了|$|[，。；、\s])|撤回|撤销(?![与和、]|按钮|功能)|废弃|"
    r"取消(?![与和、]|按钮|功能|误读)|停用(?!后|时)|不再(?:使用|采用|保留|有效)?|不用|放弃|停止使用|"
    r"\b(?:revoke[ds]?|withdrawn|deprecated|obsolete|stop using|no longer use|instead of)\b", re.I)
_SWITCH = re.compile(
    r"改为|改用|改由|改成(?!功)|更换为|换成|切换到|调整为|变更为|→|->|\b(?:switch to|changed? to)\b", re.I)
_REPLACE = re.compile(r"\breplace\s+(.+?)\s+with\s+", re.I)
_SETTING = re.compile(r"(?P<setting>[A-Z][A-Z0-9_-]+|\d+(?:\.\d+)?\s*(?:毫秒|秒|分钟|小时|天|周|个月|年)?)\s*(?:格式)?\s*$")
_SCOPED = re.compile(
    r"仍(?:然)?(?:用|使用|保留|采用)|继续(?:用|使用|保留|采用)|仅限|只针对|除外|除非|"
    r"不要(?:撤回|撤销|取消|改)|不(?:需要|必|能|会|要)?作废|"
    r"\b(?:still|except|unless|continue to|do not replace)\b", re.I)
# Strip generic wording before making bigrams, so two different subjects do not
# match on a phrase such as '统一使用' or on the boundary of a verb and a noun.
_GENERIC = re.compile(
    r"之前|原来|原先|以后|现在|今后|上次|先前|默认|统一|使用|采用|设置|保留|规定|规则|"
    r"要求|方案|选择|需要|只能|只收|所说|文件|格式|时长|期限|导出|导入|交付|发给|交给|生成|说的|如何|怎么|[的了将为]|"
    r"\b(?:a|an|and|as|at|by|for|from|in|is|of|on|or|the|to|with|use[ds]?|using|default|"
    r"now|old|previous|new|only|rule|export|import|format|files?)\b", re.I)


def _topics(text):
    text = _QUANTITY.sub(" ", text)
    text = _GENERIC.sub(" ", _WITHDRAW.sub(" ", _SWITCH.sub(" ", text)))
    return {w for w in _term_counts(text) if len(w) > 1 and not w.isnumeric()}


def _values(text):
    return {(s, "symbol") for s in _symbols(text)} | set(_quantities(text))


def _change_scope(text):
    """A change does not retire the settings mentioned elsewhere in a long report."""
    sentences = re.split(r"[。！？\n]|[.!?](?=\s|$)", text)
    relevant = []
    for i, sentence in enumerate(sentences):
        # Arrows inside a quoted navigation path are not old/new assignments.
        sentence = re.sub(r"「[^」\n]*(?:→|->)[^」\n]*」(?=中|里|下|菜单|入口)", " ", sentence)
        if not (_WITHDRAW.search(sentence) or _SWITCH.search(sentence) or _REPLACE.search(sentence)):
            continue
        relevant.append(sentence)
        # Keep an adjacent successor when a withdrawal and the replacement
        # were stated separately, including a selected fragment's predecessor.
        if (i + 1 < len(sentences) and _WITHDRAW.search(sentence)
                and re.match(r"\s*(?:现在|改[为用成]|今后|以后|接下来|从现在|新(?:版|的|规则)|"
                             r"now\b|instead\b|from now on\b)", sentences[i + 1], re.I)):
            relevant.append(sentences[i + 1])
    return "。".join(dict.fromkeys(relevant))


def _split(text):
    """Separate the retired value from its successor, even if both occur in one clause."""
    retired, active = [], []
    for clause in re.split(r"[。；，,;!?！？\n]|\.(?=\s|$)", text):
        if match := _REPLACE.search(clause):
            retired.append(match[1])
            active.append(clause[:match.start()] + " " + clause[match.end():])
            continue
        parts = _SWITCH.split(clause, 1)
        head = parts[0]
        if match := _WITHDRAW.search(head):
            left, right = head[:match.start()], head[match.end():]
            if not right.strip() or _values(left) and not _values(right):
                retired.append(left)
            else:
                active.append(left)
                retired.append(right)
        elif len(parts) == 2:
            # The left side often contains just the subject ('发票格式改用 PDF').
            # A value preceded by 从/由 is explicitly the former setting.
            before = re.split(r"从|由|\bfrom\b", head, 1, flags=re.I)
            if len(before) == 2:
                active.append(before[0])
                retired.append(before[1])
            elif (setting := _SETTING.search(head)) and _topics(head[:setting.start()]):
                active.append(head[:setting.start()])
                retired.append(setting["setting"])
            else:
                active.append(head)
        else:
            active.append(head)
        active.extend(parts[1:])
    return " ".join(retired), " ".join(active)


@dataclass(frozen=True)
class Revision:
    topics: set
    heading: set
    retired: set
    retired_words: set
    current: set

    def contradicts(self, other):
        if other.source_report or other.statement.startswith("助手当时记述（未独立核实）"):
            return False
        body = _body(other)
        if _SCOPED.search(body):
            return False
        _, active = _split(body)
        values = _values(active)
        # Two authored titles cannot by themselves establish that the speaker
        # was changing the same subject. Require support in at least one body.
        other_body = _topics(active)
        common = (self.topics & (_topics(other.title) | other_body)) | (self.heading & other_body)
        if self.retired:
            # A matching file format or duration alone is not a matching subject.
            return bool(common and self.retired & values)
        if self.retired_words:
            return bool(common and len(self.retired_words & other_body) >= 2)
        # When only a new value was named, demand a stronger shared subject
        # and a comparable old setting, not merely two different facts.
        return len(common) >= 2 and any(
            unit == old_unit and previous != current and (previous, unit) not in self.current
            for current, unit in self.current for previous, old_unit in values)


def revision(entry, previous=""):
    if entry.source_report or entry.statement.startswith("助手当时记述（未独立核实）"):
        return None
    if _SCOPED.search(_body(entry)):
        return None
    text = _change_scope(_body(entry))
    if previous and _WITHDRAW.search(previous):
        # Only an anaphoric withdrawal can qualify a stand-alone successor.
        # A preceding sentence about another subject must not change this one.
        previous_topics = _topics(previous) - _symbols(previous)
        if not previous_topics or previous_topics & _topics(_body(entry)):
            text = previous + "。" + (text or _body(entry))
    if not (_WITHDRAW.search(text) or _SWITCH.search(text) or _REPLACE.search(text)):
        return None
    if _SCOPED.search(text):
        return None
    retired, active = _split(text)
    values = _values(retired)
    current = _values(active) - values
    # The subject must be independent of the thing that was withdrawn.
    words = _topics(retired) - _symbols(retired)
    topics = _topics(active)
    heading = _topics(entry.title)
    if values:
        # A postposed withdrawal ('收据的 PDF 作废') can name the entire
        # subject on its left. The retired PDF is never itself the subject.
        excluded = _symbols(retired)
        if len(_symbols(active)) == 1:
            excluded |= _symbols(active)
        topics = (topics | words) - excluded
    else:
        excluded = words
        topics -= excluded
    heading -= excluded
    if not (topics or heading) or not (values or len(words) >= 2 or current):
        return None
    return Revision(topics, heading, values, words, current)
