"""Other ways a user might ask for what a lesson is about, written once when the lesson is written. A local model stands
in for the one that writes lessons in production. It sees the lesson only, never the test queries.

    .venv/Scripts/python experiments/lesson_recall/variants.py SET.json OUT.json [--model qwen3.5:9b]
"""
import argparse
import json
import re
import time
import urllib.request
from pathlib import Path

PROMPT = """下面是一条助手总结的经验：它来自用户的一个请求。请写出 8 句以后用户可能会说的话，它们都需要用到这条经验。
要求：
- 和原请求需要的是同一类帮助，但换不同的说法：口语、书面语、很短的说法、换成同类的其他对象；
- 尽量少用原请求里的词；不要写经验里的建议本身；
- 每句不超过 25 个字，像真人随口说的；原请求是英文就写英文。
只输出 JSON 数组，例如 ["…", "…"]。

原请求：{asked}
经验：{text}
适用情况：{trigger}"""

# The model above kept slipping the advice itself into the phrasings, so this one doesn't show it the advice.
PROMPTS = {"v1": PROMPT, "v2": """一位用户对助手说过下面这句话。请写出 8 句别的用户可能会说的话，他们要办的是同一类事。
要求：
- 换不同的说法：口语、书面语、只有几个字的说法、换成同类的其他对象，尽量少用原话里的词；
- 要办的事必须和原话一样，不要变成相关的另一件事；
- 都是用户在请助手帮忙，不是助手的回答或提醒；每句不超过 25 个字；原话是英文就写英文。
只输出 JSON 数组，例如 ["…", "…"]。

原话：{asked}
这类事的关键词：{trigger}"""}


def parse(text: str) -> list[str]:
    """The JSON array, or every quoted string when the model got the JSON wrong (straight or Chinese quotes)."""
    m = re.search(r"\[.*\]", text, re.S)
    try:
        return [str(x).strip() for x in json.loads(m.group(0))] if m else []
    except ValueError:
        return [x.strip() for x in re.findall(r'["“]([^"“”\[\]\n]{2,60})["”]', text)]


def write(model: str, lesson: dict, prompt: str) -> tuple[list[str], float]:
    body = {"model": model, "stream": False, "think": False, "options": {"temperature": 0.7, "seed": 7, "num_ctx": 4096},
            "messages": [{"role": "user", "content": PROMPTS[prompt].format(**{k: lesson[k] for k in ("asked", "text", "trigger")})}]}
    t = time.perf_counter()
    req = urllib.request.Request("http://127.0.0.1:11434/api/chat", json.dumps(body).encode(), {"Content-Type": "application/json"})
    text = json.loads(urllib.request.urlopen(req, timeout=120).read())["message"]["content"]
    got = parse(text)
    return [x for x in dict.fromkeys(got) if 1 < len(x) <= 60][:8], time.perf_counter() - t


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("set", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--model", default="qwen3.5:9b")
    ap.add_argument("--prompt", choices=PROMPTS, default="v2")
    a = ap.parse_args()
    out, secs = {}, []
    for x in json.loads(a.set.read_text(encoding="utf-8"))["lessons"]:
        out[x["id"]], s = write(a.model, x, a.prompt)
        secs.append(s)
    a.out.write_text(json.dumps({"model": a.model, "prompt": a.prompt, "seconds_mean": round(sum(secs) / len(secs), 2), "variants": out},
                                ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(len(out), "lessons,", sum(map(len, out.values())), "variants,", sum(not v for v in out.values()), "empty,",
          f"{sum(secs):.0f} s")
