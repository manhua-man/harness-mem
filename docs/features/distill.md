# Distill · 整理已结束的会话

选择要整理的已结束会话。Agent 按原生会话的内容和项目判断哪些信息会影响今后的任务。每条知识单独成文，保留必要条件、数字、例外、用户纠正和验证范围。旧知识只按需查询。保存时不再做二次合并，不附会话编号、原话、引文、证据链接、会话总结或待办。

## 手工整理

使用 [Distill](../../harness_mem/distill.py) 的 `sessions()` 选择原生会话。可按 `clients`、`project_root`、`archived_only` 筛选。下例假设 `rows` 是已选定的会话列表，知识内容仅作格式示例。

```python
from harness_mem.distill import Distill

d = Distill()
page = d.open(sessions=rows)
# 阅读 page["content"]，按本页内容决定要点。没有长期知识时传 notes=[]。
receipt = d.save(page, notes=[{
    "project": "示例项目", "title": "离线导出格式",
    "text": "默认导出为 JSON。仅在合作方使用旧版工具时改为 CSV。"
}])
page = d.open(batch_id=page["batch_id"])
```

每页最多 56,000 字符。重复阅读和保存，直到返回 `status="completed"`。用 `d.find(page, 关键词)` 核对本页，或用 `where="knowledge"` 查已存知识。用原批次号和 `pause=True` 暂停，`continue_batch=True` 恢复。来源变更或不可用时停止该页，重新选择稳定的版本。失去回执后可原样重试。完全相同的项目、标题及正文只写一次。

`store_v2/canonical.sqlite` 保存最终知识及事务元数据。`distill-progress.sqlite` 记录批次与处理位置，未完成时保留重新定位原生会话所需的字段，完成即清空相应定位信息。它不保存对话内容。已启用的批处理队列继续保存事件编号、文件位置和处理状态，用于等待与防重。原始记录仍由宿主管理。新版批次不提供原始文件删除操作。

## 升级边界

安装时不迁移旧数据，不删除旧引用或台账。旧知识可继续检索，旧批次可查询状态。开始新整理请从原生会话重新选择，不要把旧版带引用的写入参数传给新版。旧版回退前先停掉正在处理的任务，旧版无法接续新版页面进度。

## Codex 自动批量整理

这是可选功能。安装或升级不会开启自动写入。需要本地 Codex CLI 支持 SessionEnd、app-server 和动态工具，已登录并且能从 PATH 启动。请用安装了本包的 Python 环境执行。后台会用该 Codex 账号调用模型，发送本批所选会话内容以及 Agent 按需查阅的旧知识并消耗模型额度。

例如，以下设置表示满 5 场即处理，最早一场等到 3600 秒时不足 5 场也处理。两个数都需要指定，示例值可自由更换。

```powershell
python -m harness_mem.batch enable --size 5 --wait-seconds 3600
python -m harness_mem.batch status
```

在 Codex 的 `/hooks` 中核对并信任新注册的 SessionEnd 和 SessionStart 命令。详见 [Codex 钩子](https://developers.openai.com/codex/hooks/)。切换聊天或一次回答结束不会立刻产生 SessionEnd。计时从本机收到主会话结束事件开始，后台繁忙或来源仍在写入时顺延。SessionStart 只唤醒未完成的队列，不向新聊天注入信息。

- `--size` 是每批最多处理的会话数，取正整数。`--wait-seconds` 是最长攒批时间，取非负整数，0 表示不等待。重新执行 enable 可以改动两项设置，等待中的会话保留原入队时间。可选的 `--model` 和 `--effort` 传给 Codex，省略时由 Codex 决定。
- 每个 CODEX_HOME 对应一个队列。启用时绑定当前 HARNESS_MEM_DATA_DIR 或默认库。队列状态放在 CODEX_HOME 下的 `harness-mem-batch` 目录中。启用前的历史不会整库补录。后台仅整理收到结束事件的会话，使用随包提供的 Distill Skill 判断哪些内容需要长期保留。即使没有新知识也会记录处理结果。保留原始会话。
- `status` 显示设置、排队数、失败会话及最近一次处理结果和模型用量。完成数按会话统计。一场可以产生零条或多条知识。进程中断后，下次会话开始或结束时会继续处理。模型失败或来源无法确认时记录失败，排除问题后用 `python -m harness_mem.batch retry` 重新排队。来源还在变化时应等待新的结束事件。
- `python -m harness_mem.batch disable` 移除本功能的钩子并停止领取新批次。已开始的批次会继续完成。队列和知识保留。
