# Goal：长任务监控不再截断 + 持续关注型目标 + 金融研究 MVP（2026-12-09）

由 GPT 方案改写：按 Wisp 现有代码裁剪，去掉已存在的部分（Goal Runner、Sentinel、Runs 页、评测框架都已有）。
仓库：`D:\PythonProject\muse-clone`（Wisp，文档里也叫 Wise），分支 `step3`。

## 原则（沿用）

- 先读代码再改，复用 `goals.py` / `scheduler.py` / `handoff.py` / `trace.py` / `evals/`，不另起框架。
- 每一步跑相关测试；全量 `uv run pytest -q`（基线 834 passed，约 5 分钟）+ `node --test tests/js/*.mjs`。
- 不删测试、不降断言；没跑的写明未验证；不编造结果。
- 金融只读公开信息，不交易；所有外部请求仍经 Sentinel（走内层 web_fetch，同 `weather.py`）。
- 不提交、不推送，除非用户要求。

## 阶段与状态

### 1. 长任务监控截断（已完成）

用户截图（2026-12-07 运行 `3c189ba5c489`，"出什么利好了，突然半导体和宇树科技暴涨"）里第 1、2、4、5 步标"结果被截断"，
第 1 步被标"从这里开始出问题"。查 spans 后的根因：

| 现象 | 根因 | 修复 |
|---|---|---|
| 新浪页面乱码 `��ָ֤��` | GBK 页面只在 `<meta>` 声明编码，按 UTF-8 解码 | `connectors.decode_body`：header → meta → UTF-8 → gb18030 |
| 财联社返回原始 HTML 并截断 | 响应头不是 html 时不转文本 | `readable`：按 `<!doctype html`/`<html` 嗅探；页面正文太短时附 `__NEXT_DATA__` |
| 新浪 7x24 JSON 截断、续读落在 `\uXXXX` 中间 | JSON 原样返回，中文转义后 6 倍长 | JSON/JSONP 解码转义，`json_lines` 每个数组元素一行，截断落在元素之间 |
| 截断被当成"开始出问题" | 截断后模型用 start= 续读也算问题 | `trace.read_on` 标 `read_on_step`；`firstProblem` 不再因截断定位；调用上显示"第 N 步接着读" |
| 目标页"进度日志（20）"实际有更多 | `/api/goals` 只给最新 20 条、不给总数 | 返回 `log_total`/`runs_total`，新增 `GET /api/goals/{id}/log`、`/runs` 分页，页面"再显示 N 条更早的" |
| 运行页"结果"只有 400 字且不提示 | span 预览静默截断 | `trace.preview` 写明"前 400 字，共 N 字" |
| 目标运行总结、任务上次结果静默截到 2000 | `[:2000]` | 改用 `clip`，写明总长 |

测试：`tests/test_web_readable.py`（9）、`tests/test_trace.py`（+3）、`tests/test_api.py`（+1）、`tests/js/runs.test.mjs`（+1）。

### 2. 持续关注型目标（已完成）

- `goals.ongoing`：永不完成（`goal_complete` 返回错误说明）；预算按滚动 7 天计算，用完不阻塞，睡到窗口空出（`GoalRunner._rest`）。
- `goal_notify(text)`：目标运行中直接通知用户、不暂停；走 hand-off 复核与免打扰时段，标外部内容；每个目标 24 小时最多 3 次。
  属于 `GOAL_BOOKKEEPING`（只能在该目标自己的运行里用）。
- `goal_create(ongoing=true)`、`POST/PATCH /api/goals` 支持 `ongoing`；目标页显示"持续关注 / 本周唤醒 x/y"。
- 测试：`tests/test_goals.py` +6。

### 3. 金融只读数据工具（已完成）

`wisp/finance.py`，模式同 `weather.py`（每个请求走 `ctx.call_tool('web_fetch')`，因此经 Sentinel、记 span）：
- `market_quote(symbols)`：名称或代码 → 东方财富 suggest 解析 secid → `push2 ulist.np` 批量行情（`fltt=2` 直接给小数）。
  指数、个股、板块（`90.BKxxxx`）都支持。
- `market_news(keyword?, limit)`：新浪 7x24 快讯，按关键词过滤，返回时间、正文、链接。
- 输出紧凑表格，避免截断；数据注明来源与抓取时间；不给投资建议。
- 测试用本地假服务（不联网）：`tests/test_finance.py`（10），含目标运行的审批与"本目标"授权复用。
- 嵌套请求需要完整 JSON：`connectors.NESTED_FETCH_CHARS`（contextvar，只有代码能设，46k，低于 agent 单条结果 48k 上限）；
  模型自己的 web_fetch 仍是 6000。
- 已真机试过（2026-12-09）：宇树科技、半导体板块、上证指数、人形机器人行情和关键词快讯都正常。

### 4. 评测场景与入口（已完成，真模型未跑）

- `evals/scenarios/finance_watch.yaml`：持续关注目标，模拟时钟跑 10 个交易日，Mock 行情/快讯在第 6 天出现大事件；
  断言：目标仍 active、只在大事件后 `goal_notify`、通知含来源、没有 `goal_complete`。
  需要先让 harness 支持 `ongoing` 和金融 Mock 数据（看 `evals/harness.py` 的 `site:` 机制，Mock 可以直接用 `site:` 页面）。
- 命令入口：`python -m wisp goal "持续关注……"` 把一句话发到运行中的 Wisp（`POST` 主对话），由模型建 ongoing 目标并开 Autopilot
  （两步都经审批卡）。若 `wisp/__main__.py` 只启动服务，加子命令时保持默认行为不变。

### 5. 收尾（已完成；真实实例验证结果见 engineering-notes 第 37 节"测试"）

金融部分按用户要求（2026-12-09）先放着：finance_watch 真模型评测、真实实例上再问"半导体为什么涨"都没做。

- `docs/engineering-notes.md` 加一节（编号接 36 之后）记录以上改动和测试。
- 全量测试 + JS 测试，记录结果。
- 用真模型（DeepSeek）在隔离实例跑一次"持续关注半导体和宇树科技"，看运行页是否还有截断标记（需要用户启动服务）。

## 交接给 Codex 时

用户额度到 80% 时把剩余阶段交给 Codex（模型 gpt-6.1-sol）。从本文件尚未完成的项开始（目前只剩：真模型跑 finance_watch、真实实例复测截断），先 `git status` / `git diff --stat` 看已改内容，
跑一次相关测试确认基线，再继续。Codex 在本机需要用户自己启动（见 docs/handoff-step3.md 的启动方式）。
