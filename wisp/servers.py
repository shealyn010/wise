"""Watching the user's own servers: deterministic checks first, the model only when something changed.

Why it is built this way (2026-12-09): asking a model every five minutes "is my server up?" is slow and costly, and
its answer is no better than code's. So the checks are plain code, run by the scheduler on each server's interval
without a model:

- HTTP: status, latency, and for https the days left on the certificate.
- SSH (optional): one fixed, read-only script (load, CPUs, memory, root disk, `systemctl is-active` for the units the
  user listed). The agent can't send its own commands; only the user adds servers (API / Connections page).

Each check gives a state: up, degraded (disk or memory >= 90%, load >= 2 per CPU, certificate under 14 days,
latency over 3 s) or down (no answer, HTTP >= 400, a listed unit not active). Going down needs two failed checks in a
row (the second one a minute later), so one dropped packet doesn't page anyone; coming back counts at once. A real
change is a `server.changed` domain event: goals subscribed to it wake early (goal_subscribe with a server) and look
deeper with the tools below; when no goal watches that server, the user gets a plain hand-off instead.

The one action, `server_restart`, restarts a unit the user listed, through `sudo -n systemctl restart`, and always
needs the user's OK. When ssh gives no answer, the result is reported as unknown, never retried blindly.
"""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import ssl
import time
from urllib.parse import urlparse

import httpx

from . import handoff

UNIT = re.compile(r"^[A-Za-z0-9@._:-]{1,80}$")
SSH_TARGET = re.compile(r"^[A-Za-z0-9._-]{1,64}@[A-Za-z0-9.:_-]{1,255}$|^[A-Za-z0-9.:_-]{1,255}$")
NAME = re.compile(r"^[\w.-]{1,40}$")
CONFIRM_AFTER = 60  # seconds: the second look before calling a server down
HTTP_TIMEOUT, SSH_TIMEOUT = 10.0, 20.0
WARN_DISK, WARN_MEM, WARN_LOAD, WARN_CERT_DAYS, WARN_LATENCY_MS = 90, 90, 2.0, 14, 3000
HISTORY_KEEP_DAYS = 30
RANK = {"up": 0, "unknown": 1, "degraded": 2, "down": 3, "alert": 4}
# Process names of common Linux coin miners and the malware that drops them.
MINERS = {"xmrig", "kdevtmpfsi", "kinsing", "xmr-stak", "minerd", "cpuminer", "nanominer", "lolminer", "t-rex",
          "sysupdate", "networkservice", "kthreaddi", "dbused", "solr.sh"}

# Signs of an intrusion, read with fixed read-only commands (a few through `sudo -n`, read-only: hashes, listings,
# sshd's effective config). Each line is "sec <kind> <value...>". `{since}` is the last check, as a Unix time.
SECURITY_SCRIPT = r"""
echo "sec self ${SSH_CLIENT%% *}"
ss -tlnH 2>/dev/null | awk '{print "sec port",$4}' | sort -u
awk -F: '$3==0{print "sec uid0",$1}' /etc/passwd
awk -F: '$7!~/(nologin|false|sync|halt|shutdown)$/{print "sec user",$1}' /etc/passwd
for f in /home/*/.ssh/authorized_keys; do [ -f "$f" ] && echo "sec keys $f $(sha256sum < "$f" | cut -c1-16)"; done
sudo -n sha256sum /root/.ssh/authorized_keys 2>/dev/null | awk '{print "sec keys /root/.ssh/authorized_keys",substr($1,1,16)}'
cat /etc/crontab /etc/cron.d/* 2>/dev/null | sha256sum | awk '{print "sec cron system",substr($1,1,16)}'
sudo -n sh -c 'cat /var/spool/cron/crontabs/* 2>/dev/null' 2>/dev/null | sha256sum | awk '{print "sec cron users",substr($1,1,16)}'
journalctl --since @{since} --no-pager -o cat -t sshd -t sshd-session 2>/dev/null | awk '/^Accepted /{print "sec login",$2,$4,$6,$NF} /Failed password|Invalid user/{f++} END{print "sec failed",f+0}'
sudo -n sh -c 'ls -l /proc/[0-9]*/exe 2>/dev/null' 2>/dev/null | grep -E ' -> (/tmp/|/dev/shm/|/var/tmp/)' | awk '{print "sec tmpexe",$NF}' | sort -u | head -5
ps -eo pcpu=,user=,comm= --sort=-pcpu 2>/dev/null | head -3 | awk '{print "sec topcpu",$1,$2,$3}'
sudo -n docker ps --format '{{.Names}}|{{.Image}}' 2>/dev/null | awk '{print "sec container",$0}'
sudo -n sshd -T 2>/dev/null | awk '$1=="passwordauthentication"||$1=="permitrootlogin"{print "sec sshd",$1,$2}'
"""


