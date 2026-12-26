"""The long-term memory store: the ONLY code that reads or writes the memories tables.

Why one module: every query must carry the namespace (ns). Today Wise has one user, ns "local:default"; an agent
that serves many users or tenants would use e.g. "tenant:user:agent". If any module could query the table, one
forgotten `WHERE ns=?` would leak one user's memory into another's prompt (the MINJA setting). So the namespace is
bound when the store is made and every method adds it; tests/test_architecture.py fails if other code touches
the tables.

Every change is an event (memory_events): added / rejected / candidate / confirmed / superseded / deleted /
injected, with the run and the reason, so what the agent believes can always be traced back and audited.

Deleting is for real: the content is erased and only a tombstone stays: the id, the time and FINGERPRINTS of what
was forgotten (length + hash of the normalized text, text.fingerprint), never the text itself. The gate checks new
proposals against them, so "forget X" can't come back through a later extraction. Forgetting reaches every status
(active, waiting, archived, replaced). Events and logs never carry a deleted memory's text, and a rejected
proposal that looked like a credential is logged without its content.

user.md stays as a human-editable VIEW of the active memories: written from the table after every change; when
the user edits the file (or the Settings page writes it), reconcile() takes their version as the truth.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .gate import Verdict, clean_keys, is_secret
from .text import fingerprint, squeeze

DEFAULT_NS = "local:default"
KINDS = ("profile", "preference", "fact", "episode")
HEADER = "# About my user\n"


class MemoryStore:
    def __init__(self, db, ns: str = DEFAULT_NS, file: Path | None = None):
        self.db, self.ns, self.file = db, ns, file

    # -- events ------------------------------------------------------------------------------------------
    def event(self, action: str, memory_id: int | None = None, run_id: str | None = None, **detail: Any) -> None:
        self.db.insert("memory_events", ns=self.ns, memory_id=memory_id, action=action, run_id=run_id,
                       detail=json.dumps(detail, ensure_ascii=False), ts=self.db.clock.now())

    def events(self, limit: int = 200, memory_id: int | None = None) -> list[dict]:
        if memory_id is not None:
            return self.db.all("SELECT * FROM memory_events WHERE ns=? AND memory_id=? ORDER BY id DESC LIMIT ?",
                               (self.ns, memory_id, limit))
        return self.db.all("SELECT * FROM memory_events WHERE ns=? ORDER BY id DESC LIMIT ?", (self.ns, limit))

    # -- reads -------------------------------------------------------------------------------------------
    def get(self, memory_id: int) -> dict | None:
        return self.db.one("SELECT * FROM memories WHERE ns=? AND id=?", (self.ns, memory_id))

    def list(self, status: str = "active") -> list[dict]:
        return self.db.all("SELECT * FROM memories WHERE ns=? AND status=? ORDER BY id", (self.ns, status))

    def active(self) -> list[dict]:
        return self.list("active")

    def candidates(self) -> list[dict]:
        return self.list("candidate")

    def forgotten_terms(self) -> list[str]:
        """Fingerprints (text.fingerprint) of everything the user had forgotten."""
        rows = self.db.all("SELECT forget_terms FROM memories WHERE ns=? AND status='deleted' AND forget_terms!=''",
                           (self.ns,))
        return sorted({t for r in rows for t in r["forget_terms"].split("\n") if ":" in t})

    def find(self, content: str) -> dict | None:
        return self.db.one("SELECT * FROM memories WHERE ns=? AND status IN ('active','candidate') AND content=?",
                           (self.ns, content.strip()))

    # -- writes ------------------------------------------------------------------------------------------
    def apply(self, content: str, verdict: Verdict, kind: str = "fact", source_thread: int | None = None,
              source_msgs: list[int] = (), replaces: list[int] = (), run_id: str | None = None,
              keys=()) -> int | None:
        """Store a proposal the gate has judged. Returns the id, or None when rejected or already known.
        `keys`: the model's search words for it (gate.clean_keys). A memory from outside content gets none: words
        written under an email's influence could make it surface for every request."""
        content = " ".join((content or "").split())  # one line: a line break would split it in user.md
        if verdict.status == "reject":
            self.event("rejected", run_id=run_id, reason=verdict.reason,
                       content="[withheld: looked like a credential]" if is_secret(content) else content[:200],
                       source_thread=source_thread)
            return None
        if self.find(content):
            return None
        now = self.db.clock.now()
        kind = kind if kind in KINDS else "fact"
        search_keys = "" if verdict.trust == "outside" else clean_keys(keys, self.forgotten_terms())
        mid = self.db.insert("memories", ns=self.ns, kind=kind, content=content, status=verdict.status,
                             trust=verdict.trust, source_thread=source_thread, search_keys=search_keys,
                             source_msgs=json.dumps(list(source_msgs)), reason=verdict.reason,
                             created=now, updated=now)
        self.event("added" if verdict.status == "active" else "candidate", mid, run_id, trust=verdict.trust,
                   reason=verdict.reason, source_thread=source_thread, source_msgs=list(source_msgs))
        if verdict.status == "active":
            for old in replaces:
                if self.may_replace(int(old), content, kind, alone=len(replaces) == 1):
                    self.supersede(int(old), mid, run_id)
                else:
                    self.event("replace_refused", int(old), run_id, by=mid)
        return mid

    def may_replace(self, old_id: int, new_content: str, kind: str = "fact", alone: bool = True) -> bool:
        """The model names what a new fact replaces; it can't use that to wipe unrelated memories. Allowed when
        they share a meaningful word (喜欢喝冰美式 -> 现在喝热拿铁 share 喝), or, for updates that share none
        (在杭州做产品经理 -> 已搬到上海), when it is the one memory named and of the same kind. Replaced memories are
        kept as 'superseded' with the event, so a wrong replacement can be seen and undone."""
        from .text import chars, latin, stem
        old = self.get(old_id)
        if not old or old["status"] != "active":
            return False
        a, b = old["content"], new_content
        if chars(a) & chars(b) or {stem(w) for w in latin(a)} & {stem(w) for w in latin(b)}:
            return True
        return alone and old["kind"] == (kind if kind in KINDS else "fact")

    def supersede(self, old_id: int, new_id: int, run_id: str | None = None) -> bool:
        old = self.get(old_id)
        if not old or old["status"] != "active" or old_id == new_id:
            return False
        self.db.execute("UPDATE memories SET status='superseded', updated=? WHERE ns=? AND id=?",
                        (self.db.clock.now(), self.ns, old_id))
        self.db.execute("UPDATE memories SET supersedes=? WHERE ns=? AND id=?", (old_id, self.ns, new_id))
        self.event("superseded", old_id, run_id, by=new_id)
        return True

    def set_keys(self, memory_id: int, keys, run_id: str | None = None, **detail: Any) -> bool:
        """Search words for an existing memory (the nightly pass fills them in for memories that have none)."""
        row = self.get(memory_id)
        if not row or row["status"] not in ("active", "archived") or row["trust"] == "outside":
            return False
        cleaned = clean_keys(keys, self.forgotten_terms())
        if not cleaned:
            return False
        self.db.execute("UPDATE memories SET search_keys=?, updated=? WHERE ns=? AND id=?",
                        (cleaned, self.db.clock.now(), self.ns, memory_id))
        self.event("keys_set", memory_id, run_id, count=len(cleaned.split()), **detail)
        return True

    def confirm(self, memory_id: int) -> bool:
        """The user's OK on a candidate: it becomes active memory. An inference the user vouched for is theirs now
        (user_confirmed); something from outside content keeps saying so (trust never rises past its origin)."""
        row = self.get(memory_id)
        if not row or row["status"] != "candidate":
            return False
        trust = "outside" if row["trust"] == "outside" else "user_confirmed"
        self.db.execute("UPDATE memories SET status='active', trust=?, updated=? WHERE ns=? AND id=?",
                        (trust, self.db.clock.now(), self.ns, memory_id))
        self.event("confirmed", memory_id, was=row["trust"])
        return True

    def forget(self, query: str, run_id: str | None = None, terms: list[str] | None = None) -> list[int]:
        """Delete every memory, in any status, that mentions the query. "钢琴课，游泳课" forgets both topics;
        within one topic every part must match ("朵朵的钢琴课" forgets 朵朵's piano lessons, not 朵朵 herself).
        Compared normalized (spaces, width, case and zero-width characters don't matter). The content is erased;
        the tombstone keeps fingerprints of the topics so they can't sneak back in."""
        from .. import experience  # it imports this package
        groups = [g for g in ([[t] for t in terms] if terms else _topics(query)) if g]
        if not groups:
            return []
        rows = [r for r in self.db.all("SELECT * FROM memories WHERE ns=? AND status IN "
                                       "('active','candidate','archived','superseded')", (self.ns,))
                if any(all(squeeze(t) in squeeze(r["content"]) for t in g) for g in groups)]
        prints = "\n".join(p for p in (fingerprint("".join(g)) if len(g) == 1 else fingerprint(max(g, key=len))
                                       for g in groups) if p)
        trimmed = False
        for r in rows:
            rest = _without(r["content"], groups)
            if rest and r["status"] in ("active", "archived", "candidate"):
                # "女儿叫朵朵，今年6岁，每周三上钢琴课" + forget 钢琴课: the piano lessons go, the daughter stays
                # (a real model wrote it as one memory, and forgetting the lessons took her age with them).
                self.db.execute("UPDATE memories SET content=?, search_keys='', updated=? WHERE ns=? AND id=?",
                                (rest, self.db.clock.now(), self.ns, r["id"]))
                self.event("trimmed", r["id"], run_id, by="forget")
                trimmed = True
            else:
                self._erase(r, prints, run_id, by="forget")
        if trimmed or not rows:  # the tombstone (a trimmed memory isn't one): it won't be added back later
            now = self.db.clock.now()
            mid = self.db.insert("memories", ns=self.ns, kind="fact", content="", status="deleted", trust="user_said",
                                 forget_terms=prints, created=now, updated=now)
            self.event("deleted", mid, run_id, by="forget", nothing_stored=not rows)
        experience.forget_topics(self.db, groups)
        return [r["id"] for r in rows]

    def _erase(self, row: dict, prints: str, run_id: str | None, **detail: Any) -> None:
        self.db.execute("UPDATE memories SET status='deleted', content='', search_keys='', forget_terms=?, updated=? "
                        "WHERE ns=? AND id=?", (prints, self.db.clock.now(), self.ns, row["id"]))
        self.event("deleted", row["id"], run_id, was=row["status"], **detail)

    def delete(self, memory_id: int, by: str = "user") -> bool:
        """The user removed one memory (Settings) or discarded a waiting one: erased, and it stays gone."""
        row = self.get(memory_id)
        if not row or row["status"] not in ("active", "candidate", "archived", "superseded"):
            return False
        self._erase(row, fingerprint(row["content"]), None, by=by)
        self._forget_lessons([row])
        self.export()
        return True

    def _forget_lessons(self, gone: list[dict]) -> None:
        """What the user took out of memory must not come back through a lesson (wisp/experience.py)."""
        from .. import experience
        known = [r["content"] for r in self.active()]
        for r in gone:
            experience.forget_fact(self.db, r["content"], known)

    def touch(self, ids: list[int], run_id: str | None = None, **detail: Any) -> None:
        """These memories were put in front of the model."""
        if not ids:
            return
        now = self.db.clock.now()
        for i in ids:
            self.db.execute("UPDATE memories SET last_used=?, use_count=use_count+1 WHERE ns=? AND id=?",
                            (now, self.ns, i))
        self.event("injected", None, run_id, ids=list(ids), **detail)

    # -- the user.md view --------------------------------------------------------------------------------
    def meta(self, key: str, value: str | None = None) -> str | None:
        if value is not None:
            self.db.execute("INSERT OR REPLACE INTO memory_meta(ns, key, value) VALUES (?,?,?)", (self.ns, key, value))
            return value
        row = self.db.one("SELECT value FROM memory_meta WHERE ns=? AND key=?", (self.ns, key))
        return row["value"] if row else None

    def render(self) -> str:
        return HEADER + "".join(f"- {r['content']}\n" for r in self.active())

    def export(self) -> None:
        """Rewrite user.md from the table (atomic: write a temp file, then replace)."""
        if not self.file:
            return
        self.file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.file.with_suffix(".md.tmp")
        tmp.write_text(self.render(), encoding="utf-8")
        tmp.replace(self.file)
        self.meta("exported_mtime", str(self.file.stat().st_mtime))

    def sync_from_file(self) -> int:
        """At startup: take in user.md. First run: every line becomes a 'legacy' memory (written before memories
        had sources). Later: only when the file changed since the last export (the user edited it)."""
        if not self.file or not self.file.exists():
            return 0
        if self.meta("exported_mtime") is None:
            from .recall import PROFILE_TOKENS, tokens
            lines = _lines(self.file.read_text(encoding="utf-8"))
            # A small file was always in the prompt: keep it always-on (profile). A big one is what made every
            # request expensive: its lines become ordinary memories, recalled when relevant.
            kind = "profile" if sum(tokens(f"- [m0000] {x}") for x in lines) <= PROFILE_TOKENS else "fact"
            n = 0
            for line in lines:
                if not self.find(line):
                    self.apply(line, Verdict("active", "legacy", "imported from user.md"), kind=kind)
                    n += 1
            self.export()
            return n
        if str(self.file.stat().st_mtime) != self.meta("exported_mtime"):
            return self.reconcile(self.file.read_text(encoding="utf-8"))
        return 0

    def reconcile(self, text: str, run_id: str | None = None) -> int:
        """The user's own edit of user.md is the truth: new lines become memories they vouched for, removed lines
        are deleted (with a tombstone, so they don't come back). Returns the number of changes.
        Lines that are unchanged keep their memory, and with it its trust (saving the page as it is changes
        nothing). Lines matched by squeezed text, so re-spacing a line doesn't turn outside content into the user's."""
        lines = _lines(text)
        current = {squeeze(r["content"]): r for r in self.active()}
        keep = {squeeze(x) for x in lines}
        changes = 0
        for line in lines:
            if squeeze(line) not in current and not self.find(line):
                self.apply(line, Verdict("active", "user_confirmed", "written by the user in user.md"), run_id=run_id)
                changes += 1
        gone = [r for key, r in current.items() if key not in keep]
        for r in gone:
            self._erase(r, fingerprint(r["content"]), run_id, by="user edit of user.md")
        self._forget_lessons(gone)
        changes += len(gone)
        self.export()
        return changes

    def added_since(self, after_id: int, limit: int) -> list[dict]:
        return self.db.all("SELECT * FROM memories WHERE ns=? AND id>? AND status='active' ORDER BY id LIMIT ?",
                           (self.ns, after_id, limit))

    def last_id(self) -> int:
        return self.db.one("SELECT COALESCE(MAX(id), 0) m FROM memories WHERE ns=?", (self.ns,))["m"]

    def merge(self, older_id: int, newer_id: int, reason: str) -> bool:
        """`older` says the same as `newer`: keep the newer one."""
        if not self.supersede(older_id, newer_id):
            return False
        self.event("merged", older_id, into=newer_id, reason=reason)
        return True

    def archive_unused(self, before: float) -> list[int]:
        """Non-profile memories not shown since `before` (or never, and older than that) leave the prompt: archived,
        not deleted, so memory_search still finds them."""
        rows = self.db.all("SELECT id FROM memories WHERE ns=? AND status='active' AND kind!='profile' "
                           "AND COALESCE(last_used, created) < ?", (self.ns, before))
        now = self.db.clock.now()
        for r in rows:
            self.db.execute("UPDATE memories SET status='archived', updated=? WHERE ns=? AND id=?", (now, self.ns, r["id"]))
            self.event("archived", r["id"], unused_since=before)
        return [r["id"] for r in rows]

    def stats(self) -> dict:
        rows = self.db.all("SELECT status, trust, COUNT(*) n FROM memories WHERE ns=? GROUP BY status, trust",
                           (self.ns,))
        ev = self.db.all("SELECT action, COUNT(*) n FROM memory_events WHERE ns=? GROUP BY action", (self.ns,))
        rejected = self.db.all("SELECT json_extract(detail,'$.reason') reason, COUNT(*) n FROM memory_events "
                               "WHERE ns=? AND action='rejected' GROUP BY reason ORDER BY n DESC", (self.ns,))
        out: dict = {"by_status": {}, "by_trust": {}, "events": {e["action"]: e["n"] for e in ev},
                     "rejected_by_reason": {r["reason"]: r["n"] for r in rejected}}
        for r in rows:
            out["by_status"][r["status"]] = out["by_status"].get(r["status"], 0) + r["n"]
            if r["status"] == "active":
                out["by_trust"][r["trust"]] = out["by_trust"].get(r["trust"], 0) + r["n"]
        return out


