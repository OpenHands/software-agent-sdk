"""Projects behind the ``projects`` experimental feature (off by default)."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from openhands.agent_server.api import create_app
from openhands.agent_server.config import Config
from openhands.agent_server.experimental_features import (
    feature_enabled_now,
    find_experimental_feature,
    is_enabled,
)
from openhands.agent_server.persistence import PersistedSettings, ServerStores
from openhands.agent_server.project_board import ConversationOutcomeSubscriber
from openhands.sdk import Message, TextContent
from openhands.sdk.event import MessageEvent


pytestmark = pytest.mark.projects_off


def test_projects_is_an_experimental_feature_off_by_default():
    assert find_experimental_feature("projects") is not None
    assert not is_enabled({}, "projects")


def _app(tmp_path) -> TestClient:
    config = Config(
        static_files_path=None,
        conversations_path=tmp_path / "conversations",
    )
    return TestClient(create_app(config))


def test_projects_api_answers_404_while_off(tmp_path):
    with _app(tmp_path) as client:
        assert client.get("/api/projects").status_code == 404
        assert client.post("/api/projects", json={"name": "p"}).status_code == 404


def test_projects_api_follows_the_switch_at_once(tmp_path):
    with _app(tmp_path) as client:
        assert client.get("/api/projects").status_code == 404
        response = client.patch(
            "/api/settings/experimental/projects", json={"enabled": True}
        )
        assert response.status_code == 200, response.text
        assert client.get("/api/projects").status_code == 200


@pytest.mark.asyncio
async def test_feature_enabled_now_reads_the_stored_switch(tmp_path, monkeypatch):
    monkeypatch.delenv("OH_RUNTIME_EXPERIMENTAL_FEATURES", raising=False)
    store = ServerStores.from_config(Config(conversations_path=tmp_path / "c")).settings
    assert await feature_enabled_now("projects", store) is False
    settings = store.load() or PersistedSettings()
    store.save(
        settings.model_copy(update={"experimental_features": {"projects": True}})
    )
    assert await feature_enabled_now("projects", store) is True


@pytest.mark.asyncio
async def test_feature_enabled_now_uses_host_switches_in_a_runtime(monkeypatch):
    monkeypatch.setenv("OH_RUNTIME_EXPERIMENTAL_FEATURES", '{"projects": true}')
    assert await feature_enabled_now("projects", None) is True
    monkeypatch.setenv("OH_RUNTIME_EXPERIMENTAL_FEATURES", "{}")
    assert await feature_enabled_now("projects", None) is False


@pytest.mark.asyncio
async def test_no_wake_ups_while_off():
    """The board subscriber is Projects' one hook: off, it tells no one."""
    told: list[object] = []

    async def tell(*args):
        told.append(args)

    async def off() -> bool:
        return False

    tags = {"project": uuid4().hex}

    async def set_tag(_cid, key, value, **_kw):
        if value is None:
            tags.pop(key, None)
        else:
            tags[key] = value

    subscriber = ConversationOutcomeSubscriber(
        conversation_id=uuid4(),
        tags=lambda: tags,
        set_tag=set_tag,
        on_finished=tell,
        on_user_message=tell,
        on_stopped=tell,
        is_member=off,
    )
    await subscriber(
        MessageEvent(
            source="user",
            llm_message=Message(role="user", content=[TextContent(text="Hi")]),
        )
    )
    await subscriber.drain()
    assert told == []


def test_client_writes_while_off_cannot_add_project_members(tmp_path):
    switch = "/api/settings/experimental/projects"
    with _app(tmp_path) as client:
        assert client.patch(switch, json={"enabled": True}).status_code == 200
        project = client.post("/api/projects", json={"name": "P"}).json()["id"]
        board = f"/api/projects/{project}/conversations"
        assert client.patch(switch, json={"enabled": False}).status_code == 200
        start = {
            "agent": {"llm": {"model": "gpt-4o", "usage_id": "test"}, "tools": []},
            "workspace": {"working_dir": str(tmp_path)},
        }
        ordinary = {"project": uuid4().hex, "env": "dev"}
        created = client.post("/api/conversations", json={**start, "tags": ordinary})
        assert created.status_code == 201, created.text
        url = f"/api/conversations/{created.json()['id']}"
        tags = {"project": project, "resolved": "user", "prs": "owner/repo#1"}
        for response in (
            client.post("/api/conversations", json={**start, "tags": tags}),
            client.post(f"{url}/fork", json={"tags": tags}),
            client.patch(url, json={"tags": tags}),
        ):
            assert response.status_code == 422, response.text
            assert "coordinator" in response.json()["detail"]
        assert client.get(url).json()["tags"] == ordinary
        assert client.patch(switch, json={"enabled": True}).status_code == 200
        assert client.get(board).json()["conversations"] == []
