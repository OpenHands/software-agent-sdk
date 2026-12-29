"""Host subscription broker tests for Docker conversations."""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr

from openhands.agent_server.config import Config
from openhands.agent_server.docker_runtime import (
    subscription_broker as broker_module,
)
from openhands.agent_server.docker_runtime.registry import DockerConversationRegistry
from openhands.agent_server.docker_runtime.routers import (
    _ensure_subscription_broker,
    _prepare_forward,
    start_docker_conversation,
)
from openhands.agent_server.docker_runtime.subscription_broker import (
    CONTAINER_BROKER_HOST,
    MAX_REQUEST_BYTES,
    DockerSubscriptionBroker,
)
from openhands.agent_server.launch import launch_source, server_launch_stores
from openhands.agent_server.persistence import PersistedSettings, ServerStores
from openhands.sdk import LLM, Message, TextContent
from openhands.sdk.conversation.request import StartConversationRequest
from openhands.sdk.errors import Unprocessable
from openhands.sdk.launch import (
    AgentLaunchError,
    LaunchRuntime,
    SubscriptionLoginRequired,
    finalize,
)
from openhands.sdk.llm.auth import openai as openai_auth
from openhands.sdk.llm.auth.credentials import CredentialStore, OAuthCredentials
from openhands.sdk.llm.auth.openai import (
    SUBSCRIPTION_BROKER_TOKEN_ENV,
    SUBSCRIPTION_BROKER_URL_ENV,
    SUBSCRIPTION_LOGIN_REQUIRED,
    OpenAISubscriptionAuth,
    SubscriptionLoginRequiredError,
)
from openhands.sdk.settings.model import OpenHandsAgentSettings
from openhands.sdk.utils.pydantic_secrets import cipher_context
from openhands.sdk.workspace import LocalWorkspace


HOST_ACCESS_TOKEN = "host-access-secret"
HOST_REFRESH_TOKEN = "host-refresh-secret"
MODEL = "gpt-5.5"


class FakeUpstream:
    def __init__(self) -> None:
        self.requests: list[SimpleNamespace] = []
        self.status = 200
        self.headers: dict[str, str] = {"Content-Type": "application/json"}
        self.chunks: list[bytes] = [b'{"id":"resp_1","ok":true}']
        self.stream = False
        self.gate: tuple[threading.Event, threading.Event] | None = None
        self.url = ""


@pytest.fixture
def upstream() -> Iterator[FakeUpstream]:
    state = FakeUpstream()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            state.requests.append(
                SimpleNamespace(
                    path=self.path,
                    headers={key.lower(): value for key, value in self.headers.items()},
                    body=body,
                )
            )
            self.send_response(state.status)
            for key, value in state.headers.items():
                self.send_header(key, value)
            if not state.stream:
                data = b"".join(state.chunks)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self.end_headers()
            for index, chunk in enumerate(state.chunks):
                self.wfile.write(chunk)
                self.wfile.flush()
                if index == 0 and state.gate is not None:
                    state.gate[0].set()
                    if not state.gate[1].wait(5):
                        raise TimeoutError("gate not released")

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.url = f"http://127.0.0.1:{server.server_port}/backend-api/codex/responses"  # type: ignore[attr-defined]
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def make_broker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upstream: FakeUpstream
):
    monkeypatch.setattr(broker_module, "CODEX_API_ENDPOINT", upstream.url)
    monkeypatch.setattr(
        OpenAISubscriptionAuth,
        "extract_chatgpt_account_id",
        lambda self, credentials: "acct-test",
    )
    started: list[DockerSubscriptionBroker] = []

    def factory(
        *,
        access: str | None = HOST_ACCESS_TOKEN,
        refresh: str = HOST_REFRESH_TOKEN,
        expires_at: int | None = None,
        allowed: frozenset[str] = frozenset({MODEL}),
        store: CredentialStore | None = None,
        store_dir: Path | None = None,
        bind: str = "127.0.0.1",
        container_host: str = "127.0.0.1",
        profile_dir: Path | None = None,
    ) -> DockerSubscriptionBroker:
        credential_store = store or CredentialStore(
            credentials_dir=store_dir or (tmp_path / f"auth-{len(started)}")
        )
        if access is not None:
            credential_store.save(
                OAuthCredentials(
                    vendor="openai",
                    access_token=access,
                    refresh_token=refresh,
                    expires_at=(
                        expires_at
                        if expires_at is not None
                        else int(time.time() * 1000) + 3_600_000
                    ),
                )
            )
        broker = DockerSubscriptionBroker(
            credential_store=credential_store,
            profile_dir=profile_dir,
            bind=bind,
            container_host=container_host,
            allowed_models=(lambda: allowed) if profile_dir is None else None,
        )
        broker.ensure_started()
        started.append(broker)
        return broker

    yield factory
    for broker in started:
        broker.stop()


def _target(broker: DockerSubscriptionBroker, conversation_id: UUID) -> tuple[str, str]:
    env = broker.container_env(conversation_id)
    return (
        env[SUBSCRIPTION_BROKER_URL_ENV] + "/responses",
        env[SUBSCRIPTION_BROKER_TOKEN_ENV],
    )


def _post(
    url: str,
    token: str,
    *,
    model: str = f"openai/{MODEL}",
    extra_headers: dict[str, str] | None = None,
    content: bytes | None = None,
) -> httpx.Response:
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)
    payload = (
        content
        or json.dumps(
            {
                "model": model,
                "input": [{"role": "user", "content": "hi"}],
                "stream": True,
            }
        ).encode()
    )
    return httpx.post(url, headers=headers, content=payload, timeout=10)


def test_broker_forwards_with_host_oauth_and_scoped_token(
    make_broker, upstream: FakeUpstream, caplog: pytest.LogCaptureFixture
) -> None:
    broker = make_broker()
    url, token = _target(broker, uuid4())

    response = _post(
        url,
        token,
        extra_headers={
            "Accept": "text/event-stream",
            "OpenAI-Beta": "responses=experimental",
            "originator": "codex_cli_rs",
            "session-id": "session-1",
            "thread-id": "thread-1",
            "chatgpt-account-id": "spoofed",
            "Cookie": "host-secret=1",
        },
    )

    assert response.status_code == 200
    assert response.content == b'{"id":"resp_1","ok":true}'
    assert len(upstream.requests) == 1
    forwarded = upstream.requests[0]
    assert forwarded.path == "/backend-api/codex/responses"
    assert forwarded.headers["authorization"] == f"Bearer {HOST_ACCESS_TOKEN}"
    assert forwarded.headers["chatgpt-account-id"] == "acct-test"
    assert "cookie" not in forwarded.headers
    assert forwarded.headers["session-id"] == "session-1"
    assert forwarded.headers["thread-id"] == "thread-1"
    assert json.loads(forwarded.body)["model"] == f"openai/{MODEL}"
    for secret in (HOST_ACCESS_TOKEN, HOST_REFRESH_TOKEN, token, "spoofed"):
        assert secret not in response.text
        assert secret not in caplog.text


