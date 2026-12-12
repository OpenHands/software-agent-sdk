"""Flat file-toolset preset configuration for OpenHands agents.

This preset replaces the polymorphic ``file_editor`` tool with ``FileToolSet``
(dedicated ``read``, ``edit``, ``write``, ``glob``, and ``grep`` tools).
"""

from openhands.sdk import Agent
from openhands.sdk.context.condenser import default_condenser
from openhands.sdk.context.condenser.base import CondenserBase
from openhands.sdk.llm.llm import LLM
from openhands.sdk.logger import get_logger
from openhands.sdk.tool import Tool


logger = get_logger(__name__)


def register_flat_file_tools(enable_browser: bool = True) -> None:
    """Register the flat file-toolset preset tools."""
    from openhands.tools.file import FileToolSet
    from openhands.tools.task_tracker import TaskTrackerTool
    from openhands.tools.terminal import TerminalTool

    logger.debug(f"Tool: {TerminalTool.name} registered.")
    logger.debug(f"Tool: {FileToolSet.name} registered.")
    logger.debug(f"Tool: {TaskTrackerTool.name} registered.")

    if enable_browser:
        from openhands.tools.browser_use import BrowserToolSet

        logger.debug(f"Tool: {BrowserToolSet.name} registered.")


def get_flat_file_tools(
    enable_browser: bool = True,
    enable_sub_agents: bool = False,
) -> list[Tool]:
    """Get tool specs using ``FileToolSet`` instead of ``FileEditorTool``.

    Args:
        enable_browser: Whether to include browser tools.
        enable_sub_agents: Whether to include ``TaskToolSet`` for sub-agent
            delegation.
    """
    register_flat_file_tools(enable_browser=enable_browser)

    from openhands.tools.file import FileToolSet
    from openhands.tools.task_tracker import TaskTrackerTool
    from openhands.tools.terminal import TerminalTool

    tools = [
        Tool(name=TerminalTool.name),
        Tool(name=FileToolSet.name),
        Tool(name=TaskTrackerTool.name),
    ]
    if enable_browser:
        from openhands.tools.browser_use import BrowserToolSet

        tools.append(Tool(name=BrowserToolSet.name))
    if enable_sub_agents:
        from openhands.tools.task import TaskToolSet

        tools.append(Tool(name=TaskToolSet.name))
    return tools


def get_flat_file_condenser(llm: LLM) -> CondenserBase:
    """Get the default condenser for the flat file preset."""
    return default_condenser(llm)


def get_flat_file_agent(
    llm: LLM,
    cli_mode: bool = False,
) -> Agent:
    """Get an agent configured with the flat file toolset."""
    tools = get_flat_file_tools(enable_browser=not cli_mode)
    return Agent(
        llm=llm,
        tools=tools,
        system_prompt_kwargs={"cli_mode": cli_mode},
        condenser=get_flat_file_condenser(
            llm=llm.model_copy(update={"usage_id": "condenser"})
        ),
    )
