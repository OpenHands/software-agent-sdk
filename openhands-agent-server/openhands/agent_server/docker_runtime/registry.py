"""Own one hardened agent-server container per conversation."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Final
from urllib.error import URLError
from urllib.request import urlopen
from uuid import UUID, uuid4

from openhands.agent_server.config import V1_SESSION_API_KEY_ENV, Config
from openhands.agent_server.conversation_registry import ConversationRegistry
from openhands.agent_server.docker_runtime.provisioning import RuntimeProvisioningStore
from openhands.agent_server.docker_runtime.storage import DockerRuntimeStorage
from openhands.agent_server.docker_runtime.subscription_broker import (
    DockerSubscriptionBroker,
)
from openhands.agent_server.experimental_features import (
    RUNTIME_EXPERIMENTAL_FEATURES_ENV,
)
from openhands.agent_server.launch import container_browser_enabled
from openhands.agent_server.local_storage import remove_conversation_worktree
from openhands.agent_server.models import (
    ConversationRuntimeError,
    ConversationRuntimeInfo,
    ConversationRuntimeStatus,
)
from openhands.agent_server.persistence import ServerStores
from openhands.agent_server.storage import Reclaimer
from openhands.sdk.conversation.request import ConversationContainerOptions
from openhands.sdk.llm.auth.credentials import CredentialStore
from openhands.sdk.logger import get_logger
from openhands.sdk.utils.cipher import Cipher
from openhands.sdk.utils.command import execute_command, sanitized_env


if TYPE_CHECKING:
    from fastapi import APIRouter

    from openhands.agent_server.conversation_service import ConversationService


logger = get_logger(__name__)

_CONVERSATIONS_DIR: Final[str] = "/var/openhands/conversations"
_PERSISTENCE_DIR: Final[str] = "/var/openhands/.openhands"
_WORKSPACE_DIR: Final[str] = "/workspace"
_OWNER_LABEL: Final[str] = "ai.openhands.runtime-owner"

# Environment variables read by openhands.sdk.observability (Laminar / OTEL
# tracing). Only those actually set on the host are forwarded into the
# conversation container, so an unconfigured host injects nothing.
_OBSERVABILITY_ENV_VARS: Final[tuple[str, ...]] = (
    "LMNR_PROJECT_API_KEY",
    "LMNR_BASE_URL",
    "LMNR_HTTP_PORT",
    "LMNR_GRPC_PORT",
    "LMNR_FORCE_HTTP",
    "LMNR_INSTRUMENTS",
    "LMNR_SPAN_CONTEXT",
    "OTEL_ENDPOINT",
    "OTEL_EXPORTER",
    "OTEL_HEADERS",
    "OTEL_PROTOCOL",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_EXPORTER_OTLP_PROTOCOL",
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
    "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
    "OPENHANDS_OBSERVABILITY_METADATA",
    "OPENHANDS_OBSERVABILITY_TAGS",
    "OPENHANDS_OBSERVABILITY_SPAN_NAME",
    "OPENHANDS_OBSERVABILITY_PARENT_SPAN_CONTEXT",
)


class RuntimeExpiredError(RuntimeError):
    """Retention deleted the runtime; the conversation is read-only."""


@dataclass(slots=True)
class ConversationContainer:
    host: str
    api_key: str
    container_id: str
    broker_generation: int | None = None

    def stop(self) -> None:
        result = execute_command(["docker", "stop", self.container_id])
        if result.returncode != 0 and "No such container" not in result.stderr:
            raise RuntimeError(
                f"Failed to stop conversation container: {result.stderr}"
            )

    def is_running(self) -> bool:
        result = execute_command(
            ["docker", "inspect", "-f", "{{.State.Running}}", self.container_id]
        )
        return result.returncode == 0 and result.stdout.strip() == "true"


@dataclass(slots=True)
class ContainerLease:
    """An active lease holding a container runtime against suspension."""

    conversation_id: UUID
    container: ConversationContainer
    _release_fn: Callable[[], None]
    _released: bool = False

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._release_fn()

    async def __aenter__(self) -> ConversationContainer:
        return self.container

    async def __aexit__(
        self, exc_type: object, exc_val: object, exc_tb: object
    ) -> None:
        self.release()


@dataclass(slots=True)
class _StopState:
    event: asyncio.Event = field(default_factory=asyncio.Event)
    error: Exception | None = None


@dataclass(slots=True)
class _StartGate:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


class DockerConversationRegistry(ConversationRegistry):
    def __init__(self, config: Config, stores: ServerStores) -> None:
        super().__init__(config, stores)
        paths = (
            f"{config.conversations_path.resolve()}\0{stores.workspace_dir.resolve()}"
        )
        self.owner = hashlib.sha256(paths.encode()).hexdigest()[:24]
        self.provisioning = RuntimeProvisioningStore(config)
        self.subscription_broker = DockerSubscriptionBroker(
            credential_store=CredentialStore(stores.profile_dir / "auth"),
            profile_dir=stores.profile_dir / "profiles",
            bind=config.subscription_broker_bind,
            enabled=config.subscription_broker_enabled,
        )
        self._containers: dict[UUID, ConversationContainer] = {}
        self._starts: dict[UUID, asyncio.Task[ConversationContainer]] = {}
        self._deleting: set[UUID] = set()
        self._stopping: dict[UUID, _StopState] = {}
        self._start_gates: dict[UUID, _StartGate] = {}
        self._stop_tasks: set[asyncio.Task[bool]] = set()
        self._leases: dict[UUID, int] = {}
        self._lease_generations: dict[UUID, int] = {}
        self._lock = asyncio.Lock()
        self._service: ConversationService | None = None
        self._last_access: dict[UUID, float] = {}
        self._sessions: dict[UUID, int] = {}
        self._eviction_task: asyncio.Task[None] | None = None
        self.reclaimer = Reclaimer(
            DockerRuntimeStorage(self),
            disk_budget=config.conversation_storage_disk_budget,
            retention_days=config.conversation_storage_retention_days,
        )

    def configure_service(self, service: ConversationService) -> None:
        self._service = service
        service.runtime_cipher_resolver = self.resolve_persisted_cipher

    async def refresh_conversation(self, conversation_id: UUID) -> None:
        """Re-read the conversation from disk after its runtime changed."""
        if self._service is not None:
            await self._service.refresh_persisted_conversation(conversation_id)

    def resolve_persisted_cipher(self, conversation_id: UUID) -> Cipher:
        """Resolve persisted state without weakening per-runtime isolation.

        Conversations created before Docker mode have no provisioning identity and
        were encrypted with the host key. A present but invalid identity still
        raises rather than falling back to that key.
        """
        identity = self.provisioning.load_optional(conversation_id)
        return identity.cipher if identity is not None else self.provisioning.cipher

    def expired_marker(self, conversation_id: UUID) -> Path:
        # Keep the legacy filename so older builds also refuse to revive
        # an expired runtime with an empty workspace.
        return self.provisioning.control_root / f"{conversation_id.hex}.archived.json"

    def is_expired(self, conversation_id: UUID) -> bool:
        return self.expired_marker(conversation_id).exists()

    def runtime_info(self, conversation_id: UUID) -> ConversationRuntimeInfo:
        identity = self.provisioning.load_optional(conversation_id)
        if self.is_expired(conversation_id):
            return ConversationRuntimeInfo(
                runtime_status=ConversationRuntimeStatus.MISSING,
                can_resume=False,
                runtime_error=ConversationRuntimeError(
                    code="runtime_expired",
                    message=(
                        "Runtime retention expired; this runtime cannot be resumed. "
                        "Unarchiving does not restore deleted workspace files; "
                        "conversation history remains readable."
                    ),
                ),
            )
        if identity is None:
            return ConversationRuntimeInfo(
                runtime_status=ConversationRuntimeStatus.MISSING,
                can_resume=False,
            )
        return ConversationRuntimeInfo(
            runtime_status=(
                ConversationRuntimeStatus.AVAILABLE
                if self.get(conversation_id)
                else ConversationRuntimeStatus.STARTING
                if self.is_starting(conversation_id)
                else ConversationRuntimeStatus.MISSING
            ),
            can_resume=True,
        )

    def serves_persisted_event_reads(self, _conversation_id: UUID) -> bool:
        return True

    async def start(self) -> None:
        await asyncio.to_thread(self.cleanup_stale_containers)
        if self.subscription_broker.enabled:
            try:
                await self.subscription_broker.astart()
            except Exception as exc:
                logger.warning("Subscription broker unavailable: %s", exc)
        # After the cleanup: with no container left, every runtime is reclaimable.
        await self.reclaimer.start()
        ttl = self.config.conversation_idle_ttl_seconds
        if ttl and ttl > 0:
            self._eviction_task = asyncio.create_task(self._evict_idle_runtimes_loop())

    async def ensure_subscription_broker(self) -> None:
        """Start the host subscription broker or raise a clear launch error."""
        if not self.subscription_broker.enabled:
            raise RuntimeError("The host subscription broker is disabled")
        await self.subscription_broker.astart()

    def add_execution_routes(self, router: APIRouter) -> None:
        from openhands.agent_server.docker_runtime.routers import (
            docker_conversation_router,
        )
        from openhands.agent_server.event_router import event_read_router

        # Persisted event history is safe to read from the outer catalog for
        # both Docker-backed and historical host-local conversations. Writes
        # continue through the runtime proxy below.
        router.include_router(event_read_router)
        router.include_router(docker_conversation_router)

    @property
    def workspace_router(self) -> APIRouter:
        from openhands.agent_server.docker_runtime.routers import (
            docker_workspace_router,
        )

        return docker_workspace_router

    @property
    def conversation_sockets_router(self) -> APIRouter:
        from openhands.agent_server.docker_runtime.routers import docker_sockets_router

        return docker_sockets_router

    @property
    def session_sockets_router(self) -> APIRouter:
        from openhands.agent_server.docker_runtime.routers import (
            docker_session_sockets_router,
        )

        return docker_session_sockets_router

    def conversation_dir(self, conversation_id: UUID) -> Path:
        return self.provisioning.direct_child(
            self.config.conversations_path, conversation_id.hex
        )

    def workspace_dir(self, conversation_id: UUID) -> Path:
        workspace = self.provisioning.load(conversation_id).workspace_path
        if workspace.is_symlink():
            raise ValueError("Conversation workspace must not be a symlink")
        return workspace.resolve()

    def get(self, conversation_id: UUID) -> ConversationContainer | None:
        return self._containers.get(conversation_id)

    def is_starting(self, conversation_id: UUID) -> bool:
        return conversation_id in self._starts

    @asynccontextmanager
    async def runtime_idle(self, conversation_id: UUID) -> AsyncIterator[bool]:
        """Hold the lifecycle lock; True if no container runs or starts for the
        runtime and it is not being deleted.

        Nothing can start a container until the block exits, so files moved
        inside it are not in use.
        """
        async with self._lock:
            yield not (
                self.get(conversation_id)
                or self.is_starting(conversation_id)
                or conversation_id in self._deleting
            )

    def attach_session(self, conversation_id: UUID) -> None:
        """Record an outer proxied session attached to this runtime.

        Non-zero counts suppress idle eviction, mirroring the inner
        ``EventService.has_external_subscribers()`` guard: a client holding a
        live events websocket or a long-lived proxied stream keeps the
        container alive even while the conversation itself looks idle.
        """
        self._sessions[conversation_id] = self._sessions.get(conversation_id, 0) + 1

    def detach_session(self, conversation_id: UUID) -> None:
        """Release a session recorded by :meth:`attach_session`."""
        remaining = self._sessions.get(conversation_id, 0) - 1
        if remaining > 0:
            self._sessions[conversation_id] = remaining
        else:
            self._sessions.pop(conversation_id, None)
        self._last_access[conversation_id] = time.monotonic()

    def has_attached_sessions(self, conversation_id: UUID) -> bool:
        """True if an outer proxied session is currently attached."""
        return self._sessions.get(conversation_id, 0) > 0

    def cleanup_stale_containers(self) -> None:
        try:
            result = execute_command(
                [
                    "docker",
                    "ps",
                    "-aq",
                    "--filter",
                    f"label={_OWNER_LABEL}={self.owner}",
                ]
            )
        except FileNotFoundError:
            logger.warning("Docker CLI not found, skipping stale container cleanup")
            return
        if result.returncode != 0:
            logger.warning("Failed to list stale conversation containers")
            return
        ids = result.stdout.split()
        if ids:
            try:
                execute_command(["docker", "rm", "-f", *ids])
            except FileNotFoundError:
                pass

    def has_active_leases(self, conversation_id: UUID) -> bool:
        return self._leases.get(conversation_id, 0) > 0

    def release_lease(self, conversation_id: UUID) -> None:
        """Release a previously acquired lease on a container runtime."""
        count = self._leases.get(conversation_id, 0) - 1
        if count <= 0:
            self._leases.pop(conversation_id, None)
        else:
            self._leases[conversation_id] = count

    def acquire_lease(self, conversation_id: UUID) -> Callable[[], None]:
        """Record an active in-flight request or WebSocket for this conversation.

        Returns a release callback.
        """
        self._leases[conversation_id] = self._leases.get(conversation_id, 0) + 1
        self._lease_generations[conversation_id] = (
            self._lease_generations.get(conversation_id, 0) + 1
        )
        released = False

        def release() -> None:
            nonlocal released
            if not released:
                released = True
                self.release_lease(conversation_id)

        return release

    async def lease(self, conversation_id: UUID) -> ContainerLease:
        """Acquire a container lease for an active request or WebSocket.

        While a lease is held, the conversation runtime will not be suspended.
        """
        container = await self.get_or_create(conversation_id)
        release = self.acquire_lease(conversation_id)
        return ContainerLease(
            conversation_id=conversation_id,
            container=container,
            _release_fn=release,
        )

    async def get_or_create(self, conversation_id: UUID) -> ConversationContainer:
        while True:
            async with self._lock:
                if conversation_id in self._deleting:
                    raise RuntimeError("Conversation is being deleted")
                if self.is_expired(conversation_id):
                    raise RuntimeExpiredError("Conversation runtime expired")
                stop_event = self._stopping.get(conversation_id)
                if stop_event is None:
                    container = self._containers.get(conversation_id)
                    self._lease_generations[conversation_id] = (
                        self._lease_generations.get(conversation_id, 0) + 1
                    )
                    self._last_access[conversation_id] = time.monotonic()
                    break
            await stop_event.event.wait()

        if container is not None:
            stale_broker = container.broker_generation is not None and (
                not self.subscription_broker.running
                or self.subscription_broker.generation != container.broker_generation
            )
            if stale_broker:
                await self._stop(conversation_id)
            elif await asyncio.to_thread(container.is_running):
                return container
            else:
                async with self._lock:
                    if self._containers.get(conversation_id) is container:
                        self._containers.pop(conversation_id)

        async with self._lock:
            if conversation_id in self._deleting:
                raise RuntimeError("Conversation is being deleted")
            task = self._starts.get(conversation_id)
            if task is None:
                task = asyncio.create_task(self._build_and_adopt(conversation_id))
                self._starts[conversation_id] = task

        container = await asyncio.shield(task)
        async with self._lock:
            if self._containers.get(conversation_id) is container:
                return container
        raise RuntimeError("Conversation container start was cancelled")

    async def _build_and_adopt(self, conversation_id: UUID) -> ConversationContainer:
        current_task = asyncio.current_task()
        try:
            container = await asyncio.to_thread(self._build_container, conversation_id)
        except BaseException:
            async with self._lock:
                if self._starts.get(conversation_id) is current_task:
                    self._starts.pop(conversation_id, None)
            raise
        async with self._lock:
            existing = self._containers.get(conversation_id)
            if existing is not None:
                if existing is not container:
                    await asyncio.to_thread(container.stop)
                self._last_access[conversation_id] = time.monotonic()
                if self._starts.get(conversation_id) is current_task:
                    self._starts.pop(conversation_id, None)
                return existing
            if self._starts.get(conversation_id) is not current_task:
                # The concurrent _stop owns stopping this container and restoring
                # it to the registry if the stop fails.
                return container
            self._starts.pop(conversation_id, None)
            self._containers[conversation_id] = container
            self._last_access[conversation_id] = time.monotonic()
            return container

    async def begin_delete(self, conversation_id: UUID) -> bool:
        async with self._lock:
            if conversation_id in self._deleting:
                return False
            self._deleting.add(conversation_id)
            return True

    async def finish_delete(self, conversation_id: UUID) -> None:
        async with self._lock:
            self._deleting.discard(conversation_id)

    async def stop(self, conversation_id: UUID) -> None:
        if not await self._stop(conversation_id):
            raise RuntimeError("Conversation runtime did not stop")

    async def acquire_conversation_start(self, conversation_id: UUID) -> _StartGate:
        gate = self._start_gates.get(conversation_id)
        if gate is None:
            gate = _StartGate()
            self._start_gates[conversation_id] = gate
        gate.users += 1
        try:
            await gate.lock.acquire()
        except BaseException:
            gate.users -= 1
            if gate.users == 0 and self._start_gates.get(conversation_id) is gate:
                self._start_gates.pop(conversation_id, None)
            raise
        return gate

    def release_conversation_start(
        self, conversation_id: UUID, gate: _StartGate
    ) -> None:
        gate.lock.release()
        gate.users -= 1
        if gate.users == 0 and self._start_gates.get(conversation_id) is gate:
            self._start_gates.pop(conversation_id, None)

    async def stop_if_idle(
        self,
        conversation_id: UUID,
        token: int,
        *,
        idle_before: float | None = None,
        container: ConversationContainer | None = None,
    ) -> bool:
        return await self._stop(
            conversation_id,
            if_idle_token=token,
            idle_before=idle_before,
            expected_container=container,
        )

    async def _stop(
        self,
        conversation_id: UUID,
        *,
        if_idle_token: int | None = None,
        idle_before: float | None = None,
        expected_container: ConversationContainer | None = None,
    ) -> bool:
        task: asyncio.Task[ConversationContainer] | None = None
        container: ConversationContainer | None = None
        async with self._lock:
            if if_idle_token is not None:
                if (
                    conversation_id in self._deleting
                    or conversation_id in self._stopping
                    or self._leases.get(conversation_id, 0) > 0
                    or self.has_attached_sessions(conversation_id)
                    or self._lease_generations.get(conversation_id, 0) != if_idle_token
                    or self._containers.get(conversation_id) is None
                    or (
                        expected_container is not None
                        and self._containers.get(conversation_id)
                        is not expected_container
                    )
                    or (
                        idle_before is not None
                        and self._last_access.get(conversation_id, float("inf"))
                        > idle_before
                    )
                ):
                    return False

            wait_state = None
            stop_state = self._stopping.get(conversation_id)
            if stop_state is not None:
                wait_for_stop = True
                wait_state = stop_state
            else:
                wait_state = _StopState()
                self._stopping[conversation_id] = wait_state
                wait_for_stop = False
                task = self._starts.pop(conversation_id, None)
                container = self._containers.get(conversation_id)

        assert wait_state is not None
        if wait_for_stop:
            await wait_state.event.wait()
            if wait_state.error is not None:
                raise wait_state.error
            async with self._lock:
                if conversation_id not in self._containers:
                    return True
                raise RuntimeError("Conversation runtime did not stop")

        stop_task = asyncio.create_task(
            self._finish_stop(conversation_id, wait_state, task, container)
        )
        self._stop_tasks.add(stop_task)
        stop_task.add_done_callback(self._stop_tasks.discard)
        return await asyncio.shield(stop_task)

    async def _finish_stop(
        self,
        conversation_id: UUID,
        wait_state: _StopState,
        task: asyncio.Task[ConversationContainer] | None,
        container: ConversationContainer | None,
    ) -> bool:
        try:
            if task is not None:
                try:
                    started = await task
                except Exception:
                    started = None
                container = container or started
            if container is not None:
                await asyncio.to_thread(container.stop)
            async with self._lock:
                if self._containers.get(conversation_id) is container:
                    self._containers.pop(conversation_id, None)
                    self._last_access.pop(conversation_id, None)
                    self._sessions.pop(conversation_id, None)
            await self.reclaimer.on_stop(conversation_id)
            self.subscription_broker.revoke(conversation_id)
            return True
        except BaseException as exc:
            wait_state.error = (
                exc
                if isinstance(exc, Exception)
                else RuntimeError("Conversation stop was cancelled")
            )
            if container is not None:
                async with self._lock:
                    if conversation_id not in self._containers:
                        self._containers[conversation_id] = container
                    self._last_access[conversation_id] = time.monotonic()
            raise
        finally:
            async with self._lock:
                self._stopping.pop(conversation_id, None)
                wait_state.event.set()

    def cleanup_worktree(self, conversation_id: UUID) -> None:
        """Unregister the conversation's worktrees (and its children's) from
        their host repositories. Branches stay, as for a local conversation."""
        worktrees_dir = self.provisioning.runtime_dir(conversation_id) / "worktrees"
        if worktrees_dir.is_symlink() or not worktrees_dir.is_dir():
            return
        for conversation_dir in worktrees_dir.iterdir():
            remove_conversation_worktree(conversation_dir)

    async def shutdown(self) -> None:
        if self._eviction_task is not None:
            self._eviction_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._eviction_task
            self._eviction_task = None
        ids = set(self._containers) | set(self._starts)
        await asyncio.gather(*(self.stop(cid) for cid in ids), return_exceptions=True)
        while self._stop_tasks:
            await asyncio.gather(*list(self._stop_tasks), return_exceptions=True)
        # Last, so it also covers the stops above; the next start sweeps them.
        await asyncio.to_thread(self.subscription_broker.stop)
        await self.reclaimer.shutdown()

    # ------------------------------------------------------------------
    # Idle container suspension and eviction
    # ------------------------------------------------------------------

    async def _evict_idle_runtimes_loop(self) -> None:
        ttl = self.config.conversation_idle_ttl_seconds
        if not ttl:
            return
        interval = max(1.0, min(60.0, ttl / 2))
        while True:
            await asyncio.sleep(interval)
            try:
                await self._evict_idle_runtimes(ttl)
            except Exception:
                logger.exception("error_evicting_idle_docker_runtimes")

    async def _evict_idle_runtimes(self, ttl_seconds: float) -> None:
        """Stop containers whose persisted conversation is terminal and idle."""
        service = self._service
        if service is None:
            return
        cutoff = time.monotonic() - ttl_seconds
        async with self._lock:
            candidates = [
                (conversation_id, container)
                for conversation_id, container in self._containers.items()
                if self._last_access.get(conversation_id, float("inf")) <= cutoff
                and conversation_id not in self._deleting
                and conversation_id not in self._stopping
                and not self.has_attached_sessions(conversation_id)
                and not self.has_active_leases(conversation_id)
            ]

        for conversation_id, container in candidates:
            async with self._lock:
                if (
                    conversation_id in self._deleting
                    or conversation_id in self._stopping
                    or self._containers.get(conversation_id) is not container
                    or self.has_active_leases(conversation_id)
                    or self.has_attached_sessions(conversation_id)
                    or self._last_access.get(conversation_id, float("inf")) > cutoff
                ):
                    continue
                token = self._lease_generations.get(conversation_id, 0)

            info = await service.get_conversation(conversation_id)
            if info is None or not info.execution_status.is_terminal():
                continue

            try:
                stopped = await self.stop_if_idle(
                    conversation_id,
                    token,
                    idle_before=cutoff,
                    container=container,
                )
            except Exception:
                logger.warning(
                    "Failed to stop idle conversation runtime %s",
                    conversation_id,
                    exc_info=True,
                )
                continue
            if not stopped:
                continue
            logger.info(
                "Stopped idle conversation runtime %s (idle >= %.0fs)",
                conversation_id,
                ttl_seconds,
            )
            await service.refresh_persisted_conversation(conversation_id)

    def _experimental_features(self) -> dict[str, bool]:
        """The user's experimental-feature switches, for a new container."""
        try:
            settings = self.stores.settings.load()
        except (PermissionError, OSError):
            logger.warning(
                "Cannot read settings; the runtime starts with features off",
                exc_info=True,
            )
            return {}
        return dict(settings.experimental_features) if settings else {}

    def _build_container(self, conversation_id: UUID) -> ConversationContainer:
        identity = self.provisioning.load(conversation_id)
        options = identity.container or ConversationContainerOptions()
        runtime_dir = self.provisioning.runtime_dir(conversation_id)
        persistence_dir = self.provisioning.direct_child(runtime_dir, "persistence")
        # Git records absolute links in both directions, so the repository and
        # conversation worktrees need identical host/container paths. Keep the
        # /workspace alias for compatibility with non-worktree conversations.
        worktrees_dir = self.provisioning.direct_child(runtime_dir, "worktrees")
        conversation_dir = self.conversation_dir(conversation_id)
        workspace_dir = self.workspace_dir(conversation_id)
        for directory in (
            persistence_dir,
            worktrees_dir,
            conversation_dir,
            workspace_dir,
        ):
            directory.mkdir(parents=True, mode=0o700, exist_ok=True)

        env = sanitized_env()
        env.update(
            {
                "HOME": _PERSISTENCE_DIR,
                "OH_CONVERSATIONS_PATH": _CONVERSATIONS_DIR,
                "OH_PERSISTENCE_DIR": _PERSISTENCE_DIR,
                "OH_CONVERSATION_RUNTIME": "local",
                "OH_CONVERSATION_WORKTREE_ROOT": str(worktrees_dir),
                "OH_ENABLE_BROWSER": (
                    "1"
                    if container_browser_enabled(self.config) and options.browser
                    else "0"
                ),
                "OH_SECRET_KEY": identity.encryption_key.get_secret_value(),
                V1_SESSION_API_KEY_ENV: identity.api_key.get_secret_value(),
                "OH_RUNTIME_LAUNCHED_PROFILE": (
                    identity.launched_agent_profile.model_dump_json()
                    if identity.launched_agent_profile
                    else ""
                ),
                RUNTIME_EXPERIMENTAL_FEATURES_ENV: json.dumps(
                    self._experimental_features()
                ),
            }
        )
        broker_env: dict[str, str] = {}
        broker_generation: int | None = None
        if identity.subscription_enabled:
            try:
                self.subscription_broker.ensure_started()
            except Exception as exc:
                raise RuntimeError(
                    f"Subscription broker is unavailable: {exc}"
                ) from exc
            broker_env, broker_generation = (
                self.subscription_broker.container_env_with_generation(
                    conversation_id,
                    models=frozenset(identity.subscription_models) or None,
                )
            )
            if not broker_env or broker_generation is None:
                raise RuntimeError("Subscription broker did not issue a grant")
        env.update(broker_env)
        if "DEBUG" in os.environ:
            env["DEBUG"] = os.environ["DEBUG"]

        # Forward host observability configuration so the in-container agent
        # server initializes tracing with the same Laminar/OTEL backend.
        for name in _OBSERVABILITY_ENV_VARS:
            value = os.environ.get(name)
            if value:
                env[name] = value
            else:
                env.pop(name, None)

        flags: list[str] = []
        forwarded_env_names: list[str] = [
            "HOME",
            "OH_CONVERSATIONS_PATH",
            "OH_PERSISTENCE_DIR",
            "OH_CONVERSATION_RUNTIME",
            "OH_CONVERSATION_WORKTREE_ROOT",
            "OH_ENABLE_BROWSER",
            "OH_SECRET_KEY",
            V1_SESSION_API_KEY_ENV,
            "OH_RUNTIME_LAUNCHED_PROFILE",
            RUNTIME_EXPERIMENTAL_FEATURES_ENV,
            "DEBUG",
        ]
        forwarded_env_names.extend(
            name for name in _OBSERVABILITY_ENV_VARS if name in env
        )
        forwarded_env_names.extend(name for name in broker_env if name in env)
        for name in forwarded_env_names:
            if name in env:
                flags.extend(("-e", name))
        mounts = [
            (conversation_dir, f"{_CONVERSATIONS_DIR}/{conversation_id.hex}"),
            (persistence_dir, _PERSISTENCE_DIR),
            (workspace_dir, _WORKSPACE_DIR),
            (worktrees_dir, str(worktrees_dir)),
        ]
        repo_mount = identity.worktree_repository_path
        if repo_mount is not None and str(repo_mount) != _WORKSPACE_DIR:
            mounts.append((repo_mount, str(repo_mount)))
        git_common_dir_mount = identity.worktree_git_common_dir_path
        if git_common_dir_mount is not None and (
            repo_mount is None or not git_common_dir_mount.is_relative_to(repo_mount)
        ):
            mounts.append((git_common_dir_mount, str(git_common_dir_mount)))
        for host, target in mounts:
            flags.extend(("-v", f"{host}:{target}"))
        memory = options.memory or self.config.conversation_container_memory
        if memory:
            flags.extend(("--memory", memory))
        cpus = (
            options.cpus
            if options.cpus is not None
            else self.config.conversation_container_cpus
        )
        if cpus is not None:
            flags.extend(("--cpus", str(cpus)))
        if self.config.conversation_container_pids_limit is not None:
            flags.extend(
                ("--pids-limit", str(self.config.conversation_container_pids_limit))
            )

        command = [
            "docker",
            "run",
            "-d",
            "--rm",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            # Core dumps land in the bind-mounted workspace at 1-2 GB each.
            "--ulimit",
            "core=0",
            "--add-host",
            "host.docker.internal:host-gateway",
            "--label",
            f"{_OWNER_LABEL}={self.owner}",
            "--name",
            f"agent-server-conversation-{uuid4()}",
            "-p",
            "127.0.0.1::8000",
            *flags,
            self.config.conversation_image,
            "--host",
            "0.0.0.0",
            "--port",
            "8000",
        ]
        try:
            result = subprocess.run(
                command, env=env, capture_output=True, text=True, check=False
            )
        except BaseException:
            self.subscription_broker.revoke(conversation_id)
            raise
        if result.returncode != 0:
            self.subscription_broker.revoke(conversation_id)
            raise RuntimeError(result.stderr.strip() or "docker run failed")

        container_id = result.stdout.strip()
        try:
            binding = execute_command(["docker", "port", container_id, "8000/tcp"])
            address, port = binding.stdout.strip().rsplit(":", 1)
            if binding.returncode != 0 or address != "127.0.0.1":
                raise RuntimeError("Docker did not create a loopback port binding")
            container = ConversationContainer(
                host=f"http://127.0.0.1:{int(port)}",
                api_key=identity.api_key.get_secret_value(),
                container_id=container_id,
                broker_generation=broker_generation,
            )
            self._wait_until_ready(container)
            return container
        except BaseException:
            self.subscription_broker.revoke(conversation_id)
            execute_command(["docker", "stop", container_id])
            raise

    def _wait_until_ready(self, container: ConversationContainer) -> None:
        deadline = time.monotonic() + self.config.conversation_container_startup_timeout
        while time.monotonic() < deadline:
            try:
                with urlopen(container.host + "/health", timeout=1) as response:
                    if 200 <= response.status < 300:
                        return
            except (URLError, TimeoutError, ConnectionError):
                pass
            running = execute_command(
                [
                    "docker",
                    "inspect",
                    "-f",
                    "{{.State.Running}}",
                    container.container_id,
                ]
            )
            if running.stdout.strip() != "true":
                raise RuntimeError("Conversation container stopped during startup")
            time.sleep(1)
        raise RuntimeError("Conversation container failed to become healthy in time")
