"""End-to-end tests for the workspace cookie auth flow.

Exercises the full ``create_app(Config(session_api_keys=...))`` wiring so
we cover both the new ``/api/auth/workspace-session`` endpoints and the
cookie-or-header dependency that gates the workspace static-file routes.
"""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from openhands.agent_server.api import create_app
from openhands.agent_server.auth import CredentialKind, Principal
from openhands.agent_server.config import Config
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import (
    WORKSPACE_SESSION_COOKIE_NAME,
    get_conversation_service,
)
from openhands.agent_server.event_service import EventService
from openhands.agent_server.session_key_hash import hash_session_api_key
from openhands.agent_server.workspace_session import (
    MAX_WORKSPACE_SESSIONS,
    WorkspaceSessionStore,
)
from openhands.sdk.utils.internal_credential import internal_credential_headers
from openhands.sdk.workspace import LocalWorkspace
from tests.agent_server.conftest import bearer


SESSION_KEY = "test-key-abc"


@pytest.fixture
def client_factory(tmp_path):
    """Build a TestClient with auth configured and one workspace served."""

    def _build(
        *,
        conversation_id: UUID,
        workspace_dir=None,
        web_url: str | None = None,
        auth_public_keys=(),
        session_api_keys=(SESSION_KEY,),
        session_api_key_hashes=(),
    ) -> TestClient:
        ws = workspace_dir if workspace_dir is not None else tmp_path

        event_service = AsyncMock(spec=EventService)
        event_service.stored = SimpleNamespace(
            workspace=LocalWorkspace(working_dir=str(ws))
        )
        conversation_service = AsyncMock(spec=ConversationService)

        async def _get_event_service(cid: UUID):
            if cid == conversation_id:
                return event_service
            return None

        conversation_service.get_event_service.side_effect = _get_event_service

        app = create_app(
            Config(
                session_api_keys=list(session_api_keys),
                session_api_key_hashes=list(session_api_key_hashes),
                auth_public_keys=list(auth_public_keys),
                web_url=web_url,
            )
        )
        # Override the lifespan-managed conversation service with our mock.
        app.dependency_overrides[get_conversation_service] = lambda: (
            conversation_service
        )
        return TestClient(app, raise_server_exceptions=False)

    return _build


@pytest.fixture
def workspace_with_index(tmp_path):
    (tmp_path / "index.html").write_text("<title>hello</title>")
    return tmp_path


def _workspace_url(cid: UUID, path: str = "index.html") -> str:
    return f"/api/conversations/{cid}/workspace/{path}"


# ---- baseline header behavior (regression coverage) -----------------------


def test_workspace_rejects_request_without_credentials(
    client_factory, workspace_with_index
):
    cid = uuid4()
    client = client_factory(conversation_id=cid, workspace_dir=workspace_with_index)

    assert client.get(_workspace_url(cid)).status_code == 401


def test_workspace_accepts_valid_header(client_factory, workspace_with_index):
    cid = uuid4()
    client = client_factory(conversation_id=cid, workspace_dir=workspace_with_index)

    resp = client.get(
        _workspace_url(cid),
        headers={"X-Session-API-Key": SESSION_KEY},
    )
    assert resp.status_code == 200
    assert resp.text == "<title>hello</title>"


def test_workspace_rejects_invalid_header(client_factory, workspace_with_index):
    cid = uuid4()
    client = client_factory(conversation_id=cid, workspace_dir=workspace_with_index)

    resp = client.get(
        _workspace_url(cid),
        headers={"X-Session-API-Key": "not-the-key"},
    )
    assert resp.status_code == 401


# ---- POST /api/auth/workspace-session -------------------------------------


def test_mint_session_requires_header(client_factory, workspace_with_index):
    client = client_factory(conversation_id=uuid4())

    resp = client.post("/api/auth/workspace-session")
    assert resp.status_code == 401
    assert "set-cookie" not in {k.lower() for k in resp.headers}


