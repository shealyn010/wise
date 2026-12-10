"""Reading job sites through the user's own Edge, where they are already logged in.

History (2026-12-09, all on this machine):
- Playwright's headless Chrome is sent to verification pages by Boss (geetest) and Zhaopin (EdgeOne) even
  with a fresh profile and no request interception; its user agent says HeadlessChrome. Disguising it would be
  anti-detection, which Wise doesn't do.
- A separate "Wise's own Edge" (plain Edge + --load-extension) read both sites fine at first, but: a new profile
  signs into the Windows account and opens a sync dialog that locks the window; after the sign-in synced, Edge
  disabled the command-line extension (disable reason 1<<24); and the user found that logging in to the same
  Boss / Zhaopin account in a second browser logs the first one out.
So Wise reads through the extension installed once in the user's own Edge. Pairing needs no typing: Wise keeps
a fresh one-time code in extension/wisp.json (Edge serves an unpacked extension's files straight from this
folder), and the extension pairs itself from it. Only something that can already write files on this machine
can put a code there. Site permissions stay per site, granted by the user in their browser.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from pathlib import Path

SOURCE = Path(__file__).resolve().parent.parent / "extension"
CODE_REFRESH = 240  # pairing codes live 300 s; write a new one before the old expires
START_EVERY = 120   # open the user's Edge at most this often when the paired extension is offline


def edge_path() -> str | None:
    for base in (os.environ.get("PROGRAMFILES(X86)", ""), os.environ.get("PROGRAMFILES", ""),
                 os.environ.get("LOCALAPPDATA", "")):
        if base and Path(base, "Microsoft", "Edge", "Application", "msedge.exe").is_file():
            return str(Path(base, "Microsoft", "Edge", "Application", "msedge.exe"))
    return shutil.which("msedge")


def revision(folder: Path) -> str:
    """A hash of the extension's code. The extension reloads itself when it changes, so an update to this folder
    reaches the user's Edge without them clicking Reload on edge://extensions."""
    import hashlib
    h = hashlib.sha256()
    for name in sorted(p.name for p in Path(folder).iterdir() if p.suffix in (".mjs", ".js", ".html", ".json")
                       and p.name != "wisp.json"):
        h.update(name.encode() + b"\0" + (Path(folder) / name).read_bytes())
    return h.hexdigest()[:16]


def write_pairing(folder: Path, base: str, code: str):
    (Path(folder) / "wisp.json").write_text(json.dumps({"base": base, "code": code, "dedicated": False,
                                                        "rev": revision(folder)}), encoding="utf-8")


async def _start_user_edge(exe: str):
    """Start the user's own Edge (their profile) without a window, as Edge's own startup boost does; the extension
    reads in a minimised window of its own. If Edge is already running this does nothing."""
    return await asyncio.create_subprocess_exec(exe, "--no-startup-window", stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)


START = _start_user_edge  # tests swap this


class UserEdge:
    def __init__(self, bridge, folder: Path = SOURCE):
        self.bridge, self.folder = bridge, Path(folder)
        self.code_at = 0.0
        self.started = 0.0

    def base(self) -> str | None:
        return os.environ.get("WISP_BASE")  # set by the server at start-up; absent in tests and tools

    def refresh(self) -> bool:
        """Keep wisp.json current: a valid one-time code while no extension is online, and the code revision
        (written at every Wise start, so an updated extension reloads itself). True if the file was written."""
        base = self.base()
        if not base or not self.folder.is_dir():
            return False
        stale = not self.code_at or time.monotonic() - self.code_at >= CODE_REFRESH \
            or not (self.folder / "wisp.json").exists()
        if self.code_at and (self.bridge.status()["online"] or not stale):
            return False
        write_pairing(self.folder, base, self.bridge.make_code()["code"])
        self.code_at = time.monotonic()
        return True

    async def keep_fresh(self):
        while True:
            try:
                self.refresh()
            except OSError:
                pass
            await asyncio.sleep(30)

    async def ensure(self, site: dict | None = None, wait: float = 20) -> bool:
        """True once the extension is online (and has this site, if given). Opens the user's Edge if the paired
        extension is offline (Edge closed), at most every START_EVERY seconds."""
        ready = (lambda: self.bridge.available(site)) if site else (lambda: self.bridge.status()["online"])
        if ready():
            return True
        if not self.base():
            return False
        self.refresh()
        status = self.bridge.status()
        if site and status["online"]:
            return False  # online but this site isn't granted: waiting won't change that
        exe = edge_path()
        if status["paired"] and exe and (not self.started or time.monotonic() - self.started > START_EVERY):
            self.started = time.monotonic()
            await START(exe)
        end = time.monotonic() + wait
        while time.monotonic() < end:
            if ready():
                return True
            await asyncio.sleep(0.5)
        return ready()
