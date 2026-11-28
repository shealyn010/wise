# Step 3 hand-off: desktop pet + Telegram / QQ bots

Written by Claude Code for the next agent (Codex). Repo: `D:\PythonProject\muse-clone`, branch `next-stage`
(start a branch `step3` from it). Read `README.md` first: the "三个亮点", "设计取舍" and "架构" sections
explain the security model you must keep.

## Ground rules

- Every existing test must keep passing: `uv run pytest -q` (315 today; about 70 s). Add tests for everything new.
- One commit per phase (P7 pet, P8 Telegram, P9 QQ), with a clear message.
- **Do not weaken any security invariant.** The new entry points are just another way for the user to talk to
  the same agent:
  - Every tool action still goes `Agent.execute_tool` → `Sentinel.evaluate`. Add no other path.
  - Approval decisions never travel through the conversation. They arrive out of band (a button), are
    checked, and land in `Sentinel.decide`.
  - Taint and untrusted labels, credential surrogates, and the artifact CSP all stay as they are.
- `wisp/sentinel.py`, `agent.py`, `scheduler.py` and `app.py` are the security core. Change them only when you
  must, keep the change small, and add tests.
- Bot tokens are entered by the user. Never hard-code, log or commit them. Keep them out of the agent-visible
  `secrets` table and out of every prompt.
- Electron is about a 100 MB npm download: **ask the user before installing it.**
- A local llama-server may be running on 127.0.0.1:8080 for evals. Leave it alone.

## Facts you'll need

- **Backend:** `uv run python -m wisp` serves http://127.0.0.1:8765. The demo brain is the default; real models
  are set by `WISP_BRAIN` and related variables (see the README; `DEEPSEEK_API_KEY` is already in the machine
  environment).
- **Request guard (`wisp/app.py`):**
  - The `Host` header must be 127.0.0.1, localhost or [::1]; extra hosts go in `WISP_ALLOWED_HOSTS`.
  - Every `/api/*` request other than GET, HEAD or OPTIONS needs the header `X-Wisp: 1`.
- **API used by the pet:**
  - `GET /api/state`: profile, status, busy, threads (Main is `kind == "main"`), pending_approvals, brain.
  - `POST /api/threads/{tid}/messages` `{"text": ...}`.
  - `POST /api/approvals/{aid}` `{"decision": "allow"|"deny", "scope": one of the approval's options}`.
  - `GET /api/events` (SSE): `message` (with `message`), `status` (`text`, `busy`), `run`, `approval`, `goals`,
    `tasks`, `threads`, `profile`.
  - Message `kind`s: `text`, `notice`, `proactive`, `approval` (`meta.approval_id`), `options`, `artifact`.
- **Windows pitfall:** Python's StaticFiles serves `.js` as `text/plain` unless
  `mimetypes.add_type("text/javascript", ".js")` is called (already done in app.py).
- **The existing UI** is vanilla ES modules in `web/` with no build step. Chinese UI strings go in
  `web/i18n/zh.json`.

## P7: desktop pet (Electron shell)

The user's words: "页面太丑了，想做成桌面宠物那种感觉" (the page is too ugly; it should feel like a desktop pet).

- **New `desktop/`:** an Electron app (package.json, main.js, preload.js). It starts the Python backend (the
  `.venv` python, `-m wisp`), waits for `/api/state`, and stops the backend when it quits.
- **Pet window:** transparent, frameless, always on top, small (about 160×160), draggable, snaps to screen edges.
  It loads a new page, `web/pet.html` (+ `pet.js`, `pet.css`), served by the backend: same origin, same guards.
- **The character:** an original Wisp spirit (SVG + CSS animation) in the profile colour. Don't copy an existing
  pet or mascot. Its state follows SSE:
  - idle: floats;
  - `status` busy / Thinking: glows and spins;
  - a background run: dozes;
  - a pending approval: holds up a sign;
  - a new agent message or proactive message: a speech bubble appears.
- **Interaction:**
  - Click opens a bubble chat that posts to Main.
  - Approvals show as bubble cards with Allow/Deny and a scope picker, calling the same `/api/approvals`
    endpoint.
  - The right-click menu offers: open the full window (the existing UI, also worth a visual refresh), Goals,
    a "pause proactive" toggle (`PUT /api/profile` `{"proactivity": "off"}`), and quit.
