# harness-mem

换个项目、开一场新聊天，也能问起以前的决定。让当前 Agent 把已归档的讨论整理进本机知识库，以后可以直接问当时选了什么、为什么这样选、哪些条件下仍然适用。

| 用户可以这样说 | Agent 会做什么 |
| --- | --- |
| “把上次讨论建筑破坏的对话整理一下。” | **Distill** 找到对应会话，审核候选并按需核对原文，告诉你保存了哪些知识、哪些问题仍待确认。中途暂停后可以接着读。 |
| “普通楼和特殊楼当时为什么要分开处理？” | **Search** 从当前知识中找回相关正文，用原先约定的条件回答。 |
| “之前哪次提到双货币系统？我想看当时的原话。” | **Search** 直接检索本机 Codex 会话及归档，未提炼的对话也能查。 |

手工整理和自动批处理共用 Distill。当前源码默认只整理明确归档的会话，清理原件需要单独授权。OpenCode 只提炼并保留原件。新归档先给 Agent 一份临时整理包，标明省略范围、末轮和可能的更正。长会话按未读区间接续。明确决定单独核对漏项，证据不足的会话可以重开补审。新归档有候选时必须先复审，提交时再次校验，完成后按批读回并列出疑点。单独的助手自述和派工不进入长期知识。只有助手终答的归档也会交给 Agent 审核。若有未通过的条目，已保存内容保留，原件等待复核。新知识保留项目、主题和正文。文件依据另在事务凭据中保存项目相对路径和内容摘要，文件失效时暂不召回。没有保存原文副本或完整台账。旧知识仍可检索。使用时让宿主 Skill 与包版本保持一致。

从 v0.5.0 起，Codex 可以[按批整理已归档会话](docs/features/distill.md#codex-自动批量整理)。启用时自行设置每批场数和最长等待秒数。后台先提炼，再用独立的只读模型上下文复核实际提交的候选，额外调用会消耗模型额度。每批结束后还会检查对应项目的[存量知识](docs/features/distill.md#存量知识复核)，是否降级由获授权的维护者决定。

> **已发布的 v0.5.5 验证范围（不含当前工作区改动）**　32 场会话、48 题的独立盲评中，组合版答全 31 题，实验原型 29 题，简化版 28 题。组合版的提炼成本较高。该样本与早期 128 题基准不同。详见[评测记录](docs/iteration/harness-mem-evolution.md)。

## 跨项目和跨宿主使用

本地 Python 包 `harness_mem` 提供整理和检索能力。默认知识库位于当前用户的 `~/.harness-mem/data`，Search 默认跨项目读取。不同 Agent 或 Python 程序只要使用同一数据目录，就能检索同一份已整理的知识。

聊天里的 Agent 需要能发现随包提供的 [`codex-session-distill-to-memory`](.agents/skills/codex-session-distill-to-memory/SKILL.md) 和 [`search-chat-history-and-recall-past-decisions`](.agents/skills/search-chat-history-and-recall-past-decisions/SKILL.md)，并能调用安装了 `harness_mem` 的 Python。宿主支持用户级 Skill 路径时，接入一次即可在该宿主的各项目中使用。例如，Codex 可以从 `$CODEX_HOME/skills/` 加载两份 Skill。Agent 会结合提问和当前指令决定何时使用它们。

发起整理的 Agent 和产生原对话的工具可以不同。例如，在 Codex 中可以选择本机已归档的 Hermes 会话。可读取的原文格式由[会话适配器](harness_mem/adapters)决定。源码安装与开发入口见 [AGENTS.md](AGENTS.md)。

用户始终和当前 Agent 对话。会话正文、知识和检查点由本地运行时管理。手动整理和检索都由当前 Agent 按需发起。具体行为见 [整理](docs/features/distill.md) 和 [检索](docs/features/search.md)。
