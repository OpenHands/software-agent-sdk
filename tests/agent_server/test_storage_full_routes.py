"""Routes that report storage failures answer 507 when the disk is full."""

import errno
import os
from base64 import urlsafe_b64encode
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from openhands.agent_server import file_router
from openhands.agent_server.api import create_app
from openhands.agent_server.config import Config
from openhands.agent_server.dependencies import get_conversation_service
from openhands.agent_server.persistence import store as store_module
from openhands.agent_server.persistence.store import (
    FileProjectsStore,
    FileWorkspacesStore,
)
from openhands.agent_server.utils import STORAGE_FULL_DETAIL
from openhands.sdk import LLM
from openhands.sdk.llm.llm_profile_store import LLMProfileStore
from openhands.sdk.llm.meta_profile_store import MetaProfile, MetaProfileStore
from openhands.sdk.profiles import AgentProfileStore, OpenHandsAgentProfile


type Scenario = Callable[
    [TestClient, Path, Path, pytest.MonkeyPatch, OSError], httpx.Response
]


@pytest.fixture
def persistence_dir(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "persist"
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(path))
    return path


@pytest.fixture
def client(persistence_dir) -> TestClient:
    config = Config(
        static_files_path=None,
        session_api_keys=[],
        secret_key=SecretStr(urlsafe_b64encode(b"k" * 32).decode()),
    )
    return TestClient(create_app(config), raise_server_exceptions=False)


def _raise(error: OSError):
    def fail(*_args, **_kwargs):
        raise error

    return fail


def _fail_path_method(monkeypatch, name: str, target: Path, error: OSError) -> None:
    original = getattr(Path, name)

    def method(self, *args, **kwargs):
        if self == target:
            raise error
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, name, method)


def _fail_store_writes(monkeypatch, error: OSError) -> None:
    monkeypatch.setattr(store_module, "_atomic_write_json", _raise(error))


def _upload(client, _persist, tmp_path, monkeypatch, error):
    target = tmp_path / "ws" / "file.txt"
    _fail_path_method(monkeypatch, "open", target, error)
    return client.post(
        "/api/file/upload",
        params={"path": str(target)},
        files={"file": ("file.txt", b"data")},
    )


def _create_directory(client, _persist, tmp_path, monkeypatch, error):
    target = tmp_path / "ws" / "dir"
    _fail_path_method(monkeypatch, "mkdir", target, error)
    return client.post("/api/file/create_directory", params={"path": str(target)})


def _archive(client, _persist, tmp_path, monkeypatch, error):
    target = tmp_path / "ws"
    target.mkdir()
    monkeypatch.setattr(file_router, "_build_archive", _raise(error))
    return client.get(
        "/api/file/archive", params={"path": str(target), "format": "tar.gz"}
    )


def _settings_patch(client, _persist, _tmp, monkeypatch, error):
    _fail_store_writes(monkeypatch, error)
    return client.patch(
        "/api/settings", json={"conversation_settings_diff": {"max_iterations": 7}}
    )


def _secret_put(client, _persist, _tmp, monkeypatch, error):
    _fail_store_writes(monkeypatch, error)
    return client.put("/api/settings/secrets", json={"name": "TOKEN", "value": "v"})


def _workspaces_add(client, _persist, _tmp, monkeypatch, error):
    _fail_store_writes(monkeypatch, error)
    return client.post(
        "/api/workspaces",
        json={"workspaces": [{"id": "/a", "name": "a", "path": "/a"}]},
    )


def _workspaces_remove(client, _persist, _tmp, monkeypatch, error):
    client.post(
        "/api/workspaces",
        json={"workspaces": [{"id": "/a", "name": "a", "path": "/a"}]},
    )
    _fail_store_writes(monkeypatch, error)
    return client.delete("/api/workspaces", params={"path": "/a"})


def _workspace_parents_add(client, _persist, _tmp, monkeypatch, error):
    _fail_store_writes(monkeypatch, error)
    return client.post(
        "/api/workspaces/parents",
        json={"parents": [{"id": "/p", "name": "p", "path": "/p"}]},
    )


def _workspace_parents_remove(client, _persist, _tmp, monkeypatch, error):
    client.post(
        "/api/workspaces/parents",
        json={"parents": [{"id": "/p", "name": "p", "path": "/p"}]},
    )
    _fail_store_writes(monkeypatch, error)
    return client.delete("/api/workspaces/parents", params={"path": "/p"})


