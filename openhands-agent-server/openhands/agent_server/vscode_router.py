"""VSCode router for agent server API endpoints."""

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from openhands.agent_server.access import reads
from openhands.agent_server.dependencies import get_vscode_service
from openhands.agent_server.vscode_service import VSCodeService
from openhands.sdk.errors import OperationFailed, Unavailable
from openhands.sdk.logger import get_logger


logger = get_logger(__name__)

vscode_router = APIRouter(prefix="/vscode", tags=["VSCode"])


class VSCodeUrlResponse(BaseModel):
    """Response model for VSCode URL."""

    url: str | None


# Not @reads: the URL carries the VSCode connection token.
@vscode_router.get("/url", response_model=VSCodeUrlResponse)
async def get_vscode_url(
    base_url: str | None = None,
    workspace_dir: str = "workspace",
    vscode_service: VSCodeService | None = Depends(get_vscode_service),
) -> VSCodeUrlResponse:
    """Get the VSCode URL with authentication token.

    Args:
        base_url: Base URL for the VSCode server. When omitted, the URL is
            built from the actually configured VSCode port
            (``http://localhost:{vscode_port}``), so callers that don't know
            the deployment topology get a URL that matches where the server
            really binds instead of a hardcoded ``:8001``.
        workspace_dir: Path to workspace directory

    Returns:
        VSCode URL with token if available, None otherwise
    """
    if vscode_service is None:
        raise Unavailable(
            "VSCode is disabled in configuration. Set enable_vscode=true to enable."
        )

    try:
        url = vscode_service.get_vscode_url(base_url, workspace_dir)
        return VSCodeUrlResponse(url=url)
    except Exception as e:
        logger.error(f"Error getting VSCode URL: {e}")
        raise OperationFailed("Failed to get VSCode URL")


@vscode_router.get("/status")
@reads
async def get_vscode_status(
    vscode_service: VSCodeService | None = Depends(get_vscode_service),
) -> dict[str, bool | str]:
    """Get the VSCode server status.

    Returns:
        Dictionary with running status and enabled status
    """
    if vscode_service is None:
        return {
            "running": False,
            "enabled": False,
            "message": "VSCode is disabled in configuration",
        }

    try:
        return {"running": vscode_service.is_running(), "enabled": True}
    except Exception as e:
        logger.error(f"Error getting VSCode status: {e}")
        raise OperationFailed("Failed to get VSCode status")