def test_mint_session_rejects_bad_header(client_factory):
    client = client_factory(conversation_id=uuid4())

    resp = client.post(
        "/api/auth/workspace-session",
        headers={"X-Session-API-Key": "wrong"},
    )
    assert resp.status_code == 401


def test_mint_session_never_hands_out_the_internal_credential(client_factory):
    client = client_factory(conversation_id=uuid4())

    resp = client.post(
        "/api/auth/workspace-session", headers=internal_credential_headers()
    )

    assert resp.status_code == 401
    assert "set-cookie" not in {k.lower() for k in resp.headers}


def test_mint_session_returns_cookie_attrs_over_https(client_factory):
    """Behind a TLS-terminating proxy that sets X-Forwarded-Proto=https,
    we issue the full cross-site iframe cookie attribute set."""
    client = client_factory(conversation_id=uuid4())

    resp = client.post(
        "/api/auth/workspace-session",
        headers={
            "X-Session-API-Key": SESSION_KEY,
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "agent.example.com",
        },
    )
    assert resp.status_code == 204

    set_cookie = resp.headers["set-cookie"]
    assert set_cookie.startswith(f"{WORKSPACE_SESSION_COOKIE_NAME}=")
    assert SESSION_KEY not in set_cookie
    assert "Max-Age=315360000" in set_cookie
    # Cross-site iframe requirements:
    assert "SameSite=none" in set_cookie
    assert "Secure" in set_cookie
    assert "Partitioned" in set_cookie
    # Defensive defaults:
    assert "HttpOnly" in set_cookie
    assert "Path=/api/conversations" in set_cookie


@pytest.mark.parametrize(
    "host_header",
    [
        "localhost",
        "localhost:8000",
        "127.0.0.1",
        "127.0.0.1:8000",
        "[::1]",
        "[::1]:8000",
    ],
)
def test_mint_session_marks_cookie_secure_on_loopback(client_factory, host_header):
    """Browsers (per the Secure Contexts spec) accept ``Secure`` cookies
    on plain-HTTP loopback origins. Issuing Secure here lets local dev
    against ``http://localhost`` actually receive the cookie, which a
    ``SameSite=None`` non-Secure cookie would not."""
    client = client_factory(conversation_id=uuid4())

    resp = client.post(
        "/api/auth/workspace-session",
        headers={"X-Session-API-Key": SESSION_KEY, "Host": host_header},
    )
    assert resp.status_code == 204

    set_cookie = resp.headers["set-cookie"]
    assert "Secure" in set_cookie
    assert "Partitioned" in set_cookie


def test_mint_session_marks_cookie_secure_on_forwarded_ipv6_loopback(
    client_factory,
):
    """A bracketed IPv6 loopback in ``X-Forwarded-Host`` is a secure context."""
    client = client_factory(conversation_id=uuid4())

    resp = client.post(
        "/api/auth/workspace-session",
        headers={
            "X-Session-API-Key": SESSION_KEY,
            "Host": "agent.example.com",
            "X-Forwarded-Host": "[::1]:8000",
        },
    )
    assert resp.status_code == 204

    set_cookie = resp.headers["set-cookie"]
    assert "Secure" in set_cookie
    assert "Partitioned" in set_cookie


def test_mint_session_over_remote_plain_http_uses_lax(client_factory):
    """On non-HTTPS to a non-loopback host we don't claim Secure — the
    browser would reject a Secure cookie over plain HTTP anyway. We also
    mint with ``SameSite=Lax`` instead of ``None``: Chromium refuses to
    store any ``SameSite=None`` cookie without ``Secure``, so a ``None``
    cookie would never be stored and the workspace preview would always
    401 (OpenHands/OpenHands#15567). ``Lax`` keeps the cookie usable for
    the same-site workspace requests the canvas makes when served from
    the same origin; cross-site embedding remains unsupported on plain
    HTTP."""
    client = client_factory(conversation_id=uuid4())

    resp = client.post(
        "/api/auth/workspace-session",
        headers={
            "X-Session-API-Key": SESSION_KEY,
            "Host": "agent.example.com",
        },
    )
    assert resp.status_code == 204

    set_cookie = resp.headers["set-cookie"]
    assert "SameSite=lax" in set_cookie
    assert "SameSite=none" not in set_cookie
    assert "Secure" not in set_cookie
    assert "Partitioned" not in set_cookie


