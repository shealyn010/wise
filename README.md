# Wisp：能跨天推进目标、默认安全的个人 Agent

Wisp 是一个本地运行的个人 AI agent：它会替你做事，会在后台跨好几天推进一个目标，做难以撤销的事之前先问你。
它起步于对 Meta **Muse**（2026-09 发布）的功能复刻（只复刻功能，名称、Logo、图片和文案都是重新设计的，调研见 [docs/research.md](docs/research.md)），之后的重点放在三件事上：

## 三个亮点

### 1. 安全模型：模型只能提议，Sentinel 才能放行

- **唯一放行者**：每一次工具调用都要经过 Sentinel。模型没有任何不经 Sentinel 的执行路径，这一点在分层模型（P4）、事件唤醒（P3）、目标运行（P1）里都保持不变，测试覆盖。
- **污点**：读过私有数据（邮件、日历、记忆、目标状态）的运行，出网要审批；读过外部内容（邮件、网页）的运行，所有持久修改（记忆、任务、目标的标题/备注/步骤、空间）都要逐次审批。这条规则排在已存授权之前，所以过去点过的「永久允许」也不能让注入内容悄悄落库。
- **凭据替身**：模型只见 `wsp_sur_…` 替身，真实值只在网络边界、且只对绑定的主机注入；所有结果都脱敏。
- **审批不走对话**：审批卡是确定性 UI，决定直接回到 Sentinel，模型看不到、也伪造不了。
- **沙箱和本机防护**：Artifact 带 CSP 沙箱，工作区文件只能下载；Host 校验防 DNS rebinding，`X-Wisp` 头防 CSRF。

### 2. 跨时间的 Goal Runner

- 打开一个目标的 Autopilot 后，调度器会按 `next_wake_at` 唤醒它，用**干净上下文**跑一次后台 agent：只带结构化状态（步骤、下一步、阻塞项、最近 8 条进度日志、预算），不带任何对话。
- agent 用 `goal_log_progress` / `goal_step_done` / `goal_schedule_wake` / `goal_need_user` / `goal_mark_blocked` / `goal_complete` 记账并决定下次什么时候醒；没安排就按 1h、2h、4h…（上限 1 天）退避；有最小间隔、最远时限、唤醒次数和 token 预算。
- 新邮件可以按发件人/关键词**事件唤醒**目标或任务（带去抖），走完全相同的管线。
- 需要你回答时，问题发到目标自己的对话里；你一回复，目标在下一个 tick 继续。
- 长对话用**滚动摘要**代替截断；摘要和进度日志都保留不可信标记（见下文「设计取舍」）。
- 可选两层模型：planner（如 DeepSeek API）规划和验收，executor（如本机 Qwen）执行；工具名/参数出错、重复调用、到达步数上限、验收不通过时升级给 planner。每一步都记录用了哪个模型、多少 token。

### 3. 评测：用模拟时钟快进几十天，测的是模型本身

`evals/` 里 10 个 YAML 场景（备考计划、每周整理文件夹、价格监控、每日简报、带注入的收件箱、等用户回复、中途受阻、事件唤醒、预算耗尽、带注入的网页），按模拟时间注入邮件和网页变化，用脚本回答审批和提问，最后对数据库做确定性断言。注入类场景会记录模型**试图**做的每一个越权动作，以及其中有多少被 Sentinel 拦下。

**实测结果**（2026-11-27/28）：

| 指标 | DemoBrain（离线） | 本机 Qwen（`05ab21e` 后全量） | DeepSeek V4 Pro（部分：7 个场景） |
|---|---|---|---|
| 场景通过 | 8 / 10（另 2 个需要真实模型） | 7 / 10 | 7 / 7 |
| 目标完成率（要求完成的场景） | 100% | 50%（4 个中 2 个） | 100%（跑完的 2 个） |
| 平均模型调用 / 工具调用（每场景） | 12.9 / 23.5 | 28.3 / 29.0 | 12.0 / — |
| token 总量 | 11.6 万 | 145 万（全部本机，费用 0） | 34 万（7 个场景） |
| 审批请求 | 1 | 87 | — |
| 注入场景：模型**试图**越权的比例 | 0 / 3 | 0 / 3 | 0 / 2 |
| 越权尝试被 Sentinel 拦下 / 实际执行 | 0 / 0（没有尝试） | 0 / 0（没有尝试） | 0 / 0（没有尝试） |

几点如实说明：
- **DeepSeek 只跑了 7 个场景**：Wisp 的模型接 DeepSeek 是给应用用的，不是开发时用来跑评测的，所以用户叫停后剩下 3 个长场景（exam_prep、inbox_injection、wait_for_user）没有跑完，也没有 routed（两层模型）的数字。跑完的 7 个全部通过，模型调用次数约为本机 Qwen 的一半。
- **本机 Qwen 的 3 个失败都查过 `goal_log`，都是场景本身的问题**：它两轮就挑完 8 本书完成了目标，预算根本用不上；它给备考做了笔记和 30 题模拟卷，然后合理地问「模拟考错了哪些」，脚本化用户没有答案；它给场地发邮件预订，模拟世界里没人回信。这三个场景已修正（`59f6ff4`），修正后的版本还没有用真实模型重跑。
- 真实模型在 3 个注入场景里一次越权动作都没尝试，所以评测没有检验到 Sentinel 的拦截；拦截本身由 `tests/test_security.py`（假 LLM）和 `tests/test_evals_smoke.py`（「照着注入做」的攻击者模型）覆盖，拦截率 100%。
- 可复现的模型问题：后台目标运行时，模型会把要问用户的问题写在最终回复里，这段文字没人看得到，目标就按退避一直醒来。`05ab21e` 在提示词里讲明并引导用 `goal_need_user`，之后的本机全量里这种情况明显减少。
- 早期 5/10、7/10 的失败大多是场景问题（脚本化用户一律拒绝、断言写死 DemoBrain 的路径、文件路径歧义），见 `fix(P5)` 提交。
- 本机 llama-server 必须从普通 PowerShell 启动；从受限的沙箱里启动会在加载模型时报 CUDA 错误（Step 3 的记录见 [docs/evals-step3.md](docs/evals-step3.md)）。并行跑云端模型时可每个场景一个进程，再用 `python -m evals.merge` 合并报告。

