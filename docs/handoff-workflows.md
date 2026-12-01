# 交接：LangGraph 工作流引擎（给 Codex 继续做）

仓库：`D:\PythonProject\muse-clone`，分支 `step3`，远端 `origin` = 私有仓库 shealyn010/wise。
测试：`uv run pytest -q`（开始时 557 个全过）；JS：`node --test tests/js/<文件>`。
LangGraph 已装在 `.venv`：langgraph 1.2.24、langgraph-checkpoint-sqlite 3.1.3、langchain-core 1.8.5。

## 进度（最新在最上）

- [x] 1. 提交依赖改动（a661afc）（`pyproject.toml`、`uv.lock`，`uv add langgraph langgraph-checkpoint-sqlite` 改的）
- [x] 2. `wisp/db.py`：新表 workflows / wf_nodes / side_effects
- [x] 3. `wisp/workflows.py`：校验 + 引擎（StateGraph、检查点、interrupt、预算、取消、资源锁）
- [x] 4. `wisp/agent.py`：execute_tool 里的取消检查和幂等键；系统提示加工作流用法；节点不给 workflow_* 工具
- [x] 5. `wisp/tools.py`：5 个工具 + Sentinel 规则
- [x] 6. `wisp/app.py`：API + 启动时恢复未完成的工作流
- [x] 7. `web/app.js`：工作流列表在"目标"页底部（renderWorkflows），聊天里的计划确认卡片（kind `workflow_plan`，hydrateWorkflowCard），`workflows` SSE 实时刷新；`web/i18n/zh.json` 中文；审批卡来源文案在 `web/approval-text.js`
- [x] 8. `wisp/brain.py` DemoBrain 离线路由（`_workflow`）
- [x] 9. `tests/test_workflows.py`（30 个，全过；全量 Python 测试 585+ 全过，JS 6 个文件全过）
- [x] 10. README 一节 + `docs/engineering-notes.md` 第 18 节 + 更新记录；已提交并推送（08ab162）
- [x] 11. Codex 已按文末清单审查并修复；详见 engineering-notes.md 第 18 节“审查修复”。修复预算漏检／持久记账、取消时序、副作用成功回执前的崩溃窗口、标签丢失、资源等待超时、桌面与并行审批、计划卡恢复、气泡聊天缺按钮及刷新竞态。新增 24 项 Python 回归（工作流共 55 项）和 3 项 JS 回归（JS 共 32 项），全量 Python 612 项通过。
- [x] 12. 已在独立数据的真实后端、完整浏览器界面、气泡聊天页面及独立 Electron 窗口完成水果对比、计划确认、取消、SSE 状态和中文实测。未重启用户现用 Wise，也未让演示节点操作真实桌面；现用实例加载新代码仍需重启。实测范围和结果见 engineering-notes.md 第 18 节。

本轮第 2 项已补齐独立工作流导航，以及 file_write / memory_write 按实际目标路径自动生效的写锁。

## Codex 完成后的交接点（2026-12-01）

- 第 11、12 项已完成，审查修复、回归和实测记录都在第 18 节；无需重新从头审查。
- 修复提交：6d073e9（fix(workflows): preserve safety across cancellation and recovery），分支 step3。
- side_effects 新增 status，旧成功记录自动迁移为 done。pending / uncertain 的动作不会自动重放，会使该节点失败并提示核对；核对实际结果后再决定是否创建新工作流。
- 对工作流节点收紧了旧聊天电脑授权的复用；每次电脑动作仍只允许“仅此一次”。
- 未重启、未更新打包中的现用 Wise.exe；用户下次重启或重新打包时再验证安装版加载。隔离实测脚本和数据保存在被 Git 忽略的 data/workflow-review/，不随提交上传。
- 本机沙箱阻止 Python asyncio 初始化所需的 socketpair；回归通过自动审查允许的沙箱外命令运行，未安装任何包。

## 我（Claude）已做的自查
- 修了：工作流节点里的鼠标键盘操作原来能选"整个回复/1 小时"，现在和后台任务一样只给"仅此一次"（`sentinel.py` 的 computer 规则看 `action.source`），有测试。
- 看过没问题：取消时 token 不会重复计数（节点 CancelledError 分支先结算并移出 live，`_abort` 只补剩下的）；计划确认只能通过 API（需要 X-Wisp 头）resume，没有工具能做。
- Codex 已收紧：工作流的电脑规则提前到 `_matching_grant` 之前，旧聊天的“1 小时”授权不能放行工作流节点；现有普通聊天授权保留。

