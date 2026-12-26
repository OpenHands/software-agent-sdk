import asyncio
import errno
import os
import shutil
import socket
import sys
import tempfile
import threading
import traceback
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from concurrent.futures import Future
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from importlib.metadata import version
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import libtmux
from fastapi import APIRouter, Depends, FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from starlette.requests import Request
from starlette.types import ASGIApp

from openhands.agent_server.acp_router import acp_router
from openhands.agent_server.agent_profiles_router import agent_profiles_router
from openhands.agent_server.auth_router import auth_router
from openhands.agent_server.bash_router import bash_router
from openhands.agent_server.bash_service import BashEventService
from openhands.agent_server.canvas_extensions.backend import (
    CanvasExtensionBackendManager,
)
from openhands.agent_server.canvas_extensions.bridge import AppBackendSessionStore
from openhands.agent_server.canvas_extensions_bridge_router import (
    app_backend_bridge_router,
)
from openhands.agent_server.canvas_extensions_router import canvas_extensions_router
from openhands.agent_server.config import (
    V1_SESSION_API_KEY_ENV,
    Config,
    export_session_api_key,
    load_config,
)
from openhands.agent_server.conversation_lease import _is_pid_alive
from openhands.agent_server.conversation_router import (
    conversation_catalog_router,
    conversation_router,
    conversation_search_router,
)
from openhands.agent_server.conversation_service import (
    ConversationArchivedError,
    ConversationService,
)
from openhands.agent_server.credential_binding import (
    router as credential_binding_router,
)
from openhands.agent_server.dependencies import (
    check_api_credential,
    check_workspace_session,
)
from openhands.agent_server.errors import GatewayTimeout, status_for
from openhands.agent_server.experimental_features_router import (
    experimental_features_router,
)
from openhands.agent_server.file_router import file_discovery_router, file_router
from openhands.agent_server.git_router import git_router
from openhands.agent_server.hooks_router import hooks_router
from openhands.agent_server.init_router import (
    InitService,
    init_router,
    require_initialized,
)
from openhands.agent_server.llm_router import llm_router
from openhands.agent_server.local_secret_resolver import local_secret_resolution
from openhands.agent_server.marketplaces_router import marketplaces_router
from openhands.agent_server.mcp_router import mcp_oauth_redirect_router, mcp_router
from openhands.agent_server.meta_profiles_router import meta_profiles_router
from openhands.agent_server.middleware import CORSDispatcher
from openhands.agent_server.openai.router import (
    check_openai_api_key,
    openai_router,
)
from openhands.agent_server.persistence import (
    SettingsFileUnreadableError,
    reencrypt_stale_stores,
    run_store,
)
from openhands.agent_server.plugins_router import plugins_router
from openhands.agent_server.profiles_router import profiles_router
from openhands.agent_server.projects_router import projects_router
from openhands.agent_server.provider_connections_router import (
    provider_connections_router,
)
from openhands.agent_server.search_service import ContentSearchService
from openhands.agent_server.server_context import (
    build_server_context,
    install_server_context,
    server_context_of,
)
from openhands.agent_server.server_details_router import (
    get_server_info,
    mark_initialization_complete,
    server_details_router,
)
from openhands.agent_server.settings_router import settings_router
from openhands.agent_server.skills_router import skills_router
from openhands.agent_server.sub_agents_router import sub_agents_router
from openhands.agent_server.telemetry import (
    build_telemetry_sink,
    emit_server_started,
    emit_server_stopped,
    get_event_factory,
    get_telemetry_sink,
    shutdown_telemetry_sink,
)
from openhands.agent_server.telemetry.factory import (
    DISTINCT_ID_HEADER,
    distinct_id_from_header,
)
from openhands.agent_server.telemetry.models import (
    EventName,
    RequestFailedProperties,
)
from openhands.agent_server.telemetry.sanitizer import normalize_exception
from openhands.agent_server.tool_preload_service import ToolPreloadService
from openhands.agent_server.tool_router import tool_router
from openhands.agent_server.vscode_router import vscode_router
from openhands.agent_server.workspaces_router import workspaces_router
from openhands.sdk.errors import DomainError
from openhands.sdk.logger import DEBUG, get_logger
from openhands.sdk.tool.registry import seal_tool_catalog, unseal_tool_catalog
from openhands.sdk.utils.redact import sanitize_dict
from openhands.tools.terminal.constants import (
    TMUX_SOCKET_NAME,
    TMUX_SOCKET_OWNER_OPTION,
)
from openhands.tools.terminal.env import UTF8_FALLBACK_LOCALE, ensure_utf8_locale
from openhands.tools.terminal.terminal.tmux_terminal import _socket_creation_lock


logger = get_logger(__name__)


