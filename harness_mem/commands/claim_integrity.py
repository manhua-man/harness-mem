"""Conservative checks on the cited sentences, never an inference of user approval."""
from __future__ import annotations

from collections import Counter
from decimal import Decimal
from difflib import SequenceMatcher
import re

from harness_mem.commands.note_source import ReviewNeeded


_QUANTITY = re.compile(
    r"(?P<number>\d+(?:\.\d+)*%?|[零〇一二两三四五六七八九十百千万]{1,16}(?=\s*(?:毫秒|秒|分钟|小时|天|周|个月|年)))\s*(?P<unit>"
    r"毫秒|秒钟?|分钟?|小时|天|日|周|星期|个月|月|年|字节|千字节|兆字节|条|份|次|个|页|像素|米|千米|厘米|毫米|元|美元|"
    r"(?:milliseconds?|seconds?|minutes?|hours?|days?|weeks?|months?|years?|bytes?|"
    r"[kmgt]?i?b|ms|secs?|mins?|hrs?|px|fps|s|h|d)(?![a-z]))?", re.I)
_UNITS = {
    alias: forms[0] for forms in (
        ("ms", "毫秒", "millisecond", "milliseconds"), ("s", "秒", "秒钟", "sec", "secs", "second", "seconds"),
        ("min", "分", "分钟", "mins", "minute", "minutes"), ("h", "小时", "hr", "hrs", "hour", "hours"),
        ("d", "天", "日", "day", "days"), ("周", "星期", "week", "weeks"),
        ("月", "个月", "month", "months"), ("年", "year", "years"),
        ("b", "字节", "byte", "bytes"), ("px", "像素"),
    ) for alias in forms
}
_TOKEN = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]*")
_NEGATIVE = re.compile(
    r"\b(?:not|never|cannot|don't|no|mustn't|disable[ds]?|forbid(?:den)?|prohibit(?:ed)?)\b|"
    r"不(?:再|得|能|可|要|准|许|允许|支持|启用|用|需要|执行|保留|开启|使用|打算|计划|想用|变|修改|改动)|禁止|请勿|别再|"
    r"未(?:获|启用|开启|通过|成功|部署|执行|完成)|尚未|暂不|没有|无需|禁用|停用|取消|拒绝",
    re.I)
_UPPER = re.compile(r"\b(?:at most|up to|maximum|no more than)\b|最多|至多|不[得能]?超过|上限|<=|≤", re.I)
_LOWER = re.compile(r"\b(?:at least|minimum|no less than)\b|至少|不[得能]?[低少]于|下限|>=|≥", re.I)
_CONDITIONAL = re.compile(
    r"\b(?:if|only|until|provided that)\b|只有|仅|如果|才可|否则|只允许|只要|方可|"
    r"(?:^|[，,。；;])\s*(?:若|假如|当.{1,40}时|等.{1,40}后|未经)|"
    r"(?:通过|完成|结束|批准|确认|审核)[前后]|前必须|之后才能|只在|只限|前提是|条件是", re.I)
_EXCEPTION = re.compile(r"\b(?:except|unless|excluding)\b|例外|除外|除非|除了|不适用", re.I)
_TENTATIVE = re.compile(
    r"\b(?:pending|undecided|unconfirmed|unapproved|proposed|tentative|suggested)\b|"
    r"不一定|(?:只是|仅作|仅为|仅是|暂作|仍是)候选|先不定|还没(?:有)?定|未决定|未定稿|"
    r"是否(?:采纳|采用|执行|接受).{0,8}再(?:说|定|议|决定)|不代表采用|尚未确认|未批准|待定|待确认|建议采用|提议使用", re.I)
_ONE_OFF = re.compile(
    r"仅(?:限|供)?(?:这|本)(?:次|轮|场)|只限本次|这次先|本次临时|这轮结束|"
    r"(?:今天|这次|本次|这轮|本轮).{0,35}(?:临时|调试用|用完即删)|"
    r"(?:临时|调试用).{0,45}(?:结束后恢复|用完就删|跑完就关|用完即弃)|"
    r"\b(?:just this once|for this (?:run|test|session) only|one[- ]off (?:run|test))\b", re.I)
