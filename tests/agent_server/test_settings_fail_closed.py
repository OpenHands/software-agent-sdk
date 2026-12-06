"""Regression tests for #6370: unreadable settings must not become defaults.

``FileSettingsStore.load()`` reports every unreadable state as ``None``, and
``load() or PersistedSettings()`` turned that into ``confirmation_mode=False``
and therefore ``NeverConfirm``. The reads that build conversations now use
``load_existing()`` and answer 409, while ``load()`` keeps its lenient contract.
"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from openhands.agent_server.api import create_app
from openhands.agent_server.config import Config
from openhands.agent_server.openai.service import _create_conversation_request
from openhands.agent_server.persistence import (
    FileSettingsStore,
    PersistedSettings,
    ServerStores,
    SettingsFileUnreadableError,
)
from openhands.agent_server.persistence.models import SettingsUpdatePayload
from openhands.sdk import LLM
from openhands.sdk.llm.meta_profile_store import MetaProfileStore
from openhands.sdk.profiles.agent_profile_store import AgentProfileStore
from openhands.sdk.settings import OpenHandsAgentSettings
from openhands.sdk.utils.cipher import Cipher


KEY_A = "qa-fail-closed-key-a"
KEY_B = "qa-fail-closed-key-b"
SECRET = "sk-fail-closed-secret"

TRUNCATED = '{"schema_version": 6, "conversation_settings": '
SCHEMA_INVALID = '{"schema_version": 999}'


@pytest.fixture
def settings_dir(tmp_path, monkeypatch):
    """Point the settings store at ``tmp_path`` and hand back that directory."""
    path = tmp_path / ".openhands"
    path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(path))
    yield path


@pytest.fixture
def client(settings_dir):
    app = create_app(
        Config(static_files_path=None, session_api_keys=[], secret_key=None)
    )
    return TestClient(app)


def _write(settings_dir: Path, raw: str) -> Path:
    path = settings_dir / "settings.json"
    path.write_text(raw, encoding="utf-8")
    return path


def _apply(
    settings: PersistedSettings, payload: SettingsUpdatePayload
) -> PersistedSettings:
    settings.update(payload)
    return settings


def _seed_secret(settings_dir: Path, key: str) -> None:
    FileSettingsStore(settings_dir, cipher=Cipher(key)).update(
        lambda s: _apply(s, {"agent_settings_diff": {"llm": {"api_key": SECRET}}})
    )


# -- FileSettingsStore.load_existing ------------------------------------------


def test_load_existing_returns_none_when_the_file_is_absent(settings_dir):
    assert FileSettingsStore(settings_dir).load_existing() is None


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (TRUNCATED, "parse"),
        ("null", "validation"),
        (SCHEMA_INVALID, "validation"),
    ],
    ids=["truncated-json", "json-null", "newer-schema"],
)
def test_load_existing_raises_for_unreadable_payloads(settings_dir, raw, reason):
    path = _write(settings_dir, raw)
    store = FileSettingsStore(settings_dir)

    with pytest.raises(SettingsFileUnreadableError) as excinfo:
        store.load_existing()

    assert excinfo.value.reason == reason
    assert excinfo.value.path == path
    # The lenient contract is unchanged, so existing callers keep working.
    assert store.load() is None


def test_load_existing_keeps_plaintext_fields_under_another_key(settings_dir):
    _seed_secret(settings_dir, KEY_A)
    FileSettingsStore(settings_dir, cipher=Cipher(KEY_A)).update(
        lambda s: _apply(s, {"conversation_settings_diff": {"confirmation_mode": True}})
    )
    reader = FileSettingsStore(settings_dir, cipher=Cipher(KEY_B))

    settings = reader.load_existing()

    assert settings is not None
    assert settings.conversation_settings.confirmation_mode is True
    assert isinstance(settings.agent_settings, OpenHandsAgentSettings)
    assert settings.agent_settings.llm.api_key is None


def test_strict_load_existing_refuses_secrets_under_another_key(settings_dir):
    _seed_secret(settings_dir, KEY_A)
    reader = FileSettingsStore(settings_dir, cipher=Cipher(KEY_B))

    with pytest.raises(SettingsFileUnreadableError) as excinfo:
        reader.load_existing(strict=True)

    assert excinfo.value.reason == "decryption"


def test_load_existing_reports_non_utf8_as_parse(settings_dir):
    (settings_dir / "settings.json").write_bytes(b'{"misc": "caf\xe9"}')

    with pytest.raises(SettingsFileUnreadableError) as excinfo:
        FileSettingsStore(settings_dir).load_existing()

    assert excinfo.value.reason == "parse"


def test_update_still_refuses_to_overwrite_an_unreadable_file(settings_dir):
    _write(settings_dir, TRUNCATED)

    with pytest.raises(RuntimeError, match="different key"):
        FileSettingsStore(settings_dir).update(lambda s: s)

    assert (settings_dir / "settings.json").read_text(encoding="utf-8") == TRUNCATED


# -- read paths that build conversations --------------------------------------


@pytest.mark.parametrize(
    "raw",
    [TRUNCATED, "null", SCHEMA_INVALID],
    ids=["truncated-json", "json-null", "newer-schema"],
)
def test_get_settings_returns_409_for_an_unreadable_file(client, settings_dir, raw):
    _write(settings_dir, raw)

    response = client.get("/api/settings")

    assert response.status_code == 409
    assert response.json() == {
        "detail": "Settings file is corrupted or encrypted with a different key"
    }
    assert str(settings_dir) not in response.text


def test_get_settings_returns_defaults_without_a_file(client):
    response = client.get("/api/settings")

    assert response.status_code == 200
    assert response.json()["conversation_settings"]["confirmation_mode"] is False


def test_confirmation_mode_is_not_downgraded_by_corruption(client, settings_dir):
    response = client.patch(
        "/api/settings",
        json={"conversation_settings_diff": {"confirmation_mode": True}},
    )
    assert response.status_code == 200
    assert (
        client.get("/api/settings").json()["conversation_settings"]["confirmation_mode"]
        is True
    )

    _write(settings_dir, TRUNCATED)

    response = client.get("/api/settings")
    assert response.status_code == 409
    assert "confirmation_mode" not in response.text


@pytest.mark.parametrize("route", ["/api/agent-profiles", "/api/meta-profiles"])
def test_profile_listing_fails_closed(client, settings_dir, route):
    _write(settings_dir, TRUNCATED)

    response = client.get(route)

    assert response.status_code == 409
    assert response.json() == {
        "detail": "Settings file is corrupted or encrypted with a different key"
    }


def test_delete_fails_before_removing_an_agent_profile(client, settings_dir):
    response = client.post("/api/agent-profiles/keep", json={"llm_profile_ref": "base"})
    assert response.status_code == 201
    _write(settings_dir, TRUNCATED)

    response = client.delete("/api/agent-profiles/keep")

    assert response.status_code == 409
    assert client.get("/api/agent-profiles/keep").status_code == 200


def test_delete_fails_before_removing_a_meta_profile(client, settings_dir):
    body = {
        "classifier_model": "minimax",
        "classes": [{"description": "UI", "model": "deepseek"}],
    }
    assert client.post("/api/meta-profiles/keep", json=body).status_code == 201
    _write(settings_dir, TRUNCATED)

    response = client.delete("/api/meta-profiles/keep")

    assert response.status_code == 409
    assert client.get("/api/meta-profiles/keep").status_code == 200


@pytest.mark.parametrize("route", ["/api/agent-profiles", "/api/meta-profiles"])
def test_deleting_a_missing_profile_stays_idempotent(client, settings_dir, route):
    _write(settings_dir, TRUNCATED)

    assert client.delete(f"{route}/gone").status_code == 200


def test_meta_delete_keeps_an_activation_made_during_the_delete(
    client, settings_dir, monkeypatch
):
    body = {
        "classifier_model": "minimax",
        "classes": [{"description": "UI", "model": "deepseek"}],
    }
    for name in ("old", "new"):
        assert client.post(f"/api/meta-profiles/{name}", json=body).status_code == 201
    assert client.post("/api/meta-profiles/old/activate").status_code == 200
    real_delete = MetaProfileStore.delete

    def delete_while_another_request_activates(self, name):
        assert client.post("/api/meta-profiles/new/activate").status_code == 200
        real_delete(self, name)

    monkeypatch.setattr(
        MetaProfileStore, "delete", delete_while_another_request_activates
    )

    assert client.delete("/api/meta-profiles/old").status_code == 200
    assert client.get("/api/meta-profiles").json()["active_meta_profile"] == "new"


def test_agent_delete_clears_a_pointer_set_during_the_delete(
    client, settings_dir, monkeypatch
):
    response = client.post("/api/agent-profiles/gone", json={"llm_profile_ref": "base"})
    assert response.status_code == 201
    profiles = client.get("/api/agent-profiles").json()["profiles"]
    gone_id = next(p["id"] for p in profiles if p["name"] == "gone")
    real_delete = AgentProfileStore.delete

    def delete_while_another_request_activates(self, name):
        activate = client.post(f"/api/agent-profiles/{gone_id}/activate")
        assert activate.status_code == 200
        real_delete(self, name)

    monkeypatch.setattr(
        AgentProfileStore, "delete", delete_while_another_request_activates
    )

    assert client.delete("/api/agent-profiles/gone").status_code == 200
    settings = FileSettingsStore(settings_dir).load()
    assert settings is not None
    assert settings.active_agent_profile_id not in (None, gone_id)


def test_unreadable_settings_log_names_the_file_and_reason(settings_dir, caplog):
    path = _write(settings_dir, TRUNCATED)

    with caplog.at_level("ERROR", logger="openhands.agent_server.persistence.store"):
        with pytest.raises(SettingsFileUnreadableError):
            FileSettingsStore(settings_dir).load_existing()

    assert str(path) in caplog.text
    assert "parse" in caplog.text


def test_a_secret_is_not_echoed_back_with_the_integrity_error(client, settings_dir):
    _seed_secret(settings_dir, KEY_A)
    path = settings_dir / "settings.json"
    path.write_text(TRUNCATED + SECRET, encoding="utf-8")

    response = client.get("/api/settings")

    assert response.status_code == 409
    assert SECRET not in response.text
    assert path.name not in response.text


def test_the_gateway_refuses_an_unreadable_file(settings_dir, tmp_path):
    """The gateway's conversation build raises instead of using defaults."""
    config = Config(
        conversations_path=tmp_path / "conversations",
        workspace_path=tmp_path / "workspace",
        session_api_keys=[],
    )
    stores = ServerStores.from_config(config)
    stores.llm_profiles.save("fast", LLM(model="fast-model"))
    stores.settings.update(
        lambda s: _apply(s, {"conversation_settings_diff": {"confirmation_mode": True}})
    )
    settings = stores.settings.load_existing()
    assert settings is not None
    assert settings.conversation_settings.confirmation_mode
    _write(settings_dir, TRUNCATED)

    with pytest.raises(SettingsFileUnreadableError):
        _create_conversation_request(
            model="openhands_fast",
            system_text="",
            user_content=[],
            config=config,
            stores=stores,
            conversation_id=None,
        )
