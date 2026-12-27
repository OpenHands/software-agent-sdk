"""Workspace static-server cookie auth endpoints.

Browsers cannot attach custom headers to ``<iframe src>``, ``<img src>`` or
top-level navigation requests, so the workspace static file server cannot
be authenticated by the ``X-Session-API-Key`` header alone when the canvas
frontend wants to embed workspace artifacts (HTML reports, plots, PDFs).

These endpoints let a client that already has a valid credential (a session
API key or an ``api``-scope JWT) exchange it for a short-lived cookie holding
a random server-side session token, which the browser will automatically
attach to every workspace request — including cross-site iframes, thanks
to ``SameSite=None; Secure; Partitioned``. Over plain HTTP to non-loopback
hosts the cookie is minted with ``SameSite=Lax`` instead, because browsers
reject ``SameSite=None`` without ``Secure``; cross-site iframes are a
secure-context-only feature.

The cookie is honored by ``workspace_router`` ONLY. Every other API route
continues to require the ``X-Session-API-Key`` header. This is deliberate:
keeping cookies off the rest of the API removes the CSRF surface that
cookie auth would otherwise add.
"""

import time
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response, status

from openhands.agent_server.access import reads
from openhands.agent_server.auth import CredentialKind, Principal
from openhands.agent_server.dependencies import (
    WORKSPACE_SESSION_COOKIE_NAME,
    check_api_credential,
    get_workspace_session_store,
)
from openhands.agent_server.errors import error_responses
from openhands.agent_server.workspace_session import WorkspaceSessionStore
from openhands.sdk.errors import Unauthenticated


auth_router = APIRouter(prefix="/auth", tags=["Auth"])

# Cookie lifetime in seconds. Set to effectively "never expire" — browsers
# (per RFC 6265bis, e.g. Chrome) clamp Max-Age to ~400 days regardless of
# the value sent, so this is the longest persistence the spec allows.
_COOKIE_MAX_AGE_SECONDS = 60 * 60 * 24 * 365 * 10  # 10 years

# Path scope: only sent on workspace-router URLs. Other /api/* endpoints
# never see the cookie. Prefixed with the app's ``root_path`` per request.
_COOKIE_PATH = "/api/conversations"


def _cookie_path(request: Request) -> str:
    """Cookie path for the URLs the browser uses, including ``root_path``.

    Behind a path prefix (``OH_WEB_URL`` with a path) the browser requests
    ``{root_path}/api/conversations/...``; a cookie scoped to the bare
    ``/api/conversations`` would never be sent back on those URLs.
    """
    root_path = request.scope.get("root_path", "").rstrip("/")
    return f"{root_path}{_COOKIE_PATH}"


# Hostnames the browser treats as "secure contexts" even over plain HTTP, so
# we can issue ``Secure`` cookies against them in local development without
# requiring TLS. Matches the platform-secure-contexts list in the WHATWG
# Secure Contexts spec.
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _request_is_secure_context(request: Request) -> bool:
    """Whether the request originated from a context where the browser
    will accept ``Secure`` cookies.

    That's true for:
      - HTTPS (honoring ``X-Forwarded-Proto`` set by trusted proxies that
        terminate TLS in front of us), and
      - Plain HTTP against loopback hostnames, which browsers (per the
        Secure Contexts spec) treat as secure.
    """
    forwarded_proto = request.headers.get("x-forwarded-proto", "").lower()
    scheme = forwarded_proto.split(",")[0].strip() or request.url.scheme
    if scheme == "https":
        return True

    forwarded_host = request.headers.get("x-forwarded-host", "")
    host = forwarded_host.split(",")[0].strip() or request.url.hostname or ""
    # Strip an optional ``:port`` suffix. IPv6 hosts are bracketed in
    # ``X-Forwarded-Host``; ``request.url.hostname`` returns them bare
    # (``::1``), so only split on a single colon.
    if host.startswith("["):
        host = host.partition("]")[0].lstrip("[")
    elif host.count(":") == 1:
        host = host.split(":")[0]
    return host.lower() in _LOOPBACK_HOSTS


