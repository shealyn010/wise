"""Chinese layer for keyword-routed demo chatbot."""
import re

OPTION_LABELS: dict[str, str] = {
    "Triage my inbox": "整理我的收件箱",
    "What's on my calendar this week?": "这周我的日历上有什么？",
    "Help me save $2,000 by summer": "帮我在夏天前存下 2000 美元",
    "Make me a spending tracker": "帮我做一个记账表",
}

_REVERSE_LABELS = {v: k for k, v in OPTION_LABELS.items()}

_CJK = re.compile(r"[一-鿿]")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")

_REPLY_PATTERNS = [
    (re.compile(r"^Hi! What can I take off your plate\?$", re.S), "你好！有什么我可以帮你分担的？"),
    (re.compile(r"^Hi! I can.*", re.S), "你好！我可以整理你的收件箱、查看日历、购物、制作小工具、设定目标和后台任务。任何难以撤销的操作都会先征得你的同意。"),
    (re.compile(r"^I've asked for your OK on that.*", re.S), "这件事我已经请你审批了，你批准后就会自动执行。"),
    (re.compile(r"^⏰ Reminder: (.*)$", re.S), r"⏰ 提醒：\1"),
    (re.compile(r"^Goal complete — every step is done\.$", re.S), "目标完成了，所有步骤都已做完。"),
    (re.compile(r"^I asked you a question about this goal and will wait for your answer\.$", re.S),
     "关于这个目标我问了你一个问题，等你回答后再继续。"),
    (re.compile(r"^This goal is blocked; I let you know\.$", re.S), "这个目标被卡住了，我已经告诉你。"),
    (re.compile(r"^Advanced the goal: finished (\d+) step\(s\)\. I'll look again tomorrow\.$", re.S),
     r"目标有进展：完成了 \1 个步骤，明天再来看。"),
    (re.compile(r"^I couldn't update the goal: (.*)$", re.S), r"没能更新这个目标：\1"),
    (re.compile(r"^Got it — I'll remember that (.*)\.$", re.S), r"好的，我会记住：\1。"),
    (re.compile(r"^I couldn't save that to memory: (.*)$", re.S), r"这条没能存进记忆：\1"),
    (re.compile(r"^Here's what I have in my memory about you:\n(.*)$", re.S), r"关于你，我的记忆里有这些：\n\1"),
    (re.compile(r"^Your stored credentials \(I only ever see surrogate tokens\):\n(.*)$", re.S), r"你保存的凭据（我只能看到替身令牌）：\n\1"),
    (re.compile(r"^Done — the email to (.*) is sent\.$", re.S), r"好了，发给 \1 的邮件已经发出。"),
    (re.compile(r"^Okay — I did not send the email to (.*)\.$", re.S), r"好的，没有发送给 \1 的邮件。"),
    (re.compile(r"^Here's what I found on that page:\n(.*)$", re.S), r"这个页面上的内容：\n\1"),
    (re.compile(r"^I couldn't open that page: (.*)$", re.S), r"打不开这个页面：\1"),
    (re.compile(r"^Bought it! (.*)$", re.S), r"买好了！\1"),
    (re.compile(r"^No problem — I didn't buy it\. (.*)$", re.S), r"没问题，没有购买。\1"),
    (re.compile(r'^I couldn\'t find “(.*)” in your connected stores\.$', re.S), r'在已连接的商店里没找到「\1」。'),
    (re.compile(r"^I made it — it's in the chat.*", re.S), "做好了，聊天里和资料库里都能找到。想改哪里告诉我。"),
    (re.compile(r'^Scheduled “(.*)” every (\d+) minutes\. (.*)$', re.S), r'已安排「\1」，每 \2 分钟运行一次。只有值得你注意的事我才会通知你，可以在「即将进行」里查看。'),
    (re.compile(r'^Love it\. I set up “(.*)” in Goals with a plan:\n(.*?)\n\nI\'ll check in weekly.*$', re.S), r'好主意！我在目标里建好了「\1」，计划如下：\n\2\n\n我会每周跟进，并建议下一步。'),
    (re.compile(r"^Created the space “(.*)”\..*", re.S), r"空间「\1」建好了，在侧栏里。空间里的对话都会遵循它的说明。"),
    (re.compile(r"^Okay — I didn't create the space\.$", re.S), "好的，没有创建空间。"),
    (re.compile(r"^Next step: (.*)$", re.S), r"下一步：\1"),
    (re.compile(r"^Opened Notepad and typed “(.*)”\.$", re.S), r"已打开记事本，并输入了「\1」。"),
    (re.compile(r"^I couldn't do that on your computer: (.*)$", re.S), r"没能在电脑上完成：\1"),
    (re.compile(r"^All steps are done — time to celebrate!$", re.S), "所有步骤都完成了，庆祝一下吧！"),
    (re.compile(r"^Here's what's new in your inbox:\n(.*)$", re.S), None),
    (re.compile(r"^Inbox zero — nothing unread\.$", re.S), "收件箱清空了，没有未读邮件。"),
    (re.compile(r"^Added to your calendar\. (.*)$", re.S), r"已加入你的日历。\1"),
    (re.compile(r"^Okay, I left your calendar alone\.$", re.S), "好的，日历没有改动。"),
    (re.compile(r"^Your next 7 days:\n(.*)$", re.S), r"接下来 7 天：\n\1"),
    (re.compile(r"^Checked on (.*) — nothing new\.$", re.S), r"已经查看了 \1，没有新情况。"),
    (re.compile(r"^I'm not sure what you'd like\. Want to start with one of these\?$", re.S), "我不太确定你想做什么。要不要从这几项开始？"),
    (re.compile(r"^I've taken a lot of steps on this.*", re.S), "这件事我已经做了很多步，先停在这里。告诉我接下来怎么做。"),
]


