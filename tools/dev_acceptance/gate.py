"""Run pytest for one Git working tree. Evidence stays outside the repository."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

CORE = {"normal", "boundary", "error"}
POLICY = Path("acceptance.json")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def git(*args):
    return subprocess.check_output(["git", *args])


def digest(data):
    return hashlib.sha256(data).hexdigest()


def snapshot():
    require(not git("rev-parse", "--show-prefix").strip(), "run at Git root")
    head = git("rev-parse", "HEAD").decode().strip()
    paths = git("ls-files", "-z", "--cached", "--others", "--exclude-standard")
    h = hashlib.sha256(git("ls-files", "-s", "-z"))
    for name in sorted(set(paths.split(b"\0")) - {b""}):
        p = Path(os.fsdecode(name))
        h.update(name + b"\0")
        if p.is_symlink():
            raise ValueError("symlink requires separate review: " + str(p))
        if p.exists():
            require(p.is_file(), "unsupported submodule: " + str(p))
            h.update(str(p.stat().st_mode).encode())
            with p.open("rb") as f:
                for chunk in iter(lambda: f.read(262144), b""):
                    h.update(chunk)
        else:
            h.update(b"deleted")
        h.update(b"\0")
    return {"head": head, "tree": h.hexdigest()}


def unique(pairs):
    d = {}
    for k, v in pairs:
        require(k not in d, "duplicate key: " + k)
        d[k] = v
    return d


def read(p):
    return json.loads(p.read_text(encoding="utf-8-sig"), object_pairs_hook=unique)


def policy():
    cfg = read(POLICY)
    require(set(cfg) == {"cases", "timeout", "rules"}, "invalid policy fields")
    cases = cfg["cases"]
    require(isinstance(cases, dict) and CORE <= cases.keys(), "need normal, boundary, error")
    require(type(cfg["timeout"]) is int and 1 <= cfg["timeout"] <= 1800, "invalid timeout")
    require(isinstance(cfg["rules"], dict), "rules must be a map")
    for key, r in cfg["rules"].items():
        require(key.strip() and set(r) == {"case", "reason", "owner", "red", "green"}, "bad rule")
        require(all(isinstance(x, str) and x.strip() for x in r.values()), "empty rule field")
        require("regression/"+key not in cases, "rule collision")
        cases["regression/"+key] = r["case"]
    require(all(k.strip() and isinstance(v, str) and v.strip() for k,v in cases.items()), "empty case")
    require(len(set(cases.values())) == len(cases), "use distinct case IDs")
    return cfg


def parse(path):
    cases = {}
    for c in ET.parse(path).iter("testcase"):
        key = c.attrib["classname"] + "::" + c.attrib["name"]
        require(key not in cases, "duplicate JUnit ID: "+key)
        cases[key] = next((x for x in ("error","failure","skipped") if c.find(x) is not None), "pass")
    require(cases, "zero tests")
    return cases


def verdict(report, cfg):
    require(report["version"] == snapshot(), "stale evidence: rerun")
    require(report["policy"] == digest(POLICY.read_bytes()), "policy changed")
    return (report["exit"] == 0 and bool(report["tests"]) and
            all(v == "pass" for v in report["tests"].values()) and
            all(report["tests"].get(t) == "pass" for t in cfg["cases"].values()))


def enforce_base(base, cfg):
    if not base:
        return
    require(len(base) in (40,64) and all(c in '0123456789abcdef' for c in base), 'use full base SHA')
    if not git("ls-tree", base, "--", str(POLICY)).strip():
        return
    previous = json.loads(git("show",base+":acceptance.json").decode("utf-8-sig"), object_pairs_hook=unique)
    for kind in ("cases","rules"):
        for key, value in previous[kind].items():
            require(cfg[kind].get(key) == value, "protected requirement changed: "+key)


def run(base=None):
    cfg = policy()
    before = snapshot()
    enforce_base(base, cfg)
    work = Path(tempfile.mkdtemp(prefix="dev-acceptance-")).resolve()
    require(not work.is_relative_to(Path.cwd().resolve()), "use external TEMP")
    xml, log = work/"tests.xml", work/"pytest.log"
    cmd = [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
           "--junitxml="+str(xml)]
    print("Evidence:", work, flush=True)
    with log.open("wb") as out:
        try:
            code = subprocess.run(cmd, stdout=out, stderr=subprocess.STDOUT,
                                  timeout=cfg["timeout"]).returncode
        except subprocess.TimeoutExpired:
            print("BLOCKED timeout")
            return 1
    print("pytest exit:", code)
    tests = parse(xml)
    report = dict(version=before, policy=digest(POLICY.read_bytes()), command=cmd,
                  exit=code, tests=tests, xml=digest(xml.read_bytes()), log=digest(log.read_bytes()))
    (work/"report.json").write_text(json.dumps(report, indent=2), encoding="utf8")
    for label, t in cfg["cases"].items():
        print(label, t, tests.get(t, "MISSING"))
    if verdict(report, cfg):
        print("READY FOR HUMAN REVIEW")
        return 0
    print("BLOCKED")
    return 1


def verify(folder):
    report = read(folder/"report.json")
    for name, key in [("tests.xml","xml"),("pytest.log","log")]:
        require(digest((folder/name).read_bytes()) == report[key], "evidence changed")
    require(parse(folder/"tests.xml") == report["tests"], "inconsistent evidence")
    require(verdict(report, policy()), "not ready")
    print("Evidence matches current tree. Human review still required.")
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify", type=Path, help="previous evidence directory")
    parser.add_argument("--base", help="protect existing checks from a full base SHA")
    args = parser.parse_args()
    if args.verify and args.base:
        parser.error("use --base for a fresh run")
    try:
        return verify(args.verify) if args.verify else run(args.base)
    except (ValueError, KeyError, TypeError, AttributeError, OSError, ET.ParseError,
            subprocess.CalledProcessError) as e:
        print("INCOMPLETE:", e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
