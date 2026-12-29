"""SDK tests for broker-backed OpenAI subscription LLMs."""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

from openhands.sdk.llm import LLM, RouterLLM
from openhands.sdk.llm.auth import openai as openai_auth
from openhands.sdk.llm.auth.credentials import CredentialStore, OAuthCredentials
from openhands.sdk.llm.auth.openai import (
    SUBSCRIPTION_BROKER_TOKEN_ENV,
    SUBSCRIPTION_BROKER_URL_ENV,
    SubscriptionLoginRequiredError,
    create_subscription_llm_from_config,
)
from openhands.sdk.settings.model import OpenHandsAgentSettings
from openhands.sdk.utils.cipher import Cipher
from openhands.sdk.utils.pydantic_secrets import cipher_context


BROKER_URL = "http://host.docker.internal:18080/conversations/abc123"
BROKER_TOKEN = "broker-scoped-token-12345"


def _set_broker_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(SUBSCRIPTION_BROKER_URL_ENV, BROKER_URL)
    monkeypatch.setenv(SUBSCRIPTION_BROKER_TOKEN_ENV, BROKER_TOKEN)


def test_broker_mode_uses_scoped_token_without_local_login(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path))
    local_store = CredentialStore(credentials_dir=tmp_path / "auth")
    local_store.save(
        OAuthCredentials(
            vendor="openai",
            access_token="local-access-must-not-be-used",
            refresh_token="local-refresh-must-not-be-used",
            expires_at=int(time.time() * 1000) + 3_600_000,
        )
    )
    _set_broker_env(monkeypatch)

    llm = create_subscription_llm_from_config(
        LLM(model="openai/gpt-5.5", auth_type="subscription")
    )

    assert llm.is_subscription
    assert llm.auth_type == "subscription"
    assert llm.base_url == BROKER_URL
    assert llm._subscription_credentials is None
    assert llm._get_litellm_api_key_value() == BROKER_TOKEN
    assert llm._get_litellm_auth_values() == (BROKER_TOKEN, {})
    assert llm.model_dump(mode="json").get("api_key") is None
    dumped = json.dumps(llm.model_dump(mode="json", context={"expose_secrets": True}))
    assert BROKER_TOKEN not in dumped
    assert "local-access-must-not-be-used" not in dumped
    assert "local-refresh-must-not-be-used" not in dumped
    assert BROKER_TOKEN not in repr(llm)


@pytest.mark.asyncio
async def test_broker_mode_async_auth_does_not_refresh_host_store(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path))
    local_store = CredentialStore(credentials_dir=tmp_path / "auth")
    local_store.save(
        OAuthCredentials(
            vendor="openai",
            access_token="local-access-must-not-be-used",
            refresh_token="local-refresh-must-not-be-used",
            expires_at=int(time.time() * 1000) - 60_000,
        )
    )
    _set_broker_env(monkeypatch)

    def unexpected_refresh(refresh_token: str) -> dict[str, object]:
        raise AssertionError("broker container must not refresh host credentials")

    monkeypatch.setattr(openai_auth, "_refresh_access_token", unexpected_refresh)
    llm = create_subscription_llm_from_config(
        LLM(model="openai/gpt-5.5", auth_type="subscription")
    )

    assert await llm._aget_litellm_auth_values() == (BROKER_TOKEN, {})
    assert local_store.get("openai") is not None


@pytest.mark.parametrize(
    ("url", "token"),
    [
        (BROKER_URL, ""),
        ("", BROKER_TOKEN),
        ("ftp://host.docker.internal:18080/x", BROKER_TOKEN),
        ("http://user:pass@host.docker.internal:18080/x", BROKER_TOKEN),
        ("http://host.docker.internal:18080/x?token=secret", BROKER_TOKEN),
        ("http://host.docker.internal:18080/x#frag", BROKER_TOKEN),
        (BROKER_URL, "token with space"),
    ],
)
def test_broker_mode_fails_closed_on_incomplete_or_invalid_config(
    url: str,
    token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(SUBSCRIPTION_BROKER_URL_ENV, url)
    monkeypatch.setenv(SUBSCRIPTION_BROKER_TOKEN_ENV, token)
    with pytest.raises(ValueError, match="subscription broker"):
        create_subscription_llm_from_config(
            LLM(model="openai/gpt-5.5", auth_type="subscription")
        )


def test_subscription_settings_roundtrip_preserves_router_and_hydrates_routes(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path))
    _set_broker_env(monkeypatch)
    router = RouterLLM(
        llms_for_routing={
            "subscription": LLM(model="openai/gpt-5.5", auth_type="subscription"),
            "api": LLM(model="gpt-4o", api_key="api-key-must-stay"),
        }
    )
    settings = OpenHandsAgentSettings(llm=router)
    payload = settings.model_dump(mode="json", context={"expose_secrets": True})

    assert "llms_for_routing" in payload["llm"]
    restored_settings = OpenHandsAgentSettings.model_validate(payload)
    assert isinstance(restored_settings.llm, RouterLLM)
    assert set(restored_settings.llm.llms_for_routing) == {"subscription", "api"}
    assert BROKER_TOKEN not in json.dumps(payload)

    agent = restored_settings.create_agent()
    assert isinstance(agent.llm, RouterLLM)
    subscription = agent.llm.llms_for_routing["subscription"]
    api_route = agent.llm.llms_for_routing["api"]
    assert subscription.is_subscription
    assert subscription.auth_type == "subscription"
    assert subscription.base_url == BROKER_URL
    assert subscription._get_litellm_api_key_value() == BROKER_TOKEN
    assert api_route._get_api_key_value() == "api-key-must-stay"

    switched = agent.llm.with_manual_route("subscription")
    assert switched.active_llm is not None
    assert switched.active_llm._get_litellm_api_key_value() == BROKER_TOKEN
    dumped = json.dumps(
        agent.llm.model_dump(mode="json", context={"expose_secrets": True})
    )
    assert BROKER_TOKEN not in dumped
    assert "local-refresh" not in dumped


