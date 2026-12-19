"""HTTP and WebSocket ingress for owned Canvas App backends."""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request, Response, WebSocket

from openhands.agent_server.canvas_extensions.bridge import (
    AppBackendSessionResponse,
    create_app_backend_session,
    delete_app_backend_session,
    proxy_app_backend_http,
    proxy_app_backend_websocket,
)
from openhands.agent_server.canvas_extensions_router import (
    CANVAS_EXTENSION_NAME_PATTERN,
)
from openhands.agent_server.config import Config
from openhands.agent_server.dependencies import check_api_credential, get_config
from openhands.agent_server.errors import error_responses
from openhands.sdk.errors import Conflict, Forbidden, Unauthenticated, Unavailable


app_backend_bridge_router = APIRouter(tags=["Canvas App Backends"])
AppBackendNamePath = Annotated[
    str,
    Path(
        min_length=1,
        max_length=255,
        pattern=CANVAS_EXTENSION_NAME_PATTERN,
        description="Installed Canvas App name",
    ),
]


@app_backend_bridge_router.post(
    "/app-backends/{extension_name}/session",
    response_model=AppBackendSessionResponse,
    dependencies=[Depends(check_api_credential)],
    responses=error_responses(
        {
            Unauthenticated: "Missing or invalid credential",
            Forbidden: "Origin is not allowed",
            Conflict: "Ingress does not use a separate browser origin",
            Unavailable: "Backend is unavailable or ingress is not configured",
        }
    ),
)
async def create_app_backend_session_endpoint(
    extension_name: AppBackendNamePath,
    request: Request,
    response: Response,
    config: Config = Depends(get_config),
) -> AppBackendSessionResponse:
    """Issue a short-lived HttpOnly session for one ready app backend.

    Call this endpoint on the configured app ingress origin, using the normal
    control credential (``X-Session-API-Key`` or an ``api``-scope bearer JWT)
    and the Canvas page's ``Origin``. The returned ingress URL contains no
    credential. The caller must retain cookies
    (``credentials: include``); third-party iframe deployments require HTTPS and
    browser support for partitioned cookies.
    """
    return await create_app_backend_session(request, response, extension_name, config)


@app_backend_bridge_router.delete(
    "/app-backends/{extension_name}/session",
    status_code=204,
    dependencies=[Depends(check_api_credential)],
    responses={
        204: {"description": "Browser session revoked and cookie cleared"},
        **error_responses(
            {
                Unauthenticated: "Missing or invalid credential",
                Forbidden: "Origin is not allowed",
            }
        ),
    },
)
async def delete_app_backend_session_endpoint(
    extension_name: AppBackendNamePath,
    request: Request,
    response: Response,
    config: Config = Depends(get_config),
) -> Response:
    """Revoke the current app-scoped browser session."""
    await delete_app_backend_session(request, response, extension_name, config)
    response.status_code = 204
    return response


# The root routes have no ``{path}`` segment, so they take no ``path`` argument:
# FastAPI would bind it from a ``?path=`` query parameter instead.
@app_backend_bridge_router.api_route(
    "/app-backends/{extension_name}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
    include_in_schema=False,
)
async def proxy_app_backend_http_root_endpoint(
    extension_name: AppBackendNamePath,
    request: Request,
    config: Config = Depends(get_config),
) -> Response:
    return await proxy_app_backend_http(request, extension_name, "", config)


@app_backend_bridge_router.api_route(
    "/app-backends/{extension_name}/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
    include_in_schema=False,
)
async def proxy_app_backend_http_endpoint(
    extension_name: AppBackendNamePath,
    request: Request,
    path: str,
    config: Config = Depends(get_config),
) -> Response:
    return await proxy_app_backend_http(request, extension_name, path, config)


@app_backend_bridge_router.websocket("/app-backends/{extension_name}")
async def proxy_app_backend_websocket_root_endpoint(
    extension_name: AppBackendNamePath,
    websocket: WebSocket,
    config: Config = Depends(get_config),
) -> None:
    await proxy_app_backend_websocket(websocket, extension_name, "", config)


@app_backend_bridge_router.websocket("/app-backends/{extension_name}/{path:path}")
async def proxy_app_backend_websocket_endpoint(
    extension_name: AppBackendNamePath,
    websocket: WebSocket,
    path: str,
    config: Config = Depends(get_config),
) -> None:
    await proxy_app_backend_websocket(websocket, extension_name, path, config)
