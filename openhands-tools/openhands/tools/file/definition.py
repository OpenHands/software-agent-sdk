"""Flat, single-purpose file toolset (read, edit, write, glob, grep).

Provides dedicated file tools as an alternative to the polymorphic
``file_editor`` tool. Each operation has a small, non-polymorphic schema with
no ``command`` discriminator or conditional parameter groups.
"""

from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from pydantic import Field, PrivateAttr
from rich.text import Text

from openhands.sdk.tool import (
    Action,
    DeclaredResources,
    Observation,
    ToolAnnotations,
    ToolDefinition,
    register_tool,
)
from openhands.sdk.utils.path import is_host_absolute_path
from openhands.tools.file_editor.utils.diff import visualize_diff


if TYPE_CHECKING:
    from openhands.sdk.conversation.state import ConversationState


DEFAULT_READ_LINE_LIMIT = 2000
DEFAULT_READ_DIR_LIMIT = 200
MAX_READ_LINE_LENGTH = 2000
MAX_READ_BYTES = 50 * 1024
MAX_FILE_SIZE_BYTES = 10 * 1024 * 1024
MAX_DIFF_OLD_CONTENT_BYTES = 1024 * 1024


def resolve_file_path(workspace_root: Path, raw_path: str) -> Path:
    """Resolve ``raw_path`` against ``workspace_root`` using host-native rules.

    Rejects empty paths and Windows drive-letter paths on POSIX hosts so local
    writes never silently create files named like ``C:\\foo``.
    """
    if not raw_path or not raw_path.strip():
        raise ValueError("Path must be a non-empty string.")
    if is_host_absolute_path(raw_path):
        return Path(raw_path).resolve()
    if len(raw_path) >= 2 and raw_path[0].isalpha() and raw_path[1] == ":":
        raise ValueError(
            f"Path '{raw_path}' uses a Windows drive prefix that is not valid "
            "on this host."
        )
    return (workspace_root / raw_path).resolve()


def _declared_file_resource(
    meta: dict[str, object] | None, raw_path: str
) -> DeclaredResources:
    """Lock on the resolved target path; defer invalid paths to the executor."""
    assert meta is not None, "workspace_root required to resolve relative paths"
    workspace_root = Path(str(meta["workspace_root"]))
    try:
        resolved = resolve_file_path(workspace_root, raw_path)
    except ValueError:
        return DeclaredResources(keys=(), declared=True)
    return DeclaredResources(keys=(f"file:{resolved}",), declared=True)


class FlatFileReadAction(Action):
    """Schema for reading a file or listing a directory."""

    path: str = Field(
        description=(
            "Path to the file or directory to read (absolute or relative to the "
            "current working directory)."
        )
    )
    offset: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Optional 1-based line number (for files) or entry index (for "
            "directories) to start reading from."
        ),
    )
    limit: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Optional maximum number of lines (default 2000) or directory "
            "entries (default 200) to return."
        ),
    )


class FlatFileReadObservation(Observation):
    """Observation from reading a file or listing a directory."""

    path: str | None = Field(
        default=None, description="The resolved path that was read."
    )
    is_directory: bool = Field(
        default=False, description="Whether the target path was a directory."
    )
    total_lines: int | None = Field(
        default=None,
        description="Total lines in the file (or total entries in the directory).",
    )
    lines_shown: tuple[int, int] | None = Field(
        default=None,
        description="1-based inclusive range (start, end) of lines/entries shown.",
    )
    is_truncated: bool = Field(
        default=False,
        description="Whether additional lines or entries remain beyond this slice.",
    )

    @property
    def visualize(self) -> Text:
        """Return Rich Text representation of this observation."""
        if self.is_error:
            return super().visualize

        text = Text()
        icon = "📁 " if self.is_directory else "📄 "
        label = "Directory" if self.is_directory else "Read"
        text.append(icon, style="blue bold")
        text.append(f"{label}: {self.path}\n", style="blue")
        if self.is_truncated and self.lines_shown and self.total_lines is not None:
            start, end = self.lines_shown
            unit = "entries" if self.is_directory else "lines"
            text.append(
                f"Showing {unit} {start}-{end} of {self.total_lines}\n",
                style="yellow",
            )
        text.append(self.text)
        return text


class FlatFileEditAction(Action):
    """Schema for targeted exact string replacement inside an existing file."""

    path: str = Field(
        description=(
            "Path to the file to edit (absolute or relative to the current "
            "working directory)."
        )
    )
    old_string: str = Field(
        description=(
            "Exact text to find in the file, including indentation and "
            "whitespace. Must be non-empty."
        )
    )
    new_string: str = Field(
        description="Replacement text (must differ from old_string)."
    )
    replace_all: bool = Field(
        default=False,
        description=(
            "If true, replace every occurrence of old_string. When false "
            "(default), old_string must match exactly once."
        ),
    )


