# Wise 执行问题排查 SOP

传统软件出了问题：看日志、打断点、单步跟代码。agent 的问题多半不在某一行代码，而在"模型在第几步、看到了什么、做了什么决定"。所以排查的单位是**一次运行（run）**：把它的每一步还原出来，找到从哪一步开始偏离。

先读"现有记录"，按"排查步骤"走，修完把坑记进最后的"坑表"。

## 现有记录（都在 data/wisp.db）

| 表 | 内容 | 用来回答 |
|---|---|---|
| `activity` | 每条记录有 ts、run_id、kind、summary、detail(JSON)。kind 包括 tool、compact、summary、denied、refused、injection、idempotent、approval_requested / approval_decided、run_stopped、result_review、acceptance、error 等 | 这次运行按时间做了哪些事 |
| `brain_usage` | 每次模型调用：run_id、step、role（executor / planner / summarizer / summary_check）、prompt / completion / cached tokens、escalated、reason | 第几步谁在想、为什么升级、上下文涨到多大 |
| `approvals` | 每次审批：connector、method、target、reason、status、grant_scope | 卡在等审批？被拒了？ |
| `messages` | 对话原文，带 untrusted 标记 | 用户实际说了什么、模型实际回了什么 |
| `thread_summaries` | 每个对话的两通道滚动摘要和 upto_id | 模型"记得"的早期内容是什么 |
| `wf_nodes` / `workflows` / `side_effects` | 节点状态、开始结束时间、token、错误；副作用意图和回执 | 工作流哪个节点出的问题、有没有未确认的动作 |
| `mcp_calls` | 每次 MCP 调用的工具、耗时、结果 | 外部系统慢、报错还是没回音 |

接口：`/api/activity`、`/api/brain-usage`、`/api/mcp/stats`；工作流页能看节点状态。

常用查询（用只读方式打开，别在正式实例运行时写库）：

```sql
-- 1. 找到出问题的那次运行
SELECT run_id, MIN(ts) FROM activity WHERE ts > unixepoch('now', '-1 hour') AND run_id IS NOT NULL GROUP BY run_id;
-- 2. 这次运行的时间线
SELECT ts, kind, summary FROM activity WHERE run_id = ? ORDER BY id;
-- 3. 每一步的模型调用：谁在想、为什么、上下文多大
SELECT step, role, reason, escalated, prompt_tokens, cached_tokens FROM brain_usage WHERE run_id = ? ORDER BY id;
-- 4. 同一工具反复调用（循环的信号）
SELECT json_extract(detail, '$.tool') tool, json_extract(detail, '$.args') args, COUNT(*) n
FROM activity WHERE run_id = ? AND kind = 'tool' GROUP BY tool, args HAVING n > 1;
```

## 排查步骤

1. **定位运行**：根据用户说的时间和对话，找到 run_id。工作流问题先在 wf_nodes 找到出错的节点，它的 run_id 就是那个节点的运行。
2. **还原时间线**：按上面的查询 2、3，把"模型调用"和"工具调用"按时间排在一起，写成"第 1 步：执行模型 → doc_search；第 2 步：……"。
3. **找偏离点**：从第一步往后看，找到第一个"不该这样"的地方。按下面的信号对照：

   | 信号 | 多半是 |
   |---|---|
   | 同一工具、同样参数出现多次；或者步数到 12 | 循环：结果被清掉了、模型没理解结果、工具一直报同一个错 |
   | 出现 compact 后紧跟重新打开、重新搜索 | 压缩把还要用的结果清掉了（第 35 节就是这样） |
   | escalated=1 集中在某个工具 | 工具说明或参数设计让模型老是用错 |
   | denied / refused | 被规则拦了：看 approvals 的 reason，判断是规则对还是动作分类错 |
   | 审批一直 pending | 在等用户；或者审批卡没显示出来（界面问题） |
   | prompt_tokens 一路上涨不回落 | 上下文没压住；看是不是 KEEP_RESULTS 或最新一步太大 |
   | injection | 外部内容里有注入，看模型有没有照做（照做了就是严重问题） |
   | idempotent / side_effects 有 pending | 有动作结果未确认，先去外部系统核对实际结果 |
   | result_review 反复 REJECT | 审查和执行对"做完了"的理解不一致，看审查意见 |
   | mcp_calls 出现 timeout / no_reply | 外部系统的问题，去系统那边查 |

