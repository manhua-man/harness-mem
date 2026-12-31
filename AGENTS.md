# AGENTS.md · 项目事实

harness-mem 给宿主 Agent 提供两项本地能力。项目版本与构建依赖见 [pyproject.toml](pyproject.toml)。宿主读取两份 Skill，并在能导入本包的 Python 环境中执行操作。

| 用户意图 | 宿主入口 | Python 入口 |
| --- | --- | --- |
| 整理完结对话、继续中断的阅读 | [`codex-session-distill-to-memory`](.agents/skills/codex-session-distill-to-memory/SKILL.md) | [Distill](harness_mem/distill.py) |
| 找回当前知识或历史原话 | [`search-chat-history-and-recall-past-decisions`](.agents/skills/search-chat-history-and-recall-past-decisions/SKILL.md) | [search](harness_mem/search/__init__.py)、[知识来源回读](harness_mem/search/sources.py)、[Codex 会话原文](harness_mem/search/history.py)、[read_project 和 list_projects](harness_mem/search/project.py) |

## 运行时归属

- [会话适配](harness_mem/adapters) 读取宿主原生会话。[批次](harness_mem/commands/knowledge_pages.py) 负责版本核对和旧分页接续，[临时整理包](harness_mem/commands/knowledge_packet.py) 提取候选并支持分段续读。[复审](harness_mem/commands/knowledge_gate.py) 核对覆盖和允许提交的版本，[内容检查](harness_mem/commands/claim_integrity.py) 核对工具返回、撤回和临时信息。[漏项检查](harness_mem/commands/knowledge_points.py) 独立对照原话和实际提交，[查漏问题](harness_mem/commands/knowledge_questions.py) 定位用户选择与技术依据，[独立复审](harness_mem/commands/knowledge_second_review.py) 核对实际提交子集，[跨会话变更](harness_mem/commands/knowledge_supersession.py) 识别需要人工核对的冲突。[存量复核](harness_mem/commands/knowledge_library.py) 按归属检查当前版本及可逆降级。[提交](harness_mem/commands/knowledge_writer.py) 共用提交前复审与写入时的查重判断，并从数据库核实写入结果，[进度](harness_mem/commands/knowledge_progress.py) 记录批次范围与完成凭据。[批量入口](harness_mem/batch/agent.py) 和手工整理共用 Distill。[旧批次](harness_mem/commands/knowledge_legacy.py) 仅接续已存在的任务。测试必须从正式 Distill 进入，历史夹具可以预置旧格式。
- 知识检索和通读只读访问当前知识，通过[文件时效检查](harness_mem/knowledge_freshness.py) 暂时排除已失效的项目文件事实。来源回读仅适用于旧库。[检索排序](harness_mem/read_knowledge.py) 负责匹配与去重。验收时指定隔离的宿主和存储目录，避免触碰真实数据。
- [原生扩展](code/crates/harness_mem_core_rs) 由 Maturin 构建。后台执行、历史维护和宿主 Hook 另有内部代码。上述两份 Skill 直接使用本地运行时。

## 开发和部署

在仓库根目录和目标 Python 虚拟环境中，维护者可用 `python -m pip install ".[dev]"` 安装本地源码和开发依赖；从源码构建需要 Rust 与平台编译工具链。宿主需要同时能发现 Skill 和导入 Python 包。wheel 与 sdist 随包携带两份 Skill，宿主的 Skill 搜索路径按实际集成配置。

运行 `python -m pytest -q code/tests/test_knowledge_only_distill.py code/tests/test_knowledge_public_regressions.py code/tests/test_review_coverage.py code/tests/test_codex_batch_queue.py code/tests/test_global_memory_defaults.py code/tests/test_search_history.py code/tests/test_distill_archive_discovery.py code/tests/test_distill_identity_reopen.py code/tests/test_distill_inventory_recheck.py code/tests/test_distill_redundancy.py code/tests/test_distill_final_review.py code/tests/test_distill_claim_integrity.py code/tests/test_distill_chunk_review.py code/tests/test_distill_freshness.py code/tests/test_distill_promotion_gate.py code/tests/test_distill_omissions.py code/tests/test_distill_evidence_recheck.py code/tests/test_distill_supersession.py code/tests/test_distill_quoted_context.py code/tests/test_distill_conversational_review.py code/tests/test_distill_scoped_evidence.py code/tests/test_distill_read_efficiency.py code/tests/test_distill_value_review.py code/tests/test_distill_second_review.py code/tests/test_distill_library_review.py code/tests/test_distill_adoption.py` 检查手工整理、全项目检索与原文检索。手动验证原文检索时，请分别隔离 `CODEX_HOME` 和 `HARNESS_MEM_DATA_DIR`。[CI](.github/workflows/public-smoke.yml) 记录构建与回归命令，[结果合同](.codex/outcomes.json) 维护运行探针。用户步骤见 [README](README.md)，协作与体验约定见 [CLAUDE.md](CLAUDE.md) 和 [DESIGN.md](DESIGN.md)。

## 迭代记录

[harness-mem 演进与决策记录](docs/iteration/harness-mem-evolution.md)

- 迭代前阅读与当前任务相关的历史章节，确认已有基线、过去的取舍和未解决问题。
- 如果重新采用曾经放弃的方案，说明哪些前提或证据发生了变化。
- 迭代结束后，由主线程根据实际结果更新相关记录，并核对数据和证据来源。
