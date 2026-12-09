"""Watching the user's servers (wisp/servers.py): plain checks without a model, two looks before "down", events that
wake a watching goal or else tell the user, and a restart that is always the user's call."""
import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from conftest import Stack
from wisp import servers
from wisp.tools import RunContext, add_subscription, create_goal

STATS = "load 0.42\ncpus 4\nmem 8000000 2000000\ndisk 41%\nunit nginx active\nunit app active\n"


@pytest.fixture
def client(cfg):
    from fastapi.testclient import TestClient
    from wisp.app import create_app
    with TestClient(create_app(cfg), headers={"X-Wisp": "1"}) as c:
        yield c


@pytest.fixture
def web():
    state = {"status": 200}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(state["status"])
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{srv.server_port}/health"
    yield state
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def ssh(monkeypatch):
    state = {"out": STATS, "code": 0, "calls": []}

    async def fake(target, key, command, timeout=servers.SSH_TIMEOUT):
        state["calls"].append((target, key, command))
        return (state["code"], state["out"]) if state["code"] is not None else (None, "no answer in 20s")
    monkeypatch.setattr(servers, "SSH_RUN", fake)
    return state


def add(s, **kw):
    row = {"name": "blog", "url": "", "ssh": "", "ssh_key": "", "services": "", "interval_minutes": 5,
           "created": s.db.clock.now(), **kw}
    return s.db.insert("servers", **row)


def setup(cfg):
    s = Stack(cfg)
    return s, RunContext(s.db, s.bus, s.sentinel, cfg.workspace, "srv-test", s.main)


def test_stats_are_parsed_from_the_fixed_script():
    st = servers.parse_stats(STATS + "unit worker failed\ngarbage line\n")
    assert st == {"load": 0.42, "cpus": 4, "mem_pct": 75, "disk_pct": 41,
                  "units": {"nginx": "active", "app": "active", "worker": "failed"}}


def test_the_script_only_names_valid_units():
    script = servers.stats_script(["nginx", "x;rm -rf /", "app@1.service"])
    assert "nginx app@1.service" in script and "rm -rf" not in script


async def test_states_from_http_and_ssh(cfg, web, ssh):
    s, _ = setup(cfg)
    sid = add(s, url=web["url"], ssh="me@host", services="nginx,app")
    srv = s.db.get("servers", sid)
    r = await servers.probe(srv, s.db.clock.now())
    assert r["state"] == "up" and r["http_status"] == 200 and r["disk_pct"] == 41
    ssh["out"] = STATS.replace("disk 41%", "disk 95%")
    assert (await servers.probe(srv, 0))["warnings"] == ["disk 95% full"]
    ssh["out"] = STATS.replace("app active", "app failed")
    r = await servers.probe(srv, 0)
    assert r["state"] == "down" and r["problems"] == ["app is failed"]
    web["status"] = 503
    ssh["out"] = STATS
    assert (await servers.probe(srv, 0))["problems"] == ["HTTP 503"]
    ssh["code"] = None
    web["status"] = 200
    assert (await servers.probe(srv, 0))["problems"] == ["ssh: no answer in 20s"]


async def test_down_takes_two_looks_and_back_up_takes_one(cfg, web):
    s, _ = setup(cfg)
    sid = add(s, url=web["url"])
    get = lambda: s.db.get("servers", sid)  # noqa: E731
    _, change = await servers.check(s.db, get())
    assert change is None and get()["state"] == "up"  # a new healthy server isn't news
    assert not s.db.one("SELECT 1 FROM domain_events WHERE kind='server.changed'")
    web["status"] = 502
    _, change = await servers.check(s.db, get())
    assert change is None and get()["state"] == "up" and get()["fails"] == 1
    assert get()["next_check"] == pytest.approx(s.db.clock.now() + servers.CONFIRM_AFTER)
    web["status"] = 200  # it was a blip
    await servers.check(s.db, get())
    assert get()["state"] == "up" and get()["fails"] == 0
    web["status"] = 502
    await servers.check(s.db, get())
    _, change = await servers.check(s.db, get())
    assert change == "up→down" and get()["state"] == "down"
    web["status"] = 200
    _, change = await servers.check(s.db, get())
    assert change == "down→up"
    assert s.db.one("SELECT COUNT(*) n FROM domain_events WHERE kind='server.changed'")["n"] == 2


async def test_the_scheduler_checks_due_servers_without_a_model(cfg, web):
    s, _ = setup(cfg)
    sid = add(s, url=web["url"], next_check=s.db.clock.now())
    await s.scheduler.run_due()
    assert s.db.get("servers", sid)["state"] == "up"
    assert s.db.one("SELECT COUNT(*) n FROM brain_usage")["n"] == 0
    await s.scheduler.run_due()  # not due again yet
    assert s.db.one("SELECT COUNT(*) n FROM server_checks")["n"] == 1


