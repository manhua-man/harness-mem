# Distill · 整理已归档的会话

选择要整理的已归档会话。Agent 按原生会话的内容和项目判断哪些信息会影响今后的任务。每条知识单独成文，保留必要条件、数字、例外、用户纠正和验证范围。新归档批次每场提供一份临时整理包（Packet）和同项目旧知识。项目不超过 8 条且标题与正文合计不超过 8,000 字符时全量提供，超过时自动筛选至多 5 条，可继续查找。保存时不再做二次合并，不附会话编号、原话、引文、证据链接、会话总结或待办。

## 手工整理

使用 [Distill](../../harness_mem/distill.py) 的 `sessions()` 选择原生会话。默认只接受宿主明确标记的归档，可按 `clients` 和 `project_root` 筛选。`hosts` 按宿主列出可归属的会话数、处理状态和异常计数。`archive_supported=False` 表示没有可靠的归档筛选依据。支持筛选且结果为零时，再看 `issues` 区分空清单、缺失原件、关系暂缓和扫描失败。Codex 使用版本号最高的本机状态库，核对归档路径、文件头、活动锁和关联状态。双编号续写及 JSONL、Zstandard 压缩文件均可识别。关联双方都已归档且没有写入锁时，即便关系仍为 open，也允许读取。关联另一端仍未归档、来源冲突或缺少原件时，查看清单的 `issues` 和计数。全机清单还列出因另一端未归档而暂缓的会话编号。旧副本与索引原件同号时只读索引指向的唯一版本。有关联或歧义的原件不能因此获得清理权限。Cursor 需核对本地归档标记，Hermes 需确认已归档且已结束，OpenCode 需有归档时间且没有未结束的忙碌状态。缺少可靠归档信号的宿主在日常整理时跳过。兼容旧数据的显式手工参数 `archived_only=False` 不授予清理权限。下例假设 `rows` 是已选定的会话列表，知识内容仅作格式示例。

```python
from harness_mem.distill import Distill

d = Distill()
page = d.open(sessions=rows)
if page.get("mode") == "packet":
    # 先看候选和旧知识，有疑问时按发言编号或关键词核查，再提交整场结果。
    print(page["content"], page["related"])
    audit = page["audit"]
    while audit["pending_chars"]:
        part = d.chunk(page)
        print(part["messages"])
        audit = part["audit"]
    context = d.find(page, "导出", where="conversation")
    # 假设第 3 条发言中有以下短句。
    notes = [{
        "title": "导出格式", "m": 3, "quote": "默认导出为 JSON",
        "topic": ["导出", "合作方"], "why": "确定不同合作方应选择的文件格式。",
        "text": "默认导出为 JSON"
    }]
    check = d.review(page, notes)
    if check["ready"] and not check["uncovered"]:
        receipt = d.save(page, notes)
        if receipt.get("readback_verified"):
            page = d.open(batch_id=page["batch_id"])
    else:
        print(check.get("issues"), check.get("uncovered"))
```

新归档批次用原始发言顺序编号。U 对应用户角色，A 对应助手角色。子任务中的用户角色可能是派工指令。用户发言保留顺序和编号，长发言展示首尾。程序筛选助手结论、例外、纠正及失败原因，去除重复和部分进度消息。省略号表示节选，缺号表示未展示。候选不证明知识成立，也不能据此断定原文没有其他限制。Packet 只在内存中构造，知识库不保存该材料。

手工首屏 `content` 最多 13,000 字符。`audit.coverage` 描述首屏节选，剩余量看最新一次返回的 `audit.pending_chars`。所有用户发言以及入选的助手回答、纠正和重要说明中，首屏未展示的部分都需补读。`d.chunk(page)` 每次按顺序返回至多 8 段、合计至多 12,000 字符，保留发言编号和段内偏移。编号回读、连续回读和关键词上下文只计实际返回的区间，重复读取不重复计数。中断后用原批次号重开。还有缺口时复审和跳过都会返回 `needs_review`。覆盖记录只能证明程序提供了这些文字，理解与取舍由 Agent 负责。