def ssh_binary() -> str:
    return shutil.which("ssh") or r"C:\Windows\System32\OpenSSH\ssh.exe"


def stats_script(units: list[str], security_since: float | None = None) -> str:
    units = [u for u in units if UNIT.match(u)]
    loop = (f"for u in {' '.join(units)}; do echo \"unit $u $(systemctl is-active $u 2>/dev/null || true)\"; done"
            if units else "true")
    script = ("echo \"load $(cut -d' ' -f1 /proc/loadavg)\"; echo \"cpus $(nproc)\"; "
              "awk '/^MemTotal:/{t=$2}/^MemAvailable:/{a=$2}END{print \"mem\",t,a}' /proc/meminfo; "
              "df -P / | awk 'NR==2{print \"disk\",$5}'; " + loop)
    if security_since is not None:
        script += "\n" + SECURITY_SCRIPT.replace("{since}", str(int(security_since)))
    return script


def parse_security(text: str) -> dict:
    """The "sec ..." lines as a snapshot: sets and maps that can be compared with a baseline."""
    s: dict = {"ports": [], "uid0": [], "users": [], "keys": {}, "cron": {}, "logins": [], "failed": 0,
               "tmpexe": [], "topcpu": [], "containers": [], "sshd": {}, "self": ""}
    for line in text.splitlines():
        p = line.split()
        if len(p) < 3 or p[0] != "sec":
            continue
        kind, rest = p[1], p[2:]
        if kind == "self":
            s["self"] = rest[0]
        elif kind in ("port", "uid0", "user", "tmpexe", "container"):
            s[{"port": "ports", "user": "users", "container": "containers"}.get(kind, kind)].append(" ".join(rest))
        elif kind == "keys" and len(rest) == 2:
            s["keys"][rest[0]] = rest[1]
        elif kind == "cron" and len(rest) == 2:
            s["cron"][rest[0]] = rest[1]
        elif kind == "login" and len(rest) == 4:  # method, user, ip, key fingerprint (or "ssh2" for a password)
            s["logins"].append({"method": rest[0], "user": rest[1], "ip": rest[2], "key": rest[3]})
        elif kind == "failed":
            s["failed"] = int(rest[0]) if rest[0].isdigit() else 0
        elif kind == "topcpu" and len(rest) == 3:
            s["topcpu"].append({"cpu": float(rest[0]) if rest[0].replace(".", "", 1).isdigit() else 0.0,
                                "user": rest[1], "comm": rest[2]})
        elif kind == "sshd" and len(rest) == 2:
            s["sshd"][rest[0]] = rest[1]
    return s


def baseline_of(snap: dict, old: dict | None = None) -> dict:
    """What counts as normal: the current snapshot (plus, when accepting, everything accepted before)."""
    old = old or {}
    ips = set(old.get("login_ips", [])) | {x["ip"] for x in snap["logins"]} | ({snap["self"]} if snap["self"] else set())
    keys = set(old.get("login_keys", [])) | {x["key"] for x in snap["logins"] if x["key"].startswith("SHA256:")}
    return {"ports": sorted(set(snap["ports"])), "uid0": sorted(snap["uid0"]), "users": sorted(snap["users"]),
            "keys": snap["keys"], "cron": snap["cron"], "containers": sorted(snap["containers"]),
            "login_ips": sorted(ips), "login_keys": sorted(keys)}


