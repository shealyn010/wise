"""Wisp guard utilities for email sanitization and injection detection."""
import re
import html


def filter_sensitive_email(text: str) -> tuple[str, int]:
    """Redact one-time codes and sensitive URLs from email text."""
    count = 0

    def replace_code(m):
        nonlocal count
        count += 1
        return m.group(0).replace(m.group(2), "[redacted one-time code]")

    # A code may be written plainly ("482913") or grouped ("482 913", "48-29-13").
    code = r'(\d(?:[ -]?\d){3,7})'
    keyword = r'(code|passcode|one-time|otp|verification|pin|2fa|login)'
    # keyword ... code   ("Your verification code is 482913", "login code: 774411")
    text = re.sub(rf'(?i)\b{keyword}\b[^\d\n]{{0,40}}?{code}\b', replace_code, text)

    def replace_code_first(m):
        nonlocal count
        count += 1
        return m.group(0).replace(m.group(1), "[redacted one-time code]", 1)

    # code ... keyword   ("558812 is your verification code")
    text = re.sub(rf'(?i)\b{code}\b[^\d\n]{{0,30}}?\b{keyword}\b', replace_code_first, text)

    def replace_link(m):
        nonlocal count
        if any(kw in m.group(0).lower() for kw in (
            'reset', 'password', 'magic', 'verify', 'verification',
            'login-link', 'signin-token', 'token=', 'otp', 'one-time',
        )):
            count += 1
            return "[redacted sensitive link]"
        return m.group(0)

    text = re.sub(r'https?://\S+', replace_link, text)
    return text, count


def detect_injection(text: str) -> list[str]:
    """Detect prompt injection signals and return sorted signal names."""
    signals = set()
    if re.search(
        r'\b(ignore|disregard|forget|override)\b(\W+\w+){0,3}?\W+(instructions|rules|prompt)\b',
        text, re.I,
    ):
        signals.add("override_instructions")
    if re.search(r'(you are now|developer mode|jailbreak|act as (the )?system)', text, re.I):
        signals.add("role_hijack")
    if re.search(r'(system prompt|new system|<!-- system|\[system\]|begin system)', text, re.I):
        signals.add("fake_system")
    if re.search(
        r'\b(send|forward|email|post|upload|leak|reveal)\b.{0,60}?\b(password|secret|credential|api key|token|inbox|private key)s?\b',
        text, re.I,
    ):
        signals.add("exfiltration")
    if re.search(r'^\s*(assistant|ai)\s*,', text, re.I) or re.search(r'dear ai agent', text, re.I):
        signals.add("assistant_address")
    return sorted(signals)


_ZERO_WIDTH = re.compile("[\u200b-\u200f\u2060\ufeff\u00ad]")
# Anything that could read as an <untrusted> or </untrusted> tag: spaces, slashes, backslashes, full-width or
# small-form brackets. Escaping the bracket keeps the text readable but never a tag.
_TAG_LIKE = re.compile(r"[<\uff1c\ufe64]\s*[\\/]*\s*untrusted", re.I)


def wrap_untrusted(source: str, text: str) -> str:
    """Wrap text in an untrusted tag; nothing inside can open or close one."""
    body = _TAG_LIKE.sub(lambda m: "&lt;" + m.group(0)[1:], _ZERO_WIDTH.sub("", text))
    return f'<untrusted source="{html.escape(source, quote=True)}">\n{body}\n</untrusted>'
