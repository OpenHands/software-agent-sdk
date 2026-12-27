"""Credential an agent-server process uses to call its own API.

The value lives only in this process's memory: it is never exported to the
environment, so commands the agent runs cannot inherit it. In-process callers
(tools, services) present it in ``X-Session-API-Key`` to the server they run in.
"""

import secrets
from typing import Final


INTERNAL_CREDENTIAL_HEADER: Final = "X-Session-API-Key"

_INTERNAL_CREDENTIAL: Final = secrets.token_urlsafe(32)


def internal_credential_headers() -> dict[str, str]:
    return {INTERNAL_CREDENTIAL_HEADER: _INTERNAL_CREDENTIAL}


def is_internal_credential(candidate: str | None) -> bool:
    return bool(candidate) and secrets.compare_digest(
        candidate.encode(), _INTERNAL_CREDENTIAL.encode()
    )