def test_broker_rejects_unauthorized_and_cross_conversation_tokens(
    make_broker, upstream: FakeUpstream
) -> None:
    broker = make_broker()
    url_a, token_a = _target(broker, uuid4())
    url_b, token_b = _target(broker, uuid4())

    assert httpx.post(url_a, json={"model": MODEL}, timeout=10).status_code == 401
    assert _post(url_a, "wrong-token").status_code == 401
    assert _post(url_b, token_a).status_code == 401
    assert _post(url_a, token_b).status_code == 401
    assert _post(url_a, token_a).status_code == 200

    assert len(upstream.requests) == 1
    assert (
        upstream.requests[0].headers["authorization"] == f"Bearer {HOST_ACCESS_TOKEN}"
    )


def test_broker_rejects_models_not_in_subscription_profiles(
    make_broker, upstream: FakeUpstream
) -> None:
    broker = make_broker(allowed=frozenset({MODEL}))
    url, token = _target(broker, uuid4())

    assert _post(url, token, model="gpt-4o").status_code == 403
    assert _post(url, token, model="openai/gpt-4o").status_code == 403
    assert upstream.requests == []
    assert _post(url, token).status_code == 200
    assert len(upstream.requests) == 1


def test_broker_discovers_models_from_subscription_profiles(tmp_path: Path) -> None:
    profile_dir = tmp_path / "profiles"
    profile_dir.mkdir()
    (profile_dir / "sub.json").write_text(
        json.dumps({"model": "openai/gpt-5.5", "auth_type": "subscription"})
    )
    (profile_dir / "api.json").write_text(
        json.dumps({"model": "gpt-4o", "auth_type": "api_key"})
    )
    store = CredentialStore(credentials_dir=tmp_path / "auth")
    broker = DockerSubscriptionBroker(
        credential_store=store,
        profile_dir=profile_dir,
        bind="127.0.0.1",
    )
    assert broker.allowed_models() == frozenset({"gpt-5.5"})
    assert broker.container_env(uuid4()) == {}
    assert CONTAINER_BROKER_HOST == "host.docker.internal"
    assert MAX_REQUEST_BYTES == 32 * 1024 * 1024


def test_broker_rejects_oversized_bodies_without_forwarding(
    make_broker, upstream: FakeUpstream
) -> None:
    broker = make_broker()
    url, token = _target(broker, uuid4())
    response = _post(url, token, content=b"x" * (MAX_REQUEST_BYTES + 1))
    assert response.status_code == 413
    assert upstream.requests == []


def test_broker_refreshes_expired_credential_once_across_conversations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_broker,
    upstream: FakeUpstream,
) -> None:
    credential_store = CredentialStore(credentials_dir=tmp_path / "shared-auth")
    credential_store.save(
        OAuthCredentials(
            vendor="openai",
            access_token="old-access-secret",
            refresh_token="refresh-old",
            expires_at=int(time.time() * 1000) - 60_000,
        )
    )
    calls: list[str] = []
    calls_lock = threading.Lock()

    def refresh(refresh_token: str) -> dict[str, Any]:
        with calls_lock:
            calls.append(refresh_token)
        time.sleep(0.05)
        return {
            "access_token": "new-access-secret",
            "refresh_token": "refresh-new",
            "expires_in": 3600,
        }

    monkeypatch.setattr(openai_auth, "_refresh_access_token_sync", refresh)
    broker = make_broker(store=credential_store, access=None)
    targets = [_target(broker, uuid4()) for _ in range(2)]

    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(
            pool.map(
                lambda item: _post(item[0], item[1]), [targets[i % 2] for i in range(6)]
            )
        )

    assert [response.status_code for response in responses] == [200] * 6
    assert calls == ["refresh-old"]
    assert len(upstream.requests) == 6
    assert {request.headers["authorization"] for request in upstream.requests} == {
        "Bearer new-access-secret"
    }
    assert targets[0][1] != targets[1][1]
    stored = credential_store.get("openai")
    assert stored is not None
    assert stored.access_token == "new-access-secret"
    assert stored.refresh_token == "refresh-new"


def test_broker_maps_revoked_login_to_non_sensitive_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_broker, upstream: FakeUpstream
) -> None:
    credential_store = CredentialStore(credentials_dir=tmp_path / "auth")
    credential_store.save(
        OAuthCredentials(
            vendor="openai",
            access_token="revoked-access-secret",
            refresh_token="revoked-refresh-secret",
            expires_at=int(time.time() * 1000) - 60_000,
        )
    )

    def revoked(_refresh_token: str) -> dict[str, Any]:
        raise SubscriptionLoginRequiredError(SUBSCRIPTION_LOGIN_REQUIRED)

    monkeypatch.setattr(openai_auth, "_refresh_access_token_sync", revoked)
    broker = make_broker(store=credential_store, access=None)
    url, token = _target(broker, uuid4())

    response = _post(url, token)
    assert response.status_code == 401
    assert response.json() == {
        "error": {
            "message": SUBSCRIPTION_LOGIN_REQUIRED,
            "code": "subscription_login_required",
        }
    }
    for secret in (
        "revoked-access-secret",
        "revoked-refresh-secret",
        token,
        HOST_ACCESS_TOKEN,
    ):
        assert secret not in response.text
    assert credential_store.get("openai") is None
    assert upstream.requests == []
    assert _post(url, token).status_code == 401
    assert upstream.requests == []


def test_broker_missing_login_fails_closed(
    tmp_path: Path, make_broker, upstream: FakeUpstream
) -> None:
    credential_store = CredentialStore(credentials_dir=tmp_path / "auth")
    broker = make_broker(store=credential_store, access=None)

    with pytest.raises(SubscriptionLoginRequiredError):
        broker.check_host_login()

    url, token = _target(broker, uuid4())
    response = _post(url, token)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "subscription_login_required"
    assert upstream.requests == []


def test_broker_streams_sse_chunks_incrementally(
    make_broker, upstream: FakeUpstream
) -> None:
    first = b'event: response.output_text.delta\ndata: {"delta":"he"}\n\n'
    second = b'event: response.completed\ndata: {"done":true}\n\n'
    upstream.stream = True
    upstream.headers = {"Content-Type": "text/event-stream"}
    upstream.chunks = [first, second]
    gate = (threading.Event(), threading.Event())
    upstream.gate = gate
    broker = make_broker()
    url, token = _target(broker, uuid4())

    received = bytearray()
    with httpx.stream(
        "POST",
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        content=json.dumps({"model": MODEL, "input": "hi", "stream": True}).encode(),
        timeout=10,
    ) as response:
        assert response.status_code == 200
        assert response.headers["content-type"] == "text/event-stream"
        iterator = response.iter_raw()
        received.extend(next(iterator))
        assert gate[0].wait(5)
        assert bytes(received) == first
        gate[1].set()
        for chunk in iterator:
            received.extend(chunk)
    assert bytes(received) == first + second
    assert len(upstream.requests) == 1


