import asyncio
import os
import sys
import time
from importlib.metadata import version
from typing import Literal

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field

from openhands.agent_server.launch import configured_browser_available
from openhands.agent_server.server_context import (
    ServerContext,
    get_server_context,
)
from openhands.sdk.settings.model import ConversationRuntime
from openhands.sdk.tool import BROWSER_TOOL_NAME
from openhands.sdk.tool.registry import list_registered_tools, list_usable_tools
from openhands.tools.terminal.timeout_policy import (
    get_max_foreground_timeout_seconds,
    get_runtime_idle_timeout_seconds,
)


server_details_router = APIRouter(prefix="", tags=["Server Details"])
_start_time = time.time()
_last_event_time = time.time()
_initialization_complete = asyncio.Event()


def _package_version(dist_name: str) -> str:
    try:
        return version(dist_name)
    except Exception:
        return "unknown"


class HealthStatus(BaseModel):
    status: str


class ServerInfo(BaseModel):
    uptime: float
    idle_time: float
    title: str = "OpenHands Agent Server"

    version: str = Field(
        default_factory=lambda: _package_version("openhands-agent-server")
    )
    sdk_version: str = Field(default_factory=lambda: _package_version("openhands-sdk"))
    tools_version: str = Field(
        default_factory=lambda: _package_version("openhands-tools")
    )
    workspace_version: str = Field(
        default_factory=lambda: _package_version("openhands-workspace")
    )

    build_git_sha: str = Field(
        default_factory=lambda: os.environ.get("OPENHANDS_BUILD_GIT_SHA", "unknown")
    )
    build_git_ref: str = Field(
        default_factory=lambda: os.environ.get("OPENHANDS_BUILD_GIT_REF", "unknown")
    )
    python_version: str = Field(default_factory=lambda: sys.version)
    usable_tools: list[str] = Field(default_factory=lambda: list_usable_tools())
    runtime_idle_timeout_seconds: float | None = Field(
        default_factory=lambda: get_runtime_idle_timeout_seconds()
    )
    conversation_runtime: Literal["local", "docker"] = "local"
    available_conversation_runtimes: list[ConversationRuntime] = Field(
        default_factory=list,
        description=(
            "Runtimes a start request may select with `conversation_runtime`. "
            "Empty means only `conversation_runtime` is served."
        ),
    )
    capabilities: list[str] = Field(
        default_factory=lambda: [
            "conversation_runtime_routes_v1",
            "profile_secret_scope_v1",
            "profile_persona_v1",
            "credential_binding_v1",
            "credential_binding_readiness_probe_v1",
            "credential_binding_activation_guard_v1",
            # Concurrent creates for one conversation id are deduplicated under
            # the conversation's lifecycle lock, so a client may safely re-send
            # a create whose response it never saw.
            "idempotent_conversation_create_v1",
            "tool_catalog_v1",
            "agent_profile_draft_materialize_v1",
            "agent_launch_pipeline_v1",
            "profile_public_skills_v1",
            "skill_catalog_v1",
            "conversation_model_router_routes_v1",
            "conversation_configuration_additions_v1",
            "conversation_mcp_install_v1",
        ]
    )
    app_backend_ingress_url: str | None = Field(
        default=None,
        description=(
            "Separate browser origin for authenticated Canvas App backend sessions"
        ),
    )
    max_foreground_terminal_timeout_seconds: float | None = Field(
        default_factory=lambda: get_max_foreground_timeout_seconds()
    )

    docs: str = "/docs"
    redoc: str = "/redoc"


def update_last_execution_time():
    global _last_event_time
    _last_event_time = time.time()


def mark_initialization_complete() -> None:
    """Mark the server as fully initialized and ready to serve requests.

    This should be called after all services (VSCode, tool preload, etc.)
    have finished initializing. Until this is called, the /ready endpoint will
    return 503 Service Unavailable.
    """
    _initialization_complete.set()


@server_details_router.get("/alive")
async def alive() -> HealthStatus:
    """Basic liveness check - returns OK if the server process is running."""
    return HealthStatus(status="ok")


@server_details_router.get("/health")
async def health() -> HealthStatus:
    """Basic health check - returns OK if the server process is running."""
    return HealthStatus(status="ok")


@server_details_router.get("/ready")
async def ready(response: Response) -> dict[str, str]:
    """Readiness check - returns OK only if the server has completed initialization.

    This endpoint should be used by Kubernetes readiness probes to determine
    when the pod is ready to receive traffic. Returns 503 during initialization.
    """
    if _initialization_complete.is_set():
        return {"status": "ready"}
    else:
        response.status_code = 503
        return {"status": "initializing", "message": "Server is still initializing"}


def _usable_tools(browser_available: bool | None) -> list[str]:
    """Usable tools, with the browser fixed by config as the tool catalog does."""
    tools = list_usable_tools()
    if browser_available is None:
        return tools
    if not browser_available:
        return [name for name in tools if name != BROWSER_TOOL_NAME]
    if BROWSER_TOOL_NAME not in tools and BROWSER_TOOL_NAME in list_registered_tools():
        tools.append(BROWSER_TOOL_NAME)
    return tools


def build_server_info(
    conversation_runtime: Literal["local", "docker"] = "local",
    app_backend_ingress_url: str | None = None,
    conversation_runtime_selectable: bool = False,
    browser_available: bool | None = None,
    confirmation_attestation: bool = False,
    managed_confirmation: bool = False,
) -> ServerInfo:
    """Build the server info; ``browser_available`` None probes this process.

    ``confirmation_attestation``: attestation keys are configured, so a
    decision can carry a ``client_decision_id``. ``managed_confirmation``:
    every explicit decision must be attested.
    """
    now = time.time()
    info = ServerInfo(
        uptime=int(now - _start_time),
        idle_time=int(now - _last_event_time),
        conversation_runtime=conversation_runtime,
        available_conversation_runtimes=(
            ["local", "docker"] if conversation_runtime_selectable else []
        ),
        app_backend_ingress_url=app_backend_ingress_url,
        usable_tools=_usable_tools(browser_available),
    )
    info.capabilities.append("canvas_app_backend_secret_grants_v1")
    info.capabilities.append("canvas_app_backend_enable_lifecycle_v1")
    if app_backend_ingress_url:
        info.capabilities.append("canvas_app_backend_bridge_v1")
    if confirmation_attestation:
        info.capabilities.append("confirmation_client_decision_id_v1")
        if managed_confirmation:
            info.capabilities.append("confirmation_managed_mode_v1")
    return info


@server_details_router.get("/server_info")
async def get_server_info(
    context: ServerContext = Depends(get_server_context),
) -> ServerInfo:
    config = context.config
    return build_server_info(
        config.conversation_runtime,
        app_backend_ingress_url=config.app_backend_public_url,
        conversation_runtime_selectable=config.conversation_runtime_selectable,
        browser_available=configured_browser_available(config),
        confirmation_attestation=config.confirmation_attestation_jwks is not None,
        managed_confirmation=config.managed_confirmation,
    )
