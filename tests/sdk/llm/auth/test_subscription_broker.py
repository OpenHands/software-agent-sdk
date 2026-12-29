"""SDK tests for broker-backed OpenAI subscription LLMs."""

from __future__ import annotations

import json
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
