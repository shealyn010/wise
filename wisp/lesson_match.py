"""How well a lesson fits a request (used by experience.py: retrieve).

A lesson's trigger is written by the model in its own abstract words ("会议时长统计 暂定会议 待定事项 汇总求和"), the
user asks in a few everyday ones ("下周的会议加起来要多少时间？"). Sharing 30% of a long trigger is then out of reach:
of 28 lessons a real model wrote, no similar request found one. Two things fix that without a second model:

- a lesson keeps the request it came from (`asked`), so a request is compared with a request: same length, same kind
  of words;
- coverage runs the other way too: how much of the short request is in the trigger, not only how much of the long
  trigger is in the request.

Words about the same thing are not enough ("帮我约个会议" / "开会要多久"), so what the request asks FOR (count, list,
arrange, ...) is compared as well: agreeing adds to the score, two different things never match ("把会议改到周四"
has only 会议 left to compare, which would otherwise be a full match). The words of asking are then
left out of the comparison of topics, where they would make any two requests look alike.

Numbers were chosen on the development set only (evals/lessons/retrieval.py). What this can't do: a request with no
word in common ("算算我最近的开销" for a lesson about 打车花费) is not found; that takes embeddings, or words the model
adds when it writes the lesson.
"""
from __future__ import annotations

import re
from functools import lru_cache

from .memory.text import grams

FIT = 0.45  # a lesson scoring less is not shown
AGREE = 0.25  # both ask for the same kind of thing
LONG = 600  # characters: beyond this it isn't a request but a conversation (the look-back), and nothing here fits it

ASKS_FOR = {k: re.compile(v, re.I) for k, v in {
    "count": r"多少|几个|几天|多久|多长|时长|总共|一共|合计|加起来|总数|统计|算[一下算]|汇总|花费|花了|开销|"
             r"\bhow (many|much|long)\b|\btotal\b",
    "list": r"哪些|哪几|列[出给一]|有什么|有没有|清单|\blist\b|\bshow\b",
    "arrange": r"约[一个]|新建|创建|建[个一]|加[个一]|预订|订[个一张]|提醒|叫我|记[一下]|写[一个首封句]|叫个|"
               r"\b(remind|create|book|add|write)\b",
    "change": r"改到|改成|取消|删|推迟|换成|\b(change|cancel|delete|move)\b",
    "choose": r"推荐|去哪|哪[家款个]|合适|好吃|对比|比较|\b(compare|which|recommend)\b|\bshould i\b",
    "rewrite": r"翻译|翻成|用中文|用英文|总结|概括|整理|润色|\b(translate|summar\w*)\b",
    "how": r"怎么[^样说]|如何|\bhow (do|to|can)\b|\bcan i do\b"}.items()}
# How anything is asked, whatever it is about.
FILLER = re.compile(
    r"帮我|给我|替我|麻烦|请你?|一下|看看|看下|查查|想要?|我|你|的|了|吗|呢|吧|把|要|有|是|今天|明天|昨天|后天|今晚|"
    r"(这|下|上|本)(个?月|周|礼拜|星期)|周[一二三四五六日末]|最近|现在|每天|多少|几[个天点封场]?|多久|多长时间|哪些|"
    r"哪[个家款]|什么|怎么样?|如何|一共|总共|一个|这[个份段篇只]|那[个份段篇只]|"
    r"\b(the|a|an|me|my|for|these|this|that|what|which|how|can|could|please|is|are|to|of|in|on|i|do|should)\b", re.I)


@lru_cache(maxsize=512)
def asks_for(text: str) -> frozenset[str]:
    return frozenset(k for k, r in ASKS_FOR.items() if r.search(text))


@lru_cache(maxsize=512)
def topic(text: str) -> frozenset[str]:
    """Characters, character pairs and words that say what a request is about."""
    text = text.lower()
    for r in (*ASKS_FOR.values(), FILLER):
        text = r.sub(" ", text)
    return frozenset(grams(text))


@lru_cache(maxsize=512)
def pairs(text: str) -> frozenset[str]:
    return frozenset(grams(text.lower(), singles=False))


def fit(request: str, asked: str, trigger: str) -> float:
    """0 when they share nothing, FIT or more when the lesson is worth showing."""
    if len(request) > LONG:
        return 0.0  # also keeps whole chats out of the caches
    about, was = topic(request), topic(asked)
    if not about:
        return 0.0  # "看一下", "多少": nothing to go by
    alike = 2 * len(about & was) / (len(about) + len(was))
    words = {g for g in about if len(g) > 1}
    covered = len(words & (pairs(trigger) | {g for g in was if len(g) > 1})) / len(words) if words else 0.0
    score = max(alike, covered)
    want, wanted = asks_for(request), asks_for(asked)
    if not score or (want and wanted and not want & wanted):
        return 0.0
    return score + (AGREE if want & wanted else 0.0)
