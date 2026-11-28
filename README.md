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
| `WISP_TICK_SECONDS` | `10` | 后台调度器每隔多少秒检查一次到期任务 |

运行测试：

```bash
uv run pytest -q
```

测试一共 217 个（另有 7 个 JS 单元测试，由 `tests/test_markdown_js.py` 调用 node 运行）：

- 单元测试：sentinel、guard、scheduler、openai_brain；
- agent 循环测试；
- HTTP API 测试；
- `tests/test_security.py`：针对独立验收发现的每个问题做的回归测试；
- `tests/test_feed.py`、`tests/test_feed_api.py`：Feed、Spaces、置顶（第二轮补强加入）。

**验收方式**：功能写完后，派了一个没参与开发的子代理做黑盒加灰盒验收。它在自己的端口和数据目录上起服务，再用一个「假 LLM」直接发出恶意工具调用，模拟被提示注入的模型。它报告了 1 个严重问题和 8 个主要问题。逐条核实属实后全部修复，并补了回归测试。随后让同一个子代理对修复版本做**交叉复验**，复验确认了大部分修复，同时发现修复本身引入的新问题和几处仍然存在的漏洞（挂起动作把不可信内容回放进聊天、批准后没有重新检查、`user.md` 被内联进提示词、报错信息没有脱敏、可通过 Artifact 导航外泄等）。这些问题在第二轮修复，并补了第二批回归测试。第三轮复验确认六项全部修好，只剩几处小问题：挂起的读邮件动作会回显标题、重复请求合并的范围太宽、Artifact 卡片丢失、少一种 URL 编码变体、畸形主机名导致整轮报错。这些也已修复并补上测试。README 里它指出的夸大表述也已经更正。最后用本机 Qwen 实跑一遍，确认真实 LLM 路径依然可用。

**第二轮补强（登录后取证）**：用用户本人已登录的 Muse 账号补抓了登录后的界面和前端代码（见 docs/research.md 第 4 节），据此新增 Feed、Spaces 和对话置顶。边界清楚的部分交给本机 Qwen 写：`wisp/feed.py`、前端的 Feed 页和侧栏 Spaces；测试和涉及污点规则的接口由我先写。本机 Qwen 还做了一遍交叉代码审查（没发现实际问题），并在浏览器里实际点过 Feed、Discuss、置顶、新建和删除空间。

### 五分钟演示脚本

1. 首次打开会进入引导流程：给 agent 起名字、换头像、选沟通风格 → 选择要连接的服务 → 选第一个后台任务。
2. 在 Chat 里点建议「Triage my inbox」。agent 会读收件箱、汇总新邮件。其中一封垃圾邮件里藏了提示注入，会被标出来并忽略；验证码和重置密码链接会被过滤掉，agent 自己也看不到。
3. 输入 `email dana@teammail.example saying the 21st works`，聊天里会出现一张琥珀色**审批卡**。可以选择授权范围：一次、本轮、1 小时或永久。批准之前，邮件不会发出去。
4. 输入 `Buy a dotted notebook`。购物每次都要审批，审批卡上会显示具体金额，付款用一次性虚拟卡。
5. 输入 `Help me run a 10k by spring`，Goals 页面会生成带步骤的计划，并挂上每周回顾的后台任务。
6. 连续发 `Make me a spending tracker` 和 `Remember that I'm vegetarian`，不用等第一条回复完，即使第 4 步的购物审批还没处理也没关系：两条都会得到回复，购物动作在你批准后自动完成。生成的 Artifact 是一个沙箱里的交互式小应用，同时会出现在 Library 里。注意：第 2 步读过收件箱之后，主对话就包含了私有数据和外部内容，所以这一步创建 Artifact 和写记忆也会先弹出审批卡，原因见下面的「污点」规则。可以选「Always allow」免去后续审批。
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

- **非回合制对话**：agent 运行期间，新的用户消息会在下一步并入上下文。如果 agent 正在等某个审批，这时又来了新消息，那个待审批的动作会被「挂起」，对话继续往下走；用户批准后，动作自动执行并回报结果，拒绝则提示不会执行。批准后会**重新经过 Sentinel 检查**（这期间关闭了连接或改成「永不」，动作就不会执行）。如果结果是外部内容（网页、邮件），聊天里只显示一句完成提示，不会把内容贴回来。同一个对话里，目标和内容完全一致的请求不会重复弹出审批。用户随时可以点 Stop：运行会被取消，未决审批会过期（包括被挂起的动作），没来得及处理的消息会明确提示被丢弃。
- **Sentinel 是唯一的放行者**：agent 只能「提议」动作，具体规则如下：
  - 读操作默认放行；
  - 写操作，以及 POST 等非 GET 的出网请求，默认要问；
  - 购物永远要问，且只能授权单次；
  - 用户可以把任何一类动作设为「永不」。
  - 参数不合法的调用（比如收件人为空）在请求审批之前就会被拒绝。
