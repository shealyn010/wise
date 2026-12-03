"""<系统名> 的 MCP 服务器（stdio），给 Wise 用。复制这个目录，按 docs/mcp.md 的 SOP 改三处：标了 ① ② ③ 的地方。

原则：不改原系统。这里只调用它已有的接口，原系统的校验、权限和状态机始终是权威；本文件只负责转发请求、精简结果、把错误写成人话。

环境变量（在 Wise 的「连接」页填；令牌写成 secret:名称，从安全存储里取）：
  SYSTEM_URL      原系统地址
  SYSTEM_TOKEN    访问令牌（没有就留空）
  SYSTEM_TIMEOUT  单次请求超时秒数，默认 30

运行：python server.py
"""
from __future__ import annotations

import json
import os
from typing import Annotated, Any, Literal

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

MAX_LIMIT = 50

# ① 名字和一句话说明：Wise 的模型只在需要时才读到这段说明。
server = MCPServer("tracker", instructions="示例任务系统：查询任务；修改任务状态需要用户批准。")

_transport: httpx.AsyncBaseTransport | None = None  # 测试时换成 httpx.MockTransport
READ = ToolAnnotations(read_only_hint=True)  # 只是提示：Wise 不采信，由用户在界面上决定


class SystemError_(ToolError):
    """给人看的错误。必须继承 ToolError，否则 SDK 只会返回 "Error executing tool X"。"""


async def _call(method: str, path: str, *, params: dict | None = None, body: dict | None = None,
                not_found: str | None = None) -> Any:
    """调用原系统；所有失败都变成一句人话。"""
    url = os.environ.get("SYSTEM_URL", "http://localhost:8080").rstrip("/")
    token = os.environ.get("SYSTEM_TOKEN", "")
    timeout = float(os.environ.get("SYSTEM_TIMEOUT", "30"))
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        async with httpx.AsyncClient(base_url=url, timeout=timeout, headers=headers, transport=_transport) as c:
            r = await c.request(method, path, params={k: v for k, v in (params or {}).items() if v is not None},
                                json=body)
    except httpx.TimeoutException:
        raise SystemError_(f"{url} 在 {timeout:.0f} 秒内没有响应") from None
    except httpx.HTTPError as e:
        raise SystemError_(f"连不上 {url}（{type(e).__name__}，服务没启动？）") from None
    if r.status_code == 404 and not_found:
        raise SystemError_(not_found)
    if r.status_code in (401, 403):
        raise SystemError_("没有权限：检查 SYSTEM_TOKEN")
    if r.status_code >= 400:
        raise SystemError_(f"系统拒绝了请求（HTTP {r.status_code}）：{r.text[:200]}")
    # ② 如果原系统把数据包在 {code, message, data} 里，在这里拆开，并把业务错误码转成 SystemError_。
    return r.json()


def _slim(item: dict) -> dict:
    """只留助手需要的字段：id、标题、状态、时间、链接。字段越少，越省 token，越不容易被长文本里的注入利用。"""
    return {"id": item.get("id"), "title": item.get("title"), "status": item.get("status"),
            "due": item.get("due"), "url": item.get("url")}


def _out(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, default=str)


# ③ 工具。规则：名字是“对象_动作”，一个工具只做一件事，读和改分开；列表一定要有上限。
@server.tool(annotations=READ)
async def tasks_list(status: Literal["open", "done"] | None = None,
                     limit: Annotated[int, Field(ge=1, le=MAX_LIMIT)] = 20,
                     page: Annotated[int, Field(ge=1, le=1000)] = 1) -> str:
    """列出任务（只读）。status：open 或 done，不填就是全部；limit 每页条数（最多 50）；page 页码。"""
    data = await _call("GET", "/api/tasks", params={"status": status, "limit": limit, "page": page})
    items = data.get("items", []) if isinstance(data, dict) else data
    return _out({"items": [_slim(i) for i in items], "page": page, "total": (data or {}).get("total")})


@server.tool(annotations=READ)
async def tasks_get(id: str) -> str:
    """一条任务的详情（只读）。"""
    return _out(await _call("GET", f"/api/tasks/{id}", not_found=f"任务 {id} 不存在"))


@server.tool()
async def tasks_set_status(id: str, status: Literal["open", "done"]) -> str:
    """修改任务状态（会改数据）。能不能改由原系统判断。"""
    data = await _call("PUT", f"/api/tasks/{id}/status", body={"status": status}, not_found=f"任务 {id} 不存在")
    return _out(_slim(data))


if __name__ == "__main__":
    server.run()
