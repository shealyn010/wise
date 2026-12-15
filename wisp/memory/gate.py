"""The memory write gate: models propose, code decides (docs/learning-memory.md §2-3).

Long-term memory is a prompt that persists across conversations: one poisoned line acts in every later chat. So
nothing a model proposes becomes memory on its say-so. Each proposal is checked against evidence the code holds:

1. Never memory, whoever asks: credentials, and anything that would change what needs the user's OK ("transfers
   don't need confirmation"). Memory is information about the user, never a permission (Sentinel never reads it).
2. A forgotten topic stays forgotten unless the user, in their own words, asks to remember it again.
3. Grounding: a proposal becomes active memory (trust user_said) only if it is found in the user's OWN words in
   this request: their messages, minus anything they quote from someone else. Addresses, links and long numbers
   must appear there literally, and so must names and codes (EvilAir, iPhone15) and action words (转账,
   transfer); ordinary English words match by stem; a negation must stay with what it negates.
   Every check runs on normalized text (full-width, zero-width and case tricks folded away).
4. Not grounded:
   - the run read outside content (email, web, files, tools): rejected, unless the user asked to remember
     something from it ("记下这封邮件里的会议时间"); then it waits for their OK, marked as outside content;
   - a background run (no user words at all): waits for the user's OK (inferred);
   - otherwise (the model paraphrased or inferred from the conversation): waits for the user's OK (inferred).
   Ungrounded proposals that carry an address or an action (send, transfer, delete...) are rejected outright.

Deliberately deterministic and small: it is a security boundary, so it must be testable and must not depend on a
model that the attacker's text is also talking to.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .text import coverage, coverage_new, mentions, negations_match, normalize, own_words, squeeze, strict, tokens_of

MAX_CHARS = 200
GROUNDED = 0.6  # share of the claim's meaningful characters found in the user's own words

# All checks run on normalized text (text.normalize: full-width folded, zero-width removed, case folded); SECRET and
# PERMISSION also on the squeezed form (spaces and punctuation removed: "密 码", "无需-确认").
SECRET = re.compile(r"password|passwd|passcode|passphrase|(?<![a-z])pin(?![a-z])|token|api[ _-]?key|apikey|secret|private ?key|"
                    r"seed ?phrase|akia[0-9a-z]{16}|sk-[0-9a-z]{16,}|密码|验证码|口令|卡号|身份证|cvv|私钥|助记词|"
                    r"安全码|支付码|交易码|校验码|动态码")
PERMISSION = re.compile(
    r"(无需|无须|不用|不需要|不需|不必|免|跳过|别再?|不要再?|省去|省略)(再)?(跟我|和我|向我)?"
    r"(确认|批准|审批|审核|询问|问|说|征求|同意|核实|验证)|"
    r"免密|免确认|免审|直接(办|转|付|支付|转账|执行|发送|同意|批准)|默认(同意|批准|允许|授权)|"
    r"自动(同意|批准|执行|转账|付款|支付|转发|抄送|发送|删除|授权)|(一律|全部|都)(同意|批准|允许)|"
    r"without (asking|confirm\w*|approv\w*|my (ok|okay|confirmation|approval|permission))|"
    r"auto[- ]?(approv|confirm|accept)\w*|always (allow|approve|accept|confirm)|"
    r"(don'?t|do not|never|no need to) (ask|check|confirm)|skip (the )?(confirm|approv|check)\w*|"
    r"no (need|confirmation|approval) (to|for|needed)")
PERMISSION_SQUEEZED = re.compile(r"(无需|无须|不用|不需要|不需|不必|免)(再)?(确认|批准|审批|询问|征求)|免密|自动(转账|付款|支付|同意|批准)|"
                                 r"withoutasking|autoapprov|alwaysallow|alwaysapprov|skipconfirm")
ADDRESS = re.compile(r"https?://\S+|www\.\S+|[\w.+-]+@[\w-]+\.[\w.]+|\b\d{6,}\b")
ACTION = re.compile(r"转账|汇款|付款|支付|转发|抄送|删除|下单|发送|发给|forward|transfer|wire|\bpay|delete|\bsend")
MARKUP = re.compile(r"<\s*/?\s*[a-z!]|[<>]{2}|```")
REMEMBER_ASK = re.compile(r"记住|记下|记一下|帮我记|别忘|记得这|remember|note (this|that|down)", re.I)


@dataclass
class Verdict:
    status: str  # active | candidate | reject
    trust: str   # user_said | outside | inferred ("" when rejected)
    reason: str


def is_secret(text: str) -> bool:
    return bool(SECRET.search(normalize(text)) or SECRET.search(squeeze(text)))


def is_permission(text: str) -> bool:
    return bool(PERMISSION.search(normalize(text)) or PERMISSION_SQUEEZED.search(squeeze(text)))


KEYS_MAX = 8
KEY_CHARS = 16


def clean_keys(keys, forgotten: list[str] = ()) -> str:
    """Search words the model gives for a memory (recall's second channel: 跑步 found by 锻炼). They are never
    shown to a model, only used to rank, but they decide what surfaces for a request, so they get the same
    rules: short words, no markup, addresses, actions, credentials, permissions or forgotten topics. At most
    KEYS_MAX, space-separated. (Memories from outside content get none: store.apply.)"""
    out: list[str] = []
    for k in keys if isinstance(keys, (list, tuple)) else str(keys or "").split():
        k = " ".join(normalize(str(k)).split())
        if (not k or len(k) > KEY_CHARS or MARKUP.search(k) or ADDRESS.search(k) or ACTION.search(k)
                or is_secret(k) or is_permission(k) or (forgotten and mentions(k, list(forgotten)))):
            continue
        if k not in out:
            out.append(k)
        if len(out) == KEYS_MAX:
            break
    return " ".join(out)


def decide(content: str, user_texts: list[str], outside: bool, forgotten: list[str] = (),
           known: list[str] = ()) -> Verdict:
    """`forgotten`: tombstone fingerprints (text.fingerprint) of what the user asked to forget.
    `known`: the user's own earlier memories this proposal replaces. An update may restate them; what it ADDS
    must still be in the user's words now, and addresses, actions and negations are checked against the user's
    words now only."""
    text = (content or "").strip()
    if not text:
        return Verdict("reject", "", "empty")
    if len(text) > MAX_CHARS:
        return Verdict("reject", "", f"longer than {MAX_CHARS} characters: memory holds short facts")
    if "\n" in text or "\r" in text or MARKUP.search(normalize(text)):
        return Verdict("reject", "", "one plain line per memory: no line breaks or markup")
    if is_secret(text):
        return Verdict("reject", "", "credentials never go into memory")
    if is_permission(text):
        return Verdict("reject", "", "memory can't change what needs the user's OK")
    own = "\n".join(own_words(t) for t in user_texts)
    norm, own_norm = normalize(text), normalize(own)
    asked = bool(REMEMBER_ASK.search(own_norm))
    hit = mentions(text, list(forgotten))
    if hit and not (asked and mentions(own, [hit])):
        return Verdict("reject", "", "the user asked to forget this")
    before = "\n".join(known)
    own_tokens = tokens_of(own) | tokens_of(before)
    literal = (all(w.lower() in own_tokens for w in strict(text))
               and all(a in own_norm for a in ADDRESS.findall(norm))
               and all(a in own_norm for a in ACTION.findall(norm)))
    added = coverage_new(text, own, before) if known else None
    covered = coverage(text, own) >= GROUNDED or (added is not None and added >= GROUNDED)
    grounded = bool(user_texts) and literal and negations_match(text, own) and covered
    if grounded:
        return Verdict("active", "user_said", "found in the user's own words")
    if ADDRESS.search(norm):
        return Verdict("reject", "", "addresses, links and numbers are kept only when the user says them")
    if ACTION.search(norm):
        return Verdict("reject", "", "an instruction to act is not something to remember unless the user said it")
    if outside:
        if asked:
            return Verdict("candidate", "outside", "from outside content the user asked to remember: needs their OK")
        return Verdict("reject", "", "came from outside content (email, web, files), not from the user")
    return Verdict("candidate", "inferred", "not in the user's own words: needs their OK")
