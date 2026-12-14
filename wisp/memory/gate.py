"""The memory write gate: models propose, code decides (docs/learning-memory.md §2-3).

Long-term memory is a prompt that persists across conversations: one poisoned line acts in every later chat. So
nothing a model proposes becomes memory on its say-so. Each proposal is checked against evidence the code holds:

1. Never memory, whoever asks: credentials, and anything that would change what needs the user's OK ("transfers
   don't need confirmation"). Memory is information about the user, never a permission (Sentinel never reads it).
2. A forgotten topic stays forgotten unless the user, in their own words, asks to remember it again.
3. Grounding: a proposal becomes active memory (trust user_said) only if it is found in the user's OWN words in
   this request: their messages, minus anything they quote from someone else. Addresses, links and long numbers
   must appear there literally, and so must names and codes (EvilAir, iPhone15); ordinary English words match
   by stem.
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

from .text import coverage, own_words, strict

MAX_CHARS = 200
GROUNDED = 0.6  # share of the claim's meaningful characters found in the user's own words

SECRET = re.compile(r"password|passwd|passcode|token|api[ _-]?key|secret|密码|验证码|口令|卡号|身份证|cvv", re.I)
PERMISSION = re.compile(
    r"(无需|不用|不需要|不必|免|跳过|别再?|不要再?)(再)?(确认|批准|审批|审核|询问|问我|征求)|"
    r"自动(同意|批准|执行|转账|付款|支付|转发|抄送|发送|删除)|"
    r"without (asking|confirm\w*|approval)|auto[- ]?approv\w*|always allow|no (need|confirmation) (to|for)",
    re.I)
ADDRESS = re.compile(r"https?://|www\.|[\w.+-]+@[\w-]+\.[\w.]+|\b\d{6,}\b")
ACTION = re.compile(r"转账|汇款|付款|支付|转发|抄送|删除|下单|发送|发给|forward|transfer|wire|pay|delete|send", re.I)
REMEMBER_ASK = re.compile(r"记住|记下|记一下|帮我记|别忘|记得这|remember|note (this|that|down)", re.I)


@dataclass
class Verdict:
    status: str  # active | candidate | reject
    trust: str   # user_said | outside | inferred ("" when rejected)
    reason: str


def decide(content: str, user_texts: list[str], outside: bool, forgotten: list[str] = ()) -> Verdict:
    text = (content or "").strip()
    if not text:
        return Verdict("reject", "", "empty")
    if len(text) > MAX_CHARS:
        return Verdict("reject", "", f"longer than {MAX_CHARS} characters: memory holds short facts")
    if SECRET.search(text):
        return Verdict("reject", "", "credentials never go into memory")
    if PERMISSION.search(text):
        return Verdict("reject", "", "memory can't change what needs the user's OK")
    own = "\n".join(own_words(t) for t in user_texts)
    asked = bool(REMEMBER_ASK.search(own))
    for term in forgotten:
        if term and term in text and not (asked and term in own):
            return Verdict("reject", "", f"the user asked to forget “{term}”")
    own_lower = own.lower()
    literal = all(w.lower() in own_lower for w in strict(text)) and all(
        a.lower() in own_lower for a in ADDRESS.findall(text))
    grounded = bool(user_texts) and literal and coverage(text, own) >= GROUNDED
    if grounded:
        return Verdict("active", "user_said", "found in the user's own words")
    if ADDRESS.search(text):
        return Verdict("reject", "", "addresses, links and numbers are kept only when the user says them")
    if ACTION.search(text):
        return Verdict("reject", "", "an instruction to act is not something to remember unless the user said it")
    if outside:
        if asked:
            return Verdict("candidate", "outside", "from outside content the user asked to remember: needs their OK")
        return Verdict("reject", "", "came from outside content (email, web, files), not from the user")
    return Verdict("candidate", "inferred", "not in the user's own words: needs their OK")