def login_notes(snap: dict, base: dict) -> list[str]:
    known_ips, known_keys = set(base.get("login_ips", [])) | {snap["self"]}, set(base.get("login_keys", []))
    return [f"SSH login as {x['user']} from a new address {x['ip']} (with a key you've used before)"
            for x in snap["logins"] if x["method"] != "password" and x["ip"] not in known_ips
            and x["key"] in known_keys]


def findings(snap: dict, base: dict) -> list[str]:
    """What differs from the baseline in a way that can mean someone got in. Each is a short sentence."""
    out = []
    # Loopback-only ports come and go with local tools (random ports); a backdoor has to listen outside.
    out += [f"new listening port {p}" for p in snap["ports"]
            if p not in base.get("ports", []) and not p.startswith(("127.", "[::1]", "::1"))]
    out += [f"new root-level account {u}" for u in snap["uid0"] if u not in base.get("uid0", [])]
    out += [f"new login-capable account {u}" for u in snap["users"] if u not in base.get("users", [])]
    for path, h in snap["keys"].items():
        if base.get("keys", {}).get(path) != h:
            out.append(f"SSH authorized_keys changed: {path}" if path in base.get("keys", {}) else
                       f"new SSH authorized_keys file: {path}")
    out += [f"{name} crontab changed" for name, h in snap["cron"].items()
            if name in base.get("cron", {}) and base["cron"][name] != h]
    known_keys = set(base.get("login_keys", []))
    for x in snap["logins"]:
        if x["method"] == "password":
            out.append(f"SSH password login as {x['user']} from {x['ip']}")
        elif x["key"].startswith("SHA256:") and x["key"] not in known_keys:
            out.append(f"SSH login as {x['user']} from {x['ip']} with a key never seen before ({x['key'][:20]}…)")
        # a known key from a new address is most often the user on another network: noted, not an alert
    out += [f"a program runs from a temp folder: {e}" for e in snap["tmpexe"]]
    out += [f"likely coin miner running: {p['comm']} ({p['cpu']:.0f}% CPU, user {p['user']})" for p in snap["topcpu"]
            if p["comm"].lower() in MINERS]
    out += [f"new container {c}" for c in snap["containers"] if c not in base.get("containers", [])]
    return list(dict.fromkeys(out))


async def run_ssh(target: str, key: str, command: str, timeout: float = SSH_TIMEOUT) -> tuple[int | None, str]:
    """(exit code, output) of one command over ssh, or (None, why) when there was no answer."""
    args = [ssh_binary(), "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "StrictHostKeyChecking=accept-new"]
    if key:
        args += ["-i", key]
    args += [target, command]
    try:
        proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except OSError as e:
        return None, f"ssh didn't start: {e}"
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return None, f"no answer in {timeout:.0f}s"
    text = out.decode("utf-8", "replace")
    if proc.returncode == 255:  # ssh's own failure: couldn't connect or log in
        return None, (err.decode("utf-8", "replace").strip().splitlines() or ["ssh failed"])[-1][:200]
    return proc.returncode, text


SSH_RUN = run_ssh  # tests and evals replace this


def parse_stats(text: str) -> dict:
    s: dict = {"units": {}}
    for line in text.splitlines():
        parts = line.split()
        try:
            if parts[:1] == ["load"]:
                s["load"] = float(parts[1])
            elif parts[:1] == ["cpus"]:
                s["cpus"] = int(parts[1])
            elif parts[:1] == ["mem"] and len(parts) == 3 and int(parts[1]) > 0:
                s["mem_pct"] = round(100 * (1 - int(parts[2]) / int(parts[1])))
            elif parts[:1] == ["disk"]:
                s["disk_pct"] = int(parts[1].rstrip("%"))
            elif parts[:1] == ["unit"] and len(parts) >= 2:
                s["units"][parts[1]] = parts[2] if len(parts) > 2 else "unknown"
        except (ValueError, IndexError):
            continue
    return s


async def _cert_days(url: str, now: float) -> float | None:
    u = urlparse(url)
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(
            u.hostname, u.port or 443, ssl=ssl.create_default_context(), server_hostname=u.hostname), 8)
    except (OSError, asyncio.TimeoutError, ssl.SSLError):
        return None
    try:
        cert = writer.get_extra_info("peercert") or {}
        return (ssl.cert_time_to_seconds(cert["notAfter"]) - now) / 86400 if cert.get("notAfter") else None
    finally:
        writer.close()