_INCIDENTAL = re.compile(
    r"(?:你好[啊呀]?|您好|谢谢[你啦]?|多谢|辛苦了|hello(?: there)?|hi|hey|thank you|thanks)|"
    r"(?:(?:今天|本轮|这轮|本次|这次|刚才)的?)?(?:回归)?(?:测试|用例|验收|构建|编译)"
    r"(?:全部|都|已经|已)?(?:\d+[项个条]?)?(?:通过|成功|失败|完成)了?(?:[，,]\d+[项个条]?(?:通过|失败))?|"
    r"(?:all )?(?:the )?(?:tests?|checks?|build) (?:passed|failed|succeeded)(?: today)?", re.I)
_CORRECTION = re.compile(
    r"更正|纠正|撤回|撤销|作废|改成|改为|改用|取消|不再|先别|暂缓|放弃|不用|停用|取代|替代|"
    r"\b(?:actually|instead|cancel|revert|ignore the previous|no longer|replace|stop using)\b", re.I)
_WITHDRAWAL = re.compile(
    r"(?:(?:刚才|上面|之前|原来)的?)?(?:(?:这|那|上|前)(?:一?[条项个次]|面)(?:决定|方案|要求|规则)?)?"
    r"(?:先|暂时)?(?:作废|撤回|撤销|取消|不做了?|别做了?|停用|暂缓|放弃)(?:它|吧|了)?"
    r"|(?:cancel|revert|withdraw|forget) (?:it|that|this|the previous (?:one|decision))", re.I)
_NEW_RULE = re.compile(r"一律|统一|今后|以后|只用|只要|默认|\b(?:from now on|always|only|default)\b", re.I)
_SUCCESS = re.compile(r"\b(?:pass(?:ed|es)?|succeed(?:ed|s)?|successful|success|ok)\b|成功|通过", re.I)
_FAILURE = re.compile(r"\b(?:fails?|failed|failure|unsuccessful)\b|失败", re.I)
_RATIO = re.compile(r"""\b\w*(?:ratio|fraction)\b["']?\s*[:=]\s*(0\.\d+)""", re.I)
_HARD_STOP = re.compile(r"[。！？\n；;]|[.!?](?=\s|$)")
_CLAUSE = re.compile(r"[，；;]|,(?!\d)")
_FILE_PREFIX = re.compile(r"(?:[^\s<>]+(?:[ \t]*\(\d+\))?\.[a-zA-Z]{2,8}[ \t]+)+")
_PRECONDITION = re.compile(
    r"^(?:如果|若|假如|当|除非|除了|只要|只在|只限|只允许|仅在|仅限|只有|未经|一旦|在.{1,40}(?:下|时)|"
    r"(?:if|unless|once|when|except|provided that|only if)\b)|"
    r"(?:前|后|期间|时|的话|情况下|条件下|才可|才能|方可|另有规定|仅限|不得|禁止|不要|不能|不准)$", re.I)
_RESTRICTION = re.compile(
    r"^(?:但(?:是)?|不过|仅限|只限|仅在|只在|只有|除非|除了|前提是|条件是|否则|"
    r"最多|至少|上限|下限|不[得能]?(?:超过|少于|低于)|"
    r"(?:unless|except|provided that|only if|at most|at least|up to|maximum|minimum)\b)|"
    r"(?:除外|例外|不适用)$", re.I)


_RECURRING = re.compile(
    r"每次|每轮|每批|始终|以后|今后|一律|长期|默认|持续维护|固定流程|"
    r"\b(?:always|every|by default|from now on|ongoing)\b", re.I)
_LOCAL_BAN = re.compile(
    r"(?:这|本)(?:一)?(?:次|轮|批)[^。！？\n]{0,55}?(?:审查|评审|审核|排查|工作|任务)"
    r"(?:中|时|期间)?[，, ]*(?:用户)?(?:明确)?(?:要求)?(?:先)?(?:不要|别|不得|请勿)"
    r"(?:改动|修改|改写|编辑|改(?!为|成|用)|在[^，。；\n]{1,18}(?:做|操作|进行)(?=[。，；！\s]|$))")
_FREEZE_DEFAULT = re.compile(
    r"先别(?:改|换|动)(?!为|成|用)[^，。,；;！？\n]{0,12}默认(?:值|模型|设置|选项|配置)?(?=[。，,；;！\s]|$)")