async def test_a_change_wakes_the_watching_goal(cfg, web):
    s, _ = setup(cfg)
    sid = add(s, url=web["url"], state="up", next_check=0)
    gid = create_goal(s.db, "盯着我的博客", ["watch"], ongoing=True)
    s.db.update("goals", gid, autopilot=1, next_wake_at=s.db.clock.now() + 86400)
    add_subscription(s.db, "goal", gid, "blog", None, 1, event="server.changed")
    web["status"] = 500
    await servers.check(s.db, s.db.get("servers", sid))
    await servers.check(s.db, s.db.get("servers", sid))
    s.scheduler.process_events(s.db.clock.now())
    g = s.db.get("goals", gid)
    assert "server blog is now down: HTTP 500" in g["wake_reason"] and g["next_wake_at"] <= s.db.clock.now() + 60
    assert not s.db.one("SELECT 1 FROM handoffs WHERE origin='server'")


async def test_with_no_goal_watching_the_user_gets_a_plain_message(cfg, web):
    s, _ = setup(cfg)
    sid = add(s, url=web["url"], state="up")
    web["status"] = 500
    await servers.check(s.db, s.db.get("servers", sid))
    await servers.check(s.db, s.db.get("servers", sid))
    s.scheduler.process_events(s.db.clock.now())
    h = s.db.one("SELECT * FROM handoffs WHERE origin='server'")
    assert h["artifact"].startswith("Server blog is DOWN: HTTP 500") and h["kind"] == "awaited"
    await asyncio.sleep(0.05)  # the delivery runs on its own


async def test_tools_check_list_and_history(cfg, web, ssh):
    s, ctx = setup(cfg)
    add(s, url=web["url"], ssh="me@host", services="nginx,app")
    out = await s.agent.execute_tool(ctx, "server_check", {"name": "blog"}, s.main)
    assert out.startswith("blog: UP — HTTP 200 in") and "disk 41%" in out and "nginx active" in out
    listing = await s.agent.execute_tool(ctx, "server_list", {}, s.main)
    assert "blog [up since" in listing and "services: nginx,app" in listing and "last: HTTP 200" in listing
    hist = await s.agent.execute_tool(ctx, "server_history", {"name": "blog"}, s.main)
    assert "1 checks, 0 down" in hist
    assert (await s.agent.execute_tool(ctx, "server_check", {"name": "nope"}, s.main)).startswith("ERROR")
    assert (await s.agent.execute_tool(ctx, "server_check", {"name": "a b;c"}, s.main)).startswith("ERROR")
    assert not any(n in s.agent.tools for n in ("server_add", "server_edit", "server_remove"))


async def test_a_restart_is_always_asked_and_only_for_listed_services(cfg, ssh):
    s, ctx = setup(cfg)
    add(s, ssh="me@host", services="nginx,app")
    act = s.agent.tools["server_restart"].action(ctx, {"name": "blog", "service": "nginx"})
    s.db.insert("grants", connector="servers", method="restart", target="*", scope="always",
                created=s.db.clock.now())  # even an "always" grant can't skip the question
    d = s.sentinel.evaluate(act)
    assert d.verdict == "ask" and d.options == ["once"]
    out = await servers.h_restart(ctx, {"name": "blog", "service": "sshd"})
    assert out.startswith("ERROR: 'sshd' isn't one of the services") and not ssh["calls"]
    out = await servers.h_restart(ctx, {"name": "blog", "service": "nginx"})
    assert out.startswith("Restarted nginx on blog; now UP")
    assert ssh["calls"][0][2] == "sudo -n systemctl restart nginx && systemctl is-active nginx"
    ssh["code"] = None
    out = await servers.h_restart(ctx, {"name": "blog", "service": "nginx"})
    assert out.startswith("UNKNOWN: no answer") and "server_check before trying again" in out


async def test_goal_subscribe_to_a_server(cfg):
    s, ctx = setup(cfg)
    add(s, url="http://x.example")
    gid = create_goal(s.db, "watch", ["w"], ongoing=True)
    out = await s.agent.execute_tool(ctx, "goal_subscribe", {"goal_id": gid, "server": "blog"}, s.main)
    assert "wakes when blog goes down" in out
    sub = s.db.one("SELECT * FROM subscriptions")
    assert sub["event"] == "server.changed" and sub["match_sender"] == "blog"
    bad = await s.agent.execute_tool(ctx, "goal_subscribe", {"goal_id": gid, "server": "nope"}, s.main)
    assert bad.startswith("ERROR: no server named")


