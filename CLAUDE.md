# Wise（目录名 muse-clone，包名 wisp）

本地运行的个人 AI 助手：Python 3.13、FastAPI、SQLite、LangGraph。模型只提议，有副作用的动作由 Sentinel 裁决。

## 命令

```
uv sync --inexact                                         # 装依赖
.venv\Scripts\python -m pytest -q -n 8                    # 全量测试（原生循环）
.venv\Scripts\python -m pytest -q -n 8 --loop=both        # 两种后台循环各跑一遍，合并前必跑
.venv\Scripts\python -m ruff check .                      # 只查真错误，不管风格
.venv\Scripts\python -m evals.run --brain demo --set smoke
.venv\Scripts\python -m evals.memory.bench                # 记忆评测，脚本模型，不花钱
.venv\Scripts\python -m evals.lessons.bench               # 经验学习评测，脚本模型，不花钱
```

- 不要用 `uv run pytest`：wisp 没有装成包，导入会失败。
- `--brain deepseek` 会花钱。先估算费用，得到用户同意再跑。

## 必须守住的规则

- 工具只经过 `Agent.execute_tool`，动作只由 `wisp/sentinel.py` 放行。
- 标签只加不减：读过私人数据是 `tainted`，读过外部内容是 `untrusted`。把存下来的内容再给模型看，要带上它的标签。
- 外部内容进提示词要用 `guard.wrap_untrusted` 包起来。
- 横切逻辑写成 `wisp/middleware/` 里的中间件，不要直接加进 `agent.py` 的循环。中间件顺序有意义，见 `build()`。
- 后台循环有两份实现（`Agent._native_loop` 和 `wisp/lc/`），行为必须一致，由 `tests/parity` 保证。只有有意改变行为时才能重录轨迹。
- `memories` 表只有 `wisp/memory/store.py` 能读写。
- 系统提示里不放每分钟都变的内容，否则前缀缓存失效。
- 旧数据库必须能直接升级：新表写进 `SCHEMA`，新列加到 `DB.__init__` 的 ALTER 列表。

## 改代码

- 修缺陷先写会失败的测试，再改实现。不放宽断言，不跳过测试。
- 测试不碰真实桌面、真实 `data/` 和付费模型。
- 异常不能静默吞掉：要么处理，要么用 `db.log` 记下来。
- 注释解释原因，用英文；`docs/` 用中文。
- 数字必须有出处（命令或结果文件）。没有数据就写“无量化数据”。
- 不推送，不改远程仓库设置，除非用户明确要求。

## 验收

`acceptance.json` 列出必查用例，由 `tools/dev_acceptance/gate.py` 执行：

```
$env:PYTEST_ADDOPTS = "-n 8"; .venv\Scripts\python -B tools/dev_acceptance/gate.py
```

返回 0 只表示可以进入人工评审。新规则要先由用户确认，再写进 `rules`。