_TASK_SCOPE = re.compile(
    r"(?:这|本)(?:一)?(?:次|轮|批|阶段|场)[^。！？\n]{0,55}"
    r"(?:审查|审核|验收|核对|验证|分支|不要改|不要动|别改|先不改|只读|入库|提交|回写)|"
    r"(?:不要|别|不得)(?:直接)?在[^，。；\n]{1,18}(?:做|改|操作|进行)(?=[。，；！\s]|$)|"
    r"\bthis (?:review|pass|batch|run|task|session|iteration|assignment)\b", re.I)
_TRIAL = re.compile(
    r"试用(?!期|版|装|者|用户|时长|额度|次数|限制).{0,42}(?:评审|评估|审查|试验|验证|试一|担当|担任)|"
    r"(?:同意|允许|尝试|决定|先)(?:在.{0,18})?试用(?!期|版)|试试看|\btry out\b", re.I)
_DELIVERY = re.compile(
    r"(?:整理|汇总|汇编|导出)(?:成|为|一份|一个).{0,10}(?:文档|报告|清单)|"
    r"(?:写|落|给|出)(?:一[份个]|个)(?:文档|报告|清单)|"
    r"\b(?:write|prepare|compile) (?:a|the) (?:report|document|summary)\b", re.I)
_MILESTONE = re.compile(
    r"(?:(?:版本.{0,22}|\bv)\d+\.\d+|\d+\.\d+\s*版|第.{1,6}阶段|里程碑)"
    r"[^。！？\n]{0,70}(?:跑完|跑通|回写|实测|验收|交付|提交结果)", re.I)
_VERIFY_DEFAULT = re.compile(
    r"(?<!我)(?<!我们)(?<!已)(?:核对|确认|复查|检查|验证)[^，。；\n]{0,32}默认[^，。；\n]{0,12}(?:仍|还是|依然|没变|不变)|"
    r"(?<!\bi )(?<!\bwe )\b(?:check|verify|confirm)\b[^.;\n]{0,55}\bdefault\b[^.;\n]{0,24}\bstill\b", re.I)
_SET_DEFAULT = re.compile(
    r"默认(?:就|统一)?(?:用|使用|选|设置|设为|采用|改为)|设为默认|作为默认|"
    r"\b(?:set|select|use|choose)\b[^.;\n]{0,48}\bdefault\b", re.I)


def check_default_scope(text, contexts):
    """A request to verify a pre-existing setting cannot establish a wider default."""
    if not re.search(r"默认|\bdefault\b", text, re.I):
        return
    if re.search(r"(?:核对|确认|复查|检查|核验|验证)[^，。；\n]{0,32}默认|"
                 r"\b(?:check|verify|confirm)\b[^.;\n]{0,55}\bdefault\b", text, re.I):
        return
    if any(_VERIFY_DEFAULT.search(c) for c in contexts) and not any(_SET_DEFAULT.search(c) for c in contexts):
        raise ReviewNeeded("核对原有默认值不等于指定默认值。请引用最初选型并保留适用入口或条件，或只写复核要求。",
                           verdict="PARTIAL")


def reuse_check(title, text, contexts=()):
    """Ask about the lifetime of an action, without declaring it obsolete or unverifiable."""
    # Check the cited decision separately: a rewrite must not manufacture permanence.
    for value in (*contexts, title + " " + text):
        if _RECURRING.search(value):
            continue
        if _TASK_SCOPE.search(value):
            return "本次任务结束后，这项限制或验收要求还适用吗？"
        if _TRIAL.search(value):
            return "用户确定了后续选型，还是只同意试用一次？"
        if _DELIVERY.search(value):
            return "交付完成后，还有需要继续执行的规则或维护要求吗？"
        if _MILESTONE.search(value):
            return "后续阶段是否仍采用这项要求？请核对最后的目标和验收范围。"
    return None


def _locate(body, quote):
    """Map a whitespace-normalised message citation back to its exact native span."""
    if quote in body:
        start = body.index(quote)
        return start, start + len(quote)
    key = re.sub(r"\s+", "", quote).strip("。；，.*")
    offsets = [i for i, char in enumerate(body) if not char.isspace()]
    compact = "".join(body[i] for i in offsets)
    if not key or compact.count(key) != 1:
        raise ReviewNeeded("请用完整且唯一的原句定位用户决定。")
    index = compact.index(key)
    return offsets[index], offsets[index + len(key) - 1] + 1