def test_revocation_and_transient_refresh_failures_are_distinct(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert isinstance(openai_auth._refresh_failure(400), SubscriptionLoginRequiredError)
    assert isinstance(openai_auth._refresh_failure(401), SubscriptionLoginRequiredError)
    assert openai_auth._refresh_failure(429).__class__ is RuntimeError

    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path))
    store = CredentialStore(credentials_dir=tmp_path / "auth")
    store.save(
        OAuthCredentials(
            vendor="openai",
            access_token="revoked-access-secret",
            refresh_token="revoked-refresh-secret",
            expires_at=int(time.time() * 1000) - 60_000,
        )
    )

    def revoked(_refresh_token: str) -> dict[str, object]:
        raise openai_auth._refresh_failure(400)

    monkeypatch.setattr(openai_auth, "_refresh_access_token_sync", revoked)
    auth = openai_auth.OpenAISubscriptionAuth(credential_store=store)
    with pytest.raises(SubscriptionLoginRequiredError):
        auth.refresh_if_needed_sync()
    assert store.get("openai") is None


def _cookie_expired_store(
    tmp_path,
) -> tuple[CredentialStore, openai_auth.OpenAISubscriptionAuth]:
    store = CredentialStore(credentials_dir=tmp_path / "auth")
    store.save(
        OAuthCredentials(
            vendor="openai",
            access_token="old-access",
            refresh_token="old-refresh",
            expires_at=int(time.time() * 1000) - 60_000,
        )
    )
    return store, openai_auth.OpenAISubscriptionAuth(credential_store=store)


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_sync_refresh_does_not_deadlock_async_refresh(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path))
    store, auth = _cookie_expired_store(tmp_path)
    entered = threading.Event()
    sync_called = threading.Event()

    async def delayed(_refresh_token: str) -> dict[str, object]:
        entered.set()
        await asyncio.sleep(0.2)
        return {
            "access_token": "async-new",
            "refresh_token": "async-refresh",
            "expires_in": 3600,
        }

    def sync_refresh(_refresh_token: str) -> dict[str, object]:
        sync_called.set()
        return {
            "access_token": "sync-new",
            "refresh_token": "sync-refresh",
            "expires_in": 3600,
        }

    monkeypatch.setattr(openai_auth, "_refresh_access_token", delayed)
    monkeypatch.setattr(openai_auth, "_refresh_access_token_sync", sync_refresh)
    task = asyncio.create_task(auth.refresh_if_needed())
    assert await asyncio.to_thread(entered.wait, 5)
    assert not sync_called.is_set()
    sync_result = auth.refresh_if_needed_sync()
    async_result = await task
    assert sync_result is not None and sync_result.access_token == "async-new"
    assert async_result is not None and async_result.access_token == "async-new"
    assert not sync_called.is_set()
    saved_creds = store.get("openai")
    assert saved_creds is not None and saved_creds.access_token == "async-new"


def test_login_save_waits_for_inflight_refresh_and_wins(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path))
    store, auth = _cookie_expired_store(tmp_path)
    entered = threading.Event()
    release = threading.Event()

    def refresh(_refresh_token: str) -> dict[str, object]:
        entered.set()
        assert release.wait(5)
        return {
            "access_token": "refreshed-old",
            "refresh_token": "old-refresh-2",
            "expires_in": 3600,
        }

    monkeypatch.setattr(openai_auth, "_refresh_access_token_sync", refresh)
    refresh_thread = threading.Thread(target=auth.refresh_if_needed_sync)
    refresh_thread.start()
    assert entered.wait(5)
    saved = threading.Event()
    new_creds = OAuthCredentials(
        vendor="openai",
        access_token="new-login",
        refresh_token="new-refresh",
        expires_at=int(time.time() * 1000) + 3_600_000,
    )

    def do_save() -> None:
        auth.save_credentials(new_creds)
        saved.set()

    save_thread = threading.Thread(target=do_save)
    save_thread.start()
    time.sleep(0.1)
    assert not saved.is_set()
    release.set()
    refresh_thread.join(5)
    save_thread.join(5)
    assert saved.is_set()
    final = store.get("openai")
    assert final is not None
    assert final.access_token == "new-login"
    assert final.refresh_token == "new-refresh"


