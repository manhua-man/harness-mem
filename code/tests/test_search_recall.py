"""Question recall beyond a fixed semantic cutoff, with unrelated domains."""
from types import SimpleNamespace

from harness_mem.core.schemas import KnowledgeEntry
from harness_mem.embedding import current_semantic
from harness_mem.read_knowledge import _question_neighbors, rank_current_knowledge


def _row(title, body, owner="画室"):
    return KnowledgeEntry(title=title, statement=body, project_name=owner, module_path=["服务"])


def _select(query, lexical, pairs):
    return _question_neighbors(query, lexical, [row for row, _ in pairs], {r.id: s for r, s in pairs})


def test_near_lead_requires_title_support_without_project_evidence():
    near = _row("刻章时限", "每周三取。")
    noise = _row("材料清单", "刻章须自带石材。")
    other = _row("展览安排", "免费。", "画廊")
    pairs = [(other, 0.54), (near, 0.52), (noise, 0.51)]
    assert _select("刻章多久能拿？", [], pairs) == [near]
    assert _select("包车要提前付钱吗？", [], pairs) == []
    assert _select("刻章多久能拿？", [], [(other, 0.70), (near, 0.52)]) == [other]


def test_two_independent_project_leads_can_supply_a_missing_aspect_only_once():
    first = _row("手作", "提前预约。")
    second = _row("印章", "报到领材料。")
    related = _row("篆刻", "隔周归还。")
    repeat = _row("篆刻位置", "西区。")
    other = _row("篆刻", "现场购票。", "展厅")
    pairs = [(first, 0.65), (other, 0.49), (related, 0.48), (repeat, 0.47)]
    q = "手作印章怎么做，篆刻还要等吗？"
    assert _select(q, [first], pairs) == [first]
    assert _select(q, [first, second], pairs) == [first, related]
    assert _select(q, [first, second], [(first, 0.65), (other, 0.46)]) == [first]


def test_only_low_confidence_unsupported_tail_is_removed():
    first = _row("课程报名", "月初。")
    paraphrase = _row("预约", "每月三日。", "戏社")
    supported = _row("课程时间", "周末。", "木工")
    noise = _row("开门日", "周日。", "餐厅")
    pairs = [(first, 0.72), (paraphrase, 0.58), (supported, 0.57), (noise, 0.56)]
    q = "报名课程什么时间？"
    assert _select(q, [], pairs) == [first, paraphrase, supported]
    assert _select(q, [noise], pairs) == [first, paraphrase, supported, noise]
    assert _select(q, [], [(first, 0.63), *pairs[1:]])[-1] == noise


def test_user_question_reuses_one_encoding_and_leaves_task_recall_alone(tmp_path, monkeypatch):
    pottery = _row("烧制", "统一开窑。")
    q = "今天捏完的碗会马上烧制吗？"
    calls = []

    def discover(documents, **kw):
        calls.append(kw)
        if "candidate_scores" in kw:
            kw["candidate_scores"].update({pottery.id: 0.52})
        return SimpleNamespace(ordered_ids=[pottery.id], status="available", reason=None, binding="local")

    monkeypatch.setattr(current_semantic, "semantic_discovery", discover)
    params = dict(query=q, data_dir=tmp_path, project_name=None, expand_long_query=True, user_search=True)
    assert rank_current_knowledge([pottery], **params) == [pottery]
    assert len(calls) == 1 and calls[0]["minimum_score"] <= 0.52
    assert rank_current_knowledge([pottery], task_context="窑厂", **params) == [pottery]
    assert len(calls) == 2 and "minimum_score" not in calls[1] and "candidate_scores" not in calls[1]