def decision_context(body, quote):
    """Preserve the whole cited span, unfinished words and attached restrictions."""
    start, end = _locate(body, quote)
    original = body[start:end]
    left = _HARD_STOP.split(body[:start])[-1]
    stop = _HARD_STOP.search(body, end)
    ended = bool(_HARD_STOP.fullmatch(original[-1:]))
    right = "" if ended else body[end:stop.start() if stop else len(body)]
    before, after = _CLAUSE.split(left), _CLAUSE.split(right)
    prefix, suffix = before.pop(), after.pop(0)
    if _FILE_PREFIX.fullmatch(prefix) and not (_NEGATIVE.search(prefix) or _CONDITIONAL.search(prefix)):
        prefix = ""
    # A comma can separate instructions or connect a condition to its action.
    # Never cut through a token, quantity, or negation to fit a shorter quote.
    while before:
        part = before.pop().strip()
        if not (_PRECONDITION.search(part) or _ONE_OFF.search(part) or _TENTATIVE.search(part)):
            break
        prefix = part + "，" + prefix
    for part in after:
        part = part.strip()
        if not (_RESTRICTION.search(part) or _ONE_OFF.search(part) or _TENTATIVE.search(part)):
            break
        suffix += "，" + part
    context = (prefix + original + suffix).strip()
    if original.endswith(("?", "？")) or (not ended and not after and stop and stop.group() in {"?", "？"}):
        raise ReviewNeeded("疑问不能证明用户已作出决定，请核对答复或跳过。")
    tail = body[end:] if ended else body[stop.end():] if stop else ""
    next_sentence = _HARD_STOP.split(tail.strip(), 1)[0].strip()
    if _RESTRICTION.search(next_sentence):
        context += "。" + next_sentence
    if _WITHDRAWAL.fullmatch(next_sentence):
        _contradiction("同一发言后文已撤回这条决定。")
    return context


def _align_labels(value, other):
    """Allow spaces inside a technical name only when its joined form is attested."""
    words = set(_TOKEN.findall(other.casefold()))

    def join(match):
        merged = re.sub(r"\s+", "", match.group())
        return merged if merged.casefold() in words else match.group()

    return re.sub(r"[a-zA-Z][a-zA-Z0-9_-]*(?:[ \t]+[a-zA-Z][a-zA-Z0-9_-]*){1,3}", join, value)


def _quantities(text):
    for match in _QUANTITY.finditer(text):
        raw_unit = match["unit"] or ""
        unit = raw_unit.casefold()
        if raw_unit.endswith("b"):
            unit = unit[:-1] + "bit"
        yield match["number"], _UNITS.get(unit, unit)


def _qualifiers(text):
    # Negation inside an upper/lower bound does not prohibit the operation.
    rest = _LOWER.sub("", _UPPER.sub("", text))
    return (bool(_NEGATIVE.search(rest)), bool(_UPPER.search(text)), bool(_LOWER.search(text)),
            bool(_CONDITIONAL.search(text)), bool(_EXCEPTION.search(text)))


def _symbols(text):
    # Technical labels can be lowercase. Words embedded in Chinese, quoted
    # literals and identifier-like tokens are stronger anchors than prose.
    units = {m.span("unit") for m in _QUANTITY.finditer(text) if m["unit"]}
    words = [m.group() for m in _TOKEN.finditer(text) if m.span() not in units]
    embedded = len(words) <= 3 and re.search(r"[\u3400-\u9fff]", text)
    quoted = set(re.findall(r"`([a-zA-Z][a-zA-Z0-9_-]*)`", text))
    return {t.casefold() for t in words if len(t) > 1 and (t.isupper() or "_" in t or embedded or t in quoted)}


def _roles(text, names):
    """Bind identifiers to their clauses so exchanging a default and an exception is visible."""
    return Counter((t.casefold(), _qualifiers(clause), bool(re.search(r"默认|\bdefault\b", clause, re.I)))
                   for clause in re.split(r"[，。；,;\n]", text)
                   for t in _TOKEN.findall(clause) if t.casefold() in names)


def _contradiction(reason):
    raise ReviewNeeded(reason, verdict="CONTRADICTED")


