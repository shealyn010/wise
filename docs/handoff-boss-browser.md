# 交接：后台浏览器读 Boss 直聘岗位（给 Codex 做）

仓库：`D:\PythonProject\muse-clone`，分支 `step3`（最新提交 1d9a832）。
测试：`.venv\Scripts\python -m pytest -q`（开始时 923 个全过）；JS：`node --test tests/js/*.mjs tests/js/*.cjs`（49 个全过）。
先读 `docs/engineering-notes.md` 第 38 节（岗位池、服务器监控、聊天附件、看图）。

## 用户要什么

用户原话："不用打字啊，就看看岗位推给我就好了，把链接一起跟岗位发过来。我如果自己传图那我就是自己找了啊。"

意思是：Wisp 的找岗位目标除了实习僧、官网，也要能**在后台**看 Boss 直聘上的岗位，把合适的连同 Boss 链接推给用户。用户不用自己去刷 Boss，也不用把截图发给 Wisp。

现状：`web_fetch` 只是普通 HTTP 请求。Boss 的页面要靠 JS 渲染、还要登录，所以 web_fetch 读不到；之前真实运行时模型试过一次就放弃了。

## 必须遵守的边界（不能商量）

1. **只看不动**：只能打开页面、读内容、滚动加载列表。不能点"立即沟通"或"投递"，不能打招呼，不能给 HR 发任何消息，不能改账号资料。工具层面就不提供点击、输入这类能力。
2. **不做任何反检测**：
   - 不装 stealth 插件，不改 `navigator.webdriver`，不伪造 UA、指纹，不用代理轮换；
   - 不识别也不绕过验证码、滑块。
   网站要求验证时就停下，告诉用户，由用户自己在可见窗口里处理。
3. **用的是用户自己的登录**：用一个 Wisp 专用的浏览器配置目录（`data/browser-profile/`），不碰用户平时用的 Chrome 配置。由用户自己在 Wisp 打开的可见窗口里登录一次，Wisp 不保存、也不输入密码。
4. **网站白名单由用户决定**：只能访问用户在连接页加过的网站。agent 没有添加网站的工具（和服务器一样）。
5. **限速**：同一网站两次打开页面至少隔 15 秒，每天最多 60 页（用户可以调）。理由是保护用户账号、对网站礼貌，不是为了躲检测。
6. **一出问题就停**：遇到验证页、登录失效或跳到登录页，就把这个网站标成"需要你处理"，停止访问，并用固定文案通知用户一次（handoff Deliverer，和服务器 `notify_unwatched` 一样）。用户处理完点"已处理"之前不再访问。
7. 读到的页面内容都算外部内容（untrusted），和 web_fetch 一样。

## 进度（做完一项打一个勾）

- [ ] 1. 依赖：`uv add playwright`。用本机已装的 Chrome（`channel="chrome"`），**不要**运行 `playwright install` 去下载浏览器。Chrome 不可用时功能关闭，并给出明确提示。
- [ ] 2. `wisp/browser.py`：
  - 一个持久化上下文（`launch_persistent_context`，profile 放 `data/browser-profile/`），后台无窗口运行，同一时间只开一个，进程内加锁；
  - `read(url, links=False)`：打开页面，最多等 15 秒等它加载完，滚动 2–3 次让列表加载出来，返回标题和正文；links=True 时附上页面链接（复用 `connectors.page_links` 处理 `page.content()`，格式和 web_fetch links=true 一致）；
  - 判断"需要用户处理"：跳到登录页（Boss 的 URL 含 `/web/user/`），或页面里有"安全验证 / 请完成验证 / 登录后查看"之类，或出现滑块。命中就按边界 6 处理；
  - 限速和每日上限（边界 5），记到数据库表 `browser_sites`；
  - `open_window(site)`：关掉后台上下文，用同一个 profile 打开**可见**窗口，进入该网站首页给用户登录或验证。用户关掉窗口后，状态回到可用。