## 原始交接指令（第 11、12 项已完成）
读 `docs/handoff-workflows.md`，从第 11 项开始：按文末清单审查 LangGraph 工作流引擎（`wisp/workflows.py` 和 `wisp/agent.py`、`wisp/tools.py`、`wisp/sentinel.py`、`web/app.js` 里的相关改动，提交 a661afc..08ab162），修真问题并各加测试，全部测试通过后提交推送并在 `docs/engineering-notes.md` 第 18 节补"审查修复"；然后做第 12 项实测。

## 硬规则（不能破坏）

- Sentinel（`wisp/sentinel.py`）是唯一放行工具动作的组件；节点里的每次工具调用照样过 Sentinel。
- 污点标签 tainted / untrusted 只会传播、不会被清除；上游节点不可信 → 下游节点一开始就不可信，上游结果用 `wrap_untrusted` 包起来。
- 读过外部内容后，持久的自写操作先问"仅此一次"，再看授权。凭据脱敏、CSP、动态文本用 textContent / `esc()`。
- 电脑操作规则和桌面租约（`wisp/computer.py` 的 acquire_desktop / release_desktop）保持不变。
- 代码里强制关闭 LangSmith 追踪（`LANGSMITH_TRACING=false`、`LANGCHAIN_TRACING_V2=false`），对话不能离开本机。
- 测试里不准碰真实桌面（conftest 已经拦住 `computer._run`）。不要重启用户正在用的 Wise。不要打印 API key。不要再装别的包。
- 每个新界面字符串都要在 `web/i18n/zh.json` 里有中文（有测试检查值里含中文）。
- 提交信息结尾：`Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`（Codex 提交可改成自己的署名）。

## 设计（已和用户确认）

架构：前端 → 主 Agent（规划成 DAG）→ 工作流引擎（DAG 调度、状态、权限和预算）→ Worker（现有 `agent.background()`）→ 工具 → SQLite / 检查点。

用户列的问题和对应方案：

| 问题 | 方案 |
|---|---|
| 多个节点改同一个文件 | 写锁 / 串行调度（节点声明 resources） |
| 子任务权限越界 | 工具执行层（Sentinel）强制校验，节点拿不到 workflow_* 工具 |
| 崩溃 | LangGraph AsyncSqliteSaver 检查点 + 心跳 + 状态写库，启动时续跑 |
| 重试重复执行 | 幂等键 + side_effects 表 |
| 死循环 | 每节点最大步数、工作流 token 预算、每节点超时 |
| 主 Agent 拿不到结果 | bus 事件 + workflow_wait / workflow_result 结构化产物 + 没人等就走 handoff 推送 |
| 取消后还在跑 | RunContext 上的取消标记 + 取消 asyncio 任务 + expire_run 作废审批 |
| 同时操作桌面 | 桌面资源独占锁（"代码审查可以并行，但物理桌面操作必须互斥"） |

### 1) 数据表（`wisp/db.py` SCHEMA）
- `workflows(id, title, status running|waiting|done|failed|cancelled, thread_id, created, finished, budget_tokens, tokens_used, error, untrusted, tainted)`
- `wf_nodes(workflow_id, node_id, task, depends_on JSON, resources JSON, status pending|running|done|failed|cancelled|skipped, result, untrusted, tainted, tokens, started, finished, heartbeat, error)`
- `side_effects(key UNIQUE, workflow_id, node_id, tool, result, ts, status done|pending|uncertain)`（status 为 Codex 审查新增；旧记录迁移为 done）

