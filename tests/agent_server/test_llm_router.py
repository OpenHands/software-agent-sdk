"""Tests for LLM router."""

import httpx
import litellm
import pytest
from fastapi.testclient import TestClient

from openhands.agent_server.api import create_app
from openhands.agent_server.config import Config
from openhands.agent_server.errors import status_for
from openhands.agent_server.llm_router import (
    list_models,
    list_providers,
    list_verified_models,
)
from openhands.sdk.errors import DomainError
from openhands.sdk.llm.auth.openai import OPENAI_CODEX_MODELS
from openhands.sdk.llm.utils.verified_models import VERIFIED_MODELS


@pytest.fixture
def client():
    """Create a test client."""
    config = Config(session_api_keys=[])  # Disable authentication for tests
    app = create_app(config)
    return TestClient(app)


@pytest.mark.asyncio
async def test_list_providers():
    """Test listing providers directly."""
    response = await list_providers()
    assert len(response.providers) > 0
    assert "openai" in response.providers
    assert "anthropic" in response.providers
    assert response.providers == sorted(response.providers)


@pytest.mark.asyncio
async def test_list_models():
    """Test listing models directly."""
    response = await list_models(provider=None)
    assert len(response.models) > 0
    assert response.models == sorted(set(response.models))


@pytest.mark.asyncio
async def test_list_models_filtered_by_provider():
    """Test listing models filtered by provider."""
    response = await list_models(provider="openai")
    assert len(response.models) > 0
    assert "gpt-5.6" in response.models
    assert "gpt-5.6-sol" in response.models
    assert "gpt-5.6-terra" in response.models
    assert "gpt-5.6-luna" in response.models
    # Verify filtering works - there should be fewer models than unfiltered
    all_models_response = await list_models(provider=None)
    assert len(response.models) < len(all_models_response.models)


@pytest.mark.parametrize("openrouter_in_catalog", [False, True])
def test_list_models_filtered_by_openrouter_provider(
    client, monkeypatch, openrouter_in_catalog
):
    """Verified routes survive catalog removal without leaking direct models."""
    catalog = [
        "deepseek/deepseek-chat",
        "deepseek/deepseek-v4-pro",
        "deepseek/deepseek-v4-flash",
    ]
    if openrouter_in_catalog:
        catalog.append("openrouter/deepseek/deepseek-chat")
    monkeypatch.setattr(litellm, "model_list", catalog)
    monkeypatch.setattr(
        litellm,
        "model_cost",
        {"openrouter/custom/model": {}} if openrouter_in_catalog else {},
    )

    response = client.get("/api/llm/models?provider=openrouter")

    assert response.status_code == 200
    models = response.json()["models"]
    assert "openrouter/deepseek/deepseek-chat" in models
    assert all(model.startswith("openrouter/") for model in models)
    assert models == sorted(set(models))
    if openrouter_in_catalog:
        assert "openrouter/custom/model" in models
    assert set(models) <= set(client.get("/api/llm/models").json()["models"])


@pytest.mark.asyncio
async def test_list_models_unknown_provider():
    """Test listing models with an unknown provider returns empty list."""
    response = await list_models(provider="unknown_provider_xyz")
    assert response.models == []


@pytest.mark.asyncio
async def test_list_verified_models():
    """Test listing verified models directly."""
    response = await list_verified_models()
    assert response.models == VERIFIED_MODELS
    assert "openai" in response.models
    assert "anthropic" in response.models
    assert "openrouter" in response.models


def test_providers_endpoint_integration(client):
    """Test providers endpoint through the API."""
    response = client.get("/api/llm/providers")
    assert response.status_code == 200
    data = response.json()
    assert "providers" in data
    assert len(data["providers"]) > 0
    assert "openai" in data["providers"]


def test_models_endpoint_integration(client):
    """Test models endpoint through the API."""
    response = client.get("/api/llm/models")
    assert response.status_code == 200
    data = response.json()
    assert "models" in data
    assert len(data["models"]) > 0


def test_models_endpoint_with_provider_filter(client):
    """Test models endpoint with provider query parameter."""
    response = client.get("/api/llm/models?provider=openai")
    assert response.status_code == 200
    data = response.json()
    assert "models" in data
    assert len(data["models"]) > 0
    assert "gpt-5.6" in data["models"]


