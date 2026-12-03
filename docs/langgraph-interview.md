# LangGraph 面试准备：框架理解 + Wise 里的实现细节

> 代码在 `wisp/workflows.py`（约 580 行），测试在 `tests/test_workflows.py`。版本：langgraph 1.2.24，langgraph-checkpoint-sqlite 3.1.3。
> 设计背景、审查修复见 [engineering-notes.md](engineering-notes.md) §18、§20、§24。

---

## 一、先用 30 秒讲清楚"我怎么用的"

> 主 Agent 遇到能拆成几块独立长任务的请求，会调用 `workflow_create` 交一份计划（节点、任务、依赖、资源）。
> 我先校验这份计划：最多 12 个节点、id 唯一、依赖存在，再用 Kahn 算法判环。校验通过后，按计划**动态**建一个 `StateGraph`：
> - 没有依赖的节点从 START 出发；
> - 有多个依赖的节点用 `add_edge([a, b], c)` 做汇合；
> - 叶子节点连到 END。
>
> 编译时挂 `AsyncSqliteSaver` 检查点，`thread_id = wf-<id>`，`max_concurrency = 3`。
> 每个节点就是一次现有的"干净上下文后台运行"，所以节点里的每次工具调用仍然经过安全层 Sentinel。
> 节点多于 6 个、或者要用鼠标键盘时，图的第一个节点会调用 `interrupt()`，等用户在界面上点"执行"，再用 `Command(resume=True)` 继续。
> 框架负责并行、汇合、检查点和暂停恢复；安全、幂等、预算、资源锁是我在框架外补的。

---

## 二、框架理解（概念题）

### 1. LangGraph 是什么？和 LangChain 什么关系？
- 它是把 LLM 应用写成**有状态的图**的编排框架，底层是 Pregel / BSP（整体同步并行）模型。
- LangChain 提供组件（模型、工具、提示词）；LangGraph 负责控制流：循环、分支、并行、持久化和人工介入。
- 早期 LangChain 的 `AgentExecutor` 是黑盒循环，LangGraph 把这个循环变成显式的图，可以控制、恢复和调试。
- LangGraph 可以不用 LangChain 单独用。Wise 就没用 LangChain，节点里直接调自己的 agent。

### 2. 核心概念
| 概念 | 一句话 | Wise 里 |
|---|---|---|
| State | 图里流动的共享状态，通常是 TypedDict | `WFState`，只有一个键 `results` |
| Reducer | 多个更新怎么合并到同一个键：默认覆盖，`Annotated[类型, 函数]` 自定义 | `_merge`：字典合并 |
| Node | 函数，读 state、返回**部分更新** | 每个计划步骤一个节点，返回 `{"results": {nid: 状态}}` |
| Edge | 普通边（固定跳转）、条件边（按函数返回值选路）、汇合边 `add_edge([a, b], c)` | 只用普通边和汇合边 |
| START / END | 虚拟起点和终点 | 无依赖的节点接 START，叶子节点接 END |
| compile | 校验图结构，绑定 checkpointer 等，生成可运行的 app | `compile(checkpointer=saver)` |
| Checkpointer | 每个 superstep 之后把状态存下来，按 `thread_id` 区分 | `AsyncSqliteSaver`，单独的 `data/workflows.sqlite` |
| interrupt / Command | 节点内暂停、等外部输入，再用 `Command(resume=值)` 继续 | 计划确认 |
| Send | 运行时动态分发：map-reduce 时同一个节点跑 N 份 | 没用（原因见下） |
| Store | 跨 thread 的长期记忆（checkpointer 是单 thread 的短期记忆） | 没用，长期记忆在 Wise 自己的 memory 里 |

### 3. 执行模型：superstep（必问）
- 每一步先找出被触发的节点（订阅的 channel 有更新），然后**并行**执行这些节点。
- 这些节点的写入在这一步结束时**一起**经过 reducer 应用，然后保存一次检查点，再进入下一步。
- 所以同一步里并行的节点**互相看不到对方的写入**，只能看到上一步结束时的状态。
- `recursion_limit` 限制的是 superstep 的个数，不是节点个数。早期版本默认是 25，本机的 1.2.24 实测默认约 1 万。Wise 显式设成 100：12 个节点的 DAG 远用不到，设上限是为了防止失控。
- `max_concurrency` 限制同一步里同时跑多少个任务。Wise 设成 3。

### 4. 为什么并行节点写同一个键必须有 reducer？
- 没有 reducer 时，同一步里两个节点写同一个键会报 `InvalidUpdateError`，本机实测的报错是 "Can receive only one value per step"。
- Wise 的并行节点都写 `results`，所以用 `Annotated[dict, _merge]` 把各自的 `{nid: 状态}` 合并起来。
- 追问"能不能用 `operator.add`"：可以，那是列表拼接。这里用字典是为了按节点 id 查。

