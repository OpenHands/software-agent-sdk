"""The single place that decides whether a request is authenticated.

Routes, WebSockets and startup all ask this module instead of reading
``Config.session_api_keys`` themselves, so a new credential type only has to
be added here.
"""

from dataclasses import dataclass
from enum import StrEnum

from openhands.agent_server.config import Config
from openhands.sdk.utils.internal_credential import is_internal_credential


class CredentialKind(StrEnum):
    SESSION_API_KEY = "session_api_key"
    INTERNAL = "internal"
    ANONYMOUS = "anonymous"


@dataclass(frozen=True, slots=True)
class Principal:
    """Who a request was authenticated as."""

    kind: CredentialKind


ANONYMOUS = Principal(CredentialKind.ANONYMOUS)


def auth_enabled(config: Config) -> bool:
    """True when any credential method is configured.

    A dormant ``deferred_init`` server counts once it has a ``secret_key``,
    which guards ``POST /api/init`` until the runtime config arrives.
    """
    if config.session_api_keys:
        return True
    return config.deferred_init and config.secret_key is not None


def authenticate(config: Config, *presented: str | None) -> Principal | None:
    """Return the caller's principal, or ``None`` when no credential is valid.

    ``presented`` holds every credential value the caller found in a source the
    endpoint accepts (header, bearer token, cookie, query, first frame).
    The process's own internal credential is accepted wherever a session key is.
    """
    if any(is_internal_credential(candidate) for candidate in presented):
        return Principal(CredentialKind.INTERNAL)
    if not config.session_api_keys:
        return ANONYMOUS
    for candidate in presented:
        if candidate and candidate in config.session_api_keys:
            return Principal(CredentialKind.SESSION_API_KEY)
    return None


def primary_session_api_key(config: Config) -> str | None:
    """The session key this server presents to outside peers that must know the
    server's credential (webhook subscribers, MCP OAuth write-back)."""
    return config.session_api_keys[0] if config.session_api_keys else None
