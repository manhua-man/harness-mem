# Distill · 整理已结束的会话

选择要整理的已结束会话。Agent 按原生会话的内容和项目判断哪些信息会影响今后的任务。每条知识单独成文，保留必要条件、数字、例外、用户纠正和验证范围。每场首末页提供最多五条相关旧知识，可按需继续查找。保存时不再做二次合并，不附会话编号、原话、引文、证据链接、会话总结或待办。

## 手工整理

使用 [Distill](../../harness_mem/distill.py) 的 `sessions()` 选择原生会话。可按 `clients`、`project_root`、`archived_only` 筛选。下例假设 `rows` 是已选定的会话列表，知识内容仅作格式示例。

```python
from harness_mem.distill import Distill

d = Distill()
page = d.open(sessions=rows)
# 逐页通读。非末页只记阅读进度，末页核对后续纠正和已有决定。
while page.get("page") and not page["last"]:
    page = d.advance(page)
if page.get("page"):
    receipt = d.save(page, notes=[{
        "title": "导出格式",
        "topic": ["导出", "合作方"],
        "text": "默认导出为 JSON。仅在合作方使用旧版工具时改为 CSV。"
    }])
    if receipt.get("readback_verified"):
        page = d.open(batch_id=page["batch_id"])
```

每页最多 24,000 字符。用 `advance(page, note=...)` 暂存简短阅读要点，结束后清空。用 `d.find(page, 关键词, where="conversation")` 查整场发言，`tools` 查操作，`knowledge` 查当前项目。用返回的 `more` 作为下一次 `offset`。手工可以用相对项目路径核对文件，后台禁止文件参数。整场读完才提交。改写可传临时 `quote` 核对发言人、限定条件和操作，正文不要夹带引文标记。自动检查只能发现部分矛盾，语义判断仍由 Agent 负责。

同一事实再次出现时确认已有条目。使用旧条目的 `choice` 作为 `replace` 并填写 `why` 才能替换。不同条件确需并存可设 `keep_both=True`。同次重复、归属异常、正文多行、引文无法核实都会要求复核。无知识可保存时用 `notes=[]` 和 `outcome` 说明原因。明确提供的结果、会话备注、待办与冲突单独写到数据目录的 `distill-notes/`，不参与检索。知识写入使用 `store_v2/canonical.sqlite`。回执的 `saved` 是实际变更数，`confirmed` 是确认数，重试原请求不会重复计数。

用原批次号和 `pause=True` 暂停，`continue_batch=True` 恢复。共享同一会话的其他批次也须等待。来源变更时重新选择稳定版本。完成后检查对应知识及交接，出现 `needs_verification` 先核对缺失的数据，再用 `retry_failures=True` 复核。进度库 `distill-progress.sqlite` 保存项目绑定、批次、版本摘要与待处理定位信息。自动队列还需要事件编号、文件位置和状态。新版批次不提供原文删除操作。

## 升级边界

安装不迁移数据。仅有旧 JSON 的目录须先显式迁移。旧知识仍可检索，旧批次通过原 `batch_id` 继续。只有旧提名需要 `decisions`。已冻结的旧任务使用原有资料，未打开成员转入纯知识流程。显式替换旧知识时移除失效的旧来源关联。0.5.3 无完成凭据的历史进度不能自动证明成功。重新选择后先核对已有知识。旧版无法接续新版页面进度。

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