### 5. `add_edge([a, b], c)` 和分别写 `add_edge(a, c)`、`add_edge(b, c)` 有什么区别？（高频细节）
- `add_edge([a, b], c)` 是**汇合**：内部是一个屏障 channel，a 和 b **都**完成后，c 只跑一次。
- 分开写是"任一触发"：a 或 b 任何一个完成都会触发 c。
  - a、b 在同一步完成时，c 在下一步只跑一次；
  - 但如果 a、b 的路径长短不同、在不同步完成，c 会**跑两次**，而且第一次跑的时候 b 还没结果。
- 本机实测：START→a、START→b→b2，a 和 b2 分开连到 c，c 跑了两次（`[a, b, b2, c, c]`）；改成 `add_edge(["a", "b2"], "c")` 后只跑一次。
- Wise 的依赖语义是"全部上游完成"，所以多依赖一律用列表形式（`workflows.py` 里 `_graph` 的 `add_edge(deps, node)`）。

### 6. Checkpoint 存了什么？恢复语义是什么？
- 每个 superstep 后存一份：各 channel 的值、版本号，以及下一步要跑哪些节点（`next`）。
- 某一步里有节点失败或进程被杀时，**同一步已经成功的节点**的写入会作为 pending writes 存下来。恢复时只重跑没完成的节点。这一点测过：a、b 完成后杀掉 c，恢复后只跑 c 和汇总。
- 用 `ainvoke(None, config)` 从最新检查点继续；用 `aget_state(config)` 查看当前状态和 `next`。
- 还有 time travel：`get_state_history` 回到某个历史检查点分叉，`update_state` 人工改状态。Wise 没用，但要知道。

### 7. interrupt 的细节（高频坑）
- `interrupt(值)` 在节点内抛出一个特殊异常，图暂停，`ainvoke` 返回的结果里带 `__interrupt__`。
- 恢复时用 `Command(resume=x)`。**包含 interrupt 的节点会从头重新执行**，这一次 `interrupt()` 直接返回 x。
- 所以 interrupt **之前**的代码必须是幂等的，不能有副作用。Wise 的 `_review` 节点只有一行 `interrupt(...)`，前面什么都不做。
- 必须有 checkpointer 才能用 interrupt，暂停的状态就存在 checkpoint 里。
- 另一种做法是编译时设 `interrupt_before` / `interrupt_after` 静态断点。动态 `interrupt()` 更灵活，可以带上要展示的数据。

### 8. 流式输出
- `astream` 有几种模式：`values`（每步后的完整状态）、`updates`（每步的增量）、`messages`（LLM token 流）、`custom`（节点里自己发的事件）。
- Wise 用的是 `ainvoke`。进度不靠 LangGraph 的流：节点状态写进 SQLite，再经由事件总线和 SSE 推给前端。原因是进度要在**重启后**还能看到，而且多个页面要同时看到。

### 9. LangGraph 和其他框架比
- **对比 CrewAI、AutoGen**：它们偏"角色和对话"抽象，上手快但控制粒度粗；LangGraph 更底层，状态、边、持久化都显式可控，适合需要恢复、审计和人工确认的生产流程。
- **对比自己写 asyncio 调度**：汇合、持久化、崩溃恢复、暂停恢复都要自己写，容易出错。这也是选 LangGraph 的原因。
- **代价**：框架概念多；动态图每次恢复都要按同样的计划重建；有些行为（pending writes、interrupt 重跑）要读源码或做实验才能确认。

---

## 三、Wise 里的实现细节（深挖题）

### 1. 为什么图是动态建的？为什么不用 Send？
- 计划是模型在运行时给出的，节点个数和依赖关系事先不知道，所以每个工作流按计划现建图。重启恢复时从库里读同一份计划重建，节点名一致，才能对上检查点。
- `Send` 适合"同一个处理函数，对 N 个输入做 map"。Wise 的节点任务各不相同，而且有任意 DAG 依赖，直接建静态边更清楚，也方便在界面上画出计划。
- 也没用条件边：分支判断（上游失败就跳过）放在节点内部做，见第 3 点。

### 2. 为什么 state 只放状态，不放结果？
- `results` 里只有 `{节点: done/failed/skipped}`。真正的结果文本放在 `wf_nodes` 表里。原因有三个：
  1. **检查点保持很小**，每一步都要序列化一次；
  2. 结果带着**污点标签**（读过网页或邮件），要和标签一起存，下游取用时再按标签包上 `<untrusted>`；
  3. 界面、`workflow_status` 和推送都直接读库，不依赖 LangGraph 的内部格式。

### 3. 一个节点失败了怎么办？
- 节点函数**不抛异常**，失败时返回 `"failed"`。
  - 原因：节点抛异常会让整个 superstep 失败、整个图停下，同一步里其他并行节点的结果也拿不到。
- 下游节点先检查依赖，有上游不是 done 就把自己标成 `skipped`，直接返回，不调用模型。
- 这样一张图里部分成功、部分失败可以共存，最后汇总时如实说明。