def test_models_endpoint_with_unknown_provider(client):
    """Test models endpoint with unknown provider returns empty list."""
    response = client.get("/api/llm/models?provider=unknown_provider_xyz")
    assert response.status_code == 200
    data = response.json()
    assert "models" in data
    assert data["models"] == []


def test_verified_models_endpoint_integration(client):
    """Test verified models endpoint through the API."""
    response = client.get("/api/llm/models/verified")
    assert response.status_code == 200
    data = response.json()
    assert "models" in data
    assert "openai" in data["models"]
    assert "anthropic" in data["models"]
    assert "gpt-5.6" in data["models"]["openai"]
    assert "claude-opus-5" in data["models"]["anthropic"]
    assert "deepseek-v4-flash" in data["models"]["deepseek"]
    assert "kimi-k3" in data["models"]["moonshot"]
    assert "claude-opus-5" in data["models"]["openhands"]
    assert "deepseek-v4-flash" in data["models"]["openhands"]
    assert "kimi-k3" in data["models"]["openhands"]


def test_openai_subscription_models_endpoint_integration(client):
    """Test subscription models endpoint through the API."""
    response = client.get("/api/llm/subscription/openai/models")
    assert response.status_code == 200
    data = response.json()
    assert data == {"vendor": "openai", "models": sorted(OPENAI_CODEX_MODELS)}
    assert {
        "gpt-6.3-astra",
        "gpt-6.2-sol",
        "gpt-6.2-astra",
        "gpt-6.1-sol",
        "gpt-6-sol",
        "gpt-6-luna",
        "gpt-6-astra",
        "gpt-5.6-sol",
        "gpt-5.6-terra",
        "gpt-5.6-luna",
        "gpt-5.5",
    } <= set(data["models"])


def test_openai_subscription_status_endpoint_does_not_return_tokens(
    client, monkeypatch
):
    """Status reports safe metadata without exposing OAuth tokens."""
    from openhands.agent_server import llm_router
    from openhands.sdk.llm.auth.credentials import OAuthCredentials

    class FakeAuth:
        async def refresh_if_needed(self):
            return OAuthCredentials(
                vendor="openai",
                access_token="access-token",
                refresh_token="refresh-token",
                expires_at=4_102_444_800_000,
            )

        def get_credentials(self):
            return OAuthCredentials(
                vendor="openai",
                access_token="access-token",
                refresh_token="refresh-token",
                expires_at=4_102_444_800_000,
            )

    monkeypatch.setattr(llm_router, "_get_openai_subscription_auth", FakeAuth)

    response = client.get("/api/llm/subscription/openai/status")

    assert response.status_code == 200
    data = response.json()
    assert data == {
        "vendor": "openai",
        "connected": True,
        "account_email": None,
        "expires_at": 4_102_444_800_000,
    }
    assert "access_token" not in response.text
    assert "refresh_token" not in response.text


def test_openai_subscription_status_offline_refresh_reads_disconnected(
    client, monkeypatch
):
    """A refresh that cannot reach OpenAI reads as disconnected, not a 500."""
    from openhands.agent_server import llm_router

    class FakeAuth:
        async def refresh_if_needed(self):
            raise httpx.ConnectError("All connection attempts failed")

        def get_credentials(self):
            raise AssertionError("status must not read credentials after failure")

    monkeypatch.setattr(llm_router, "_get_openai_subscription_auth", FakeAuth)

    response = client.get("/api/llm/subscription/openai/status")

    assert response.status_code == 200
    assert response.json() == {
        "vendor": "openai",
        "connected": False,
        "account_email": None,
        "expires_at": None,
    }


def test_openai_subscription_device_start_returns_opaque_poll_token(
    client, monkeypatch
):
    """Device start stores OpenAI internals server-side."""
    from openhands.agent_server import llm_router
    from openhands.sdk.llm.auth.openai import DeviceCode

    class FakeAuth:
        async def start_device_login(self):
            return DeviceCode(
                verification_url="https://auth.example/device",
                user_code="ABCD-EFGH",
                device_auth_id="openai-device-auth-id",
                interval=7,
            )

    monkeypatch.setattr(llm_router, "_get_openai_subscription_auth", FakeAuth)
    monkeypatch.setattr(llm_router.secrets, "token_urlsafe", lambda _: "opaque-token")

    response = client.post("/api/llm/subscription/openai/device/start")

    assert response.status_code == 200
    data = response.json()
    assert data["device_code"] == "opaque-token"
    assert data["user_code"] == "ABCD-EFGH"
    assert data["verification_uri"] == "https://auth.example/device"
    assert data["interval_seconds"] == 7
    assert "openai-device-auth-id" not in response.text


