"""Public Search controls with fictional, unrelated domains."""

from types import SimpleNamespace

from harness_mem.embedding import current_semantic
from harness_mem.read_knowledge import rank_current_knowledge
from harness_mem.search import search
from harness_mem.search.project import read_current_rows
from test_global_memory_defaults import backend as backend, _seed


def test_reordered_chinese_words_require_independent_title_support(backend):
    wanted = _seed(backend, "photo", "慢速摄影", "夜景适合使用三脚架。")
    _seed(backend, "stage", "夜景装饰", "光源藏在布幕后。")
    _seed(backend, "stage", "无关笔记", "晚会安排在夜景区举行。")
    q = "怎样拍摄夜景更稳？"
    path = backend.data_dir
    result = search(q, data_dir=path)
    assert [r["title"] for r in result["memories"]] == [wanted.title]
    assert search(q, data_dir=path, project_name="stage", scope="project")["status"] == "empty"
    # The shared ranking used for non-Search callers keeps its original admission rules.
    rows, _ = read_current_rows(path, None)
    assert not rank_current_knowledge(rows, query=q, project_name=None, data_dir=path, expand_long_query=True)


def test_named_item_survives_a_verbatim_distractor_and_can_be_opened(backend):
    wanted = _seed(backend, "depot", "旧供应点", "Oriole 只经营纸张。")
    _seed(backend, "workshop", "松木板材的采购来源", "按批次查登记表。")
    q = "松木板材的采购来源是否包含 Oriole？"
    result = search(q, detail="candidates", data_dir=backend.data_dir)
    selected = next(r for r in result["memories"] if r["title"] == wanted.title)
    opened = search(q, detail="full", read_cursor=selected["read_cursor"], data_dir=backend.data_dir)
    assert opened["memories"][0]["statement"] == wanted.statement


def test_common_fragment_and_a_question_particle_do_not_supply_a_subject(backend):
    _seed(backend, "theatre", "展厅的布置", "之前是灰色的。")
    _seed(backend, "kitchen", "面粉的挑选", "平时用中筋。")
    assert search("展厅的喷泉怎么修？", data_dir=backend.data_dir)["status"] == "empty"


def test_title_character_in_an_unrelated_clause_is_not_a_second_clue(backend):
    _seed(backend, "market", "货品分类", "水果要放在冰柜中。")
    _seed(backend, "school", "下课安排", "铃响后离场。")
    assert search("奖品有哪些，水果能带走吗？", data_dir=backend.data_dir)["status"] == "empty"


def test_semantic_paraphrase_still_has_a_relevance_floor(backend, monkeypatch):
    wanted = _seed(backend, "studio", "茶席布置", "使用白瓷盖碗。")
    other = _seed(backend, "studio", "画板尺寸", "宽九十厘米。")

    def semantic(documents, *, minimum_score, **kwargs):
        scores = {wanted.id: 0.60, other.id: 0.40}
        return SimpleNamespace(status="available", reason=None, binding="fixture",
                               ordered_ids=[key for key, _ in documents if scores[key] >= minimum_score])

    monkeypatch.setattr(current_semantic, "semantic_discovery", semantic)
    page = search("泡茶用哪种器具合适？", data_dir=backend.data_dir)
    assert [r["title"] for r in page["memories"]] == [wanted.title]
    short = search("喝茶怎么泡？", data_dir=backend.data_dir)
    assert [r["title"] for r in short["memories"]] == [wanted.title]


def test_coherent_body_outranks_scattered_matches_without_losing_candidates(backend):
    weak = _seed(backend, "market", "珍本入库", "库房周末关闭。装箱材料另售。")
    target = _seed(backend, "museum", "闭馆清单", "珍本入库须核对装箱材料，禁用胶带。")
    q = "珍本入库的装箱材料有没有限制？"
    page = search(q, data_dir=backend.data_dir)
    assert [r["title"] for r in page["memories"]] == [target.title, weak.title]
    # Ordinary callers using the shared ranking still see the original order.
    rows, _ = read_current_rows(backend.data_dir, None)
    shared = rank_current_knowledge(rows, query=q, project_name=None, data_dir=backend.data_dir,
                                    expand_long_query=True)
    assert shared[0].title == weak.title


def test_auto_reads_small_facts_once_and_opens_a_large_fact_on_demand(backend):
    from harness_mem.mcp.read_projection import reading_tokens

    q = "以前博物馆库房在梅雨季节如何控制恒温展柜湿度？"
    short = _seed(backend, "museum", "恒温展柜湿度", "梅雨季节每日换干燥剂，雨停后恢复每周更换。")
    long = _seed(backend, "museum", "库房巡检", "请留存记录。" * 100 + "梅雨季节核对展柜湿度计。")
    page = search(q, data_dir=backend.data_dir, budget_tokens=1200)
    assert reading_tokens(page) <= 1200
    facts = {r["title"]: r for r in page["memories"]}
    assert facts[short.title]["statement"] == short.statement
    assert "read_cursor" not in facts[short.title]
    preview = facts[long.title]
    assert "statement" not in preview and "湿度" in preview["preview"]
    opened = search(q, data_dir=backend.data_dir, read_cursor=preview["read_cursor"], detail="full")
    assert opened["memories"][0]["statement"] == long.statement
    assert search(q + " 修改", data_dir=backend.data_dir, read_cursor=preview["read_cursor"],
                  detail="full")["status"] == "invalid"
    explicit = search(q, data_dir=backend.data_dir, detail="candidates")
    assert all("statement" not in r and "read_cursor" in r for r in explicit["memories"])


