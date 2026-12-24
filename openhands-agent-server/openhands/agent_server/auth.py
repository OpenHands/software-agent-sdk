"""The single place that decides whether a request is authenticated.

Routes, WebSockets and startup all ask this module instead of reading
``Config.session_api_keys`` themselves, so a new credential type only has to
be added here.
"""

from dataclasses import dataclass
from enum import StrEnum

from openhands.agent_server.config import Config
from openhands.agent_server.jwt_auth import API_READ_SCOPE, API_SCOPE, verify_token
from openhands.agent_server.session_key_hash import matches_session_api_key_hash
from openhands.sdk.utils.internal_credential import is_internal_credential


class CredentialKind(StrEnum):
    SESSION_API_KEY = "session_api_key"
    INTERNAL = "internal"
    JWT = "jwt"
    ANONYMOUS = "anonymous"


class Role(StrEnum):
    """What a principal may do. There are no owners: a reader reads every
    resource and a writer writes every resource."""

    READ = "read"
    WRITE = "write"


@dataclass(frozen=True, slots=True)
class Principal:
    """Who a request was authenticated as."""

    kind: CredentialKind
    subject: str | None = None
    expires_at: float | None = None
    """Epoch seconds at which the credential stops being valid (JWTs only)."""
    role: Role = Role.WRITE
    """Keys, the internal credential and ``api`` tokens write; only a token
    carrying ``api:read`` alone is a reader."""
    name: str | None = None
    """A token's display name for its subject, for the write log only."""


ANONYMOUS = Principal(CredentialKind.ANONYMOUS)


def has_configured_credential(config: Config) -> bool:
    return bool(
        config.session_api_keys
        or config.session_api_key_hashes
        or config.auth_public_keys
    )


def auth_enabled(config: Config) -> bool:
    """True when any credential method is configured.

    A dormant ``deferred_init`` server counts once it has a ``secret_key``,
    which guards ``POST /api/init`` until the runtime config arrives.
    """
    if has_configured_credential(config):
        return True
    return config.deferred_init and config.secret_key is not None


def authenticate(
    config: Config,
    *presented: str | None,
    bearer_token: str | None = None,
    scope: str = API_SCOPE,
    allow_read: bool = False,
) -> Principal | None:
    """Return the caller's principal, or ``None`` when no credential is valid.

    ``presented`` holds every credential value the caller found in a source the
    endpoint accepts (header, bearer token, cookie, query, first frame).
    The process's own internal credential is accepted wherever a session key is.

    ``bearer_token`` is a signed JWT, which only endpoints that pass it accept;
    it must carry ``scope``. Values in ``presented`` are never read as JWTs.

    With ``allow_read``, an ``api:read`` token is accepted too, as a
    :attr:`Role.READ` principal. Only callers that then check the role of each
    action (``access.py``) pass it, so every other caller stays write-only.
    """
    if any(is_internal_credential(candidate) for candidate in presented):
        return Principal(CredentialKind.INTERNAL)
    if not has_configured_credential(config):
        return ANONYMOUS
    if bearer_token and config.auth_public_keys:
        verified = verify_token(
            bearer_token,
            config.auth_public_keys,
            max_lifetime_seconds=config.auth_token_max_lifetime_seconds,
            leeway_seconds=config.auth_token_leeway_seconds,
        )
        if verified is not None and scope in verified.scopes:
            return Principal(
                CredentialKind.JWT,
                subject=verified.subject,
                expires_at=verified.expires_at,
                name=verified.name,
            )
        if (
            verified is not None
            and allow_read
            and scope == API_SCOPE
            and API_READ_SCOPE in verified.scopes
        ):
            return Principal(
                CredentialKind.JWT,
                subject=verified.subject,
                expires_at=verified.expires_at,
                role=Role.READ,
                name=verified.name,
            )
    for candidate in presented:
        if candidate and (
            candidate in config.session_api_keys
            or matches_session_api_key_hash(candidate, config.session_api_key_hashes)
        ):
            return Principal(CredentialKind.SESSION_API_KEY)
    return None


def primary_session_api_key(config: Config) -> str | None:
    """The session key this server presents to outside peers that must know the
    server's credential (webhook subscribers, MCP OAuth write-back)."""
    return config.session_api_keys[0] if config.session_api_keys else None
