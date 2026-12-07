"""Public-key (JWT) authentication of the regular ``/api/*`` routes."""

import base64
import hashlib
import hmac
import json
import time

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from joserfc import jwk, jwt
from pydantic import SecretStr, ValidationError

from openhands.agent_server.api import create_app
from openhands.agent_server.auth import CredentialKind, auth_enabled, authenticate
from openhands.agent_server.config import Config
from openhands.agent_server.jwt_auth import AuthPublicKey


ISSUER = "https://issuer.example"
AUDIENCE = "agent-server"


class Issuer:
    """A token issuer holding the private key; the server only gets the public."""

    def __init__(self, key: jwk.ECKey | jwk.OKPKey, alg: str, kid: str):
        self.key = key
        self.alg = alg
        self.kid = kid

    def public_key_config(self, **overrides) -> AuthPublicKey:
        fields = {
            "kid": self.kid,
            "public_key": self.key.as_pem(private=False).decode(),
            "issuer": ISSUER,
            "audience": AUDIENCE,
        }
        return AuthPublicKey(**{**fields, **overrides})

    def token(self, *, header: dict | None = None, **claims) -> str:
        now = int(time.time())
        payload = {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "sub": "orchestrator",
            "scope": "api",
            "nbf": now - 5,
            "exp": now + 300,
            **claims,
        }
        payload = {name: value for name, value in payload.items() if value is not None}
        return jwt.encode(
            {"alg": self.alg, "kid": self.kid, **(header or {})},
            payload,
            self.key,
            algorithms=[self.alg],
        )


@pytest.fixture
def es384() -> Issuer:
    return Issuer(jwk.ECKey.generate_key("P-384"), "ES384", "ec-1")


@pytest.fixture
def eddsa() -> Issuer:
    return Issuer(jwk.OKPKey.generate_key("Ed25519"), "EdDSA", "ed-1")


def _segment(value: dict) -> str:
    raw = json.dumps(value).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def config_for(*issuers: Issuer, **overrides) -> Config:
    return Config(
        session_api_keys=[],
        auth_public_keys=[issuer.public_key_config() for issuer in issuers],
        **overrides,
    )


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_valid_token_authenticates_as_jwt_principal(es384):
    principal = authenticate(config_for(es384), bearer_token=es384.token())

    assert principal is not None
    assert principal.kind is CredentialKind.JWT
    assert principal.subject == "orchestrator"


def test_eddsa_token_authenticates(eddsa):
    assert authenticate(config_for(eddsa), bearer_token=eddsa.token()) is not None


@pytest.mark.parametrize(
    "claims",
    [
        pytest.param({"exp": int(time.time()) - 3600}, id="expired"),
        pytest.param(
            {"nbf": int(time.time()) + 3600, "exp": int(time.time()) + 3900},
            id="not-yet-valid",
        ),
        pytest.param({"aud": "someone-else"}, id="wrong-audience"),
        pytest.param({"iss": "https://evil.example"}, id="wrong-issuer"),
        pytest.param({"exp": None}, id="missing-exp"),
        pytest.param({"nbf": None}, id="missing-nbf"),
        pytest.param({"aud": None}, id="missing-audience"),
        pytest.param({"iss": None}, id="missing-issuer"),
        pytest.param({"scope": None}, id="missing-scope"),
        pytest.param({"scope": "api init"}, id="scope-not-permitted-by-key"),
        pytest.param(
            {"nbf": int(time.time()) - 5, "exp": int(time.time()) + 7200},
            id="lifetime-over-maximum",
        ),
    ],
)
def test_invalid_claims_are_rejected(es384, claims):
    assert authenticate(config_for(es384), bearer_token=es384.token(**claims)) is None


def test_token_for_another_scope_is_rejected(es384):
    config = Config(
        auth_public_keys=[es384.public_key_config(scopes=["api", "init"])],
    )
    token = es384.token(scope="init")

    assert authenticate(config, bearer_token=token) is None
    assert authenticate(config, bearer_token=token, scope="init") is not None


def test_unknown_kid_is_rejected(es384):
    token = es384.token(header={"kid": "other"})

    assert authenticate(config_for(es384), bearer_token=token) is None


def test_missing_kid_is_rejected(es384):
    token = jwt.encode(
        {"alg": "ES384"},
        {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "scope": "api",
            "nbf": int(time.time()) - 5,
            "exp": int(time.time()) + 300,
        },
        es384.key,
        algorithms=["ES384"],
    )

    assert authenticate(config_for(es384), bearer_token=token) is None