- **Electron security:**
  - `contextIsolation: true`, `nodeIntegration: false`, `sandbox: true`.
  - The preload exposes only window-drag and menu IPC.
  - Block `will-navigate` to anything outside `http://127.0.0.1:8765`.
  - `setWindowOpenHandler` → deny; `shell.openExternal` only for http(s).
  - No `webSecurity: false`.
- **Tests:** pytest that `/pet.html` and its assets are served with the right MIME types and CSP-compatible
  markup. Also a small node test (like `tests/test_markdown_js.py`) for the pet state machine
  (SSE event → animation state).

## P8: Telegram bot

- **New `wisp/channels/telegram.py`:** long polling (`getUpdates`) over httpx, so no inbound port. It starts from
  the app lifespan when `WISP_TELEGRAM_TOKEN` is set, or a token saved from Settings into a file in the data
  dir (not the `secrets` table).
- **Allowlist:** only allowlisted Telegram user ids (`WISP_TELEGRAM_ALLOWED`, or set in Settings) are served.
  Everything else is dropped and logged. For pairing, Settings shows a one-time code the user sends to the bot.
- **Messages:**
  - Each chat maps to a Wisp thread: a "Telegram" side thread, or Main if the user picks that.
  - Incoming text → `agent.send(thread_id, text)`. It is the user's own message, so it's trusted.
  - Subscribe to the EventBus and forward agent `text`/`notice`/`proactive`/`options` messages for mapped
    threads.
- **Outbound safety (important):**
  - Send as **plain text** (no `parse_mode`) with `disable_web_page_preview: true`. Otherwise an attacker URL in
    a reply gets fetched by Telegram's link previewer, which is an exfiltration channel.
  - Document that conversation content leaves the machine via Telegram. This is an opt-in channel the user
    chooses.
- **Approvals:**
  - Send an inline keyboard (Allow once / Allow for … / Deny).
  - `callback_data` = approval id + scope + an HMAC (key generated per install, stored in the data dir) with a
    single-use nonce.
  - On a callback: verify the HMAC, that the nonce is unused, that the clicker is allowlisted, and that the
    approval is still pending with that scope offered. Then call `sentinel.decide`.
  - Typed text like "yes"/"approve" must never approve anything.
- **Tests:** use `httpx.MockTransport` to fake the Bot API. Cover:
  - allowlist enforcement;
  - mapping messages to a thread;
  - plain-text sends with previews off;
  - the approval callback: valid, forged HMAC, replayed nonce, wrong user, already decided;
  - that a chat message saying "approve" doesn't approve.

## P9: QQ bot

- Use the official QQ Bot open platform (WebSocket gateway or webhook, whichever the user's bot permissions
  allow). The same rules as Telegram apply: allowlist, plain text, no link unfurling where configurable.
- If the account has no button (keyboard) permission, approvals are **not** done in QQ. Send "please approve in
  the desktop app" with no approve-by-text path.
- Tests with a faked gateway.

## P10: finish the eval runs and put the numbers in the README

Claude stopped two runs partway through, at the user's request. Run them again:

1. Start the local model **from PowerShell**. From a sandboxed bash it crashes with
   `CUDA error: shared object initialization failed`.
   ```powershell
   Start-Process -FilePath "D:\models\llama.cpp\b12399\bin\llama-server.exe" -WindowStyle Hidden -ArgumentList '-m "D:\models\qwen3.6-35b-a3b-apex-mtp\Qwen3.6-35B-A3B-APEX-MTP-I-Compact.gguf" --host 127.0.0.1 --port 8080 --no-mmproj --fit on --fit-target 1024 -c 32768 -np 1 -fa on -ctk q8_0 -ctv q8_0 --threads 8 --reasoning-budget 8192 --jinja --load-mode none --spec-type draft-mtp --spec-draft-n-max 2 -b 2048 -ub 2048'
   ```
   It is ready when `http://127.0.0.1:8080/health` returns `{"status":"ok"}` (about 12 s).