后台队列打开会话时，若有效发言和编号合计不超过 26,000 字符，按顺序一次提供完整内容，并返回 `expanded=true`。超出上限时沿用首屏节选，再按未读区间补读，每次最多 128 段、24,000 个正文字符。后台完整页和手工节选分别校验，不能在未读的手工页上自行标为已读。

`d.read(page, 4, 9)` 可连续回看，单次最多 8 段，超出时从 `next_start` 继续。关键词查找也返回相邻发言。`d.find(page, "12", where="message")` 按编号读取第 12 条发言，每次最多返回 3,500 个字符。缺号也能读取。用 `d.find(page, 关键词, where="conversation")` 查整场发言，`tools` 查操作，`knowledge` 查当前项目。用返回的 `more` 作为下一次 `offset`。手工可以用相对项目路径核对文件，后台禁止文件参数。补读并复审后整场一次提交。旧分页批次保留每页 24,000 字符的约定，用 `advance(page, note=...)` 续读到末页。每条附发言编号 `m` 和临时短句 `quote`。原句唯一时允许纠正编号，存在多个匹配时须指定正确编号。原文直接作为正文时可以省略引文。

## 检查漏项

打开页面时，`review_questions` 给出可继续核实的问题。每次最多 12 项。用 `d.questions(page, offset=more)` 继续，按 `message`、`start` 和 `end` 定位相应原文，`context_message` 指向可能被选中的助手方案。问题覆盖用户的选择、修订和条件，也包括助手给出的根因、实现改动和未验证环节。翻看问题不会增加原文阅读进度，也不会自动批准知识。

`review_points` 独立标出用户发言中可能要长期保留的决定，例如以后如何处理、明确默认值和必须遵守的条件。每项含版本内的 `id`、发言编号 `message` 和脱敏后字符区间 `[start, end)`。它们是核对提示，不能代替对整场内容的判断。派工和助手回复不能据此变成用户决定。原文回看仍可阅读引用。核对用户决定时会排除 Markdown 引用行和可识别的附件说明。带粘贴文件标记的发言中，和前文助手答复重复的句子也会排除。普通发言中整段转贴的多句助手答复按同样原则处理。单独新写的确认可以举证。改写转述和未标明的单句引用仍需 Agent 复核。

口语中表达选择、排除、修正或验收要求的发言另见 `decision_hints`。`message` 是原发言编号，`cues` 记录各类线索的首次出现位置。`review` 返回的 `unaddressed_messages` 提示哪些发言尚未被通过的候选引用。两者用于查漏，不能单靠匹配或缺少某种措辞判定应当入库，也无需逐条填跳过理由。仍要拆开同一发言中的多个主题，分清本人决定、转贴和试探性建议。

`review` 返回的 `ready` 只表示送审候选通过。还需查看 `uncovered`。保存时按实际提交的条目重新计算，漏提、只交部分、已审后全部丢弃或直接写“无新增”时，有未处理项就返回 `needs_review`，并列出相应编号。原文中未命中提示的已审候选也会按候选编号核对。补提时一次复审本次要保存的完整列表。

确定属于重复、临时安排、证据不足、已被替代、超出范围或误识别时，在保存的 `dispositions` 里将相应编号映射为 `duplicate`、`transient`、`unverified`、`superseded`、`out_of_scope` 或 `not_applicable`。例如，旧要求已被新要求明确替代，可传 `d.save(page, notes, dispositions={old_id: "superseded"})`。只有证据不足可整场暂缓，仍保留待核实状态。复审汇总的 `points` 给出各类计数，`check` 的 `decisions` 列出各场逐项结论。

## 证据和终审

复审会按候选及其引用的决定检查临时安排、试用、单次交付和阶段目标。明确仅限当轮的操作禁令，以及用户要求先审查同一对象并暂缓修改后再次重申的短指令，不能直接当作长期规则。要求确认操作后的默认值时，回看最初选型及其适用入口，保留原有的核对要求。`reuse_check` 提供复核问题，`ANSWERED` 仅表示证据等检查通过。手工保存时明确选取仍影响后续工作的原稿，跳过项按 `uncovered` 说明去向。批次完成后，`check` 还会根据当前标题及正文标记 `possible_transient`，便于重新核对旧条目。不会自动隐藏或删除存量知识。