def _workspaces_list(client, _persist, _tmp, monkeypatch, error):
    monkeypatch.setattr(FileWorkspacesStore, "load", _raise(error))
    return client.get("/api/workspaces")


def _projects_create(client, _persist, _tmp, monkeypatch, error):
    client.app.dependency_overrides[get_conversation_service] = lambda: None
    _fail_store_writes(monkeypatch, error)
    return client.post("/api/projects", json={"name": "p"})


def _projects_list(client, _persist, _tmp, monkeypatch, error):
    monkeypatch.setattr(FileProjectsStore, "load", _raise(error))
    return client.get("/api/projects")


def _profile_activate(client, persist, _tmp, monkeypatch, error):
    LLMProfileStore(base_dir=persist / "profiles").save("p", LLM(model="gpt-4o"))
    _fail_store_writes(monkeypatch, error)
    return client.post("/api/profiles/p/activate")


def _agent_profile_activate(client, persist, _tmp, monkeypatch, error):
    profile = OpenHandsAgentProfile(name="a", llm_profile_ref="p")
    AgentProfileStore(base_dir=persist / "agent-profiles").save(profile)
    _fail_store_writes(monkeypatch, error)
    return client.post(f"/api/agent-profiles/{profile.id}/activate")


def _meta_profile_activate(client, persist, _tmp, monkeypatch, error):
    meta = MetaProfile.model_validate(
        {
            "classifier_model": "minimax",
            "classes": [{"description": "UI", "model": "deepseek"}],
        }
    )
    MetaProfileStore(base_dir=persist / "meta-profiles").save("m", meta)
    _fail_store_writes(monkeypatch, error)
    return client.post("/api/meta-profiles/m/activate")


SCENARIOS = [
    pytest.param(_upload, "Failed to upload file", id="file-upload"),
    pytest.param(_create_directory, "Failed to create directory", id="create-dir"),
    pytest.param(_archive, "Failed to archive directory", id="file-archive"),
    pytest.param(_settings_patch, "Failed to update settings", id="settings-patch"),
    pytest.param(_secret_put, "Failed to save secret", id="secret-put"),
    pytest.param(_workspaces_add, "Failed to save workspaces", id="workspaces-add"),
    pytest.param(
        _workspaces_remove, "Failed to update workspaces", id="workspaces-remove"
    ),
    pytest.param(_workspace_parents_add, "Failed to save workspaces", id="parents-add"),
    pytest.param(
        _workspace_parents_remove, "Failed to update workspaces", id="parents-remove"
    ),
    pytest.param(_workspaces_list, "Failed to read workspaces", id="workspaces-list"),
    pytest.param(
        _projects_create,
        "Failed to save projects",
        id="projects-create",
        marks=pytest.mark.projects_on,
    ),
    pytest.param(
        _projects_list,
        "Failed to read projects",
        id="projects-list",
        marks=pytest.mark.projects_on,
    ),
    pytest.param(_profile_activate, "Failed to activate profile", id="profile"),
    pytest.param(
        _agent_profile_activate,
        "Failed to activate agent profile",
        id="agent-profile",
    ),
    pytest.param(
        _meta_profile_activate, "Failed to activate meta-profile", id="meta-profile"
    ),
]


@pytest.mark.parametrize(("scenario", "message"), SCENARIOS)
@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EDQUOT], ids=["enospc", "edquot"])
def test_full_storage_is_insufficient_storage(
    client, persistence_dir, tmp_path, monkeypatch, scenario: Scenario, message, code
):
    error = OSError(code, os.strerror(code))

    response = scenario(client, persistence_dir, tmp_path, monkeypatch, error)

    assert response.status_code == 507
    assert response.json() == {"detail": STORAGE_FULL_DETAIL}


@pytest.mark.parametrize(("scenario", "message"), SCENARIOS)
def test_other_os_errors_stay_internal_server_errors(
    client, persistence_dir, tmp_path, monkeypatch, scenario: Scenario, message
):
    error = OSError(errno.EIO, os.strerror(errno.EIO))

    response = scenario(client, persistence_dir, tmp_path, monkeypatch, error)

    assert response.status_code == 500
    body = response.json()
    assert body["detail"] == "Internal Server Error"
    assert message in body["exception"]