### 4. 重启恢复为什么还要自己查库？
- 双保险。节点一开始就看库里自己的状态：已经是 done、failed、skipped 或 cancelled 就直接返回，不依赖框架的 pending writes 细节。
- 启动时 `resume_all` 会把状态还是 `running` 的节点改回 `pending`（进程是被杀的），然后 `ainvoke(None, cfg)` 继续。
- 检查点还没生成时（刚建就崩了），`aget_state` 返回空，就从头开始跑。

### 5. 重跑节点会不会重复执行副作用？（必问）
- LangGraph 只保证"已完成的节点不重跑"，**正在跑的节点被杀后会从头再跑**，节点里的工具调用也会再来一遍。
- 我加了**副作用日志**：
  - 按 (工作流, 节点, 工具, 规范化参数, 同参数调用序号) 定位一个动作；
  - 写操作执行前先记 pending 意图，成功后改成 done；
  - 重跑时遇到 done，直接返回上次的回执，不再执行；
  - 遇到 pending（不知道上次到底成没成功），节点失败，提示用户去核对，**不盲目重放**。
- 这是"至多一次加人工核对"，不是分布式事务。外部系统没有提供幂等键时，没法做到恰好一次。

### 6. 取消、超时、预算怎么做？
- **取消**：先写库（工作流状态改成 cancelled），再取消驱动图的 asyncio 任务。节点里每次调用工具前都会问一次 `stop_check`，停了就抛 `WorkflowStopped`；挂着的审批全部作废。
- **超时**：每个节点用 `asyncio.timeout(600)`，等资源锁的时间也算在内。
- **预算**：整个工作流有 token 预算（默认 20 万），**包括正在运行的节点的实时用量**。超了以后，不能在节点里直接取消包含自己的那个任务，所以另起一个中止任务，当前节点抛 `WorkflowStopped`；关闭引擎前会等中止任务清理完。
- **关闭应用**：只取消任务，状态保持 running，下次启动接着跑。被打断的节点退回 pending，这一点是测试抓到的 bug 修出来的。

### 7. 并行节点抢同一个资源怎么办？
- 节点可以声明资源：`desktop` 或 `file:路径`。每个资源一把 asyncio 锁，**按固定顺序**加锁（防死锁）。
- `desktop` 还要拿进程级的桌面租约：聊天里的电脑操作和工作流节点不能同时动鼠标。
- 写文件工具会按规范化后的真实路径自动加锁，不依赖模型自己声明。

### 8. 安全怎么和 LangGraph 结合？
- 节点运行**拿不到** workflow_* 工具，不能在节点里再建工作流：既不给模型看到，执行层也会再拒一次。
- 污点沿边传播：上游读过外部内容，下游一开始就带 untrusted 标签，上游结果用 `<untrusted>` 包起来。
- 导入 LangGraph 之前强制 `LANGSMITH_TRACING=false`，对话内容不发到外部。

### 9. 怎么测的？（工作流专项 55 项）
- 用假模型让节点 `await asyncio.sleep`，按时间区间证明并行节点**确实重叠**，并发不超过 3，汇合节点等全部上游完成后才开始。
- 同一个库和检查点文件"关掉再起"：已完成的节点不重跑，重跑的节点不重复加待办。
- 还覆盖：坏图校验（环、自依赖、未知依赖）、失败后下游跳过、污点传播、取消后审批作废、预算耗尽、两个桌面节点不重叠、计划确认的批准和拒绝、节点内调用 workflow_create 被拒。

---

## 四、可能的追问和简短回答

| 问 | 答 |
|---|---|
| checkpointer 为什么单独一个 SQLite 文件？ | 和业务库分开，LangGraph 自己建表、自己升级结构，不和业务迁移互相影响；业务状态以自己的表为准 |
| 生产环境用什么 checkpointer？ | 多进程或多机用 Postgres（或 Redis）checkpointer。SQLite 适合单机单进程，Wise 就是这种情况 |
| 节点之间怎么传数据？ | 小的控制信息走 state；大结果走数据库，下游按依赖读取，并按标签包裹 |
| 如果计划要改（加节点）怎么办？ | 现在不支持中途改图，要取消后重建。理论上可以用 `update_state` 改状态，但图结构是编译时固定的 |
| 子图（subgraph）用过吗？ | 没用。每个节点内部是 Wise 自己的 agent 循环（工具调用、审查），不是 LangGraph 子图。好处是这套循环已经被大量测试覆盖，安全检查只有一处 |
| 为什么不直接用 `create_react_agent`？ | Wise 的 agent 循环里有 Sentinel 审批、污点、凭据代理、模型分级、结果审查，预置的 ReAct agent 放不进这些。LangGraph 只用在"多个 agent 运行之间的编排"这一层 |
| durability（持久化时机）？ | 1.x 可以选每步同步写、异步写或只在退出时写。要能崩溃恢复就得每步写，代价是每步一次 IO，对几分钟级的节点可以忽略 |
| 最大的坑是什么？ | ① interrupt 恢复时节点从头执行，interrupt 之前不能有副作用；② 汇合要用列表形式，否则节点可能跑两次；③ 正在跑的节点被杀后会整个重跑，副作用要自己做幂等 |