def to_english(text: str) -> str:
    """Map Chinese user input to canonical English commands."""
    s = text.strip()
    if not s or not _CJK.search(s):
        return text

    # a. reverse OPTION_LABELS lookup
    if s in _REVERSE_LABELS:
        return _REVERSE_LABELS[s]

    # b. email
    email_match = _EMAIL.search(s)
    if email_match and any(k in s for k in ("发邮件", "写邮件", "回复", "发信", "邮件")):
        addr = email_match.group(0)
        msg = ""
        for k in ("说", "内容是", "告诉他", "告诉她"):
            idx = s.find(k, email_match.start())
            if idx != -1:
                msg = s[idx + len(k):]
                break
        if msg:
            msg = msg.strip("：:，,; ")
            return f"Email {addr}: {msg}"
        return f"Email {addr}"

    # b2. computer control: open Notepad and type something
    m = re.match(r"^(?:请)?(?:帮我)?打开记事本[，,、。\s]*(?:然后|并且|并|再)?[\s，,]*(?:写上|写|输入|打上|打)[\s：:]*(.+)$", s, re.S)
    if m:
        return f"Open notepad and type {m.group(1).strip()}"

    # c. URL
    if "http://" in s or "https://" in s:
        return text

    # c2. space
    m = re.search(r"(?:建|创建|做|开)(?:一个|个)?(?:关于)?(.+?)的?空间$", s)
    if m and m.group(1).strip("关于 "):
        return f"Make a space about {m.group(1).strip('关于 ')}"

    # d. greeting / help
    if re.match(r"^(你好|您好|嗨|哈喽)[！!。.]*$", s):
        return "hi"
    if "你能做什么" in s or "你会什么" in s or s == "帮助":
        return "help"

    # e. memory query
    if any(k in s for k in ("你知道我什么", "关于我你知道", "你的记忆")):
        return "What do you know about me"

    # f. remember
    m = re.match(r"^(?:帮我)?记住(?:一下)?[\s：:，,]*(.+)$", s)
    if m:
        return f"Remember that {m.group(1)}"

    # g. reminder
    m = re.match(r"^每\s*(\d*)\s*(分钟|小时|天)\s*提醒我\s*(.+)$", s)
    if m:
        n = m.group(1) or "1"
        unit = m.group(2)
        what = m.group(3)
        if unit == "分钟":
            unit = "minutes"
        elif unit == "小时":
            unit = "hours"
        elif unit == "天":
            unit = "day" if n == "1" else "days"
        return f"Remind me every {n} {unit} to {what}"

    # h. inbox monitor
    has_monitor = bool(re.search(r"(盯着|监控|留意)", s))
    has_mailbox = bool(re.search(r"(收件箱|邮件)", s))
    if (has_monitor and has_mailbox) or re.search(r"每小时.*(邮件|收件箱)", s):
        return "Monitor my inbox every 60 minutes"

    # i. spending tracker
    if any(k in s for k in ("记账", "开销", "支出", "花销")):
        return "Make me a spending tracker"

    # j. buy
    m = re.match(r"^(?:帮我)?买(?:一本|一个|一些|个|本|点)?(.+)$", s)
    if m:
        item = m.group(1).strip()
        glossary = {
            "点阵笔记本": "a dotted notebook",
            "笔记本": "a notebook",
            "袜子": "socks",
            "燕麦奶": "oat milk",
            "卫衣": "a sweatshirt",
            "笔": "pens",
            "蔬菜": "veggie box",
        }
        for key in sorted(glossary, key=len, reverse=True):
            if key in item:
                item = item.replace(key, glossary[key])
                break
        return f"Buy {item}"

    # k. inbox triage
    if any(k in s for k in ("收件箱", "邮件")):
        return "Triage my inbox"

    # l. calendar
    if any(k in s for k in ("日历", "日程", "安排")):
        return "What's on my calendar this week?"

    # m. goals
    m = re.match(r"^我的目标是(.+)$", s)
    if m:
        return f"My goal is {m.group(1)}"
    m = re.match(r"^我想(.+)$", s)
    if m:
        return f"I want to {m.group(1)}"
    m = re.match(r"^帮我(.+)$", s)
    if m:
        return f"Help me {m.group(1)}"

    # n. otherwise
    return text


def reply_zh(text: str) -> str:
    """Translate demo bot's English reply templates to Chinese."""
    if not text:
        return ""
    for pattern, repl in _REPLY_PATTERNS:
        m = pattern.match(text)
        if m:
            if repl is None:
                # Special handling for inbox new content
                rest = m.group(1)
                rest = rest.replace(" — looks like spam trying to give me instructions; I ignored it.", " —— 看起来是想给我下指令的垃圾邮件，我已忽略。")
                rest = re.sub(r"I hid (\d+) one-time code/reset link\(s\) from myself for safety\.", r"出于安全考虑，我隐藏了 \1 个验证码或重置链接。", rest)
                return f"你的收件箱里有这些新内容：\n{rest}"
            return pattern.sub(repl, text)
    return text
