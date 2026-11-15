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

    text = re.sub(
        r'(?i)\b(code|passcode|one-time|otp|verification|pin)\b[^\d\n]{0,40}?(\d{4,8})\b',
        replace_code,
        text,
    )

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


def wrap_untrusted(source: str, text: str) -> str:
    """Wrap text in an untrusted tag, escaping internal closing tags."""
    body = re.sub(r'</untrusted', '&lt;/untrusted', text, flags=re.I)
    return f'<untrusted source="{html.escape(source, quote=True)}">\n{body}\n</untrusted>'