4. **分类**：

   | 类别 | 判断方法 | 去哪改 |
   |---|---|---|
   | 模型决策 | 换成 ScriptedBrain 固定回复后正常 | 提示词、工具说明、升级条件 |
   | 工具或代码 bug | 固定回复也出错 | 工具实现，补单测 |
   | 规则 | Sentinel 的判断和预期不符 | 先确认是规则错还是预期错；**放宽规则前要单独评估安全影响** |
   | 环境 | 外部系统、网络、凭据 | 不改 Wise，改配置或找系统那边 |
   | 测试或场景本身 | 场景脚本、断言写错了 | 修测试（第 5 节：早期很多失败其实是场景写错） |

5. **复现**：
   - 用隔离实例：独立 data 目录、独立端口，不碰正在用的 Wise。
   - 模型问题用真模型复现几次，看是不是稳定出现。
   - 代码问题把那一步的输入写成 ScriptedBrain 回复，变成确定性测试。
6. **修复并加回归测试**：测试要在修复前失败、修复后通过。并发类问题的测试要让假模型真的让出事件循环（`await asyncio.sleep`），否则测不出竞态。
7. **真机再验一次**：在隔离实例里用真模型跑原来的请求，核对结果里的事实。
8. **记录**：在 engineering-notes 对应小节写原因和修法，在下面的坑表加一行。

## 坑表（按出现顺序，持续追加）

| 现象 | 原因 | 修法 | 出处 |
|---|---|---|---|
| 并行读 8 段后反复重读，直到步数上限 | 压缩清掉了最新一步还没用的结果 | 最新一步整批不清 | 第 35 节 |
| 压缩后模型重新打开文档、重新搜索 | 目录（doc_open 结果）被清掉 | doc_open / skill_load 结果不清 | 第 35 节 |
| 摘要超长时丢了用户目标 | `text[-4000:]` 保留末尾，目标在开头 | 规划模型检查 + 重写一次 + 按行删已完成 | 第 3 节 |
| 演示里"打开记事本写字"真机没反应 | 用户点"允许"后 Wise 到了前台，按键发给了 Wise 自己 | 每步绑定目标窗口，发送前切回并核对 | 第 15 节 |
| 同一条推送发了两次 | flush 和 process 并发；假模型不让出事件循环，测试没抓到 | asyncio.Lock + 会 sleep 的假模型 | 第 6 节 |
| 外部内容能绕过推送时间窗 | 用"结果以 ⏰ 开头"判断紧急，模型输出可被诱导 | 只看用户创建的任务本身 | 第 6 节 |
| 文件正文以 "ERROR:" 开头时没被标为外部内容 | 通用层把它当成工具失败 | 成功读取先加边界再进统一检查 | 第 22 节 |
| 中文"记住我的密码"没被过滤 | `\b` 在中文字符之间不算词边界 | 中文词不加 `\b` | 第 12 节 |
| PowerShell 脚本中文乱码报错 | 5.1 把无 BOM 的 .ps1 按 GBK 读 | 脚本只用 ASCII，中文放 UTF-8 文件 | 第 16 节 |
| 改了常量测试仍白等 30 秒 | 默认参数在函数定义时就固定了 | 调用时再读常量 | 第 15 节 |
| 删掉的任务被模型重建 | 聊天记录里说过"设好了"，查列表发现没了就补上 | 记录 removed，列表注明不要重建 | 第 31 节 |
| MCP 参数名写错，结果悄悄不对 | 服务器静默丢掉不认识的参数 | 审批前核对参数表 | 第 32 节 |
| 早期评测大量"失败" | 场景脚本用户全拒、断言绑了演示大脑的输出 | 修场景 | 第 5 节 |

## 流程可视化（设计，未实现）

现在的记录够用，但要靠 SQL 拼。agent 一次运行几十秒就跑完十几步，人看日志跟不上，需要一张"这次运行的图"：

- **时间线泳道**：横轴是时间，泳道分"模型调用 / 工具调用 / 审批 / 压缩与摘要"。每个块显示耗时和 token，点开看参数和结果摘要（沿用脱敏规则）。
- **循环标红**：同一签名的工具调用连成线，第二次出现标黄、第三次标红；步数接近上限时整条时间线标红；被压缩清掉后又被重新调用的结果单独标出。
- **上下文水位**：每一步 prompt tokens 和缓存命中的折线，压缩点画竖线，看压缩有没有生效。
- **工作流视图**：DAG 图上每个节点显示状态、耗时、token，高亮关键路径；点节点跳到它自己的时间线。
- **数据缺口**：现在缺每次工具调用的耗时、每一步模型的输入摘要。需要一张 spans 表（run_id、step、类型、开始、结束、名称、输入摘要、输出摘要、token），工具层和模型层各写一条。