_UPSTREAM_FAILURES = [
    pytest.param(httpx.ConnectError("All connection attempts failed"), 502, id="down"),
    pytest.param(httpx.ConnectTimeout("timed out"), 504, id="timeout"),
    pytest.param(
        RuntimeError("Device code request failed with status 503"), 502, id="non-2xx"
    ),
]


@pytest.mark.parametrize(("error", "expected_status"), _UPSTREAM_FAILURES)
def test_openai_subscription_device_start_upstream_failure_is_gateway_error(
    client, monkeypatch, error, expected_status
):
    """An unreachable or failing auth.openai.com is a gateway error, not a 500."""
    from openhands.agent_server import llm_router

    class FakeAuth:
        async def start_device_login(self):
            raise error

    llm_router._PENDING_OPENAI_DEVICE_LOGINS.clear()
    monkeypatch.setattr(llm_router, "_get_openai_subscription_auth", FakeAuth)

    response = client.post("/api/llm/subscription/openai/device/start")

    assert response.status_code == expected_status
    assert "OpenAI" in response.json()["exception"]
    assert llm_router._PENDING_OPENAI_DEVICE_LOGINS == {}


@pytest.mark.parametrize(("error", "expected_status"), _UPSTREAM_FAILURES)
def test_openai_subscription_device_poll_upstream_failure_is_gateway_error(
    client, monkeypatch, error, expected_status
):
    """A poll that cannot reach OpenAI is a gateway error and stays pending."""
    from openhands.agent_server import llm_router
    from openhands.sdk.llm.auth.openai import DeviceCode

    llm_router._PENDING_OPENAI_DEVICE_LOGINS.clear()
    llm_router._IN_FLIGHT_OPENAI_DEVICE_LOGINS.clear()
    llm_router._PENDING_OPENAI_DEVICE_LOGINS["opaque-token"] = (
        llm_router.PendingDeviceLogin(
            device_code=DeviceCode(
                verification_url="https://auth.example/device",
                user_code="ABCD-EFGH",
                device_auth_id="openai-device-auth-id",
                interval=1,
            ),
            expires_at=int(llm_router.time.time() * 1000) + 60_000,
            epoch=llm_router._OPENAI_DEVICE_LOGIN_EPOCH,
        )
    )

    class FakeAuth:
        async def poll_device_login(self, device_code, *, persist=True):
            raise error

    monkeypatch.setattr(llm_router, "_get_openai_subscription_auth", FakeAuth)

    response = client.post(
        "/api/llm/subscription/openai/device/poll",
        json={"device_code": "opaque-token"},
    )

    assert response.status_code == expected_status
    assert "OpenAI" in response.json()["exception"]
    assert "opaque-token" in llm_router._PENDING_OPENAI_DEVICE_LOGINS
    assert "opaque-token" not in llm_router._IN_FLIGHT_OPENAI_DEVICE_LOGINS


def test_openai_subscription_device_poll_pending_and_success(client, monkeypatch):
    """Polling returns disconnected while pending and connected after success."""
    from openhands.agent_server import llm_router
    from openhands.sdk.llm.auth.credentials import OAuthCredentials
    from openhands.sdk.llm.auth.openai import DeviceCode

    llm_router._PENDING_OPENAI_DEVICE_LOGINS.clear()
    llm_router._PENDING_OPENAI_DEVICE_LOGINS["opaque-token"] = (
        llm_router.PendingDeviceLogin(
            device_code=DeviceCode(
                verification_url="https://auth.example/device",
                user_code="ABCD-EFGH",
                device_auth_id="openai-device-auth-id",
                interval=1,
            ),
            expires_at=int(llm_router.time.time() * 1000) + 60_000,
            epoch=llm_router._OPENAI_DEVICE_LOGIN_EPOCH,
        )
    )

    class FakeAuth:
        calls = 0

        saved_credentials = None

        async def poll_device_login(self, device_code, *, persist=True):
            assert persist is False
            self.__class__.calls += 1
            if self.__class__.calls == 1:
                return None
            return OAuthCredentials(
                vendor="openai",
                access_token="access-token",
                refresh_token="refresh-token",
                expires_at=4_102_444_800_000,
            )

        def save_credentials(self, credentials):
            self.__class__.saved_credentials = credentials

    monkeypatch.setattr(llm_router, "_get_openai_subscription_auth", FakeAuth)

    pending = client.post(
        "/api/llm/subscription/openai/device/poll",
        json={"device_code": "opaque-token"},
    )
    success = client.post(
        "/api/llm/subscription/openai/device/poll",
        json={"device_code": "opaque-token"},
    )

    assert pending.status_code == 200
    assert pending.json()["connected"] is False
    assert success.status_code == 200
    assert success.json()["connected"] is True
    assert success.json()["expires_at"] == 4_102_444_800_000
    assert FakeAuth.saved_credentials is not None
    assert "access-token" not in success.text
    assert "opaque-token" not in llm_router._PENDING_OPENAI_DEVICE_LOGINS