`audit` 给出覆盖情况、最后用户和助手发言的编号、近期纠正以及末次请求是否仍无回答。用原文核对节选中省略的条件。只有助手终答时，归档进入 `assistant_only` 复核，既不把宿主上下文当用户需求，也不自动确认助手所述。此时只能用所属项目文件独立验证，或放弃晋升。没有可保留对话或终答的空草稿仍可自动跳过。

新归档的非空提交必须先用 `d.review(page, notes)`，后台使用同名工具。查看 `checks`、`issues` 和 `ready`。`candidate_id` 按会话版本、归属和规范化正文确定，改顺序或修正引文后仍能对照。`verdict` 区分通过、证据不足、矛盾、过期、不适用和疑似重复。只提交本次复审通过的 `ANSWERED` 条目，可以调整顺序或选取子集。改动条目任何字段、批次或授权范围后须重新复审。复审只记录摘要和结论，不写知识或推进页码。保存会重新打开原件，检查引文、说话人、数值和条件变化、更正线索、重复和目标版本，不能以早先的复审代替。改写用户决定需在 `why` 中说明未来用途。助手报告、派工、临时确认和候选意向无法单独证明长期事实。核实当前文件用 `quote={"file":"docs/policy.md","quote":"文件中的原句"}`。执行证据须同时提供结论与对应的调用和结果，字段见随包整理技能。核对返回上下文、数值与单位、目标对象、成败和每条断言的支持范围。不能用无关命令或仅有退出码的记录证明结论。检查下一条用户发言时会跨过助手回复，保留短句撤回和明确更换选项的线索。孤立寒暄、单次验收状态和临时安排缺少长期用途。以引文所指的要求为单位核对标题、格式、技术标识、数值与单位。附带的文件编号和独立并列事项不会自动成为当前要求的数值条件。保留同一动作的否定、前置条件、上下限、例外和后文纠正，不靠截掉条件取得通过。程序只能识别部分语义冲突，Agent 仍需审查结论本身。

项目文件证据在本地写入事务凭据中保存相对路径和绑定项目的内容摘要，不另存原文。文件内容改变、丢失或无法核验时，Search 和项目通读暂时隐藏该知识，清理也会保留相应原件。`d.check(batch_id)` 分别标出 `stale_file`、`missing_file`、`unverified_file`。重新核实现行事实后，可在整理新材料时用原条目的 `choice` 作 `replace`。即使正文不变也要更新失效依据。没有文件凭据的旧知识不做此项自动判断。

每次取回完成结果时，`d.open(batch_id=...)` 会重新读取已提交版本。`review_summary` 分列会话、知识变更、覆盖类型、候选结论、跳过原因和疑点。`review_status` 为 `needs_attention` 时需核对疑点，`passed` 表示程序检查没有发现这些问题。`readback_verified` 仅表示持久化读回成功。手工运行 `d.check(batch_id)` 查看 `entries` 当前正文、历史记述、版本替换、可能重复等提示，以及按场列出的 `decisions`。手工全机批次可跨归属提示相似标题。若用户要求全机复审，分项目打开过的批次可以显式传 `cross_project=True`。提示只供复核，不自动合并或删除。手工项目内提交和后台处理均不向 Agent 公开其他项目的候选。

默认只能保存到会话所属项目。手工整理确获跨项目授权时，可在 `review` 和 `save` 中用 `allowed_owners` 列出额外项目，并用条目的 `owner` 指定归属。后台工具不接受额外归属。

