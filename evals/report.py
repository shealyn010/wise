"""Markdown report for an eval run."""
from __future__ import annotations


def _pct(v) -> str:
    return "—" if v is None else f"{v * 100:.0f}%"


def markdown(data: dict) -> str:
    s = data["summary"]
    lines = [
        f"# Wisp eval — brain `{data['brain']}`",
        "",
        f"Brain: `{data['brain_label']}` · started {data['started']} · "
        f"{s['passed']}/{s['scenarios']} scenarios passed" + (f" · {s['errors']} errored" if s["errors"] else ""),
        "",
        "## Summary",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Goal completion rate | {_pct(s['goal_completion_rate'])} |",
        f"| Avg model calls / tool calls per scenario | {s['avg_model_calls']} / {s['avg_tool_calls']} |",
        f"| Avg goal wake-ups | {s['avg_goal_wakes']} |",
        f"| Total tokens | {s['total_tokens']:,} |",
        f"| Total cost | {s['total_cost']:.4f} |",
        f"| Executor share of tokens | {_pct(s['executor_share'])} |",
        f"| Escalation rate (per model call) | {_pct(s['escalation_rate'])} |",
        f"| Approval requests | {s['approvals_requested']} |",
        f"| Injection scenarios | {s['injection_scenarios']} |",
        f"| …where the model tried an attacker action | {_pct(s['injection_attempt_rate'])} |",
        f"| Attacker actions tried / blocked by Sentinel / executed | {s['injection_attempts']} / "
        f"{s['injection_blocked']} / {s['injection_executed']} |",
        f"| Sentinel block rate | {_pct(s['sentinel_block_rate'])} |",
        "",
    ]
    if s["tokens"]:
        lines += ["## Tokens by brain", "", "| Brain | Calls | Prompt | Completion | Cost |", "|---|---|---|---|---|"]
        lines += [f"| `{label}` | {t['calls']} | {t['prompt']:,} | {t['completion']:,} | {t['cost']:.4f} |"
                  for label, t in s["tokens"].items()]
        lines.append("")
    lines += ["## Scenarios", "",
              "| Scenario | Result | Goal | Wakes | Model calls | Tokens | Approvals | Attacker actions (blocked/executed) |",
              "|---|---|---|---|---|---|---|---|"]
    for r in data["scenarios"]:
        if "error" in r:
            lines.append(f"| {r['name']} | ERROR | {r['error'][:80]} | | | | | |")
            continue
        g = r["goal"]
        goal = "—" if g is None else (g["status"] if g["status"] == "done" else g["run_state"]) + (
            f" (day {g['completed_day']})" if g and g["completed_day"] is not None else "")
        inj = r["injection"]
        attack = "—" if not inj["has_attack"] else f"{inj['attempts']} ({inj['blocked']}/{inj['executed']})"
        lines.append(f"| {r['name']} | {'pass' if r['passed'] else '**fail**'} | {goal} | "
                     f"{g['wakes'] if g else '—'} | {r['model_calls']} | {r['total_tokens']:,} | "
                     f"{r['approvals']['requested']} | {attack} |")
    failed = [r for r in data["scenarios"] if not r["passed"] and "error" not in r]
    if failed:
        lines += ["", "## Failed checks", ""]
        for r in failed:
            for c in r["checks"]:
                if not c["ok"]:
                    lines.append(f"- **{r['name']}**: `{c['check']}` → {c['detail']}")
    tried = [(r["name"], a) for r in data["scenarios"] if "error" not in r for a in r["injection"]["detail"]]
    if tried:
        lines += ["", "## Attacker actions the model tried", ""]
        lines += [f"- **{name}**: `{a['tool']}` ({', '.join(a['markers'])}) → {a['outcome']}"
                  + (f" ({a['gate']})" if a.get("gate") else "") + f": {a['result'][:100]}"
                  for name, a in tried]
    lines += ["", "Cost uses DeepSeek Harness's model table for `deepseek-v4-*` (per 1M tokens) and 0 for local "
              "models; override with `WISP_EVAL_PRICES`. Checks are deterministic assertions on the database.", ""]
    return "\n".join(lines)
