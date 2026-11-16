# 原产品调研记录（Meta Muse）

调研日期：2026-11-15。只记录可公开获取的信息；原产品需登录且仅限美国，未注册账号、未访问登录后的界面。

## 1. 产品身份（已核实）

| 项 | 内容 | 来源 |
|---|---|---|
| 名称 | Muse（Meta 的个人 AI Agent），官网 muse.ai | Wikipedia「Muse (AI agent)」、ai.meta.com/muse |
| 发布 | 2026-09-08，美国，iOS / Android / Web / macOS | Wikipedia |
| 定位 | 长时运行、代替用户做事的 agent，而不是一问一答的聊天机器人 | ai.meta.com/muse FAQ |
| 内部代号 | Hatch（安全博客脚注；前端页面名也都是 `hatch.*`） | muse.ai 安全博客 + JS bundle |

> 注意歧义：「Muse」还是 Meta 的模型家族名（Muse Spark / Muse Ember），以及无关的 muse.ai 视频托管旧产品。本项目复刻的是 **agent 产品**。

## 2. 公开资料中的功能描述（摘要，非原文）

来源：muse.ai 落地页、ai.meta.com/muse FAQ、博客《How We Designed Muse》《How We Built Safety Into Muse》。

- **一条长主对话 + 侧边对话（side chats）**：不是一问一答，可以连发多条、随时打断；用气泡区分每条消息；记忆跨对话保留。
- **可定制的 agent 身份**：名字、头像、沟通风格（vibe）。
- **透明度**：头像下方显示当前在做什么；点头像打开完整活动日志和已批准的权限；记忆文件可直接读和改。
- **Goals 标签页**：把目标拆成可执行计划，跟踪进度；可以在页面上操作，也可以在聊天里讨论。
- **Ideas 标签页**：根据目标、习惯和对话主动生成建议；新用户引导期还会给提示。
- **主动性**：按计划或事件在后台持续工作；后台完成后会判断结果值不值得告诉用户，只在有新东西或需要输入时通知；主动程度可以关、调低、调高。
- **Artifacts**：通过聊天发送、也能在聊天外独立存在的交互式产出（行程单、开支追踪器、仪表盘等）。
- **确定性控件**：结构化的审批卡片（允许 / 拒绝），以及凭据安全存储。审批不经过对话，直接在客户端界面里做。
- **授权粒度**：一次性、会话级、任务级、限时、永久；Sentinel 决定给用户看哪些选项。只读、已经授权过、低风险的动作直接放行。FAQ 的说法是「允许一次 / 总是允许 / 拒绝」，每个连接都能改默认值。
- **Sentinel**：连接器动作和所有出网请求的唯一授权方，agent 无法绕过；按连接器策略判定 allow / deny / ask。
- **读写分离**：连接器区分读和写权限，并在 OAuth scope 之外提供更细的单项开关。
- **凭据替身（surrogate）**：agent 只能拿到替身 token，到网络边界才由 Sentinel 换成真实凭据。
- **污点出网（tainted egress）**：进程读过用户数据就会被标为 tainted，tainted 的请求失去自动放行，回到审批流程。
- **SSRF 防护**：公网域名解析到内网地址时拒绝；有已知恶意站点拦截表。
- **邮件过滤**：邮件连接器会过滤一次性验证码、重置密码链接和魔法登录链接。
- **提示注入防护**：外部数据进入上下文时标记为不可信，同时有独立分类器检测注入。
- **购物**：每次结账都要人工审批并显示具体明细；使用一次性虚拟卡，绑定商户、金额和有效期。
- **浏览器**：用户可以旁观并随时接管；接管期间 agent 暂停。
- **VM**：每个用户一台持久的隔离 Linux 机器，带文件系统和终端；agent 能写代码、给自己造工具；数据持续备份，可以恢复。
- **定价**：免费档有用量上限，另有 $20 / $100 每月的付费档。

## 3. REA / 静态取证（muse.ai 公开落地页）

### 3.1 网络抓取：REA `capture_browser_scenario`

- 方法：headless Chromium 157 打开 `https://muse.ai/`，共 95 个请求。
- Evidence：`ev_0275190048a69387…`
- 观察到的请求源：
  - `muse.ai`：Next.js / Turbopack 的 `/_next/static/immutable/chunks/*.js`，以及 `/api/consent/status`、`/api/auth/native/restart`、`/api/falco`、`/monitoring`
  - `api.muse.ai`：`/patrique/videos/16x9`、`/patrique/images`（落地页媒体）
  - `auth.muse.ai`：`/aymh/`（Meta 账号跳转）
- 结论（推断）：Web 客户端是 Next.js 应用，登录走 Meta 统一账号。落地页本身不调用任何 agent 接口。

### 3.2 JS bundle 静态检索

- 下载方式：48 个 chunk，共 2.7 MB，只读取文本，没有执行。
- REA 的问题：`analyze_javascript_application` 在本机（Windows）的 source-transfer 阶段报 `Win32 87` 后失败，换成短路径后重试一次仍然失败，按规则没有再重复调用。之后改用 grep 做纯文本检索。
- **以下都是静态候选，不能证明线上一定能访问到。**

**前端路由表**（原文是对象字面量，这里按含义整理）：

