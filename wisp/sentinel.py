"""Sentinel: the only component allowed to say yes to connector actions and network egress.

The agent *proposes* an Action; Sentinel decides allow / deny / ask according to the
user's policies, existing grants, data taint and hard safety rules (SSRF, blocklist,
credential host binding). "ask" creates a pending approval and the caller must wait for
the human's decision, which arrives through the UI, never through the conversation.
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import re
import socket
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import quote, quote_plus, urlparse

from .db import DB
from .events import EventBus

# Grant scopes offered on approval cards, in display order.
SCOPES = ("once", "task", "goal", "run", "hour", "always")
SCOPE_LABELS = {
    "once": "Allow once",
    "run": "Allow for this conversation turn",
    "task": "Allow for this task",
    "goal": "Allow for this goal",
    "hour": "Allow for 1 hour",
    "always": "Always allow",
}

# Default policy per action class when the user hasn't set one.
DEFAULT_MODES = {"read": "allow", "write": "ask", "egress": "allow", "purchase": "ask"}
# Per-connector overrides of DEFAULT_MODES.
CONNECTOR_DEFAULTS = {("self", "write"): "allow", ("files", "read"): "ask"}
CONNECTORS = {
    "mail": {"label": "Mail", "classes": ["read", "write"]},
    "calendar": {"label": "Calendar", "classes": ["read", "write"]},
    "shop": {"label": "Shopping", "classes": ["read", "purchase"]},
    "web": {"label": "Web browsing", "classes": ["egress"]},
    # The agent's own persistent state: memory files, scheduled tasks, artifacts.
    "self": {"label": "Agent memory & tasks", "classes": ["write"]},
    "screen": {"label": "Screen", "classes": ["read"]},
    # Mouse and keyboard on the user's own desktop (wisp/computer.py). Every action is the user's call.
    "computer": {"label": "Computer control", "classes": ["write"]},
    "files": {"label": "Local files", "classes": ["read"]},
    # The user's own systems as MCP servers (wisp/mcp_hub.py); enabled per server, classified per tool.
    "mcp": {"label": "Your systems (MCP)", "classes": ["read", "write"]},
    # The user's own servers (wisp/servers.py): checks are fixed and read-only; a restart is always the user's call.
    "servers": {"label": "Your servers", "classes": ["read", "write"]},
}
ALWAYS_ON = {"web", "self", "screen", "computer", "files", "mcp", "servers"}
COMPUTER_STOPPED = "computer control is stopped (emergency stop) — turn it back on in Settings"
# Stand-in for a malicious-site list.
BLOCKED_HOSTS = {"malware.test", "phishing.example", "evil.example"}
SURROGATE_RE = re.compile(r"wsp_sur_[0-9a-f]{16}")
NAT64 = ipaddress.ip_network("64:ff9b::/96")
# A goal run's own bookkeeping. Allowed even after outside content was read: none of these changes an
# instruction, their effect is bounded (wake interval, horizon, wake budget) and whatever they record
# carries the run's untrusted label. Only valid inside a run for that very goal.
# goal_notify tells the user something through the hand-off check (labelled as outside content, quiet hours,
# re-checked before it is shown), like a background task's result; it changes nothing and is capped per day.
GOAL_BOOKKEEPING = {"goal_log_progress", "goal_step_done", "goal_schedule_wake", "goal_mark_blocked",
                    "goal_need_user", "goal_notify", "job_push"}
# Records of what was found outside, kept as labelled data (wisp/career.py): saving a job posting after reading the
# web changes no instruction, and everything read back from the pool is wrapped as outside content. What would steer
# later runs (a status, a reason for turning a job down) is job_update, which asks like any lasting change.
LABELLED_RECORDS = {"job_save"}
# Goal changes that act like new instructions or widen what a goal may do: never from inside a goal run.
GOAL_SETTINGS = {"goal_autopilot", "goal_subscribe"}


@dataclass
class Action:
    connector: str
    method: str
    action_class: str  # read | write | egress | purchase
    target: str = ""  # recipient, host, merchant...
    purpose: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    tainted: bool = False
    run_id: str | None = None
    task_id: int | None = None
    http_method: str = "GET"
    credentials: list[str] = field(default_factory=list)  # names of stored secrets the request carries
    untrusted_seen: bool = False  # the run has ingested outside content (mail, web) this run
    goal_id: int | None = None  # set when the run is advancing a goal (Goal Runner)
    source: str = ""  # who is asking when it isn't a task or goal (a workflow step)


@dataclass
class Decision:
    verdict: str  # allow | deny | ask
    reason: str
    options: list[str] = field(default_factory=list)


class Sentinel:
    def __init__(self, db: DB, bus: EventBus, allow_private_egress: bool = False,
                 resolver: Callable[[str], list[str]] | None = None):
        self.db = db
        self.bus = bus
        self.allow_private_egress = allow_private_egress
        self.resolver = resolver or _resolve
        self.browser_retry: Callable[[dict], bool] | None = None  # set by Browser: may a stopped site be retried?
        self._waiters: dict[int, asyncio.Future] = {}
        self._browser_sessions: dict[str, dict] = {}  # never persisted / reused by another task run

    def end_browser_thread(self, thread_id):
        for run_id, session in list(self._browser_sessions.items()):
            if session.get('thread_id') == thread_id:
                self._browser_sessions.pop(run_id, None)

    def browser_session(self, run_id):
        session = self._browser_sessions.get(run_id)
        if session and session['expires'] > self.db.clock.now() and not self.computer_stopped():
            return session
        self._browser_sessions.pop(run_id, None)
        return None

    @staticmethod
    def browser_control_denial(params):
        """Hard boundary, before grants: never contact HR, apply, send, log in or handle verification."""
        name = str((params.get('control') or {}).get('name', ''))
        name = ''.join(c for c in unicodedata.normalize('NFKC', name)
                       if not c.isspace() and unicodedata.category(c) != 'Cf').lower()
        if re.search(r'沟通|投递|发送|打招呼|联系|申请|提交|验证|验证码|滑块|登录|登錄|登入|注册|註冊|'
                     r'send|apply|submit|chat|message|contact|captcha|verify|sign.?in|log.?in', name):
            return '禁止操作沟通、投递、发送、登录或验证控件，请用户自行处理'
        return None

    def _foreground_decision(self, action):
        p = action.params
        if action.method == 'browse':
            from .browser import find_site
            site = find_site(self.db, p.get('url', ''))
            failed = False
            for span in self.db.all("SELECT input FROM spans WHERE run_id=? AND name='browser_read' AND status='error'",
                                    (action.run_id,)):
                try:
                    previous = find_site(self.db, json.loads(span['input']).get('url', ''))
                except (ValueError, AttributeError):
                    continue
                failed = failed or bool(site and previous and previous['id'] == site['id'])
            if not site or site['state'] == 'paused' or (site['state'] != 'needs_user' and not failed):
                return Decision('deny', '先尝试后台；只有用户添加的网站在后台需要处理时才能申请前台')
            if reason := self.check_egress(p.get('url', '')):
                return Decision('deny', reason)
            if not action.run_id or action.source or p.get('process') not in ('msedge', 'chrome') or not p.get('hwnd') or not p.get('pid'):
                return Decision('deny', '前台授权必须绑定这次任务和一个真实浏览器窗口')
            session = self.browser_session(action.run_id)
            if session and (action.task_id, action.goal_id) == (session['task_id'], session['goal_id']) and all(
                    p.get(k) == session.get(k) for k in ('hwnd', 'pid', 'process', 'url')):
                return Decision('allow', '用户已批准本次任务的只读浏览')
            prior = self.db.one("SELECT status,params FROM approvals WHERE connector='computer' AND method='browse' "
                                "AND run_id=? ORDER BY id DESC LIMIT 1", (action.run_id,))
            if prior and (prior['status'] != 'pending' or prior['params'] != p):
                return Decision('deny', '本次任务已询问过前台浏览，不能反复申请；需要用户重新发起任务')
            return Decision('ask', '后台需要你处理。改用前台，在你的浏览器里看这个网站？仅此任务、此窗口、20 分钟，只读浏览；截图会交给视觉模型。', ['once'])
        if reason := self.browser_control_denial(p):
            return Decision('deny', reason)
        session = self.browser_session(action.run_id)
        if not session:
            if p.get('foreground') or p.get('process') in ('chrome', 'msedge'):
                return Decision('deny', '前台浏览需要本次任务的有效只读授权；不能改用坐标或通用按键绕过')
            return None
        if action.source or (action.task_id, action.goal_id) != (session['task_id'], session['goal_id']):
            return Decision('deny', '前台授权只属于原任务')
        if (p.get('hwnd'), p.get('pid')) != (session['hwnd'], session['pid']):
            return Decision('deny', '前台浏览授权仅限已同意的浏览器窗口')
        control = p.get('control') or {}
        name = control.get('name', '')
        search = (control.get('type') in ('Edit', 'ComboBox') and
                  bool(re.search(r'搜索|搜职位|搜岗位|search', name, re.I)) and
                  not re.search(r'地址|address|url', name, re.I))
        safe = action.method == 'look' or action.method == 'scroll'
        if action.method == 'click':
            from .browser import find_site
            link = control.get('value', '')
            target, original = find_site(self.db, link), find_site(self.db, session['url'])
            safe = (control.get('type') == 'Hyperlink' and target and original and
                    target['id'] == original['id'] and not self.check_egress(link) and
                    not re.search(r'/(?:chat|send|apply|submit|contact|login|captcha)(?:[/?.]|$)', link, re.I))
        if action.method == 'type':
            safe = search and not re.search(r'[\r\n\t:/\\]', p.get('text', ''))
        if action.method == 'key':
            safe = p.get('keys') == 'enter' and search
        return Decision('allow', '本次任务的限时只读浏览授权') if safe else Decision('deny', '前台授权只允许截图、滚动、打开链接和在搜索框搜索')

    # -- policy --------------------------------------------------------------
    def mode(self, connector: str, action_class: str) -> str:
        row = self.db.one("SELECT mode FROM policies WHERE connector=? AND action_class=?", (connector, action_class))
        if row:
            return row["mode"]
        return CONNECTOR_DEFAULTS.get((connector, action_class), DEFAULT_MODES.get(action_class, "ask"))

    # The user's own switch: after private data was read, reading web pages (GET) no longer asks. Off by default.
    # Credential host binding, the blocklist, private-network blocking and the ask for non-GET requests all stay.
    BROWSE_KEY = ("web", "egress_private")

    def browse_freely(self) -> bool:
        return self.mode(*self.BROWSE_KEY) == "allow"

    def set_browse_freely(self, on: bool) -> None:
        self.db.execute("INSERT OR REPLACE INTO policies (connector, action_class, mode) VALUES (?, ?, ?)",
                        (*self.BROWSE_KEY, "allow" if on else "ask"))

    # Emergency stop for computer control (Ctrl+Alt+End, the tray menu or Settings). Persisted: stays stopped
    # across restarts until the user turns it back on.
    STOP_KEY = ("computer", "emergency_stop")

    def computer_stopped(self) -> bool:
        row = self.db.one("SELECT mode FROM policies WHERE connector=? AND action_class=?", self.STOP_KEY)
        return bool(row and row["mode"] == "deny")

    def set_computer_stopped(self, stopped: bool) -> int:
        """Returns how many waiting computer approvals were denied by stopping."""
        self.db.execute("INSERT OR REPLACE INTO policies (connector, action_class, mode) VALUES (?, ?, ?)",
                        (*self.STOP_KEY, "deny" if stopped else "allow"))
        denied = 0
        if stopped:
            self._browser_sessions.clear()
            for row in self.db.all("SELECT id FROM approvals WHERE status='pending' AND connector='computer'"):
                try:
                    self.decide(row["id"], False)
                    denied += 1
                except (KeyError, ValueError):
                    pass
        return denied

    def set_mode(self, connector: str, action_class: str, mode: str) -> None:
        if mode not in {"allow", "ask", "deny"}:
            raise ValueError("mode must be allow, ask or deny")
        if action_class == "purchase" and mode == "allow":
            raise ValueError("purchases always need approval")
        if connector == "computer" and mode == "allow":
            raise ValueError("computer control always needs approval")
        if connector == 'files' and mode == 'allow':
            raise ValueError('Local files need permission for each folder')
        self.db.execute(
            "INSERT INTO policies (connector, action_class, mode) VALUES (?, ?, ?) "
            "ON CONFLICT(connector, action_class) DO UPDATE SET mode=excluded.mode",
            (connector, action_class, mode),
        )

    def is_connected(self, connector: str) -> bool:
        if connector not in CONNECTORS or connector in ALWAYS_ON:
            return True
        row = self.db.get("connections", connector)
        return bool(row and row["connected"])

    def check_egress(self, url: str) -> str | None:
        """Hard network rules. Returns a denial reason or None."""
        try:
            u = urlparse(url)
            host = (u.hostname or "").lower().rstrip(".")
            u.port  # noqa: B018 - raises ValueError on a malformed port
        except ValueError:
            return "malformed URL"
        if u.scheme not in {"http", "https"}:
            return f"scheme '{u.scheme}' is not allowed"
        if not host:
            return "missing host"
        if host in BLOCKED_HOSTS or any(host.endswith("." + b) for b in BLOCKED_HOSTS):
            return f"{host} is on the harmful-site blocklist"
        if not self.allow_private_egress:
            try:
                addrs = self.resolver(host)
            except OSError:
                return f"could not resolve {host}"
            for a in addrs:
                ip = ipaddress.ip_address(a.split("%")[0])
                if getattr(ip, "ipv4_mapped", None):
                    ip = ip.ipv4_mapped
                # Anything that isn't globally routable: private, loopback, link-local, CGNAT, reserved...
                if not ip.is_global or ip.is_multicast or (ip.version == 6 and ip in NAT64):
                    return f"{host} resolves to a private address ({a}) — blocked to prevent SSRF"
        return None

    def evaluate(self, action: Action) -> Decision:
        if action.connector == "browser":  # hard boundary: no policy or grant can widen the user's whitelist
            from .browser import denial, find_site
            if action.method != "read" or action.action_class != "read":
                return Decision("deny", "后台浏览器只提供读取页面")
            reason = denial(self.db, action.target)
            site = find_site(self.db, action.target)
            if site and site["state"] == "needs_user" and self.browser_retry and self.browser_retry(site):
                # A stopped site the browser may retry through the user's own Edge (paired, granted, not tried in
                # the last few minutes); Browser.read re-checks and refuses with the same reason otherwise.
                reason = None
            if not reason:
                reason = self.check_egress(action.target)
            return Decision("deny", reason) if reason else Decision("allow", "用户已添加的只读网站")
        if not self.is_connected(action.connector):
            return Decision("deny", f"{CONNECTORS[action.connector]['label']} is not connected")
        if action.action_class == "egress":
            reason = self.check_egress(action.target)
            if reason:
                return Decision("deny", reason)
            host = (urlparse(action.target).hostname or "").lower().rstrip(".")
            for name in action.credentials:
                row = self.db.get("secrets", name, key="name")
                if row and row["host"] and row["host"].lower() != host:
                    return Decision("deny", f"credential '{name}' may only be sent to {row['host']}")
        mode = self.mode(action.connector, action.action_class)
        if mode == "deny":
            return Decision("deny", f"your policy denies {action.connector} {action.action_class} actions")
        if action.connector == "self":  # goal-scope rules come before grants: no grant can widen them
            if action.method in GOAL_BOOKKEEPING and (
                    action.goal_id is None or action.target != f"goal:{action.goal_id}"):
                return Decision("deny", "goal bookkeeping only works inside a run for that goal")
            if action.method in GOAL_SETTINGS and action.goal_id is not None:
                return Decision("deny", "a goal run can't change goal settings such as autopilot or budget")
            if (action.goal_id is not None and action.target.startswith("goal:")
                    and self._goal_root(action.target) != action.goal_id):
                return Decision("deny", "a goal run may only change its own goal")
            # Lasting changes after outside content: always the user's call, one at a time. Checked before
            # grants, so an earlier "always"/"hour"/"goal" grant can't let injected text into memory, tasks or
            # goal titles/notes/steps. (Goal bookkeeping is labelled instead; artifacts have their own rule.)
            if action.untrusted_seen and action.method not in GOAL_BOOKKEEPING | LABELLED_RECORDS | {"artifact_create"}:
                return Decision("ask", "this conversation has read outside content (email or web), so lasting "
                                       "changes to memory, tasks and goals need your OK", ["once"])
            if action.goal_id is not None and action.method == "task_schedule":
                # New recurring work isn't bound by the goal's budget or settings.
                return Decision("ask", "a background goal run wants to schedule recurring work", ["once"])
            if action.method == "avatar_set":
                # Every switch is the user's call (the target is one constant, so a grant would cover any candidate).
                return Decision("ask", "this changes how your agent looks everywhere", ["once"])
        if action.connector == "servers" and action.action_class == "write":  # before grants: each restart asked
            return Decision("ask", "this restarts a service on your server", ["once"])
        if action.connector == "computer":  # checked before grants: no earlier grant can get past these
            if self.computer_stopped():
                return Decision("deny", COMPUTER_STOPPED)
            if action.params.get("password"):
                return Decision("deny", "type passwords yourself")
            if decision := self._foreground_decision(action):
                return decision
            if action.untrusted_seen:
                # What the model proposes may come from text it read on screen or in mail/web pages.
                return Decision("ask", "this conversation has read outside content (screen, email or web), so "
                                       "every computer action needs your OK, one at a time", ["once"])
            if action.source:
                # Workflow nodes cannot inherit a broad desktop grant given to an interactive chat.
                return Decision("ask", "this uses your mouse and keyboard", ["once"])
        if action.connector == "mcp":  # checked before grants
            server, _, tool = action.target.partition("/")
            srv = self.db.one("SELECT * FROM mcp_servers WHERE name=?", (server,))
            row = srv and self.db.one("SELECT * FROM mcp_tools WHERE server_id=? AND name=?", (srv["id"], tool))
            if not srv or not srv["enabled"]:
                return Decision("deny", f"{server} isn't a connected system")
            if not row:
                return Decision("deny", f"{server} has no tool {tool} (list them with mcp_tools)")
            if row["mode"] == "off":
                return Decision("deny", f"you turned off {server}/{tool}")
            # Only the user's own classification makes a call a read; the class here must agree with it.
            if action.action_class == "read" and row["mode"] != "read":
                return Decision("deny", "this tool isn't marked read-only")
            if action.action_class == "write" and action.untrusted_seen:
                return Decision("ask", "this conversation has read outside content, so a change in one of your "
                                       "systems needs your OK, one at a time", ["once"])
        if action.connector == 'files':
            if action.action_class != 'read' or action.method not in {'read', 'folders'}:
                return Decision('deny', 'Local files are read-only')
            if action.method == 'read' and (not action.target.startswith('folder:') or
                    not self.db.get('accessible_folders', action.target[7:])):
                return Decision('deny', 'Folder is not accessible')
        if action.connector == "web" and action.method == "search" and action.tainted:
            # Every search goes to the same host with free text the model wrote: once private data is in the run,
            # each query is the user's call (no grant or browse-freely setting covers it).
            return Decision("ask", "this run has read your private data, and a search sends text it wrote; check "
                                   "the query before it leaves", ["once"])
        if self._matching_grant(action):
            return Decision("allow", "matches an existing grant")
        if action.connector == "screen":
            # A screenshot can show anything private and leaves the machine (to the vision model): always the
            # user's call; at most "for 1 hour", never "always".
            return Decision("ask", "this takes a screenshot of your screen and sends it to the vision model",
                            ["once", "hour"])
        if action.connector == "computer":
            # Mouse and keyboard can do anything the user can: always asked, never "always". In background tasks and
            # goals nobody is watching the screen when a later run would reuse a grant, so there it's one at a time.
            if action.task_id or action.goal_id or action.source:  # source: a workflow step, also unattended
                return Decision("ask", "this uses your mouse and keyboard", ["once"])
            return Decision("ask", "this uses your mouse and keyboard", ["once", "run", "hour"])
        if action.action_class == "purchase":
            return Decision("ask", "every purchase needs your approval", ["once"])
        if action.connector == "self":
            if action.method in GOAL_BOOKKEEPING:
                return Decision("allow", "goal bookkeeping") if mode == "allow" else Decision(
                    "ask", "needs your approval", self._options(action))
            if action.method in LABELLED_RECORDS:
                return Decision("allow", "a labelled record") if mode == "allow" else Decision(
                    "ask", "needs your approval", self._options(action))
            if action.method == "space_create":
                # A space's instructions are followed in every chat inside it, like a standing instruction.
                return Decision("ask", "a space's instructions are followed in every chat inside it", ["once"])
            if action.method == "artifact_create":
                # Artifacts are live pages that can open links; CSP can't stop a frame navigating itself.
                if action.tainted or action.untrusted_seen:
                    return Decision("ask", "artifacts can open web links, and this conversation contains your "
                                           "private data or outside content", self._options(action))
                return Decision("allow", "allowed by policy") if mode == "allow" else Decision(
                    "ask", "needs your approval", self._options(action))
            if action.target == "identity.md":
                return Decision("ask", "this changes your agent's core identity and instructions",
                                self._options(action))
            if action.untrusted_seen:
                return Decision("ask", "this conversation has read outside content (email or web), so lasting "
                                       "changes to memory and tasks need your OK", self._options(action))
        if action.action_class == "egress":
            unbound = [n for n in action.credentials
                       if not (self.db.get("secrets", n, key="name") or {}).get("host")]
            if unbound:
                return Decision("ask", f"this sends your stored credential '{unbound[0]}' to {action.target}",
                                self._options(action))
            if action.tainted and not (action.http_method.upper() == "GET" and self.browse_freely()):
                if action.task_id or action.goal_id:
                    return Decision("ask", "this background task has read your private data, so it needs your OK before "
                                           "contacting a website (so nothing private can leave in a request)",
                                    self._options(action))
                return Decision("ask", "this conversation has read your private data, so outbound requests need approval",
                                self._options(action))
            if action.http_method.upper() != "GET":
                return Decision("ask", f"{action.http_method} requests can change things on the web",
                                self._options(action))
        if mode == "allow":
            return Decision("allow", "allowed by policy")
        return Decision("ask", "needs your approval", self._options(action))

    def _options(self, action: Action) -> list[str]:
        if action.connector == 'files':
            return ['once'] if action.method == 'folders' else ['once', 'hour', 'always']
        scoped = "goal" if action.goal_id else "task" if action.task_id else "run"
        return ["once", scoped, "hour", "always"]

    def _goal_root(self, target: str) -> int | None:
        """Top-level goal that a 'goal:<id>' target (a goal or one of its steps) belongs to."""
        try:
            gid: int | None = int(target.split(":", 1)[1])
        except (IndexError, ValueError):
            return None
        seen = set()
        while gid is not None and gid not in seen:
            seen.add(gid)
            row = self.db.get("goals", gid)
            if row is None:
                return None
            if row["parent_id"] is None:
                return gid
            gid = row["parent_id"]
        return None

    def _grant_target(self, action: Action) -> str:
        if action.action_class == "egress":
            return (urlparse(action.target).hostname or "").lower().rstrip(".")
        # Never widen to a wildcard: an empty target only ever matches an empty target.
        return action.target

    def _matching_grant(self, action: Action) -> dict | None:
        now = self.db.clock.now()
        target = self._grant_target(action)
        for g in self.db.all("SELECT * FROM grants WHERE connector=? AND method=?", (action.connector, action.method)):
            if g["target"] != target:
                continue
            if g["scope"] == "always":
                return g
            if g["scope"] == "hour" and (g["expires"] or 0) > now:
                return g
            if g["scope"] == "run" and action.run_id and g["run_id"] == action.run_id:
                return g
            if g["scope"] == "task" and action.task_id and g["task_id"] == action.task_id \
                    and self._owner_predates("tasks", action.task_id, g):
                return g
            if g["scope"] == "goal" and action.goal_id and g["goal_id"] == action.goal_id \
                    and self._owner_predates("goals", action.goal_id, g):
                return g
        return None

    def _owner_predates(self, table: str, owner_id: int, grant: dict) -> bool:
        """A task/goal grant only covers the task/goal it was given for, not a later one that reused its id."""
        owner = self.db.get(table, owner_id)
        # No owner row: nothing can run under that id, so there is nothing to protect.
        return owner is None or owner["created"] <= grant["created"]

    def forget_owner(self, *, goal_ids: list[int] = (), task_ids: list[int] = ()) -> None:
        """A deleted goal/task takes its grants and pending approvals with it."""
        for col, ids in (("goal_id", goal_ids), ("task_id", task_ids)):
            if not ids:
                continue
            marks = ",".join("?" * len(ids))
            self.db.execute(f"DELETE FROM grants WHERE {col} IN ({marks})", list(ids))
            for row in self.db.all(f"SELECT id FROM approvals WHERE status='pending' AND {col} IN ({marks})", list(ids)):
                self.expire(row["id"])

    def grant(self, action: Action, scope: str) -> None:
        if scope == "once":
            return  # the approval itself covers exactly one invocation
        self.db.insert(
            "grants", connector=action.connector, method=action.method, target=self._grant_target(action),
            scope=scope, task_id=action.task_id, run_id=action.run_id, goal_id=action.goal_id,
            expires=self.db.clock.now() + 3600 if scope == "hour" else None, created=self.db.clock.now(),
        )

    def revoke(self, grant_id: int) -> None:
        self.db.execute("DELETE FROM grants WHERE id=?", (grant_id,))

    # -- human in the loop ------------------------------------------------------
    def create_approval(self, action: Action, decision: Decision, thread_id: int | None) -> dict:
        # Which background task or goal is asking, so the card can say so (titles are the user's / approved).
        owner = (self.db.get("tasks", action.task_id) if action.task_id else None) or \
            (self.db.get("goals", action.goal_id) if action.goal_id else None)
        aid = self.db.insert(
            "approvals", created=self.db.clock.now(), run_id=action.run_id, task_id=action.task_id, thread_id=thread_id,
            goal_id=action.goal_id, source=((owner or {}).get("title", "") or action.source)[:120],
            connector=action.connector, method=action.method, action_class=action.action_class,
            target=action.target, purpose=action.purpose or decision.reason, reason=decision.reason,
            params=action.params,
            options=decision.options,
        )
        self._waiters[aid] = asyncio.get_running_loop().create_future()
        approval = self.db.get("approvals", aid)
        self.db.log("approval_requested", f"Asked you to approve {action.connector}.{action.method}",
                    action.run_id, approval_id=aid)
        self.bus.publish("approval", approval=approval)
        return approval

    async def wait(self, approval_id: int) -> tuple[bool, str | None]:
        fut = self._waiters.get(approval_id)
        if fut is None:
            row = self.db.get("approvals", approval_id)
            return (row is not None and row["status"] == "allowed", row and row["grant_scope"])
        try:
            return await fut
        finally:
            self._waiters.pop(approval_id, None)

    def decide(self, approval_id: int, allow: bool, scope: str = "once") -> dict:
        row = self.db.get("approvals", approval_id)
        if row is None:
            raise KeyError(approval_id)
        if row["status"] != "pending":
            raise ValueError(f"approval already {row['status']}")
        if allow and scope not in row["options"]:
            raise ValueError(f"scope '{scope}' not offered for this request")
        status = "allowed" if allow else "denied"
        self.db.update("approvals", approval_id, status=status, grant_scope=scope if allow else None,
                       decided=self.db.clock.now())
        if allow:
            if row['connector'] == 'computer' and row['method'] == 'browse':
                p = row['params']
                self._browser_sessions[row['run_id']] = {**p, 'expires': self.db.clock.now() + 20 * 60,
                                                        'task_id': row['task_id'], 'goal_id': row['goal_id']}
            self.grant(Action(row["connector"], row["method"], row["action_class"], row["target"],
                              run_id=row["run_id"], task_id=row["task_id"], goal_id=row.get("goal_id")), scope)
        self.db.log("approval_decided", f"You {status} {row['connector']}.{row['method']}"
                    + (f" ({SCOPE_LABELS[scope]})" if allow else ""), row["run_id"], approval_id=approval_id)
        try:  # habit learning: the user's own decision
            from .habits import record
            host = (urlparse(row["target"]).hostname or row["target"]) if row["connector"] == "web" else row["target"]
            record(self.db, "approval", f"{row['connector']}.{row['method']} {host}"[:200],
                   f"{status} ({scope if allow else '-'})")
        except Exception:
            pass
        fut = self._waiters.get(approval_id)
        if fut and not fut.done():
            fut.set_result((allow, scope if allow else None))
        row = self.db.get("approvals", approval_id)
        self.bus.publish("approval", approval=row)
        return row

    def expire(self, approval_id: int) -> None:
        row = self.db.get("approvals", approval_id)
        if row is None or row["status"] != "pending":
            return
        self.db.update("approvals", approval_id, status="expired", decided=self.db.clock.now())
        fut = self._waiters.pop(approval_id, None)
        if fut and not fut.done():
            fut.set_result((False, None))
        self.bus.publish("approval", approval=self.db.get("approvals", approval_id))

    def find_pending(self, action: Action, thread_id: int | None) -> dict | None:
        """The same request (same target and content, same conversation) already waiting for the user."""
        for row in self.db.all("SELECT * FROM approvals WHERE status='pending' AND connector=? AND method=? "
                               "AND target=? AND thread_id IS ?",
                               (action.connector, action.method, action.target, thread_id)):
            if action.source and row["run_id"] != action.run_id:
                continue  # parallel workflow nodes each need their own decision and waiter
            if row["params"] == action.params:
                return row
        return None

    def expire_run(self, run_id: str) -> None:
        for row in self.db.all("SELECT id FROM approvals WHERE run_id=? AND status='pending'", (run_id,)):
            self.db.update("approvals", row["id"], status="expired", decided=self.db.clock.now())
            fut = self._waiters.pop(row["id"], None)
            if fut and not fut.done():
                fut.set_result((False, None))
            self.bus.publish("approval", approval=self.db.get("approvals", row["id"]))

    # -- credential surrogates -------------------------------------------------
    @staticmethod
    def surrogate(name: str) -> str:
        return "wsp_sur_" + hashlib.sha256(("wisp:" + name).encode()).hexdigest()[:16]

    def referenced_secrets(self, *texts: str) -> list[str]:
        names = {self.surrogate(s["name"]): s["name"] for s in self.db.all("SELECT name FROM secrets")}
        found = {names[m] for t in texts for m in SURROGATE_RE.findall(t or "") if m in names}
        return sorted(found)

    def redact_secrets(self, text: str) -> str:
        """Responses can echo credentials back (e.g. a header-echo endpoint); never hand them to the model."""
        for s in self.db.all("SELECT name, value FROM secrets"):
            v = s["value"]
            if not v or len(v) < 4:
                continue
            forms = {v, json.dumps(v)[1:-1], quote_plus(v), quote_plus(v, safe="/")}
            forms |= {quote(v, safe=safe) for safe in ("", "/", "/+", "/:+", "/:@+", "~", "/~")}
            for form in sorted(forms, key=len, reverse=True):
                text = text.replace(form, f"[credential {s['name']} redacted]")
        return text

    def inject_credentials(self, text: str, host: str) -> str:
        """Swap surrogate tokens for real secrets at the network boundary.

        A secret bound to a host is only ever released to that host, so a prompt-injected
        agent can't exfiltrate it by sending the surrogate somewhere else.
        """
        secrets = {self.surrogate(s["name"]): s for s in self.db.all("SELECT * FROM secrets")}

        def swap(m: re.Match) -> str:
            s = secrets.get(m.group(0))
            if s is None:
                return m.group(0)
            if s["host"] and s["host"].lower() != host.lower().rstrip("."):
                raise PermissionError(f"secret '{s['name']}' may only be sent to {s['host']}")
            return s["value"]

        return SURROGATE_RE.sub(swap, text)


def _resolve(host: str) -> list[str]:
    return sorted({info[4][0] for info in socket.getaddrinfo(host, None)})
