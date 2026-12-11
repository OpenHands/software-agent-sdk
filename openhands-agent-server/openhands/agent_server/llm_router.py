"""Router for LLM model, provider, and subscription information endpoints."""

from __future__ import annotations

import asyncio
import os
import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from openhands.agent_server.dependencies import (
    get_cipher,
    get_provider_connections_store,
)
from openhands.agent_server.persistence import ProviderConnectionStore
from openhands.sdk.errors import (
    DomainError,
    NotFound,
    UpstreamFailed,
    UpstreamTimeout,
)
from openhands.sdk.llm.auth.openai import (
    DEVICE_CODE_TIMEOUT_SECONDS,
    OPENAI_CODEX_MODELS,
    DeviceCode,
    OpenAISubscriptionAuth,
)
from openhands.sdk.llm.utils.unverified_models import (
    _extract_model_and_provider,
    _get_litellm_provider_names,
    get_supported_llm_models,
)
from openhands.sdk.llm.utils.verified_models import VERIFIED_MODELS
from openhands.sdk.logger import get_logger
from openhands.sdk.utils.cipher import Cipher


logger = get_logger(__name__)

_OLLAMA_PROVIDERS: frozenset[str] = frozenset({"ollama", "ollama_chat"})
_OLLAMA_DEFAULT_BASE_URL = "http://127.0.0.1:11434"
_OLLAMA_DISCOVERY_TIMEOUT = httpx.Timeout(2.0, connect=0.5)

llm_router = APIRouter(prefix="/llm", tags=["LLM"])


@dataclass(frozen=True)
class PendingDeviceLogin:
    """Server-side state for an in-progress device-code login."""

    device_code: DeviceCode
    expires_at: int
    epoch: int


_PENDING_OPENAI_DEVICE_LOGINS: dict[str, PendingDeviceLogin] = {}
_IN_FLIGHT_OPENAI_DEVICE_LOGINS: set[str] = set()
_OPENAI_DEVICE_LOGIN_LOCK = asyncio.Lock()
_OPENAI_DEVICE_LOGIN_EPOCH = 0


class ProvidersResponse(BaseModel):
    """Response containing the list of available LLM providers."""

    providers: list[str]


class ModelsResponse(BaseModel):
    """Response containing the list of available LLM models."""

    models: list[str]


class VerifiedModelsResponse(BaseModel):
    """Response containing verified LLM models organized by provider."""

    models: dict[str, list[str]]


class SubscriptionStatusResponse(BaseModel):
    """Safe subscription authentication status."""

    vendor: str = "openai"
    connected: bool
    account_email: str | None = None
    expires_at: int | None = None


class SubscriptionDeviceStartResponse(BaseModel):
    """Device-code challenge details for browser sign-in."""

    device_code: str = Field(description="Opaque server-side polling token.")
    user_code: str
    verification_uri: str
    verification_uri_complete: str | None = None
    expires_at: int
    interval_seconds: int


class SubscriptionDevicePollRequest(BaseModel):
    """Poll request for a previously-started subscription device login."""

    device_code: str


class SubscriptionModelsResponse(BaseModel):
    """Models available through a subscription provider."""

    vendor: str = "openai"
    models: list[str]


def _get_openai_subscription_auth() -> OpenAISubscriptionAuth:
    return OpenAISubscriptionAuth()


def _status_from_auth(auth: OpenAISubscriptionAuth) -> SubscriptionStatusResponse:
    creds = auth.get_credentials()
    if creds is None or creds.is_expired():
        return SubscriptionStatusResponse(connected=False)
    return SubscriptionStatusResponse(connected=True, expires_at=creds.expires_at)


@contextmanager
def _openai_upstream_errors() -> Iterator[None]:
    """Report a failed call to auth.openai.com as a gateway error, not a 500."""
    try:
        yield
    except httpx.TimeoutException as exc:
        raise UpstreamTimeout("OpenAI did not answer in time") from exc
    except httpx.HTTPError as exc:
        raise UpstreamFailed("OpenAI is unreachable") from exc
    except RuntimeError as exc:
        # The SDK raises RuntimeError for a non-2xx or malformed OpenAI answer.
        raise UpstreamFailed(f"OpenAI device login failed: {exc}") from exc


def _drop_expired_device_logins() -> None:
    now = int(time.time() * 1000)
    for key, pending in list(_PENDING_OPENAI_DEVICE_LOGINS.items()):
        if pending.expires_at <= now:
            _PENDING_OPENAI_DEVICE_LOGINS.pop(key, None)


@llm_router.get("/providers", response_model=ProvidersResponse)
async def list_providers() -> ProvidersResponse:
    """List all available LLM providers supported by LiteLLM."""
    providers = sorted(_get_litellm_provider_names())
    return ProvidersResponse(providers=providers)


