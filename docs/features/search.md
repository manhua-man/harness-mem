# Search · 查知识和历史原话

用户可以直接问“我们之前怎么决定的？”当前 Agent 用用户的问题检索，默认跨项目。只有用户指定项目范围时才缩小读取范围。

## 选择来源

| `search` 参数 | 使用场景 |
| --- | --- |
| `mode="auto"` | 兼容旧版组合检索。先查知识，未命中或库不可用时查本机 Codex 会话，保留 `knowledge_status`。复合问题在一页内读齐知识且发现未命中的分问时，保留知识并自动补查这些分问，用 `history_query` 展开原文。其余内容缺口由 Agent 判断后补查。 |
| `mode="history"` | 直接找以前的原话或定位会话，不要求打开过、导入过或提炼过。 |
| `mode="knowledge"` | 日常由 Agent 自主决定是否调用，仅查已保存的知识。Python 调用省略 `mode` 时保持此行为。 |

三种方式默认跨项目。限定单一项目用 `scope="project", project_name=项目名`。原文按来源工作区归属，知识按保存时的归属。同名目录可能有不同的项目名，按结果里的 `project_name` 区分。

已在[存量知识复核](distill.md#存量知识复核)中明确降级的版本不进入默认知识检索或项目通读。项目列表仍保留其归属，查历史原话不受影响。

使用新版 Distill 核实过项目文件的知识，会在检索和 `read_project` 时重新检查文件内容。文件改变、缺失或无法核实时暂不展示。复审原批次可查看原因和更新所需的 `choice`，详见 [Distill 的证据和终审](distill.md#证据和终审)。旧知识没有该校验记录时仍按原规则返回。搜索结果为空不能推断过去没有讨论过。

## 查原文

```python
from harness_mem.search import search

page = search("双货币系统", mode="history")
for hit in page["history"]:
    print(hit["project_name"], hit["session_time"], hit["role"], hit["excerpt"])
if page["history"]:
    full = search(page["query"], mode="history", detail="full",
                  read_cursor=page["history"][0]["read_cursor"])
    if full["history"]:
        print(full["history"][0]["messages"])
```

按 `CODEX_HOME`（默认 `~/.codex`）下的 `sessions` 和 `archived_sessions` 查找普通及 Zstandard 压缩的 Codex 会话。已知 `CODEX_THREAD_ID` 时跳过当前会话。沿用来源采集策略、私密段落过滤和宿主对话解析规则。系统提示、工具输出和推理记录不作为原文命中。只读扫描不会创建知识库、索引或整理批次。仅指定 `data_dir` 不会改变宿主会话目录，隔离验证须另设 `CODEX_HOME`。

原文按字面和词组匹配，优先完整短语，不使用向量模型。每个命中轮次给出一段摘录，`role` 指摘录发言人，`session_time` 为原会话开始时间。详情用同一查询和项目范围回读该轮问答，来源变动导致游标失效时重新检索。结果较多时用 `search(**page["continuation"]["arguments"])` 续页，沿用原数据目录。每次新查询和翻页都要扫描所选范围，展开一条只读取对应会话正文。

历史命中位于 `history`，与 `memories` 中的已保存知识分开。直接查原文时，`status` 为 `available` 表示有候选，`empty` 表示未命中，`unavailable` 表示无法确认检索结果。补查分问时看 `history_status`。`incomplete=true` 是独立标记，即使有候选，也可能有部分来源读取失败。历史陈述可能已经过时，子 Agent 的任务描述不能证明用户决策。

从 0.4.3 起，历史检索按 `issues` 分原因计数，已识别的会话编号按原因列在 `issue_sessions` 中。扫描阶段尚未读到编号时只返回计数。结果不包含异常原文和本机文件路径。

| 原因 | 如何判断 |
|---|---|
| `session_changed` | 读取期间原文或依赖发生变化。文件稳定后可重查。 |
| `codex_unverified_inherited_history` | 暂时无法划清父子会话边界。旧格式会结合任务、轮次、收件人或原生完成项交叉核验，证据不足时跳过。 |
| `invalid_compression`、`invalid_jsonl`、`invalid_rollout_record`、`empty_session` | 分别检查压缩帧、JSON 行、记录结构和内容是否为空。 |
| `session_id_mismatch`、`invalid_codex_header`、`author_conflict`、`invalid_retained_answer` | 会话身份、头部、发言人或答复来源未通过校验。 |
| `session_scan_failed`、`session_io_error`、`capture_config_error` | 分别检查会话发现、文件读取和项目采集配置。 |
| `parse_failed`、`unreadable_session` | 其余解析或读取错误，不据此判断文件损坏。 |

## 按知识回读原文

v0.5.3 新保存的知识只有正文，不会产生来源游标。对于旧库，在 `mode="auto"` 下，带有对话引用的知识可返回 `source_cursor`。当需要核对该条知识的出处时，保持查询、范围、上下文和数据目录不变。例如，已选中某条 `item` 后可以这样读取。

```python
if item.get("source_cursor"):
    evidence = search(query, mode="auto", detail="full", read_cursor=item["source_cursor"])
    for turn in evidence.get("original", []):
        print(turn["time"], turn["origin"], turn["messages"])
```

`read_cursor` 字段用于读完整知识正文或历史摘要所在的整轮，`source_cursor` 字段用于回读这条知识引用的 Codex 对话。只从本机当前允许读取的会话和归档中核对来源。回读时验证当前知识、来源版本、引用内容和轮次。仅返回可唯一定位的原话和回答。知识或查询变化时游标可能失效，请重新检索。来源缺失、被排除、已改变或无法定位时，`unavailable` 给出未读到的引用数，部分可读时仍返回已核实的轮次。需要其他对话或后续更正时，可另用 `mode="history"` 搜索。原文回读按整轮返回，长对话可能明显增加上下文用量。

在主会话中，Codex 有时会在同一任务里插入一条只含环境信息的消息，导致后面的回答被分到另一段。只有常规匹配没有命中时，回读才会补查原生任务和消息记录。确认提问和后续回答完整归属于同一任务后，返回这一轮的问答，省略环境信息。多个候选或归属证据不足时仍标记为无法回读。

## 查知识

知识检索和项目通读从同一份 SQLite 当前知识库只读获取条目及来源。检索不初始化原文库、台账和派生索引，不写入反馈。后台和 MCP 调用保留自己的反馈记录。新目录没有知识时返回 `empty`，仅有旧版 JSON 需要迁移或数据库不可读时返回 `unavailable`。

检索优先保留标题和完整正文的精确匹配。自然语言问题可用不同位置的中文词组找回候选。配置了本地语义模型时，相关自然语言问题也使用语义匹配。中文自然提问可用标题和正文中独立出现的线索补充匹配。已有内容命中时，项目名和多级主题路径也可参与词法排序。启用语义检索后，标题与主题路径额外编码一次，与全文共同参与匹配。融合排序看两路名次以及语义相似度，两路首位归属同一项目时也会略微提高该项目其他候选的排名。检索范围不随此调整而改变。

对于语义相似度较低的候选，检索会再看标题、问题线索和同项目的其他命中。中文问题包含多个分句时，如果第一条结果只回答了其中一部分，检索还会从同项目已读取的知识中查找能补充答案的条目。优先参考共同出现的少见词组或标识符，最多补入或提前一条。这个步骤无需 Agent 再次搜索，也不改变原有的单页预算。相关条目可能只覆盖部分条件，回答前仍需核对正文。

从 0.0.1 升级时，请移除 `search()` 的 `include_weak` 参数，更新宿主里的 Search Skill，并用原问题重新查询。从 `v0.4.1` 升级到 `v0.4.2` 后可以使用 `mode` 参数和来源回读，请同步更新两份 Skill。需要查看更多候选时，按返回的 `continuation.arguments` 翻页。旧版游标不要跨版本使用。

排序后折叠重复结果。中文单问中，相邻候选命中相同的多个要点时，优先呈现能在同一句中覆盖更多要点的条目。复合问题的排序和分问提示共用一次拆问。长问题的默认结果可在同一页直接提供短正文和带读取游标的长文片段。按条检查 `statement` 是否存在即可判断是否已读到完整正文。结果较长时，Agent 按返回的位置继续读取完整正文，核对适用条件，在答复中标明缺乏正文支持的部分。

用户要通读项目或批量核对同项目的问题时，使用 [项目阅读](../../harness_mem/search/project.py)。`list_projects()` 列出当前库的项目，`read_project(项目名)` 按主题顺序返回整条知识。默认每页以 24,000 个紧凑序列化字符为目标，单条超长时完整交付。可按主题路径前缀筛选。续读校验项目、主题和内容，出现变更须重读。来源在每页单独列出，条目按从 1 开始的编号引用。报告标明发言人和所属会话时间，`account_only` 仅表示原说话人的陈述。一次查询不创建第二份长期知识库。

调用方式和分页规则见 [Search Skill](../../.agents/skills/search-chat-history-and-recall-past-decisions/SKILL.md)。覆盖范围见 [跨项目读取测试](../../code/tests/test_global_memory_defaults.py) 和 [匹配与排序测试](../../code/tests/test_current_knowledge_relevance.py)。
