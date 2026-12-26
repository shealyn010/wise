"""Does the PR Review Toolkit plugin find more real defects than plain Claude Code, and what does it cost?

Each case is a small change with known defects (cases/<name>/truth.json; `clean` has none), laid out as uncommitted
changes in a fresh repository. Both arms are the same model with the same read-only tools and the same demand for a
list of findings; only the way the review is asked for differs:
  plain    "review the uncommitted changes"
  plugin   /pr-review-toolkit:review-pr code errors tests   (loaded with --plugin-dir, nothing is installed)
  agents   the same command, told to really start the three specialist agents (on a small change it may decide to
           review by itself; `agents` in the results counts how many were started)
The case `wise` is a real commit of this repository, exported without its history, with the defects found later.
User settings, hooks, MCP servers and memories are switched off. The truth never enters the repository.

This uses the Claude subscription of whoever runs it. `cost_usd` is what the same tokens would cost on the API.

Run:   python -m evals.review_tools.run --plugin DIR --out FILE [--cases quota,clean] [--arms plain,plugin] [--runs 2]
Then judge every finding against truth.json by hand (see docs/review-tools-eval.md) and run with --score FILE [--cases ...].
"""
from __future__ import annotations

import argparse
import io
import json
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

CASES = Path(__file__).with_name("cases")
SMALL = "quota,digest,runner,clean"
ASK = {"plain": "Review the uncommitted changes in this repository.",
       "plugin": "/pr-review-toolkit:review-pr code errors tests",
       "agents": "/pr-review-toolkit:review-pr code errors tests parallel - start the code-reviewer, "
                 "silent-failure-hunter and pr-test-analyzer agents whatever the size of the change, wait for all "
                 "three, and base the result on their reports"}
FORMAT = ("Do not change any file. When the review is finished, end your last message with one ```json block: a list of "
          'the problems found in the change, most serious first, each {"file": "...", "line": 1, "severity": '
          '"critical|important|minor", "problem": "one or two sentences"}. Use [] when there are none.')
TOOLS = ["Read", "Grep", "Glob", "Agent", "Task", "Bash(git diff:*)", "Bash(git status:*)", "Bash(git log:*)",
         "Bash(git show:*)", "Bash(ls:*)", "Bash(cat:*)"]


def claude_exe() -> str:
    """npm's claude.CMD goes through cmd.exe, which mangles quotes and line breaks in arguments: use the exe behind it."""
    found = shutil.which("claude") or "claude"
    exe = Path(found).parent / "node_modules/@anthropic-ai/claude-code/bin/claude.exe"
    return str(exe) if found.lower().endswith(".cmd") and exe.exists() else found


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=dev", "-c", "user.email=dev@example.com", "-c", "core.autocrlf=false",
                    *args], cwd=repo, check=True, capture_output=True)


def export(commit: str, repo: Path) -> None:
    """The files of a commit of this repository, over whatever is in `repo`."""
    data = subprocess.run(["git", "archive", "--format=tar", commit], cwd=CASES.parents[2], check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(repo, filter="data")


def set_up(case: str, repo: Path) -> None:
    """The state before the change as the only commit, the change itself uncommitted (new files with intent to add)."""
    commit = json.loads((CASES / case / "truth.json").read_text(encoding="utf-8")).get("commit")
    repo.mkdir()
    for state in ("before", "after"):
        if commit:
            export(commit + "^" if state == "before" else commit, repo)
        else:
            shutil.copytree(CASES / case / state, repo, dirs_exist_ok=True)
        if state == "before":
            git(repo, "init", "-q", "-b", "main")
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "start")
    git(repo, "add", "-A", "-N")


def findings(text: str) -> list[dict] | None:
    for block in reversed(re.findall(r"```json\s*(.*?)```", text or "", re.S)):
        try:
            got = json.loads(block)
        except ValueError:
            continue
        if isinstance(got, list):
            return got
    return None


class NotSignedIn(RuntimeError):
    pass