def _set_workspace_cookie(
    response: Response, *, value: str, path: str, secure: bool, max_age: int
) -> None:
    """Issue the workspace session cookie.

    Cross-site iframe support requires ``SameSite=None; Secure``. Modern
    Chrome additionally requires ``Partitioned`` (CHIPS) for cookies set
    in third-party contexts; without it, the cookie may be silently
    dropped under third-party-cookie phase-out.

    In secure contexts (HTTPS or loopback) we set ``SameSite=None`` plus
    ``Secure`` — the only attribute combination browsers will store, so
    the same cookie works for both same-site and cross-site iframes. We
    always set ``HttpOnly`` so JS in workspace HTML can't read it back.

    In non-secure contexts (plain HTTP against a non-loopback host) we
    mint with ``SameSite=Lax`` instead: Chromium refuses to store any
    ``SameSite=None`` cookie without ``Secure``, so a ``None`` cookie
    would never be stored and the workspace preview would always 401
    (OpenHands/OpenHands#15567). ``Lax`` cookies are stored and sent on
    the same-site requests the canvas makes when served from the same
    origin; cross-site iframes remain unsupported on plain HTTP.
    """
    response.set_cookie(
        key=WORKSPACE_SESSION_COOKIE_NAME,
        value=value,
        max_age=max_age,
        path=path,
        secure=secure,
        httponly=True,
        samesite="none" if secure else "lax",
    )
    # Starlette plumbs ``partitioned`` through to ``http.cookies.Morsel``,
    # which only recognized the attribute starting in Python 3.14. We need
    # the flag on 3.12/3.13 too, so patch the ``Set-Cookie`` header in
    # place. Only meaningful when Secure is set — browsers ignore
    # Partitioned on non-Secure cookies.
    if secure:
        _append_partitioned_to_last_set_cookie(response)


def _append_partitioned_to_last_set_cookie(
    response: Response, cookie_name: str = WORKSPACE_SESSION_COOKIE_NAME
) -> None:
    """Append ``; Partitioned`` to the named Set-Cookie header.

    ``MutableHeaders`` doesn't expose an "edit by name" helper for
    duplicate-allowed headers, and we need to be careful not to clobber
    any other Set-Cookie headers a parent middleware might have queued.
    """
    raw = response.raw_headers
    for idx in range(len(raw) - 1, -1, -1):
        name, value = raw[idx]
        if name.lower() == b"set-cookie" and value.startswith(
            cookie_name.encode("latin-1") + b"="
        ):
            if b"partitioned" not in value.lower():
                raw[idx] = (name, value + b"; Partitioned")
            return


@auth_router.post(
    "/workspace-session",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        204: {"description": "Cookie set"},
        **error_responses({Unauthenticated: "Missing or invalid credential"}),
    },
)
@reads
async def create_workspace_session(
    request: Request,
    response: Response,
    principal: Annotated[Principal, Depends(check_api_credential)],
    sessions: Annotated[WorkspaceSessionStore, Depends(get_workspace_session_store)],
) -> Response:
    """Mint a workspace-scoped session cookie.

    Caller must already be authenticated by the parent router's dependency
    (``X-Session-API-Key`` or an ``api`` or ``api:read`` bearer JWT). The
    cookie carries the caller's role: a reader's cookie only reads. The cookie value
    is a random token, not the caller's credential. It does not expire for a
    session-key caller, whose key does not either, and never outlives the JWT
    for a JWT caller. It is only honored by the workspace routes and is
    HttpOnly so JS in workspace HTML cannot read it back.
    """
    if principal.kind is CredentialKind.INTERNAL:
        raise Unauthenticated()
    lifetime = None
    max_age = _COOKIE_MAX_AGE_SECONDS
    if principal.expires_at is not None:
        max_age = lifetime = int(principal.expires_at - time.time())
        if lifetime <= 0:
            raise Unauthenticated()
    _set_workspace_cookie(
        response,
        value=sessions.create(lifetime, principal),
        path=_cookie_path(request),
        secure=_request_is_secure_context(request),
        max_age=max_age,
    )
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@auth_router.delete(
    "/workspace-session",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={204: {"description": "Cookie cleared"}},
)
@reads
async def delete_workspace_session(request: Request, response: Response) -> Response:
    """Clear the workspace session cookie.

    Browsers identify cookies by ``(name, domain, path)``; the deletion
    cookie must therefore share the original cookie's attributes. We
    overwrite with an empty value and ``max_age=0`` so the browser drops
    it immediately.
    """
    _set_workspace_cookie(
        response,
        value="",
        path=_cookie_path(request),
        secure=_request_is_secure_context(request),
        max_age=0,
    )
    response.status_code = status.HTTP_204_NO_CONTENT
    return response
