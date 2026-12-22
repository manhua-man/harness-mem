---
name: search
description: 用户询问项目过去为何做某项选择、比较过哪些方案、最后如何修改，或要求找回先前约定时使用。先检索已整理的知识和历史决定，再按需要核对当前实现。用户无需提到“记忆”或 Skill 名。
---

当用户问“上次是怎么决定的”“之前有没有记过”时，由当前 Agent 检索并直接回答。普通查询只读当前知识库，不创建数据目录或写入检索反馈。

用户明确要阅读某项目的知识库、盘点主题，或同一项目有多道问题时，用 `from harness_mem.search import list_projects, read_project`。项目名未知时从 `list_projects()` 选择。调用 `page = read_project(项目名)`，按 `module` 读取 `memories`，`source_ref` 从 1 开始，对应本页 `sources`。若 `complete` 为假则原参数加 `cursor=page["cursor"]` 继续。限定主题可传 `topic=["一级", "二级"]`。同一批问题复用已读页面。请求未指定项目时仍使用跨项目检索。

来源在 `source` 或本页来源表。把 `account_only` 当作对应说话人当时的记述，不能据此推定当前事实或用户许可。定位证据用 `read_project(..., source_details=True)` 或检索详情，缺出处时注明限制。

1. 先在宿主可用的 Python 环境里导入 `from harness_mem.search import search`，把用户这次提问的完整原话直接传给 `search(原话)`。在本仓库使用已有开发环境。即使聊天开在某个仓库里，或 Agent 已从上下文猜到项目，首次查询仍沿用默认跨项目范围、详情和预算。只有用户在请求中明确限定项目时才传 `scope="project", project_name=项目名`。
2. 逐条读取 `memories`。有 `statement` 的条目已含完整正文，无需再次展开。有 `preview` 的条目可能只显示正文中间一段，选中后用同一查询、范围和上下文，传给 `search(..., detail="full", read_cursor=条目的读取游标)` 取回正文。需要另查来源定位时可用 `detail="candidates"` 取得对应条目的游标再读详情。分页沿用原查询以及 `continuation.arguments`。复合问题的匹配位置仅用于定位，逐项阅读正文后判断能否回答。
3. 若正文缺少必要依据，可按原问题和原范围加 `include_weak=True` 重新检索，查看弱匹配。需要时才放宽。放宽后的分页仍用返回的参数，另行展开也要保留 `include_weak=True`。弱匹配只供核对。
4. 用自然语言回答，指出具体证据缺口。如果结果为空，说明没有搜到；若状态为不可用，说明读取失败。用户无需执行命令、选择内部编号或转交工具输出。