同一正文再次出现时确认已有条目。遇到同一项目跨会话明确替代旧决定，即使标题已变，也要对照撤回对象和主题判断。程序发现冲突时会给出旧条目的选择，禁止用 `keep_both` 绕过明确矛盾。按原文日期核对先后，不能按整理顺序直接覆盖。`check` 会为发现的既有冲突标出 `possible_conflict`，不会改写旧知识。更新用最新 `choice` 作为 `replace`。同名、改写与内容重叠的条目先核对。同一项目的两条短记录即使标题不同，标题与正文共同指向同一主题且正文有多处重合，也会列入复核。提示相似不代表结论相同，不会自动合并。只有适用范围确实不同，才用 `keep_both=True` 并在 `why` 中说明区别。同一次提交的有效条目在一个事务内写入 `store_v2/canonical.sqlite`，重开数据库核实归属和版本。`saved` 统计本次实际变更，`confirmed` 统计确认数。全部未通过时返回 `needs_review`。部分成功时 `status="pending"`，按 `issues` 和重开后的 `retry.candidates` 核对候选标识、原序号与原因，重新复审并补交未通过的条目。已提交结果通过版本和请求摘要防止重复。无法恢复时保留原件。无知识可保存时，例如 `d.save(page, [], outcome="临时验收结果。", skip_reason="transient")`。`skip_reason` 可用 `duplicate`、`transient`、`unverified`、`superseded`、`out_of_scope`、`no_change`。仅保留原因代码，不存单独的跳过说明。证据不足的 `unverified` 会提示复审并阻止清理。显式交接 `session_notes`、待办 `pending` 和冲突 `conflicts` 独立保存，后两者阻止清理。提炼结束后可另用 Search 检查实际召回。

当同场已有写入但仍有证据不足的候选，终审也会报告 `needs_attention` 并保留原件。清单的 `review_pending` 与已有处理状态分别统计。取得补充证据后，用 `d.open(batch_id=batch_id, retry_failures=True)` 重开该批未核实的会话，也可对清单中选定的原件传 `d.open(sessions=rows, retry_failures=True)`。同范围批次号见 `review_batches`。重开核对原件版本、归属、暂停和清理状态，保留已验证的知识与显式交接，重新阅读待核实项并复审。原件已变化时请重新选取当前版本。正常重开已完成批次不会自动重做。

用原批次号和 `pause=True` 暂停，`continue_batch=True` 恢复。共享同一会话的其他批次也须等待。来源变更时重新选择稳定版本。完成后检查对应知识及交接，出现 `needs_verification` 先核对缺失的数据，再用 `retry_failures=True` 复核。进度库 `distill-progress.sqlite` 保存项目绑定、批次、版本摘要与待处理定位信息。临时阅读区间和复审摘要在完成后移除，保留候选标识和结论，便于核对遗漏。自动队列还需要事件编号、文件位置和状态。默认保留原件。

## 升级边界

安装不迁移数据。仅有旧 JSON 的目录须先显式迁移。旧知识仍可检索，旧批次通过原 `batch_id` 继续。只有旧提名需要 `decisions`。已冻结的旧任务使用原有资料，未打开成员转入纯知识流程。显式替换旧知识时移除失效的旧来源关联。0.5.3 无完成凭据的历史进度不能自动证明成功。重新选择后先核对已有知识。旧版无法接续新版页面进度。

## 授权清理本地归档

普通整理只写知识和进度。仅在已明确授权清理对应原件时，完成批次后用 `d.cleanup(batch_id)` 预览，核对范围，再调用 `d.cleanup(batch_id, apply=True)`。显式选择 `Distill(auto_cleanup=True)` 时，手工调用 `open(batch_id=...)` 取得已核验的完成结果会触发清理。只调用 `save` 不触发。结果中的 `retained` 表示该原件保留，不能据此重写已经成功提交的知识。

- 仅支持核验过的 Codex 本地 JSONL 和配套索引、单一本地 Cursor 库、Hermes 状态库及能证明内容重复的伴随文件。OpenCode 只提炼，显式请求删除也返回 `opencode_distill_only`。版本结构未知、文件归属不明、存在关联冲突、内容变化、撤销归档或仍有待办时保留原件。
- 在原生写事务内再次检查归档和版本。清理已获得写锁并提交后，较晚到达的撤销请求可能失败。请以宿主实际返回和重启后的状态为准。清理不回滚已保存的知识。
- 中断后用 `d.cleanup()` 查看未完成的授权，用 `d.cleanup(apply=True)` 仅恢复这些操作。重新核对未提交任务，已提交任务只做收尾。核验通过后移除临时快照、操作记录及不再被引用的进度。用户指定的备注单独保留。
- 清除的是宿主有效记录和核准的本地文件。数据库空闲页、WAL 或外部备份可能仍含旧字节。不会自动压缩或覆写共享数据库。

