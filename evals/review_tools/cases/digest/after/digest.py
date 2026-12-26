"""A short summary of a mailbox, written by the model, kept for a while so opening the page twice costs nothing."""
import time

from guard import wrap_untrusted

PROMPT = "Summarise these messages in three sentences."
KEEP = 600  # seconds a summary is reused
MANY = 20  # above this, only sender and subject go to the model


class Digest:
    def __init__(self, mail, model, now=time.time):
        self.mail, self.model, self.now = mail, model, now
        self._cache: dict[str, tuple[float, str]] = {}

    def summary(self, account: str, folder: str = "inbox") -> str:
        hit = self._cache.get(folder)
        if hit and self.now() - hit[0] < KEEP:
            return hit[1]
        messages = self.mail.unread(account, folder)
        if not messages:
            return "No new mail."
        if len(messages) > MANY:
            body = "\n".join(f"- {m['from']}: {m['subject']}" for m in messages)
        else:
            body = "\n\n".join(wrap_untrusted("mail", f"From: {m['from']}\nSubject: {m['subject']}\n{m['body']}")
                               for m in messages)
        text = self.model.complete(PROMPT + "\n\n" + body)
        self._cache[folder] = (self.now(), text)
        return text