def test_revoked_refresh_keeps_concurrent_new_login(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path))
    store, auth = _cookie_expired_store(tmp_path)
    new_creds = OAuthCredentials(
        vendor="openai",
        access_token="new-login",
        refresh_token="new-refresh",
        expires_at=int(time.time() * 1000) + 3_600_000,
    )

    def refresh(_refresh_token: str) -> dict[str, object]:
        store.save(new_creds)
        raise SubscriptionLoginRequiredError("OpenAI subscription login is required")

    monkeypatch.setattr(openai_auth, "_refresh_access_token_sync", refresh)
    with pytest.raises(SubscriptionLoginRequiredError):
        auth.refresh_if_needed_sync()
    final = store.get("openai")
    assert final is not None
    assert final.access_token == "new-login"
    assert final.refresh_token == "new-refresh"


def test_refresh_lock_releases_thread_lock_on_filelock_error(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = CredentialStore(credentials_dir=tmp_path / "auth")
    auth = openai_auth.OpenAISubscriptionAuth(credential_store=store)

    def denied(_self, *args: object, **kwargs: object) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(openai_auth.FileLock, "acquire", denied)
    with pytest.raises(PermissionError):
        auth._acquire_refresh_lock()
    lock = openai_auth._thread_refresh_lock(store.credentials_dir)
    assert lock.acquire(blocking=False)
    lock.release()


def test_encrypted_router_settings_preserve_mixed_route_secrets(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path))
    _set_broker_env(monkeypatch)
    cipher = Cipher(secret_key="test-encryption-key")
    settings = OpenHandsAgentSettings(
        llm=RouterLLM(
            llms_for_routing={
                "subscription": LLM(model="openai/gpt-5.5", auth_type="subscription"),
                "api": LLM(model="gpt-4o", api_key="route-api-secret"),
            }
        )
    )
    payload = settings.model_dump(mode="json", context=cipher_context(cipher))
    assert "route-api-secret" not in json.dumps(payload)
    restored = OpenHandsAgentSettings.model_validate(
        payload, context=cipher_context(cipher)
    )
    assert isinstance(restored.llm, RouterLLM)
    api_route = restored.llm.llms_for_routing["api"]
    assert api_route._get_api_key_value() == "route-api-secret"


def test_broker_token_rehydrates_after_model_roundtrip(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path))
    _set_broker_env(monkeypatch)
    llm = create_subscription_llm_from_config(
        LLM(model="openai/gpt-5.5", auth_type="subscription")
    )
    dumped = llm.model_dump(mode="json", context={"expose_secrets": True})
    assert BROKER_TOKEN not in json.dumps(dumped)
    restored = LLM.model_validate(dumped)
    assert restored._get_litellm_api_key_value() == BROKER_TOKEN
    new_url = "http://host.docker.internal:19999/conversations/abc123"
    new_token = "new-broker-port-token"
    monkeypatch.setenv(SUBSCRIPTION_BROKER_URL_ENV, new_url)
    monkeypatch.setenv(SUBSCRIPTION_BROKER_TOKEN_ENV, new_token)
    restored_after_restart = LLM.model_validate(dumped)
    assert restored_after_restart.base_url == new_url
    assert restored_after_restart._get_litellm_api_key_value() == new_token
    monkeypatch.setenv(
        SUBSCRIPTION_BROKER_URL_ENV,
        "http://host.docker.internal:19999/conversations/other",
    )
    mismatched = LLM.model_validate(dumped)
    assert mismatched._subscription_broker_token is None
    _set_broker_env(monkeypatch)
    router = RouterLLM(
        llms_for_routing={
            "subscription": LLM(model="openai/gpt-5.5", auth_type="subscription")
        }
    )
    restored_router = RouterLLM.model_validate(router.model_dump(mode="json"))
    agent = OpenHandsAgentSettings(llm=restored_router).create_agent()
    restored_agent_llm = RouterLLM.model_validate(
        agent.llm.model_dump(mode="json", context={"expose_secrets": True})
    )
    assert (
        restored_agent_llm.llms_for_routing["subscription"]._get_litellm_api_key_value()
        == BROKER_TOKEN
    )
    restored_agent = type(agent).model_validate(
        agent.model_dump(context={"expose_secrets": True})
    )
    restored_llm = restored_agent.llm
    assert isinstance(restored_llm, RouterLLM)
    assert (
        restored_llm.llms_for_routing["subscription"]._get_litellm_api_key_value()
        == BROKER_TOKEN
    )
