"""MCP client: the user's own systems (a ticket tracker, a job board, a repo...) wrapped as MCP servers.

Only the user adds a server (Settings, through the API): the model can't, because a server is a command that runs on
this computer. Each server's tools are discovered and stored; every tool starts as "ask" (treated as a write,
needs the user's OK) until the user marks it read-only. A server's own read-only hint is shown as a suggestion and
never trusted. Calls go through the Sentinel like any tool; results are outside content (wrapped, untrusted).

The model sees one line per server in its prompt and two tools (mcp_tools, mcp_call): a server's tool list is only
loaded when needed, so connecting more systems doesn't grow every prompt.

Connections: one long-lived task per server holds the MCP session (the SDK's context managers must be entered and
left in the same task); calls are queued to it. An idle connection closes after IDLE seconds and reopens on demand.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import os
import re
import time
from contextlib import suppress
from typing import Any

from .clip import clip, clip_json

NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
MODES = ("ask", "read", "off")
IDLE = 300.0
CONNECT_TIMEOUT = 30.0
CALL_TIMEOUT = 120.0
MAX_TOOLS = 200
MAX_RESULT = 20_000
STATS_DAYS = 90  # call records kept for latency / success statistics
LOST = (-32000, -32001)  # mcp_types CONNECTION_CLOSED, REQUEST_TIMEOUT: sent, but no answer came back
SECRET_REF = re.compile(r"^secret:([A-Za-z0-9._-]{1,64})$")
# System folders Windows programs expect on top of the SDK's minimal environment (ssh.exe exits 255 without
# PROGRAMDATA). Plain paths, never credentials: the rest of the user's environment still stays out.
SYSTEM_ENV = ("PROGRAMDATA", "ALLUSERSPROFILE", "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES",
              "WINDIR", "COMSPEC")


class MCPError(Exception):
    pass


class MCPUnknown(MCPError):
    """The request went out but no answer came back: the tool may or may not have run."""


def _percentile(sorted_ms: list[int], p: float) -> int:
    return sorted_ms[min(len(sorted_ms) - 1, int(p * len(sorted_ms)))] if sorted_ms else 0


# -- results as text for the model -------------------------------------------------------------
# Files often come back base64-encoded: as image/audio/resource blocks, or inside a text or structured result (a list
# of attachments with a "data" field). The model can't read base64 and it costs ~1 token per 1.3 bytes, so it never
# goes into the result: binary is replaced by a short marker that keeps what the file is (name, uri, type, size).
B64_CHARS = r"A-Za-z0-9+/_\-"
# One run, possibly wrapped over lines of 60+ characters with a shorter last line (MIME, PEM). Counted from B64_MIN.
B64_RUN = re.compile(rf"(?<![{B64_CHARS}])(?:(?:[{B64_CHARS}]{{60,}}\r?\n)+[{B64_CHARS}]+|[{B64_CHARS}]{{60,}})={{0,2}}")
B64_MIN = 200
B64_KEYS = {"data", "blob", "base64", "b64", "bytes"}  # a value under one of these keys is checked from B64_KEY_MIN
B64_KEY_MIN = 64
RESOURCE_TEXT = 8_000  # an embedded text resource's share of the result


def _size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{round(n / 1024)} KB"
    return f"{n / 1024 / 1024:.1f} MB"


def _b64_bytes(run: str) -> int:
    run = re.sub(r"\s", "", run)
    return len(run.rstrip("=")) * 3 // 4


def _b64_marker(run: str) -> str:
    return f"[base64, ~{_size(_b64_bytes(run))} omitted]"


def _looks_b64(run: str) -> bool:
    """A long run of base64 characters that is data, not a word, an id or a path: from 1000 characters always; below
    that it must mix upper case, lower case and digits, with few / + _ - (a path has one every few characters)."""
    run = re.sub(r"\s", "", run).rstrip("=")
    if len(run) >= 1000:
        return True
    return (any(c.isupper() for c in run) and any(c.islower() for c in run) and any(c.isdigit() for c in run)
            and sum(c in "+/_-" for c in run) <= len(run) * 0.1)


def strip_base64(text: str) -> str:
    """Text with every long base64 run replaced by a marker. The marker has no quote or backslash, so JSON stays JSON."""
    def sub(m: re.Match) -> str:
        run, tail = m.group(0), ""
        lines = run.splitlines(keepends=True)
        if len(lines) > 1:  # the short last line is part of the run only for one wrap width (2+ lines) or padding
            widths = {len(x.rstrip("\r\n")) for x in lines[:-1]}
            last = lines[-1]
            if not (last.endswith("=") or (len(lines) > 2 and len(widths) == 1 and len(last) <= min(widths))):
                body = "".join(lines[:-1])
                run, tail = body.rstrip("\r\n"), body[len(body.rstrip("\r\n")):] + last
        if len(re.sub(r"\s", "", run)) >= B64_MIN and _looks_b64(run):
            return _b64_marker(run) + tail
        return m.group(0)
    return B64_RUN.sub(sub, text)


def _decodes_b64(value: str) -> bool:
    v = re.sub(r"\s", "", value)
    if not re.fullmatch(rf"[{B64_CHARS}]+={{0,2}}", v) or re.fullmatch(r"[0-9a-fA-F]+", v):  # hex is an id or hash
        return False
    try:
        base64.b64decode(v.replace("-", "+").replace("_", "/") + "=" * (-len(v) % 4), validate=True)
    except (ValueError, binascii.Error):
        return False
    return True


def strip_base64_json(data: Any, key: str = "") -> Any:
    """A parsed JSON value with base64 removed: a value under a data/blob key that decodes as base64 becomes a marker,
    every other string loses its long base64 runs. The structure is kept, so it still serializes as JSON."""
    if isinstance(data, dict):
        return {k: strip_base64_json(v, str(k)) for k, v in data.items()}
    if isinstance(data, list):
        return [strip_base64_json(v, key) for v in data]
    if isinstance(data, str):
        if key.lower() in B64_KEYS and len(data) >= B64_KEY_MIN and _decodes_b64(data) and _looks_b64(data):
            return _b64_marker(data)
        return strip_base64(data)
    return data


def _clean_text(text: str) -> str:
    """A text block without base64: JSON is cleaned as a structure (and reserialized only if something changed)."""
    if text.lstrip()[:1] in ("{", "["):
        try:
            data = json.loads(text)
        except ValueError:
            pass
        else:
            cleaned = strip_base64_json(data)
            return text if cleaned == data else json.dumps(cleaned, ensure_ascii=False)
    return strip_base64(text)


def _block(block: Any) -> str:
    """One content block as text. Binary is never included: what the file is (name, uri, type, size) always is."""
    kind = getattr(block, "type", "") or "content"
    if kind == "text":
        return _clean_text(block.text or "")
    if kind in ("image", "audio"):
        mime = getattr(block, "mime_type", "") or ""
        return f"[{kind}{' ' + mime if mime else ''}, ~{_size(_b64_bytes(getattr(block, 'data', '') or ''))} omitted]"
    if kind == "resource_link":
        details = ", ".join(x for x in (block.mime_type or "", _size(block.size) if block.size is not None else "") if x)
        line = f"[file {block.name}{f' ({details})' if details else ''} uri={block.uri}]"
        about = " ".join((block.description or block.title or "").split())
        return line + (f" {about[:200]}{'…' if len(about) > 200 else ''}" if about else "")
    if kind == "resource":
        r = block.resource
        mime = getattr(r, "mime_type", "") or ""
        if getattr(r, "text", None) is not None:
            head = f"[resource uri={r.uri}{f' ({mime})' if mime else ''}]"
            return head + "\n" + clip(_clean_text(r.text), RESOURCE_TEXT, "Read the resource for the rest.")
        blob = getattr(r, "blob", "") or ""
        details = ", ".join(x for x in (mime, f"~{_size(_b64_bytes(blob))}") if x)
        return f"[resource uri={r.uri} ({details}), binary content omitted]"
    return f"[{kind} omitted]"


def render_result(result: Any) -> str:
    """A CallToolResult as text for the model: blocks in order (see _block); structured content as JSON only when
    there are no blocks (a server should send the same as text too). No base64 gets through."""
    parts = [_block(b) for b in result.content or []]
    if result.structured_content and not parts:
        parts.append(json.dumps(strip_base64_json(result.structured_content), ensure_ascii=False))
    return "\n".join(parts) or "(empty result)"


def check_config(name: str, command: str, args: Any, env: Any, cwd: Any) -> tuple[str, str, list, dict, str]:
    name = str(name or "").strip().lower()
    if not NAME_RE.match(name):
        raise ValueError("name: lowercase letters, digits, - and _ (start with a letter, at most 32)")
    command = str(command or "").strip()
    if not command or len(command) > 500:
        raise ValueError("command is required")
    if not isinstance(args, list) or len(args) > 50 or not all(isinstance(a, str) and len(a) < 1000 for a in args):
        raise ValueError("args must be a list of strings")
    if not isinstance(env, dict) or len(env) > 50 or not all(
            isinstance(k, str) and re.match(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$", k) and isinstance(v, str) and len(v) < 4096
            for k, v in env.items()):
        raise ValueError("env must map variable names to strings ('secret:NAME' uses a stored credential)")
    return name, command, args, env, str(cwd or "").strip()


class MCPHub:
    def __init__(self, db):
        self.db = db
        self._conns: dict[int, dict] = {}  # server id -> {"queue", "task", "ready"}
        self._lock = asyncio.Lock()

    # -- configuration (the user's, via the API) --------------------------------------------
    def servers(self) -> list[dict]:
        return self.db.all("SELECT * FROM mcp_servers ORDER BY name")

    def server(self, name_or_id) -> dict | None:
        key = "id" if isinstance(name_or_id, int) else "name"
        return self.db.one(f"SELECT * FROM mcp_servers WHERE {key}=?", (name_or_id,))

    def add(self, name, command, args=None, env=None, cwd="", description="") -> dict:
        name, command, args, env, cwd = check_config(name, command, args or [], env or {}, cwd)
        if self.server(name):
            raise ValueError(f"a server named {name} already exists")
        sid = self.db.insert("mcp_servers", name=name, command=command, args=json.dumps(args),
                             env=json.dumps(env), cwd=cwd, description=str(description or "")[:300], enabled=1,
                             created=self.db.clock.now())
        return self.server(sid)

    async def remove(self, sid: int) -> None:
        await self.close(sid)
        self.db.execute("DELETE FROM mcp_calls WHERE server_id=?", (sid,))
        self.db.execute("DELETE FROM mcp_tools WHERE server_id=?", (sid,))
        self.db.execute("DELETE FROM mcp_servers WHERE id=?", (sid,))
        self.db.execute("DELETE FROM grants WHERE connector='mcp' AND target LIKE ?", (f"{self._name(sid)}/%",))

    def _name(self, sid: int) -> str:
        return (self.server(sid) or {}).get("name", "")

    def tools(self, sid: int, include_off: bool = True) -> list[dict]:
        rows = self.db.all("SELECT * FROM mcp_tools WHERE server_id=? ORDER BY name", (sid,))
        return [r for r in rows if include_off or r["mode"] != "off"]

    def tool(self, server: str, name: str) -> dict | None:
        return self.db.one("SELECT t.* FROM mcp_tools t JOIN mcp_servers s ON s.id=t.server_id "
                           "WHERE s.name=? AND t.name=?", (server, name))

    def set_mode(self, sid: int, tool: str, mode: str) -> None:
        if mode not in MODES:
            raise ValueError(f"mode must be one of {', '.join(MODES)}")
        if not self.db.execute("UPDATE mcp_tools SET mode=? WHERE server_id=? AND name=?", (mode, sid, tool)).rowcount:
            raise KeyError(tool)

    def catalog(self) -> str:
        """One line per enabled server for the system prompt (stable: changes only when the user edits servers)."""
        lines = []
        for s in self.servers():
            if not s["enabled"]:
                continue
            n = self.db.one("SELECT COUNT(*) n FROM mcp_tools WHERE server_id=? AND mode!='off'", (s["id"],))["n"]
            lines.append(f"- {s['name']}: {s['description'] or '(no description)'} ({n} tools)")
        return "\n".join(lines)

    # -- connections ------------------------------------------------------------------------
    def _params(self, s: dict):
        from mcp import StdioServerParameters
        env = {k: os.environ[k] for k in SYSTEM_ENV if os.environ.get(k)}
        for k, v in json.loads(s["env"] or "{}").items():
            if m := SECRET_REF.match(v):
                row = self.db.get("secrets", m.group(1), key="name")
                if not row:
                    raise MCPError(f"credential '{m.group(1)}' isn't stored (Settings → Secure storage)")
                v = row["value"]
            env[k] = v
        return StdioServerParameters(command=s["command"], args=json.loads(s["args"] or "[]"), env=env,
                                     cwd=s["cwd"] or None)

    async def _holder(self, sid: int, params, conn: dict) -> None:
        from mcp import Client
        ready: asyncio.Future = conn["ready"]
        queue: asyncio.Queue = conn["queue"]
        try:
            async with Client(params, read_timeout_seconds=CALL_TIMEOUT) as client:
                ready.set_result(True)
                while True:
                    try:
                        job = await asyncio.wait_for(queue.get(), IDLE)
                    except TimeoutError:
                        break
                    if job is None:
                        break
                    fn, fut = job
                    try:
                        result = await fn(client)
                        if not fut.done():
                            fut.set_result(result)
                    except Exception as e:  # noqa: BLE001 - reported to the caller
                        if not fut.done():
                            fut.set_exception(e)
        except BaseException as e:  # noqa: BLE001 - a failed start is reported to whoever waits on ready
            if not ready.done():
                ready.set_exception(MCPError(f"couldn't start: {e}"))
            if isinstance(e, asyncio.CancelledError):
                raise
        finally:
            if self._conns.get(sid) is conn:
                del self._conns[sid]
            while not queue.empty():  # anything queued after the connection went away
                job = queue.get_nowait()
                if job and not job[1].done():
                    job[1].set_exception(MCPError("connection closed"))

    async def _run(self, sid: int, fn, timeout: float | None = None):
        timeout = timeout or CALL_TIMEOUT
        async with self._lock:
            conn = self._conns.get(sid)
            if conn is None or conn["task"].done():
                s = self.server(sid)
                if not s:
                    raise MCPError("no such server")
                loop = asyncio.get_running_loop()
                conn = {"queue": asyncio.Queue(), "ready": loop.create_future()}
                conn["task"] = asyncio.create_task(self._holder(sid, self._params(s), conn))
                self._conns[sid] = conn
            try:
                await asyncio.wait_for(asyncio.shield(conn["ready"]), CONNECT_TIMEOUT)
            except TimeoutError:
                conn["task"].cancel()
                raise MCPError("the server didn't start in time") from None
        fut = asyncio.get_running_loop().create_future()
        await conn["queue"].put((fn, fut))
        try:
            return await asyncio.wait_for(fut, timeout)
        except TimeoutError:
            raise MCPUnknown(f"no answer within {int(timeout)} s") from None
        except MCPError:
            raise  # ours: the connection was gone before the request went out
        except Exception as e:  # noqa: BLE001 - the SDK's errors, reworded for the agent
            if getattr(e, "code", None) in LOST or isinstance(e, (ConnectionError, EOFError)) or \
                    type(e).__name__ in ("ClosedResourceError", "BrokenResourceError", "EndOfStream"):
                raise MCPUnknown(f"the connection was lost before an answer came ({e})") from None
            raise MCPError(getattr(e, "message", None) or str(e) or type(e).__name__) from None

    async def close(self, sid: int) -> None:
        conn = self._conns.pop(sid, None)
        if conn:
            await conn["queue"].put(None)
            with suppress(Exception, asyncio.CancelledError):
                await asyncio.wait_for(conn["task"], 5)
            if not conn["task"].done():
                conn["task"].cancel()

    async def close_all(self) -> None:
        for sid in list(self._conns):
            await self.close(sid)

    # -- discovery and calls -----------------------------------------------------------------
    async def refresh(self, sid: int) -> list[dict]:
        """Connect and (re)load the server's tools. New tools start as 'ask'; the user's choices are kept."""
        async def list_all(client):
            tools, cursor = [], None
            while True:
                page = await client.list_tools(cursor=cursor)
                tools.extend(page.tools)
                cursor = page.next_cursor
                if not cursor or len(tools) >= MAX_TOOLS:
                    return tools[:MAX_TOOLS]
        await self.close(sid)  # start the server afresh: its code or config may have changed since the last connect
        try:
            tools = await self._run(sid, list_all, CONNECT_TIMEOUT + 30)
        except Exception as e:
            self.db.update("mcp_servers", sid, error=str(e)[:300])
            raise MCPError(str(e)) from e
        names = set()
        for t in tools:
            if not re.match(r"^[A-Za-z0-9_.\-]{1,64}$", t.name or ""):
                continue
            names.add(t.name)
            hint = int(bool(t.annotations and t.annotations.read_only_hint))
            schema = json.dumps(t.input_schema or {"type": "object"}, ensure_ascii=False)  # whole: it is parsed later
            self.db.execute(
                "INSERT INTO mcp_tools (server_id, name, description, schema, hint_read, mode) VALUES (?,?,?,?,?, 'ask') "
                "ON CONFLICT(server_id, name) DO UPDATE SET description=excluded.description, schema=excluded.schema, "
                "hint_read=excluded.hint_read", (sid, t.name, (t.description or "")[:1000], schema, hint))
        for r in self.tools(sid):
            if r["name"] not in names:
                self.db.execute("DELETE FROM mcp_tools WHERE id=?", (r["id"],))
        self.db.update("mcp_servers", sid, error="", refreshed=self.db.clock.now())
        return self.tools(sid)

    async def call(self, server: str, tool: str, arguments: dict) -> tuple[str, bool]:
        """(text, is_error): the result as text for the model (render_result), clipped to MAX_RESULT."""
        s = self.server(server)
        if not s:
            raise MCPError(f"no server named {server}")
        started, outcome = time.monotonic(), "failed"
        try:
            result = await self._run(s["id"], lambda client: client.call_tool(tool, arguments or {}))
            outcome = "error" if result.is_error else "ok"
        except MCPUnknown:
            outcome = "unknown"
            raise
        finally:
            self._record(s["id"], tool, (time.monotonic() - started) * 1000, outcome)
        text = render_result(result)
        text = clip_json(text, MAX_RESULT, "Ask the tool for the next page or fewer fields.")
        return text, bool(result.is_error)

    # -- statistics ------------------------------------------------------------------------
    def _record(self, sid: int, tool: str, ms: float, outcome: str) -> None:
        now = self.db.clock.now()
        self.db.insert("mcp_calls", server_id=sid, tool=tool, ms=int(ms), outcome=outcome, created=now)
        self.db.execute("DELETE FROM mcp_calls WHERE created < ?", (now - STATS_DAYS * 86400,))

    def stats(self, sid: int | None = None, days: float = 30) -> list[dict]:
        """Per tool: calls, outcomes (ok / error = the system said no / unknown = no answer / failed = not sent),
        success rate and latency percentiles (nearest rank) over the last `days`."""
        rows = self.db.all("SELECT c.*, s.name server FROM mcp_calls c JOIN mcp_servers s ON s.id=c.server_id "
                           "WHERE c.created >= ?" + (" AND c.server_id=?" if sid else ""),
                           (self.db.clock.now() - days * 86400, *((sid,) if sid else ())))
        by: dict[tuple, list[dict]] = {}
        for r in rows:
            by.setdefault((r["server"], r["tool"]), []).append(r)
        out = []
        for (server, tool), rs in sorted(by.items()):
            ms = sorted(r["ms"] for r in rs)
            n = {k: sum(r["outcome"] == k for r in rs) for k in ("ok", "error", "unknown", "failed")}
            out.append({"server": server, "tool": tool, "calls": len(rs), **n,
                        "success_rate": round(n["ok"] / len(rs), 3), "p50_ms": _percentile(ms, 0.5),
                        "p95_ms": _percentile(ms, 0.95), "max_ms": ms[-1]})
        return out