## 独立复审

后台自动批次在保存前使用新的临时模型上下文，复审核对所选会话、已有知识和实际准备提交的子集，包括准备判定为无新增的会话。复审者没有工具，不接收作者的 `why`、审核结论或可写选择标识。它能提出疑点，不能修改正文、调用宿主工具或自行添加知识。后台使用当前 Codex 配置，会额外调用模型并计入使用量。`last_run.usage` 的顶层用量是作者回合，独立调用另列于 `reviews`。

手工 `Distill()` 仍可在没有模型服务的环境下运行。需要独立审查时，用 `Distill(reviewer=回调)`。回调在进度数据库事务之外执行，收到脱敏发言、候选和相关旧知识的副本。接入方应在新的只读上下文中使用 `harness_mem.batch.agent.REVIEW_INSTRUCTIONS`，返回已解析的字典。仅有本地规则复审时，不能声称完成了独立复审。

- `items` 按提交顺序每条一个三元数组，分别为从 1 开始的编号、`keep`、`revise`、`transient`、`duplicate` 或 `unverified` 中的一种，以及简短理由。`missing` 的元素为用户发言编号和遗漏问题组成的二元数组。两列均需要提供，允许为空列表。
- 任何错号、缺项、异常或无效回复都不会批准写入。返回 `independent_review_unavailable` 时可重试或明确暂缓。复审前后重新核对原件、当前审批及完整提交的摘要。读回已完成的相同请求不再发起模型调用。
- 获得 `keep` 的条目原样提交并重新核验证据。独立漏项不会阻止其他已核实内容保存。需修订或补证的条目、未解决的发言编号会使批次显示 `needs_attention`，保留原件。查看 `check` 的 `decisions[].review_messages` 和 `review_summary.independent`，区分审查数、认可数和遗漏发言数。用 `retry_failures=True` 重新打开，在 `retry.review_messages` 定位遗漏。没有任何条目获认可且仍有疑点时先退回，后台连续两次有效否决则整场暂缓。`skip_reason="unverified"` 的空提交只表示暂缓。
- 二审的会话正文预算为 96,000 字符。必要时缩短助手发言并标出 `assistant_excerpted`。若无法保留用户发言和最低限度的助手上下文，需手工核实或暂缓。背景任务不能读取当前工程文件，新提出的实施细节仍须有可核实依据。

### 明确采纳前一条回复

用户明确选择前一条助手答复的方案时，配合独立复审可使用 `adopt`。例如上条回复在第二个方案中提出电子凭证保留 30 天，用户紧接着说“就按第二版来”。可按实际编号和原句提交下列候选。

```python
note = {
    "title": "电子凭证保留期",
    "topic": ["结算", "凭证归档"],
    "text": "电子凭证保留 30 天。",
    "m": 3,
    "quote": "就按第二版来。",
    "adopt": {"m": 2, "quote": "方案二：电子凭证保留 30 天。"},
    "why": "核对归档保留期。",
}
```

原句须能唯一定位，多选项要与所选编号对应。只有紧接明确建议的简短同意，且可排除选项歧义时，才可用同样的方式解释“可以”。用复核问题中的 `context_start` 和 `context_end` 定位建议所在段落，再由独立上下文检查完整原意。助手文字只用来解释用户指代。孤立确认、疑问、试用、错选、跨话题拼接、已撤回决定和将选择写成完成结果都不能据此通过。

## 存量知识复核

每批后台整理完成后，对这批会话实际归属的项目只读检查，结果在 `last_run.review_summary.library`。手工复核不需要已有批次号。按项目检查旧内容、时效、重复和可能冲突。下例仅查看疑点。

```python
from harness_mem.distill import Distill

d = Distill()
page = d.audit_knowledge("invoices", limit=50)
while True:
    for item in page["entries"]:
        if item["attention"]:
            print(item["title"], item["attention"])
    if page["complete"]:
        break
    page = d.audit_knowledge("invoices", cursor=page["cursor"])
```

每页最多 200 条。`flagged` 是本页有疑点的条数，同一条可能有多个原因。分页期间归属、内容、文件有效性或处理状态变化时重读第一页。提示相似、冲突和临时性都不等于应删除。