def _write_subscription_profile(
    profile_dir: Path, model: str = "openai/gpt-5.5"
) -> None:
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "sub.json").write_text(
        json.dumps({"model": model, "auth_type": "subscription"})
    )


def _docker_env_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "persistence"))
    return Config(
        conversation_runtime="docker",
        conversations_path=tmp_path / "conversations",
        workspace_path=tmp_path / "workspace",
        secret_key=SecretStr("outer-key"),
        subscription_broker_bind="127.0.0.1",
    )


def _mock_docker_run(
    runtime: DockerConversationRegistry, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[list[str], dict[str, str]]]:
    commands: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr("os.getuid", lambda: 1000, raising=False)
    monkeypatch.setattr("os.getgid", lambda: 1000, raising=False)

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        commands.append((command, kwargs["env"]))
        return subprocess.CompletedProcess(
            command, 0, stdout="container-id\n", stderr=""
        )

    def fake_execute(command: list[str]) -> subprocess.CompletedProcess:
        if command[:2] == ["docker", "port"]:
            return subprocess.CompletedProcess(
                command, 0, stdout="127.0.0.1:32123\n", stderr=""
            )
        return subprocess.CompletedProcess(command, 0, stdout="true\n", stderr="")

    monkeypatch.setattr(
        "openhands.agent_server.docker_runtime.registry.subprocess.run", fake_run
    )
    monkeypatch.setattr(
        "openhands.agent_server.docker_runtime.registry.execute_command", fake_execute
    )
    monkeypatch.setattr(runtime, "_wait_until_ready", lambda container: None)
    return commands


def _sse_hello(upstream: FakeUpstream) -> None:
    upstream.stream = True
    upstream.headers = {"Content-Type": "text/event-stream"}
    upstream.chunks = [
        (
            b"event: response.output_text.delta\n"
            b'data: {"type":"response.output_text.delta","item_id":"msg_1",'
            b'"output_index":0,"content_index":0,"delta":"hello",'
            b'"sequence_number":0}\n\n'
        ),
        (
            b"event: response.completed\n"
            b'data: {"type":"response.completed","sequence_number":1,"response":'
            b'{"id":"resp_1","object":"response","created_at":1,"status":"completed",'
            b'"model":"gpt-5.5","output":[{"id":"msg_1","type":"message",'
            b'"role":"assistant","status":"completed","content":[{"type":"output_text",'
            b'"text":"hello","annotations":[]}]}],"usage":{"input_tokens":1,'
            b'"output_tokens":1,"total_tokens":2,"input_tokens_details":'
            b'{"cached_tokens":0},"output_tokens_details":{"reasoning_tokens":0}},'
            b'"parallel_tool_calls":true,"tool_choice":"auto","tools":[]}}\n\n'
        ),
    ]


@pytest.mark.asyncio
async def test_docker_subscription_payload_reaches_fake_upstream(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    upstream: FakeUpstream,
) -> None:
    monkeypatch.setattr(broker_module, "CODEX_API_ENDPOINT", upstream.url)
    monkeypatch.setattr(
        OpenAISubscriptionAuth,
        "extract_chatgpt_account_id",
        lambda self, credentials: "acct-test",
    )
    _sse_hello(upstream)
    config = _docker_env_setup(tmp_path, monkeypatch)
    stores = ServerStores.from_config(config)
    _write_subscription_profile(stores.profile_dir / "profiles")
    CredentialStore(credentials_dir=stores.profile_dir / "auth").save(
        OAuthCredentials(
            vendor="openai",
            access_token=HOST_ACCESS_TOKEN,
            refresh_token=HOST_REFRESH_TOKEN,
            expires_at=int(time.time() * 1000) + 3_600_000,
        )
    )
    registry = DockerConversationRegistry(config, stores)
    registry.subscription_broker._container_host = "127.0.0.1"
    try:
        body = StartConversationRequest(
            workspace=LocalWorkspace(working_dir="/workspace"),
            agent_settings=OpenHandsAgentSettings(
                llm=LLM(model=f"openai/{MODEL}", auth_type="subscription")
            ).model_dump(mode="json"),
        ).model_dump(mode="json", context={"expose_secrets": True})
        payload, launched, _, _, subscription_models = await _prepare_forward(
            body, registry, existing=False
        )
        assert subscription_models == (MODEL,)
        await _ensure_subscription_broker(registry)

        conversation_id = uuid4()
        identity = registry.provisioning.create(conversation_id)
        identity = identity.model_copy(
            update={
                "subscription_enabled": True,
                "subscription_models": [MODEL],
                "launched_agent_profile": launched,
            }
        )
        registry.provisioning.save(identity)
        commands = _mock_docker_run(registry, monkeypatch)
        registry._build_container(conversation_id)
        command, container_env = commands[0]

        broker_url = container_env[SUBSCRIPTION_BROKER_URL_ENV]
        broker_token = container_env[SUBSCRIPTION_BROKER_TOKEN_ENV]
        assert broker_url.startswith(
            f"http://127.0.0.1:{registry.subscription_broker.port}/conversations/"
        )
        assert broker_token
        assert "-e" in command and SUBSCRIPTION_BROKER_URL_ENV in command
        assert broker_token not in " ".join(command)
        assert HOST_ACCESS_TOKEN not in json.dumps(container_env)
        assert HOST_REFRESH_TOKEN not in json.dumps(container_env)

        forwarded = payload(identity.cipher)
        serialized_forwarded = json.dumps(forwarded)
        assert HOST_ACCESS_TOKEN not in serialized_forwarded
        assert HOST_REFRESH_TOKEN not in serialized_forwarded
        assert broker_token not in serialized_forwarded

        monkeypatch.setenv(
            "OH_PERSISTENCE_DIR", str(tmp_path / "container-persistence")
        )
        monkeypatch.setenv(SUBSCRIPTION_BROKER_URL_ENV, broker_url)
        monkeypatch.setenv(SUBSCRIPTION_BROKER_TOKEN_ENV, broker_token)
        start = StartConversationRequest.model_validate(
            forwarded, context=cipher_context(identity.cipher)
        )
        source = launch_source(
            start,
            lambda: server_launch_stores(
                PersistedSettings(), stores, identity.cipher, ()
            ),
            identity.cipher,
        )
        launched_agent = finalize(source, LaunchRuntime(browser_available=False))
        agent_llm = launched_agent.agent.llm
        assert agent_llm.auth_type == "subscription"
        assert agent_llm.is_subscription
        assert agent_llm.base_url == broker_url
        assert agent_llm._get_litellm_api_key_value() == broker_token
        llm_dump = json.dumps(
            agent_llm.model_dump(mode="json", context={"expose_secrets": True})
        )
        assert HOST_ACCESS_TOKEN not in llm_dump
        assert HOST_REFRESH_TOKEN not in llm_dump
        assert broker_token not in llm_dump

        response = agent_llm.responses(
            messages=[
                Message(role="system", content=[TextContent(text="system")]),
                Message(role="user", content=[TextContent(text="hi")]),
            ]
        )
        content = response.message.content[0]
        assert isinstance(content, TextContent)
        assert content.text == "hello"
        forwarded_request = upstream.requests[0]
        assert forwarded_request.headers["authorization"] == (
            f"Bearer {HOST_ACCESS_TOKEN}"
        )
        assert forwarded_request.headers["chatgpt-account-id"] == "acct-test"
        assert json.loads(forwarded_request.body)["model"] == MODEL
        assert broker_token not in json.dumps(
            {key: value for key, value in forwarded_request.headers.items()}
        )
    finally:
        await asyncio.to_thread(registry.subscription_broker.stop)


