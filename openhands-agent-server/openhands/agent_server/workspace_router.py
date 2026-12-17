"""Static webserver for a conversation's workspace.

Exposes the contents of a conversation's workspace directory at
``/conversations/{conversation_id}/workspace/{file_path:path}``.  When the
``api_router`` mounts this router under the ``/api`` prefix, the public URL
becomes ``/api/conversations/{conversation_id}/workspace/...``.

Behaves like a plain static file server:
- A request for a file returns that file with an inferred ``Content-Type``.
- A request that resolves to a directory serves ``index.html`` if present,
  otherwise returns 404.
- Path traversal outside of the workspace is rejected.
- Only files inside the server's workspace root are served.
"""

import asyncio
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse

from openhands.agent_server.access import reads
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import get_conversation_service
from openhands.agent_server.errors import error_responses
from openhands.agent_server.file_access import (
    CONVERSATION_OUTSIDE_WORKSPACE,
    OUTSIDE_WORKSPACE,
    FileAccessPolicy,
    file_access_policy,
)
from openhands.agent_server.server_context import ServerContext, get_server_context
from openhands.sdk.errors import Forbidden, Invalid, NotFound
from openhands.sdk.logger import get_logger
from openhands.sdk.workspace import LocalWorkspace


logger = get_logger(__name__)

workspace_router = APIRouter(prefix="/conversations", tags=["Workspace"])


def conversation_workspace_url_path(conversation_id: UUID | str) -> str:
    """Return the relative URL prefix that serves a conversation's workspace.

    The returned path always ends with a trailing slash so callers can
    join it directly with relative file paths.
    """
    return f"/api/conversations/{conversation_id}/workspace/"


async def _resolve_workspace_dir(
    conversation_id: UUID,
    conversation_service: ConversationService,
) -> Path:
    # The saved record names the folder: serving a file never wakes anything.
    conversation = await conversation_service.get_conversation(conversation_id)
    if conversation is None:
        raise NotFound(f"Conversation not found: {conversation_id}")
    workspace = conversation.workspace
    if not isinstance(workspace, LocalWorkspace):
        raise NotFound("Conversation workspace is not local; cannot be served")
    workspace_dir = await asyncio.to_thread(Path(workspace.working_dir).resolve)
    if not await asyncio.to_thread(workspace_dir.is_dir):
        raise NotFound("Workspace directory does not exist")
    return workspace_dir


def _resolve_target(workspace_dir: Path, file_path: str) -> Path:
    """Resolve ``file_path`` under ``workspace_dir`` safely.

    Rejects any path that escapes ``workspace_dir`` after resolution.
    """
    candidate = (workspace_dir / file_path).resolve()
    if candidate != workspace_dir and not candidate.is_relative_to(workspace_dir):
        raise Invalid("Path is outside the workspace")
    return candidate


def _serve_path(
    workspace_dir: Path, file_path: str, policy: FileAccessPolicy
) -> FileResponse:
    # A conversation may run outside the workspace root; say so in words.
    try:
        policy.check(workspace_dir)
    except Forbidden as e:
        if e.detail == OUTSIDE_WORKSPACE:
            raise Forbidden(CONVERSATION_OUTSIDE_WORKSPACE) from e
        raise
    target = _resolve_target(workspace_dir, file_path)

    if target.is_dir():
        # Re-check containment: ``index.html`` may itself be a symlink.
        target = _resolve_target(
            workspace_dir, str(target.relative_to(workspace_dir) / "index.html")
        )
        if not target.is_file():
            raise NotFound("No index.html in directory")
    elif not target.is_file():
        raise NotFound("File not found")
    policy.check(target)
    return FileResponse(path=target)


@workspace_router.get(
    "/{conversation_id}/workspace",
    responses=error_responses(
        {
            NotFound: "File or conversation not found",
            Forbidden: "Workspace or file outside the workspace root",
        }
    ),
)
@reads
async def serve_workspace_root(
    conversation_id: UUID,
    conversation_service: ConversationService = Depends(get_conversation_service),
    context: ServerContext = Depends(get_server_context),
) -> FileResponse:
    """Serve ``index.html`` from the conversation's workspace root."""
    workspace_dir = await _resolve_workspace_dir(conversation_id, conversation_service)
    return _serve_path(workspace_dir, "", file_access_policy(context))


@workspace_router.get(
    "/{conversation_id}/workspace/{file_path:path}",
    responses=error_responses(
        {
            NotFound: "File or conversation not found",
            Forbidden: "Workspace or file outside the workspace root",
        }
    ),
)
@reads
async def serve_workspace_file(
    conversation_id: UUID,
    file_path: str,
    conversation_service: ConversationService = Depends(get_conversation_service),
    context: ServerContext = Depends(get_server_context),
) -> FileResponse:
    """Serve a file (or directory ``index.html``) from the workspace."""
    workspace_dir = await _resolve_workspace_dir(conversation_id, conversation_service)
    return _serve_path(workspace_dir, file_path, file_access_policy(context))