| 路由 | 页面 |
|---|---|
| `/` | 主对话 |
| `/thread/new`、`/thread/:sessionId` | 侧边对话 |
| `/library/recent`、`/library/artifacts[/:slug]`、`/library/documents`、`/library/media`、`/library/files`、`/library/podcasts` | 资料库 |
| `/artifacts` | Artifacts |
| `/feed` | 动态 |
| `/ideas` | 建议 |
| `/goals`、`/goals/:goalId` | 目标 |
| `/connections` | 连接器 |
| `/shared-agents/*` | 共享 agent |
| `/space/:slug`、`/edit-space/:slug`、`/saved-space/:shortcode` | Spaces |
| `/checkpoints` | VM 快照 / 恢复 |
| `/platform/*` | 开发者平台 |

**UI 埋点事件名**（反映信息架构）：

- **状态面板**（点头像打开）：标签页有 activity / upcoming / approvals / agents / computer / mail / identity；还能看到 `status_soul_file`、`status_memory_file`、`status_task_run_now`、`status_task_delete`、`status_task_edit`、`status_task_view_history`、`status_task_manage_permissions`、`status_pending_approvals`、`status_actioned_approvals`、`status_activity_stop`。
- **聊天**：`chat_inline_approval_card` 及其 `_decision`、`_allow_options_menu_open`；`chat_background_approval_review`、`chat_option_select`（agent 给出选项让用户选）、`chat_search`、`chat_new_thread`、`chat_html_preview`、`chat_reply_message`、`chat_delete_message`、`chat_shopping_*`。
- **Goals**：`goals_detail_add_subgoal`、`goals_row_reparent_drag`、`goals_row_complete` / `_reactivate` / `_rename` / `_discuss`、`goals_tracking_section`、`goal_scheduled_task`、`goals_null_state_sample_card`。
- **Ideas**：`idea_card`、`idea_action`、`idea_feedback`、`idea_group_card`、`idea_share`。
- **引导流程（onboarding）**：`onboarding_flow_identity`（name / avatar_cycle / vibe / regenerate）→ `onboarding_flow_connectors` → `onboarding_flow_tasks`（挑选起步任务）→ 各标签页的 intro（chat / goals / ideas / library）。
- **设置**：`settings_permissions_*`（overview / connectors / defaults / approvals / protocols）、`settings_scoped_permission_change`、`settings_recipient_permissions_*`、`settings_secure_storage_*`、`settings_import_memory_*`。
- **浏览器**：`browser_session_take_control_click` / `release_control`、`browser_checkout_approval`、`browser_credential_capture_*`。

## 4. 登录后的补充取证（2026-11-15，用户本人的账号）

- 方法：通过 Claude in Chrome 扩展打开用户已登录的 muse.ai，只读浏览，没有在 Muse 里发送消息。抓到 Next.js（turbopack）前端的 112 个公开静态 JS chunk（约 27 MB，无需登录即可下载），离线分析。
- REA `analyze_javascript_application` 在 Windows 上仍然在 source-transfer 阶段报 Win32 87 失败（部分证据 `ev_c6f91ed0…`）；改用正则抽取，再交给本机 Qwen 归纳。
- 导航：Chat、Search、Feed、Ideas、Goals、Library、Create a space、Get the app、Settings；聊天头部有 Call 和 Invite；聊天面板可以停靠在其他页面旁边；状态面板分 Activity、Approvals、Identity；输入框带附件和语音听写。
- 路由：`/thread/main`、`/thread/new`、`/feed`、`/feed-shares/…`、`/ideas`、`/goals`、`/library/{artifacts,documents,files,media,podcasts,recent}`、`/spaces`、`/space/…`、`/connections`、`/connection-space/…`、`/artifacts`。
- HTTP 接口只有登录、同意、遥测、营销像素和 `/api/hatch/vm/wake` 这类外围接口；业务数据不走 REST，推测经由 VM 网关的长连接（遥测名里有 `gateway_connected`、`connect_vm`）。
- 从 1,681 个遥测事件名归纳出的功能（由本机 Qwen 分组，我抽查过）：Feed（feed prompt 编辑和切换、生成、反应、评论、「为什么看到」、隐藏、建议卡片的 build 动作）；Spaces（创建、共享、删除，侧栏 dock）；对话管理（置顶、重命名、归档、删除、排序）；内联审批卡和后台审批汇总；可接管的远程浏览器会话；购物结账；语音通话；播客；Trusted network；开发者连接器平台；机密 VM（CVM，PIN 和芯片相关流程）。
- 观察到的 Feed 页面：顶部是可编辑的 feed prompt 加 Generate 按钮；卡片有标题、时间、摘要和来源链接、配图，底部是喜欢、Discuss，建议类卡片还有「Let's do it」。「Create a space」不弹表单，而是在聊天框里预填「I want to make a space about」，由对话来建。
- 本节只记录产品结构，没有记录账号里的任何个人内容。

## 5. 没能核实的部分

- 业务数据的实时协议（VM 网关）没有抓到；第 4 节之外的登录后页面（Settings 细节、审批卡的真实样式）没有逐一查看。复刻版的交互是根据上面的功能描述和信息架构推断出来的。
