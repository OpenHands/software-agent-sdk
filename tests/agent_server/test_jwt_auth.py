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
from tests.agent_server.conftest import (
    AUDIENCE,
    ISSUER,
    Issuer,
    bearer,
    config_for,
)


def _segment(value: dict) -> str:
    raw = json.dumps(value).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def test_valid_token_authenticates_as_jwt_principal(es384):
    principal = authenticate(config_for(es384), bearer_token=es384.token())

    assert principal is not None
    assert principal.kind is CredentialKind.JWT
    assert principal.subject == "orchestrator"


def test_jwt_principal_carries_the_token_expiry(es384):
    exp = int(time.time()) + 120

    principal = authenticate(config_for(es384), bearer_token=es384.token(exp=exp))

    assert principal is not None
    assert principal.expires_at == exp


def test_session_key_principal_has_no_expiry():
    config = Config(session_api_keys=["session-key"])

    principal = authenticate(config, "session-key")

    assert principal is not None
    assert principal.expires_at is None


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


def test_openapi_documents_bearer_scheme(client):
    schemes = client.get("/openapi.json").json()["components"]["securitySchemes"]

    assert any(
        scheme["type"] == "http" and scheme["scheme"] == "bearer"
        for scheme in schemes.values()
    )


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


def _init_with_keys(client, issuer, *delivered: Issuer, **keys):
    body = {
        "auth_public_keys": [
            key.public_key_config(scopes=["api"]).model_dump(mode="json")
            for key in delivered
        ],
        **keys,
    }
    return client.post(
        "/api/init", json=body, headers=bearer(issuer.token(scope="init"))
    )


def test_init_delivers_public_keys_that_replace_the_boot_keys(
    dormant_app, es384, eddsa
):
    with dormant_app(es384) as client:
        assert _init_with_keys(client, es384, eddsa).status_code == 200

        runtime_api = "/api/conversations/search"
        assert client.get(runtime_api, headers=bearer(eddsa.token())).status_code == 200
        assert client.get(runtime_api, headers=bearer(es384.token())).status_code == 401


def test_init_keeps_boot_keys_when_none_are_delivered(dormant_app, es384):
    with dormant_app(es384) as client:
        client.post("/api/init", json={}, headers=bearer(es384.token(scope="init")))

        response = client.get(
            "/api/conversations/search", headers=bearer(es384.token())
        )

        assert response.status_code == 200


def test_init_scoped_jwt_is_rejected_on_api_after_init(dormant_app, es384):
    with dormant_app(es384) as client:
        init_token = bearer(es384.token(scope="init"))
        client.post("/api/init", json={}, headers=init_token)

        response = client.get("/api/conversations/search", headers=init_token)

        assert response.status_code == 401


def test_init_rejects_duplicate_key_ids_and_stays_dormant(dormant_app, es384):
    with dormant_app(es384) as client:
        response = _init_with_keys(client, es384, es384, es384)

        assert response.status_code == 422
        assert client.get("/api/init").json()["state"] == "dormant"


def test_init_rejects_a_private_key_as_public_key(dormant_app, es384):
    with dormant_app(es384) as client:
        private = es384.public_key_config().model_dump(mode="json")
        private["public_key"] = es384.key.as_pem(private=True).decode()

        response = client.post(
            "/api/init",
            json={"auth_public_keys": [private]},
            headers=bearer(es384.token(scope="init")),
        )

        assert response.status_code == 422
        assert client.get("/api/init").json()["state"] == "dormant"


def test_init_binds_the_server_to_an_audience_unique_to_it(dormant_app, es384, eddsa):
    server_key = eddsa.public_key_config(audience="server-42", issuer="https://other")
    with dormant_app(es384) as client:
        response = client.post(
            "/api/init",
            json={"auth_public_keys": [server_key.model_dump(mode="json")]},
            headers=bearer(es384.token(scope="init")),
        )
        assert response.status_code == 200

        def status(token: str) -> int:
            return client.get(
                "/api/conversations/count", headers=bearer(token)
            ).status_code

        assert status(eddsa.token(aud="server-42", iss="https://other")) == 200
        assert status(eddsa.token(aud="server-43", iss="https://other")) == 401
        assert status(eddsa.token(aud="agent-server", iss="https://other")) == 401


def test_init_with_session_keys_drops_the_boot_keys(dormant_app, es384):
    with dormant_app(es384) as client:
        response = client.post(
            "/api/init",
            json={"session_api_keys": ["user-key"]},
            headers=bearer(es384.token(scope="init")),
        )
        assert response.status_code == 200

        count = "/api/conversations/count"
        assert (
            client.get(count, headers={"X-Session-API-Key": "user-key"}).status_code
            == 200
        )
        assert client.get(count, headers=bearer(es384.token())).status_code == 401


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"auth_public_keys": []}, id="empty-public-keys"),
        pytest.param({"session_api_keys": []}, id="empty-session-keys"),
    ],
)
def test_init_cannot_leave_the_server_without_a_credential(dormant_app, es384, body):
    with dormant_app(es384) as client:
        response = client.post(
            "/api/init", json=body, headers=bearer(es384.token(scope="init"))
        )

        assert response.status_code == 422
        assert client.get("/api/init").json()["state"] == "dormant"
