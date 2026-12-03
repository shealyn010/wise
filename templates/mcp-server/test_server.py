"""模板的测试：假后端（httpx.MockTransport）+ 进程内的真实 MCP 客户端，不连网络、不碰数据库。

每个工具至少一条正常、一条出错；写工具还要检查发出去的请求。运行：python -m pytest test_server.py
"""
import json

import httpx
import pytest
from mcp import Client

import server as srv

pytestmark = pytest.mark.anyio

TASKS = {"7": {"id": "7", "title": "交周报", "status": "open", "due": "2026-12-05", "url": "http://x/7",
               "body": "很长的正文" * 100}}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def backend(monkeypatch):
    seen = []

    def handle(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        tid = req.url.path.rsplit("/", 2)[-2] if req.url.path.endswith("/status") else req.url.path.rsplit("/", 1)[-1]
        if req.url.path == "/api/tasks":
            return httpx.Response(200, json={"items": list(TASKS.values()), "total": len(TASKS)})
        if tid not in TASKS:
            return httpx.Response(404, json={})
        if req.method == "PUT":
            return httpx.Response(200, json={**TASKS[tid], **json.loads(req.content)})
        return httpx.Response(200, json=TASKS[tid])

    monkeypatch.setattr(srv, "_transport", httpx.MockTransport(handle))
    return seen


async def call(name, args=None):
    async with Client(srv.server) as c:
        r = await c.call_tool(name, args or {})
        return r.content[0].text, r.is_error


async def test_tools_are_listed_with_read_hints():
    async with Client(srv.server) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    assert set(tools) == {"tasks_list", "tasks_get", "tasks_set_status"}
    assert tools["tasks_list"].annotations.read_only_hint and not tools["tasks_set_status"].annotations


async def test_list_is_slim_and_capped(backend):
    text, err = await call("tasks_list", {"status": "open"})
    assert not err and "交周报" in text and "很长的正文" not in text
    assert backend[0].url.params["status"] == "open"
    _, err = await call("tasks_list", {"limit": 500})
    assert err  # over the cap: refused before any request


async def test_errors_are_readable(backend):
    text, err = await call("tasks_get", {"id": "99"})
    assert err and "任务 99 不存在" in text


async def test_write_sends_what_it_says(backend):
    text, err = await call("tasks_set_status", {"id": "7", "status": "done"})
    assert not err and json.loads(text)["status"] == "done"
    assert backend[-1].method == "PUT" and json.loads(backend[-1].content) == {"status": "done"}


async def test_unreachable_system(monkeypatch):
    def down(req):
        raise httpx.ConnectError("refused")
    monkeypatch.setattr(srv, "_transport", httpx.MockTransport(down))
    text, err = await call("tasks_list")
    assert err and "连不上" in text