def test_auto_paginates_whole_facts_in_rank_order(backend):
    from harness_mem.mcp.read_projection import reading_tokens

    q = "上次城市图书馆地下书库要在什么时间完成防潮巡检？"
    for i in range(9):
        _seed(backend, "books", f"地下书库巡检 {i}", f"{i} 号楼的防潮巡检需在开馆前完成。" * 4)
    args = dict(query=q, budget_tokens=650)
    titles = []
    while args:
        page = search(**args, data_dir=backend.data_dir)
        assert reading_tokens(page) <= 650 and page["status"] == "answered"
        assert all("statement" in x and "preview" not in x for x in page["memories"])
        titles.extend(x["title"] for x in page["memories"])
        args = page.get("continuation", {}).get("arguments")
        assert len(titles) <= 9
    assert titles == [f"地下书库巡检 {i}" for i in range(9)]


def test_specific_question_drops_shared_name_only_and_keeps_named_exception(backend):
    target = _seed(backend, "plants", "FernLab 灌溉", "温室滴灌阀门堵塞时反向冲洗。")
    exception = _seed(backend, "repairs", "会签名单", "Rhea 只批准更换，不能批准维修。")
    for i in range(7):
        _seed(backend, "events", f"展台编号 {i}", f"FernLab 在 {i} 号展台摆放海报。")
    q = "FernLab 的温室滴灌阀门堵塞怎么维修，要请 Rhea 批准吗？"
    page = search(q, data_dir=backend.data_dir, budget_tokens=12000)
    assert {r["title"] for r in page["memories"]} == {target.title, exception.title}
    # Literal browsing of the same name keeps all matching facts.
    all_rows = search("FernLab", data_dir=backend.data_dir, budget_tokens=12000)
    assert len(all_rows["memories"]) == 8


def test_scattered_common_words_are_weak_but_independent_answers_survive(backend):
    main = _seed(backend, "wood", "木工课程", "红木餐桌表面打磨前应当擦净灰尘。")
    extra = _seed(backend, "decor", "打磨工具", "餐桌用细砂纸，粗砂纸易留划痕。")
    for i in range(8):
        _seed(backend, "events", f"晚宴座位 {i}", f"餐桌在大厅。表面印花的是第 {i} 号菜单。")
    page = search("红木餐桌表面打磨前应该准备哪些工具？", data_dir=backend.data_dir, budget_tokens=12000)
    assert {r["title"] for r in page["memories"]} == {main.title, extra.title}


def test_weak_semantic_neighbors_need_support_and_direct_facts_stay(backend, monkeypatch):
    direct = _seed(backend, "rental", "雪具归还", "提前归还滑雪板需要检查划痕。")
    synonym = _seed(backend, "rental", "器材交接", "将用具送回服务台验收，提前送回不退费。")
    weak = _seed(backend, "school", "课程表", "课程期间不得离开训练场。")

    def semantic(documents, **kwargs):
        scores = {synonym.id: 0.79, weak.id: 0.56}
        if kwargs.get("candidate_scores") is not None:
            kwargs["candidate_scores"].update(scores)
        return SimpleNamespace(status="available", reason=None, binding="fixture", ordered_ids=list(scores))

    monkeypatch.setattr(current_semantic, "semantic_discovery", semantic)
    q = "提前归还滑雪板有哪些手续？"
    page = search(q, data_dir=backend.data_dir)
    assert {r["title"] for r in page["memories"]} == {direct.title, synonym.title}


def test_shared_subject_with_independent_wording_remains_available(backend):
    direct = _seed(backend, "crafts", "RiverMill 借用规程", "手工工具损坏以后要登记。")
    extra = _seed(backend, "crafts", "归还例外", "RiverMill 的器具坏了可以先告知值班员。")
    for i in range(8):
        _seed(backend, "crafts", f"柜台位置 {i}", f"RiverMill 位于东区 {i} 号。")
    q = "RiverMill 手工工具损坏应该怎么办？"
    loans = search(q, data_dir=backend.data_dir, budget_tokens=12000)
    assert {r["title"] for r in loans["memories"]} == {direct.title, extra.title}


def test_topics_with_multiple_direct_facts_have_no_result_cap(backend):
    for i in range(14):
        _seed(backend, "bakery", f"面包定制 {i}", f"第 {i} 家店定制面包要提前三天预订。")
    q = "定制面包要提前几天预订？"
    result = search(q, data_dir=backend.data_dir, budget_tokens=12000)
    assert len(result["memories"]) == 14


def test_broader_read_is_explicit_scope_bound_and_paginated(backend):
    q = "FoxHouse 版画油墨开封后怎样存放？"
    _seed(backend, "art", "FoxHouse 版画油墨", "油墨开封后密封存放。")
    for i in range(8):
        _seed(backend, "art", f"展台编号 {i}", f"FoxHouse 在第 {i} 个大厅。")
    _seed(backend, "elsewhere", "其他项目", "FoxHouse 在别处。")
    request = dict(query=q, scope="project", project_name="art", data_dir=backend.data_dir)
    assert len(search(**request, budget_tokens=9000)["memories"]) == 1
    page = search(**request, include_weak=True, detail="candidates", budget_tokens=1000)
    cards = list(page["memories"])
    assert "continuation" in page
    while "continuation" in page:
        args = page["continuation"]["arguments"]
        assert args["include_weak"] and args["project_name"] == "art"
        page = search(**args, data_dir=backend.data_dir)
        cards.extend(page["memories"])
        assert len(cards) <= 9
    assert len({r["title"] for r in cards}) == 9
    chosen = cards[-1]
    detail = dict(**request, detail="full", read_cursor=chosen["read_cursor"])
    assert search(**detail)["status"] == "invalid"
    assert search(**detail, include_weak=True)["memories"][0]["title"] == chosen["title"]
    assert search(**request, include_weak="false")["status"] == "invalid"