### 2) 引擎（`wisp/workflows.py`，WorkflowEngine 挂在 Agent 上）
- 每个工作流按节点动态建一个 `StateGraph`：state 是 TypedDict，`results: Annotated[dict, 合并 reducer]` 加标签；没有依赖的节点从 START 连出；汇总节点用 `add_edge([deps...], node)`，等所有上游完成；叶子节点连到 END。并发用 config `{"max_concurrency": 3}`。
- 每个节点用干净上下文跑 `agent.background(...)`：节点任务 + 上游结果（上游不可信时用 `wrap_untrusted` 包起来）；任一上游 tainted/untrusted，节点开局就带这个标签。tokens、心跳、结果、标签写进 wf_nodes。
- 持久化：AsyncSqliteSaver，文件 `cfg.data_dir/workflows.sqlite`，thread_id = `f"wf-{id}"`。应用启动时，状态仍是 running / waiting 的工作流从检查点续跑，已完成的节点不重跑。
- 人工确认用 LangGraph `interrupt()`：用到桌面资源或节点数 > 6 的工作流，开头先 interrupt 出计划；聊天里显示卡片"确认执行这个工作流？"（消息 kind `workflow_plan`，按钮 执行 / 取消；API `POST /api/workflows/{id}/resume {approve: bool}`），用 `Command(resume=...)` 继续。节点内的工具审批仍走 Sentinel，审批卡来源写成 `工作流“标题” · 节点 X`（扩展 `Sentinel.create_approval` 的 source）。
- 限制：每节点步数上限（现有 max_steps）、每节点超时 10 分钟、工作流 token 预算（默认 200k，可在 workflow_create 里给）→ 超了就取消剩下的，状态 failed 并写原因。最多 12 个节点，id 唯一，依赖必须存在，无环（建图前校验）。
- 取消：workflow_cancel / API 取消正在跑的图任务，把没完成的节点标为 cancelled，作废它们待批的审批（`sentinel.expire_run`）；`agent.execute_tool` 每次调用工具前检查 RunContext 上的取消标记。
- 幂等（审查后）：在 `agent.execute_tool` 里，对工作流节点里的 write / purchase / computer / 非 GET 类动作，按 workflow_id、node_id、tool、规范化参数和同参数调用序号生成 key。Sentinel deny 先检查；已有 done 回执直接返回，前面加"(already done in an earlier attempt) "。新动作先写 pending 意图，再执行并确认 done；pending / uncertain 动作停止节点并提示核对，避免崩溃窗口里的重复副作用。
- 资源锁：节点可声明 `resources: ["desktop"]`；节点包装层运行前 `computer.acquire_desktop(owner=节点 run id)`，结束后释放；需要同一独占资源的节点不会同时跑，只读节点照常并行。
- 事件：每次状态变化 `bus.publish("workflows", id=...)`。工作流结束时如果没人在 workflow_wait，就用 `handoff.submit(origin="workflow", kind="done", ...)` 交给现有 Deliverer 核对后推送。

### 3) 主 Agent 的工具（`wisp/tools.py`）
- `workflow_create(title, nodes=[{id, task, depends_on?, resources?}], budget_tokens?)` → 返回 id 和计划（Sentinel：connector self、method workflow_create、class write；读过外部内容后和其他自写一样先问一次）
- `workflow_status(id)` → 每个节点一行状态
- `workflow_wait(id, timeout<=120s)` → 等到 done/failed/cancelled 或超时，返回状态和叶子节点结果
- `workflow_result(id, node)` → 该节点结果（不可信时包起来）
- `workflow_cancel(id)`
- 节点运行拿不到 workflow_* 工具（禁止嵌套），在节点的 RunContext / 工具过滤里强制。

### 4) 系统提示（`wisp/agent.py`）
简短说明：请求里有几个互相独立的部分（查几个选项、对比、多步计划）时，建一个工作流：并行节点 + 最后一个依赖全部的汇总节点；需要很快出结果就 workflow_wait 然后回答，否则告诉用户在后台跑。

### 5) API + 界面
`GET /api/workflows`、`GET /api/workflows/{id}`、`POST /api/workflows/{id}/cancel`、`POST /api/workflows/{id}/resume`。`web/app.js` 里加"工作流"视图（放在目标页或新导航项）：列出工作流和每个节点状态（等待/运行中/完成/失败）、耗时、取消按钮；聊天里的计划确认卡片；用 `workflows` SSE 事件实时刷新。

### 6) DemoBrain（`wisp/brain.py`）
离线确定性路由："对比一下 A、B、C" / "compare A, B and C" → workflow_create（a、b、c 并行 + 依赖三者的 summary）→ workflow_wait → 回复里引用汇总结果。节点任务用可识别的前缀（如 "Notes about A"），DemoBrain 据此给出确定答案。