@pytest.mark.asyncio
async def test_openai_subscription_device_poll_failure_keeps_pending_login(
    monkeypatch,
):
    """Transient provider failures do not consume the opaque poll token."""
    from openhands.agent_server import llm_router
    from openhands.sdk.llm.auth.credentials import OAuthCredentials
    from openhands.sdk.llm.auth.openai import DeviceCode

    llm_router._PENDING_OPENAI_DEVICE_LOGINS.clear()
    llm_router._IN_FLIGHT_OPENAI_DEVICE_LOGINS.clear()
    llm_router._PENDING_OPENAI_DEVICE_LOGINS["opaque-token"] = (
        llm_router.PendingDeviceLogin(
            device_code=DeviceCode(
                verification_url="https://auth.example/device",
                user_code="ABCD-EFGH",
                device_auth_id="openai-device-auth-id",
                interval=1,
            ),
            expires_at=int(llm_router.time.time() * 1000) + 60_000,
            epoch=llm_router._OPENAI_DEVICE_LOGIN_EPOCH,
        )
    )

    class FakeAuth:
        calls = 0
        saved_credentials = None

        async def poll_device_login(self, device_code, *, persist=True):
            assert persist is False
            self.__class__.calls += 1
            if self.__class__.calls == 1:
                raise RuntimeError("temporary provider failure")
            return OAuthCredentials(
                vendor="openai",
                access_token="access-token",
                refresh_token="refresh-token",
                expires_at=4_102_444_800_000,
            )

        def save_credentials(self, credentials):
            self.__class__.saved_credentials = credentials

    monkeypatch.setattr(llm_router, "_get_openai_subscription_auth", FakeAuth)

    with pytest.raises(DomainError) as exc_info:
        await llm_router.poll_openai_subscription_device_login(
            llm_router.SubscriptionDevicePollRequest(device_code="opaque-token")
        )
    assert status_for(exc_info.value) == 502
    assert "opaque-token" in llm_router._PENDING_OPENAI_DEVICE_LOGINS

    success = await llm_router.poll_openai_subscription_device_login(
        llm_router.SubscriptionDevicePollRequest(device_code="opaque-token")
    )

    assert success.connected is True
    assert FakeAuth.saved_credentials is not None
    assert "opaque-token" not in llm_router._PENDING_OPENAI_DEVICE_LOGINS
    assert "opaque-token" not in llm_router._IN_FLIGHT_OPENAI_DEVICE_LOGINS


def test_openai_subscription_logout_endpoint(client, monkeypatch):
    """Logout removes credentials and returns disconnected status."""
    from openhands.agent_server import llm_router

    llm_router._PENDING_OPENAI_DEVICE_LOGINS["opaque-token"] = (
        llm_router.PendingDeviceLogin(
            device_code=llm_router.DeviceCode(
                verification_url="https://auth.example/device",
                user_code="ABCD-EFGH",
                device_auth_id="openai-device-auth-id",
                interval=1,
            ),
            expires_at=int(llm_router.time.time() * 1000) + 60_000,
            epoch=llm_router._OPENAI_DEVICE_LOGIN_EPOCH,
        )
    )

    class FakeAuth:
        logged_out = False

        def logout(self):
            self.__class__.logged_out = True
            return True

    monkeypatch.setattr(llm_router, "_get_openai_subscription_auth", FakeAuth)

    response = client.post("/api/llm/subscription/openai/logout")

    assert response.status_code == 200
    assert response.json()["connected"] is False
    assert FakeAuth.logged_out is True
    assert llm_router._PENDING_OPENAI_DEVICE_LOGINS == {}