def test_only_the_user_adds_servers_and_entries_are_checked(client):
    bad = [{"name": "x y", "url": "http://a"}, {"name": "a"}, {"name": "a", "url": "ftp://a"},
           {"name": "a", "ssh": "me@host; rm -rf /"}, {"name": "a", "ssh": "me@host", "services": "nginx;reboot"}]
    for body in bad:
        assert client.post("/api/servers", json=body).status_code == 400, body
    s = client.post("/api/servers", json={"name": "vm", "ssh": "me@192.168.1.5", "services": "nginx, app",
                                          "interval_minutes": 10}).json()
    assert s["services"] == "nginx,app" and s["state"] == "unknown" and s["watched_by_goals"] == 0
    assert client.post("/api/servers", json={"name": "VM", "url": "http://a"}).status_code == 400
    assert client.patch(f"/api/servers/{s['id']}", json={"enabled": False}).json()["enabled"] == 0
    assert client.patch(f"/api/servers/{s['id']}", json={"services": "a b"}).status_code == 400
    assert [x["name"] for x in client.get("/api/servers").json()] == ["vm"]
    assert client.delete(f"/api/servers/{s['id']}").json() == {"ok": True}
    assert client.get("/api/servers").json() == []


async def test_an_event_still_wakes_a_goal_resting_on_its_week_and_the_prompt_says_so(cfg, web):
    """Real run (2026-12-09): not told it would be woken, the model polled hourly and spent the week's wake-ups; the
    recovery then woke nobody. Now the prompt lists what wakes the goal, and event wakes get their run anyway."""
    s, _ = setup(cfg)
    gid = create_goal(s.db, "盯着我的博客", ["watch"], ongoing=True)
    s.db.update("goals", gid, autopilot=1, budget_wakes=1)
    add_subscription(s.db, "goal", gid, "blog", None, 1, event="server.changed")
    prompt, _ = s.scheduler.goals.state_prompt(s.db.get("goals", gid))
    assert "- when server blog goes down, degrades or comes back" in prompt
    s.db.insert("goal_runs", goal_id=gid, run_id="r0", trigger="schedule", started=s.db.clock.now())  # week used
    s.db.update("goals", gid, next_wake_at=s.db.clock.now(), wake_reason="server blog is now up: HTTP 200")
    await s.scheduler.goals.run_goal(gid)
    assert s.db.one("SELECT COUNT(*) n FROM goal_runs WHERE goal_id=? AND trigger='event'", (gid,))["n"] == 1


async def test_when_the_watching_goal_cant_run_the_user_still_hears(cfg, web):
    s, _ = setup(cfg)
    sid = add(s, url=web["url"], state="up")
    gid = create_goal(s.db, "watch", ["w"], ongoing=True)  # autopilot off: it won't run
    add_subscription(s.db, "goal", gid, "blog", None, 1, event="server.changed")
    web["status"] = 500
    await servers.check(s.db, s.db.get("servers", sid))
    await servers.check(s.db, s.db.get("servers", sid))
    s.scheduler.process_events(s.db.clock.now())
    assert s.db.one("SELECT artifact FROM handoffs WHERE origin='server'")["artifact"].startswith("Server blog is DOWN")
    await asyncio.sleep(0.05)


SEC = STATS + """
sec self 120.230.164.9
sec port 0.0.0.0:22
sec port *:443
sec port 127.0.0.1:36507
sec uid0 root
sec user root
sec user ubuntu
sec keys /home/ubuntu/.ssh/authorized_keys aaaa1111bbbb2222
sec cron system c0c0c0c0c0c0c0c0
sec cron users d0d0d0d0d0d0d0d0
sec login publickey ubuntu 120.230.164.9 SHA256:mine
sec failed 37
sec topcpu 0.5 root caddy
sec sshd passwordauthentication no
sec sshd permitrootlogin without-password
"""


def test_the_security_script_is_read_only_and_parsed():
    script = servers.stats_script(["caddy"], 1796800000)
    assert "@1796800000" in script and "sudo -n" in script
    for verb in ("rm ", "kill", "chmod", "useradd", "> /", "tee ", "systemctl stop", "systemctl restart", "reboot"):
        assert verb not in script, verb
    snap = servers.parse_security(SEC)
    assert snap["self"] == "120.230.164.9" and snap["failed"] == 37 and snap["uid0"] == ["root"]
    assert snap["keys"] == {"/home/ubuntu/.ssh/authorized_keys": "aaaa1111bbbb2222"}
    assert snap["logins"] == [{"method": "publickey", "user": "ubuntu", "ip": "120.230.164.9", "key": "SHA256:mine"}]
    assert servers.findings(snap, servers.baseline_of(snap)) == []


