"""Conversation routes for the Docker runtime."""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, Query, Request, WebSocket
from starlette.responses import JSONResponse, Response, StreamingResponse

from openhands.agent_server.config import Config
from openhands.agent_server.conversation_registry import ConversationRegistry
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import (
    get_config,
    get_conversation_registry,
    get_conversation_service,
)
from openhands.agent_server.docker_runtime.mediation import materialize_secrets
from openhands.agent_server.docker_runtime.proxy import (
    bridge_websocket,
    proxy_http,
    strip_auth_query,
)
from openhands.agent_server.docker_runtime.registry import (
    ConversationContainer,
    DockerConversationRegistry,
    RuntimeExpiredError,
)
from openhands.agent_server.event_router import require_feature_enabled
from openhands.agent_server.launch import (
    forward_to_runtime,
    launch_error,
    launch_source,
    request_secrets,
    server_launch_stores,
)
from openhands.agent_server.models import (
    ConversationInfo,
    ConversationRuntimeInfo,
    ConversationRuntimeStatus,
    StartConversationRequest,
    UpdateSecretsRequest,
)
from openhands.agent_server.persistence import PersistedSettings, run_store
from openhands.agent_server.utils import safe_rmtree
from openhands.sdk.conversation.request import ConversationContainerOptions
from openhands.sdk.errors import (
    Conflict,
    DomainError,
    Gone,
    Invalid,
    NotFound,
    NotSupported,
    Unavailable,
    Unprocessable,
    UpstreamFailed,
)
from openhands.sdk.git.exceptions import GitCommandError, GitRepositoryError
from openhands.sdk.git.utils import run_git_command, validate_git_repository
from openhands.sdk.launch import (
    AgentLaunchError,
    LaunchStoreError,
    ResolvedLaunch,
    SubscriptionLoginRequired,
)
from openhands.sdk.llm.auth.openai import SubscriptionLoginRequiredError
from openhands.sdk.llm.llm import LLM
from openhands.sdk.llm.router import RouterLLM
from openhands.sdk.logger import get_logger
from openhands.sdk.profiles.agent_profile import LaunchedAgentProfile
from openhands.sdk.profiles.resolver import ProfileNotFound
from openhands.sdk.settings.model import OpenHandsAgentSettings
from openhands.sdk.utils.cipher import Cipher
from openhands.sdk.utils.pydantic_secrets import cipher_context, client_context
from openhands.sdk.workspace import LocalWorkspace


logger = get_logger(__name__)


def get_registry(registry: ConversationRegistry) -> DockerConversationRegistry:
    if not isinstance(registry, DockerConversationRegistry):
        raise Unavailable("Docker conversation runtime is unavailable")
    return registry


def _is_conversation_archived(
    registry: DockerConversationRegistry, conversation_id: UUID
) -> bool:
    try:
        metadata_path = registry.conversation_dir(conversation_id) / "meta.json"
    except ValueError:
        # Symlinked runtime mount: not archived, and the caller reports the
        # guard violation itself.
        return False
    if not metadata_path.is_file():
        return False
    return json.loads(metadata_path.read_text()).get("archived_at") is not None


async def _container(
    registry: DockerConversationRegistry, conversation_id: UUID
) -> ConversationContainer:
    gate = await registry.acquire_conversation_start(conversation_id)
    try:
        if not registry.provisioning.manifest_path(conversation_id).is_file():
            raise NotFound("Conversation not found")
        if _is_conversation_archived(registry, conversation_id):
            raise Conflict(
                "Conversation is archived; unarchive it before using its runtime"
            )
        try:
            return await registry.get_or_create(conversation_id)
        except RuntimeExpiredError as exc:
            raise Gone(
                "Conversation runtime expired; unarchiving cannot restore its "
                "workspace; history is read-only",
            ) from exc
        except Exception as exc:
            logger.exception(
                "Could not start conversation container %s", conversation_id
            )
            raise UpstreamFailed("Could not start conversation container") from exc
    finally:
        registry.release_conversation_start(conversation_id, gate)


def _upstream_path(request: Request, path: str) -> str:
    query = strip_auth_query("?" + request.url.query).lstrip("?")
    return f"{path}?{query}" if query else path