### 7) 测试（`tests/test_workflows.py`）
校验（环、缺依赖、重复 id、>12 个节点）；并行节点确实时间重叠（慢的假 brain 里 `await asyncio.sleep`），汇总节点等全部完成；污点/不可信沿边传播且结果被包起来；崩溃续跑：跑到第一个节点完成后停（取消任务 / 用同一个库和检查点文件重建引擎），续跑时已完成节点不再执行；幂等：重试不重复副作用；取消停止待跑节点并作废审批；token 预算停止工作流；两个桌面节点不重叠；计划确认 interrupt 后 resume(approve) 继续、resume(reject) 取消；5 个工具通过 ScriptedBrain 测；DemoBrain 对比流程端到端；节点运行里没有 workflow_* 工具。

### 8) 文档
README 加一节"工作流（LangGraph）"；`docs/engineering-notes.md` 加一节：为什么选 LangGraph（成熟的状态图、检查点、interrupt，面试好讲），以及 Wise 在上面补了什么（节点内 Sentinel 审批、污点沿边传播、副作用幂等键、桌面资源锁、取消标记、token 预算）；"更新记录"下加一行带提交哈希。
提交：`feat(workflows): LangGraph workflow engine - DAG, checkpoints, interrupt approvals, idempotency, cancel, resource locks`，然后 `git push`。

## 做完后的审查清单
- 安全：节点里每个工具都过 Sentinel；污点/不可信传到汇总节点和最终推送；读过外部内容后 workflow_create 会问；无法嵌套；幂等键不能被用来跳过审批或重放不同的动作；计划确认只能由用户在界面上 resume，模型自己不能；取消真的停止工具调用并作废审批；LangSmith 关闭；新界面无 XSS；桌面节点遵守桌面租约。
- 正确性：`add_edge([...])` 汇合语义、reducer、max_concurrency、interrupt/Command 续跑、AsyncSqliteSaver 生命周期和文件位置、重启续跑不重跑已完成节点、asyncio 任务生命周期（取消、超时、异常变成节点失败而不是挂住）、token 预算计数、workflow_wait 超时、启动续跑、库里状态一致、i18n 覆盖、界面实时刷新。

## 下一轮任务（2026-12-01，Claude 交给 Codex；按顺序做，每项做完都跑全量测试、提交并推送）

上面的"硬规则"全部继续适用。每项新增界面文字都要有中文；在 `docs/engineering-notes.md` 里按"问题 → 难点 → 方案 → 验证"补一节，并在"更新记录"里加一行带提交哈希。

1. **邮件列表显示时间**：邮件列表（聊天里 mail_list 的结果和界面里的邮件列表）每封邮件显示收到的日期时间，用用户的时区（`wisp/clock.py` 的 Clock.local / stamp），今天的只显示时间、更早的显示日期。加测试。
2. **工作流收尾**：
   - "工作流"单独做一个导航项，不再只是"目标"页底部的区块，实时刷新和取消按钮保持。
   - 文件写锁自动生效：工作流节点里对同一路径的写文件操作（file_write 等写工作区文件的工具）按路径串行，不需要节点自己声明 `file:<path>`。加并发测试证明同一路径不重叠、不同路径可并行。
3. **读用户自己的文件（"通用助理"缺口）**：
   - 设置页新增"可访问的文件夹"：只能由用户在界面里添加或移除（API 要 X-Wisp 头），没有任何工具能添加文件夹。
   - 新增只读工具 `files_list` / `files_read` / `files_search`，只能访问这些文件夹（防 `..`、符号链接和联接点逃逸，路径都 resolve 后再检查），单次读取有大小上限，二进制文件拒绝。
   - Sentinel：新 connector（如 `files`，class `read`），默认要审批，可选"仅此一次 / 1 小时 / 总是允许这个文件夹"；读到的内容算用户私有数据（taint），同时按外部内容处理（`wrap_untrusted` + 标记 untrusted，做注入检测），因为文件里可能有别人写的文字。
   - 不做写入或删除。加测试，覆盖越界路径和审批。
4. **实测**：在隔离的数据目录里启动后端或 Electron 实测 1–3（不要动用户正在用的 Wise），确认中文完整。最后在本文档写清楚结果。

**不要做**（要等用户决定或需要用户的账号/令牌）：减少电脑操作的审批次数、手机通道（Telegram/QQ 令牌由用户自己填）、真实日历账号、MCP 客户端。

### 本轮执行记录

- [x] 1. 邮件列表时间：聊天工具与设置页最近邮件共用用户时区；Python 615 项、JS 32 项通过。
- [x] 2. 工作流独立导航与自动文件写锁；Python 618 项、JS 32 项通过。
- [x] 3. 用户文件夹只读访问；路径逃逸、Windows 联接点、审批与撤销已覆盖，Python 637 项、JS 33 项通过。
- [x] 4. 隔离实测与中文检查：8 项真实前端/Electron 自动验收通过；修复后 Python 全量 639 项、JS 38 项通过。