# tmux binds $TMUX_TMPDIR/tmux-<uid>/<socket name>, and fails with "File name
# too long" when that does not fit sockaddr_un.sun_path (108 bytes on Linux,
# 104 on macOS and the BSDs, NUL included).
_MAX_TMUX_SOCKET_PATH = 107 if sys.platform.startswith("linux") else 103
_MAX_TMUX_SOCKET_NAME = len(f"{TMUX_SOCKET_NAME}-{uuid.uuid4().hex}")
_SHORT_TMUX_TMPDIR_ROOT = Path("/tmp")


def _fits_tmux_socket(tmux_tmpdir: Path) -> bool:
    if os.name != "posix":
        return True
    socket_dir = Path(os.path.realpath(tmux_tmpdir)) / f"tmux-{os.getuid()}"
    socket_path_len = len(os.fsencode(socket_dir)) + 1 + _MAX_TMUX_SOCKET_NAME
    return socket_path_len <= _MAX_TMUX_SOCKET_PATH


def _default_server_tmux_tmpdir() -> Path:
    name = f"openhands-agent-server-{os.getpid()}"
    tmux_tmpdir = Path(tempfile.gettempdir()) / name
    if _fits_tmux_socket(tmux_tmpdir):
        return tmux_tmpdir
    # macOS's per-user $TMPDIR (/var/folders/...) is too deep for a socket.
    return _SHORT_TMUX_TMPDIR_ROOT / name


def _ensure_server_tmux_tmpdir() -> tuple[Path, bool, bool]:
    """Return the tmux directory, whether it was defaulted, and whether this
    call created it (only then is it removed at shutdown)."""
    existing = os.getenv("TMUX_TMPDIR")
    if existing and _fits_tmux_socket(Path(existing)):
        return Path(existing), False, False

    tmux_tmpdir = _default_server_tmux_tmpdir()
    created = not tmux_tmpdir.exists()
    tmux_tmpdir.mkdir(parents=True, exist_ok=True)
    os.environ["TMUX_TMPDIR"] = str(tmux_tmpdir)
    if existing:
        logger.warning(
            "TMUX_TMPDIR %s is too long for tmux socket paths; "
            "using per-server tmux directory %s instead",
            existing,
            tmux_tmpdir,
        )
    else:
        logger.info(
            "TMUX_TMPDIR not set; defaulting to per-server tmux directory %s",
            tmux_tmpdir,
        )
    return tmux_tmpdir, True, created


def _isolated_socket_paths(socket_dir: Path) -> list[Path]:
    """Return per-instance socket paths present in *socket_dir*."""
    return [
        path
        for path in socket_dir.glob(f"{TMUX_SOCKET_NAME}-" + "[0-9a-f]" * 32)
        if path.is_socket()
    ]


def _kill_sessions(server: libtmux.Server) -> None:
    for session in server.sessions:
        try:
            session.kill()
        except Exception as e:
            logger.warning("Failed to kill tmux session %s: %s", session, e)


# A connect to a Unix socket with no listener fails with one of these; any
# other failure is treated as "server still live" so a busy sibling is never
# reclaimed by mistake.
_DEAD_SOCKET_ERRNOS: frozenset[int] = frozenset(
    {errno.ENOENT, errno.ECONNREFUSED, errno.ECONNABORTED}
)


def _socket_has_listener(socket_path: Path) -> bool:
    """Return whether a live process is accepting connections on *socket_path*.

    Probing with a connect is deliberately cheap: a host with a long-lived
    ``TMUX_TMPDIR`` can accumulate thousands of dead socket files, and the
    previous approach of spawning a ``tmux`` client per socket (to read its
    owner option) made startup scale with that leak.
    """
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(0.5)
    try:
        probe.connect(str(socket_path))
        return True
    except OSError as e:
        return e.errno not in _DEAD_SOCKET_ERRNOS
    finally:
        probe.close()


def _remove_socket_file(socket_path: Path) -> None:
    """Unlink a leftover socket file, tolerating one that is already gone."""
    try:
        socket_path.unlink()
    except FileNotFoundError:
        return
    except OSError as e:
        logger.warning("Failed to remove stale tmux socket %s: %s", socket_path, e)


def _socket_owner_pid(server: libtmux.Server) -> int | None:
    """Return the recorded owner PID for a socket, or None when unknown."""
    try:
        raw = server.show_option(
            TMUX_SOCKET_OWNER_OPTION, global_=True, scope=None, ignore_errors=True
        )
    except Exception:
        return None
    if raw is None:
        return None
    try:
        return int(str(raw).strip())
    except ValueError:
        return None