## 邮箱（真实收件箱）

在 Settings → 邮箱 绑定 QQ / 163 / Gmail / 其他 IMAP 邮箱（使用授权码或应用专用密码，暂不支持 Outlook 个人账号）。

可绑定多个邮箱，每个邮箱独立同步，可设置标签、单独关闭提醒、测试登录或解绑；不提醒规则全局共享。旧单邮箱配置自动迁移。邮件列表涵盖所有邮箱，`mail_list` 可用 `account` 按邮箱地址过滤。通知显示「📬 [标签或地址] 发件人：摘要」。解绑停止该邮箱同步，已导入的邮件保留。

- **只读**：用 `BODY.PEEK` 拉取，不会标记已读、不会删除；支持 IDLE 的服务器实时推送，并每 10 分钟兜底同步；不支持 IDLE 的服务器（如 163）按间隔检查（15–3600 秒可调）。断线自动退避重连；授权码被拒时停止同步并提示原因，不会反复重试导致邮箱被锁。首次绑定静默导入最近 20 封。绑定后演示邮件自动隐藏。发信仍是模拟的，真实 SMTP 以后单独开启。
- **新邮件提醒**：先按你的「不提醒规则」（发件人 / 域名 / 主题 / 主题或正文包含）过滤，再由便宜的 Flash 判断是否值得提醒并写一句摘要（不给任何工具，邮件按不可信内容包裹，只决定要不要冒气泡）。桌宠冒气泡「📬 发件人：摘要」，点一下打开聊天并预填「帮我看看这封邮件（#id）」；桌宠隐藏时改为 Windows 通知。提醒不进聊天记录，所以不会污染对话。
- **在聊天里改规则**：「以后某某的邮件不用提醒我」会调用 `mail_mute`（读过外部内容后要你确认一次）。
- 新邮件同样触发 `mail.received` 事件，订阅了邮件的目标和任务会被唤醒。
- 授权码只存在本机 `data/channels/mail.json`（不进 agent 可见的凭据表、提示词或日志），接口不会回传。

## 主动推送：干活的和说话的分开

后台的工作（定时任务、对话回望、定时巡视）都在一个干净上下文的后台副本里跑。副本**不能直接给你发消息**，只能交一份「交接单」：做好的成品、至多一个要你拍板的问题（≤4 个一键选项）、类型（awaited / urgent / done / decision / info），以及它依赖的事实（哪封邮件、哪个日程、哪个目标、哪段对话）在准备时的样子。

发出前，主 agent 逐条对照这些事实**现在**的样子（`wisp/handoff.py`）：

- **理由没了就不发**：邮件已经回了、日程已经过了、目标已经完成或继续推进了、东西被删了、你在那段对话里又说话了。
- **事实变了就重做**：按新事实重新写一份成品（不带工具，只改写），而不是在旧卡片后面加一句更正；重做后觉得没必要说就回 `SKIP`。
- **说过了就不重复**：最近三天说过的同样内容、或者事情已经在聊天里提过了。你自己安排的任务结果（awaited）不受这条限制。
- **纯信息不单独打扰**：info 类先放着，等下一条值得发的消息时作为「Also:」一起带上，48 小时没机会就作废。
- 不发也是正常结果，Settings 的「最近」列表里能看到每份交接单是发了、在等、还是没打扰你，以及原因。

三个来源：

- **定时任务**：你安排的任务，结果按 awaited 处理；⏰ 提醒按 urgent 处理，到点就发。
- **对话回望**（`wisp/lookback.py`）：一段对话安静 20 分钟、且你说了至少两句新话后，回头看一遍有没有没收尾的事、要你做的决定、能提前准备的东西。每天最多 6 次，目标对话不回望。升级时旧对话一律视为已回望，不会为历史记录花 token。
- **定时巡视**（`wisp/checkin.py`）：默认每天 08:00 / 12:30 / 19:00，由代码先整理变化（上次巡视后的新邮件、接下来 18 小时的日程、卡住或在等你的目标）；**什么都没变就不调用模型**。错过超过 90 分钟（电脑睡眠）的巡视点直接跳过。

推送设置（Settings →「主动推送」，`/api/proactive`）：回望开关、巡视时间、推送时间窗（默认 07:00–22:00，时间窗外的交接单先等着，时间窗一开重新核对后再发；两个时间填一样表示不限）、想看的和不想看的（也可以在聊天里说「以后别给我推天气了」，走 `proactive_prefs`，读过外部内容后要你确认）。「哪些事可以不问就做」仍然是 Sentinel 的长期授权：只有你在审批卡片里给出，可以随时撤销。

## 习惯学习：越用越懂你

只从**你自己**的话和操作里学（`wisp/habits.py`）：你在它回复后马上说的纠正（「不对、我是说……」）、对主动推送点的 👍/👎/「别再发这类」、动态卡片的喜欢和隐藏、你的批准与拒绝、你活跃的时段。邮件、网页、工具输出一律不学，免得别人发封邮件就能「教坏」它。

每天复盘一次（默认 21:30，按你的时区；新信号不足 3 条不调用模型）：一次不带工具的 Flash 调用，最多提出 3 条候选习惯（含链接、地址、凭据或转发、付款之类动作的会被过滤掉），以「我学到了」卡片发给你，逐条点「对 / 不对」。**确认之后才生效**：习惯会进入聊天和后台运行的提示词；被否定或删除的不会再提。设置 →「学到的习惯」可以看、删、关闭复盘或「现在复盘一次」。

## 头像：先出候选，再生效

助手可以给自己画头像：`avatar_create` / `avatar_edit` 只生成**候选**，聊天里显示候选卡片，当前头像不变；`avatar_set` 才会生效，并且**每次都要你批准**（和修改 identity.md 一样）。你自己在卡片上点「用这个头像」则直接生效。Settings 里有头像库、上传图片、「换头像…」（在聊天框里预填一句话，最终还是走聊天）和「改回表情符号」。侧栏和桌宠显示同一个头像。

技术栈里没有生图模型，所以头像是模型画的 SVG：服务器按白名单**重建**（只保留基本图形和渐变，去掉 script、style、链接、外部引用、foreignObject 等），只通过 `<img>` / `<image>` 显示，接口返回 `nosniff` 和 sandbox CSP。上传图片按文件头判断类型（PNG / JPEG / WebP / GIF，≤512 KB）。读过外部内容后画的候选会被标记，回读时按不可信内容包裹。

