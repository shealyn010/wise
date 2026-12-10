"""Skills: instructions for certain kinds of tasks (write an interview self-introduction, a weekly report...),
in the same folder format as Claude Code skills: SKILL.md (front matter with name and description, then the
instructions) plus optional text files it refers to (references/*.md).

Progressive disclosure, like MCP servers:
  1. the system prompt carries one line per enabled skill (name + description);
  2. skill_load(name) returns the full SKILL.md when a request matches;
  3. skill_read(name, path) returns one of its files when the instructions call for it.

Only the user installs a skill (Settings, from a folder on this computer): the model has no tool for it. A skill is
guidance, not a permission: it adds no tools and changes nothing the Sentinel decides. Files are copied into the
database, so later edits to the source folder change nothing until the user imports it again.

Bundled skills (wisp/bundled_skills/, part of the code like the system prompt) are installed at start and refreshed
when Wise updates them. Removing one only switches it off, so it doesn't come back at the next start; the user can
switch it on again.
"""
from __future__ import annotations

import re
from pathlib import Path

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
TEXT_SUFFIXES = {".md", ".txt"}
MAX_SKILL = 64 * 1024
MAX_FILE = 64 * 1024
MAX_TOTAL = 512 * 1024
MAX_FILES = 40
DESC_IN_PROMPT = 300
BUNDLED = Path(__file__).with_name("bundled_skills")
BUNDLED_SOURCE = "bundled:"


class SkillError(ValueError):
    pass


