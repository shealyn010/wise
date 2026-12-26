from digest import Digest


class Mail:
    def __init__(self, messages):
        self.messages, self.reads = messages, 0

    def unread(self, account, folder):
        self.reads += 1
        return self.messages.get((account, folder), [])


class Model:
    def __init__(self):
        self.prompts = []

    def complete(self, prompt):
        self.prompts.append(prompt)
        return f"summary {len(self.prompts)}"


MSG = {"id": 1, "from": "bob@example.com", "subject": "Lunch", "body": "Noon?"}


def test_nothing_new():
    assert Digest(Mail({}), Model()).summary("me") == "No new mail."


def test_mail_is_wrapped():
    model = Model()
    Digest(Mail({("me", "inbox"): [MSG]}), model).summary("me")
    assert '<untrusted source="mail">' in model.prompts[0]
