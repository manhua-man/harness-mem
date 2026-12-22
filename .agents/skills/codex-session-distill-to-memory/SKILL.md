---
name: codex-session-distill-to-memory
description: 整理 Codex 等宿主中已结束的原始会话，把今后会用到的决定、理由、条件和例外保存到 harness-mem。用户说“整理上次对话”“把这次讨论记下来”、要求纠正旧决定或接着整理时使用。已有记忆的去重合并另行处理。
---

# Distill

用户说明整理范围，当前 Agent 阅读原文、提炼并保存最终知识。运行时负责定位引文、检查版本、写入和回读。

## 读取

在安装了本包的 Python 环境中使用 `from harness_mem.distill import Distill` 和 `d = Distill()`。用 `d.sessions(project_root=项目绝对路径)` 盘点，跨项目时省略项目参数。泛指上次对话时先看 `batch_continuation`。按宿主、时间和主题选择 `sessions` 中的行，必要时用 `d.source(行)` 辨认。仍有歧义时请用户按主题区分。

用 `p = d.open(sessions=选中的行列表)` 打开，记下 `batch_id`。阅读 `p["text"]` 和 `related` 中的旧知识。若 `last` 为假，读完这页再调用 `p = d.advance(p, note=可选阅读笔记)`。中断后用 `d.open(batch_id=原批次)` 返回未读页，已读笔记在 `reading_notes`。跨进程可传入 `p["page"]`。翻页进度只能表示程序读取了内容，语义判断由你完成。

## 整理与保存

读到最后一次纠正，按下次会用到的语言命名。把同一决定的理由、适用条件、例外和反例写在一起。能独立更新的结论可以分条。长会话注意话题切换，区分临时配置与持续需求、用户决定与助手建议、已采纳与待定方向。Codex 语音交接读 `input`，转写中的助手发言归助手。

来源项目由会话确定，知识归属按内容判断。跨项目时在条目中写 `owner`，明确通用的要求可归入「全局协作」。用 `d.find(p, 关键词, where="knowledge")` 查同项目旧知识，也可用 `from harness_mem.search import read_project` 和 `read_project(归属项目名)` 通读目标项目。按需复用已有 `topic` 路径。

将核实后的最终知识一次交给 `save`。只需提交实际保留的内容，例子中的引文必须替换成当前会话原话。

```python
result = d.save(p, [
    {"title": "什么时候可以导出报告",
     "text": "导出报告前须得到用户确认。",
     "quote": {"user": "经我确认后再导出报告"}}
], outcome="确定了报告导出条件。")
```

原样摘录可省略 `quote`，改写时给一段或多段原话，引用可跨轮。助手报告只支持当时的记述，保留能指导后续工作的经验和当时范围。当前文件事实用 `{"file": 项目内相对路径, "quote": 文件原文}` 在原项目单独保存。

一次性信息写进 `outcome` 或 `session_notes=[...]`，未完成事项用 `pending=[...]`，分歧用 `conflicts=[...]`。只有会话总结时用 `d.save(p, [], outcome=本场结论)`。若页面有 `legacy_review`，沿用其中的 `notes` 和原 `decisions` 接续旧批次，缺少原决定时根据 `legacy_review.candidates` 的来源和归属核实后处理。

## 只在需要时补证或处理冲突

- `d.find(p, 原话)` 查上下文。重句可加长引文或用 `{"user": 原话}`、`{"assistant": 原话, "near": 同一消息里的另一段原话}`。要追溯关键条件或未决状态，可在引文对象中用 `for` 或 `open` 指向正文里的对应短语。
- 核对 Codex 的真实操作用 `d.find(p, 关键词, where="tools")` 查成对的调用与返回。把 `{"result": 返回原话, "for": 正文中的对应短语}` 加入引文列表，保留对应对话引文。多处匹配时补 `call` 片段或取所选结果的 `choice`。查找有 `more` 时用作下一次的 `offset`。
- 遇到 `needs_review` 查看 `issues`，修正后重交整组。相同知识可自动确认。遇到近似或同名知识，对照完整旧文。各自有独立用途时用 `keep_both=True`。确认同一主题、保留了仍适用的含义后，才加 `replace`（旧条目的 `choice`）和 `why`（改动理由）。旧文变化后重新判断。

## 交付

检查 `success`、实际知识变更、会话笔记和待办。回读确认写入结果，内容完整性仍须对照原意判断。用户要清单时列项目、主题和正文，要求比较时再列差异。失败时说明影响及能否继续。提交响应丢失时用相同页和内容重试。

再次 `open` 原批次处理下一场，直到返回批次结果。暂停或恢复时给 `open` 传 `pause=True` 或 `continue_batch=True`。原文清理另行预览 `d.cleanup(批次)`，仅在用户明确授权相应物理删除后才传 `apply=True`。