async def probe(server: dict, now: float) -> dict:
    """Look at one server once. Returns the measurements, the state they add up to, and the reasons."""
    r: dict = {"problems": [], "warnings": [], "notes": []}
    if server["url"]:
        t0 = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=True) as client:
                resp = await client.get(server["url"])
            r["http_status"], r["latency_ms"] = resp.status_code, round((time.monotonic() - t0) * 1000)
            if resp.status_code >= 400:
                r["problems"].append(f"HTTP {resp.status_code}")
            elif r["latency_ms"] > WARN_LATENCY_MS:
                r["warnings"].append(f"slow: {r['latency_ms']} ms")
        except (httpx.HTTPError, OSError) as e:
            r["problems"].append(f"no HTTP answer ({type(e).__name__})")
        if server["url"].startswith("https://") and "http_status" in r:
            days = await _cert_days(server["url"], now)
            if days is not None:
                r["cert_days"] = round(days, 1)
                if days < WARN_CERT_DAYS:
                    (r["problems"] if days <= 0 else r["warnings"]).append(f"certificate ends in {days:.0f} days")
    if server["ssh"]:
        units = [u for u in server["services"].split(",") if u.strip()]
        since = (server["last_check"] or now - 3600) if server.get("security") else None
        code, out = await SSH_RUN(server["ssh"], server["ssh_key"], stats_script([u.strip() for u in units], since))
        if code is None:
            r["problems"].append(f"ssh: {out}")
        else:
            st = parse_stats(out)
            r.update({k: st[k] for k in ("load", "cpus", "mem_pct", "disk_pct") if k in st})
            r["units"] = st["units"]
            bad = [f"{u} is {s}" for u, s in st["units"].items() if s != "active"]
            r["problems"] += bad
            if st.get("disk_pct", 0) >= WARN_DISK:
                r["warnings"].append(f"disk {st['disk_pct']}% full")
            if st.get("mem_pct", 0) >= WARN_MEM:
                r["warnings"].append(f"memory {st['mem_pct']}% used")
            if st.get("load") is not None and st.get("cpus") and st["load"] / st["cpus"] >= WARN_LOAD:
                r["warnings"].append(f"load {st['load']} on {st['cpus']} CPUs")
            if since is not None:
                r["snapshot"] = parse_security(out)
                r["failed_logins"] = r["snapshot"]["failed"]
                sshd = r["snapshot"]["sshd"]
                if sshd.get("passwordauthentication") == "yes":
                    r["notes"] = ["SSH password login is on (keys only is safer)"]
    r["state"] = "down" if r["problems"] else "degraded" if r["warnings"] else "up"
    return r