@pytest.mark.parametrize("revoked", [False, True], ids=["missing", "revoked"])
@pytest.mark.asyncio
async def test_docker_start_without_usable_host_login_creates_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    revoked: bool,
) -> None:
    config = _docker_env_setup(tmp_path, monkeypatch)
    stores = ServerStores.from_config(config)
    _write_subscription_profile(stores.profile_dir / "profiles")
    if revoked:
        credential_store = CredentialStore(credentials_dir=stores.profile_dir / "auth")
        credential_store.save(
            OAuthCredentials(
                vendor="openai",
                access_token="revoked-access-secret",
                refresh_token="revoked-refresh-secret",
                expires_at=int(time.time() * 1000) - 60_000,
            )
        )

        def revoked_refresh(_refresh_token: str) -> dict[str, Any]:
            raise SubscriptionLoginRequiredError(SUBSCRIPTION_LOGIN_REQUIRED)

        monkeypatch.setattr(openai_auth, "_refresh_access_token_sync", revoked_refresh)
    registry = DockerConversationRegistry(config, stores)
    conversation_id = uuid4()
    body = {
        "conversation_id": str(conversation_id),
        "conversation_runtime": "docker",
        "workspace": {"kind": "LocalWorkspace", "working_dir": "/workspace"},
        "agent_settings": OpenHandsAgentSettings(
            llm=LLM(model=f"openai/{MODEL}", auth_type="subscription")
        ).model_dump(mode="json"),
    }
    try:
        with pytest.raises(Unprocessable) as exc_info:
            await start_docker_conversation(body, registry)
        detail = exc_info.value.detail
        assert isinstance(detail, dict)
        assert detail["code"] == "subscription_login_required"
        message = str(detail["message"])
        assert "subscription" in message.lower()
        for secret in (
            "revoked-access-secret",
            "revoked-refresh-secret",
            HOST_ACCESS_TOKEN,
        ):
            assert secret not in message
        assert not registry.provisioning.manifest_path(conversation_id).exists()
        assert not registry.conversation_dir(conversation_id).exists()
    finally:
        await asyncio.to_thread(registry.subscription_broker.stop)


def test_subscription_launch_error_is_exported() -> None:
    error = SubscriptionLoginRequired("OpenAI subscription login is required")
    assert isinstance(error, AgentLaunchError)
    assert error.code == "subscription_login_required"


@pytest.mark.asyncio
async def test_broker_rejects_chunked_body_without_content_length(
    make_broker,
    upstream: FakeUpstream,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(broker_module, "MAX_REQUEST_BYTES", 32)
    broker = make_broker()
    url, token = _target(broker, uuid4())

    async def chunks():
        yield b'{"model":"' + b"x" * 24
        yield b"x" * 24

    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.post(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            content=chunks(),
        )
    assert response.status_code == 413
    assert upstream.requests == []


def test_broker_recovers_after_listener_thread_dies(
    make_broker, upstream: FakeUpstream
) -> None:
    broker = make_broker()
    assert broker.running
    server = broker._server
    thread = broker._thread
    assert server is not None and thread is not None
    server.should_exit = True
    thread.join(timeout=5)

    assert not broker.running
    assert broker.container_env(uuid4()) == {}

    broker.ensure_started()
    assert broker.running
    url, token = _target(broker, uuid4())
    assert _post(url, token).status_code == 200


def test_subscription_container_build_requires_running_broker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _docker_env_setup(tmp_path, monkeypatch)
    stores = ServerStores.from_config(config)
    registry = DockerConversationRegistry(config, stores)
    conversation_id = uuid4()
    identity = registry.provisioning.create(conversation_id).model_copy(
        update={"subscription_enabled": True, "subscription_models": [MODEL]}
    )
    registry.provisioning.save(identity)
    commands = _mock_docker_run(registry, monkeypatch)

    def broker_down() -> None:
        raise RuntimeError("listener unavailable")

    monkeypatch.setattr(registry.subscription_broker, "ensure_started", broker_down)
    with pytest.raises(RuntimeError, match="Subscription broker is unavailable"):
        registry._build_container(conversation_id)
    assert commands == []


@pytest.mark.asyncio
@pytest.mark.parametrize("requested_model", [None, "gpt-4o"])
async def test_existing_conversation_keeps_its_subscription_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    requested_model: str | None,
) -> None:
    config = _docker_env_setup(tmp_path, monkeypatch)
    stores = ServerStores.from_config(config)
    CredentialStore(credentials_dir=stores.profile_dir / "auth").save(
        OAuthCredentials(
            vendor="openai",
            access_token=HOST_ACCESS_TOKEN,
            refresh_token=HOST_REFRESH_TOKEN,
            expires_at=int(time.time() * 1000) + 3_600_000,
        )
    )
    registry = DockerConversationRegistry(config, stores)
    conversation_id = uuid4()
    identity = registry.provisioning.create(conversation_id).model_copy(
        update={"subscription_enabled": True, "subscription_models": [MODEL]}
    )
    registry.provisioning.save(identity)
    conversation_dir = registry.conversation_dir(conversation_id)
    conversation_dir.mkdir(parents=True, exist_ok=True)
    (conversation_dir / "meta.json").write_text("{}")

    async def stop_here(_conversation_id: UUID):
        raise RuntimeError("stop-here")

    monkeypatch.setattr(registry, "get_or_create", stop_here)
    llm = LLM(
        model=f"openai/{requested_model or MODEL}",
        auth_type="subscription",
    )
    body = {
        "conversation_id": str(conversation_id),
        "conversation_runtime": "docker",
        "workspace": {"kind": "LocalWorkspace", "working_dir": "/workspace"},
        "agent_settings": OpenHandsAgentSettings(llm=llm).model_dump(mode="json"),
    }
    try:
        with pytest.raises(Exception) as exc_info:
            await start_docker_conversation(body, registry)
        assert exc_info.value.__class__.__name__ == "UpstreamFailed"
        stored = registry.provisioning.load(conversation_id)
        assert stored.subscription_enabled is True
        assert stored.subscription_models == [MODEL]
    finally:
        await asyncio.to_thread(registry.subscription_broker.stop)