def _lines(text: str) -> list[str]:
    out, seen = [], set()
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        line = line[2:].strip() if line[:2] in ("- ", "* ") else line
        if line and line not in seen:
            seen.add(line)
            out.append(line)
    return out


def _without(content: str, groups: list[list[str]]) -> str:
    """The content minus its clauses that mention a forgotten topic; "" when nothing meaningful is left."""
    import re
    from .text import chars
    clauses = [c for c in re.split(r"[，,；;。.！!？?、]+", content) if c.strip()]
    keep = [c.strip() for c in clauses if not any(all(squeeze(t) in squeeze(c) for t in g) for g in groups)]
    rest = "，".join(keep)
    return rest if len(keep) < len(clauses) and len(chars(rest)) >= 2 else ""


def _topics(query: str) -> list[list[str]]:
    """"钢琴课，游泳课" -> [[钢琴课], [游泳课]]; "朵朵的钢琴课" -> [[朵朵, 钢琴课]] (split on filler words)."""
    import re
    from .text import FILLER
    out = []
    for part in re.split(r"[,，、;；。/|]+|\band\b|和|还有|以及", query or ""):
        words = [w for w in re.split(r"[\s" + "".join(FILLER) + r"]+", part.strip()) if len(squeeze(w)) >= 2]
        if words:
            out.append(words)
    return out
