# Wisp：个人 AI Agent（Meta Muse 功能复刻）

Wisp 复刻的是 Meta 在 2026-09 发布的个人 AI agent **Muse** 的功能和交互：一个会替你干活、在后台持续工作、做难以撤销的事之前先问你的 agent。
项目只复刻功能，没有使用原产品的名称、Logo、图片和文案。界面、命名和视觉都是重新设计的。

调研过程和证据（官网、两篇官方博客、REA 抓包、JS bundle 路由表和埋点）见 [docs/research.md](docs/research.md)。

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

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `WISP_DATA_DIR` | `data` | SQLite 数据库和 agent 工作区（`workspace/files`、`workspace/memory`） |
| `WISP_BRAIN` | `demo` | `demo` 或 `openai` |
| `WISP_LLM_BASE_URL` / `WISP_LLM_MODEL` / `WISP_LLM_API_KEY` | `http://127.0.0.1:8080/v1` / `local` / `none` | 连接 LLM 的地址、模型名和密钥 |
| `WISP_TICK_SECONDS` | `10` | 后台调度器每隔多少秒检查一次到期任务 |

运行测试：

```bash
uv run pytest -q
```

### 五分钟演示脚本

1. 首次打开会进入引导流程：给 agent 起名字、换头像、选沟通风格 → 选择要连接的服务 → 选第一个后台任务。
2. 在 Chat 里点建议「Triage my inbox」。agent 会读收件箱、汇总新邮件。其中一封垃圾邮件里藏了提示注入，会被标出来并忽略；验证码和重置密码链接会被过滤掉，agent 自己也看不到。
3. 输入 `email dana@teammail.example saying the 21st works`，聊天里会出现一张琥珀色**审批卡**。可以选择授权范围：一次、本轮、1 小时或永久。批准之前，邮件不会发出去。
4. 输入 `Buy a dotted notebook`。购物每次都要审批，审批卡上会显示具体金额，付款用一次性虚拟卡。
5. 输入 `Help me run a 10k by spring`，Goals 页面会生成带步骤的计划，并挂上每周回顾的后台任务。
6. 连续发 `Make me a spending tracker` 和 `Remember that I'm vegetarian`，不用等第一条回复完。生成的 Artifact 是一个沙箱里的交互式小应用，同时会出现在 Library 里。
7. 点左上角头像打开状态面板，可以看到 Activity（审计日志）、Upcoming（后台任务，支持立即运行、暂停、查看运行历史）、Approvals 和 Identity & memory（可以直接编辑记忆文件）。
8. 到 Settings → Try it out，点「Deliver a new email」，再在 Upcoming 里点 Run now。只有结果有变化时，agent 才会主动发消息（发消息的门槛由「Speaks up」档位控制）。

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
       ┌─────────────────────────┼──────────────────────┐
   Agent 循环（agent.py）    Scheduler（scheduler.py）   Ideas（ideas.py）
       │  每次工具调用都要经过 ▼
   Sentinel（sentinel.py）：策略、授权、审批、出网规则、凭据替身
       │ 放行后才执行
   Tools（tools.py）→ Connectors（connectors.py：Mail / Calendar / Shop 是本地模拟，Web 是真实 HTTP）
       │
   Guard（guard.py）：不可信内容加标签、提示注入检测、验证码和重置链接过滤
