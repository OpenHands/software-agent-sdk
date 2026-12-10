"""Tool router for OpenHands SDK."""

import asyncio

from fastapi import APIRouter, Depends
from pydantic import BaseModel

# The intelligent interface's Second opinion role gives new conversations
# ask_oracle.
import openhands.tools.ask_oracle  # noqa: E402, F401

# Same for ask_user, which the ask_user feature gives to new conversations.
import openhands.tools.ask_user  # noqa: E402, F401

# Registered only in the agent-server: these tools need a server to start a
# conversation on or to read the project from, so they are deliberately absent from
# get_default_tools().
import openhands.tools.child_conversation  # noqa: E402, F401

# Mention tools read this server's conversations, so they live here too.
import openhands.tools.conversation_mentions  # noqa: E402, F401

# Reactions and message edits work in any conversation; registering them here
# makes them available to agents this server runs.
import openhands.tools.message_edit  # noqa: E402, F401
import openhands.tools.project  # noqa: E402, F401
import openhands.tools.reaction  # noqa: E402, F401
from openhands.agent_server.config import Config
from openhands.agent_server.dependencies import get_config
from openhands.agent_server.launch import (
    can_probe_tools,
    configured_browser_available,
)
from openhands.sdk.tool import BROWSER_TOOL_NAME
from openhands.sdk.tool.registry import (
    ToolCatalogEntry,
    list_registered_tools,
    list_tool_catalog,
)
from openhands.tools.preset.default import (
    register_builtins_agents,
    register_default_tools,
)
from openhands.tools.preset.gemini import register_gemini_tools
from openhands.tools.preset.planning import register_planning_tools


tool_router = APIRouter(prefix="/tools", tags=["Tools"])
register_default_tools(enable_browser=True)
register_builtins_agents(enable_browser=True)
register_gemini_tools(enable_browser=True)
register_planning_tools()


# Tool listing
@tool_router.get("/")
async def list_available_tools() -> list[str]:
    """List all available tools."""
    tools = list_registered_tools()
    return tools


class ToolCatalogResponse(BaseModel):
    tools: list[ToolCatalogEntry]


@tool_router.get("/catalog")
async def get_tool_catalog(
    config: Config = Depends(get_config),
) -> ToolCatalogResponse:
    """List the tools this server offers for configuring an agent.

    Clients offer the ``user_selectable`` entries; ``usable`` says whether the
    runtime conversations run in can run the tool.
    """
    entries = await asyncio.to_thread(
        list_tool_catalog, check_usable=can_probe_tools(config)
    )
    browser = configured_browser_available(config)
    if browser is not None:
        entries = [
            entry.model_copy(update={"usable": browser})
            if entry.name == BROWSER_TOOL_NAME
            else entry
            for entry in entries
        ]
    return ToolCatalogResponse(tools=entries)
