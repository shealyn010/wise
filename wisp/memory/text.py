"""Text helpers shared by the memory gate and recall. Chinese has no spaces, so "words" are characters and
character pairs; Latin words are lowercased tokens. Small on purpose: no tokenizer dependency."""
from __future__ import annotations

import re

LATIN = re.compile(r"[A-Za-z][A-Za-z0-9_.+\-@]*[A-Za-z0-9]|\d+")
CJK = re.compile(r"[㐀-鿿]")
# Characters too common to say anything about meaning (function words).
FILLER = set("的了是我你他她它在吗呢吧啊呀和与及就也都还很要会把被给让对这那个一有没不过")
# Text the user is quoting from someone else is not the user's own words: “…” "…" 「…」 ‘…’ '…'.
QUOTED = re.compile(r"“[^”]*”|\"[^\"]*\"|「[^」]*」|『[^』]*』|‘[^’]*’")


def own_words(text: str) -> str:
    """The user's message without what they quote from others."""
    return QUOTED.sub(" ", text or "")


def latin(text: str) -> set[str]:
    return {w.lower() for w in LATIN.findall(text or "") if len(w) >= 3 or w.isdigit()}


def chars(text: str) -> set[str]:
    return {c for c in CJK.findall(text or "") if c not in FILLER}


def grams(text: str) -> list[str]:
    """Terms for ranking: CJK character pairs (and single characters) plus Latin words."""
    out: list[str] = []
    for run in re.findall(r"[㐀-鿿]+", text or ""):
        out.extend(c for c in run if c not in FILLER)
        out.extend(run[i:i + 2] for i in range(len(run) - 1))
    out.extend(latin(text))
    return out


def stem(word: str) -> str:
    """Crude English stem: the first five letters (prefer / prefers / preferred meet)."""
    return word.lower()[:5]


def strict(text: str) -> set[str]:
    """Latin tokens that name something and must appear literally to count: anything with a digit, @ or a
    capital inside it (EvilAir, iPhone15, a@b.c). Ordinary words are matched by stem instead."""
    return {w for w in LATIN.findall(text or "")
            if any(ch.isdigit() for ch in w) or "@" in w or any(ch.isupper() for ch in w[1:])}


def coverage(claim: str, source: str) -> float:
    """How much of claim is found in source: share of claim's meaningful characters and Latin words present
    (Latin words by stem)."""
    c, s = chars(claim), chars(source)
    lw = latin(claim)
    ls = {stem(w) for w in LATIN.findall(source or "")}
    total = len(c) + len(lw)
    if not total:
        return 0.0
    return (len(c & s) + sum(stem(w) in ls for w in lw)) / total