class FlatFileEditObservation(Observation):
    """Observation from editing an existing file."""

    path: str | None = Field(
        default=None, description="The resolved path that was edited."
    )
    replacements_made: int = Field(
        default=0, description="Number of occurrences replaced."
    )
    old_content: str | None = Field(
        default=None, description="File content before the edit."
    )
    new_content: str | None = Field(
        default=None, description="File content after the edit."
    )

    _diff_cache: Text | None = PrivateAttr(default=None)

    @property
    def visualize(self) -> Text:
        """Return Rich Text diff visualization for successful edits."""
        if self.is_error:
            return super().visualize

        text = Text()
        if self.path:
            text.append("✏️  ", style="yellow bold")
            text.append(
                f"Edited: {self.path} ({self.replacements_made} replacement(s))\n",
                style="yellow",
            )
            if self.old_content is not None and self.new_content is not None:
                if self._diff_cache is None:
                    self._diff_cache = visualize_diff(
                        self.path,
                        self.old_content,
                        self.new_content,
                        n_context_lines=2,
                        change_applied=True,
                    )
                text.append(self._diff_cache)
        return text


class FlatFileWriteAction(Action):
    """Schema for creating or overwriting a file with complete content."""

    path: str = Field(
        description=(
            "Path to the file to create or overwrite (absolute or relative to "
            "the current working directory)."
        )
    )
    content: str = Field(description="Complete content to write to the file.")


class FlatFileWriteObservation(Observation):
    """Observation from creating or overwriting a file."""

    path: str | None = Field(
        default=None, description="The resolved path that was written."
    )
    is_new_file: bool = Field(
        default=False, description="Whether a new file was created."
    )
    old_content: str | None = Field(
        default=None, description="Previous content of the file if it existed."
    )
    new_content: str | None = Field(
        default=None, description="New content written to the file."
    )

    _diff_cache: Text | None = PrivateAttr(default=None)

    @property
    def visualize(self) -> Text:
        """Return Rich Text visualization for file creation or overwrite."""
        if self.is_error:
            return super().visualize

        text = Text()
        if self.path:
            if self.is_new_file:
                text.append("✨ ", style="green bold")
                text.append(f"Created: {self.path}\n", style="green")
            else:
                text.append("✏️  ", style="yellow bold")
                text.append(f"Updated: {self.path}\n", style="yellow")
            if self.old_content is not None and self.new_content is not None:
                if self._diff_cache is None:
                    self._diff_cache = visualize_diff(
                        self.path,
                        self.old_content,
                        self.new_content,
                        n_context_lines=2,
                        change_applied=True,
                    )
                text.append(self._diff_cache)
        return text


READ_TOOL_DESCRIPTION = """Read a file or list a directory from the local filesystem.

* For text files, returns 1-based line-numbered content (default up to 2000 lines or 50 KB per call).
* For directories, returns sorted entry names (directories end with `/`, default up to 200 entries).
* Use `offset` (1-based) and `limit` to paginate through large files or directories.
* Always read a file before editing it so you have the exact text and indentation.
"""  # noqa: E501

EDIT_TOOL_DESCRIPTION = """Perform exact string replacement in an existing file.

* `old_string` must match the file text exactly, including whitespace and indentation.
* When `replace_all` is false (default), `old_string` must appear exactly once; include 3-5 lines of surrounding context to make it unique.
* Set `replace_all=true` to replace every occurrence in the file (e.g. renaming a symbol).
* Use `write` instead to create a new file or replace an entire file.
* When making multiple independent edits, prefer batching tool calls in one message.
"""  # noqa: E501

WRITE_TOOL_DESCRIPTION = """Create a new file or overwrite an existing file with complete content.

* Creates missing parent directories automatically.
* Replaces the entire file if it already exists.
* Prefer `edit` for targeted changes to existing files.
"""  # noqa: E501


class FlatFileReadTool(ToolDefinition[FlatFileReadAction, FlatFileReadObservation]):
    """Flat tool for reading files and listing directories."""

    name: ClassVar[str] = "read"
    user_selectable: ClassVar[bool] = False

    def declared_resources(self, action: Action) -> DeclaredResources:
        assert isinstance(action, FlatFileReadAction)
        return _declared_file_resource(self.meta, action.path)

    @classmethod
    def create(
        cls,
        conv_state: "ConversationState",
    ) -> Sequence["FlatFileReadTool"]:
        from openhands.tools.file.impl import FlatFileReadExecutor

        working_dir = conv_state.workspace.working_dir
        vision_enabled = conv_state.agent.llm.vision_is_active()
        executor = FlatFileReadExecutor(
            workspace_root=working_dir,
            vision_enabled=vision_enabled,
        )

        description = READ_TOOL_DESCRIPTION
        if vision_enabled:
            description += (
                "* Image files (.png, .jpg, .jpeg, .gif, .webp, .bmp) are "
                "returned as image content.\n"
            )
        enhanced_description = (
            f"{description}\n"
            f"Your current working directory is: {working_dir}\n"
            "Paths may be absolute or relative to this directory."
        )

        return [
            cls(
                action_type=FlatFileReadAction,
                observation_type=FlatFileReadObservation,
                description=enhanced_description,
                annotations=ToolAnnotations(
                    title="read",
                    readOnlyHint=True,
                    destructiveHint=False,
                    idempotentHint=True,
                    openWorldHint=False,
                ),
                executor=executor,
                meta={"workspace_root": working_dir},
            )
        ]


