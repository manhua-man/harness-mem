"""Regression tests for ordinary Chinese questions with both retrieval channels."""
from types import SimpleNamespace

from harness_mem.core.schemas.knowledge import KnowledgeEntry
from harness_mem.embedding import current_semantic
from harness_mem.read_knowledge import _fuse_question_matches, rank_current_knowledge


def _fact(title, project="书屋"):
    return KnowledgeEntry(title=title, statement="办理时凭借阅证登记。", project_name=project, module_path=["借阅"])


def test_both_routes_keep_their_leads_without_suppressing_cross_project_matches():
    a, b = _fact("馆内服务"), _fact("校外续借", "学校")
    tail = _fact("借阅证")
    lexical = [a, _fact("楼层"), _fact("书架"), _fact("开放时间"), tail]
    semantic = [b, _fact("食堂"), _fact("校车"), _fact("宿舍"), tail]
    scores = {b.id: 0.72, tail.id: 0.56}
    result = _fuse_question_matches(lexical, semantic, scores)
    assert result[:2] == [b, a]
    assert len(result) == 9
    assert set(x.id for x in result) == {x.id for x in lexical + semantic}
    assert result == _fuse_question_matches(lexical, semantic, scores)


def test_near_threshold_neighbor_does_not_displace_lexical_lead():
    a, b = _fact("申请手续"), _fact("还书")
    assert _fuse_question_matches([a], [b], {b.id: 0.551}) == [a, b]
    assert _fuse_question_matches([], [b], {}) == [b]
    assert _fuse_question_matches([a], [], {}) == [a]


def test_owner_tiebreak_requires_agreement_and_keeps_foreign_match():
    lead, shared = _fact("借阅证"), _fact("年费")
    other = _fact("年费", "学校")
    assert _fuse_question_matches([lead, other], [lead, shared], {}) == [lead, shared, other]
    distinct = _fact("学生证", "学校")
    assert _fuse_question_matches([lead, other], [distinct, shared], {}) == [lead, distinct, other, shared]


def test_literal_readback_precedes_semantic_lead(tmp_path, monkeypatch):
    query = "在外地可以怎么借书？"
    first, other = _fact(query), _fact("还书")
    def discover(documents, *, candidate_scores, **kwargs):
        candidate_scores[other.id] = 0.96
        return SimpleNamespace(status="available", ordered_ids=[other.id], binding="demo", reason=None)
    monkeypatch.setattr(current_semantic, "semantic_discovery", discover)
    results = rank_current_knowledge(
        [other, first], query=query, project_name=None, data_dir=tmp_path,
        expand_long_query=True, user_search=True,
    )
    assert results == [first, other]


def test_path_context_alone_cannot_admit_a_record(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_MEM_DISABLE_EMBEDDINGS", "1")
    held = KnowledgeEntry(title="取件服务", statement="凭存单领取。", project_name="馆舍",
                          module_path=["大厅", "行李暂存"])
    lost = KnowledgeEntry(title="失物招领", statement="请到一楼登记。", project_name="馆舍",
                          module_path=["大厅", "行李暂存"])
    result = rank_current_knowledge(
        [lost, held], query="行李暂存怎样取件？", project_name=None, data_dir=tmp_path,
        expand_long_query=True, user_search=True,
    )
    assert result == [held]


def test_semantic_heading_is_independent_of_full_statement(tmp_path, monkeypatch):
    entry = KnowledgeEntry(title="借还手续", statement="交还时需签字。", project_name="馆舍",
                           module_path=["大厅", "雨具"])
    observed = {}

    def discover(documents, *, headings, **kwargs):
        observed.update(headings=headings, documents=documents)
        return SimpleNamespace(status="available", ordered_ids=[entry.id], binding="demo", reason=None)

    monkeypatch.setattr(current_semantic, "semantic_discovery", discover)
    result = rank_current_knowledge(
        [entry], query="下雨借的伞怎么还？", project_name=None, data_dir=tmp_path,
        expand_long_query=True, user_search=True,
    )
    assert result == [entry]
    assert observed["documents"] == [(entry.id, entry.title + "\n" + entry.statement)]
    assert observed["headings"] == {entry.id: "大厅 雨具 借还手续"}