```

- **非回合制对话**：agent 运行期间，新的用户消息会在下一步并入上下文，不用等它说完。用户可以随时点 Stop：运行被取消，未决的审批自动过期。
- **Sentinel 是唯一的放行者**：agent 只能「提议」动作。读操作默认放行；写操作和出网中的 POST 默认要问；购物永远要问，且只能授权单次；用户也可以把某类动作设为「永不」。
- **授权粒度**：once / run（本轮）/ task（某个后台任务）/ hour / always。授权绑定到具体的连接器、方法和目标（收件人或主机名）。
- **污点出网**：一次运行里只要读过私有数据（邮件、日历、记忆、文件），之后的出网请求就失去自动放行。
- **硬规则**：禁止非 http(s) 协议；拦截表里的有害站点；目标解析到私网、回环、链路本地地址时拒绝（防 SSRF）；不自动跟随重定向，每一跳都要重新经过 Sentinel。
- **凭据替身**：agent 只能看到 `wsp_sur_…` 这样的替身 token，Sentinel 在网络边界才换成真实值。如果凭据绑定了主机名，发往其他主机会直接拒绝，防止被骗外泄。
- **Artifacts**：以 `Content-Security-Policy: sandbox; default-src 'none'` 提供，再放进 sandbox iframe 里渲染。脚本可以运行，但不能联网，也拿不到主应用的 cookie。

## 功能对照表（原产品 vs Wisp）

图例：✅ 已实现　◑ 部分实现或简化　✗ 未实现

| 原产品功能（出处见 docs/research.md） | Wisp | 说明 |
|---|---|---|
| 一条长主对话，非回合制，可以连发、打断 | ✅ | 运行中的新消息在下一步并入；有 Stop |
| 侧边对话（side chats） | ✅ | 新建、自动命名、归档；从 Goals 点「Discuss」会开一个侧聊 |
| 聊天气泡、消息分组、删除消息、全局搜索 | ✅ | |
| 自定义名字、头像、沟通风格 | ✅ | 引导流程和 Settings 里都能改；头像是 emoji 加主题色，「换个造型」会轮换 |
| 头像下显示当前在做什么，点头像打开状态面板 | ✅ | 面板有 Activity / Upcoming / Approvals / Identity & memory 四个标签 |
| 完整的活动审计日志 | ✅ | 工具调用、审批、拦截、注入告警、主动消息都会记录 |
| 记忆文件，用户可以直接读和改 | ✅ | `identity.md`（人设）和 `user.md`（关于用户的事实） |
| Goals：拆解目标、制定计划、跟踪进度 | ✅ | 子目标或步骤、进度条、完成和重新激活、重命名、删除、关联的后台任务 |
| Goals 子目标拖拽排序和换父节点 | ◑ | API 支持修改 `position` 和 `parent_id`，界面没有做拖拽 |
| Ideas：根据目标、收件箱、日历生成建议 | ✅ | 按规则生成，并随状态自动对账；Start 会把对应提示发到聊天；也可以点「不感兴趣」 |
| Ideas 由模型生成，可分享 | ◑ | agent 可以用 `idea_add` 工具添加建议；不支持分享 |
| 后台持续工作（定时或事件触发） | ◑ | 支持定时任务和「立即运行」；没有事件触发（比如新邮件一到就跑），新邮件要等下一次定时任务才会被发现 |
| 主动消息门槛高，主动程度可调 | ✅ | 只有结果有变化才推送；提醒类一定推送；分 关 / 仅紧急 / 有用时 / 经常 四档 |
| Artifacts：可交互产出，在聊天里发送，也独立存在 | ✅ | 沙箱 HTML 小应用，聊天里显示卡片，Library 里也能找到 |
| Library（artifacts、documents、media、files） | ◑ | 只有 artifacts 和工作区文件，没有 media 和 podcasts |
| 结构化审批卡（确定性 UI，不走对话） | ✅ | 审批结果直接回到 Sentinel；聊天内卡片和面板里的 Approvals 标签保持同步 |
| 授权：一次、会话、任务、限时、永久 | ✅ | |
| 每个连接器区分读和写，默认值可改 | ✅ | Settings → Permissions 是一张矩阵 |
| 已授予的权限可以查看和撤销 | ✅ | Standing permissions |
| Sentinel 管所有出网请求：SSRF、拦截表 | ✅ | |
| 污点出网 | ◑ | 按单次运行粒度判断；原产品是 eBPF 加 LSM 做到进程级 |
| 凭据替身，在网络边界注入 | ✅ | 另外支持把凭据绑定到主机名 |
| 不可信内容加标签，提示注入检测 | ◑ | 用正则启发式检测，原产品是分类器集成 |
| 邮件过滤验证码、重置密码链接、魔法登录链接 | ✅ | |
| 购物：每次审批，使用一次性虚拟卡 | ✅ | 模拟商店；虚拟卡绑定商户和金额，10 分钟内有效 |
| 连接邮件和日历 | ◑ | 本地模拟服务加示例数据，没有真实的 OAuth |
| 连接 Instagram、WhatsApp、语音、实时头像视频 | ✗ | |
| agent 自己写连接器、造工具 | ◑ | 有工作区文件读写；不执行代码，出于安全考虑刻意没做 |
| 每个用户一台持久的 Linux VM、终端、子代理集群 | ✗ | 单进程；数据在本地 SQLite 和工作区目录里 |
| 用户可以旁观并接管的共享浏览器 | ✗ | Web 能力是 HTTP 抓取加 HTML 转文本，没有可视化浏览器 |
| 凭据录入的浏览器表单代填 | ◑ | 有安全存储和替身机制，没有往浏览器表单里自动填 |
| 引导流程（身份 → 连接 → 起步任务 → 标签页介绍） | ✅ | 标签页介绍简化成一条提示 |
| agent 给出选项让用户选 | ✅ | `ask_options` 会在聊天里渲染成选项按钮 |
| Feed、Spaces、共享 agent、开发者平台 | ✗ | 不属于核心流程 |
| VM 检查点和恢复 | ✗ | 数据就是一个 SQLite 文件，可以直接复制备份 |
| 付费档和用量上限 | ✗ | |
| 移动端 App | ◑ | Web 界面做了响应式适配（小于 820px 会切换布局） |

## 已知差距和限制

- **DemoBrain 是规则路由**，只认得演示脚本里的那类说法，听不懂时会给出选项卡片。要获得真正的通用能力，请接 LLM（`WISP_BRAIN=openai`）。已经实测：本机 Qwen3.6-35B-A3B 通过 llama-server 能正确完成收件箱分诊和发信审批（约 12 秒），并拒绝了邮件里的提示注入。
- **安全边界是应用层的**：Sentinel、Guard、沙箱都运行在同一个进程里，没有原产品那种 systemd-nspawn、privsep、eBPF 级别的隔离。适合演示和个人本地使用，不能当作对抗真实攻击的安全保证。
- **提示注入检测是正则启发式**，存在漏报和误报。真正的防线是「出网和写操作要审批」，加上不可信内容标签。
- **后台任务没有事件触发**，只有定时。同一时刻只跑一个后台任务（有锁）。
- **单用户，没有登录**：设计上只监听 127.0.0.1。如果要对外暴露，需要自己加认证。
- **内置浏览器预览**：Claude 桌面应用的内置浏览器面板不会加载 iframe，所以在那里看 Artifact 弹窗是空白的。用普通浏览器打开，或者点「Open in new tab」即可（已用 headless Chrome 截图确认渲染正常）。

## 目录

```
wisp/        后端：app（API）、agent（循环）、sentinel（授权）、guard（注入检测和过滤）、
             tools / connectors（工具和模拟服务）、brain（LLM / Demo）、scheduler、ideas、db
web/         前端：index.html、style.css、app.js
tests/       pytest：sentinel、guard、agent、scheduler、api、openai_brain
docs/        调研记录
```