def test_workspace_accepts_cookie_over_remote_plain_http(
    client_factory, workspace_with_index
):
    """End-to-end regression for OpenHands/OpenHands#15567: over plain
    HTTP to a non-loopback host, mint the cookie with the Host header a
    LAN browser would send, then load the workspace preview using only
    the cookie."""
    cid = uuid4()
    client = client_factory(conversation_id=cid, workspace_dir=workspace_with_index)

    mint = client.post(
        "/api/auth/workspace-session",
        headers={"X-Session-API-Key": SESSION_KEY, "Host": "192.168.1.50:8000"},
    )
    assert mint.status_code == 204
    set_cookie = mint.headers["set-cookie"]
    assert "Secure" not in set_cookie
    assert "SameSite=lax" in set_cookie
    assert WORKSPACE_SESSION_COOKIE_NAME in mint.cookies

    resp = client.get(_workspace_url(cid))
    assert resp.status_code == 200
    assert resp.text == "<title>hello</title>"


# ---- Cookie auth on workspace router --------------------------------------


def test_workspace_accepts_valid_cookie(client_factory, workspace_with_index):
    cid = uuid4()
    client = client_factory(conversation_id=cid, workspace_dir=workspace_with_index)

    mint = client.post(
        "/api/auth/workspace-session",
        headers={"X-Session-API-Key": SESSION_KEY},
    )
    assert mint.status_code == 204
    assert WORKSPACE_SESSION_COOKIE_NAME in mint.cookies

    # Now fetch with ONLY the cookie -- no X-Session-API-Key header.
    resp = client.get(_workspace_url(cid))
    assert resp.status_code == 200
    assert resp.text == "<title>hello</title>"


def test_workspace_rejects_bogus_cookie(client_factory, workspace_with_index):
    cid = uuid4()
    client = client_factory(conversation_id=cid, workspace_dir=workspace_with_index)

    client.cookies.set(WORKSPACE_SESSION_COOKIE_NAME, "definitely-wrong")
    resp = client.get(_workspace_url(cid))
    assert resp.status_code == 401


def test_cookie_path_includes_root_path(client_factory, workspace_with_index):
    """Behind a path prefix the browser uses the prefixed workspace URLs, so
    the cookie must be scoped to them or it is never sent back."""
    cid = uuid4()
    client = client_factory(
        conversation_id=cid,
        workspace_dir=workspace_with_index,
        web_url="http://127.0.0.1/qa-prefix",
    )

    mint = client.post(
        "/qa-prefix/api/auth/workspace-session",
        headers={"X-Session-API-Key": SESSION_KEY},
    )
    assert mint.status_code == 204
    assert "Path=/qa-prefix/api/conversations" in mint.headers["set-cookie"]

    # The client's cookie jar honors Path, like a browser.
    resp = client.get(f"/qa-prefix{_workspace_url(cid)}")
    assert resp.status_code == 200
    assert resp.text == "<title>hello</title>"

    # The value stays valid on the unprefixed URL (what a prefix-stripping
    # proxy forwards) when the cookie is presented there.
    minted = client.cookies[WORKSPACE_SESSION_COOKIE_NAME]
    client.cookies.clear()
    client.cookies.set(WORKSPACE_SESSION_COOKIE_NAME, minted)
    assert client.get(_workspace_url(cid)).status_code == 200

    cleared = client.delete(
        "/qa-prefix/api/auth/workspace-session",
        headers={"X-Session-API-Key": SESSION_KEY},
    )
    assert "Path=/qa-prefix/api/conversations" in cleared.headers["set-cookie"]