def _reclaim_stale_tmux_sockets(socket_dir: Path) -> None:
    """Reclaim the legacy socket and any isolated socket whose owner is gone.

    A socket whose tmux server has already exited (for example, one killed
    with ``SIGKILL`` and so never unlinked its own socket) has nothing to kill;
    its file must be removed explicitly or it lingers forever in a persistent
    ``TMUX_TMPDIR``.
    """
    legacy_path = socket_dir / TMUX_SOCKET_NAME
    try:
        _kill_sessions(libtmux.Server(socket_name=TMUX_SOCKET_NAME))
    except Exception as e:
        logger.warning("Failed to cleanup tmux socket %s: %s", TMUX_SOCKET_NAME, e)
    _remove_socket_file(legacy_path)

    for socket_path in _isolated_socket_paths(socket_dir):
        try:
            if not _socket_has_listener(socket_path):
                # The tmux server is gone; there is nothing left but the file.
                _remove_socket_file(socket_path)
                continue
            server = libtmux.Server(socket_name=socket_path.name)
            owner_pid = _socket_owner_pid(server)
            if owner_pid is not None and _is_pid_alive(owner_pid):
                logger.debug(
                    "Leaving tmux socket %s alone; owner pid %s is alive",
                    socket_path.name,
                    owner_pid,
                )
                continue
            _kill_sessions(server)
            # This socket is stale (its owner is gone), so drop the file too.
            # Do not wait for the dying server to unlink it: tmux exits
            # asynchronously, and the whole point is to stop the file from
            # accumulating in a persistent TMUX_TMPDIR.
            _remove_socket_file(socket_path)
        except Exception as e:
            logger.warning("Failed to cleanup tmux socket %s: %s", socket_path.name, e)


def _cleanup_stale_tmux_sessions() -> None:
    """Clean up legacy and isolated terminal sockets on server startup.

    The legacy socket (``openhands``) is always reclaimed. Per-instance
    sockets (``openhands-<32 hex>``) are only reclaimed when their owning
    process is gone: several agent-servers may share one externally supplied
    ``TMUX_TMPDIR``, and killing a live sibling's sessions silently destroys
    that conversation's terminal.

    The scan holds the same cross-process creation lock that terminal setup
    takes between creating a socket and recording its owner, so a socket that
    is still being set up by a live process is never reclaimed as stale.
    """
    if os.name != "posix":
        return
    socket_dir = Path(os.environ.get("TMUX_TMPDIR", "/tmp")) / f"tmux-{os.getuid()}"

    try:
        with _socket_creation_lock():
            _reclaim_stale_tmux_sockets(socket_dir)
    except Exception as e:
        # The lock only closes a rare startup race; it must never stop cleanup
        # from running (or the server from starting).
        logger.warning("tmux socket creation lock unavailable: %s", e)
        _reclaim_stale_tmux_sockets(socket_dir)


TRACE_FLUSH_TIMEOUT_MILLIS = 5000


async def _flush_trace_export() -> None:
    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):
        return
    outcome: Future[bool] = Future()
    outcome.set_running_or_notify_cancel()

    def flush() -> None:
        try:
            outcome.set_result(provider.force_flush(TRACE_FLUSH_TIMEOUT_MILLIS))
        except Exception as exc:
            outcome.set_exception(exc)

    threading.Thread(target=flush, name="shutdown-trace-flush", daemon=True).start()
    try:
        flushed = await asyncio.wait_for(
            asyncio.wrap_future(outcome), TRACE_FLUSH_TIMEOUT_MILLIS / 1000
        )
    except TimeoutError:
        flushed = False
    except Exception:
        logger.warning("Shutdown trace flush failed", exc_info=True)
        return
    if not flushed:
        logger.warning(
            "Shutdown trace flush timed out after %d ms", TRACE_FLUSH_TIMEOUT_MILLIS
        )