- [ ] 3. `wisp/db.py`：
  - 新表 `browser_sites`（domain UNIQUE, daily_pages, state: ok/needs_user/paused, state_reason, pages_today, day, last_load, created）；
  - 新表 `browser_loads`（site_id, ts, url, outcome），保留 14 天。
- [ ] 4. API 和界面（参照 `web/server-settings.js`）：连接页加"后台浏览器"一栏。
  - 添加网站（只填域名，比如 zhipin.com）；
  - 每个网站显示：状态、今天已读几页、上限；
  - 按钮："打开窗口登录 / 验证"、"已处理"、暂停、删除；
  - 中文写进 `web/i18n/zh.json`。注意：用 json.loads 校验后**只追加新行**，不要整体重新格式化。
- [ ] 5. 工具 `browser_read(url, links)`：
  - connector `browser`、读操作，untrusted=True；
  - Sentinel：域名在用户白名单里且状态是 ok 时直接允许；否则拒绝，并说明"只能看你在连接页加过的网站"或"这个网站需要你先处理"；
  - 工具说明里写清：只读、只用于用户加过的网站、web_fetch 读不到的页面（需要登录或 JS 渲染）才用它；
  - agent.py 里加状态文案："正在后台浏览器里看 …"。
- [ ] 6. 岗位池对接：
  - `career.check`（job_check）复查岗位时，如果岗位链接的域名在浏览器白名单里，就走 browser_read，不走 web_fetch；
  - Boss 详情页的下架文案（比如"职位已关闭""该职位已下线"）补进 `CLOSED_PHRASES`；
  - job_save 的链接存 Boss 详情页地址（形如 `https://www.zhipin.com/job_detail/<id>.html`），推送时带上这个链接。
- [ ] 7. 测试（Playwright 或 Chrome 不可用时自动 skip，但纯逻辑部分必须有不依赖浏览器的测试）：
  - 白名单拒绝；状态 needs_user 时拒绝；
  - 限速和每日上限（用 SimClock 或改时间）；
  - 验证页和登录页能识别出来、通知只发一次；
  - links 输出格式；
  - job_check 选对读法；
  - 工具表里不存在任何点击或输入类的 browser 工具；
  - 用本地测试站点（参照 evals/harness.py 的 FixtureSite）放一个 JS 渲染的列表页，确认 browser_read 能读到 JS 生成的内容（web_fetch 读不到）。
- [ ] 8. 全量 Python 和 JS 测试通过。在 `docs/engineering-notes.md` 加第 39 节和一条更新记录。然后 `git commit` 到 step3，**不要 push**。
- [ ] 9. 真实验证：需要用户配合，做不了就写清楚卡在哪：
  - 用户在连接页加上 zhipin.com，点"打开窗口登录"，自己登录；
  - 跑一次找岗位目标（参考 `C:\Users\Shealyn\AppData\Local\Temp\claude\s\352648669259\scratchpad\live_career.py`，改成用户实际的数据目录或独立目录 + 复制的 profile）；
  - 检查：推送的岗位带 Boss 链接；没有任何点击、沟通；遇到验证时停下并通知。
  - 如实记录 Boss 是否弹了验证、成功读到几页。

## 已知背景

- 本机：Windows 11，Chrome 在 `C:\Program Files\Google\Chrome\Application\chrome.exe`（如果不在，用 `where chrome` 或注册表查）。
- Python 静态文件 MIME 已处理。新加的 `web/*.js` 会被 `tests/test_web_syntax.py` 做语法检查。
- 在 Python 字符串里写会进入源码的 `\n` 时要小心：之前用 heredoc 打补丁时，`\n` 被替换成了真的换行。用 Edit 或写文件的方式改。
- Claude 这边访问 zhipin.com 的探测被自动权限拦了（[Unauthorized Access]），所以至今没有人用程序访问过 Boss。按上面的边界做就行，不要做绕过。
