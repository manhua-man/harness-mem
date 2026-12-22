"""A related record must help the question without a new retrieval request."""
from types import SimpleNamespace

from harness_mem.core.schemas import KnowledgeEntry
from harness_mem.embedding import current_semantic
from harness_mem.read_knowledge import _include_related_evidence, _term_counts, rank_current_knowledge


def _row(title, text, owner="展馆"):
    return KnowledgeEntry(title=title, statement=text, project_name=owner, module_path=["器材"])


def test_indirect_follow_up_uses_only_current_owner_and_one_model_call(tmp_path, monkeypatch):
    anchor = _row("望远镜领取", "周末借望远镜选 Sky33 和 Vega28。")
    follow = _row("器材登记", "Sky33 填纸单，Vega28 线上登记。")
    foreign = _row("登记册", follow.statement, owner="学校")
    calls = []

    def discover(documents, **kw):
        calls.append(kw["query"])
        kw["candidate_scores"][anchor.id] = 0.71
        return SimpleNamespace(status="available", ordered_ids=[anchor.id], reason=None, binding="demo")

    monkeypatch.setattr(current_semantic, "semantic_discovery", discover)
    query = "周末借望远镜都能选什么？这两台手续一样吗？"
    result = rank_current_knowledge(
        [foreign, follow, anchor], query=query, project_name=None, data_dir=tmp_path,
        expand_long_query=True, user_search=True,
    )
    assert calls == [query]
    assert result == [anchor, follow]


def test_shared_background_and_single_question_do_not_expand():
    first = _row("陶艺入场", "陶艺体验领取 TerraX 和 BlueK。")
    related = _row("管理", "TerraX 在二楼，BlueK 在一楼。")
    for query in ("陶艺体验怎么办？", "陶艺体验用什么？我去哪拿？"):
        rows = [first]
        common = [_row(str(i), "TerraX 和 BlueK") for i in range(5)] if "去哪" in query else []
        _include_related_evidence([first, related, *common], rows, query, _term_counts)
        assert rows == [first]


def test_promotes_a_single_complement_without_duplicating_or_changing_the_head():
    first = _row("餐具收取", "餐具统一装入 Coral48。")
    related = _row("餐具消毒", "Coral48 在前台登记。")
    other = [_row(f"厅堂 {i}", "石材台面。") for i in range(6)]
    before = [first, *other, related]
    after = before.copy()
    _include_related_evidence(before, after, "餐具拿到以后，还要消毒吗？", _term_counts)
    assert after[:3] == before[:3] and after[3] == related
    assert after[4:] == other[2:]


def test_no_walk_through_associated_records_or_identical_copies():
    first = _row("观鸟路线", "北岸有 Alfa6 和 Beta7。")
    copy = _row(first.title, first.statement)
    linked = _row("借用", "Alfa6 和 Beta7 配套 CarryA 和 CarryB。")
    distant = _row("清洁", "CarryA 和 CarryB 擦净后归还。")
    answer = [first]
    _include_related_evidence([copy, first, linked, distant], answer, "观鸟路线有什么？用完交给谁？", _term_counts)
    assert answer == [first, linked]