@asynccontextmanager
async def api_lifespan(api: FastAPI) -> AsyncIterator[None]:
    original_tmux_tmpdir = os.environ.get("TMUX_TMPDIR")
    original_session_api_key = os.environ.get(V1_SESSION_API_KEY_ENV)
    tmux_tmpdir, tmux_tmpdir_was_defaulted, tmux_tmpdir_was_created = (
        _ensure_server_tmux_tmpdir()
    )
    # Stale-session cleanup below queries tmux before any terminal exists.
    locale_override = ensure_utf8_locale() if os.name == "posix" else None
    secret_resolution: local_secret_resolution | None = None
    try:
        # Clean up stale tmux sessions from previous server runs
        _cleanup_stale_tmux_sessions()
        backend_manager = getattr(api.state, "canvas_extension_backend_manager", None)
        if backend_manager is not None:
            await backend_manager.reap_orphans()

        context = server_context_of(api)
        config = context.config
        deferred = config.deferred_init
        conversation_registry = context.conversation_registry

        # Answer our own LookupSecret URLs in-process; a loopback fetch made
        # from the event loop cannot be served by the loop blocked on it. The
        # store is looked up per resolution: POST /api/init replaces it.
        secret_resolution = local_secret_resolution(
            lambda: server_context_of(api).stores.secrets
        )
        secret_resolution.__enter__()

        # Deferred pods boot with telemetry disabled and are rebuilt by
        # InitService, so they emit `server_started` there instead.
        api.state.telemetry_sink = await build_telemetry_sink(
            config, context.stores.settings
        )
        if not deferred:
            emit_server_started()

        seal_tool_catalog()

        vscode_service = context.vscode_service
        tool_preload_service = ToolPreloadService() if config.preload_tools else None

        # Define async functions for starting each service
        async def start_vscode_service():
            if vscode_service is not None:
                vscode_started = await vscode_service.start()
                if vscode_started:
                    logger.info("VSCode service started successfully")
                else:
                    logger.warning(
                        "VSCode service failed to start, continuing without VSCode"
                    )
            else:
                logger.info("VSCode service is disabled")

        async def start_tool_preload_service():
            if tool_preload_service is not None:
                tool_preload_started = await tool_preload_service.start()
                if tool_preload_started:
                    logger.info("Tool preload service started successfully")
                else:
                    logger.warning("Tool preload service failed to start - skipping")
            else:
                logger.info("Tool preload service is disabled")

        # Start all services concurrently
        results = await asyncio.gather(
            start_vscode_service(),
            start_tool_preload_service(),
            return_exceptions=True,
        )

        # Check for any exceptions during initialization
        exceptions = [r for r in results if isinstance(r, Exception)]
        if exceptions:
            logger.error(
                "Service initialization failed with %d exception(s): %s",
                len(exceptions),
                exceptions,
            )
            # Re-raise the first exception to prevent server from starting
            raise RuntimeError(
                f"Server initialization failed with {len(exceptions)} exception(s)"
            ) from exceptions[0]

        async def stop_stateless_services():
            async def stop_vscode_service():
                if vscode_service is not None:
                    await vscode_service.stop()

            async def stop_tool_preload_service():
                if tool_preload_service is not None:
                    await tool_preload_service.stop()

            await asyncio.gather(
                stop_vscode_service(),
                stop_tool_preload_service(),
                return_exceptions=True,
            )

        # In deferred-init mode the conversation service is *not* entered
        # here — that happens later, when POST /api/init delivers the runtime
        # config. We still mark the /ready endpoint as ready so a warm-pool
        # orchestrator can tell the pod has finished booting and is
        # available to receive its /api/init payload.
        if deferred:
            init_service = InitService(api, base_config=config)
            api.state.init_service = init_service
            mark_initialization_complete()
            logger.info("Server started in deferred-init mode; awaiting POST /api/init")
            try:
                yield
            finally:
                await init_service.teardown()
                await stop_stateless_services()
            return

        # Non-deferred (legacy) path: build and enter the conversation
        # service as part of the lifespan, exactly as before.
        await run_store(reencrypt_stale_stores, context.stores)
        #
        # A key that came from the config file is visible only in ``config``;
        # in-process callers of this server read it from the environment.
        export_session_api_key(config)
        service = ConversationService.get_instance(config, context.stores)
        mark_initialization_complete()
        logger.info("Server initialization complete - ready to serve requests")

        bash_svc = BashEventService(
            bash_events_dir=config.bash_events_dir, cipher=config.cipher
        )

        conversation_registry.configure_service(service)
        # Runtime cleanup must precede external-catalog recovery so stale
        # runtime owners cannot lose their expired leases to the outer service.
        await conversation_registry.start()

        async with bash_svc, service:
            # The same config, stores and registry, now with their services.
            install_server_context(
                api,
                replace(
                    context,
                    conversation_service=service,
                    bash_event_service=bash_svc,
                ),
            )

            content_search_service = getattr(api.state, "content_search_service", None)
            if content_search_service is not None:
                try:
                    content_search_service.sync()
                    stats = content_search_service.stats()
                    logger.info(
                        "Content search index ready: %s conversations, %s messages",
                        stats["conversations"],
                        stats["messages"],
                    )
                except Exception:
                    logger.exception("Content search index initial sync failed")
            retention_task: asyncio.Task | None = None
            if config.bash_events_retention_seconds is not None:
                retention_task = asyncio.create_task(
                    bash_svc.run_retention_cleanup_loop(
                        config.bash_events_retention_seconds
                    )
                )
                logger.info(
                    "Bash events retention cleanup started (retention: %ds)",
                    config.bash_events_retention_seconds,
                )

            try:
                yield
            finally:
                session_store = getattr(api.state, "app_backend_session_store", None)
                if session_store is not None:
                    await session_store.shutdown()
                await conversation_registry.shutdown()
                if retention_task is not None:
                    retention_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await retention_task

                await stop_stateless_services()
    finally:
        # Outer finally so a startup failure cannot leak the drain task, and
        # after `async with service` so terminal events are still accepted.
        if secret_resolution is not None:
            secret_resolution.__exit__(None, None, None)
        unseal_tool_catalog()
        backend_manager = getattr(api.state, "canvas_extension_backend_manager", None)
        if backend_manager is not None:
            await backend_manager.shutdown()
        emit_server_stopped()
        await shutdown_telemetry_sink()
        await _flush_trace_export()

        if tmux_tmpdir_was_defaulted:
            if os.environ.get("TMUX_TMPDIR") == str(tmux_tmpdir):
                if original_tmux_tmpdir is None:
                    os.environ.pop("TMUX_TMPDIR", None)
                else:
                    os.environ["TMUX_TMPDIR"] = original_tmux_tmpdir
        if locale_override is not None:
            locale_name, original_locale = locale_override
            if os.environ.get(locale_name) == UTF8_FALLBACK_LOCALE:
                if original_locale is None:
                    os.environ.pop(locale_name, None)
                else:
                    os.environ[locale_name] = original_locale
        if os.environ.get(V1_SESSION_API_KEY_ENV) != original_session_api_key:
            if original_session_api_key is None:
                os.environ.pop(V1_SESSION_API_KEY_ENV, None)
            else:
                os.environ[V1_SESSION_API_KEY_ENV] = original_session_api_key
        if tmux_tmpdir_was_created:
            # Only the per-server directory this process created; a
            # user-provided TMUX_TMPDIR is never removed.
            try:
                shutil.rmtree(tmux_tmpdir)
            except OSError as e:
                logger.warning(
                    "Failed to remove per-server tmux directory %s: %s",
                    tmux_tmpdir,
                    e,
                )


