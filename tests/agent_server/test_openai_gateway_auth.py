"""Credentials accepted by the OpenAI-compatible gateway."""

import pytest
from fastapi.testclient import TestClient

from openhands.agent_server.api import create_app
from openhands.agent_server.config import Config
from openhands.agent_server.session_key_hash import hash_session_api_key
from tests.agent_server.conftest import Issuer, bearer


@pytest.fixture
def client(es384: Issuer) -> TestClient:
    config = Config(
        session_api_keys=["session-key"],
        auth_public_keys=[es384.public_key_config(scopes=["api", "init"])],
    )
    return TestClient(create_app(config), raise_server_exceptions=False)


def test_valid_jwt_bearer_is_accepted(client, es384):
    assert client.get("/v1/models", headers=bearer(es384.token())).status_code == 200


@pytest.mark.parametrize(
    "token_claims",
    [{"exp": 1}, {"scope": "init"}, {"aud": "someone-else"}],
    ids=["expired", "init-scope", "wrong-audience"],
)
def test_invalid_jwt_bearer_is_rejected(client, es384, token_claims):
    response = client.get("/v1/models", headers=bearer(es384.token(**token_claims)))

    assert response.status_code == 401


def test_garbage_bearer_is_rejected(client):
    assert client.get("/v1/models", headers=bearer("garbage")).status_code == 401


def test_session_key_is_accepted_as_bearer_and_as_header(client):
    assert client.get("/v1/models", headers=bearer("session-key")).status_code == 200
    header = {"X-Session-API-Key": "session-key"}
    assert client.get("/v1/models", headers=header).status_code == 200


def test_jwt_in_the_session_key_header_is_rejected(client, es384):
    response = client.get("/v1/models", headers={"X-Session-API-Key": es384.token()})

    assert response.status_code == 401


def test_key_whose_hash_is_configured_is_accepted_as_bearer_and_as_header():
    config = Config(
        session_api_keys=[],
        session_api_key_hashes=[hash_session_api_key("session-key")],
    )
    client = TestClient(create_app(config), raise_server_exceptions=False)

    assert client.get("/v1/models", headers=bearer("session-key")).status_code == 200
    header = {"X-Session-API-Key": "session-key"}
    assert client.get("/v1/models", headers=header).status_code == 200
    assert client.get("/v1/models", headers=bearer("wrong")).status_code == 401
    assert client.get("/v1/models").status_code == 401