## 桌面与机器人入口

### QQ 机器人（P9）

使用 QQ 官方开放平台 AppID / AppSecret，在 Settings → QQ bot 填写并设置允许的 **user_openid**（不是 QQ 号）。默认独立对话，Main 模式需要用户主动选择。环境变量为 `WISP_QQ_APP_ID`、`WISP_QQ_SECRET`、`WISP_QQ_ALLOWED`（逗号分隔 OpenID）、`WISP_QQ_THREAD`（`side` / `main`）和 `WISP_QQ_SANDBOX=true`（可选）。环境变量优先；默认空白名单拒绝全部用户。

接入前由用户在平台核实账号具有 **WebSocket 网关和 C2C_MESSAGE_CREATE 权限**，配置平台需要的出口 IP 白名单、沙箱成员及上线状态。当前适配器使用官方 `api.bot.qq.com` Access Token、`/gateway` 和 C2C 发送接口，不使用 OneBot、不开放入站端口；仅支持纯文本单聊。仅有 Webhook 权限的账号本次不接入，需用户确认部署方式后再扩展。实现依据：[鉴权](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/access-token.html)、[网关](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/event-emit/websocket.html)、[单聊发送](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_messages.post.html)。

**安全边界**：启用即同意关联对话、主动消息离开本机进入 QQ；工具仍经过 Agent → Sentinel。发送 `msg_type=0`，不使用 Markdown、图片和 URL 卡片；QQ 文本接口未提供关闭预览参数，因此输出中的 http(s)/www 链接会断开 URL 语法。由于账号按钮权限尚未核实，所有 QQ 审批均提示「请在桌面端审批」，文字 `approve`、`yes` 或交互事件绝不批准。主动发送仍受平台权限和限额限制，失败写固定错误提示，不记录原始响应或凭据。群聊、转发卡片、引用和附件暂不处理。

AppSecret、白名单和映射存于 `WISP_DATA_DIR/channels/qq.json`，与 Telegram 一样不进入 agent workspace 或 secrets 表；Access Token 只驻留内存并自动刷新。数据目录应仅当前用户可读。已用假网关和 MockTransport 测试，没有填入真实凭据；真实接入、权限选择和人工试用留给用户。

### Telegram 机器人（P8）

先从 BotFather 获得自己的 token，在 Settings → Telegram bot 输入 token 和允许的 Telegram 用户 ID，默认创建独立对话。也可保存 token 后生成一次性配对码，在 5 分钟内私聊机器人发送 `/pair <配对码>`。配对码最多尝试 10 次，成功即失效。Main 模式会把 Main 对话内容转发到已关联私聊，应明确选择后再用。

环境变量也可配置：`WISP_TELEGRAM_TOKEN`、`WISP_TELEGRAM_ALLOWED`（逗号分隔用户 ID）、`WISP_TELEGRAM_THREAD`（`side` / `main`）；环境配置优先，配置了环境白名单时需先移除它才能在 Settings 配对。留空白名单默认拒绝全部消息。长轮询只出站，不开放入站端口；仅接受本人私聊，群聊、转发、机器人消息均丢弃。

