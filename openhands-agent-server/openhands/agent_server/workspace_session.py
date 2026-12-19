"""Browser sessions for the workspace static-file routes.

Browsers cannot attach credential headers to ``<iframe src>`` or ``<img src>``
requests, so a caller that already holds a valid credential exchanges it for a
random token carried in an HttpOnly cookie. The token is only a lookup key into
this in-memory store: it is not derived from the caller's credential and is
honored by the workspace routes alone.
"""

import hashlib
import math
import secrets
import threading
import time
from typing import Final

from openhands.agent_server.auth import Principal


# Sessions without an expiry accumulate one entry per mint, so the store is bounded.
MAX_WORKSPACE_SESSIONS: Final = 10_000


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


class WorkspaceSessionStore:
    """Issued workspace sessions, keyed by the digest of their token.

    Each session remembers who minted it, so the workspace routes check that
    caller's role. Sessions live as long as the process: a restart invalidates them and
    clients mint a new one. Only digests are held, so a memory dump does not
    yield usable cookies. Reads run in the threadpool (sync dependencies) while
    minting runs on the event loop, hence the lock.
    """

    def __init__(self) -> None:
        self._sessions: dict[bytes, tuple[Principal, float]] = {}
        self._lock = threading.Lock()

    def create(self, lifetime_seconds: float | None, principal: Principal) -> str:
        """Issue a token valid for ``lifetime_seconds``, or until the process
        ends (or ``MAX_WORKSPACE_SESSIONS`` newer sessions evict it) if ``None``."""
        token = secrets.token_urlsafe(32)
        expires_at = (
            math.inf if lifetime_seconds is None else (time.time() + lifetime_seconds)
        )
        with self._lock:
            self._prune_expired()
            self._sessions[_digest(token)] = (principal, expires_at)
            while len(self._sessions) > MAX_WORKSPACE_SESSIONS:
                del self._sessions[next(iter(self._sessions))]
        return token

    def lookup(self, token: str | None) -> Principal | None:
        """Who minted ``token``, or ``None`` if it is unknown or expired."""
        if not token:
            return None
        with self._lock:
            entry = self._sessions.get(_digest(token))
            if entry is None:
                return None
            principal, expires_at = entry
            if expires_at <= time.time():
                del self._sessions[_digest(token)]
                return None
            return principal

    def _prune_expired(self) -> None:
        now = time.time()
        for digest in [d for d, (_, at) in self._sessions.items() if at <= now]:
            del self._sessions[digest]
