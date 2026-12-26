# AGENTS.md · 项目事实

harness-mem 给宿主 Agent 提供两项本地能力。项目版本与构建依赖见 [pyproject.toml](pyproject.toml)。宿主读取两份 Skill，并在能导入本包的 Python 环境中执行操作。

| 用户意图 | 宿主入口 | Python 入口 |
| --- | --- | --- |
| 整理完结对话、继续中断的阅读 | [`codex-session-distill-to-memory`](.agents/skills/codex-session-distill-to-memory/SKILL.md) | [Distill](harness_mem/distill.py) |
| 找回当前知识或历史原话 | [`search-chat-history-and-recall-past-decisions`](.agents/skills/search-chat-history-and-recall-past-decisions/SKILL.md) | [search](harness_mem/search/__init__.py)、[知识来源回读](harness_mem/search/sources.py)、[Codex 会话原文](harness_mem/search/history.py)、[read_project 和 list_projects](harness_mem/search/project.py) |

## 运行时归属

- [会话适配](harness_mem/adapters) 读取宿主来源。[手工批次](harness_mem/commands/manual_distill.py) 绑定来源版本和阅读进度。Agent 通过 [手工保存](harness_mem/commands/manual_notes.py) 一次提交最终知识、笔记和待办。运行时核对引文和版本，通过[知识存储](harness_mem/storage/knowledge_store.py)提交并回读。
- 知识检索和项目通读只读访问 SQLite 当前知识。按引用回读时可查本地台账确定会话身份，并按历史检索相同的策略核验本机 Codex 原文。[检索排序](harness_mem/read_knowledge.py) 负责匹配与去重。[本地操作绑定](harness_mem/agent_runtime.py) 管理手工整理的存储生命周期。默认数据目录由 [LocalMemoryBackend](harness_mem/storage/local_memory_backend.py) 所在模块解析，验收时指定隔离目录。
- [原生扩展](code/crates/harness_mem_core_rs) 由 Maturin 构建。后台执行、历史维护和宿主 Hook 另有内部代码。上述两份 Skill 直接使用本地运行时。

## 开发和部署

在仓库根目录和目标 Python 虚拟环境中，维护者可用 `python -m pip install ".[dev]"` 安装本地源码和开发依赖；从源码构建需要 Rust 与平台编译工具链。宿主需要同时能发现 Skill 和导入 Python 包。wheel 与 sdist 随包携带两份 Skill，宿主的 Skill 搜索路径按实际集成配置。

运行 `python -m pytest -q code/tests/test_agent_manual_distill.py code/tests/test_global_memory_defaults.py code/tests/test_search_history.py` 检查手工整理、全项目检索与原文检索。手动验证原文检索时，请分别隔离 `CODEX_HOME` 和 `HARNESS_MEM_DATA_DIR`。[CI](.github/workflows/public-smoke.yml) 记录构建与回归命令，[结果合同](.codex/outcomes.json) 维护运行探针。用户步骤见 [README](README.md)，协作与体验约定见 [CLAUDE.md](CLAUDE.md) 和 [DESIGN.md](DESIGN.md)。

## 迭代记录

[harness-mem 演进与决策记录](docs/iteration/harness-mem-evolution.md)

- 迭代前阅读与当前任务相关的历史章节，确认已有基线、过去的取舍和未解决问题。
- 如果重新采用曾经放弃的方案，说明哪些前提或证据发生了变化。
- 迭代结束后，由主线程根据实际结果更新相关记录，并核对数据和证据来源。