# ---- Cookie is rejected by non-workspace endpoints ------------------------


def test_cookie_does_not_authenticate_other_api_endpoints(client_factory):
    """The cookie must only be honored by the workspace router. The rest of
    the API continues to require the X-Session-API-Key header so we don't
    add a CSRF surface to state-changing endpoints."""
    client = client_factory(conversation_id=uuid4())

    mint = client.post(
        "/api/auth/workspace-session",
        headers={"X-Session-API-Key": SESSION_KEY},
    )
    assert mint.status_code == 204

    # /api/conversations is gated by the header-only dependency.
    resp = client.get("/api/conversations")
    assert resp.status_code == 401


# ---- DELETE clears the cookie ---------------------------------------------


def test_delete_session_clears_cookie(client_factory):
    client = client_factory(conversation_id=uuid4())

    resp = client.delete(
        "/api/auth/workspace-session",
        headers={"X-Session-API-Key": SESSION_KEY},
    )
    assert resp.status_code == 204
    # Cookie cleared via Max-Age=0 with matching attributes.
    set_cookie = resp.headers["set-cookie"]
    assert f'{WORKSPACE_SESSION_COOKIE_NAME}=""' in set_cookie
    assert "Max-Age=0" in set_cookie
    assert "Path=/api/conversations" in set_cookie


# ---- The cookie is a session token, not a credential ----------------------


def test_cookie_value_is_not_the_session_key(client_factory, workspace_with_index):
    cid = uuid4()
    client = client_factory(conversation_id=cid, workspace_dir=workspace_with_index)

    client.post(
        "/api/auth/workspace-session", headers={"X-Session-API-Key": SESSION_KEY}
    )

    assert client.cookies[WORKSPACE_SESSION_COOKIE_NAME] != SESSION_KEY


def test_session_key_in_cookie_still_opens_workspace_files(
    client_factory, workspace_with_index
):
    """Cookies minted by older servers carry the session key and keep working."""
    cid = uuid4()
    client = client_factory(conversation_id=cid, workspace_dir=workspace_with_index)

    client.cookies.set(WORKSPACE_SESSION_COOKIE_NAME, SESSION_KEY)

    assert client.get(_workspace_url(cid)).status_code == 200
    assert client.get("/api/conversations").status_code == 401


def test_session_key_cookie_does_not_expire(
    client_factory, workspace_with_index, monkeypatch
):
    cid = uuid4()
    client = client_factory(conversation_id=cid, workspace_dir=workspace_with_index)
    client.post(
        "/api/auth/workspace-session", headers={"X-Session-API-Key": SESSION_KEY}
    )
    assert client.get(_workspace_url(cid)).status_code == 200

    now = time.time()
    monkeypatch.setattr(
        "openhands.agent_server.workspace_session.time.time",
        lambda: now + 5 * 365 * 24 * 3600,
    )

    assert client.get(_workspace_url(cid)).status_code == 200


def test_each_mint_issues_a_distinct_token(client_factory):
    client = client_factory(conversation_id=uuid4())
    tokens = set()

    for _ in range(2):
        client.cookies.clear()
        client.post(
            "/api/auth/workspace-session", headers={"X-Session-API-Key": SESSION_KEY}
        )
        tokens.add(client.cookies[WORKSPACE_SESSION_COOKIE_NAME])

    assert len(tokens) == 2


# ---- JWT callers -----------------------------------------------------------


def test_jwt_caller_mints_a_cookie_that_opens_the_workspace(
    client_factory, workspace_with_index, es384
):
    cid = uuid4()
    client = client_factory(
        conversation_id=cid,
        workspace_dir=workspace_with_index,
        auth_public_keys=[es384.public_key_config()],
    )

    mint = client.post("/api/auth/workspace-session", headers=bearer(es384.token()))

    assert mint.status_code == 204
    assert client.get(_workspace_url(cid)).status_code == 200
    assert client.get("/api/conversations").status_code == 401