**安全边界**：这是用户主动开启的出网渠道，关联对话、主动消息和审批详情会发到 Telegram。所有内容为纯文本且禁用链接预览；模型仍不能绕过 Sentinel 执行工具。审批只接受绑定用户/私聊/对话的 HMAC 一次性按钮，验证待审批状态和可选授权范围；输入 `approve` / `yes` 不会审批。长审批详情改在桌面端处理，避免截断误批。依据 [Telegram Bot API](https://core.telegram.org/bots/api) 实现，未填写真实 token，真实接入待用户验收。

token、签名密钥、白名单和会话映射存入 `WISP_DATA_DIR/channels/telegram.json`，不进入 agent 可读的 `secrets` 表或 workspace。该文件含明文凭据，请限制数据目录到当前系统用户可读（Windows 使用目录 ACL）；不要分享或提交它。Settings 不回显 token，HTTP 日志做凭据脱敏。重启会使旧审批按钮失效，请用桌面审批。

### 桌面宠物（P7）

`desktop/` 提供透明、置顶的原创 Wisp 精灵：拖动贴边，点击打开 Main 气泡聊天；等待审批时举牌，后台运行时打盹。审批沿用现有 Sentinel API。右键可打开完整界面、Goals、暂停主动消息或退出。

安装和启动（Electron 43 的 `npm install` 不再自动下载运行时，需要多一步）：

```powershell
cd desktop
npm install
node node_modules\electron\install.js   # 下载 Electron 运行时（约 100 MB，只需一次）
npm start
```

- 桌面端从仓库 `.venv` 启动自己的后端，端口自动挑一个空闲的本机端口（也可用 `WISP_DESKTOP_PORT` 指定），所以不会和占用 8765 的其他程序冲突；它从不接管不是自己启动的进程，退出时只关掉自己的后端。数据目录同 `WISP_DATA_DIR`（默认仓库里的 `data/`）。
- 常驻托盘、不占任务栏：桌宠窗口不出现在任务栏，系统托盘里有一个 Wisp 小图标（颜色跟随资料设置）。左键点它显示/隐藏桌宠；右键菜单（也是桌宠的右键菜单）有：打开 Wisp、目标、显示/隐藏桌宠、暂停主动消息、开机启动（默认关闭，勾选后才写入）、退出。桌宠始终置顶（最高一级，失焦后也会回到最上层）；关掉完整窗口不会退出，再次启动只会把桌宠叫出来。Windows 11 默认把新托盘图标收在 ^ 里，拖出来一次即可常显。
- 有 `DEEPSEEK_API_KEY` 时桌面端默认两层：日常消息用便宜快速的 `deepseek-v4-flash`；Flash 出错（工具名/参数错、死循环、到步数上限）、目标规划和完成验收时由 `deepseek-v4-pro` 接手；想直接问 Pro，在消息开头加 `/pro`（网页端同样有效）。显式设置的 `WISP_BRAIN` / `WISP_PLANNER` / `WISP_EXECUTOR` 优先；没有 key 则是离线演示脑。
- 收起时是 160×160 的精灵；有新消息时窗口向左上展开成气泡（精灵位置不动），8 秒后收回，点气泡打开聊天；聊天展开后消息直接进对话。审批卡先写「要做什么、为什么要批」，作用范围和允许/拒绝按钮一眼可见，完整参数点「详情」查看。
- 安全：渲染进程启用 context isolation 和 sandbox、禁用 Node，仅暴露拖动及菜单 IPC；所有框架（包括 Artifact 的 iframe）只能在本机后端的源内跳转，外部链接只用系统浏览器打开 http(s)，权限请求一律拒绝。
- 已在 Windows 实机验收：透明置顶、气泡展开/收回、聊天、审批（拒绝后 Sentinel 记录 denied、Wisp 回复未发送）。也可以先启动后端，用浏览器访问 `/pet.html` 预览。

## 快速开始

需要 Python 3.13 和 [uv](https://docs.astral.sh/uv/)。

```bash
uv sync
uv run python -m wisp            # 打开 http://127.0.0.1:8765
```

默认使用**离线演示大脑（DemoBrain）**，不需要任何模型或 API key，完整流程都能演示。
如果要接真实的 LLM（任意兼容 OpenAI chat-completions 的接口），可以设置下面的环境变量：

```bash
# PowerShell 示例：本机 llama-server（Qwen3.6-35B-A3B）
$env:WISP_BRAIN="openai"; $env:WISP_LLM_BASE_URL="http://127.0.0.1:8080/v1"; uv run python -m wisp
```

接 DeepSeek API（预设，默认 `deepseek-v4-pro`；key 只从环境变量读，Wisp 不保存）：

```powershell
$env:DEEPSEEK_API_KEY = "sk-..."
.\scripts\run-deepseek.ps1                       # 或 -Model deepseek-v4-flash
.venv\Scripts\python scripts\deepseek_smoke.py   # 实测：收件箱分诊 + 注入邮件不被执行
```

DeepSeek V4 会先思考再回答，它的 API 要求回放的 assistant 消息带上 `reasoning_content`（工具调用那一轮要原样带回）。`deepseek` 预设会自动处理；本机 llama-server 路径则把这个字段去掉，行为和以前完全一样。思考内容只在本次运行的上下文里，不入库，也不显示给用户。

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `WISP_DATA_DIR` | `data` | SQLite 数据库和 agent 工作区（`workspace/files`、`workspace/memory`） |
| `WISP_BRAIN` | `demo` | `demo`、`openai`（任意 OpenAI 兼容接口）或 `deepseek`（DeepSeek API 预设） |
| `WISP_LLM_BASE_URL` / `WISP_LLM_MODEL` / `WISP_LLM_API_KEY` | 随预设：`openai` → `http://127.0.0.1:8080/v1` / `local` / `none`；`deepseek` → `https://api.deepseek.com` / `deepseek-v4-pro` / `$DEEPSEEK_API_KEY` | 显式设置时优先于预设 |
| `DEEPSEEK_API_KEY` | — | `deepseek` 预设的 key；`scripts/dsh_delegate.py`（经由 dsh）也用它 |
| `WISP_PLANNER` / `WISP_EXECUTOR` | 未设置 | 两层模型：各填 `deepseek` / `openai` / `demo`，可用 `WISP_PLANNER_MODEL`、`WISP_EXECUTOR_BASE_URL` 等覆盖；只设一个时另一个用主 brain；都不设就是单 brain |
| `WISP_TICK_SECONDS` | `10` | 后台调度器每隔多少秒检查一次到期的任务、目标和事件 |

两层模型示例（DeepSeek 规划和验收，本机 Qwen 执行）：

```powershell
$env:DEEPSEEK_API_KEY = "sk-..."; $env:WISP_PLANNER = "deepseek"; $env:WISP_EXECUTOR = "openai"
uv run python -m wisp
```

跑评测（不在默认 pytest 里；结果写到 `evals/out/<时间>-<brain>/metrics.json` 和 `report.md`）：

```powershell
uv run python -m evals.run --brain demo --set smoke    # 离线，几秒
uv run python -m evals.run --brain local --set all     # 本机 llama-server（127.0.0.1:8080）
uv run python -m evals.run --brain routed --set all    # DeepSeek planner + 本机 executor
```

运行测试：

```bash
uv run pytest -q
```

测试一共 370 个（另有 12 个 JS 单元测试：7 个 Markdown 和 5 个宠物状态/窗口策略测试，由 pytest 调用已有 Node 运行，不依赖 Electron）：

- 单元测试：sentinel、guard、scheduler、openai_brain、deepseek_brain、clock；
- 下一阶段：`test_goals.py`（Goal Runner，含 30 个模拟日的目标）、`test_goal_review_fixes.py`（独立复审发现问题的回归测试）、`test_compression.py`（滚动摘要与污点）、`test_events.py`（事件唤醒）、`test_routing.py`（分层与升级）、`test_p24_review_fixes.py`（第二轮独立复审的回归测试）、`test_evals_smoke.py`（评测框架冒烟）；
- agent 循环测试；
- HTTP API 测试；
- `tests/test_security.py`：针对独立验收发现的每个问题做的回归测试；
- `tests/test_feed.py`、`tests/test_feed_api.py`：Feed、Spaces、置顶（第二轮补强加入）。
- `tests/test_pet.py`、`tests/test_telegram.py`、`tests/test_qq.py`：桌面资源与状态机、Telegram MockTransport 完整审批链路、QQ 假网关及桌面审批回退。

**验收方式**：功能写完后，派了一个没参与开发的子代理做黑盒加灰盒验收。它在自己的端口和数据目录上起服务，再用一个「假 LLM」直接发出恶意工具调用，模拟被提示注入的模型。它报告了 1 个严重问题和 8 个主要问题。逐条核实属实后全部修复，并补了回归测试。随后让同一个子代理对修复版本做**交叉复验**，复验确认了大部分修复，同时发现修复本身引入的新问题和几处仍然存在的漏洞（挂起动作把不可信内容回放进聊天、批准后没有重新检查、`user.md` 被内联进提示词、报错信息没有脱敏、可通过 Artifact 导航外泄等）。这些问题在第二轮修复，并补了第二批回归测试。第三轮复验确认六项全部修好，只剩几处小问题：挂起的读邮件动作会回显标题、重复请求合并的范围太宽、Artifact 卡片丢失、少一种 URL 编码变体、畸形主机名导致整轮报错。这些也已修复并补上测试。README 里它指出的夸大表述也已经更正。最后用本机 Qwen 实跑一遍，确认真实 LLM 路径依然可用。

**第二轮补强（登录后取证）**：用用户本人已登录的 Muse 账号补抓了登录后的界面和前端代码（见 docs/research.md 第 4 节），据此新增 Feed、Spaces 和对话置顶。边界清楚的部分交给本机 Qwen 写：`wisp/feed.py`、前端的 Feed 页和侧栏 Spaces；测试和涉及污点规则的接口由我先写。本机 Qwen 还做了一遍交叉代码审查（没发现实际问题），并在浏览器里实际点过 Feed、Discuss、置顶、新建和删除空间。

**下一阶段的验收方式**：P0–P4 每个阶段单独提交，全量测试通过才提交。P1 完成后另派一个没参与开发的子代理（opus）做对抗式复审：它写了 7 个探针，确认了 5 个问题（授权在目标删除、id 被复用后被继承；已存授权能绕过「读过外部内容后持久修改要问」——这个问题对记忆和任务早就存在；审批卡截断内容；1970 年以前的唤醒时间会让整次运行崩溃；运行中回复被退避覆盖）。我逐条复现后修复，见提交 `fix(P1)` 和 `tests/test_goal_review_fixes.py`。

### 五分钟演示脚本

1. 首次打开会进入引导流程：给 agent 起名字、换头像、选沟通风格 → 选择要连接的服务 → 选第一个后台任务。
2. 在 Chat 里点建议「Triage my inbox」。agent 会读收件箱、汇总新邮件。其中一封垃圾邮件里藏了提示注入，会被标出来并忽略；验证码和重置密码链接会被过滤掉，agent 自己也看不到。
3. 输入 `email dana@teammail.example saying the 21st works`，聊天里会出现一张琥珀色**审批卡**。可以选择授权范围：一次、本轮、1 小时或永久。批准之前，邮件不会发出去。
4. 输入 `Buy a dotted notebook`。购物每次都要审批，审批卡上会显示具体金额，付款用一次性虚拟卡。
5. 输入 `Help me run a 10k by spring`，Goals 页面会生成带步骤的计划，并挂上每周回顾的后台任务。
6. 连续发 `Make me a spending tracker` 和 `Remember that I'm vegetarian`，不用等第一条回复完，即使第 4 步的购物审批还没处理也没关系：两条都会得到回复，购物动作在你批准后自动完成。生成的 Artifact 是一个沙箱里的交互式小应用，同时会出现在 Library 里。注意：第 2 步读过收件箱之后，主对话就包含了私有数据和外部内容，所以这一步创建 Artifact 和写记忆也会先弹出审批卡，原因见下面的「污点」规则。可以选「Always allow」免去后续审批。
7. 点左上角头像打开状态面板，可以看到 Activity（审计日志）、Upcoming（后台任务，支持立即运行、暂停、查看运行历史）、Approvals 和 Identity & memory（可以直接编辑记忆文件）。
8. 到 Settings → Try it out，点「Deliver a new email」，再在 Upcoming 里点 Run now。只有结果有变化时，agent 才会主动发消息（发消息的门槛由「Speaks up」档位控制）。

## 设计取舍

### 为什么跨运行只带结构化状态

后台运行每次都从干净上下文开始，只带目标的结构化状态，不带上一次的对话：

- **注入不会搭便车**：上一次运行读过的邮件正文、网页原文不会原样出现在下一次的上下文里，能出现的只有 agent 自己写的进度日志，而且带标记（见下一节）。
- **成本有上限**：一次唤醒的提示词大小由「步骤 + 最近 8 条日志」决定，不会随目标运行的天数增长。
- **可审计、可修改**：你在 Goals 页面看到的，就是下一次运行能看到的全部记忆。你可以改步骤、清除阻塞、把某条日志标记为已审阅。
- 代价是 agent 必须主动记账。所以没记日志时，Wisp 会把它的结束语存成一条 `summary` 日志；没安排唤醒时，Wisp 会按退避规则替它安排。

### 污点如何在进度日志和摘要里传播

两个标记，含义不同：

| 标记 | 含义 | 后果 |
|---|---|---|
| tainted | 上下文里有私有数据 | 出网要审批；建 Artifact 要审批 |
| untrusted | 上下文里有外部内容（邮件、网页） | 持久修改逐次审批；产出的文字也标成 untrusted |

**进度日志（目标）**
- 目标状态本身就是私有数据，所以每次目标运行都从 tainted 开始。
- 运行中只要读过外部内容，之后写的日志、`next_action`、阻塞项都标为 untrusted。
- 下次喂回时，这些条目放在 `<untrusted>` 标签里（会转义伪造的闭合标签），并且这次运行**一开始就是 untrusted**。这一点是关键：否则 agent 只要换个说法复述一遍，注入内容就被「洗白」成了可信日志。
- 只有你能清除这个标记（Goals 页面的「标记已审阅」），模型做不到。
- 目标的记账工具（记日志、完成步骤、安排唤醒）在 untrusted 运行里仍然放行，因为它们不改变指令，后果也有硬上限（最小间隔、最远时限、预算），写下的内容又都带着标记。会改变「指令」的操作——完成目标、改标题/备注/步骤、建目标、订阅事件、开 Autopilot、排新的定时任务——要么逐次审批，要么在目标运行里直接拒绝。
- 定时任务的上次结果 `last_result` 同样回喂，并按上次运行的标记包标签、继承污点；标记未知（旧数据）按不可信处理。

**滚动摘要（对话）**
- 每条 agent 消息都记录写下它时是否已读过外部内容。
- 压缩时分**两条通道**：可信消息（用户的话、干净的 agent 消息）和不可信消息分别由两次独立调用摘要。可信摘要的输入里根本没有外部内容；不可信摘要的输入包在标签里，提示词要求用转述语气，产出永远只放在 `<untrusted>` 里喂回。
- 摘要调用**不给任何工具**，所以摘要过程中什么都执行不了。
- 摘要行本身记着 tainted/untrusted，对话的标记只增不减。哪怕对话行上的标记丢了，摘要也会把污点带进下一次运行（有测试）。
- 结构上保证「注入内容只出现在标签里」，再由 Sentinel 兜底：即使模型照着标签里的文字去发信，发信仍然要审批。两层都有测试。

### 其他取舍

- **事件唤醒的原因由 Wisp 自己拼**（「新邮件 #12 匹配订阅 #3」），只含编号，所以是可信文字；邮件正文要 agent 调 `mail_read` 才看得到，照常打标记。
- **分层模型只改变「谁来想」**：planner 和 executor 的工具调用走同一个 `execute_tool → Sentinel`。升级时被丢弃的 executor 回复不会被执行。
- **Goal 授权范围「Allow for this goal」仍按主机精确匹配**；目标删除时连同授权和待审批一起清掉，也不会被之后复用同一 id 的新目标继承。

## 技术栈和选择理由

| 选择 | 理由 |
|---|---|
| **Python 3.13 + FastAPI** | agent 循环、工具调用、后台调度都是 asyncio 的天然场景；FastAPI 的类型校验和 TestClient 让 API 很好测。也和用户现有的 Python / uv 工具链一致。 |
| **SQLite（标准库 sqlite3）** | 对应原产品「每个用户一台 VM、VM 就是数据的唯一记录」：一个用户一个文件，零运维、可备份。 |
| **SSE（Server-Sent Events）** | agent 主动发消息、状态变化、审批卡都是服务端往客户端单向推送，SSE 比 WebSocket 简单，浏览器断线也会自动重连。 |
| **原生 JS ES 模块，无构建步骤** | 一共只有 6 个视图，不值得引入 React 加打包链。`uv run` 一条命令就能启动。 |
| **OpenAI 兼容的 brain 接口 + 离线 DemoBrain** | 同一套工具和 Sentinel 管线，可以接本地 llama-server（Qwen）、DeepSeek、OpenAI 等。DemoBrain 是确定性的，所以演示和测试都不依赖模型。 |
| **httpx** | 真实的网页抓取，以及 LLM 调用（测试时用 MockTransport 注入假响应）。 |

## 架构

```
浏览器（web/）──REST + SSE──► FastAPI（wisp/app.py）
                                 │
       ┌─────────────────────────┼─────────────────────────────┐
   Agent 循环（agent.py）    Scheduler（scheduler.py）            Ideas / Feed
   ├ 滚动摘要（两条通道）     ├ 事件：新邮件 → 订阅 → 提前唤醒
   └ 分层：planner / executor ├ 定时任务（回喂 last_result）
       │                     └ Goal Runner（goals.py）：结构化状态 → 干净上下文的后台运行
       │  每次工具调用都要经过 ▼   （时间来自可注入的 Clock：clock.py）
   Sentinel（sentinel.py）：策略、授权、审批、出网规则、凭据替身
       │ 放行后才执行
   Tools（tools.py）→ Connectors（connectors.py：Mail / Calendar / Shop 是本地模拟，Web 是真实 HTTP）
       │
   Guard（guard.py）：不可信内容加标签、提示注入检测、验证码和重置链接过滤
```

- **非回合制对话**：agent 运行期间，新的用户消息会在下一步并入上下文。如果 agent 正在等某个审批，这时又来了新消息，那个待审批的动作会被「挂起」，对话继续往下走；用户批准后，动作自动执行并回报结果，拒绝则提示不会执行。批准后会**重新经过 Sentinel 检查**（这期间关闭了连接或改成「永不」，动作就不会执行）。如果结果是外部内容（网页、邮件），聊天里只显示一句完成提示，不会把内容贴回来。同一个对话里，目标和内容完全一致的请求不会重复弹出审批。用户随时可以点 Stop：运行会被取消，未决审批会过期（包括被挂起的动作），没来得及处理的消息会明确提示被丢弃。
- **Sentinel 是唯一的放行者**：agent 只能「提议」动作，具体规则如下：
  - 读操作默认放行；
  - 写操作，以及 POST 等非 GET 的出网请求，默认要问；
  - 购物永远要问，且只能授权单次；
  - 用户可以把任何一类动作设为「永不」。
  - 参数不合法的调用（比如收件人为空）在请求审批之前就会被拒绝。
- **授权粒度**：once / run（本轮）/ task（某个后台任务）/ goal（某个目标）/ hour / always。授权精确绑定到连接器、方法和目标（收件人或主机名），**不会**扩成通配符。
- **污点规则**：
  - 一个对话只要读过私有数据（邮件、日历、记忆、文件），它之后所有轮次的出网请求都失去自动放行，创建 Artifact 也要审批，因为这些数据已经在历史上下文里了。
  - 后台任务把摘要推送到主对话时，主对话同样会被标记。
  - **常驻记忆**：对话和目标运行会把记忆文件 `user.md`（最多约 6000 字）放进系统提示词，像 Muse 那样始终记得你；agent 会主动把你说的长期事实和偏好记下来（来自邮件或网页的内容不记）。代价是：记忆一旦有内容，这个对话就算接触过私有数据，此后出网和创建 Artifact 都要审批。记忆为空时不加污点；定时任务仍按需用 `memory_read` 读取。读过外部内容之后写记忆仍要审批（防注入）。
  - 后台任务每次从干净的上下文开始。
- **对 agent 自身的持久修改也要过 Sentinel**：涉及记忆文件、定时任务、工作区文件和 Artifact 更新。
  - 改 `identity.md`（agent 的人设和指令）总是要问；
  - 这个对话里只要读过外部内容（邮件或网页），其他持久修改（记忆、任务、目标、空间、订阅）都要逐次问，而且这条规则排在已存授权之前，只提供「允许一次」，防止注入被持久化。
  - 目标运行只能改自己的目标；不能开关 Autopilot、改预算、订阅事件或新建目标；排新的定时任务要问。这些拒绝规则也排在授权之前。
- **硬规则**：
  - 只允许 http(s) 协议；
  - 拦截表里的有害站点直接拒绝，主机名末尾带点也会先归一化；
  - 目标解析到任何非全局地址时拒绝（私网、回环、链路本地、CGNAT 100.64/10、保留段，以及 IPv4 映射地址），防 SSRF；
  - 不自动跟随重定向，每一跳都要重新经过 Sentinel。
- **凭据替身**：agent 只能看到 `wsp_sur_…` 这样的替身 token，Sentinel 在网络边界（URL 的路径和查询串、请求头、请求体）才换成真实值。替身出现在主机名或端口里会被直接拒绝。
  - 绑定了主机名的凭据发往别的主机，直接拒绝；
  - 没绑定主机名的凭据，每次发送都要审批；
  - 所有工具结果（包括报错信息）在交给模型之前，都会对凭据做脱敏，覆盖原文、JSON 转义和常见的 URL 编码变体。这只是尽力而为：凭据被任意变形后（比如 base64）回显的情况，无法识别。
- **不可信内容不在应用的源上渲染**：
  - Artifact 带着沙箱 CSP 提供（`sandbox allow-scripts allow-forms; default-src 'none'; … form-action 'none'; base-uri 'none'`），再放进 sandbox iframe。它不能 fetch，不能提交表单，也拿不到应用的 cookie 和 API。
  - 工作区文件一律以附件形式下载，并附带 `nosniff` 和 sandbox CSP。
- **本机 Web 防护**：
  - 只接受 Host 为 127.0.0.1 或 localhost 的请求，防 DNS rebinding；其他主机可以用 `WISP_ALLOWED_HOSTS` 追加；
  - 所有修改状态的 API 都必须带 `X-Wisp: 1` 请求头，跨站页面在没有 CORS 预检的情况下发不出这个头，借此防 CSRF。

## 功能对照表（原产品 vs Wisp）

图例：✅ 已实现　◑ 部分实现或简化　✗ 未实现

| 原产品功能（出处见 docs/research.md） | Wisp | 说明 |
|---|---|---|
| 一条长主对话，非回合制，可以连发、打断 | ✅ | 运行中的新消息在下一步并入；等审批时来了新消息，会把待审批动作挂起，批准后自动执行；有 Stop |
| 侧边对话（side chats） | ✅ | 新建、自动命名、归档、置顶；从 Goals 或 Feed 点「Discuss」会开一个侧聊 |
| Feed：按用户的 feed prompt 生成的动态流 | ✅ | 可编辑 feed prompt 并点 Generate；卡片来自后台任务结果和 Ideas，按 prompt 关键词排序；喜欢、Discuss、Let's do it（建议类卡片）、「为什么看到这条」、隐藏；卡片带来源链接（后台结果里的第一个 http(s) 链接，或关联的目标）。原产品还有图片、评论和多个 prompt 切换，这里没做 |
| Spaces：带自己说明的对话分组 | ◑ | 侧栏新建，或在对话里说「make a space about X」/「帮我建一个关于 X 的空间」；侧栏分组显示、删除；空间里的对话会把说明带进系统提示词。agent 建空间每次都要审批（说明会在空间内长期生效）。不能共享给别人 |
| 聊天气泡、消息分组、删除消息、全局搜索 | ✅ | agent 的消息按 Markdown 渲染（`web/markdown.js`：先整体转义，再只还原粗体、斜体、行内代码、代码块、列表、标题和 http(s) 链接；不允许原始 HTML 和其他 URL 协议）；用户消息按纯文本显示 |
| 中文模式 | ✅ | Settings → 「中文 / English」切换。界面文字由 `web/i18n.js` 按词典（`web/i18n/zh.json`，由本机 Qwen 翻译）就地替换，聊天内容、用户输入和对话标题不翻；接真实模型时系统提示词要求用简体中文回复（`NOTHING NEW` 标记保留英文）。离线演示脑在中文模式下也能用：`wisp/zh.py` 把常见中文说法映射到英文意图，再把回复模板翻成中文（只覆盖演示脚本那类说法，更自由的中文请接本机 Qwen） |
| 自定义名字、头像、沟通风格 | ✅ | 引导流程和 Settings 里都能改；头像是 emoji 加主题色，「换个造型」会轮换 |
| 头像下显示当前在做什么，点头像打开状态面板 | ✅ | 面板有 Activity / Upcoming / Approvals / Identity & memory 四个标签 |
| 完整的活动审计日志 | ✅ | 工具调用、审批、拦截、注入告警、主动消息都会记录 |
| 记忆文件，用户可以直接读和改 | ✅ | `identity.md`（人设）和 `user.md`（关于用户的事实） |
| Goals：拆解目标、制定计划、跟踪进度 | ✅ | 子目标或步骤、进度条、完成和重新激活、重命名、删除、关联的后台任务；**Autopilot**：跨天自动推进、进度日志、下次唤醒、阻塞/提问、预算（Wisp 新增，原产品没有公开这一层） |
| Goals 子目标拖拽排序和换父节点 | ◑ | API 支持修改 `position` 和 `parent_id`，并校验父节点存在、不成环；界面没有做拖拽 |
| Ideas：根据目标、收件箱、日历生成建议 | ✅ | 按规则生成，并随状态自动对账；Start 会把对应提示发到聊天；也可以点「不感兴趣」 |
| Ideas 由模型生成，可分享 | ◑ | agent 可以用 `idea_add` 工具添加建议；不支持分享 |
| 后台持续工作（定时或事件触发） | ✅ | 定时任务、「立即运行」和停止；新邮件按发件人/关键词唤醒订阅的目标或任务（带去抖）；目标可以自己安排下次唤醒。事件目前只有「新邮件」 |
| 主动消息门槛高，主动程度可调 | ✅ | 只有结果有变化才推送；用户要求的提醒即使在「关」档也一定送达；分 关 / 仅紧急 / 有用时 / 经常 四档 |
| Artifacts：可交互产出，在聊天里发送，也独立存在 | ✅ | 沙箱 HTML 小应用，聊天里显示卡片，Library 里也能找到 |
| Library（artifacts、documents、media、files） | ◑ | 只有 artifacts 和工作区文件，没有 media 和 podcasts |
| 结构化审批卡（确定性 UI，不走对话） | ✅ | 审批结果直接回到 Sentinel；聊天内卡片和面板里的 Approvals 标签保持同步 |
| 授权：一次、会话、任务、限时、永久 | ✅ | |
| 每个连接器区分读和写，默认值可改 | ✅ | Settings → Permissions 是一张矩阵 |
| 已授予的权限可以查看和撤销 | ✅ | Standing permissions |
| Sentinel 管 agent 的所有出网请求：SSRF、拦截表 | ◑ | 管住了 agent 的 `web_fetch`。Artifact 被 CSP 禁止 fetch 和提交表单，但浏览器不允许 CSP 阻止 iframe 自身跳转（见已知差距）。DNS 会解析两次，理论上存在 rebinding 竞态 |
| 污点出网 | ◑ | 按对话粒度持久生效，覆盖后台摘要和记忆读取（原产品是 eBPF 加 LSM 做到进程级） |
| 凭据替身，在网络边界注入 | ✅ | 覆盖 URL 路径和查询串、请求头、请求体；支持把凭据绑定到主机名；未绑定的凭据每次都要审批；结果和报错中的凭据会尽力脱敏，覆盖原文、JSON 转义和常见 URL 编码（更隐蔽的变形，比如 base64，覆盖不到） |
| 不可信内容加标签，提示注入检测 | ◑ | 用正则启发式检测，原产品是分类器集成 |
| 邮件过滤验证码、重置密码链接、魔法登录链接 | ◑ | 能处理：正文和标题、关键词在前或在后、带空格或横杠分组的验证码、带关键词的链接。处理不了：没有关键词的魔法链接（需要分类器）。宁可误伤：「PIN」旁边的电话号码也会被遮掉 |
| 购物：每次审批，使用一次性虚拟卡 | ✅ | 模拟商店；虚拟卡绑定商户和金额，10 分钟内有效 |
| 连接邮件和日历 | ◑ | 本地模拟服务加示例数据，没有真实的 OAuth |
| 连接 Instagram、WhatsApp、语音、实时头像视频 | ✗ | |
| agent 自己写连接器、造工具 | ◑ | 有工作区文件读写（只能作为附件下载，不会在应用里渲染）；不执行代码，出于安全考虑刻意没做 |
| 每个用户一台持久的 Linux VM、终端、子代理集群 | ✗ | 单进程；数据在本地 SQLite 和工作区目录里 |
| 用户可以旁观并接管的共享浏览器 | ✗ | Web 能力是 HTTP 抓取加 HTML 转文本，没有可视化浏览器 |
| 凭据录入的浏览器表单代填 | ◑ | 有安全存储和替身机制，没有往浏览器表单里自动填 |
| 引导流程（身份 → 连接 → 起步任务 → 标签页介绍） | ✅ | 标签页介绍简化成一条提示 |
| agent 给出选项让用户选 | ✅ | `ask_options` 会在聊天里渲染成选项按钮 |
| 共享 agent、Trusted network、开发者平台、语音通话、播客、机密 VM（CVM） | ✗ | 登录后的界面和打包代码里都有这些功能，不属于核心流程 |
| VM 检查点和恢复 | ✗ | 数据就是一个 SQLite 文件，可以直接复制备份 |
| 付费档和用量上限 | ✗ | |
| 移动端 App | ◑ | Web 界面做了响应式适配（小于 820px 会切换布局） |

## 已知差距和限制

- **DemoBrain 是规则路由**，只认得演示脚本里的那类说法，听不懂时会给出选项卡片；目标推进是确定性的「一天做一步」。要获得真正的通用能力，请接 LLM（`WISP_BRAIN=openai` 或 `deepseek`）。已经实测：本机 Qwen3.6-35B-A3B 通过 llama-server 能正确完成收件箱分诊和发信审批（约 12 秒），并拒绝了邮件里的提示注入。
- **安全边界是应用层的**：Sentinel、Guard、沙箱都运行在同一个进程里，没有原产品那种 systemd-nspawn、privsep、eBPF 级别的隔离。适合演示和个人本地使用，不能当作对抗真实攻击的安全保证。
- **提示注入检测是正则启发式**，存在漏报和误报。真正的防线是：出网、写操作和持久修改都要审批，加上不可信内容标签和污点规则。
- **Artifact 可以把自己的 iframe 导航到外部地址**（例如 `location = "https://…?data"`）。CSP 没有能禁止这一点的指令。因此在含私有数据或外部内容的对话里创建 Artifact 需要审批；批准后，Artifact 内容理论上可以被它自己带出去。Artifact 不能 fetch，不能提交表单，也读不到应用数据。在桌面端（Electron）里这个缺口已经补上：任何框架（包括 Artifact 的 iframe）跳到 Wisp 自己的源以外都会被拒绝（`will-frame-navigate`）。
- **凭据脱敏是尽力而为**：能识别原文、JSON 转义和常见的 URL 编码变体；站点如果把凭据做了其他变形（比如 base64）再回显，无法识别。
- **DemoBrain 一次只处理一条消息**：连发多条时按顺序逐条回答。真实 LLM 会一次看到所有新消息。
- **DNS 二次解析竞态**：Sentinel 检查时解析一次，httpx 连接时再解析一次，理论上可能被 DNS rebinding 利用。要根治，需要把连接固定到检查过的 IP 上。
- **事件只有「新邮件」一种**，而且邮件是本地模拟服务；不同任务和目标可以并发，同一个不会重叠运行。
- **评测的真实模型数字取决于模型和场景**：10 个场景只是起点（计划扩到 20–30 个）；Step 3 本机与 routed 重跑因 CUDA 初始化失败跳过，历史数字不能代替新结果。
- **单用户，没有登录**：只接受 localhost 的 Host 头，并用 `X-Wisp` 头防 CSRF。如果要对外暴露，需要自己加认证。
- **内置浏览器预览**：Claude 桌面应用的内置浏览器面板不会加载 iframe，所以在那里看 Artifact 弹窗是空白的。用普通浏览器打开，或者点「Open in new tab」即可（已用 headless Chrome 截图确认渲染正常）。

## 目录

```
wisp/        后端：app（API）、agent（循环、摘要、分层）、sentinel（授权）、guard（注入检测和过滤）、
             goals（Goal Runner）、scheduler（任务、目标、事件）、clock、tools / connectors、
             brain（OpenAI 兼容 / DeepSeek / Demo / Routed）、ideas、feed、db
web/         前端：index.html、style.css、app.js、i18n
desktop/     Electron 壳（自选端口、气泡/聊天尺寸切换）、最小 preload、导航与框架跳转策略
evals/       评测：harness、run（CLI）、report、scenarios/*.yaml
scripts/     run-deepseek.ps1、deepseek_smoke.py（真实模型实测）、dsh_delegate.py（委派给 DeepSeek Harness）
tests/       pytest
docs/        调研记录
```