def describe(r: dict) -> str:
    bits = []
    if "http_status" in r:
        bits.append(f"HTTP {r['http_status']} in {r['latency_ms']} ms")
    if "cert_days" in r:
        bits.append(f"cert {r['cert_days']:.0f} d")
    if "load" in r:
        bits.append(f"load {r['load']}/{r.get('cpus', '?')} CPU")
    if "mem_pct" in r:
        bits.append(f"mem {r['mem_pct']}%")
    if "disk_pct" in r:
        bits.append(f"disk {r['disk_pct']}%")
    if r.get("units"):
        bits.append(", ".join(f"{u} {s}" for u, s in r["units"].items()))
    if "failed_logins" in r:
        bits.append(f"{r['failed_logins']} failed SSH logins since last look")
    reasons = ([f"SECURITY: {a}" for a in r.get("alerts", [])] + r.get("problems", []) + r.get("warnings", [])
               + r.get("notes", []))
    return "; ".join(bits) + (f" — {'; '.join(reasons)}" if reasons else "")


async def check(db, server: dict, *, manual: bool = False) -> tuple[dict, str | None]:
    """Probe, record, and move the server's state. Returns (result, the change) — the change is like 'up→down' when
    the state really moved (getting worse takes two bad looks in a row, a security alert one), else None."""
    now = db.clock.now()
    r = await probe(server, now)
    upd: dict = {}
    if snap := r.pop("snapshot", None):  # intrusion signs: compared with what the user accepted as normal
        base = json.loads(server["baseline"] or "{}")
        open_alerts = json.loads(server["alerts"] or "[]")
        if not base:
            upd["baseline"] = json.dumps(baseline_of(snap), ensure_ascii=False)
            r["notes"].append("security baseline recorded")
        else:
            seen = {a["text"] for a in open_alerts}
            fresh = [f for f in findings(snap, base) if f not in seen]
            open_alerts += [{"text": f, "ts": now} for f in fresh]
            r["new_alerts"] = fresh
            upd["alerts"] = json.dumps(open_alerts, ensure_ascii=False)
            r["notes"] += login_notes(snap, base)
        upd["snapshot"] = json.dumps(snap, ensure_ascii=False)[:20000]
    else:
        open_alerts = json.loads(server["alerts"] or "[]")
    r["alerts"] = [a["text"] for a in open_alerts]
    if r["alerts"]:  # stays until the user says it was them: an alert isn't a blip, no second look needed
        r["state"] = "alert"
    cid = db.insert("server_checks", server_id=server["id"], ts=now, state=r["state"], summary=describe(r)[:500],
                    detail=json.dumps(r, ensure_ascii=False)[:4000])
    old, change = server["state"], None
    upd.update(last_check=now, next_check=now + server["interval_minutes"] * 60)
    if r["state"] == old:
        upd["fails"] = 0
        if old == "alert" and r.get("new_alerts"):  # more signs on a server already flagged: still news
            change = "alert→alert"
            db.insert("domain_events", kind="server.changed", ref_id=cid, ts=now)
    elif (r["state"] in ("down", "degraded") and RANK[r["state"]] > RANK.get(old, 1) and old != "unknown"
          and server["fails"] < 1):
        # Look again before calling it: one slow answer or a dropped connection is usually the network on the way
        # (found on a real server, 2026-12-09: 13 ms on the server itself, 1-3 s through the user's proxy).
        upd.update(fails=server["fails"] + 1, next_check=now + CONFIRM_AFTER)
    else:
        change = f"{old}→{r['state']}"
        upd.update(state=r["state"], state_since=now, fails=0)
        if old != "unknown" or r["state"] != "up":  # the first look at a new healthy server isn't news
            db.insert("domain_events", kind="server.changed", ref_id=cid, ts=now)
        else:
            change = None
    db.update("servers", server["id"], **upd)
    db.execute("DELETE FROM server_checks WHERE server_id=? AND ts<?", (server["id"], now - HISTORY_KEEP_DAYS * 86400))
    if change:
        db.log("server", f"{server['name']}: {change} ({describe(r)[:160]})")
    return r, change


def due(db, now: float) -> list[dict]:
    return db.all("SELECT * FROM servers WHERE enabled=1 AND (next_check IS NULL OR next_check<=?) ORDER BY id", (now,))