def _changed_assignment(evidence, text):
    """Check a short substituted value or subject in an otherwise identical clause."""
    if evidence == text or max(len(evidence), len(text)) > 512:
        return False
    before, after = (re.sub(r"\s+", "", value).strip("。！.!") for value in (evidence, text))
    changes = [(tag, i, j, a, b) for tag, i, j, a, b in SequenceMatcher(
        None, before, after, autojunk=False).get_opcodes() if tag != "equal"]
    if len(changes) != 1:
        return False
    tag, i, j, a, b = changes[0]
    if tag != "replace" or not all(re.fullmatch(r"[\u3400-\u9fff]{1,12}", value)
                                   for value in (before[i:j], after[a:b])):
        return False
    return bool(re.search(r"(?:设为|选用|使用|采用|指定|选择|改用|为|是|由)$", before[:i])
                or re.match(r"(?:环境|平台|版本|阶段|渠道|设备|用户|部门|负责|允许|可用|专用)", before[j:]))


def check_integrity(title, text, sentences, *, project):
    """Reject changed facts with verifiable structure. A pass does not prove equivalence."""
    evidence = " ".join(dict.fromkeys(sentences))
    for value in (text, evidence):
        line = value.strip(" \t\n。！!.,，")
        if _INCIDENTAL.fullmatch(line) or _INCIDENTAL.fullmatch(re.sub(r"\s+", "", line)):
            raise ReviewNeeded("寒暄或单次验收状态无法独立指导后续工作。", verdict="NOT_APPLICABLE")
    if _ONE_OFF.search(evidence) or _ONE_OFF.search(text) or _ONE_OFF.search(title):
        raise ReviewNeeded("单次临时安排不适合作为长期规则。", verdict="NOT_APPLICABLE")
    if any(_LOCAL_BAN.search(value) and not _RECURRING.search(value) for value in (*sentences, text)):
        raise ReviewNeeded("这项操作禁令限定在当次任务。请单独核实后续仍适用的规则，或按临时安排跳过。",
                           verdict="NOT_APPLICABLE")
    if _TENTATIVE.search(evidence):
        raise ReviewNeeded("原话仍是候选或未定状态，不能作为已采用决定。", verdict="NOT_APPLICABLE")
    if _changed_assignment(evidence, text):
        _contradiction("原句中的指定取值、适用对象或职责归属发生了变化。")
    if _qualifiers(evidence) != _qualifiers(text):
        _contradiction("正文改变了原句的否定、上下限、适用条件或例外。")
    facts, values = list(_quantities(evidence)), list(_quantities(text))
    if set(facts) != set(values):
        _contradiction("请逐项核对数值、版本、单位和期限。")
    if facts != values and _QUANTITY.sub("#", evidence) == _QUANTITY.sub("#", text):
        _contradiction("数值与各自适用对象的对应关系改变了。")
    if set(_quantities(title)) - set(facts):
        _contradiction("标题的数值或单位与已核实的事实不一致。")
    evidence, text = _align_labels(evidence, text), _align_labels(text, evidence)
    title = _align_labels(title, evidence)
    names = _symbols(evidence)
    if not names and text not in evidence:
        old, new = _TOKEN.findall(evidence.casefold()), _TOKEN.findall(text.casefold())
        changes = [i for i, pair in enumerate(zip(old, new)) if pair[0] != pair[1]]
        if (len(old) == len(new) and len(old) >= 4 and len(changes) == 1 and changes[0]
                and old[changes[0] - 1] in {"is", "as", "to", "in", "use", "using", "equals"}):
            _contradiction("正文改动了原句指定的值。")
    if names:
        body = {t.casefold() for t in _TOKEN.findall(text)}
        allowed = {t.casefold() for t in _TOKEN.findall(evidence + " " + project)}
        if not names.issubset(body) or _symbols(text) - allowed:
            _contradiction("正文更换或遗漏了原句中的格式、标识符或选项。")
        if len(names) > 1 and _roles(evidence, names) != _roles(text, names):
            _contradiction("请核对每个选项对应的限制和默认值。")
        if _symbols(title) - allowed:
            _contradiction("标题所述格式或选项与正文不一致。")
    if ((_NEGATIVE.search(title) and not _NEGATIVE.search(text))
            or (re.search(r"^(?:启用|开启|允许|enable\b|allow\b)", title, re.I)
                and _NEGATIVE.search(text) and not _NEGATIVE.search(title))):
        _contradiction("标题和正文对是否允许操作的表述相反。")