def test_findings_against_the_baseline():
    base = servers.baseline_of(servers.parse_security(SEC))
    bad = SEC.replace("sec uid0 root", "sec uid0 root\nsec uid0 toor").replace("aaaa1111bbbb2222", "eeee") \
        .replace("sec cron users d0d0d0d0d0d0d0d0", "sec cron users ffff") \
        .replace("sec port *:443", "sec port *:443\nsec port 0.0.0.0:4444\nsec port 127.0.0.1:41234") \
        .replace("sec topcpu 0.5 root caddy", "sec topcpu 390.0 www-data xmrig\nsec tmpexe /tmp/.x/kworker") \
        + "sec login password root 45.9.1.2 ssh2\nsec login publickey ubuntu 8.8.4.4 SHA256:other\n" \
        + "sec login publickey ubuntu 39.1.2.3 SHA256:mine\nsec container evil|alpine\n"
    snap = servers.parse_security(bad)
    f = servers.findings(snap, base)
    for want in ("new listening port 0.0.0.0:4444", "new root-level account toor",
                 "SSH authorized_keys changed: /home/ubuntu/.ssh/authorized_keys", "users crontab changed",
                 "SSH password login as root from 45.9.1.2", "with a key never seen before",
                 "a program runs from a temp folder: /tmp/.x/kworker", "likely coin miner running: xmrig",
                 "new container evil|alpine"):
        assert any(want in x for x in f), (want, f)
    assert not any("41234" in x for x in f)  # loopback ports come and go
    assert not any("39.1.2.3" in x for x in f)  # the user's own key from another network: a note, not an alert
    assert servers.login_notes(snap, base) == ["SSH login as ubuntu from a new address 39.1.2.3 "
                                               "(with a key you've used before)"]


async def test_alerts_stay_until_the_user_accepts_and_wake_the_goal(cfg, ssh):
    s, ctx = setup(cfg)
    sid = add(s, ssh="ubuntu@h", security=1)
    ssh["out"] = SEC
    r, change = await servers.check(s.db, s.db.get("servers", sid))
    assert r["state"] == "up" and "security baseline recorded" in servers.describe(r) and change is None
    assert "37 failed SSH logins" in servers.describe(r)
    ssh["out"] = SEC.replace("sec uid0 root", "sec uid0 root\nsec uid0 toor")
    r, change = await servers.check(s.db, s.db.get("servers", sid))
    assert r["state"] == "alert" and change == "up→alert"  # no second look: it isn't a blip
    assert "SECURITY: new root-level account toor" in servers.describe(r)
    ssh["out"] = SEC  # the account is gone again, but the alert stays until the user has looked
    r, change = await servers.check(s.db, s.db.get("servers", sid))
    assert r["state"] == "alert" and change is None
    ssh["code"] = None  # ssh down: the open alert is still the state
    r, _ = await servers.check(s.db, s.db.get("servers", sid))
    assert r["state"] == "alert"
    ssh["code"], ssh["out"] = 0, SEC + "sec topcpu 99 nobody xmrig\n"
    r, change = await servers.check(s.db, s.db.get("servers", sid))
    assert change == "alert→alert"  # a new sign on a flagged server is news again
    assert s.db.one("SELECT COUNT(*) n FROM domain_events WHERE kind='server.changed'")["n"] == 2
    out = await s.agent.execute_tool(ctx, "server_check", {"name": "blog"}, s.main)
    assert "ALERT" in out.upper() and "toor" in out
    servers.accept(s.db, s.db.get("servers", sid))  # the user's word (Connections page)
    r, _ = await servers.check(s.db, s.db.get("servers", sid))
    assert r["state"] == "alert"  # a miner still running is never "normal"
    servers.accept(s.db, s.db.get("servers", sid))
    ssh["out"] = SEC
    r, _ = await servers.check(s.db, s.db.get("servers", sid))
    assert r["state"] == "up" and not r["alerts"]


def test_the_user_turns_on_break_in_watch_and_accepts_alerts(client):
    s = client.post("/api/servers", json={"name": "tx", "ssh": "ubuntu@shealyn-server", "security": True}).json()
    assert s["security"] == 1 and s["alerts"] == [] and s["baseline_set"] is False and "snapshot" not in s
    web_only = client.post("/api/servers", json={"name": "w", "url": "https://a.example", "security": True}).json()
    assert web_only["security"] == 0  # needs ssh
    assert client.post(f"/api/servers/{s['id']}/accept").json()["state"] == "unknown"


async def test_one_slow_answer_isnt_news(cfg, ssh):
    s, _ = setup(cfg)
    sid = add(s, ssh="u@h", state="up")
    ssh["out"] = STATS.replace("disk 41%", "disk 93%") if "disk 41%" in STATS else STATS + "disk 93%\n"
    r, change = await servers.check(s.db, s.db.get("servers", sid))
    assert r["state"] == "degraded" and change is None and s.db.get("servers", sid)["state"] == "up"
    r, change = await servers.check(s.db, s.db.get("servers", sid))
    assert change == "up→degraded"
