"""Channel credentials live outside the agent's workspace and secrets table."""
from __future__ import annotations

import json
import logging
import os
import secrets
from pathlib import Path


class PrivateStore:
    def __init__(self, data_dir: Path, name: str):
        self.directory = data_dir / 'channels'
        self.path = self.directory / f'{name}.json'
        self.data = json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {}

    def save(self):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.directory / (self.path.name + '.' + secrets.token_hex(8))
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(self.data, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def key(self) -> bytes:
        if 'signing_key' not in self.data:
            self.data['signing_key'] = secrets.token_hex(32)
            self.save()
        return bytes.fromhex(self.data['signing_key'])


class CredentialFilter(logging.Filter):
    """httpx logs request URLs (Telegram embeds the token); never emit their values."""
    def __init__(self, values):
        super().__init__()
        self.values = [v for v in values if v]

    def filter(self, record):
        text = record.getMessage()
        for v in self.values:
            text = text.replace(v, '[channel credential]')
        record.msg, record.args = text, ()
        return True


def protect_logs(values):
    filt = CredentialFilter(values)
    names = ['httpx', 'httpcore', 'httpcore.connection', 'httpcore.http11', 'httpcore.http2', 'httpcore.proxy']
    for name in names:
        logging.getLogger(name).addFilter(filt)
    return filt, names


def unprotect_logs(handle):
    filt, names = handle
    for name in names:
        logging.getLogger(name).removeFilter(filt)