def test_token_signed_by_another_key_is_rejected(es384):
    impostor = Issuer(jwk.ECKey.generate_key("P-384"), "ES384", es384.kid)

    assert authenticate(config_for(es384), bearer_token=impostor.token()) is None


def test_alg_none_is_rejected(es384):
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "scope": "api",
        "nbf": now - 5,
        "exp": now + 300,
    }

    def segment(value: dict) -> str:

        raw = json.dumps(value).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    token = f"{segment({'alg': 'none', 'kid': es384.kid})}.{segment(claims)}."

    assert authenticate(config_for(es384), bearer_token=token) is None


def test_hs256_signed_with_public_key_bytes_is_rejected(es384):
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "scope": "api",
        "nbf": now - 5,
        "exp": now + 300,
    }
    signing_input = f"{_segment({'alg': 'HS256', 'kid': es384.kid})}.{_segment(claims)}"
    mac = hmac.new(
        es384.key.as_pem(private=False), signing_input.encode(), hashlib.sha256
    ).digest()
    forged = f"{signing_input}.{base64.urlsafe_b64encode(mac).rstrip(b'=').decode()}"

    assert authenticate(config_for(es384), bearer_token=forged) is None


def test_garbage_bearer_token_is_rejected(es384):
    assert authenticate(config_for(es384), bearer_token="not-a-jwt") is None


def test_rotation_accepts_every_configured_key_until_one_is_removed(es384, eddsa):
    both = config_for(es384, eddsa)

    assert authenticate(both, bearer_token=es384.token()) is not None
    assert authenticate(both, bearer_token=eddsa.token()) is not None

    only_new = config_for(eddsa)
    assert authenticate(only_new, bearer_token=es384.token()) is None
    assert authenticate(only_new, bearer_token=eddsa.token()) is not None


def test_jwk_public_key_is_accepted(es384):
    config = Config(
        auth_public_keys=[
            es384.public_key_config(
                public_key=json.dumps(es384.key.as_dict(private=False))
            )
        ]
    )

    assert authenticate(config, bearer_token=es384.token()) is not None


def test_session_key_keeps_working_next_to_public_keys(es384):
    config = Config(
        session_api_keys=["secret"], auth_public_keys=[es384.public_key_config()]
    )

    assert authenticate(config, "secret") is not None
    assert authenticate(config, "wrong") is None
    assert authenticate(config, bearer_token=es384.token()) is not None


def test_jwt_is_not_read_from_session_key_sources(es384):
    assert authenticate(config_for(es384), es384.token()) is None


def test_public_keys_alone_make_the_server_authenticated(es384):
    config = config_for(es384)

    assert auth_enabled(config)
    assert authenticate(config) is None


def test_bearer_token_is_ignored_without_public_keys():
    config = Config(session_api_keys=["secret"])

    assert authenticate(config, bearer_token="anything") is None
    assert authenticate(config, "secret", bearer_token="anything") is not None


def test_private_key_is_refused_as_public_key(es384):
    with pytest.raises(ValidationError):
        es384.public_key_config(public_key=json.dumps(es384.key.as_dict(private=True)))
    with pytest.raises(ValidationError):
        es384.public_key_config(public_key=es384.key.as_pem(private=True).decode())


def test_unsupported_curve_is_refused():
    p256 = ec.generate_private_key(ec.SECP256R1())
    pem = jwk.ECKey.import_key(p256).as_pem(private=False).decode()

    with pytest.raises(ValidationError):
        AuthPublicKey(kid="k", public_key=pem, issuer=ISSUER, audience=AUDIENCE)


def test_duplicate_kids_are_refused(es384):
    key = es384.public_key_config()

    with pytest.raises(ValidationError):
        Config(auth_public_keys=[key, key])


@pytest.fixture
def client(es384) -> TestClient:
    app = create_app(
        Config(
            session_api_keys=["session-key"],
            auth_public_keys=[es384.public_key_config()],
        )
    )
    return TestClient(app, raise_server_exceptions=False)


def test_api_accepts_bearer_jwt(client, es384):
    response = client.get("/api/conversations", headers=bearer(es384.token()))

    assert response.status_code != 401


