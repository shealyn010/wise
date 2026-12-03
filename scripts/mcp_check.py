"""Check an MCP server the way Wise will start it, before adding it in the Connections page.

  python scripts/mcp_check.py -- python D:/work/tracker-mcp/server.py
  python scripts/mcp_check.py --env SYSTEM_URL=http://localhost:8080 -- python server.py
  python scripts/mcp_check.py --call tasks_list '{"status": "open"}' -- ssh -o BatchMode=yes user@vm /path/python /path/server.py

Lists the tools (name, read-only hint, first line of the description) and, with --call, runs one tool and prints
the result. Windows system folders are passed the same way Wise passes them, so ssh.exe behaves the same.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time

from mcp import Client, StdioServerParameters

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from wisp.mcp_hub import SYSTEM_ENV  # noqa: E402


async def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # tool descriptions are often Chinese
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--env", action="append", default=[], metavar="KEY=VALUE")
    p.add_argument("--call", nargs=2, metavar=("TOOL", "JSON_ARGS"))
    p.add_argument("command", nargs=argparse.REMAINDER)
    a = p.parse_args()
    cmd = a.command[1:] if a.command[:1] == ["--"] else a.command
    if not cmd:
        p.error("give the server command after --")
    env = {k: os.environ[k] for k in SYSTEM_ENV if os.environ.get(k)}
    env.update(kv.split("=", 1) for kv in a.env)
    params = StdioServerParameters(command=cmd[0], args=cmd[1:], env=env)
    t0 = time.monotonic()
    async with Client(params, read_timeout_seconds=120) as c:
        tools = (await c.list_tools()).tools
        print(f"connected in {time.monotonic() - t0:.1f}s, {len(tools)} tools")
        for t in tools:
            ro = "read-only hint" if t.annotations and t.annotations.read_only_hint else "changes data?"
            print(f"  {t.name:<28} [{ro}]  {(t.description or '').strip().splitlines()[0][:90] if t.description else ''}")
        if a.call:
            t1 = time.monotonic()
            r = await c.call_tool(a.call[0], json.loads(a.call[1]))
            text = "\n".join(getattr(b, "text", f"[{b.type}]") for b in r.content or [])
            print(f"\n{a.call[0]} -> {'ERROR' if r.is_error else 'ok'} in {time.monotonic() - t1:.1f}s\n{text[:4000]}")
            return 1 if r.is_error else 0
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