def _emit_request_failed(request: Request, exc: Exception, error_id: str) -> None:
    """Report an unhandled 5xx as a sanitized diagnostic event.

    Sends the *route template* (``/api/conversations/{conversation_id}``)
    rather than ``request.url.path``, which embeds real identifiers. Fully
    defensive: an error in the telemetry path must not replace the 500 the
    caller is already getting with a different failure.
    """
    try:
        sink = get_telemetry_sink()
        if not sink.enabled:
            return

        factory = get_event_factory()
        if factory is None:
            return

        route = request.scope.get("route")
        route_template = getattr(route, "path", None)
        if not isinstance(route_template, str) or not route_template:
            # Unmatched route: reporting the raw path could leak identifiers.
            route_template = "/unmatched"

        method = request.method.upper()
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
            return

        fingerprint = normalize_exception(exc)
        # Attribute to the frontend's analytics identity when it supplied one;
        # request-scoped activity has no conversation user_id otherwise.
        distinct_id = distinct_id_from_header(request.headers.get(DISTINCT_ID_HEADER))
        sink.emit(
            factory.build(
                EventName.REQUEST_FAILED,
                RequestFailedProperties(
                    route_template=route_template,
                    method=method,  # type: ignore[arg-type]
                    status_code=500,
                    error_class=fingerprint.error_class,
                    error_category=fingerprint.error_category,
                    error_fingerprint=fingerprint.error_fingerprint,
                    error_id=error_id,
                ),
                user_id=distinct_id,
            )
        )
    except Exception:
        logger.debug("Could not emit request_failed telemetry", exc_info=True)


def _get_root_path(config: Config) -> str:
    root_path = ""
    if config.web_url:
        web_url = urlparse(config.web_url)
        root_path = web_url.path.rstrip("/")
    return root_path


class AgentServerApp(FastAPI):
    def build_middleware_stack(self) -> ASGIApp:
        # ServerErrorMiddleware creates unhandled 500 responses outside user
        # middleware, so CORS must wrap the complete stack to decorate them.
        config = server_context_of(self).config
        return CORSDispatcher(
            super().build_middleware_stack(),
            allow_origins=config.allow_cors_origins,
            allow_origin_regex=config.allow_cors_origin_regex,
        )


def _create_fastapi_instance(config: Config) -> FastAPI:
    """Create the basic FastAPI application instance.

    Returns:
        Basic FastAPI application with title, description, and lifespan.
    """
    return AgentServerApp(
        title="OpenHands Agent Server",
        version=version("openhands-agent-server"),
        description=(
            "OpenHands Agent Server - REST/WebSocket interface for OpenHands AI Agent"
        ),
        lifespan=api_lifespan,
        root_path=_get_root_path(config),
    )


def _find_http_exception(
    exc: BaseExceptionGroup,
) -> HTTPException | DomainError | None:
    """Find the first HTTPException or domain error in an ExceptionGroup.

    Args:
        exc: BaseExceptionGroup to search.

    Returns:
        The first HTTPException or DomainError found, None otherwise.
    """
    for inner_exc in exc.exceptions:
        if isinstance(inner_exc, (HTTPException, DomainError)):
            return inner_exc
        # Recursively search nested ExceptionGroups
        if isinstance(inner_exc, BaseExceptionGroup):
            found = _find_http_exception(inner_exc)
            if found:
                return found
    return None