### 本轮实测结果（2026-12-01）

前三项分别提交推送为 85339bf、90a9949、dae8397。使用独立数据 data/next-round-review/runtime-verified 和本机 8880 后端，未重启或操作现用 Wise。

独立隐藏 Electron 加载真实前端完成 8 项验收：空聊天标题和六个建议均为中文；设置页邮件显示上海时间（今天 09:25、昨天 2026-11-30 09:30）；独立工作流导航显示运行状态并经 SSE 自动完成；从新页面取消成功；两个真实工作流节点写出 shared.txt；页面添加可访问文件夹；目录清单和文件读取依次审批，文件夹持久授权范围有中文；读出只含验收文字的 sample.txt 后，页面移除目录并清空对应授权。

实测发现并修复快速切页时的聊天表单默认跳转与旧请求写入失效页面；增加 4 项 JS 竞态回归。另补齐空聊天标题及两个建议任务的中文，增加 1 项翻译回归。验收脚本和 ui-results.json 在被忽略的 data/next-round-review/ 下。写锁同／不同路径的并发性由 tests/test_workflow_writes.py 验证，文件安全边界由 tests/test_user_files.py 验证。

最终回归：`.venv\Scripts\python -m pytest -q` 为 639 项通过，`node --test tests/js/*.test.mjs tests/js/*.test.cjs` 为 38 项通过。独立验收程序已自行退出，隔离后端已停止；本轮没有读取真实用户文档，没有启动或重启现用 Wise，也没有安装新包。“不要做”的事项全部保持未做。

补充审查：成功读取的文件正文统一带文件边界，避免正文以 ERROR: / DENIED: 开头时漏掉不可信标记；两项回归验证后续持久修改仍要求单次审批。第 4 项界面修复提交为 a5d3a19，最终安全修复和验收记录提交为 2cdc867；本轮第 1–4 项全部完成，无待续工作。

## 第三轮任务（2026-12-01，用户定的方向 + Claude 实测发现）

**用户定的方向（原话大意）**：Wise 是做简单、繁琐的事并主动推送信息的个人助理，不接写代码这类重活。用不用工作流是模型自己的事，结果做出来就行；但结果一定要审查是否符合要求。除非用户的话不明确，尽可能少地向用户提问确认。

**Claude 在真实应用（真实 DeepSeek）里的实测发现**：
- 让它"对比 Python、Go、Rust"和"分别查北京、上海、广州明天的天气"，它都没建工作流，执行模型自己在一步里并行调用工具，结果是对的。这符合用户的方向，不需要强推工作流。
- 天气那次用了 14 次网页请求（wttr.in、open-meteo、met.no、中国天气网换着试），约 10 万 token。
- 两次回复结尾都出现了"要不要我……？"，违反系统提示里"直接把事办完"的规则。只靠提示词不够。

**任务（按顺序；每项完成后跑全量测试、提交推送，并在 engineering-notes 里补一节）**：
1. **定位**：系统提示里写明 Wise 是个人助理，擅长简单繁琐的事和主动推送；遇到写程序、改代码库这类重活，简短说明这不是它的专长，可以给思路或很短的片段，但不展开做。把"多个独立部分时用 workflow_create"那句改成可选的说法（真需要并行的长任务才用），不要鼓励。
2. **结果审查**（重点）：
   - 一次回复用到了工具，或者经过了多步，在把最终回复发给用户之前，先让规划模型（planner）对照用户原话检查一遍。检查四件事：每个要求都答到了吗；事实来自工具结果吗；有没有编造；结尾有没有反问式的提议。可以参考 goals 里 `_accept` 的做法。
   - 不合格就带着检查意见再做一轮，最多一轮，然后照常发出。纯聊天、没用工具的回复不审查，省 token。
   - 工作流的最终结果也要对照创建时用户的请求审查一次。
   - 审查本身不能调用工具。审查时读到的不可信内容照常包在 `<untrusted>` 里。
   - 用 ScriptedBrain 加测试，覆盖四种情况：合格直接发、不合格补一轮、补完仍不合格也只补一轮、纯聊天不审查。