def _normalize_ollama_tags_url(base_url: str | None) -> str | None:
    """Resolve an Ollama base URL to its ``/api/tags`` endpoint."""
    raw = (base_url or _OLLAMA_DEFAULT_BASE_URL).strip().rstrip("/")
    parsed = urlsplit(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    path = parsed.path.rstrip("/")
    for suffix in ("/api/tags", "/v1", "/api"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            break
    return f"{parsed.scheme}://{parsed.netloc}{path}/api/tags"


def _ollama_targets(
    provider: str | None,
    store: ProviderConnectionStore | None,
    cipher: Cipher | None,
) -> list[tuple[str, str]]:
    """Collect unique ``(provider, tags_url)`` pairs to probe for Ollama models."""
    env_base = os.environ.get("OLLAMA_API_BASE") or os.environ.get("OLLAMA_BASE_URL")
    candidates: list[tuple[str, str | None]] = []

    if store is not None:
        try:
            connections = store.list(cipher=cipher)
        except (OSError, DomainError, ValueError) as exc:
            logger.debug(
                "Skipping provider connections during Ollama discovery: %s",
                exc,
            )
            connections = []
        for conn in connections:
            if conn.provider in _OLLAMA_PROVIDERS and (
                provider is None or conn.provider == provider
            ):
                candidates.append((conn.provider, conn.base_url or env_base))

    if env_base and (provider is None or provider in _OLLAMA_PROVIDERS):
        target_provider = provider if provider in _OLLAMA_PROVIDERS else "ollama"
        candidates.append((target_provider, env_base))

    if provider in _OLLAMA_PROVIDERS and not candidates:
        candidates.append((provider, None))

    seen: set[tuple[str, str]] = set()
    targets: list[tuple[str, str]] = []
    for conn_provider, base_url in candidates:
        tags_url = _normalize_ollama_tags_url(base_url)
        if tags_url is None:
            continue
        key = (conn_provider, tags_url)
        if key not in seen:
            seen.add(key)
            targets.append(key)
    return targets


async def _fetch_ollama_tags(
    http_client: httpx.AsyncClient,
    conn_provider: str,
    tags_url: str,
) -> list[str]:
    """Query one Ollama ``/api/tags`` endpoint and return prefixed model IDs."""
    try:
        response = await http_client.get(tags_url)
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        logger.debug("Ollama model discovery failed for %s: %s", tags_url, exc)
        return []

    raw_models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(raw_models, list):
        return []

    prefix = f"{conn_provider}/"
    discovered: list[str] = []
    for entry in raw_models:
        if not isinstance(entry, dict):
            continue
        raw_name = entry.get("name") or entry.get("model")
        if not isinstance(raw_name, str):
            continue
        clean_name = raw_name.strip().removeprefix(prefix)
        if clean_name:
            discovered.append(f"{prefix}{clean_name}")
    return discovered


async def _discover_ollama_models(
    provider: str | None,
    store: ProviderConnectionStore | None,
    cipher: Cipher | None,
) -> list[str]:
    """Discover locally served Ollama models when Ollama is configured or requested."""
    targets = _ollama_targets(provider, store, cipher)
    if not targets:
        return []
    async with httpx.AsyncClient(timeout=_OLLAMA_DISCOVERY_TIMEOUT) as http_client:
        batches = await asyncio.gather(
            *(
                _fetch_ollama_tags(http_client, conn_provider, tags_url)
                for conn_provider, tags_url in targets
            )
        )
    return [model for batch in batches for model in batch]


@llm_router.get("/models", response_model=ModelsResponse)
async def list_models(
    provider: str | None = Query(
        default=None,
        description="Filter models by provider (e.g., 'openai', 'anthropic')",
    ),
    store: ProviderConnectionStore = Depends(get_provider_connections_store),
    cipher: Cipher | None = Depends(get_cipher),
) -> ModelsResponse:
    """List all available LLM models supported by LiteLLM and configured Ollama.

    Args:
        provider: Optional provider name to filter models by.

    Note: Bedrock models are excluded unless AWS credentials are configured.
    """
    discovered_ollama = await _discover_ollama_models(
        provider,
        store if isinstance(store, ProviderConnectionStore) else None,
        cipher if isinstance(cipher, Cipher) else None,
    )
    all_models = [*get_supported_llm_models(), *discovered_ollama]

    if provider is None:
        models = sorted(set(all_models))
    else:
        filtered_models = []
        verified_provider_models = set(VERIFIED_MODELS.get(provider, ()))
        for model in all_models:
            model_provider, _, _ = _extract_model_and_provider(model)
            if model_provider == provider or (
                model in verified_provider_models
                # A namespaced verified entry (an OpenRouter id with the
                # ``openrouter/`` prefix stripped, e.g. ``deepseek/deepseek-chat``)
                # can collide with another provider's real catalog model of the
                # same name. When it does, the model extracts to that other
                # provider, so only honor the verified-list match when the model
                # does not resolve to a different provider.
                and not ("/" in model and model_provider and model_provider != provider)
            ):
                filtered_models.append(model)
        models = sorted(set(filtered_models))

    return ModelsResponse(models=models)


@llm_router.get("/models/verified", response_model=VerifiedModelsResponse)
async def list_verified_models() -> VerifiedModelsResponse:
    """List all verified LLM models organized by provider.

    Verified models are those that have been tested and confirmed to work well
    with OpenHands.
    """
    return VerifiedModelsResponse(models=VERIFIED_MODELS)


@llm_router.get(
    "/subscription/openai/models", response_model=SubscriptionModelsResponse
)
async def list_openai_subscription_models() -> SubscriptionModelsResponse:
    """List models available through ChatGPT subscription authentication."""
    return SubscriptionModelsResponse(models=sorted(OPENAI_CODEX_MODELS))


@llm_router.get(
    "/subscription/openai/status", response_model=SubscriptionStatusResponse
)
async def get_openai_subscription_status() -> SubscriptionStatusResponse:
    """Return safe ChatGPT subscription connection state without tokens."""
    auth = _get_openai_subscription_auth()
    try:
        await auth.refresh_if_needed()
    except (RuntimeError, httpx.HTTPError):
        # A rejected refresh (RuntimeError) or an unreachable auth.openai.com
        # (httpx transport error) both leave no usable login right now.
        return SubscriptionStatusResponse(connected=False)
    return _status_from_auth(auth)


@llm_router.post(
    "/subscription/openai/device/start",
    response_model=SubscriptionDeviceStartResponse,
)
async def start_openai_subscription_device_login() -> SubscriptionDeviceStartResponse:
    """Start ChatGPT device-code sign-in without returning tokens."""
    auth = _get_openai_subscription_auth()
    with _openai_upstream_errors():
        challenge = await auth.start_device_login()
    token = secrets.token_urlsafe(32)
    expires_at = int(time.time() * 1000) + (DEVICE_CODE_TIMEOUT_SECONDS * 1000)
    async with _OPENAI_DEVICE_LOGIN_LOCK:
        _drop_expired_device_logins()
        _PENDING_OPENAI_DEVICE_LOGINS[token] = PendingDeviceLogin(
            device_code=challenge,
            expires_at=expires_at,
            epoch=_OPENAI_DEVICE_LOGIN_EPOCH,
        )
    return SubscriptionDeviceStartResponse(
        device_code=token,
        user_code=challenge.user_code,
        verification_uri=challenge.verification_url,
        expires_at=expires_at,
        interval_seconds=challenge.interval,
    )


@llm_router.post(
    "/subscription/openai/device/poll", response_model=SubscriptionStatusResponse
)
async def poll_openai_subscription_device_login(
    request: SubscriptionDevicePollRequest,
) -> SubscriptionStatusResponse:
    """Poll a ChatGPT device-code sign-in without returning tokens."""
    async with _OPENAI_DEVICE_LOGIN_LOCK:
        _drop_expired_device_logins()
        pending = _PENDING_OPENAI_DEVICE_LOGINS.pop(request.device_code, None)
        if pending is None:
            if request.device_code in _IN_FLIGHT_OPENAI_DEVICE_LOGINS:
                return SubscriptionStatusResponse(connected=False)
            raise NotFound("Subscription device login not found or expired")
        _IN_FLIGHT_OPENAI_DEVICE_LOGINS.add(request.device_code)

    auth = _get_openai_subscription_auth()
    credentials = None
    try:
        with _openai_upstream_errors():
            credentials = await auth.poll_device_login(
                pending.device_code, persist=False
            )
    finally:
        async with _OPENAI_DEVICE_LOGIN_LOCK:
            _IN_FLIGHT_OPENAI_DEVICE_LOGINS.discard(request.device_code)
            # Keep the opaque poll token usable if the provider is still pending
            # or if the polling request fails before credentials are obtained.
            if credentials is None and pending.epoch == _OPENAI_DEVICE_LOGIN_EPOCH:
                _PENDING_OPENAI_DEVICE_LOGINS[request.device_code] = pending

    async with _OPENAI_DEVICE_LOGIN_LOCK:
        current_epoch = _OPENAI_DEVICE_LOGIN_EPOCH
        if credentials is None:
            return SubscriptionStatusResponse(connected=False)
        if pending.epoch != current_epoch:
            return SubscriptionStatusResponse(connected=False)
        auth.save_credentials(credentials)
        return SubscriptionStatusResponse(
            connected=True, expires_at=credentials.expires_at
        )


@llm_router.post(
    "/subscription/openai/logout", response_model=SubscriptionStatusResponse
)
async def logout_openai_subscription() -> SubscriptionStatusResponse:
    """Remove stored ChatGPT subscription credentials."""
    global _OPENAI_DEVICE_LOGIN_EPOCH

    auth = _get_openai_subscription_auth()
    async with _OPENAI_DEVICE_LOGIN_LOCK:
        _OPENAI_DEVICE_LOGIN_EPOCH += 1
        _PENDING_OPENAI_DEVICE_LOGINS.clear()
        auth.logout()
    return SubscriptionStatusResponse(connected=False)