def test_normalize_ollama_tags_url():
    """Ollama base URLs normalize cleanly across raw, trailing slash, and /v1."""
    from openhands.agent_server.llm_router import _normalize_ollama_tags_url

    assert (
        _normalize_ollama_tags_url("http://127.0.0.1:11434")
        == "http://127.0.0.1:11434/api/tags"
    )
    assert (
        _normalize_ollama_tags_url("http://127.0.0.1:11434/")
        == "http://127.0.0.1:11434/api/tags"
    )
    assert (
        _normalize_ollama_tags_url("http://127.0.0.1:11434/v1")
        == "http://127.0.0.1:11434/api/tags"
    )
    assert (
        _normalize_ollama_tags_url("https://ollama.example.com/proxy/api/")
        == "https://ollama.example.com/proxy/api/tags"
    )
    assert _normalize_ollama_tags_url(None) == "http://127.0.0.1:11434/api/tags"
    assert _normalize_ollama_tags_url("ftp://127.0.0.1:11434") is None


def test_models_endpoint_discovers_ollama_from_provider_connection(
    tmp_path, monkeypatch
):
    """Configured Ollama connections surface custom local models via /api/llm/models."""
    from openhands.agent_server import llm_router

    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path))
    monkeypatch.delenv("OLLAMA_API_BASE", raising=False)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)

    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "models": [
                    {"name": "ornith-quality:latest"},
                    {"name": "hf.co/bartowski/UI-Venus-2-9B-GGUF:Q4_K_M"},
                    {"model": "ollama/qwen2.5-coder:7b"},
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    orig_async_client = llm_router.httpx.AsyncClient
    monkeypatch.setattr(
        llm_router.httpx,
        "AsyncClient",
        lambda **kwargs: orig_async_client(**{**kwargs, "transport": transport}),
    )

    app = create_app(
        Config(static_files_path=None, session_api_keys=[], secret_key=None)
    )
    test_client = TestClient(app)

    create_resp = test_client.post(
        "/api/llm/provider-connections",
        json={
            "display_name": "Local Ollama",
            "provider": "ollama",
            "api_key": "ollama",
            "base_url": "http://127.0.0.1:11434/v1",
        },
    )
    assert create_resp.status_code == 201

    unfiltered = test_client.get("/api/llm/models")
    assert unfiltered.status_code == 200
    all_models = unfiltered.json()["models"]
    assert "ollama/ornith-quality:latest" in all_models
    assert "ollama/hf.co/bartowski/UI-Venus-2-9B-GGUF:Q4_K_M" in all_models
    assert "ollama/qwen2.5-coder:7b" in all_models

    filtered = test_client.get("/api/llm/models?provider=ollama")
    assert filtered.status_code == 200
    ollama_models = filtered.json()["models"]
    assert "ollama/ornith-quality:latest" in ollama_models
    assert "ollama/hf.co/bartowski/UI-Venus-2-9B-GGUF:Q4_K_M" in ollama_models
    assert requested_urls == [
        "http://127.0.0.1:11434/api/tags",
        "http://127.0.0.1:11434/api/tags",
    ]

    # Filtering for another provider must not probe Ollama endpoints.
    other = test_client.get("/api/llm/models?provider=openai")
    assert other.status_code == 200
    assert len(requested_urls) == 2


def test_models_endpoint_degrades_gracefully_when_ollama_unreachable_or_corrupt(
    tmp_path, monkeypatch
):
    """Offline Ollama or unreadable provider_connections.json never breaks /models."""
    from openhands.agent_server import llm_router

    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path))
    conn_dir = tmp_path / "provider-connections"
    conn_dir.mkdir(parents=True, exist_ok=True)
    (conn_dir / "provider_connections.json").write_text("{not valid json")

    def fail_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    transport = httpx.MockTransport(fail_handler)
    orig_async_client = llm_router.httpx.AsyncClient
    monkeypatch.setattr(
        llm_router.httpx,
        "AsyncClient",
        lambda **kwargs: orig_async_client(**{**kwargs, "transport": transport}),
    )

    app = create_app(
        Config(static_files_path=None, session_api_keys=[], secret_key=None)
    )
    test_client = TestClient(app)

    response = test_client.get("/api/llm/models?provider=ollama")
    assert response.status_code == 200
    assert isinstance(response.json()["models"], list)

    unfiltered = test_client.get("/api/llm/models")
    assert unfiltered.status_code == 200
    assert len(unfiltered.json()["models"]) > 0