def _add_api_routes(app: FastAPI) -> None:
    """Add all API routes to the FastAPI application."""
    conversation_registry = server_context_of(app).conversation_registry
    app.include_router(server_details_router)

    # The /api/init endpoint bypasses both the session-key auth and the
    # dormant gate. It has its own auth (init-scoped JWT or X-Init-API-Key). When
    # ``deferred_init`` is False the endpoints are still mounted but return
    # 404 because no InitService is registered on app.state — see
    # ``get_init_service``.
    init_api_router = APIRouter(prefix="/api")
    init_api_router.include_router(init_router)
    app.include_router(init_api_router)
    app.include_router(
        mcp_oauth_redirect_router, dependencies=[Depends(require_initialized)]
    )

    # Header-only auth: applied to every /api/* route EXCEPT the workspace
    # static-file routes (handled separately below). Cookies are NOT honored
    # here so that we don't expand the CSRF surface across the whole API.
    # check_api_credential reads the server context at request time, so keys
    # delivered via POST /api/init are honoured without re-registering routes.
    dependencies = [
        # Dormant gate: 503s every /api/* route until POST /api/init completes.
        # No-op for non-deferred deployments.
        Depends(require_initialized),
        Depends(check_api_credential),
    ]

    api_router = APIRouter(prefix="/api", dependencies=dependencies)
    api_router.include_router(file_discovery_router)
    # Collection routes must precede runtime catch-alls such as
    # ``/conversations/{conversation_id}``.
    api_router.include_router(conversation_catalog_router)
    # Static collection routes must precede the ``/{conversation_id}``
    # catch-alls added by the registry and ``conversation_router`` below,
    # and the search router only exists when the service does (hosted
    # deployments get no route, schema entry, or 404 fingerprint).
    if hasattr(app.state, "content_search_service"):
        api_router.include_router(conversation_search_router)
    conversation_registry.add_execution_routes(api_router)
    api_router.include_router(conversation_router)
    api_router.include_router(credential_binding_router)
    api_router.include_router(tool_router)
    api_router.include_router(bash_router)
    api_router.include_router(git_router)
    api_router.include_router(file_router)
    api_router.include_router(vscode_router)
    api_router.include_router(skills_router)
    api_router.include_router(sub_agents_router)
    api_router.include_router(plugins_router)
    api_router.include_router(marketplaces_router)
    api_router.include_router(canvas_extensions_router)
    api_router.include_router(hooks_router)
    api_router.include_router(llm_router)
    api_router.include_router(acp_router)
    api_router.include_router(provider_connections_router)
    api_router.include_router(mcp_router)
    api_router.include_router(experimental_features_router)
    api_router.include_router(settings_router)
    api_router.include_router(workspaces_router)
    api_router.include_router(projects_router)
    api_router.include_router(profiles_router)
    api_router.include_router(agent_profiles_router)
    api_router.include_router(meta_profiles_router)
    # /api/auth/* mints workspace cookies and requires the header to bootstrap,
    # so it lives under the header-only auth group.
    api_router.include_router(auth_router)
    app.include_router(
        openai_router,
        dependencies=[Depends(require_initialized), Depends(check_openai_api_key)],
    )

    # Workspace static-file routes get their own auth group that accepts
    # EITHER the X-Session-API-Key header OR the workspace session cookie.
    # The cookie is required so that <iframe src> / <img src> embeds of
    # workspace artifacts work — browsers cannot attach custom headers to
    # those requests.
    workspace_api_router = APIRouter(
        prefix="/api",
        dependencies=[Depends(require_initialized), Depends(check_workspace_session)],
    )
    workspace_api_router.include_router(conversation_registry.workspace_router)
    app.include_router(workspace_api_router)
    app.include_router(api_router)

    app.include_router(
        app_backend_bridge_router,
        dependencies=[Depends(require_initialized)],
    )
    app.include_router(
        conversation_registry.sockets_router,
        dependencies=[Depends(require_initialized)],
    )


def _setup_static_files(app: FastAPI, config: Config) -> None:
    """Set up static file serving and root redirect if configured.

    Args:
        app: FastAPI application instance.
        config: Configuration object containing static files settings.
    """
    # Only proceed if static files are configured and directory exists
    if not (
        config.static_files_path
        and config.static_files_path.exists()
        and config.static_files_path.is_dir()
    ):
        # Map the root path to server info if there are no static files
        app.get("/", tags=["Server Details"])(get_server_info)
        return

    # Mount static files directory
    app.mount(
        "/static",
        StaticFiles(directory=str(config.static_files_path)),
        name="static",
    )

    # Add root redirect to static files
    @app.get("/", tags=["Server Details"])
    async def root_redirect():
        """Redirect root endpoint to static files directory."""
        # Check if index.html exists in the static directory
        # We know static_files_path is not None here due to the outer condition
        assert config.static_files_path is not None
        index_path = config.static_files_path / "index.html"
        if index_path.exists():
            return RedirectResponse(url="/static/index.html", status_code=302)
        else:
            return RedirectResponse(url="/static/", status_code=302)