def correction_of(later, topics, adjacent, original):
    # A pronoun in the next user turn can refer across assistant replies, but
    # not across an intervening decision about a different subject.
    if adjacent and (later.strip(" 。!！") == "算了" or
                     any(_WITHDRAWAL.fullmatch(part.strip()) for part in re.split(r"[，,。.!！;；\n]", later))):
        return True
    # A later comparison may explicitly preserve a previously chosen default.
    # An immediate pause may instead stop a pending switch. Keep it reviewable,
    # together with any other correction in the same message.
    if (not adjacent and "默认" in original and "先别" in later and not _CORRECTION.search(original)
            and not _CORRECTION.search(later.replace("先别", ""))):
        later = _FREEZE_DEFAULT.sub("", later)
        # A hold on one operation must not borrow its subject from an
        # unrelated sentence or a pasted comparison table in the same turn.
        if "先别" in later:
            for part in _HARD_STOP.split(later):
                if "先别" not in part:
                    continue
                hits = {t for t in topics if t in part.casefold()}
                # One shared noun in a paused task does not cancel a choice.
                if hits and (len(hits) > 1 or re.search(r"默认|先别(?:再)?(?:选|用|把|设|按|改|换|采)", part)):
                    return True
            return False
    folded = later.casefold()
    if _CORRECTION.search(later):
        return any(t in folded for t in topics) or bool(re.search(r"ignore the previous decision", folded))
    if not _NEW_RULE.search(later):
        return False
    before, after = _symbols(original), _symbols(later)
    if not before or not after or not before.isdisjoint(after):
        return False

    def subjects(value):
        return _subjects(re.sub(r"以后|今后|默认|一律|统一|格式|使用|采用|\b(?:always|default)\b", " ", value))

    return bool(subjects(original).intersection(subjects(later)))


def check_operation(phrase, call, result):
    """A success claim cannot be supported by a failed native execution."""
    success = _SUCCESS.search(phrase)
    failed = (call.get("status") == "failed" or call.get("exit_code") not in (None, 0)
              or re.search(r"\b[1-9]\d* failed\b|\btest result:\s*failed\b", result["text"], re.I))
    if success and failed and not _NEGATIVE.search(phrase):
        _contradiction("所引执行记录包含失败，不能据此宣称整体执行成功。")


def _subjects(text):
    """Keep subjects separate from generic status words and measurements."""
    text = _QUANTITY.sub(" ", text.casefold())
    text = re.sub(r"实际|结果|数值|保留|时间|时长|成功|已通过|已完成|实际值|默认|统一", " ", text)
    terms = {word.removesuffix("s") for word in re.findall(r"[a-z]{3,}", text)}
    terms -= {"the", "and", "with", "for", "from", "into", "use", "passed", "successful", "succeeded"}
    for run in re.findall(r"[\u3400-\u9fff]{2,}", text):
        terms.update(run[i:i+2] for i in range(len(run) - 1))
    return terms


def check_results(text, operations):
    """Bind each fact to the observation around the exact, already validated result span."""
    remainder = text
    support = set()
    for phrase, call, observed in operations:
        remainder = remainder.replace(phrase, " ")
        command = _subjects(call)
        evidence = _subjects(observed)
        support.update(command | evidence)
        expected = set(_quantities(phrase))
        found = set(_quantities(observed))
        for ratio in _RATIO.findall(observed):
            found.add((f"{Decimal(ratio) * 100:f}".rstrip("0").rstrip(".") + "%", ""))
        if expected - found:
            if found:
                _contradiction("所引工具返回的数值、单位或期限与声明不一致。")
            raise ReviewNeeded("工具返回没有提供所声明的测量值。")
        if _qualifiers(phrase)[0] != _qualifiers(observed)[0]:
            _contradiction("工具返回中的否定与声明不一致。")
        if phrase in observed:
            continue
        labels = {t.casefold() for t in _TOKEN.findall(observed)}
        if _changed_assignment(observed, phrase) or _symbols(phrase) - labels:
            _contradiction("所引工具返回的选项、标识符或指定值与声明不一致。")
        subject = _subjects(phrase)
        if _SUCCESS.search(phrase):
            if not _SUCCESS.search(observed):
                if _FAILURE.search(observed):
                    _contradiction("所引工具返回的失败结果与成功声明相反。")
                raise ReviewNeeded("执行命令不代表目标已完成，请提供明确的结果。")
            evidence.update(command)
        if not subject.intersection(evidence):
            raise ReviewNeeded("工具返回没有核实所声明的对象或操作，请引用对应的实际结果。")
    if _subjects(remainder) - support or any(_quantities(remainder)):
        raise ReviewNeeded("所引操作只支持部分正文，请拆分结论或补齐其余证据。", verdict="PARTIAL")