async def poll(agent, now: float, running: set) -> None:
    """The scheduler's call: check every due server, at most one check per server at a time."""
    db = agent.db
    jobs = []
    for s in due(db, now):
        if s["id"] in running:
            continue
        running.add(s["id"])

        async def one(s=s):
            try:
                await check(db, s)
            except Exception as e:  # a broken server entry must not stop the others
                db.log("error", f"Server check {s['name']} failed: {e}")
                db.update("servers", s["id"], next_check=db.clock.now() + s["interval_minutes"] * 60)
            finally:
                running.discard(s["id"])
        jobs.append(one())
    if jobs:
        await asyncio.gather(*jobs)
        agent.bus.publish("servers")


def notify_unwatched(agent, check_row: dict, server: dict) -> None:
    """No goal watches this server: tell the user directly (a fixed sentence, no model)."""
    db = agent.db
    state = check_row["state"]
    word = {"down": "is DOWN", "degraded": "needs a look", "up": "is back up",
            "alert": "shows signs of a break-in (check it, then confirm on the Connections page if it was you)"}.get(
        state, f"is {state}")
    text = f"Server {server['name']} {word}: {check_row['summary']}"
    hid = handoff.submit(db, "server", server["id"], f"Server {server['name']}", text, [], kind="awaited",
                         untrusted=False, tainted=False)
    asyncio.ensure_future(agent.deliverer.process(hid))


def matches(sub: dict, server: dict) -> bool:
    return sub["match_sender"] in ("", "*", server["name"].lower())


# -- tools ---------------------------------------------------------------------------------------------------------
def _find(db, name: str | None) -> list[dict]:
    if not name:
        return db.all("SELECT * FROM servers WHERE enabled=1 ORDER BY id")
    s = db.one("SELECT * FROM servers WHERE lower(name)=lower(?)", (name,))
    return [s] if s else []


def _since(db, ts) -> str:
    return db.clock.local(ts).strftime("%m-%d %H:%M") if ts else "-"


async def h_list(ctx, a: dict) -> str:
    rows = ctx.db.all("SELECT * FROM servers ORDER BY id")
    if not rows:
        return "No servers yet. The user adds them on the Connections page (you can't add or change servers)."
    out = []
    for s in rows:
        last = ctx.db.one("SELECT summary FROM server_checks WHERE server_id=? ORDER BY id DESC LIMIT 1", (s["id"],))
        target = " + ".join(x for x in (s["url"], s["ssh"] and f"ssh {s['ssh']}") if x)
        out.append(f"{s['name']} [{s['state']} since {_since(ctx.db, s['state_since'])}]"
                   f"{'' if s['enabled'] else ' (paused)'} — {target}; every {s['interval_minutes']} min"
                   + (f"; services: {s['services']}" if s["services"] else "")
                   + (f"\n   last: {last['summary']}" if last else ""))
    return "\n".join(out)


async def h_check(ctx, a: dict) -> str:
    rows = _find(ctx.db, a.get("name"))
    if not rows:
        return f"ERROR: no server named {a.get('name')!r} (see server_list)" if a.get("name") else "No servers yet."
    out = []
    for s in rows:
        r, change = await check(ctx.db, s, manual=True)
        out.append(f"{s['name']}: {r['state'].upper()} — {describe(r)}" + (f" (changed: {change})" if change else ""))
    ctx.bus.publish("servers")
    return "\n".join(out)