@pytest.mark.asyncio
async def test_read_bounded_body_does_not_pull_chunks_after_limit() -> None:
    pulled: list[int] = []
    released: list[int] = []

    class SlowRequest:
        async def stream(self):
            pulled.append(1)
            yield b"12345"
            pulled.append(2)
            yield b"67890"
            pulled.append(3)
            yield b"abcde"

    body, reserved = await broker_module._read_bounded_body(
        cast(Any, SlowRequest()),
        4,
        reserve=lambda amount: True,
        release=released.append,
    )
    assert body is None
    assert reserved == 0
    assert pulled == [1]
    assert released == []


@pytest.mark.asyncio
async def test_read_bounded_body_timeout_releases_reserved_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(broker_module, "BODY_READ_TIMEOUT_SECONDS", 0.05)
    released: list[int] = []

    class SlowRequest:
        async def stream(self):
            yield b"12345"
            await asyncio.sleep(5)
            yield b"67890"

    with pytest.raises(TimeoutError):
        await broker_module._read_bounded_body(
            cast(Any, SlowRequest()),
            100,
            reserve=lambda amount: True,
            release=released.append,
        )
    assert released == [5]


@pytest.mark.asyncio
async def test_broker_slow_chunked_client_times_out_and_releases_state(
    make_broker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(broker_module, "BODY_READ_TIMEOUT_SECONDS", 0.2)
    broker = make_broker()
    conversation_id = uuid4()
    env = broker.container_env(conversation_id)
    token = env[SUBSCRIPTION_BROKER_TOKEN_ENV]
    port = broker.port
    assert port is not None
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(
        (
            f"POST /conversations/{conversation_id.hex}/responses HTTP/1.1\r\n"
            "Host: 127.0.0.1\r\n"
            f"Authorization: Bearer {token}\r\n"
            "Content-Type: application/json\r\n"
            "Transfer-Encoding: chunked\r\n\r\n"
            "5\r\n12345\r\n"
        ).encode()
    )
    await writer.drain()
    for _ in range(100):
        if broker.active_body_reads == 1 and broker.in_flight_body_bytes == 5:
            break
        await asyncio.sleep(0.01)
    assert broker.active_body_reads == 1
    assert broker.in_flight_body_bytes == 5
    response = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3)
    assert b"408" in response
    for _ in range(100):
        if broker.active_body_reads == 0 and broker.in_flight_body_bytes == 0:
            break
        await asyncio.sleep(0.01)
    assert broker.active_body_reads == 0
    assert broker.in_flight_body_bytes == 0
    writer.close()
    await writer.wait_closed()