@pytest.mark.parametrize("claims", [{"exp": 1}, {"scope": "init"}])
def test_invalid_jwt_cannot_mint_a_cookie(client_factory, es384, claims):
    client = client_factory(
        conversation_id=uuid4(),
        auth_public_keys=[es384.public_key_config(scopes=["api", "init"])],
    )

    resp = client.post(
        "/api/auth/workspace-session", headers=bearer(es384.token(**claims))
    )

    assert resp.status_code == 401
    assert "set-cookie" not in {k.lower() for k in resp.headers}


def test_workspace_accepts_bearer_jwt(client_factory, workspace_with_index, es384):
    cid = uuid4()
    client = client_factory(
        conversation_id=cid,
        workspace_dir=workspace_with_index,
        auth_public_keys=[es384.public_key_config(scopes=["api", "init"])],
    )

    ok = client.get(_workspace_url(cid), headers=bearer(es384.token()))
    init_scope = client.get(
        _workspace_url(cid), headers=bearer(es384.token(scope="init"))
    )

    assert ok.status_code == 200
    assert init_scope.status_code == 401


def test_cookie_minted_by_a_jwt_never_outlives_the_jwt(
    client_factory, workspace_with_index, es384, monkeypatch
):
    cid = uuid4()
    client = client_factory(
        conversation_id=cid,
        workspace_dir=workspace_with_index,
        auth_public_keys=[es384.public_key_config()],
    )
    exp = int(time.time()) + 120

    mint = client.post(
        "/api/auth/workspace-session", headers=bearer(es384.token(exp=exp))
    )

    assert mint.status_code == 204
    max_age = int(mint.headers["set-cookie"].split("Max-Age=")[1].split(";")[0])
    assert 0 < max_age <= 120
    assert client.get(_workspace_url(cid)).status_code == 200

    monkeypatch.setattr(
        "openhands.agent_server.workspace_session.time.time", lambda: exp + 1
    )

    assert client.get(_workspace_url(cid)).status_code == 401


def test_jwt_within_clock_leeway_of_expiry_cannot_mint_a_cookie(client_factory, es384):
    client = client_factory(
        conversation_id=uuid4(), auth_public_keys=[es384.public_key_config()]
    )
    just_expired = es384.token(exp=int(time.time()) - 5)

    resp = client.post("/api/auth/workspace-session", headers=bearer(just_expired))

    assert resp.status_code == 401
    assert "set-cookie" not in {k.lower() for k in resp.headers}


def test_session_store_evicts_the_oldest_non_expiring_session():
    store = WorkspaceSessionStore()

    principal = Principal(CredentialKind.SESSION_API_KEY)
    tokens = [store.create(None, principal) for _ in range(MAX_WORKSPACE_SESSIONS + 1)]

    assert store.lookup(tokens[0]) is None
    assert store.lookup(tokens[1]) == principal
    assert store.lookup(tokens[-1]) == principal


def test_hashed_session_key_mints_a_random_cookie_that_opens_workspace_files(
    client_factory, workspace_with_index
):
    cid = uuid4()
    client = client_factory(
        conversation_id=cid,
        workspace_dir=workspace_with_index,
        session_api_keys=(),
        session_api_key_hashes=(hash_session_api_key(SESSION_KEY),),
    )
    headers = {"X-Session-API-Key": SESSION_KEY}

    assert client.post("/api/auth/workspace-session").status_code == 401
    wrong = client.post(
        "/api/auth/workspace-session", headers={"X-Session-API-Key": "wrong"}
    )
    assert wrong.status_code == 401
    minted = client.post("/api/auth/workspace-session", headers=headers)
    assert minted.status_code == 204

    cookie = client.cookies[WORKSPACE_SESSION_COOKIE_NAME]
    assert cookie not in (SESSION_KEY, hash_session_api_key(SESSION_KEY))
    assert client.get(_workspace_url(cid)).status_code == 200
    assert client.get("/api/conversations").status_code == 401