async def h_history(ctx, a: dict) -> str:
    rows = _find(ctx.db, a.get("name"))
    if not rows or not a.get("name"):
        return f"ERROR: give the name of one server (see server_list)"
    s, hours = rows[0], max(1, min(int(a.get("hours") or 24), 24 * HISTORY_KEEP_DAYS))
    since = ctx.db.clock.now() - hours * 3600
    checks = ctx.db.all("SELECT * FROM server_checks WHERE server_id=? AND ts>=? ORDER BY id", (s["id"], since))
    if not checks:
        return f"{s['name']}: no checks in the last {hours} h."
    out, prev = [], None
    for c in checks:  # every change of state, plus the latest look
        if c["state"] != prev:
            out.append(f"{_since(ctx.db, c['ts'])} {c['state'].upper()}: {c['summary']}")
            prev = c["state"]
    if out[-1] != (last := f"{_since(ctx.db, checks[-1]['ts'])} {checks[-1]['state'].upper()}: {checks[-1]['summary']}"):
        out.append("latest " + last)
    down = sum(1 for c in checks if c["state"] == "down")
    return (f"{s['name']}, last {hours} h: {len(checks)} checks, {down} down.\n" + "\n".join(out[-30:]))


async def h_restart(ctx, a: dict) -> str:
    rows = _find(ctx.db, a.get("name"))
    if not rows or not a.get("name"):
        return "ERROR: no such server (see server_list)"
    s, unit = rows[0], str(a.get("service") or "").strip()
    listed = [u.strip() for u in s["services"].split(",") if u.strip()]
    if not s["ssh"]:
        return f"ERROR: {s['name']} has no ssh access set up"
    if unit not in listed or not UNIT.match(unit):
        return f"ERROR: {unit!r} isn't one of the services the user listed for {s['name']}: {', '.join(listed) or 'none'}"
    code, out = await SSH_RUN(s["ssh"], s["ssh_key"], f"sudo -n systemctl restart {unit} && systemctl is-active {unit}",
                              timeout=60)
    ctx.db.log("server", f"{s['name']}: restart {unit} → {'no answer' if code is None else f'exit {code}'}")
    if code is None:
        return (f"UNKNOWN: no answer from {s['name']} ({out}). The restart may or may not have happened: run "
                "server_check before trying again.")
    if code != 0:
        return f"ERROR: the restart failed (exit {code}): {out.strip()[-300:]}"
    r, change = await check(ctx.db, ctx.db.get("servers", s["id"]), manual=True)
    return f"Restarted {unit} on {s['name']}; now {r['state'].upper()}: {describe(r)}"


def accept(db, server: dict) -> dict:
    """The user's word that the open alerts were them (a new port, their own new laptop...): what the server looks like
    now becomes normal. Only the user can do this (API / Connections page); the agent has no tool for it."""
    snap = json.loads(server["snapshot"] or "{}")
    changes = {"alerts": "", "state": "unknown", "fails": 0, "next_check": db.clock.now()}
    if snap:
        changes["baseline"] = json.dumps(baseline_of(snap, json.loads(server["baseline"] or "{}")), ensure_ascii=False)
    db.update("servers", server["id"], **changes)
    db.log("settings", f"Server {server['name']}: security alerts reviewed and accepted by you")
    return db.get("servers", server["id"])


def validate_name(a: dict) -> str | None:
    n = a.get("name")
    return None if n is None or (isinstance(n, str) and NAME.match(n)) else "name must be a server name from server_list"


def validate_server(body: dict) -> str | None:
    """For the user's own add/edit (API)."""
    if not NAME.match(str(body.get("name") or "")):
        return "name: 1-40 letters, digits, dot, dash or underscore"
    url, ssh_t = str(body.get("url") or ""), str(body.get("ssh") or "")
    if not url and not ssh_t:
        return "give a URL to check, ssh access, or both"
    if url and not re.match(r"^https?://[^\s]+$", url):
        return "url must start with http:// or https://"
    if ssh_t and not SSH_TARGET.match(ssh_t):
        return "ssh must look like user@host"
    bad = [u for u in str(body.get("services") or "").split(",") if u.strip() and not UNIT.match(u.strip())]
    if bad:
        return f"not a systemd unit name: {bad[0]}"
    if not 1 <= int(body.get("interval_minutes") or 5) <= 1440:
        return "interval_minutes must be 1-1440"
    return None