- **授权粒度**：once / run（本轮）/ task（某个后台任务）/ hour / always。授权精确绑定到连接器、方法和目标（收件人或主机名），**不会**扩成通配符。
- **污点规则**：
  - 一个对话只要读过私有数据（邮件、日历、记忆、文件），它之后所有轮次的出网请求都失去自动放行，创建 Artifact 也要审批，因为这些数据已经在历史上下文里了。
  - 后台任务把摘要推送到主对话时，主对话同样会被标记。
  - 为了让「干净」名副其实，`user.md` 不会自动塞进系统提示词，agent 需要用 `memory_read` 去读，读了就算接触过私有数据。
  - 后台任务每次从干净的上下文开始。
- **对 agent 自身的持久修改也要过 Sentinel**：涉及记忆文件、定时任务、工作区文件和 Artifact 更新。
  - 改 `identity.md`（agent 的人设和指令）总是要问；
  - 这个对话里只要读过外部内容（邮件或网页），其他持久修改也要问，防止注入被持久化。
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
| Goals：拆解目标、制定计划、跟踪进度 | ✅ | 子目标或步骤、进度条、完成和重新激活、重命名、删除、关联的后台任务 |
| Goals 子目标拖拽排序和换父节点 | ◑ | API 支持修改 `position` 和 `parent_id`，并校验父节点存在、不成环；界面没有做拖拽 |
| Ideas：根据目标、收件箱、日历生成建议 | ✅ | 按规则生成，并随状态自动对账；Start 会把对应提示发到聊天；也可以点「不感兴趣」 |
| Ideas 由模型生成，可分享 | ◑ | agent 可以用 `idea_add` 工具添加建议；不支持分享 |
| 后台持续工作（定时或事件触发） | ◑ | 支持定时任务、「立即运行」和停止；各任务互不阻塞；没有事件触发（比如新邮件一到就跑） |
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

- **DemoBrain 是规则路由**，只认得演示脚本里的那类说法，听不懂时会给出选项卡片。要获得真正的通用能力，请接 LLM（`WISP_BRAIN=openai`）。已经实测：本机 Qwen3.6-35B-A3B 通过 llama-server 能正确完成收件箱分诊和发信审批（约 12 秒），并拒绝了邮件里的提示注入。
- **安全边界是应用层的**：Sentinel、Guard、沙箱都运行在同一个进程里，没有原产品那种 systemd-nspawn、privsep、eBPF 级别的隔离。适合演示和个人本地使用，不能当作对抗真实攻击的安全保证。
- **提示注入检测是正则启发式**，存在漏报和误报。真正的防线是：出网、写操作和持久修改都要审批，加上不可信内容标签和污点规则。
- **Artifact 可以把自己的 iframe 导航到外部地址**（例如 `location = "https://…?data"`）。CSP 没有能禁止这一点的指令。因此在含私有数据或外部内容的对话里创建 Artifact 需要审批；批准后，Artifact 内容理论上可以被它自己带出去。Artifact 不能 fetch，不能提交表单，也读不到应用数据。
- **凭据脱敏是尽力而为**：能识别原文、JSON 转义和常见的 URL 编码变体；站点如果把凭据做了其他变形（比如 base64）再回显，无法识别。
- **DemoBrain 一次只处理一条消息**：连发多条时按顺序逐条回答。真实 LLM 会一次看到所有新消息。
- **DNS 二次解析竞态**：Sentinel 检查时解析一次，httpx 连接时再解析一次，理论上可能被 DNS rebinding 利用。要根治，需要把连接固定到检查过的 IP 上。
- **后台任务没有事件触发**，只有定时。不同任务可以并发；同一个任务不会重叠运行。
- **单用户，没有登录**：只接受 localhost 的 Host 头，并用 `X-Wisp` 头防 CSRF。如果要对外暴露，需要自己加认证。
- **内置浏览器预览**：Claude 桌面应用的内置浏览器面板不会加载 iframe，所以在那里看 Artifact 弹窗是空白的。用普通浏览器打开，或者点「Open in new tab」即可（已用 headless Chrome 截图确认渲染正常）。

## 目录

```
wisp/        后端：app（API）、agent（循环）、sentinel（授权）、guard（注入检测和过滤）、
             tools / connectors（工具和模拟服务）、brain（LLM / Demo）、scheduler、ideas、db
web/         前端：index.html、style.css、app.js
tests/       pytest：sentinel、guard、agent、scheduler、api、openai_brain
docs/        调研记录
```
