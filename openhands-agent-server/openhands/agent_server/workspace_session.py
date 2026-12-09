"""Short-lived browser sessions for the workspace static-file routes.

Browsers cannot attach credential headers to ``<iframe src>`` or ``<img src>``
requests, so a caller that already holds a valid credential exchanges it for a
random token carried in an HttpOnly cookie. The token is only a lookup key into
this in-memory store: it is not derived from the caller's credential and is
honored by the workspace routes alone.
"""

import hashlib
import secrets
import threading
import time
from typing import Final


WORKSPACE_SESSION_TTL_SECONDS: Final = 60 * 60


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


class WorkspaceSessionStore:
    """Issued workspace sessions, keyed by the digest of their token.

    Sessions live as long as the process: a restart invalidates them and
    clients mint a new one. Only digests are held, so a memory dump does not
    yield usable cookies. Reads run in the threadpool (sync dependencies) while
    minting runs on the event loop, hence the lock.
    """

    def __init__(self, ttl_seconds: int = WORKSPACE_SESSION_TTL_SECONDS) -> None:
        self.ttl_seconds = ttl_seconds
        self._expires_at: dict[bytes, float] = {}
        self._lock = threading.Lock()

    def create(self, lifetime_seconds: float) -> str:
        """Issue a token valid for ``lifetime_seconds`` (callers cap it at
        ``ttl_seconds`` and at the lifetime of the credential they authenticated)."""
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._prune_expired()
            self._expires_at[_digest(token)] = time.time() + lifetime_seconds
        return token

    def is_valid(self, token: str | None) -> bool:
        if not token:
            return False
        with self._lock:
            expires_at = self._expires_at.get(_digest(token))
            if expires_at is None:
                return False
            if expires_at <= time.time():
                del self._expires_at[_digest(token)]
                return False
            return True

    def _prune_expired(self) -> None:
        now = time.time()
        for digest in [d for d, at in self._expires_at.items() if at <= now]:
            del self._expires_at[digest]
