"""Hand a bounded coding job to DeepSeek Harness (`dsh headless`) and get a machine-readable result back.

This is the delegation channel that replaced the local-coder MCP: Claude Code (or you) passes a task,
dsh does it inside this repo, and the caller reviews the diff before anything is committed.

    .venv\\Scripts\\python scripts\\dsh_delegate.py --write --allow web/style.css "Tidy the goal card styles..."
    Get-Content task.md | .venv\\Scripts\\python scripts\\dsh_delegate.py --write --allow evals/scenarios -
    .venv\\Scripts\\python scripts\\dsh_delegate.py "Read wisp/feed.py and summarise how cards are scored"

Prints one JSON object on stdout:
    {"ok", "final_text", "error", "error_code", "changed_files", "violations", "session_id", "log",
     "usage", "seconds"}
Exit codes: 0 ok, 1 dsh reported an error, 2 setup problem (dsh missing, no credentials),
            3 the job changed files outside --allow (left in place for the caller to inspect).

Credentials: dsh's headless profile needs DEEPSEEK_API_KEY (environment, or dsh's web "Models" page).
The desktop app's account login does not reach headless runs. This script never reads or stores the key.

Rules: by delegation-map, the security core (sentinel.py, agent.py, scheduler.py, app.py) is never
delegated; the script refuses --allow on those files and flags any change to them as a violation.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LOG_DIR = REPO / ".dsh-jobs"
PROTECTED = ("wisp/sentinel.py", "wisp/agent.py", "wisp/scheduler.py", "wisp/app.py", "wisp/guard.py")
DEFAULT_DSH = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "DeepSeek Harness" / "resources" / \
    "runtime" / "cli" / "bin" / "dsh.cmd"

PREAMBLE = """You are doing one delegated job in the Wisp repository ({repo}).
Rules:
- {scope}
- Never edit {protected}; never run git commit, git reset, git checkout or anything that rewrites history.
- Do not install packages or touch .venv. Run tests with: .venv\\Scripts\\python -m pytest -q
- When done, reply with a short summary of what you changed and anything you were unsure about.

Job:
"""


def find_dsh() -> str | None:
    for cand in (os.environ.get("DSH_CMD"), str(DEFAULT_DSH) if DEFAULT_DSH.is_file() else None,
                 shutil.which("dsh")):
        if cand:
            return cand
    return None


def git_changed() -> dict[str, str]:
    """Dirty/untracked paths -> content fingerprint, so edits to already-dirty files are noticed too."""
    out = subprocess.run(["git", "status", "--porcelain", "-uall"], cwd=REPO, capture_output=True, text=True,
                         encoding="utf-8", errors="replace").stdout
    paths = {line[3:].strip().strip('"').split(" -> ")[-1] for line in out.splitlines() if line.strip()}
    snap = {}
    for p in paths:
        f = REPO / p
        snap[p] = hashlib.sha256(f.read_bytes()).hexdigest() if f.is_file() else "<missing>"
    return snap


def allowed(path: str, allow: list[str]) -> bool:
    p = path.replace("\\", "/")
    return any(p == a or p.startswith(a.rstrip("/") + "/") for a in allow)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("task", help="the job text, or - to read it from stdin")
    ap.add_argument("--write", action="store_true", help="allow edits in the repo (workspace-write)")
    ap.add_argument("--allow", action="append", default=[],
                    help="file or directory (repo-relative) the job may change; repeatable")
    ap.add_argument("--timeout", type=float, default=1800)
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")  # the Windows console default (cp936) mangles dsh's messages

    def done(code: int, **result) -> int:
        print(json.dumps({"ok": code == 0, **result}, ensure_ascii=False, indent=2))
        return code

    task = sys.stdin.read() if args.task == "-" else args.task
    if not task.strip():
        return done(2, error="empty task")
    allow = [a.replace("\\", "/").strip("/") for a in args.allow]
    if bad := [a for a in allow if any(allowed(p, [a]) for p in PROTECTED)]:
        return done(2, error=f"refusing to delegate security-core files: {bad}")
    if args.write and not allow:
        return done(2, error="--write needs at least one --allow path")
    dsh = find_dsh()
    if not dsh:
        return done(2, error="dsh not found; install DeepSeek Harness or set DSH_CMD")

    scope = (f"You may only create or edit these paths: {', '.join(allow)}." if args.write
             else "This is a read-only job: do not modify any file.")
    prompt = PREAMBLE.format(repo=REPO, scope=scope, protected=", ".join(PROTECTED)) + task
    before = git_changed()
    LOG_DIR.mkdir(exist_ok=True)
    log = LOG_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
    cmd = [dsh, "--profile", "headless", "--json", "--approval-policy", "never",
           "--permission-mode", "workspace-write" if args.write else "read-only", "-"]
    t0 = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=REPO, input=prompt, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=args.timeout)
    except subprocess.TimeoutExpired:
        return done(1, error=f"timed out after {args.timeout:.0f}s", log=str(log))
    log.write_text(proc.stdout + ("\n# stderr\n" + proc.stderr if proc.stderr else ""), encoding="utf-8")

    final, session, usage = {}, None, {}
    for line in proc.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        session = ev.get("sessionId", session)
        if isinstance(ev.get("usage"), dict):
            for k, v in ev["usage"].items():
                if isinstance(v, (int, float)):
                    usage[k] = usage.get(k, 0) + v
        if ev.get("type") == "final":
            final = ev
    after = git_changed()
    changed = sorted(p for p in set(after) | set(before) if after.get(p) != before.get(p))
    violations = [p for p in changed if not (args.write and allowed(p, allow)) or p in PROTECTED]
    reason = final.get("reason") or {}
    err = (reason.get("error") or {}) if reason.get("kind") == "error" else {}
    result = dict(final_text=final.get("text", ""), error=err.get("message") or (None if final else
                  (proc.stderr.strip()[-800:] or f"dsh exited {proc.returncode} without a final event")),
                  error_code=err.get("code"), changed_files=changed, violations=violations, session_id=session,
                  log=str(log), usage=usage, seconds=round(time.monotonic() - t0, 1))
    if err.get("code") in ("MISSING_CREDENTIAL", "ACCOUNT_SIGN_IN_REQUIRED"):
        result["error"] += " | Fix: set DEEPSEEK_API_KEY (or add the key on dsh's web Models page) and retry."
        return done(2, **result)
    if violations:
        return done(3, **result)
    return done(0 if final and not err else 1, **result)


if __name__ == "__main__":
    sys.exit(main())
