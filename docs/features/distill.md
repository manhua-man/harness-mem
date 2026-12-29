# Distill · 整理已归档的会话

选择要整理的已归档会话。Agent 按原生会话的内容和项目判断哪些信息会影响今后的任务。每条知识单独成文，保留必要条件、数字、例外、用户纠正和验证范围。新归档批次每场提供一份临时整理包（Packet）和同项目旧知识。项目不超过 8 条且标题与正文合计不超过 8,000 字符时全量提供，超过时自动筛选至多 5 条，可继续查找。保存时不再做二次合并，不附会话编号、原话、引文、证据链接、会话总结或待办。

## 手工整理

使用 [Distill](../../harness_mem/distill.py) 的 `sessions()` 选择原生会话。默认只接受宿主明确标记的归档，可按 `clients` 和 `project_root` 筛选。Codex 需核对索引、文件路径、活动锁和关联状态，Cursor 需核对本地归档标记，Hermes 需确认已归档且已结束，OpenCode 需有归档时间且没有未结束的忙碌状态。缺少可靠归档信号的宿主在日常整理时跳过。兼容旧数据的显式手工参数 `archived_only=False` 不授予清理权限。下例假设 `rows` 是已选定的会话列表，知识内容仅作格式示例。

```python
from harness_mem.distill import Distill

d = Distill()
page = d.open(sessions=rows)
if page.get("mode") == "packet":
    # 先看候选和旧知识，有疑问时按发言编号或关键词核查，再提交整场结果。
    print(page["content"], page["related"])
    context = d.find(page, "导出", where="conversation")
    # 假设第 3 条发言中有以下短句。
    receipt = d.save(page, notes=[{
        "title": "导出格式", "m": 3, "quote": "默认导出为 JSON",
        "topic": ["导出", "合作方"],
        "text": "默认导出为 JSON。仅在合作方使用旧版工具时改为 CSV。"
    }])
    if receipt.get("readback_verified"):
        page = d.open(batch_id=page["batch_id"])
```

新归档批次用原始发言顺序编号。U 对应用户角色，A 对应助手角色。子任务中的用户角色可能是派工指令。用户发言保留顺序和编号，长发言展示首尾。程序筛选助手结论、例外、纠正及失败原因，去除重复和部分进度消息。省略号表示节选，缺号表示未展示。候选不证明知识成立，也不能据此断定原文没有其他限制。Packet 只在内存中构造，知识库不保存该材料。

`d.read(page, 4, 9)` 可连续回看，单次最多 8 段，超出时从 `next_start` 继续。关键词查找也返回相邻发言。`d.find(page, "12", where="message")` 按编号读取第 12 条发言，每次最多返回 3,500 个字符。缺号也能读取。用 `d.find(page, 关键词, where="conversation")` 查整场发言，`tools` 查操作，`knowledge` 查当前项目。用返回的 `more` 作为下一次 `offset`。手工可以用相对项目路径核对文件，后台禁止文件参数。审核后整场一次提交，无需翻完原文。旧分页批次保留每页 24,000 字符的约定，用 `advance(page, note=...)` 续读到末页。每条附发言编号 `m` 和临时短句 `quote`。原句唯一时允许纠正编号，存在多个匹配时须指定正确编号。原文直接作为正文时可以省略引文。普通会话由 Agent 判断数字、条件、授权、适用范围和后续纠正，程序核对角色和引文位置，不对语义相似度作强制裁决。结构化操作和文件证据另行核验。

默认只能保存到会话所属项目。手工整理确获跨项目授权时，可在 `save` 中用 `allowed_owners` 列出额外项目，并用条目的 `owner` 指定归属。后台工具不接受额外归属。

同一正文再次出现时确认已有条目。更新用最新 `choice` 作为 `replace`。同名或直接引用旧正文时，核对后替换、确认或明确 `keep_both=True`。同一次提交的有效条目在一个事务内写入 `store_v2/canonical.sqlite`，重开数据库核实归属和版本。`saved` 统计本次实际变更，`confirmed` 统计确认数。全部未通过时返回 `needs_review`。部分成功时 `status="pending"`，按 `issues` 的序号核查，重新打开原批次，仅补交未通过的条目。已提交结果通过版本和请求摘要防止重复。无法恢复时保留原件。无知识可保存传 `notes=[]` 和 `outcome`，单独的跳过说明不落盘。显式交接 `session_notes`、待办 `pending` 和冲突 `conflicts` 独立保存，后两者阻止清理。提炼结束后可另用 Search 检查实际召回。