def test_api_rejects_expired_bearer_jwt(client, es384):
    token = es384.token(exp=int(time.time()) - 3600)

    assert client.get("/api/conversations", headers=bearer(token)).status_code == 401


def test_api_rejects_init_scoped_jwt(es384):
    app = create_app(
        Config(
            auth_public_keys=[es384.public_key_config(scopes=["api", "init"])],
        )
    )
    client = TestClient(app, raise_server_exceptions=False)

    response = client.get(
        "/api/conversations", headers=bearer(es384.token(scope="init"))
    )

    assert response.status_code == 401


def test_api_session_key_still_accepted(client):
    response = client.get(
        "/api/conversations", headers={"X-Session-API-Key": "session-key"}
    )

    assert response.status_code != 401


def test_api_without_credentials_is_rejected_when_only_public_keys_configured(es384):
    app = create_app(config_for(es384))
    client = TestClient(app, raise_server_exceptions=False)

    assert client.get("/api/conversations").status_code == 401


def test_workspace_session_cookie_is_not_minted_for_jwt_callers(client, es384):
    response = client.post("/api/auth/workspace-session", headers=bearer(es384.token()))

    assert response.status_code == 401
    assert "set-cookie" not in response.headers


def test_openapi_documents_bearer_scheme(client):
    schemes = client.get("/openapi.json").json()["components"]["securitySchemes"]

    assert any(
        scheme["type"] == "http" and scheme["scheme"] == "bearer"
        for scheme in schemes.values()
    )


def test_bearer_jwt_is_not_accepted_by_the_workspace_cookie_routes(client, es384):
    response = client.get(
        "/api/conversations/00000000-0000-0000-0000-000000000000/workspace",
        headers=bearer(es384.token()),
    )

    assert response.status_code == 401


@pytest.fixture
def dormant_app(tmp_path, monkeypatch):
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "persistence"))

    def build(*issuers: Issuer, **overrides) -> TestClient:
        config = Config(
            deferred_init=True,
            auth_public_keys=[
                issuer.public_key_config(scopes=["api", "init"]) for issuer in issuers
            ],
            conversations_path=tmp_path / "conversations",
            bash_events_dir=tmp_path / "bash",
            enable_vscode=False,
            preload_tools=False,
            **overrides,
        )
        return TestClient(create_app(config), raise_server_exceptions=False)

    return build


def test_dormant_server_is_initialized_by_init_scoped_jwt(dormant_app, es384):
    with dormant_app(es384) as client:
        response = client.post(
            "/api/init", json={}, headers=bearer(es384.token(scope="init"))
        )

        assert response.status_code == 200
        assert client.get("/api/init").json()["state"] == "ready"


def test_dormant_server_accepts_api_jwt_only_after_init(dormant_app, es384):
    with dormant_app(es384) as client:
        api_token = bearer(es384.token(scope="api"))

        assert (
            client.get("/api/conversations/search", headers=api_token).status_code
            == 503
        )
        client.post("/api/init", json={}, headers=bearer(es384.token(scope="init")))

        assert (
            client.get("/api/conversations/search", headers=api_token).status_code
            == 200
        )


def test_init_rejects_api_scoped_jwt(dormant_app, es384):
    with dormant_app(es384) as client:
        response = client.post(
            "/api/init", json={}, headers=bearer(es384.token(scope="api"))
        )

        assert response.status_code == 401
        assert client.get("/api/init").json()["state"] == "dormant"


def test_init_rejects_jwt_from_an_unknown_key(dormant_app, es384):
    impostor = Issuer(jwk.ECKey.generate_key("P-384"), "ES384", es384.kid)
    with dormant_app(es384) as client:
        response = client.post(
            "/api/init", json={}, headers=bearer(impostor.token(scope="init"))
        )

        assert response.status_code == 401


def test_init_is_not_open_when_only_public_keys_are_configured(dormant_app, es384):
    with dormant_app(es384) as client:
        assert client.post("/api/init", json={}).status_code == 401
        assert client.get("/api/init").json()["state"] == "dormant"


def test_init_still_accepts_secret_key_next_to_public_keys(dormant_app, es384):
    with dormant_app(es384, secret_key=SecretStr("bootstrap")) as client:
        assert client.post("/api/init", json={}).status_code == 401
        response = client.post(
            "/api/init", json={}, headers={"X-Init-API-Key": "bootstrap"}
        )

        assert response.status_code == 200
