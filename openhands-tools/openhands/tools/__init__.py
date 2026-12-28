"""Runtime tools package.

This is the primary import surface for the published ``openhands-tools``
distribution.

Most tool implementations live in explicit submodules (e.g.
``openhands.tools.terminal``). However, we also provide a small set of
convenience re-exports here for the most common tools and presets.

The curated public surface is tracked via ``__all__`` so CI can detect breaking
changes.

Note: BrowserToolSet is intentionally NOT re-exported here to avoid forcing
downstream consumers (e.g., OpenHands-CLI) to bundle the browser-use package
and its heavy dependencies. Users who need browser tools should import directly
from ``openhands.tools.browser_use``.
"""

from importlib.metadata import PackageNotFoundError, version

from openhands.tools.ask_oracle import AskOracleTool

# Register legacy event kinds even when callers only import current tools.
from openhands.tools.delegate import (
    definition as _legacy_delegate_definition,  # noqa: F401
)
from openhands.tools.file import FileToolSet
from openhands.tools.file_editor import FileEditorTool
from openhands.tools.preset.default import (
    get_default_agent,
    get_default_tools,
    register_builtins_agents,
    register_default_tools,
)
from openhands.tools.task import DelegationVisualizer, TaskToolSet
from openhands.tools.task_tracker import TaskTrackerTool
from openhands.tools.terminal import TerminalTool
from openhands.tools.workflow import WorkflowToolSet


try:
    __version__ = version("openhands-tools")
except PackageNotFoundError:
    __version__ = "0.0.0"  # fallback for editable/unbuilt environments


__all__ = [
    "__version__",
    "AskOracleTool",
    "DelegationVisualizer",
    "FileEditorTool",
    "FileToolSet",
    "TaskToolSet",
    "TaskTrackerTool",
    "TerminalTool",
    "WorkflowToolSet",
    "get_default_agent",
    "get_default_tools",
    "register_default_tools",
    "register_builtins_agents",
]