def _sanitize_validation_errors(errors: Sequence[Any]) -> list[dict]:
    """Sanitize validation error details to remove sensitive input values.

    FastAPI's default 422 response includes the raw request ``input`` in each
    validation error dict.  If the request contained secret-bearing fields
    (e.g. ``agent.llm.api_key``, MCP server ``env``), those values would be
    echoed back to the caller.  This helper redacts them.

    Args:
        errors: The list of error dicts produced by ``exc.errors()``.

    Returns:
        A new list with ``input`` values sanitized through ``sanitize_dict``.
    """
    sanitized: list[dict] = []
    for error in errors:
        error = dict(error)  # shallow copy so we don't mutate the original
        if "input" in error:
            error["input"] = sanitize_dict(error["input"])
        if isinstance(error.get("ctx"), dict) and isinstance(
            error["ctx"].get("error"), Exception
        ):
            error["ctx"] = {**error["ctx"], "error": str(error["ctx"]["error"])}
        sanitized.append(error)
    return sanitized


async def _domain_error_handler(request: Request, exc: DomainError) -> JSONResponse:
    """Map a domain error to its status from ``ERROR_STATUS``, the only map."""
    headers = {"Retry-After": exc.retry_after} if exc.retry_after else {}
    if isinstance(exc, GatewayTimeout):
        headers["x-should-retry"] = "true" if exc.retry_safe else "false"
        if exc.conversation_id is not None:
            headers["X-OpenHands-ServerConversation-ID"] = str(exc.conversation_id)
    return _error_response(
        request,
        HTTPException(status_for(exc), exc.detail, headers),
        exc.extra,
        show_detail=isinstance(exc, GatewayTimeout),
    )


def add_domain_error_handler(app: FastAPI) -> None:
    """Answer ``openhands.sdk.errors`` categories with their mapped status.

    ``create_app`` installs it with the other handlers; an app that mounts
    agent-server routers on its own needs it too, or those errors become 500s.
    """
    app.exception_handler(DomainError)(_domain_error_handler)