用原批次号和 `pause=True` 暂停，`continue_batch=True` 恢复。共享同一会话的其他批次也须等待。来源变更时重新选择稳定版本。完成后检查对应知识及交接，出现 `needs_verification` 先核对缺失的数据，再用 `retry_failures=True` 复核。进度库 `distill-progress.sqlite` 保存项目绑定、批次、版本摘要与待处理定位信息。自动队列还需要事件编号、文件位置和状态。默认保留原件。

## 升级边界

安装不迁移数据。仅有旧 JSON 的目录须先显式迁移。旧知识仍可检索，旧批次通过原 `batch_id` 继续。只有旧提名需要 `decisions`。已冻结的旧任务使用原有资料，未打开成员转入纯知识流程。显式替换旧知识时移除失效的旧来源关联。0.5.3 无完成凭据的历史进度不能自动证明成功。重新选择后先核对已有知识。旧版无法接续新版页面进度。

## 授权清理本地归档

普通整理只写知识和进度。仅在已明确授权清理对应原件时，完成批次后用 `d.cleanup(batch_id)` 预览，核对范围，再调用 `d.cleanup(batch_id, apply=True)`。显式选择 `Distill(auto_cleanup=True)` 时，手工调用 `open(batch_id=...)` 取得已核验的完成结果会触发清理。只调用 `save` 不触发。结果中的 `retained` 表示该原件保留，不能据此重写已经成功提交的知识。

- 仅支持核验过的 Codex 本地 JSONL 和配套索引、单一本地 Cursor 库、Hermes 状态库及能证明内容重复的伴随文件。OpenCode 只提炼，显式请求删除也返回 `opencode_distill_only`。版本结构未知、文件归属不明、存在关联冲突、内容变化、撤销归档或仍有待办时保留原件。
- 在原生写事务内再次检查归档和版本。清理已获得写锁并提交后，较晚到达的撤销请求可能失败。请以宿主实际返回和重启后的状态为准。清理不回滚已保存的知识。
- 中断后用 `d.cleanup()` 查看未完成的授权，用 `d.cleanup(apply=True)` 仅恢复这些操作。重新核对未提交任务，已提交任务只做收尾。核验通过后移除临时快照、操作记录及不再被引用的进度。用户指定的备注单独保留。
- 清除的是宿主有效记录和核准的本地文件。数据库空闲页、WAL 或外部备份可能仍含旧字节。不会自动压缩或覆写共享数据库。

## Codex 自动批量整理

这是可选功能。安装或升级不会开启自动写入。需要本地 Codex CLI 支持 SessionEnd、app-server 和动态工具，已登录并且能从 PATH 启动。请用安装了本包的 Python 环境执行。后台会用该 Codex 账号调用模型，发送本批所选会话内容以及 Agent 按需查阅的旧知识并消耗模型额度。

例如，以下设置表示满 5 场即处理，最早一场等到 3600 秒时不足 5 场也处理。两个数都需要指定，示例值可自由更换。

```powershell
python -m harness_mem.batch enable --size 5 --wait-seconds 3600
python -m harness_mem.batch status
```

在 Codex 的 `/hooks` 中核对并信任新注册的 SessionEnd 和 SessionStart 命令。详见 [Codex 钩子](https://developers.openai.com/codex/hooks/)。切换聊天或一次回答结束不会立刻产生 SessionEnd。计时从本机收到会话结束事件开始，后台繁忙或来源仍在写入时顺延。未确认归档的事件进入 `waiting_archive`，后续 SessionStart、SessionEnd 或手工 retry 时重新核对。没有轮询整个设备。

- `--size` 是每批最多处理的会话数，取正整数。`--wait-seconds` 是最长攒批时间，取非负整数，0 表示不等待。重新执行 enable 可以改动两项设置，等待中的会话保留原入队时间。可选的 `--model` 和 `--effort` 传给 Codex，省略时由 Codex 决定。
- 每个 CODEX_HOME 对应一个队列。启用时绑定当前 HARNESS_MEM_DATA_DIR 或默认库。队列状态放在 CODEX_HOME 下的 `harness-mem-batch` 目录中。启用前的历史不会整库补录。后台仅整理收到结束事件的会话，使用随包提供的 Distill Skill 判断哪些内容需要长期保留。即使没有新知识也会记录处理结果。默认保留原始会话。只有在明确授权后，才在 enable 命令中附加 `--cleanup`。重新执行 enable 时省略该开关即可关闭后续自动清理。
- `status` 显示设置、排队数、失败会话及最近一次处理结果和模型用量。完成数按会话统计。一场可以产生零条或多条知识。进程中断后，下次会话开始或结束时会继续处理。模型失败或来源无法确认时记录失败，排除问题后用 `python -m harness_mem.batch retry` 重新排队。来源还在变化时应等待新的结束事件。
- `python -m harness_mem.batch disable` 移除本功能的钩子并停止领取新批次。已开始的批次会继续完成。队列和知识保留。
