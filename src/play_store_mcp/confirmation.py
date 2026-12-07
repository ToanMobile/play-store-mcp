"""Two-step confirmation for writes that cannot be undone.

The first call returns a preview and a token; only a second call with that token
writes. A token is signed for one tool, its arguments and the state the preview
showed, works once and expires. It makes a model show the effect before acting.
It is not a security boundary: whoever can make the first call can make the
second, so approval of the tool call itself still matters.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
import time
from typing import Any

TOKEN_SECONDS = 600

# Replaced by the tests.
_now = time.time


class Confirmations:
    """Issues and redeems the tokens of this process."""

    def __init__(self) -> None:
        self._key = secrets.token_bytes(32)
        self._lock = threading.Lock()
        self._used: dict[str, float] = {}

    def _sign(self, stamp: str, operation: str, subject: dict[str, Any]) -> str:
        message = json.dumps([stamp, operation, subject], sort_keys=True).encode()
        return hmac.new(self._key, message, hashlib.sha256).hexdigest()

    def issue(self, operation: str, subject: dict[str, Any]) -> str:
        """A token for ``operation`` on ``subject``."""
        stamp = f"{int(_now()) + TOKEN_SECONDS}.{secrets.token_hex(8)}"
        return f"{stamp}.{self._sign(stamp, operation, subject)}"

    def redeem(self, token: str, operation: str, subject: dict[str, Any]) -> bool:
        """Whether ``token`` allows ``operation`` on ``subject`` now. Uses it up."""
        stamp, _, signature = token.rpartition(".")
        expected = self._sign(stamp, operation, subject)
        if not hmac.compare_digest(signature.encode(errors="replace"), expected.encode()):
            return False
        expires = float(stamp.partition(".")[0])
        with self._lock:
            now = _now()
            self._used = {used: until for used, until in self._used.items() if until >= now}
            if expires < now or token in self._used:
                return False
            self._used[token] = expires
        return True
