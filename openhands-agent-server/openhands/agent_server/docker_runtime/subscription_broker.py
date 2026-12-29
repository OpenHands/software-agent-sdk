"""Host-owned OpenAI subscription broker for per-conversation Docker runtimes.

The host keeps the OAuth credential store. Each conversation container gets a
random conversation-scoped bearer token and an endpoint bound to that
conversation id; the broker swaps the token for the host's live OAuth access
token only when forwarding a Responses API request to the Codex backend.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import secrets
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from uuid import UUID

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from openhands.sdk.llm.auth.credentials import CredentialStore, OAuthCredentials
from openhands.sdk.llm.auth.openai import (
    CODEX_API_ENDPOINT,
    SUBSCRIPTION_BROKER_TOKEN_ENV,
    SUBSCRIPTION_BROKER_URL_ENV,
    SUBSCRIPTION_LOGIN_REQUIRED,
    OpenAISubscriptionAuth,
    SubscriptionLoginRequiredError,
)
from openhands.sdk.logger import get_logger


logger = get_logger(__name__)

CONTAINER_BROKER_HOST: Final[str] = "host.docker.internal"
MAX_REQUEST_BYTES: Final[int] = 32 * 1024 * 1024
_UPSTREAM_TIMEOUT: Final[httpx.Timeout] = httpx.Timeout(
    connect=10.0, read=600.0, write=60.0, pool=10.0
)
_UPSTREAM_REQUEST_HEADERS: Final[frozenset[str]] = frozenset(
    {
        "accept",
        "content-type",
        "openai-beta",
        "originator",
        "session-id",
        "thread-id",
        "user-agent",
    }
)
_RESPONSE_DROP_HEADERS: Final[frozenset[str]] = frozenset(
    {
        "connection",
        "content-encoding",
        "content-length",
        "date",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "server",
        "set-cookie",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "www-authenticate",
    }
)

MAX_CONCURRENT_BODY_READS: Final[int] = 8
MAX_CONCURRENT_BODY_READS_PER_GRANT: Final[int] = 4
MAX_TOTAL_REQUEST_BYTES: Final[int] = 2 * MAX_REQUEST_BYTES
MAX_TOTAL_REQUEST_BYTES_PER_GRANT: Final[int] = (
    MAX_TOTAL_REQUEST_BYTES - MAX_REQUEST_BYTES
)
BODY_READ_TIMEOUT_SECONDS: Final[float] = 30.0


@dataclass(frozen=True, slots=True)
class _HostCredential:
    access_token: str
    account_id: str | None


@dataclass(frozen=True, slots=True)
class _Grant:
    conversation_id: UUID
    models: frozenset[str]


class _BrokerServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.ready = threading.Event()

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        self.ready.set()


def _normalize_model(model: str) -> str:
    return model.strip().removeprefix("openai/")


async def _read_bounded_body(
    request: Request,
    limit: int,
    *,
    reserve: Callable[[int], bool],
    release: Callable[[int], None],
) -> tuple[bytes | None, int]:
    """Read a stream with a total deadline, per-chunk reservations, and a cap."""
    body = bytearray()
    reserved = 0
    success = False
    try:
        async with asyncio.timeout(BODY_READ_TIMEOUT_SECONDS):
            async for chunk in request.stream():
                if not chunk:
                    continue
                if len(body) + len(chunk) > limit:
                    return None, 0
                if not reserve(len(chunk)):
                    return None, 0
                reserved += len(chunk)
                body.extend(chunk)
        success = True
        return bytes(body), reserved
    finally:
        if not success and reserved:
            release(reserved)


def _docker_bridge_gateway() -> str:
    try:
        result = subprocess.run(
            [
                "docker",
                "network",
                "inspect",
                "bridge",
                "--format",
                "{{range .IPAM.Config}}{{.Gateway}} {{end}}",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(
            f"Could not inspect the Docker bridge network: {exc}"
        ) from exc
    if result.returncode != 0:
        raise RuntimeError("Could not inspect the Docker bridge network")
    for candidate in result.stdout.split():
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if not address.is_unspecified:
            return candidate
    raise RuntimeError(
        "Could not determine the Docker bridge gateway; "
        "set subscription_broker_bind explicitly"
    )


class DockerSubscriptionBroker:
    """Own the host credential lifecycle and a conversation-scoped proxy."""

    def __init__(
        self,
        *,
        credential_store: CredentialStore,
        profile_dir: Path | None = None,
        bind: str | None = None,
        container_host: str = CONTAINER_BROKER_HOST,
        allowed_models: Callable[[], frozenset[str]] | None = None,
        enabled: bool = True,
    ) -> None:
        self._credential_store = credential_store
        self._profile_dir = profile_dir
        self._bind = bind
        self._container_host = container_host
        self._allowed_models_provider = allowed_models
        self._enabled = enabled
        self._start_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._grants_lock = threading.Lock()
        self._grants: dict[bytes, _Grant] = {}
        self._digests: dict[UUID, bytes] = {}
        self._body_lock = threading.Lock()
        self._active_body_reads = 0
        self._active_body_by_conversation: dict[UUID, int] = {}
        self._in_flight_body_bytes = 0
        self._in_flight_body_by_conversation: dict[UUID, int] = {}
        self._models_lock = threading.Lock()
        self._models_cache: tuple[tuple[tuple[str, int, int], ...], frozenset[str]] = (
            (),
            frozenset(),
        )
        self._server: _BrokerServer | None = None
        self._thread: threading.Thread | None = None
        self._generation = 0
        self._port: int | None = None

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def running(self) -> bool:
        with self._state_lock:
            return (
                self._server is not None
                and self._thread is not None
                and self._thread.is_alive()
            )

    @property
    def port(self) -> int | None:
        with self._state_lock:
            return self._port

    @property
    def generation(self) -> int:
        with self._state_lock:
            return self._generation

    @property
    def active_body_reads(self) -> int:
        with self._body_lock:
            return self._active_body_reads

    @property
    def in_flight_body_bytes(self) -> int:
        with self._body_lock:
            return self._in_flight_body_bytes

    def in_flight_body_bytes_for(self, conversation_id: UUID) -> int:
        with self._body_lock:
            return self._in_flight_body_by_conversation.get(conversation_id, 0)

    def _acquire_body_slot(self, conversation_id: UUID) -> bool:
        with self._body_lock:
            if self._active_body_reads >= MAX_CONCURRENT_BODY_READS:
                return False
            per_conversation = self._active_body_by_conversation.get(conversation_id, 0)
            if per_conversation >= MAX_CONCURRENT_BODY_READS_PER_GRANT:
                return False
            self._active_body_reads += 1
            self._active_body_by_conversation[conversation_id] = per_conversation + 1
            return True

    def _release_body_slot(self, conversation_id: UUID) -> None:
        with self._body_lock:
            self._active_body_reads = max(0, self._active_body_reads - 1)
            remaining = self._active_body_by_conversation.get(conversation_id, 0) - 1
            if remaining > 0:
                self._active_body_by_conversation[conversation_id] = remaining
            else:
                self._active_body_by_conversation.pop(conversation_id, None)

    def _reserve_body_bytes(self, conversation_id: UUID, amount: int) -> bool:
        with self._body_lock:
            per_grant = self._in_flight_body_by_conversation.get(conversation_id, 0)
            if per_grant + amount > MAX_TOTAL_REQUEST_BYTES_PER_GRANT:
                return False
            if self._in_flight_body_bytes + amount > MAX_TOTAL_REQUEST_BYTES:
                return False
            self._in_flight_body_bytes += amount
            self._in_flight_body_by_conversation[conversation_id] = per_grant + amount
            return True

    def _release_body_bytes(self, conversation_id: UUID, amount: int) -> None:
        with self._body_lock:
            self._in_flight_body_bytes = max(0, self._in_flight_body_bytes - amount)
            remaining = (
                self._in_flight_body_by_conversation.get(conversation_id, 0) - amount
            )
            if remaining > 0:
                self._in_flight_body_by_conversation[conversation_id] = remaining
            else:
                self._in_flight_body_by_conversation.pop(conversation_id, None)

    async def astart(self) -> None:
        await asyncio.to_thread(self.ensure_started)

    def ensure_started(self) -> None:
        """Start the broker listener if it is not already running."""
        if not self._enabled:
            raise RuntimeError("The subscription broker is disabled")
        with self._start_lock:
            stale_server = False
            with self._state_lock:
                if (
                    self._server is not None
                    and self._thread is not None
                    and self._thread.is_alive()
                ):
                    return
                if self._server is not None:
                    stale_server = True
                self._server = None
                self._thread = None
                self._port = None
            if stale_server:
                with self._grants_lock:
                    self._grants.clear()
                    self._digests.clear()
            bind = self._resolve_bind()
            sock = self._bind_socket(bind)
            port = sock.getsockname()[1]
            config = uvicorn.Config(
                self._build_app(),
                lifespan="off",
                loop="asyncio",
                log_level="warning",
                access_log=False,
                log_config=None,
                timeout_keep_alive=5,
            )
            server = _BrokerServer(config)
            thread = threading.Thread(
                target=self._serve,
                args=(server, sock),
                name="openhands-subscription-broker",
                daemon=True,
            )
            with self._state_lock:
                self._server = server
                self._thread = thread
                self._port = port
            thread.start()
            deadline = time.monotonic() + 5.0
            while not server.ready.wait(0.05):
                if not thread.is_alive():
                    self._clear_if_server(server)
                    sock.close()
                    raise RuntimeError("Subscription broker failed to start")
                if time.monotonic() > deadline:
                    server.should_exit = True
                    thread.join(timeout=2)
                    self._clear_if_server(server)
                    sock.close()
                    raise RuntimeError("Subscription broker startup timed out")
            if not thread.is_alive():
                self._clear_if_server(server)
                sock.close()
                raise RuntimeError("Subscription broker failed to start")
            with self._state_lock:
                self._generation += 1
            logger.info("Docker subscription broker listening on %s:%s", bind, port)

    def _clear_if_server(self, server: _BrokerServer) -> None:
        cleared = False
        with self._state_lock:
            if self._server is server:
                self._server = None
                self._thread = None
                self._port = None
                cleared = True
        if cleared:
            with self._grants_lock:
                self._grants.clear()
                self._digests.clear()

    def stop(self) -> None:
        with self._start_lock:
            with self._state_lock:
                server, thread = self._server, self._thread
                self._server = None
                self._thread = None
                self._port = None
            with self._grants_lock:
                self._grants.clear()
                self._digests.clear()
            if server is not None:
                server.should_exit = True
                if thread is not None and thread is not threading.current_thread():
                    thread.join(timeout=5)

    def _serve(self, server: _BrokerServer, sock: socket.socket) -> None:
        try:
            server.run(sockets=[sock])
        except BaseException:
            logger.warning("Subscription broker listener stopped", exc_info=True)
        finally:
            self._clear_if_server(server)

    def _resolve_bind(self) -> str:
        candidate = self._bind or _docker_bridge_gateway()
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError as exc:
            raise RuntimeError("Invalid subscription broker bind address") from exc
        if address.is_unspecified:
            raise RuntimeError("Subscription broker cannot bind a wildcard address")
        return candidate

    @staticmethod
    def _bind_socket(bind: str) -> socket.socket:
        family = socket.AF_INET6 if ":" in bind else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((bind, 0))
            sock.listen(128)
        except BaseException:
            sock.close()
            raise
        return sock

    def _build_app(self) -> Starlette:
        return Starlette(
            routes=[
                Route(
                    "/conversations/{conversation_id}/responses",
                    self._handle_responses,
                    methods=["POST"],
                )
            ],
            debug=False,
        )

    def grant(self, conversation_id: UUID, models: frozenset[str] | None = None) -> str:
        allowed = self.allowed_models() if models is None else models
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).digest()
        with self._grants_lock:
            previous = self._digests.get(conversation_id)
            if previous is not None:
                self._grants.pop(previous, None)
            self._digests[conversation_id] = digest
            self._grants[digest] = _Grant(conversation_id, allowed)
        return token

    def revoke(self, conversation_id: UUID) -> None:
        with self._grants_lock:
            digest = self._digests.pop(conversation_id, None)
            if digest is not None:
                self._grants.pop(digest, None)

    def authorize(
        self, token: str | None, conversation_id: UUID
    ) -> frozenset[str] | None:
        if not token:
            return None
        digest = hashlib.sha256(token.encode()).digest()
        with self._grants_lock:
            grant = self._grants.get(digest)
            if grant is None or grant.conversation_id != conversation_id:
                return None
            return grant.models

    def container_env_with_generation(
        self, conversation_id: UUID, *, models: frozenset[str] | None = None
    ) -> tuple[dict[str, str], int | None]:
        """Return the container env and listener generation under one snapshot."""
        allowed = self.allowed_models() if models is None else models
        with self._state_lock:
            if (
                self._server is None
                or self._thread is None
                or not self._thread.is_alive()
                or self._port is None
            ):
                return {}, None
            port = self._port
            generation = self._generation
            token = self.grant(conversation_id, allowed)
        broker_url = (
            f"http://{self._container_host}:{port}/conversations/{conversation_id.hex}"
        )
        return (
            {
                SUBSCRIPTION_BROKER_URL_ENV: broker_url,
                SUBSCRIPTION_BROKER_TOKEN_ENV: token,
            },
            generation,
        )

    def container_env(
        self, conversation_id: UUID, *, models: frozenset[str] | None = None
    ) -> dict[str, str]:
        """Environment for a container; empty unless the broker is listening."""
        return self.container_env_with_generation(conversation_id, models=models)[0]

    def allowed_models(self) -> frozenset[str]:
        if self._allowed_models_provider is not None:
            return self._allowed_models_provider()
        if self._profile_dir is None or not self._profile_dir.is_dir():
            return frozenset()
        try:
            files = sorted(self._profile_dir.glob("*.json"))
            stamp = tuple(
                (path.name, path.stat().st_mtime_ns, path.stat().st_size)
                for path in files
            )
        except OSError:
            return frozenset()
        with self._models_lock:
            if self._models_cache[0] == stamp:
                return self._models_cache[1]
            models: set[str] = set()
            for path in files:
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(payload, dict):
                    continue
                if payload.get("auth_type") != "subscription":
                    continue
                if (payload.get("subscription_vendor") or "openai") != "openai":
                    continue
                model = payload.get("model")
                if isinstance(model, str):
                    normalized = _normalize_model(model)
                    if normalized:
                        models.add(normalized)
            self._models_cache = (stamp, frozenset(models))
            return self._models_cache[1]

    def _host_credential(self, *, extract_account_id: bool = True) -> _HostCredential:
        auth = OpenAISubscriptionAuth(credential_store=self._credential_store)
        credentials: OAuthCredentials | None = auth.refresh_if_needed_sync()
        if credentials is None:
            raise SubscriptionLoginRequiredError(SUBSCRIPTION_LOGIN_REQUIRED)
        return _HostCredential(
            access_token=credentials.access_token,
            account_id=(
                auth.extract_chatgpt_account_id(credentials)
                if extract_account_id
                else None
            ),
        )

    def check_host_login(self) -> None:
        """Raise if the host has no usable subscription credential."""
        if not self._enabled:
            raise RuntimeError("The subscription broker is disabled")
        self._host_credential(extract_account_id=False)

    @staticmethod
    def _error(
        status_code: int,
        message: str,
        *,
        code: str | None = None,
    ) -> JSONResponse:
        error: dict[str, str] = {"message": message}
        if code is not None:
            error["code"] = code
        return JSONResponse(
            {"error": error},
            status_code=status_code,
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_responses(self, request: Request) -> Response:
        raw_conversation_id = request.path_params.get("conversation_id", "")
        try:
            conversation_id = UUID(raw_conversation_id)
        except ValueError:
            return self._error(404, "Not found")
        authorization = request.headers.get("authorization", "")
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer":
            token = ""
        allowed_models = self.authorize(token.strip(), conversation_id)
        if allowed_models is None:
            return self._error(401, "Unauthorized")

        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                if int(content_length) > MAX_REQUEST_BYTES:
                    return self._error(413, "Request body too large")
            except ValueError:
                return self._error(400, "Invalid request")
        if not self._acquire_body_slot(conversation_id):
            return self._error(429, "Too many concurrent subscription requests")
        reserved = 0
        try:
            try:
                body, reserved = await _read_bounded_body(
                    request,
                    MAX_REQUEST_BYTES,
                    reserve=lambda amount: self._reserve_body_bytes(
                        conversation_id, amount
                    ),
                    release=lambda amount: self._release_body_bytes(
                        conversation_id, amount
                    ),
                )
            except TimeoutError:
                return self._error(408, "Request body timed out")
            except Exception:
                return self._error(400, "Request body interrupted")
            if body is None:
                return self._error(413, "Request body too large or budget exceeded")
            return await self._forward_responses(
                request, conversation_id, allowed_models, body
            )
        finally:
            self._release_body_slot(conversation_id)
            if reserved:
                self._release_body_bytes(conversation_id, reserved)

    async def _forward_responses(
        self,
        request: Request,
        conversation_id: UUID,
        allowed_models: frozenset[str],
        body: bytes,
    ) -> Response:
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return self._error(400, "Invalid JSON body")
        if not isinstance(payload, dict):
            return self._error(400, "Invalid JSON body")
        raw_model = payload.get("model")
        if not isinstance(raw_model, str) or not raw_model.strip():
            return self._error(400, "model is required")
        model = _normalize_model(raw_model)
        if model not in allowed_models:
            return self._error(403, "Model is not enabled for subscription access")

        try:
            credential = await asyncio.to_thread(self._host_credential)
        except SubscriptionLoginRequiredError:
            logger.warning(
                "Subscription broker has no usable host login for conversation %s",
                conversation_id.hex,
            )
            return self._error(
                401,
                SUBSCRIPTION_LOGIN_REQUIRED,
                code="subscription_login_required",
            )
        except Exception:
            logger.warning(
                "Subscription broker credential refresh failed for conversation %s",
                conversation_id.hex,
            )
            return self._error(502, "Subscription credential unavailable")

        upstream_headers: dict[str, str] = {
            name: value
            for name, value in request.headers.items()
            if name.lower() in _UPSTREAM_REQUEST_HEADERS
        }
        upstream_headers.setdefault("content-type", "application/json")
        upstream_headers["Authorization"] = f"Bearer {credential.access_token}"
        upstream_headers["Accept-Encoding"] = "identity"
        if credential.account_id:
            upstream_headers["chatgpt-account-id"] = credential.account_id

        client = httpx.AsyncClient(
            timeout=_UPSTREAM_TIMEOUT,
            follow_redirects=False,
        )
        try:
            upstream_request = client.build_request(
                "POST",
                CODEX_API_ENDPOINT,
                content=body,
                headers=upstream_headers,
            )
            upstream = await client.send(upstream_request, stream=True)
        except httpx.HTTPError:
            await client.aclose()
            logger.warning(
                "Subscription broker upstream request failed for conversation %s",
                conversation_id.hex,
            )
            return self._error(502, "Subscription upstream request failed")

        if upstream.status_code in (401, 403):
            await upstream.aclose()
            await client.aclose()
            logger.warning(
                "Subscription broker upstream rejected the host login for "
                "conversation %s",
                conversation_id.hex,
            )
            return self._error(
                401,
                SUBSCRIPTION_LOGIN_REQUIRED,
                code="subscription_login_required",
            )

        response_headers = {
            name: value
            for name, value in upstream.headers.items()
            if name.lower() not in _RESPONSE_DROP_HEADERS
        }

        async def stream_body():
            try:
                async for chunk in upstream.aiter_bytes():
                    if chunk:
                        yield chunk
            finally:
                await upstream.aclose()
                await client.aclose()

        return StreamingResponse(
            stream_body(),
            status_code=upstream.status_code,
            headers=response_headers,
        )
