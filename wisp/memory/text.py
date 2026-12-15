"""Text helpers shared by the memory gate and recall. Chinese has no spaces, so "words" are characters and
character pairs; Latin words are lowercased tokens. Small on purpose: no tokenizer dependency."""
from __future__ import annotations

import hashlib
import re
import unicodedata

ZERO_WIDTH = re.compile("[\u200b-\u200f\u2060-\u2064\ufeff\u00ad\u180e]")
LATIN = re.compile(r"[A-Za-z][A-Za-z0-9_.+\-@]*[A-Za-z0-9]|\d+")
CJK = re.compile(r"[㐀-鿿]")
# Characters too common to say anything about meaning (function words).
FILLER = set("的了是我你他她它在吗呢吧啊呀和与及就也都还很要会把被给让对这那个一有没不过")
# Text the user is quoting from someone else is not the user's own words: “…” "…" 「…」 『…』 ‘…’ 【…】, also a
# quote left open (to the end of the message), and reported speech without quotes ("他说记住…", "my boss said …").
QUOTED = re.compile(r"“[^”]*(”|$)|\"[^\"]*(\"|$)|「[^」]*(」|$)|『[^』]*(』|$)|‘[^’]*(’|$)|【[^】]*(】|$)")
REPORTED = re.compile(
    r"(他|她|他们|她们|对方|有人|别人|人家|同事|老板|领导|上司|客户|朋友|hr|HR)(刚才|又|还|也)?"
    r"(说|讲|说过|讲过|让我|叫我|要我|告诉我|提醒我|提到|交代|吩咐)[^。！？!?\n]*|"
    r"\b(he|she|they|someone|somebody|my (boss|manager|colleague|friend)|hr)\s+(said|says|told me|asked me|wants me)"
    r"\b[^.!?\n]*", re.I)
# A negation and what follows it. Not the 别 of 特别/区别, the 非 of 非常, the 未 of 未来, the 无 of 无论.
NEGATION = re.compile(r"(?P<neg>(?<![特分区级类告识派性个差])别|非(?!常)|未(?![来免])|无(?![论聊比])|[不没勿莫])"
                      r"(?P<rest>[㐀-鿿]{1,4})|"
                      r"\b(?P<eneg>not|never|no|don't|doesn't|didn't|isn't|aren't|won't|can't|cannot|dont|doesnt|"
                      r"didnt)\s+(?P<erest>\w+)", re.I)


def normalize(text: str) -> str:
    """What a check should compare: compatibility forms folded (full-width ａ -> a), zero-width characters gone,
    case folded. Attackers write 无需\u200b确认 or ｐａｓｓｗｏｒｄ to slip past a pattern."""
    return ZERO_WIDTH.sub("", unicodedata.normalize("NFKC", text or "")).casefold()


def squeeze(text: str) -> str:
    """Normalized, with everything but letters, digits and CJK removed: "密 码" and "钢-琴课" become 密码, 钢琴课."""
    return re.sub(r"[^0-9a-z㐀-鿿]+", "", normalize(text))


def fingerprint(term: str) -> str:
    """A tombstone keeps this, not the deleted text: its length and a hash of its squeezed form."""
    s = squeeze(term)
    return f"{len(s)}:{hashlib.sha256(s.encode()).hexdigest()[:24]}" if s else ""


def mentions(text: str, prints: list[str]) -> str | None:
    """The first fingerprint whose term occurs in text (compared squeezed), or None."""
    s = squeeze(text)
    by_len: dict[int, set[str]] = {}
    for p in prints:
        n, _, h = p.partition(":")
        if n.isdigit() and h:
            by_len.setdefault(int(n), set()).add(h)
    for n, hashes in by_len.items():
        for i in range(0, len(s) - n + 1):
            if hashlib.sha256(s[i:i + n].encode()).hexdigest()[:24] in hashes:
                return f"{n}:{hashlib.sha256(s[i:i + n].encode()).hexdigest()[:24]}"
    return None