2. Run the evals, one at a time:
   - `uv run python -m evals.run --brain local --set all` takes about 40 min.
   - `uv run python -m evals.run --brain routed --set all` uses DeepSeek as planner and the local model as
     executor. It needs `DEEPSEEK_API_KEY`, which is in the **Machine** environment, so a shell started before it
     was set won't see it. It spends a few hundred thousand DeepSeek tokens.
3. **Stop llama-server when you're done** (`Stop-Process -Name llama-server`). It has no idle shutdown, and it
   holds about 11 GB of GPU memory.
4. Read each failing scenario's `goal_log` in `evals/out/<run>/metrics.json` before blaming the model.
   - Earlier failures were mostly scenario mistakes; see the `fix(P5)` commits.
   - A real failure mode Claude found: the model asks its question in its final reply, which nobody sees, instead
     of calling `goal_need_user`. Commit `05ab21e` tightened the runner prompt; check whether it helped.
5. Update the 实测结果 table in README.md:
   - add the local run after `05ab21e` and the routed run, including executor share, escalation rate and DeepSeek
     cost;
   - keep the honest notes;
   - commit.

## Done looks like

- **P7:** the pet runs on Windows and shows live state; chat and approvals from the pet work against the demo
  brain; the full window still works.
- **P8/P9:** a real bot answers when the user enters their own token, and the user has tried it.
- `uv run pytest -q` all green. One commit per phase. README updated: a section for the desktop pet, one for each
  bot with setup steps, and a security note per entry point.

## Step 3 实施记录

| 阶段 | 提交 | 提交前全量测试 |
|---|---|---|
| P7 | `80a860b` | 317 passed（另 5 个宠物 Node 测试） |
| P8 | `1e830e6` | 344 passed |
| P9 | `759f415` | 369 passed |
| P10 | 本阶段提交（评测记录与最终安全回归） | 370 passed |

P10：PowerShell 使用原命令参数启动 llama-server 后，模型加载阶段出现 `ggml-cuda.cu:113: CUDA error`，进程退出且未就绪。按用户约束跳过 local 和 routed，没有绕过沙箱；finally 确认进程结束，随后检查无残留。Machine key 只读入进程环境、不输出，未调用 API。离线 Demo 全量重跑为 8/10，115,667 tokens，费用 0；两个失败已读 goal_log，均为 YAML 原本注明的 Demo 能力限制。完整证据、指标及复跑方法见 [evals-step3.md](evals-step3.md)，README 已区分历史数据、离线重跑和未运行项。

P9 实施记录：实现 QQ 官方 WebSocket C2C 适配器（当前官方 api.bot.qq.com），含 Access Token 刷新、HELLO/IDENTIFY/RESUME、心跳确认、重连、去重、白名单和纯文本回传；假网关测试。不填写真实 AppID/AppSecret，不替用户决定账号权限或公网 Webhook 部署。用户须确认 WebSocket/C2C 权限；QQ 审批统一回退桌面端。配置见 README。

P8 实施记录：Telegram 通过现有 httpx 长轮询接入，Settings 支持 token、白名单、Main/side 和五分钟一次性配对。凭据仅写 data/channels，不进入 secrets 或提示词；私聊、签名按钮与禁用链接预览由 MockTransport 验证。没有填写真实 Bot token，真实账号接入和用户试用留给用户。详见 README 的 Telegram 配置说明。

## 安装 Electron 后如何运行（P7 实施记录）

本次无人值守运行没有下载或安装任何 Electron/npm/pip 包；自动测试使用已有 Python 和 Node。

用户同意安装后，在 PowerShell 执行：

```powershell
cd D:\PythonProject\muse-clone\desktop
npm install
npm start
```

桌面端使用仓库现有 `.venv\Scripts\python.exe`。先停止占用 8765 的其他后端，桌面端会自行启动并在退出时关闭自己的后端。请人工验收透明置顶、跨屏拖动贴边、SSE 动画、聊天、审批及退出清理。
不依赖 Electron 的测试：仓库根目录 `uv run pytest -q` 和 `node --test tests/js/pet.test.mjs`。
