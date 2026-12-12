"""Flat file-toolset preset configuration for OpenHands agents.

This preset replaces the polymorphic ``file_editor`` tool with ``FileToolSet``
(dedicated ``read``, ``edit``, ``write``, ``glob``, and ``grep`` tools).
"""

from pathlib import Path
from typing import Any

from openhands.sdk import Agent
from openhands.sdk.agent.model_defaults import CONCISE_FLAT_FILE_PROMPT
from openhands.sdk.context.condenser import default_condenser
from openhands.sdk.context.condenser.base import CondenserBase
from openhands.sdk.llm.llm import LLM
from openhands.sdk.logger import get_logger
from openhands.sdk.tool import Tool


logger = get_logger(__name__)

FLAT_FILE_SYSTEM_PROMPT_PATH = str(
    Path(__file__).resolve().parent / "prompts" / "flat_file_system_prompt.j2"
)


def register_flat_file_tools(
    enable_browser: bool = True,
    enable_task_tracker: bool = True,
) -> None:
    """Register the flat file-toolset preset tools."""
    from openhands.tools.file import FileToolSet
    from openhands.tools.terminal import TerminalTool

    logger.debug(f"Tool: {TerminalTool.name} registered.")
    logger.debug(f"Tool: {FileToolSet.name} registered.")

    if enable_task_tracker:
        from openhands.tools.task_tracker import TaskTrackerTool

        logger.debug(f"Tool: {TaskTrackerTool.name} registered.")

    if enable_browser:
        from openhands.tools.browser_use import BrowserToolSet

        logger.debug(f"Tool: {BrowserToolSet.name} registered.")


def get_flat_file_tools(
    enable_browser: bool = True,
    enable_sub_agents: bool = False,
    enable_task_tracker: bool = True,
) -> list[Tool]:
    """Get tool specs using ``FileToolSet`` instead of ``FileEditorTool``.

    Args:
        enable_browser: Whether to include browser tools.
        enable_sub_agents: Whether to include ``TaskToolSet`` for sub-agent
            delegation.
        enable_task_tracker: Whether to include ``TaskTrackerTool``.
    """
    register_flat_file_tools(
        enable_browser=enable_browser,
        enable_task_tracker=enable_task_tracker,
    )

    from openhands.tools.file import FileToolSet
    from openhands.tools.terminal import TerminalTool

    tools = [
        Tool(name=TerminalTool.name),
        Tool(name=FileToolSet.name),
    ]
    if enable_task_tracker:
        from openhands.tools.task_tracker import TaskTrackerTool

        tools.append(Tool(name=TaskTrackerTool.name))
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
    *,
    concise_prompt: bool = False,
    enable_task_tracker: bool = True,
    include_security_risk_prediction: bool = True,
    include_action_summary: bool = True,
    include_default_tools: list[str] | None = None,
    working_dir: str | None = None,
) -> Agent:
    """Get an agent configured with the flat file toolset.

    Args:
        llm: Language model for the agent and condenser.
        cli_mode: Disable browser tools and enable CLI prompt conventions.
        concise_prompt: Use the concise dedicated-file-tool system prompt
            (``CONCISE_FLAT_FILE_PROMPT`` / ``system_prompt_concise_flat_file.j2``)
            that encourages parallel read-only file tool calls over chained
            shell commands.
        enable_task_tracker: Whether to include ``task_tracker``.
        include_security_risk_prediction: Whether to inject the
            ``security_risk`` parameter into non-read-only tool schemas.
        include_action_summary: Whether to inject the SDK ``summary`` metadata
            parameter into tool schemas.
        include_default_tools: Optional override for built-in default tools
            (e.g. ``[]`` to omit ``finish`` / ``think``).
        working_dir: Optional working directory rendered into the concise
            system prompt when ``concise_prompt=True``.
    """
    tools = get_flat_file_tools(
        enable_browser=not cli_mode,
        enable_task_tracker=enable_task_tracker,
    )
    agent_kwargs: dict[str, Any] = {
        "include_security_risk_prediction": include_security_risk_prediction,
        "include_action_summary": include_action_summary,
    }
    if include_default_tools is not None:
        agent_kwargs["include_default_tools"] = include_default_tools

    prompt_kwargs: dict[str, Any] = {"cli_mode": cli_mode}
    if concise_prompt:
        agent_kwargs["system_prompt_filename"] = CONCISE_FLAT_FILE_PROMPT
        if working_dir is not None:
            prompt_kwargs["working_dir"] = working_dir

    return Agent(
        llm=llm,
        tools=tools,
        system_prompt_kwargs=prompt_kwargs,
        condenser=get_flat_file_condenser(
            llm=llm.model_copy(update={"usage_id": "condenser"})
        ),
        **agent_kwargs,
    )
