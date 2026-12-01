"""Tests for the epic poem demo endpoint."""

from fastapi.testclient import TestClient

from openhands.agent_server.api import create_app
from openhands.agent_server.config import Config


def _client() -> TestClient:
    config = Config(session_api_keys=[])  # Disable authentication
    return TestClient(create_app(config), raise_server_exceptions=False)


def test_get_epic_poem_name_default(monkeypatch):
    monkeypatch.delenv("EPIC_POEM_NAME", raising=False)
    with _client() as client:
        response = client.get("/api/epic-poem/name")
    assert response.status_code == 200
    assert response.json() == {"name": "The OpenHands Epic"}


def test_get_epic_poem_name_env_override(monkeypatch):
    monkeypatch.setenv("EPIC_POEM_NAME", "The Preview Epic")
    with _client() as client:
        response = client.get("/api/epic-poem/name")
    assert response.status_code == 200
    assert response.json() == {"name": "The Preview Epic"}


def test_get_epic_poem_name_blank_env_falls_back(monkeypatch):
    monkeypatch.setenv("EPIC_POEM_NAME", "   ")
    with _client() as client:
        response = client.get("/api/epic-poem/name")
    assert response.status_code == 200
    assert response.json() == {"name": "The OpenHands Epic"}