class FlatFileEditTool(ToolDefinition[FlatFileEditAction, FlatFileEditObservation]):
    """Flat tool for targeted string replacement in an existing file."""

    name: ClassVar[str] = "edit"
    user_selectable: ClassVar[bool] = False

    def declared_resources(self, action: Action) -> DeclaredResources:
        assert isinstance(action, FlatFileEditAction)
        return _declared_file_resource(self.meta, action.path)

    @classmethod
    def create(
        cls,
        conv_state: "ConversationState",
    ) -> Sequence["FlatFileEditTool"]:
        from openhands.tools.file.impl import FlatFileEditExecutor

        working_dir = conv_state.workspace.working_dir
        executor = FlatFileEditExecutor(workspace_root=working_dir)
        enhanced_description = (
            f"{EDIT_TOOL_DESCRIPTION}\n"
            f"Your current working directory is: {working_dir}\n"
            "Paths may be absolute or relative to this directory."
        )

        return [
            cls(
                action_type=FlatFileEditAction,
                observation_type=FlatFileEditObservation,
                description=enhanced_description,
                annotations=ToolAnnotations(
                    title="edit",
                    readOnlyHint=False,
                    destructiveHint=True,
                    idempotentHint=False,
                    openWorldHint=False,
                ),
                executor=executor,
                meta={"workspace_root": working_dir},
            )
        ]


class FlatFileWriteTool(ToolDefinition[FlatFileWriteAction, FlatFileWriteObservation]):
    """Flat tool for creating or overwriting complete files."""

    name: ClassVar[str] = "write"
    user_selectable: ClassVar[bool] = False

    def declared_resources(self, action: Action) -> DeclaredResources:
        assert isinstance(action, FlatFileWriteAction)
        return _declared_file_resource(self.meta, action.path)

    @classmethod
    def create(
        cls,
        conv_state: "ConversationState",
    ) -> Sequence["FlatFileWriteTool"]:
        from openhands.tools.file.impl import FlatFileWriteExecutor

        working_dir = conv_state.workspace.working_dir
        executor = FlatFileWriteExecutor(workspace_root=working_dir)
        enhanced_description = (
            f"{WRITE_TOOL_DESCRIPTION}\n"
            f"Your current working directory is: {working_dir}\n"
            "Paths may be absolute or relative to this directory."
        )

        return [
            cls(
                action_type=FlatFileWriteAction,
                observation_type=FlatFileWriteObservation,
                description=enhanced_description,
                annotations=ToolAnnotations(
                    title="write",
                    readOnlyHint=False,
                    destructiveHint=True,
                    idempotentHint=False,
                    openWorldHint=False,
                ),
                executor=executor,
                meta={"workspace_root": working_dir},
            )
        ]


class FileToolSet(ToolDefinition[FlatFileReadAction, FlatFileReadObservation]):
    """Flat, single-purpose file toolset.

    Expands to dedicated ``read``, ``edit``, and ``write`` tools (plus ``glob``
    and ``grep`` when ``include_search=True``) as a drop-in alternative to the
    polymorphic ``FileEditorTool``.

    Usage:
        from openhands.tools.file import FileToolSet

        agent = Agent(
            llm=llm,
            tools=[
                Tool(name=TerminalTool.name),
                Tool(name=FileToolSet.name),
                Tool(name=TaskTrackerTool.name),
            ],
        )
    """

    catalog_description: ClassVar[str] = (
        "Read, edit, write, and search files with flat, single-purpose tools."
    )

    @classmethod
    def create(
        cls,
        conv_state: "ConversationState",
        include_search: bool = True,
    ) -> list[ToolDefinition]:
        """Create the flat file tools for the conversation workspace.

        Args:
            conv_state: Conversation state providing workspace and LLM info.
            include_search: Whether to also include ``glob`` and ``grep`` tools.
        """
        tools: list[ToolDefinition] = []
        tools.extend(FlatFileReadTool.create(conv_state))
        tools.extend(FlatFileEditTool.create(conv_state))
        tools.extend(FlatFileWriteTool.create(conv_state))

        if include_search:
            from openhands.tools.glob import GlobTool
            from openhands.tools.grep import GrepTool

            tools.extend(GlobTool.create(conv_state))
            tools.extend(GrepTool.create(conv_state))

        return tools


register_tool(FileToolSet.name, FileToolSet)