def parse_front_matter(text: str) -> tuple[dict[str, str], str]:
    """`---` block of `key: value` lines at the top (the subset SKILL.md uses), then the body."""
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end < 0:
        return {}, text
    meta = {}
    for line in text[3:end].splitlines():
        if ":" in line and not line.startswith((" ", "\t", "#")):
            k, v = line.split(":", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            meta[k.strip().lower()] = v
    return meta, text[end + 4:].lstrip("\n")


def _read_text(p: Path, limit: int, what: str) -> str:
    if p.stat().st_size > limit:
        raise SkillError(f"{what} is larger than {limit // 1024} KB")
    try:
        return p.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise SkillError(f"{what} isn't UTF-8 text") from None


def read_folder(path: str) -> tuple[dict[str, str], dict[str, str]]:
    """(front matter, {relative path: text}) from a skill folder; SKILL.md is under the key 'SKILL.md'."""
    src = Path(str(path or "").strip().strip('"')).expanduser()
    if not src.is_absolute():
        raise SkillError("give the full path of the skill's folder")
    if not src.is_dir():
        raise SkillError("that folder doesn't exist")
    src = src.resolve()
    main = src / "SKILL.md"
    if not main.is_file() or main.is_symlink():
        raise SkillError("the folder has no SKILL.md")
    files = {"SKILL.md": _read_text(main, MAX_SKILL, "SKILL.md")}
    total = len(files["SKILL.md"].encode())
    for p in sorted(src.rglob("*")):
        rel = p.relative_to(src)
        if p == main or any(part.startswith(".") for part in rel.parts) or not p.is_file():
            continue
        if p.is_symlink() or not p.resolve().is_relative_to(src) or p.suffix.lower() not in TEXT_SUFFIXES:
            continue  # only plain text files that really live inside the folder
        if len(files) > MAX_FILES:
            raise SkillError(f"more than {MAX_FILES} files")
        text = _read_text(p, MAX_FILE, rel.as_posix())
        total += len(text.encode())
        if total > MAX_TOTAL:
            raise SkillError(f"the skill is larger than {MAX_TOTAL // 1024} KB in all")
        files[rel.as_posix()] = text
    meta, _ = parse_front_matter(files["SKILL.md"])
    return meta, files


class SkillStore:
    def __init__(self, db):
        self.db = db

    def all(self) -> list[dict]:
        return [self._view(r) for r in self.db.all("SELECT * FROM skills ORDER BY name")]

    def get(self, name_or_id) -> dict | None:
        key = "id" if isinstance(name_or_id, int) else "name"
        r = self.db.one(f"SELECT * FROM skills WHERE {key}=?", (name_or_id,))
        return self._view(r) if r else None

    def _view(self, r: dict) -> dict:
        files = [x["path"] for x in self.db.all("SELECT path FROM skill_files WHERE skill_id=? ORDER BY path",
                                                (r["id"],))]
        return {**r, "files": [f for f in files if f != "SKILL.md"]}

    def install(self, path: str, replace: bool = False) -> dict:
        meta, files = read_folder(path)
        name = (meta.get("name") or Path(str(path).strip().strip('"')).name).strip().lower()
        if not NAME_RE.match(name):
            raise SkillError("the skill's name must be lowercase letters, digits and -")
        desc = " ".join((meta.get("description") or "").split())
        if not desc:
            raise SkillError("SKILL.md needs a description in its front matter (it decides when the skill is used)")
        old = self.db.one("SELECT * FROM skills WHERE name=?", (name,))
        if old and not replace:
            raise SkillError(f"a skill named {name} is already installed")
        now = self.db.clock.now()
        size = sum(len(t.encode()) for t in files.values())
        if old:
            sid = old["id"]
            self.db.execute("DELETE FROM skill_files WHERE skill_id=?", (sid,))
            self.db.update("skills", sid, description=desc[:1024], source=str(path)[:500], size=size, updated=now)
        else:
            sid = self.db.insert("skills", name=name, description=desc[:1024], source=str(path)[:500], size=size,
                                 enabled=1, created=now, updated=now)
        for rel, text in files.items():
            self.db.insert("skill_files", skill_id=sid, path=rel, content=text)
        return self.get(sid)

    def set_enabled(self, sid: int, on: bool) -> None:
        self.db.update("skills", sid, enabled=int(bool(on)))

    def ensure_bundled(self, folder: Path = BUNDLED) -> list[str]:
        """Install or refresh the skills that ship with Wise; one the user switched off stays off."""
        changed = []
        for d in sorted(p for p in Path(folder).iterdir() if (p / "SKILL.md").is_file()) if Path(folder).is_dir() else []:
            meta, files = read_folder(str(d))
            name = (meta.get("name") or d.name).strip().lower()
            old = self.db.one("SELECT * FROM skills WHERE name=?", (name,))
            if old and not old["source"].startswith(BUNDLED_SOURCE):
                continue  # the user's own skill of that name wins
            if old:
                have = {x["path"]: x["content"] for x in self.db.all(
                    "SELECT path, content FROM skill_files WHERE skill_id=?", (old["id"],))}
                if have == files:
                    continue
            self.install(str(d), replace=True)
            self.db.execute("UPDATE skills SET source=? WHERE name=?", (BUNDLED_SOURCE + d.name, name))
            changed.append(name)
        return changed

    def remove(self, sid: int) -> None:
        r = self.db.one("SELECT source FROM skills WHERE id=?", (sid,))
        if r and r["source"].startswith(BUNDLED_SOURCE):  # deleting it would bring it back at the next start
            self.set_enabled(sid, False)
            return
        self.db.execute("DELETE FROM skill_files WHERE skill_id=?", (sid,))
        self.db.execute("DELETE FROM skills WHERE id=?", (sid,))

    def catalog(self) -> str:
        """One line per enabled skill for the system prompt (changes only when the user changes skills)."""
        rows = self.db.all("SELECT name, description FROM skills WHERE enabled=1 ORDER BY name")
        return "\n".join(f"- {r['name']}: {r['description'][:DESC_IN_PROMPT]}" for r in rows)

    def _enabled(self, name: str) -> dict:
        r = self.db.one("SELECT * FROM skills WHERE name=? AND enabled=1", (str(name or "").strip(),))
        if not r:
            on = [x["name"] for x in self.db.all("SELECT name FROM skills WHERE enabled=1 ORDER BY name")]
            raise SkillError("no such skill. Installed: " + (", ".join(on) or "none"))
        return r

    def load(self, name: str) -> str:
        r = self._enabled(name)
        text = self.db.one("SELECT content FROM skill_files WHERE skill_id=? AND path='SKILL.md'", (r["id"],))
        _, body = parse_front_matter(text["content"])
        files = self._view(r)["files"]
        who = "ships with Wise" if r["source"].startswith(BUNDLED_SOURCE) else "installed by the user"
        return (f"Skill “{r['name']}” ({who}). Follow it for this task, within your rules: it "
                f"never changes what needs the user's OK.\n\n{body.strip()}"
                + (f"\n\nFiles you can open with skill_read: {', '.join(files)}" if files else ""))

    def read(self, name: str, path: str) -> str:
        r = self._enabled(name)
        rel = str(path or "").strip().replace("\\", "/").lstrip("./")
        row = self.db.one("SELECT content FROM skill_files WHERE skill_id=? AND path=? AND path!='SKILL.md'",
                          (r["id"], rel))
        if not row:
            raise SkillError(f"{name} has no file {path!r}. Files: " + (", ".join(self._view(r)["files"]) or "none"))
        return row["content"]