async def _proxy_with_session(
    registry: DockerConversationRegistry,
    conversation_id: UUID,
    container: ConversationContainer,
    request: Request,
    *,
    upstream_path: str,
    body: bytes | None = None,
) -> StreamingResponse:
    """Proxy one request while holding an outer session attachment.

    The attachment is released when the streamed response finishes (or the
    client disconnects), so a long-lived proxied stream keeps the container
    from being evicted while a client is still reading from it.
    """
    registry.attach_session(conversation_id)
    release = registry.acquire_lease(conversation_id)

    detached = False

    async def detach() -> None:
        nonlocal detached
        if not detached:
            detached = True
            release()
            registry.detach_session(conversation_id)

    try:
        return await proxy_http(
            request,
            container,
            upstream_path=upstream_path,
            body=body,
            on_close=detach,
        )
    except BaseException:
        await detach()
        raise


docker_conversation_router = APIRouter(
    prefix="/conversations", tags=["Docker Conversations"]
)


def _worktree_git_paths(workspace_path: Path) -> dict[str, Path]:
    """The repository and git common dir a worktree start records, if any."""
    try:
        validate_git_repository(workspace_path)
        repo_root = Path(
            run_git_command(
                ["git", "--no-pager", "rev-parse", "--show-toplevel"],
                workspace_path,
            )
        ).resolve()
        git_common_dir = Path(
            run_git_command(
                ["git", "--no-pager", "rev-parse", "--git-common-dir"],
                workspace_path,
            )
        )
    except (GitCommandError, GitRepositoryError):
        return {}
    if not git_common_dir.is_absolute():
        git_common_dir = workspace_path / git_common_dir
    return {
        "worktree_repository_path": repo_root,
        "worktree_git_common_dir_path": git_common_dir.resolve(),
    }