def _add_exception_handlers(api: FastAPI) -> None:
    """Add exception handlers to the FastAPI application."""
    add_domain_error_handler(api)

    @api.exception_handler(ConversationArchivedError)
    async def _conversation_archived_handler(
        _request: Request,
        exc: ConversationArchivedError,
    ) -> JSONResponse:
        # 409 matches the Docker runtime's rejection of the same operation, so a
        # client sees one status whether the conversation is host-local or
        # container-backed.
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @api.exception_handler(SettingsFileUnreadableError)
    async def _settings_unreadable_handler(
        _request: Request, _exc: SettingsFileUnreadableError
    ) -> JSONResponse:
        # ``settings.json`` exists but cannot be parsed, validated, or
        # decrypted. Serving defaults here would drop the operator's
        # confirmation policy, so the reads that build conversations report
        # the same integrity error the profile-activation routes already use.
        return JSONResponse(
            status_code=409,
            content={
                "detail": "Settings file is corrupted or encrypted with a different key"
            },
        )

    @api.exception_handler(RequestValidationError)
    async def _validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        """Handle request validation errors, sanitizing sensitive input.

        FastAPI's default 422 handler echoes the raw request body inside the
        ``detail[].input`` field.  When the request contains secrets (e.g.
        ``agent.llm.api_key``, MCP server ``env``), this would leak credentials
        in the error response.  We intercept the error, redact secret-bearing
        fields, and return a safe 422 response.

        Refs: OpenHands/evaluation#385
        """
        logger.info(
            "Validation error on %s %s: %d error(s)",
            request.method,
            request.url.path,
            len(exc.errors()),
        )
        return JSONResponse(
            status_code=422,
            content={"detail": _sanitize_validation_errors(exc.errors())},
        )

    @api.exception_handler(Exception)
    async def _unhandled_exception_handler(
        request: Request, exc: Exception
    ) -> JSONResponse:
        """Handle unhandled exceptions."""
        # Correlation id that ties the 500 a caller receives to the server-side
        # log line (with full traceback) for this failure, so an otherwise
        # opaque 500 can be matched to its traceback in the server logs.
        error_id = uuid.uuid4().hex
        # Always log that we're in the exception handler for debugging
        logger.debug(
            "Exception handler called for %s %s with %s: %s [error_id=%s]",
            request.method,
            request.url.path,
            type(exc).__name__,
            str(exc),
            error_id,
        )

        content = {
            "detail": "Internal Server Error",
            "exception": str(exc),
            "error_id": error_id,
        }
        # In DEBUG mode, include stack trace in response
        if DEBUG:
            content["traceback"] = traceback.format_exc()
        # Check if this is an HTTPException that should be handled directly
        if isinstance(exc, HTTPException):
            return await _http_exception_handler(request, exc)
        if isinstance(exc, DomainError):
            return await _domain_error_handler(request, exc)

        # Check if this is a BaseExceptionGroup with HTTPExceptions
        if isinstance(exc, BaseExceptionGroup):
            http_exc = _find_http_exception(exc)
            if isinstance(http_exc, HTTPException):
                return await _http_exception_handler(request, http_exc)
            if isinstance(http_exc, DomainError):
                return await _domain_error_handler(request, http_exc)
            # If no HTTPException found, treat as unhandled exception
            logger.error(
                "Unhandled ExceptionGroup on %s %s [error_id=%s]",
                request.method,
                request.url.path,
                error_id,
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            _emit_request_failed(request, exc, error_id)
            return JSONResponse(status_code=500, content=content)

        # Logs full stack trace for any unhandled error that FastAPI would
        # turn into a 500
        logger.error(
            "Unhandled exception on %s %s [error_id=%s]",
            request.method,
            request.url.path,
            error_id,
            exc_info=(type(exc), exc, exc.__traceback__),
        )
        _emit_request_failed(request, exc, error_id)
        return JSONResponse(status_code=500, content=content)

    @api.exception_handler(HTTPException)
    async def _http_exception_handler(
        request: Request, exc: HTTPException
    ) -> JSONResponse:
        """Handle HTTPExceptions raised by FastAPI itself (routing, security)."""
        return _error_response(request, exc, {})


def _error_response(
    request: Request,
    exc: HTTPException,
    extra: Mapping[str, object],
    *,
    show_detail: bool = False,
) -> JSONResponse:
    """Log an error and hide 5xx details unless the caller marks them safe."""
    # Log 4xx errors at info level (expected client errors like auth failures)
    if 400 <= exc.status_code < 500:
        logger.info(
            "HTTPException %d on %s %s: %s",
            exc.status_code,
            request.method,
            request.url.path,
            exc.detail,
        )
    # Log 5xx errors at error level. HTTPException is intentionally
    # raised flow control — the route picked this status and detail
    # on purpose — so a stack trace adds no information beyond
    # `exc.detail` and makes routine upstream blips look
    # indistinguishable from a process crash. Unhandled exceptions
    # still get a full traceback via _unhandled_exception_handler
    # above. Include the traceback only when DEBUG is on, as an
    # opt-in debugging aid.
    elif exc.status_code >= 500:
        logger.error(
            "HTTPException %d on %s %s: %s",
            exc.status_code,
            request.method,
            request.url.path,
            exc.detail,
            exc_info=(type(exc), exc, exc.__traceback__) if DEBUG else None,
        )
        if show_detail:
            return JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail},
                headers=exc.headers,
            )
        content = {
            "detail": "Internal Server Error",
            "exception": str(exc),
        }
        if DEBUG:
            content["traceback"] = traceback.format_exc()
        # Don't leak internal details to clients for 5xx errors in production
        return JSONResponse(
            status_code=exc.status_code,
            content=content,
            headers=exc.headers,
        )

    # Return clean JSON response for all non-5xx HTTP exceptions. Keep the
    # exception's headers (e.g. Retry-After, WWW-Authenticate).
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail, **extra},
        headers=exc.headers,
    )


def create_app(config: Config | None = None) -> FastAPI:
    """Create and configure the FastAPI application.

    Args:
        config: Configuration object. If None, it is loaded from the config
            file and the ``OH_*`` environment variables.

    Returns:
        Configured FastAPI application.
    """
    if config is None:
        config = load_config()
    app = _create_fastapi_instance(config)
    install_server_context(app, build_server_context(config))
    app.state.canvas_extension_backend_manager = CanvasExtensionBackendManager(
        secrets_store=lambda: server_context_of(app).stores.secrets
    )
    app.state.app_backend_session_store = AppBackendSessionStore()
    # Content search indexes local conversation files. Opt-in flag plus
    # local deployment kind: hosted deployments never construct the service,
    # so the router below is never mounted and the feature leaves no
    # route, schema entry, or 404 fingerprint.
    if config.content_search_enabled and config.telemetry.deployment_kind == "local":
        app.state.content_search_service = ContentSearchService(config)

    _add_api_routes(app)
    _setup_static_files(app, config)
    if config.conversation_runtime_selectable:
        from openhands.agent_server.docker_runtime.hybrid import (
            RuntimeDispatchMiddleware,
        )

        app.add_middleware(RuntimeDispatchMiddleware)
    # CORS is not added as user middleware here: AgentServerApp wraps the
    # complete stack (including ServerErrorMiddleware) in CORSDispatcher so
    # unhandled 500 responses also carry CORS headers.
    _add_exception_handlers(app)

    return app


# Create the default app instance
api = create_app()
