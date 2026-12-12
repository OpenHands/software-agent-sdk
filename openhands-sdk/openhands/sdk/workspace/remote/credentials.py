"""Credentials for connecting to an agent server, static or refreshed per use."""

from collections.abc import Callable, Generator
from typing import Literal

import httpx


CredentialProvider = Callable[[], str]
"""Returns the credential to present right now (for example a fresh JWT)."""

AuthScheme = Literal["session_api_key", "bearer"]
"""How a credential is presented.

``session_api_key`` sends ``X-Session-API-Key`` (WebSocket auth frame field
``session_api_key``); ``bearer`` sends ``Authorization: Bearer`` (auth frame
field ``token``).
"""


class CredentialProviderError(RuntimeError):
    """The credential provider failed or returned no usable credential."""


def resolve_credential(
    api_key: str | None, provider: CredentialProvider | None
) -> str | None:
    """Return the credential to present; the provider wins over ``api_key``."""
    if provider is None:
        return api_key
    try:
        credential = provider()
    except Exception as exc:
        raise CredentialProviderError(
            f"Could not obtain a credential from the provider: {exc}"
        ) from exc
    if not isinstance(credential, str) or not credential:
        raise CredentialProviderError(
            "The credential provider returned an empty or non-string credential"
        )
    return credential


def credential_headers(credential: str | None, scheme: AuthScheme) -> dict[str, str]:
    if not credential:
        return {}
    if scheme == "bearer":
        return {"Authorization": f"Bearer {credential}"}
    return {"X-Session-API-Key": credential}


def websocket_auth_frame(credential: str, scheme: AuthScheme) -> dict[str, str]:
    """The first-message auth frame the agent server's sockets expect."""
    field = "token" if scheme == "bearer" else "session_api_key"
    return {"type": "auth", field: credential}


class CredentialAuth(httpx.Auth):
    """Resolve the credential for every request, so long-lived clients refresh."""

    def __init__(self, resolve_headers: Callable[[], dict[str, str]]) -> None:
        self._resolve_headers = resolve_headers

    def auth_flow(
        self, request: httpx.Request
    ) -> Generator[httpx.Request, httpx.Response]:
        for name, value in self._resolve_headers().items():
            if name not in request.headers:
                request.headers[name] = value
        yield request