@docker_conversation_router.post("")
async def start_conversation(
    request: Request,
    include_skills: Annotated[bool, Query()] = False,
    conversation_registry: ConversationRegistry = Depends(get_conversation_registry),
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> JSONResponse:
    try:
        body = json.loads(await request.body())
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise Invalid("Invalid JSON body") from exc
    if not isinstance(body, dict):
        raise Unprocessable("Expected a JSON object")
    status_code, content, conversation_id = await start_docker_conversation(
        body,
        get_registry(conversation_registry),
        include_skills=include_skills,
    )
    if status_code < 400:
        await conversation_service.refresh_persisted_conversation(conversation_id)
    return JSONResponse(content=content, status_code=status_code)


async def start_docker_conversation(
    body: dict[str, Any],
    registry: DockerConversationRegistry,
    *,
    include_skills: bool = False,
) -> tuple[int, Any, UUID]:
    """Start a Docker conversation with per-conversation serialized prepare/accept."""
    body = body.copy()
    try:
        conversation_id = (
            UUID(body["conversation_id"]) if body.get("conversation_id") else uuid4()
        )
    except (TypeError, ValueError) as exc:
        raise Invalid("Invalid conversation_id") from exc
    body["conversation_id"] = str(conversation_id)
    gate = await registry.acquire_conversation_start(conversation_id)
    try:
        return await _start_docker_conversation_serialized(
            body, registry, include_skills=include_skills
        )
    finally:
        registry.release_conversation_start(conversation_id, gate)


async def _start_docker_conversation_serialized(
    body: dict[str, Any],
    registry: DockerConversationRegistry,
    *,
    include_skills: bool = False,
) -> tuple[int, Any, UUID]:
    """Start a Docker conversation through the same path as the REST route."""
    body = body.copy()
    if body.pop("conversation_runtime", None) not in (None, "docker"):
        raise Unprocessable("This server only runs docker conversations")

    workspace = body.get("workspace")
    if workspace is not None and (
        not isinstance(workspace, dict)
        or workspace.get("kind", "LocalWorkspace") != "LocalWorkspace"
    ):
        raise Unprocessable("Docker conversations require a local workspace")
    working_dir = (workspace or {}).get("working_dir", "/workspace")
    host_workspace = None if working_dir == "/workspace" else Path(working_dir)

    try:
        conversation_id = (
            UUID(body["conversation_id"]) if body.get("conversation_id") else uuid4()
        )
    except (TypeError, ValueError) as exc:
        raise Invalid("Invalid conversation_id") from exc
    body["conversation_id"] = str(conversation_id)
    body["workspace"] = {"kind": "LocalWorkspace", "working_dir": "/workspace"}

    try:
        existing = (
            registry.conversation_dir(conversation_id).joinpath("meta.json").is_file()
        )
    except ValueError as exc:
        raise Unprocessable(str(exc)) from exc
    if _is_conversation_archived(registry, conversation_id):
        raise Conflict(
            "Conversation is archived; unarchive it before using its runtime"
        )
    release = None
    try:
        (
            payload,
            launched,
            options,
            worktree,
            subscription_models,
        ) = await _prepare_forward(body, registry, existing=existing)
        if not existing and subscription_models:
            await _ensure_subscription_broker(registry)
        identity = await run_store(
            registry.provisioning.create, conversation_id, host_workspace
        )
        if existing and identity.subscription_enabled:
            await _ensure_subscription_broker(registry)
        scope_changed = not existing and (
            identity.subscription_enabled != bool(subscription_models)
            or tuple(identity.subscription_models) != subscription_models
        )
        if scope_changed and (
            registry.get(conversation_id) is not None
            or registry.is_starting(conversation_id)
        ):
            await registry.stop(conversation_id)
        updates: dict[str, Any] = {}
        if scope_changed:
            updates["subscription_enabled"] = bool(subscription_models)
            updates["subscription_models"] = list(subscription_models)
        if worktree:
            updates.update(
                await asyncio.to_thread(_worktree_git_paths, identity.workspace_path)
            )
        if launched is not None and identity.launched_agent_profile is None:
            updates["launched_agent_profile"] = launched
        # Fixed once the container accepted the conversation; until then a
        # retried start may change them.
        if not existing and identity.container != options:
            updates["container"] = options
        if updates:
            identity = identity.model_copy(update=updates)
            await run_store(registry.provisioning.save, identity)
        container = await registry.get_or_create(conversation_id)
        release = registry.acquire_lease(conversation_id)
        forwarded = await asyncio.to_thread(payload, identity.cipher)
        if worktree and identity.worktree_repository_path is not None:
            forwarded["workspace"] = LocalWorkspace(
                working_dir=identity.workspace_path
            ).model_dump(mode="json")
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post(
                f"{container.host}/api/conversations",
                params={"include_skills": include_skills},
                headers={"X-Session-API-Key": container.api_key},
                json=forwarded,
            )
    except (ProfileNotFound, AgentLaunchError, LaunchStoreError) as exc:
        raise launch_error(exc) from exc
    except ValueError as exc:
        raise Unprocessable(str(exc)) from exc
    except httpx.HTTPError as exc:
        if not existing:
            await registry.stop(conversation_id)
        raise UpstreamFailed(
            "Conversation container did not accept the request"
        ) from exc
    except Exception as exc:
        if not existing:
            await registry.stop(conversation_id)
        logger.exception("Could not create conversation container")
        raise UpstreamFailed("Could not create conversation container") from exc
    finally:
        if release is not None:
            release()

    content = response.json() if response.content else None
    if response.is_error:
        if not existing:
            await registry.stop(conversation_id)
        content = {"detail": "Conversation runtime rejected the request"}
    return response.status_code, content, conversation_id


def _subscription_models_llm(llm: LLM) -> tuple[str, ...]:
    if llm.auth_type == "subscription":
        model = llm.model.strip().removeprefix("openai/")
        return (model,) if model else ()
    if isinstance(llm, RouterLLM):
        models: list[str] = []
        for route in llm.llms_for_routing.values():
            models.extend(_subscription_models_llm(route))
        return tuple(dict.fromkeys(models))
    return ()


def _subscription_models_source(source: Any) -> tuple[str, ...]:
    if source is None:
        return ()
    if isinstance(source, ResolvedLaunch):
        settings = source.settings
        if isinstance(settings, OpenHandsAgentSettings):
            return _subscription_models_llm(settings.llm)
        return ()
    return _subscription_models_llm(source.llm)


async def _ensure_subscription_broker(registry: DockerConversationRegistry) -> None:
    try:
        await registry.ensure_subscription_broker()
    except Exception as exc:
        raise AgentLaunchError(
            f"OpenAI subscription access is unavailable: {exc}"
        ) from exc
    try:
        await asyncio.to_thread(registry.subscription_broker.check_host_login)
    except SubscriptionLoginRequiredError as exc:
        raise SubscriptionLoginRequired(
            "OpenAI subscription login is required on this host"
        ) from exc
    except Exception as exc:
        raise AgentLaunchError(
            f"OpenAI subscription credential unavailable: {exc}"
        ) from exc


async def _prepare_forward(
    body: dict[str, Any], registry: DockerConversationRegistry, *, existing: bool
) -> tuple[
    Callable[[Cipher], dict[str, Any]],
    LaunchedAgentProfile | None,
    ConversationContainerOptions | None,
    bool,
    tuple[str, ...],
]:
    """Resolve the start request with this host's stores; the container finalizes.

    The profile of a conversation that already exists is not resolved again:
    its container returns the conversation as it is.
    """
    config = registry.config
    start = StartConversationRequest.model_validate(
        body,
        context=(
            cipher_context(config.cipher) if body.get("secrets_encrypted") else None
        ),
    )
    try:
        settings = await run_store(registry.stores.settings.load)
    except (OSError, PermissionError):
        settings = None
    settings = settings or PersistedSettings()
    context = settings.agent_settings.agent_context
    load_memory = context is not None and context.load_memory
    secrets = await asyncio.to_thread(request_secrets, start, config.cipher)
    source = (
        None
        if existing and start.agent_profile_id is not None
        else await asyncio.to_thread(
            launch_source,
            start,
            lambda: server_launch_stores(
                settings,
                registry.stores,
                config.cipher,
                config.registered_marketplaces,
            ),
            config.cipher,
        )
    )

    def payload(cipher: Cipher) -> dict[str, Any]:
        return forward_to_runtime(
            start, source, secrets, cipher, load_memory=load_memory
        )

    launched = source.profile if isinstance(source, ResolvedLaunch) else None
    return (
        payload,
        launched,
        start.container,
        start.worktree,
        _subscription_models_source(source),
    )


@docker_conversation_router.get(
    "/{conversation_id}/runtime", response_model=ConversationRuntimeInfo
)
async def runtime_info(
    conversation_id: UUID,
    conversation_registry: ConversationRegistry = Depends(get_conversation_registry),
) -> ConversationRuntimeInfo:
    registry = get_registry(conversation_registry)
    if not registry.conversation_dir(conversation_id).joinpath("meta.json").is_file():
        raise NotFound("Conversation not found")
    return registry.runtime_info(conversation_id)


@docker_conversation_router.post("/{conversation_id}/runtime/credentials")
async def runtime_credentials(
    conversation_id: UUID,
    conversation_registry: ConversationRegistry = Depends(get_conversation_registry),
) -> JSONResponse:
    """Return the key for an authenticated client attached to this runtime."""
    registry = get_registry(conversation_registry)
    if not registry.conversation_dir(conversation_id).joinpath("meta.json").is_file():
        raise NotFound("Conversation not found")
    identity = await run_store(registry.provisioning.load, conversation_id)
    return JSONResponse({"session_api_key": identity.api_key.get_secret_value()})


@docker_conversation_router.delete("/{conversation_id}/runtime", status_code=204)
async def release_runtime(
    conversation_id: UUID,
    conversation_registry: ConversationRegistry = Depends(get_conversation_registry),
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> Response:
    """Stop the container while retaining conversation and workspace state."""
    registry = get_registry(conversation_registry)
    if not registry.conversation_dir(conversation_id).joinpath("meta.json").is_file():
        raise NotFound("Conversation not found")
    try:
        await registry.stop(conversation_id)
        await conversation_service.refresh_persisted_conversation(conversation_id)
    except Exception as exc:
        logger.exception("Could not release conversation runtime %s", conversation_id)
        raise UpstreamFailed("Could not release conversation runtime") from exc
    return Response(status_code=204)


@docker_conversation_router.post(
    "/{conversation_id}/runtime/reprovision", response_model=ConversationRuntimeInfo
)
async def reprovision_runtime(
    conversation_id: UUID,
    conversation_registry: ConversationRegistry = Depends(get_conversation_registry),
) -> ConversationRuntimeInfo:
    registry = get_registry(conversation_registry)
    await _container(registry, conversation_id)
    return ConversationRuntimeInfo(
        runtime_status=ConversationRuntimeStatus.AVAILABLE, can_resume=True
    )


async def _set_archive_state(
    conversation_id: UUID,
    registry: DockerConversationRegistry,
    conversation_service: ConversationService,
    *,
    archived: bool,
) -> ConversationInfo:
    if archived:
        # The inner service may still hold an older copy of meta.json and write it
        # during graceful shutdown. Stop it before persisting the archive marker
        # so that stale runtime state cannot undo the transition, then reload
        # what it wrote so the marker does not overwrite its final metadata.
        await registry.stop(conversation_id)
        await conversation_service.refresh_persisted_conversation(conversation_id)
    conversation = await conversation_service.set_conversation_archived(
        conversation_id, archived=archived
    )
    if conversation is None:
        raise NotFound("Conversation not found")
    return conversation.model_copy(
        update={"runtime_info": registry.runtime_info(conversation_id)}
    )


@docker_conversation_router.post(
    "/{conversation_id}/archive", response_model=ConversationInfo
)
async def archive_conversation(
    conversation_id: UUID,
    conversation_registry: ConversationRegistry = Depends(get_conversation_registry),
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> ConversationInfo:
    registry = get_registry(conversation_registry)
    return await _set_archive_state(
        conversation_id, registry, conversation_service, archived=True
    )


@docker_conversation_router.post(
    "/{conversation_id}/unarchive", response_model=ConversationInfo
)
async def unarchive_conversation(
    conversation_id: UUID,
    conversation_registry: ConversationRegistry = Depends(get_conversation_registry),
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> ConversationInfo:
    registry = get_registry(conversation_registry)
    return await _set_archive_state(
        conversation_id, registry, conversation_service, archived=False
    )


@docker_conversation_router.delete("/{conversation_id}")
async def delete_conversation(
    conversation_id: UUID,
    conversation_registry: ConversationRegistry = Depends(get_conversation_registry),
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> Response:
    registry = get_registry(conversation_registry)
    if not registry.provisioning.manifest_path(conversation_id).is_file():
        raise NotFound("Conversation not found")

    if not await registry.begin_delete(conversation_id):
        raise Conflict("Conversation deletion is already in progress")

    # Stopping the container closes its conversation service. The outer server
    # owns the bind-mounted state and removes it after Docker has unmounted it;
    # asking the inner server to remove the mount root leaves that root in a
    # partially deleted state.
    try:
        await registry.stop(conversation_id)
        try:
            await asyncio.to_thread(registry.cleanup_worktree, conversation_id)
        except (OSError, subprocess.SubprocessError):
            logger.exception(
                "Could not clean up conversation worktree %s", conversation_id
            )
        runtime_dir = await run_store(
            registry.provisioning.runtime_dir, conversation_id
        )
        await asyncio.to_thread(safe_rmtree, runtime_dir)
        await asyncio.to_thread(safe_rmtree, registry.conversation_dir(conversation_id))
        registry.provisioning.manifest_path(conversation_id).unlink(missing_ok=True)
        registry.expired_marker(conversation_id).unlink(missing_ok=True)
        await conversation_service.refresh_persisted_conversation(conversation_id)
    finally:
        await registry.finish_delete(conversation_id)
    return Response(status_code=200)


@docker_conversation_router.api_route(
    "/{conversation_id}",
    methods=["POST", "PUT", "PATCH", "OPTIONS"],
)
async def proxy_conversation_root(
    conversation_id: UUID,
    request: Request,
    conversation_registry: ConversationRegistry = Depends(get_conversation_registry),
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> StreamingResponse:
    return await proxy_conversation(
        conversation_id, "", request, conversation_registry, conversation_service
    )


@docker_conversation_router.api_route(
    "/{conversation_id}/{tail:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
)
async def proxy_conversation(
    conversation_id: UUID,
    tail: str,
    request: Request,
    conversation_registry: ConversationRegistry = Depends(get_conversation_registry),
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> StreamingResponse:
    if tail.split("/", 1)[0] in {
        "credential-bindings",
        "fork",
        "switch_llm",
        "switch_profile",
    }:
        raise NotSupported("This operation is unavailable in Docker runtime mode")
    registry = get_registry(conversation_registry)
    # The runtime's server has no settings of its own to check: the user's
    # switches live here and are followed at once.
    answers = tail == "ask_user/answer" or (
        tail.startswith("user_input/") and tail.endswith("/answer")
    )
    if answers and request.method == "POST":
        await require_feature_enabled(
            registry.stores.settings, "ask_user", "Decision cards are turned off"
        )
    container = await _container(registry, conversation_id)
    upstream_path = _upstream_path(
        request,
        f"/api/conversations/{conversation_id}" + (f"/{tail}" if tail else ""),
    )
    if tail == "secrets" and request.method == "POST":
        try:
            update = UpdateSecretsRequest.model_validate_json(await request.body())
        except ValueError as exc:
            raise Unprocessable("Invalid secrets payload") from exc
        identity = await run_store(registry.provisioning.load, conversation_id)
        profile = identity.launched_agent_profile
        secrets = update.secrets
        if profile is not None:
            secrets = {
                name: source
                for name, source in secrets.items()
                if profile.allows_secret(name)
            }
        materialized = await asyncio.to_thread(materialize_secrets, secrets)
        body = UpdateSecretsRequest(secrets=materialized).model_dump(
            mode="json", context=client_context("plaintext")
        )
        response = await _proxy_with_session(
            registry,
            conversation_id,
            container,
            request,
            upstream_path=upstream_path,
            body=json.dumps(body).encode(),
        )
    else:
        response = await _proxy_with_session(
            registry,
            conversation_id,
            container,
            request,
            upstream_path=upstream_path,
        )
    if request.method not in {"GET", "HEAD", "OPTIONS"} and response.status_code < 400:
        await conversation_service.refresh_persisted_conversation(conversation_id)
    return response


docker_workspace_router = APIRouter(prefix="/conversations", tags=["Docker Workspace"])


@docker_workspace_router.get("/{conversation_id}/workspace/{file_path:path}")
async def proxy_workspace_file(
    conversation_id: UUID,
    file_path: str,
    request: Request,
    conversation_registry: ConversationRegistry = Depends(get_conversation_registry),
) -> StreamingResponse:
    registry = get_registry(conversation_registry)
    container = await _container(registry, conversation_id)
    return await _proxy_with_session(
        registry,
        conversation_id,
        container,
        request,
        upstream_path=_upstream_path(
            request, f"/api/conversations/{conversation_id}/workspace/{file_path}"
        ),
    )


docker_sockets_router = APIRouter(prefix="/sockets", tags=["Docker WebSockets"])
docker_session_sockets_router = APIRouter(prefix="/sockets", tags=["Docker WebSockets"])


async def _proxy_socket(
    websocket: WebSocket,
    conversation_id: UUID,
    session_api_key: str | None,
    socket_name: str,
    config: Config,
    registry: ConversationRegistry,
    conversation_service: ConversationService,
) -> None:
    from openhands.agent_server.sockets import _accept_authenticated_websocket

    if not await _accept_authenticated_websocket(websocket, session_api_key, config):
        return
    if not isinstance(registry, DockerConversationRegistry):
        await websocket.close(code=1011)
        return
    try:
        container = await _container(registry, conversation_id)
    except DomainError as exc:
        await websocket.close(code=1008 if isinstance(exc, NotFound) else 1011)
        return
    release = registry.acquire_lease(conversation_id)
    query = strip_auth_query("?" + websocket.url.query).lstrip("?")
    path = f"/sockets/{socket_name}/{conversation_id}"
    # Hold the attachment for the whole bridge lifetime so the idle-eviction
    # loop cannot stop the container under a live events/session websocket.
    registry.attach_session(conversation_id)
    try:
        await bridge_websocket(
            websocket,
            container,
            upstream_path=f"{path}?{query}" if query else path,
        )
    finally:
        if release is not None:
            release()
        registry.detach_session(conversation_id)
        await conversation_service.refresh_persisted_conversation(conversation_id)


@docker_sockets_router.websocket("/events/{conversation_id}")
async def proxy_events(
    websocket: WebSocket,
    conversation_id: UUID,
    session_api_key: Annotated[str | None, Query(alias="session_api_key")] = None,
    config: Config = Depends(get_config),
    registry: ConversationRegistry = Depends(get_conversation_registry),
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> None:
    await _proxy_socket(
        websocket,
        conversation_id,
        session_api_key,
        "events",
        config,
        registry,
        conversation_service,
    )


@docker_session_sockets_router.websocket("/session/{conversation_id}")
async def proxy_session(
    websocket: WebSocket,
    conversation_id: UUID,
    session_api_key: Annotated[str | None, Query(alias="session_api_key")] = None,
    config: Config = Depends(get_config),
    registry: ConversationRegistry = Depends(get_conversation_registry),
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> None:
    await _proxy_socket(
        websocket,
        conversation_id,
        session_api_key,
        "session",
        config,
        registry,
        conversation_service,
    )