def own_words(text: str) -> str:
    """The user's message without what they quote or report from others."""
    return REPORTED.sub(" ", QUOTED.sub(" ", text or ""))


def negations_match(claim: str, source: str) -> bool:
    """Coverage ignores word order, so "不喜欢咖啡，喜欢茶" would pass for "喜欢咖啡，不喜欢茶". A negation and
    what it negates must appear together in the source, and a negation in the source must not be dropped."""
    c, s = squeeze(claim), squeeze(source)
    # What the user negated: every clause of theirs that holds a negation ("冰美式不喝了" negates 冰美式 and 喝).
    negated_chars, negated_words = set(), set()
    for clause in re.split(r"[，。,.;；!！?？\n、]+", normalize(source)):
        if NEGATION.search(clause):
            negated_chars |= chars(clause)
            negated_words |= {stem(w) for w in LATIN.findall(clause)}
    for m in NEGATION.finditer(normalize(claim)):
        if squeeze(m.group(0)) in s:
            continue
        rest_chars = chars(m.group("rest") or "") - set("再也还就")
        rest_word = stem(m.group("erest") or "")
        if not (rest_chars or rest_word) or not rest_chars <= negated_chars or \
                (rest_word and rest_word not in negated_words):
            return False
    for m in NEGATION.finditer(normalize(source)):
        rest = squeeze(m.group("rest") or m.group("erest") or "")
        if len(rest) >= 2 and rest in c and squeeze(m.group(0)) not in c:
            return False
    return True


def latin(text: str) -> set[str]:
    return {w.lower() for w in LATIN.findall(text or "") if len(w) >= 3 or w.isdigit()}


def chars(text: str) -> set[str]:
    return {c for c in CJK.findall(text or "") if c not in FILLER}


def grams(text: str, singles: bool = True) -> list[str]:
    """Terms for ranking: CJK character pairs (and single characters, unless singles=False) plus Latin words."""
    out: list[str] = []
    for run in re.findall(r"[㐀-鿿]+", text or ""):
        if singles:
            out.extend(c for c in run if c not in FILLER)
        out.extend(run[i:i + 2] for i in range(len(run) - 1))
    # A number and the character it is attached to: 老同事17 -> 事17, 1月17日 -> 月17 / 17日. Alone, "17" matches
    # every date with a 17 in it; attached, the colleague numbered 17 is told apart from the 17th of a month.
    out.extend(a + d for a, d in re.findall(r"([㐀-鿿])(\d+)", text or "") if a not in FILLER)
    out.extend(d + b for d, b in re.findall(r"(\d+)([㐀-鿿])", text or "") if b not in FILLER)
    out.extend(latin(text))
    return out


def stem(word: str) -> str:
    """Crude English stem: the first five letters (prefer / prefers / preferred meet)."""
    return word.lower()[:5]


def strict(text: str) -> set[str]:
    """Latin tokens that name something and must appear literally to count: anything with a digit, @ or a
    capital inside it (EvilAir, iPhone15, a@b.c). Ordinary words are matched by stem instead."""
    return {w for w in LATIN.findall(unicodedata.normalize("NFKC", text or ""))
            if any(ch.isdigit() for ch in w) or "@" in w or any(ch.isupper() for ch in w[1:])}


def tokens_of(text: str) -> set[str]:
    """Whole Latin tokens and numbers, lowercased: "138" is not found inside "13800138000"."""
    return {w.lower() for w in LATIN.findall(unicodedata.normalize("NFKC", text or ""))}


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


def coverage_new(claim: str, source: str, known: str) -> float | None:
    """Coverage of what the claim adds to `known` (the memory it updates): None when it adds nothing."""
    c = chars(claim) - chars(known)
    ks = {stem(w) for w in LATIN.findall(known or "")}
    lw = [w for w in latin(claim) if stem(w) not in ks]
    if not (c or lw):
        return None
    ls = {stem(w) for w in LATIN.findall(source or "")}
    return (len(c & chars(source)) + sum(stem(w) in ls for w in lw)) / (len(c) + len(lw))