def test_broker_body_admission_enforces_per_grant_global_and_budget(
    make_broker, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (
        broker_module.MAX_TOTAL_REQUEST_BYTES_PER_GRANT
        >= broker_module.MAX_REQUEST_BYTES
    )
    assert (
        broker_module.MAX_TOTAL_REQUEST_BYTES_PER_GRANT
        < broker_module.MAX_TOTAL_REQUEST_BYTES
    )
    assert (
        broker_module.MAX_TOTAL_REQUEST_BYTES_PER_GRANT
        <= broker_module.MAX_TOTAL_REQUEST_BYTES - broker_module.MAX_REQUEST_BYTES
    )
    monkeypatch.setattr(broker_module, "MAX_CONCURRENT_BODY_READS", 2)
    monkeypatch.setattr(broker_module, "MAX_CONCURRENT_BODY_READS_PER_GRANT", 1)
    monkeypatch.setattr(broker_module, "MAX_TOTAL_REQUEST_BYTES", 12)
    monkeypatch.setattr(broker_module, "MAX_TOTAL_REQUEST_BYTES_PER_GRANT", 7)
    broker = make_broker()
    first, second, third = uuid4(), uuid4(), uuid4()

    assert broker._acquire_body_slot(first)
    assert not broker._acquire_body_slot(first)
    assert broker._acquire_body_slot(second)
    assert not broker._acquire_body_slot(third)
    broker._release_body_slot(second)
    assert broker._acquire_body_slot(third)
    broker._release_body_slot(first)
    broker._release_body_slot(third)

    assert broker._reserve_body_bytes(first, 6)
    assert not broker._reserve_body_bytes(first, 2)
    assert broker._reserve_body_bytes(second, 4)
    assert broker._reserve_body_bytes(second, 2)
    assert not broker._reserve_body_bytes(third, 1)
    broker._release_body_bytes(first, 6)
    assert broker._reserve_body_bytes(third, 1)
    broker._release_body_bytes(second, 6)
    broker._release_body_bytes(third, 1)
    assert broker.in_flight_body_bytes == 0
    assert broker.active_body_reads == 0


@pytest.mark.asyncio
async def test_container_for_old_broker_generation_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openhands.agent_server.docker_runtime.registry import ConversationContainer

    config = _docker_env_setup(tmp_path, monkeypatch)
    stores = ServerStores.from_config(config)
    registry = DockerConversationRegistry(config, stores)
    conversation_id = uuid4()
    registry.provisioning.create(conversation_id)
    await registry.ensure_subscription_broker()
    old = ConversationContainer(
        host="http://old",
        api_key="old-key",
        container_id="old-container",
        broker_generation=registry.subscription_broker.generation - 1,
    )
    new = ConversationContainer(
        host="http://new",
        api_key="new-key",
        container_id="new-container",
        broker_generation=registry.subscription_broker.generation,
    )
    stopped: list[str] = []
    monkeypatch.setattr(
        ConversationContainer, "stop", lambda self: stopped.append(self.container_id)
    )
    registry._containers[conversation_id] = old
    monkeypatch.setattr(registry, "_build_container", lambda _cid: new)
    try:
        result = await registry.get_or_create(conversation_id)
        assert result is new
        assert stopped == ["old-container"]
    finally:
        await asyncio.to_thread(registry.subscription_broker.stop)


@pytest.mark.asyncio
async def test_cancelled_start_still_adopts_container_and_owns_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openhands.agent_server.docker_runtime.registry import ConversationContainer

    config = _docker_env_setup(tmp_path, monkeypatch)
    stores = ServerStores.from_config(config)
    registry = DockerConversationRegistry(config, stores)
    conversation_id = uuid4()
    registry.provisioning.create(conversation_id)
    entered = threading.Event()
    release = threading.Event()

    def build(_cid: UUID) -> ConversationContainer:
        entered.set()
        assert release.wait(5)
        return ConversationContainer("http://built", "built-key", "built-container")

    monkeypatch.setattr(registry, "_build_container", build)
    task = asyncio.create_task(registry.get_or_create(conversation_id))
    assert await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    for _ in range(200):
        if (
            registry.get(conversation_id) is not None
            and conversation_id not in registry._starts
        ):
            break
        await asyncio.sleep(0.01)
    assert registry.get(conversation_id) is not None
    assert conversation_id not in registry._starts


def test_build_revokes_grant_when_docker_run_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _docker_env_setup(tmp_path, monkeypatch)
    stores = ServerStores.from_config(config)
    monkeypatch.setattr("os.getuid", lambda: 1000, raising=False)
    monkeypatch.setattr("os.getgid", lambda: 1000, raising=False)
    registry = DockerConversationRegistry(config, stores)
    registry.subscription_broker.ensure_started()
    conversation_id = uuid4()
    identity = registry.provisioning.create(conversation_id).model_copy(
        update={"subscription_enabled": True, "subscription_models": [MODEL]}
    )
    registry.provisioning.save(identity)

    def fail_run(*_args: Any, **_kwargs: Any):
        raise OSError("docker unavailable")

    monkeypatch.setattr(
        "openhands.agent_server.docker_runtime.registry.subprocess.run", fail_run
    )
    try:
        with pytest.raises(OSError, match="docker unavailable"):
            registry._build_container(conversation_id)
        assert registry.subscription_broker._digests.get(conversation_id) is None
    finally:
        registry.subscription_broker.stop()


@pytest.mark.asyncio
async def test_per_grant_budget_blocks_same_conversation_but_not_other_and_releases(
    make_broker,
    upstream: FakeUpstream,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(broker_module, "MAX_REQUEST_BYTES", 100)
    monkeypatch.setattr(broker_module, "MAX_TOTAL_REQUEST_BYTES_PER_GRANT", 100)
    monkeypatch.setattr(broker_module, "MAX_TOTAL_REQUEST_BYTES", 200)
    monkeypatch.setattr(broker_module, "MAX_CONCURRENT_BODY_READS", 8)
    monkeypatch.setattr(broker_module, "MAX_CONCURRENT_BODY_READS_PER_GRANT", 4)
    monkeypatch.setattr(broker_module, "BODY_READ_TIMEOUT_SECONDS", 0.3)
    broker = make_broker()
    conversation_a, conversation_b = uuid4(), uuid4()
    url_a, token_a = _target(broker, conversation_a)
    url_b, token_b = _target(broker, conversation_b)
    port = broker.port
    assert port is not None

    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(
        (
            f"POST /conversations/{conversation_a.hex}/responses HTTP/1.1\r\n"
            "Host: 127.0.0.1\r\n"
            f"Authorization: Bearer {token_a}\r\n"
            "Content-Type: application/json\r\n"
            "Transfer-Encoding: chunked\r\n\r\n"
            "64\r\n" + "x" * 100 + "\r\n"
        ).encode()
    )
    await writer.drain()
    for _ in range(100):
        if broker.in_flight_body_bytes_for(conversation_a) == 100:
            break
        await asyncio.sleep(0.01)
    assert broker.in_flight_body_bytes_for(conversation_a) == 100

    assert _post(url_a, token_a).status_code == 413
    max_body = json.dumps({"model": MODEL, "input": "", "stream": True}).encode()
    filler = 100 - len(max_body)
    assert filler > 0
    max_body = json.dumps(
        {"model": MODEL, "input": "x" * filler, "stream": True}
    ).encode()
    assert len(max_body) == 100
    assert _post(url_b, token_b, content=max_body).status_code == 200
    for _ in range(100):
        if broker.in_flight_body_bytes == 0 and broker.active_body_reads == 0:
            break
        await asyncio.sleep(0.01)
    assert broker.in_flight_body_bytes == 0
    assert broker.in_flight_body_bytes_for(conversation_a) == 0
    assert broker.active_body_reads == 0
    writer.close()
    await writer.wait_closed()

    assert _post(url_a, token_a).status_code == 200
    assert broker.in_flight_body_bytes == 0
    assert broker.in_flight_body_bytes_for(conversation_a) == 0


@pytest.mark.asyncio
async def test_stale_replacement_serializes_shared_lifecycle_and_builds_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openhands.agent_server.docker_runtime.registry import ConversationContainer

    config = _docker_env_setup(tmp_path, monkeypatch)
    stores = ServerStores.from_config(config)
    registry = DockerConversationRegistry(config, stores)
    conversation_id = uuid4()
    registry.provisioning.create(conversation_id)
    await registry.ensure_subscription_broker()
    old = ConversationContainer(
        host="http://old",
        api_key="old-key",
        container_id="old-container",
        broker_generation=registry.subscription_broker.generation - 1,
    )
    new = ConversationContainer(
        host="http://new",
        api_key="new-key",
        container_id="new-container",
        broker_generation=registry.subscription_broker.generation,
    )
    stop_entered = threading.Event()
    stop_release = threading.Event()
    stopped: list[str] = []
    builds: list[str] = []

    def stop(self) -> None:
        if self.container_id == "old-container":
            stop_entered.set()
            assert stop_release.wait(5)
        stopped.append(self.container_id)

    def build(_cid: UUID) -> ConversationContainer:
        builds.append("built")
        return new

    monkeypatch.setattr(ConversationContainer, "stop", stop)
    registry._containers[conversation_id] = old
    monkeypatch.setattr(registry, "_build_container", build)
    try:
        first = asyncio.create_task(registry.get_or_create(conversation_id))
        assert await asyncio.to_thread(stop_entered.wait, 5)
        second = asyncio.create_task(registry.get_or_create(conversation_id))
        await asyncio.sleep(0.05)
        assert builds == []
        stop_release.set()
        results = await asyncio.gather(first, second)
        assert results == [new, new]
        assert builds == ["built"]
        assert stopped == ["old-container"]
    finally:
        await asyncio.to_thread(registry.subscription_broker.stop)


@pytest.mark.asyncio
async def test_parallel_stop_during_build_does_not_hand_container_to_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openhands.agent_server.docker_runtime.registry import ConversationContainer

    config = _docker_env_setup(tmp_path, monkeypatch)
    stores = ServerStores.from_config(config)
    registry = DockerConversationRegistry(config, stores)
    conversation_id = uuid4()
    registry.provisioning.create(conversation_id)
    entered = threading.Event()
    release = threading.Event()
    stopped: list[str] = []

    def build(_cid: UUID) -> ConversationContainer:
        entered.set()
        assert release.wait(5)
        return ConversationContainer("http://built", "key", "built-container")

    monkeypatch.setattr(
        ConversationContainer, "stop", lambda self: stopped.append(self.container_id)
    )
    monkeypatch.setattr(registry, "_build_container", build)
    get_task = asyncio.create_task(registry.get_or_create(conversation_id))
    assert await asyncio.to_thread(entered.wait, 5)
    stop_task = asyncio.create_task(registry.stop(conversation_id))
    await asyncio.sleep(0.05)
    release.set()
    with pytest.raises(RuntimeError, match="start was cancelled"):
        await get_task
    await stop_task
    assert registry.get(conversation_id) is None
    assert stopped == ["built-container"]


@pytest.mark.asyncio
async def test_parallel_stop_failure_restores_container_in_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openhands.agent_server.docker_runtime.registry import ConversationContainer

    config = _docker_env_setup(tmp_path, monkeypatch)
    stores = ServerStores.from_config(config)
    registry = DockerConversationRegistry(config, stores)
    conversation_id = uuid4()
    registry.provisioning.create(conversation_id)
    entered = threading.Event()
    release = threading.Event()
    built = ConversationContainer("http://built", "key", "built-container")

    def build(_cid: UUID) -> ConversationContainer:
        entered.set()
        assert release.wait(5)
        return built

    def failed_stop(self) -> None:
        raise RuntimeError("docker stop failed")

    monkeypatch.setattr(ConversationContainer, "stop", failed_stop)
    monkeypatch.setattr(registry, "_build_container", build)
    get_task = asyncio.create_task(registry.get_or_create(conversation_id))
    assert await asyncio.to_thread(entered.wait, 5)
    stop_task = asyncio.create_task(registry.stop(conversation_id))
    await asyncio.sleep(0.05)
    waiter_task = asyncio.create_task(registry.stop(conversation_id))
    await asyncio.sleep(0.05)
    release.set()
    with pytest.raises(RuntimeError, match="docker stop failed"):
        await stop_task
    with pytest.raises(RuntimeError, match="docker stop failed"):
        await waiter_task
    await asyncio.gather(get_task, return_exceptions=True)
    assert registry.get(conversation_id) is built
    assert conversation_id not in registry._starts


@pytest.mark.asyncio
async def test_unaccepted_subscription_container_is_replaced_when_retry_changes_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openhands.agent_server.docker_runtime.registry import ConversationContainer

    config = _docker_env_setup(tmp_path, monkeypatch)
    stores = ServerStores.from_config(config)
    registry = DockerConversationRegistry(config, stores)
    registry.subscription_broker.ensure_started()
    conversation_id = uuid4()
    identity = registry.provisioning.create(conversation_id).model_copy(
        update={"subscription_enabled": True, "subscription_models": [MODEL]}
    )
    registry.provisioning.save(identity)
    old = ConversationContainer("http://old", "old-key", "old-container")
    old_env = registry.subscription_broker.container_env(
        conversation_id, models=frozenset({MODEL})
    )
    old_token = old_env[SUBSCRIPTION_BROKER_TOKEN_ENV]
    registry._containers[conversation_id] = old
    stopped: list[str] = []
    monkeypatch.setattr(
        ConversationContainer, "stop", lambda self: stopped.append(self.container_id)
    )

    async def stop_before_build(_cid: UUID) -> ConversationContainer:
        raise RuntimeError("stop-here")

    monkeypatch.setattr(registry, "get_or_create", stop_before_build)
    body = {
        "conversation_id": str(conversation_id),
        "conversation_runtime": "docker",
        "workspace": {"kind": "LocalWorkspace", "working_dir": "/workspace"},
        "agent_settings": OpenHandsAgentSettings(
            llm=LLM(model="gpt-4o", api_key="api-key")
        ).model_dump(mode="json", context={"expose_secrets": True}),
    }
    try:
        with pytest.raises(Exception) as exc_info:
            await start_docker_conversation(body, registry)
        assert exc_info.value.__class__.__name__ == "UpstreamFailed"
        assert stopped == ["old-container"]
        stored = registry.provisioning.load(conversation_id)
        assert stored.subscription_enabled is False
        assert stored.subscription_models == []
        assert (
            registry.subscription_broker.authorize(old_token, conversation_id) is None
        )
        assert (
            not registry.conversation_dir(conversation_id)
            .joinpath("meta.json")
            .exists()
        )
    finally:
        registry.subscription_broker.stop()


@pytest.mark.asyncio
async def test_scope_replacement_aborts_when_stop_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openhands.agent_server.docker_runtime.registry import ConversationContainer

    config = _docker_env_setup(tmp_path, monkeypatch)
    stores = ServerStores.from_config(config)
    registry = DockerConversationRegistry(config, stores)
    registry.subscription_broker.ensure_started()
    conversation_id = uuid4()
    identity = registry.provisioning.create(conversation_id).model_copy(
        update={"subscription_enabled": True, "subscription_models": [MODEL]}
    )
    registry.provisioning.save(identity)
    old = ConversationContainer("http://old", "old-key", "old-container")
    registry._containers[conversation_id] = old

    def failed_stop(self) -> None:
        raise RuntimeError("docker stop failed")

    monkeypatch.setattr(ConversationContainer, "stop", failed_stop)
    body = {
        "conversation_id": str(conversation_id),
        "conversation_runtime": "docker",
        "workspace": {"kind": "LocalWorkspace", "working_dir": "/workspace"},
        "agent_settings": OpenHandsAgentSettings(
            llm=LLM(model="gpt-4o", api_key="api-key")
        ).model_dump(mode="json", context={"expose_secrets": True}),
    }
    try:
        with pytest.raises(RuntimeError, match="docker stop failed"):
            await start_docker_conversation(body, registry)
        stored = registry.provisioning.load(conversation_id)
        assert stored.subscription_enabled is True
        assert stored.subscription_models == [MODEL]
        assert registry.get(conversation_id) is old
    finally:
        registry.subscription_broker.stop()


@pytest.mark.asyncio
async def test_parallel_posts_same_uuid_serialize_prepare_and_accept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openhands.agent_server.docker_runtime import routers as docker_routers
    from openhands.agent_server.docker_runtime.registry import ConversationContainer

    config = _docker_env_setup(tmp_path, monkeypatch)
    stores = ServerStores.from_config(config)
    CredentialStore(credentials_dir=stores.profile_dir / "auth").save(
        OAuthCredentials(
            vendor="openai",
            access_token=HOST_ACCESS_TOKEN,
            refresh_token=HOST_REFRESH_TOKEN,
            expires_at=int(time.time() * 1000) + 3_600_000,
        )
    )
    registry = DockerConversationRegistry(config, stores)
    conversation_id = uuid4()
    builds: list[str] = []
    stopped: list[str] = []
    post_calls = 0
    entered = threading.Event()
    release = threading.Event()

    def build(_cid: UUID) -> ConversationContainer:
        builds.append("built")
        return ConversationContainer(
            f"http://container-{len(builds)}", "inner-key", f"container-{len(builds)}"
        )

    monkeypatch.setattr(registry, "_build_container", build)
    monkeypatch.setattr(
        ConversationContainer, "stop", lambda self: stopped.append(self.container_id)
    )
    monkeypatch.setattr(ConversationContainer, "is_running", lambda self: True)

    class FakeResponse:
        status_code = 200
        content = b"{}"
        is_error = False

        def json(self):
            return {}

    class FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args: Any) -> bool:
            return False

        async def post(self, *args: Any, **kwargs: Any):
            nonlocal post_calls
            post_calls += 1
            if post_calls == 1:
                entered.set()
                await asyncio.to_thread(release.wait, 5)
                conv_dir = registry.conversation_dir(conversation_id)
                conv_dir.mkdir(parents=True, exist_ok=True)
                (conv_dir / "meta.json").write_text("{}")
            return FakeResponse()

    monkeypatch.setattr(docker_routers.httpx, "AsyncClient", FakeClient)
    first_body = {
        "conversation_id": str(conversation_id),
        "conversation_runtime": "docker",
        "workspace": {"kind": "LocalWorkspace", "working_dir": "/workspace"},
        "agent_settings": OpenHandsAgentSettings(
            llm=LLM(model="openai/gpt-5.5", auth_type="subscription")
        ).model_dump(mode="json", context={"expose_secrets": True}),
    }
    second_body = {
        "conversation_id": str(conversation_id),
        "conversation_runtime": "docker",
        "workspace": {"kind": "LocalWorkspace", "working_dir": "/workspace"},
        "agent_settings": OpenHandsAgentSettings(
            llm=LLM(model="gpt-4o", api_key="api-key")
        ).model_dump(mode="json", context={"expose_secrets": True}),
    }
    try:
        first = asyncio.create_task(start_docker_conversation(first_body, registry))
        assert await asyncio.to_thread(entered.wait, 5)
        second = asyncio.create_task(start_docker_conversation(second_body, registry))
        await asyncio.sleep(0.05)
        assert not second.done()
        release.set()
        results = await asyncio.gather(first, second)
        assert [result[0] for result in results] == [200, 200]
        assert builds == ["built"]
        assert stopped == []
        stored = registry.provisioning.load(conversation_id)
        assert stored.subscription_enabled is True
        assert stored.subscription_models == ["gpt-5.5"]
    finally:
        registry.subscription_broker.stop()


@pytest.mark.asyncio
async def test_cancelled_stop_owner_does_not_report_success_early(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openhands.agent_server.docker_runtime.registry import ConversationContainer

    config = _docker_env_setup(tmp_path, monkeypatch)
    stores = ServerStores.from_config(config)
    registry = DockerConversationRegistry(config, stores)
    conversation_id = uuid4()
    registry.provisioning.create(conversation_id)
    entered = threading.Event()
    release = threading.Event()
    built = ConversationContainer("http://built", "key", "built-container")
    stopped: list[str] = []

    def build(_cid: UUID) -> ConversationContainer:
        entered.set()
        assert release.wait(5)
        return built

    monkeypatch.setattr(
        ConversationContainer, "stop", lambda self: stopped.append(self.container_id)
    )
    monkeypatch.setattr(registry, "_build_container", build)
    get_task = asyncio.create_task(registry.get_or_create(conversation_id))
    assert await asyncio.to_thread(entered.wait, 5)
    owner = asyncio.create_task(registry.stop(conversation_id))
    await asyncio.sleep(0.05)
    waiter = asyncio.create_task(registry.stop(conversation_id))
    await asyncio.sleep(0.05)
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner
    assert not waiter.done()
    release.set()
    await waiter
    assert stopped == ["built-container"]
    assert registry.get(conversation_id) is None
    await asyncio.gather(get_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_reprovision_waits_for_per_uuid_start_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openhands.agent_server.docker_runtime import routers as docker_routers
    from openhands.agent_server.docker_runtime.registry import ConversationContainer

    config = _docker_env_setup(tmp_path, monkeypatch)
    stores = ServerStores.from_config(config)
    registry = DockerConversationRegistry(config, stores)
    conversation_id = uuid4()
    registry.provisioning.create(conversation_id)
    entered = asyncio.Event()
    expected = ConversationContainer("http://container", "key", "container-id")

    async def fake_get_or_create(_cid: UUID) -> ConversationContainer:
        entered.set()
        return expected

    monkeypatch.setattr(registry, "get_or_create", fake_get_or_create)
    gate = await registry.acquire_conversation_start(conversation_id)
    task = asyncio.create_task(
        docker_routers.reprovision_runtime(conversation_id, registry)
    )
    await asyncio.sleep(0.05)
    assert not task.done()
    assert not entered.is_set()
    registry.release_conversation_start(conversation_id, gate)
    info = await task
    assert entered.is_set()
    assert info.runtime_status.value == "available"


@pytest.mark.asyncio
async def test_shared_container_waits_for_per_uuid_start_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openhands.agent_server.docker_runtime import routers as docker_routers
    from openhands.agent_server.docker_runtime.registry import ConversationContainer

    config = _docker_env_setup(tmp_path, monkeypatch)
    stores = ServerStores.from_config(config)
    registry = DockerConversationRegistry(config, stores)
    conversation_id = uuid4()
    registry.provisioning.create(conversation_id)
    entered = asyncio.Event()
    expected = ConversationContainer("http://container", "key", "container-id")

    async def fake_get_or_create(_cid: UUID) -> ConversationContainer:
        entered.set()
        return expected

    monkeypatch.setattr(registry, "get_or_create", fake_get_or_create)
    gate = await registry.acquire_conversation_start(conversation_id)
    task = asyncio.create_task(docker_routers._container(registry, conversation_id))
    await asyncio.sleep(0.05)
    assert not task.done()
    assert not entered.is_set()
    registry.release_conversation_start(conversation_id, gate)
    assert await task is expected
    assert entered.is_set()


@pytest.mark.asyncio
async def test_shutdown_waits_for_background_stop_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openhands.agent_server.docker_runtime.registry import ConversationContainer

    config = _docker_env_setup(tmp_path, monkeypatch)
    stores = ServerStores.from_config(config)
    registry = DockerConversationRegistry(config, stores)
    conversation_id = uuid4()
    registry.provisioning.create(conversation_id)
    entered = threading.Event()
    release = threading.Event()
    built = ConversationContainer("http://built", "key", "built-container")
    stopped: list[str] = []

    def build(_cid: UUID) -> ConversationContainer:
        entered.set()
        assert release.wait(5)
        return built

    monkeypatch.setattr(
        ConversationContainer, "stop", lambda self: stopped.append(self.container_id)
    )
    monkeypatch.setattr(registry, "_build_container", build)
    get_task = asyncio.create_task(registry.get_or_create(conversation_id))
    assert await asyncio.to_thread(entered.wait, 5)
    owner = asyncio.create_task(registry.stop(conversation_id))
    await asyncio.sleep(0.05)
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner
    shutdown_task = asyncio.create_task(registry.shutdown())
    await asyncio.sleep(0.05)
    assert not shutdown_task.done()
    release.set()
    await shutdown_task
    assert stopped == ["built-container"]
    assert not registry.subscription_broker.running
    await asyncio.gather(get_task, return_exceptions=True)