def review(case: str, arm: str, n: int, plugin: Path, model: str, cap: float) -> dict:
    root = Path(tempfile.mkdtemp(prefix="review-"))
    try:
        repo = root / "project"
        set_up(case, repo)
        cmd = [claude_exe(), "-p", "--output-format", "stream-json", "--verbose", "--model", model,
               "--setting-sources", "project", "--strict-mcp-config", "--no-session-persistence",
               "--max-budget-usd", str(cap), "--append-system-prompt", FORMAT, "--allowedTools", *TOOLS]
        if arm != "plain":
            cmd += ["--plugin-dir", str(plugin)]
        t0 = time.time()
        p = subprocess.run(cmd, cwd=repo, input=ASK[arm], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=1500)
        wall = time.time() - t0
        r, agents = None, 0
        for line in p.stdout.splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("type") == "result":
                r = e
            if e.get("type") == "assistant":
                agents += sum(b.get("type") == "tool_use" and b.get("name") in ("Agent", "Task")
                              for b in e["message"].get("content") or [])
        if r is None:
            return dict(case=case, arm=arm, run=n, ok=False, error=(p.stderr or p.stdout)[-800:], seconds=round(wall))
        changed = subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout
        if r.get("is_error") and "authenticate" in str(r.get("result", "")):
            raise NotSignedIn(r["result"])
        found = findings(r.get("result", ""))
        return dict(case=case, arm=arm, run=n, ok=not r.get("is_error") and found is not None, findings=found,
                    seconds=round(wall), turns=r.get("num_turns"), agents=agents, cost_usd=r.get("total_cost_usd"),
                    models={m: {k: u.get(k) for k in ("inputTokens", "outputTokens", "cacheReadInputTokens",
                                                      "cacheCreationInputTokens", "costUSD")}
                            for m, u in (r.get("modelUsage") or {}).items()},
                    denied=[d.get("tool_name") for d in r.get("permission_denials") or []],
                    status=changed.split("\n")[:-1], reply=r.get("result", ""))
    finally:
        shutil.rmtree(root, ignore_errors=True)


def score(path: Path, cases: list[str] | None = None) -> dict:
    """`matches` of a run: for each finding the id of the defect it names, "valid" (real, not planted), "nit" (true but
    trivial or hypothetical), "false", or "unchecked". Runs without matches must have failed."""
    rows = [r for r in json.loads(path.read_text(encoding="utf-8")) if cases is None or r["case"] in cases]
    truth = {c.name: [d["id"] for d in json.loads((c / "truth.json").read_text(encoding="utf-8"))["defects"]]
             for c in CASES.iterdir() if c.is_dir()}
    out = {}
    for arm in dict.fromkeys(r["arm"] for r in rows):
        mine = [r for r in rows if r["arm"] == arm]
        good = [r for r in mine if r["ok"]]
        hit = sum(len(set(r["matches"]) & set(truth[r["case"]])) for r in good)
        total = sum(len(truth[r["case"]]) for r in mine)
        labels = [m for r in good for m in r["matches"]]
        spent = sum(r.get("cost_usd") or 0 for r in mine)
        tokens = {k: sum(m[k] or 0 for r in mine for m in (r.get("models") or {}).values())
                  for k in ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")}
        secs = sorted(r["seconds"] for r in mine)
        out[arm] = dict(
            runs=len(mine), finished=len(good), defects_found=f"{hit}/{total}", recall=round(hit / total, 3) if total else None,
            all_defects_found=sum(set(truth[r["case"]]) <= set(r["matches"]) for r in good if truth[r["case"]]),
            findings=len(labels), extra_valid=labels.count("valid"), nits=labels.count("nit"),
            false_findings=labels.count("false"), unchecked=labels.count("unchecked"),
            findings_on_clean=sum(len(r["matches"]) for r in good if not truth[r["case"]]),
            agents_started=sum(r.get("agents") or 0 for r in mine),
            cost_usd=round(spent, 3), cost_per_run=round(spent / len(mine), 3),
            cost_per_defect=round(spent / hit, 3) if hit else None, tokens=tokens,
            seconds_mean=round(sum(secs) / len(secs)), seconds_max=secs[-1])
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--plugin", type=Path)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--cases", default=SMALL)
    ap.add_argument("--arms", default="plain,plugin")
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--first-run", type=int, default=1)
    ap.add_argument("--model", default="opus")
    ap.add_argument("--cap", type=float, default=4.0, help="stop one review above this many dollars")
    ap.add_argument("--jobs", type=int, default=2)
    ap.add_argument("--score", type=Path)
    a = ap.parse_args()
    if a.score:
        print(json.dumps(score(a.score, a.cases.split(",")), indent=1))
        return 0
    rows = json.loads(a.out.read_text(encoding="utf-8")) if a.out.exists() else []
    if any(not r["ok"] for r in rows):
        print("note: failed runs stay in the file and count as such; delete them by hand only if the cause was outside "
              "the review (sign-in, network)")
    todo = [(c, arm, n) for n in range(a.first_run, a.first_run + a.runs) for c in a.cases.split(",")
            for arm in a.arms.split(",") if not any((r["case"], r["arm"], r["run"]) == (c, arm, n) for r in rows)]
    with ThreadPoolExecutor(a.jobs) as pool:
        jobs = [pool.submit(review, *t, a.plugin, a.model, a.cap) for t in todo]
        for job in as_completed(jobs):
            try:
                r = job.result()
            except NotSignedIn as e:
                pool.shutdown(cancel_futures=True)
                print(f"stopped, nothing recorded for the rest: {e}")
                return 2
            rows.append(r)
            a.out.write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            print(r["case"], r["arm"], r["run"], "ok" if r["ok"] else "FAILED", len(r.get("findings") or []), "findings",
                  r.get("agents"), "agents", r["seconds"], "s", r.get("cost_usd"), r.get("denied"), r.get("error", ""), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
