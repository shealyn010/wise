# 把自己的项目接进 Wise（MCP）

Wise 是 MCP 客户端：你的每个项目（工单系统、校聘通、GitHub 仓库等）包装成一个 MCP 服务器，在「连接」页添加后，就可以直接在聊天里问它。

## 怎么接

1. 用官方 Python SDK 写一个服务器，参考模板 `tests/mcp_demo_server.py`：

   ```python
   from mcp.server.mcpserver import MCPServer
   from mcp_types import ToolAnnotations

   server = MCPServer("workmind", instructions="WorkMind 工单系统")

   @server.tool(annotations=ToolAnnotations(read_only_hint=True))
   def tickets_list(status: str = "open") -> str:
       """列出某个状态的工单（open / closed）。"""
       ...

   if __name__ == "__main__":
       server.run()  # stdio
   ```

2. 打开「连接」→「你的系统（MCP）」，依次填写：
   - 名称（小写，例如 `workmind`）；
   - 命令（例如 `D:\...\python.exe`）；
   - 参数（脚本路径，每行一个）；
   - 环境变量：凭据先存进「设置 → 安全存储」，这里写 `TOKEN=secret:名称` 来引用，不要直接贴明文；
   - 一句说明：助手只看到这一句，看不到完整的工具列表。

3. 连接后，所有工具默认都是「需要你批准」。把只读取数据的工具手动改成「只读：直接运行」。服务器自己声称只读只作参考，Wise 不会采信。

## 统一规范（每个项目都按这个写）

- **工具名**：`对象_动作`，例如 `tickets_list`、`tickets_get`、`tickets_close`、`jobs_search`。一个工具只做一件事。
- **说明**：一句话写清做什么，读还是改，参数各是什么意思。
- **参数**：类型写清楚；列表类工具要支持过滤和分页（`status`、`limit`、`cursor`），不要一次返回几千条。
- **返回**：JSON 文本，带上 `id`、标题、状态、截止时间、链接。后面"建议待办"按"来源 + id"去重，靠的就是这些字段。
- **报错**：抛 `ToolError`（`from mcp.server.mcpserver.exceptions import ToolError`）或它的子类，SDK 会把它变成 `is_error`。只有 `ToolError` 的信息会原样传给助手，其他异常只显示 "Error executing tool X"。错误信息写给人看，例如"工单 99 不存在"。
- **只读和写入分开**：查询和修改不要混在一个工具里，这样才能分别设置权限。

## 例子：WorkMind（在虚拟机上，通过 ssh）

服务器代码在 WorkMind 仓库的 `mcp-server/` 目录（`feat/mcp-server` 分支），跑在 Linux 虚拟机上。Wise 通过 ssh 启动它，仍然走 stdio：

- 命令：`C:\Windows\System32\OpenSSH\ssh.exe`
- 参数：`-o BatchMode=yes`、`-i C:\Users\<你>\.ssh\<密钥>`、`用户@虚拟机IP`、远端 python 路径、远端 `workmind_mcp.py` 路径
- 只读：`work_orders_list`、`work_order_stats`；需要批准：`work_order_set_status`、`work_order_create`
- 用之前，虚拟机上的 WorkMind 后端（8082）要先跑起来，否则调用会提示连不上后端。

Wise 会给服务器补上 Windows 的系统目录变量（`PROGRAMDATA` 等，只是路径，不含凭据）；没有 `PROGRAMDATA` 时，Windows 的 `ssh.exe` 会直接以 255 退出。

## Wise 这边的安全规则

| 规则 | 说明 |
|---|---|
| 只有你能添加服务器 | 服务器是在你电脑上跑的命令，助手没有任何"添加服务器"的工具 |
| 调用都经过 Sentinel | 只读工具直接运行；其他工具要你批准，可以选这一次、本次对话、1 小时或一直 |
| 读过外部内容后改东西，一次一批 | 对话读过邮件、网页或工单内容后，要改你系统里的东西，每次都要单独批准，只能"允许这一次" |
| 返回内容是外部数据 | 用 `<untrusted>` 包起来，检测提示词注入，并把对话标为"读过外部内容" |
| 凭据不外露 | 返回内容里的凭据会被脱敏；直接写在环境变量里的值，在界面上显示为 •••• |
| 主提示词不会越来越长 | 每个系统在主提示词里只占一行，工具清单用到时才通过 `mcp_tools` 加载 |

## 还没做的

- **"建议待办"收件箱**：从系统里发现的待办先放进建议区，你一次勾选确认，按"来源 + id"去重。
- **每个系统一个专精子 agent**：可以用工作流派活，每个子 agent 只加载一个系统的工具和说明。
- **HTTP 方式的服务器**：远程服务器用 streamable HTTP 连接，目前只支持本地 stdio。
