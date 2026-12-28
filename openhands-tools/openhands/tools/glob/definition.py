"""Glob tool implementation for fast file pattern matching."""

import os
from collections.abc import Sequence
from typing import TYPE_CHECKING, ClassVar

from pydantic import Field

from openhands.sdk.tool import (
    Action,
    DeclaredResources,
    Observation,
    ToolAnnotations,
    ToolDefinition,
    register_tool,
)


if TYPE_CHECKING:
    from openhands.sdk.conversation.state import ConversationState


class GlobAction(Action):
    """Schema for glob pattern matching operations."""

    pattern: str = Field(
        description='The glob pattern to match files (e.g., "**/*.js", "src/**/*.ts")'
    )
    path: str | None = Field(
        default=None,
        description=(
            "The directory (absolute path) to search in. "
            "Defaults to the current working directory."
        ),
    )
    offset: int = Field(
        default=0,
        ge=0,
        description="Start at this match. Use next_offset from the preceding page.",
    )


class GlobObservation(Observation):
    """Observation from glob pattern matching operations."""

    files: list[str] = Field(
        description="List of matching file paths sorted by modification time"
    )
    pattern: str = Field(description="The glob pattern that was used")
    search_path: str = Field(description="The directory that was searched")
    truncated: bool = Field(
        default=False, description="Whether results were truncated to 100 files"
    )
    next_offset: int | None = Field(
        default=None, description="Offset of the next page, if any matches remain"
    )


TOOL_DESCRIPTION = """Fast file pattern matching tool.
* Supports glob patterns like "**/*.js" or "src/**/*.ts"
* Use this tool when you need to find files by name patterns
* Returns matching file paths sorted by modification time
* Returns up to 100 results per page. Use next_offset as offset with the same pattern and path to continue.

Examples:
- Find all JavaScript files: "**/*.js"
- Find TypeScript files in src: "src/**/*.ts"
- Find Python test files: "**/test_*.py"
- Find configuration files: "**/*.{json,yaml,yml,toml}"
"""  # noqa


class GlobTool(ToolDefinition[GlobAction, GlobObservation]):
    """A ToolDefinition subclass that automatically initializes a GlobExecutor."""

    catalog_description: ClassVar[str] = "Find files by name pattern, such as **/*.ts."

    def declared_resources(self, action: Action) -> DeclaredResources:
        """Declare resource usage based on the active backend.

        With ripgrep, each call spawns an independent subprocess — safe for
        lock-free parallel execution. The Python fallback uses process-global
        os.chdir(), so concurrent calls must be serialized via the tool-wide mutex.
        """
        if not isinstance(action, GlobAction):
            raise TypeError(f"Expected GlobAction, got {type(action).__name__}")
        # Import here to avoid circular imports (definition ↔ impl)
        from openhands.tools.glob.impl import GlobExecutor

        if isinstance(self.executor, GlobExecutor) and self.executor.is_parallel_safe():
            return DeclaredResources(keys=(), declared=True)
        return DeclaredResources(keys=(), declared=False)

    @classmethod
    def create(
        cls,
        conv_state: "ConversationState",
    ) -> Sequence["GlobTool"]:
        """Initialize GlobTool with a GlobExecutor.

        Args:
            conv_state: Conversation state to get working directory from.
                         If provided, working_dir will be taken from
                         conv_state.workspace
        """
        # Import here to avoid circular imports
        from openhands.tools.glob.impl import GlobExecutor

        working_dir = conv_state.workspace.working_dir
        if not os.path.isdir(working_dir):
            raise ValueError(f"working_dir '{working_dir}' is not a valid directory")

        # Initialize the executor
        executor = GlobExecutor(working_dir=working_dir)

        # Add working directory information to the tool description
        enhanced_description = (
            f"{TOOL_DESCRIPTION}\n\n"
            f"Your current working directory is: {working_dir}\n"
            f"When searching for files, patterns are relative to this directory."
        )

        # Initialize the parent ToolDefinition with the executor
        return [
            cls(
                description=enhanced_description,
                action_type=GlobAction,
                observation_type=GlobObservation,
                annotations=ToolAnnotations(
                    title="glob",
                    readOnlyHint=True,
                    destructiveHint=False,
                    idempotentHint=True,
                    openWorldHint=False,
                ),
                executor=executor,
            )
        ]


# Automatically register the tool when this module is imported
register_tool(GlobTool.name, GlobTool)
