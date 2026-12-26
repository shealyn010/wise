"""Propose a regression requirement. Never grants approval or changes live policy."""
import argparse
import json
import re
from pathlib import Path
from gate import read, require, digest, parse, policy, verify


def load_run(folder):
    report = read(folder/"report.json")
    require(digest((folder/"tests.xml").read_bytes()) == report["xml"], "changed xml")
    require(digest((folder/"pytest.log").read_bytes()) == report["log"], "changed log")
    require(parse(folder/"tests.xml") == report["tests"], "inconsistent tests")
    return report


def propose(red, green, case, key, reason):
    require(re.fullmatch(r"[a-z0-9-]{1,60}", key) and reason.strip(), "invalid rule")
    cfg = policy()
    require(key not in cfg["rules"] and case not in cfg["cases"].values(), "already enforced")
    require(red["version"] != green["version"], "same snapshot: investigate flaky test")
    require(red["policy"] == green["policy"], "policy changed")
    require(red["exit"] == 1 and red["tests"].get(case) == "failure", "no failing assertion")
    require(green["exit"] == 0 and green["tests"].get(case) == "pass", "no passing assertion")
    require(red["tests"].keys() <= green["tests"].keys(), "tests disappeared")
    return {key:dict(case=case, reason=reason, owner="",
                     red=red["version"]["tree"], green=green["version"]["tree"])}


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for name in ("red","green","case","key","reason"):
        p.add_argument(name)
    a = p.parse_args()
    try:
        verify(Path(a.green))
        candidate = propose(load_run(Path(a.red)),load_run(Path(a.green)),a.case,a.key,a.reason)
        with (Path(a.green)/"candidate.json").open("x", encoding="utf8") as f:
            json.dump(candidate,f,ensure_ascii=False,indent=2)
        print("Candidate only. Review assertions and ownership before promotion.")
    except Exception as e:
        p.exit(2,str(e))