3. **少问确认**：
   - 模型这边：检查发现回复结尾是"要不要我……"这类提议时，能直接做的就去做，做不了就删掉这句。只有用户的话确实有歧义时才问，而且只问一个具体问题。
   - Sentinel 的审批规则一律不放宽（硬规则不变）。如果你认为某些审批可以在不破坏安全不变量的前提下减少（比如审批卡默认选中的范围），只写成建议放进交接文档，由用户决定，不要自己改。
4. **天气工具**（繁琐小事的例子）：加一个 `weather` 工具，用 open-meteo 的地名搜索和天气预报接口（免 key，GET 请求，经过 Sentinel 的 web 规则），一次调用返回指定城市未来几天的天气，避免模型到处换网站试。结果按外部内容处理。加测试，用本地假服务器，不要访问外网。
5. **实测**：在隔离的数据目录里，用真实 brain 或 ScriptedBrain 验证 1–4，写进本文档。测完关掉你自己开的测试进程（上一轮留下了 `data/workflow-review/native` 的 Electron 窗口还开着，一并关掉），不要动用户正在用的 Wise（端口 55440 那个）。

**补充实测（Claude，真实应用，工作流 #1"Python / Go / Rust 并发模型对比"）**：
- 引擎正常：三步并行（9–15 秒），汇总步骤等三步都完成才开始；不可信标记一路传到汇总；审批卡来源"标题 · 步骤"正确；共约 3.9 万 token。
- 一个请求前后要了 3 次确认：workflow_create（对话读过网页，所以要问一次，这是对的）、go 步骤自己决定把结果存成文件（file_write，不需要）、主对话最后又要建一个文档（artifact_create，因为对话带有私人数据标记）。go 步骤因为等审批多跑了 3 分钟，拖住了整个工作流。
- 对第 2、3 项的含义：工作流步骤的说明里要写清"只把结果作为最终回答返回，不要存文件、不要建文档或待办，除非步骤任务明确要求"；主对话的结果能在聊天里说清楚时就不要另建文档。这样问得少，不需要放宽任何审批规则。

### 第三轮执行记录

- [x] 1. 个人助理定位与可选工作流；Python 639 项、JS 38 项通过。
- [x] 2. 工具回复、多步回复和工作流结果审查；Python 648 项、JS 38 项通过。
- [x] 3. 减少模型多余提议，保持 Sentinel 原规则；Python 660 项、JS 38 项通过。
- [x] 4. Open-Meteo 天气工具与本地假服务器测试；Python 680 项、JS 38 项通过。
- [x] 5. 隔离实测及测试进程清理；Python 681 项、JS 38 项通过，55440 原实例保持运行。

### 第三轮隔离实测（2026-12-01）

第 1–5 项分别提交推送为 3f89840、faee599、7f528d3、23f4534、58dd087。验收使用真实 ASGI 应用的 TestClient、ScriptedBrain 和本地 HTTP 假天气服务；不使用真实 DeepSeek、外部账号或外网天气，不声称验证真实模型的回答质量。独立数据在 data/third-round-review/acceptance，验收报告 acceptance.xml；可重复的验收代码在 tests/test_round3_acceptance.py。

完整请求链路已通过：个人助理定位及可选工作流提示；三城两天模拟预报只请求六次，planner 审查后仅补一轮，结尾提议被删除；四节点工作流的原始请求和不可信标签保留，只有读外部内容后创建工作流的必要审批，没有额外 file_write／artifact_create；具体城市歧义问题保留；补做邮件仍要求审批，拒绝后不发送、不继续提议。所有审查调用的工具列表为空，天气状态中文资源加载正确。

已核实并关闭旧 data/workflow-review/native 的两个 Electron 主进程（36844、38328）及其子进程。55440 的监听进程 14708 及其 Wise.exe 进程树保持原样，没有向现用实例发送请求、重启或打包覆盖。回收记录在 data/third-round-review/cleanup.json；本轮没有新开 Electron，TestClient 与假 HTTP 服务由验收退出流程关闭。

最终全量回归：Python 681 项、JavaScript 38 项全部通过，Python 报告在 data/third-round-review/full-suite.xml。测试结束后再次检查，三个测试目录下无 Python／Electron／Node 残留进程，55440 仍由原进程 14708 监听。第三轮第 1–5 项全部完成；真实模型的自然语言执行质量没有在本轮重新测试，仍以 Claude 前述实测为背景。现用安装版仍需用户自行重启或重新打包后才加载新代码，本轮未代为操作。