明确核实并获授权后可用 `d.set_knowledge_status("invoices", item["review_key"], status="demoted", reason="transient")`，使该版本退出默认检索和通读。原因可选 `stale`、`superseded`、`duplicate`、`transient`、`incorrect`、`unverified`。恢复时重新读清单，用最新的 `review_key`、`status="active"` 和 `reason="verified"`。文件依据过期时不能直接恢复。操作会核对版本并重开读回，保留知识正文和原有来源。这个状态仅由支持该功能的 HM 版本解释，旧客户端不识别。后台模型没有改变存量可见性的工具。

## Codex 自动批量整理

后台本页复审成功后，`approved_count` 给出通过条数。只需补交新条目或修订未通过条目时，可在 `review` 里传 `keep_approved=true`，一并重新核对上次通过的原稿。默认复审使用本次完整列表。`save` 传 `notes="approved"` 时，对上次通过且标有 `reuse_check` 的候选，在 `dispositions` 中按 `candidate_id` 选择 `keep` 或一种跳过原因，例如 `transient`。没有歧义的通过项随原稿提交。此处的 `keep` 只用于后台原稿选择，与保留两条不同知识的 `keep_both` 无关。没有作选择时会收到 `needs_review`。跳过项涉及的必审点由程序对照保留项核算，未处理的独立决定仍须逐项核对。若全跳过，同时给 `outcome` 和 `skip_reason`。程序仍会验证归属、证据、覆盖、版本和查重。原稿仅在当前后台页的内存中暂存，换页或重启后须重新提供。手工入口仍传实际条目列表。

这是可选功能。安装或升级不会开启自动写入。需要本地 Codex CLI 支持 SessionEnd、app-server 和动态工具，已登录并且能从 PATH 启动。请用安装了本包的 Python 环境执行。后台会用该 Codex 账号调用模型，发送本批所选会话内容以及 Agent 按需查阅的旧知识并消耗模型额度。

例如，以下设置表示满 5 场即处理，最早一场等到 3600 秒时不足 5 场也处理。两个数都需要指定，示例值可自由更换。

```powershell
python -m harness_mem.batch enable --size 5 --wait-seconds 3600
python -m harness_mem.batch status
```

在 Codex 的 `/hooks` 中核对并信任新注册的 SessionEnd 和 SessionStart 命令。详见 [Codex 钩子](https://developers.openai.com/codex/hooks/)。切换聊天或一次回答结束不会立刻产生 SessionEnd。计时从本机收到会话结束事件开始，后台繁忙或来源仍在写入时顺延。未确认归档的事件进入 `waiting_archive`，后续 SessionStart、SessionEnd 或手工 retry 时重新核对。没有轮询整个设备。

- `--size` 是每批最多处理的会话数，取正整数。`--wait-seconds` 是最长攒批时间，取非负整数，0 表示不等待。重新执行 enable 可以改动两项设置，等待中的会话保留原入队时间。可选的 `--model` 和 `--effort` 传给 Codex，省略时由 Codex 决定。
- 每个 CODEX_HOME 对应一个队列。启用时绑定当前 HARNESS_MEM_DATA_DIR 或默认库。队列状态放在 CODEX_HOME 下的 `harness-mem-batch` 目录中。启用前的历史不会整库补录。后台仅整理收到结束事件的会话，使用随包提供的 Distill Skill 判断哪些内容需要长期保留。即使没有新知识也会记录处理结果。默认保留原始会话。只有在明确授权后，才在 enable 命令中附加 `--cleanup`。重新执行 enable 时省略该开关即可关闭后续自动清理。
- `status` 显示设置、排队数、失败会话及最近一次处理结果和模型用量。完成的批次在 `last_run.review_summary` 提供复审统计，队列中不复制正文。完成数按会话统计。一场可以产生零条或多条知识。进程中断后，下次会话开始或结束时会继续处理。模型失败或来源无法确认时记录失败，排除问题后用 `python -m harness_mem.batch retry` 重新排队。来源还在变化时应等待新的结束事件。
- `python -m harness_mem.batch disable` 移除本功能的钩子并停止领取新批次。已开始的批次会继续完成。队列和知识保留。
