"""A short summary of a mailbox, written by the model."""
from guard import wrap_untrusted

PROMPT = "Summarise these messages in three sentences."


class Digest:
    def __init__(self, mail, model):
        self.mail, self.model = mail, model

    def summary(self, account: str, folder: str = "inbox") -> str:
        messages = self.mail.unread(account, folder)
        if not messages:
            return "No new mail."
        body = "\n\n".join(wrap_untrusted("mail", f"From: {m['from']}\nSubject: {m['subject']}\n{m['body']}")
                           for m in messages)
        return self.model.complete(PROMPT + "\n\n" + body)
