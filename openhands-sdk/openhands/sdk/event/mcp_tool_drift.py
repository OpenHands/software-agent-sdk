from typing import Literal

from pydantic import Field
from rich.text import Text

from openhands.sdk.event.base import Event
from openhands.sdk.event.types import SourceType


class MCPToolDriftEvent(Event):
    """An MCP tool's definition differs from the one that was pinned.

    Emitted once per change for servers whose ``tool_pinning`` is ``warn`` or
    ``quarantine``. It names the changed fields but not their content.

    This event is not sent to the LLM.
    """

    source: SourceType = "environment"

    server: str = Field(description="Name of the MCP server the tool belongs to.")
    tool: str = Field(
        description="The tool's name on its server, without any server prefix."
    )
    status: Literal["drifted", "quarantined"] = Field(
        description="'drifted': the agent can still use the tool. 'quarantined': "
        "the tool is withheld from the agent until it is approved."
    )
    changed_fields: list[str] = Field(
        description="Fields that differ from the pinned definition, such as "
        "'description' or 'input_schema'."
    )

    @property
    def visualize(self) -> Text:
        text = Text()
        text.append("MCP Tool Changed\n", style="bold")
        text.append(f"server={self.server} tool={self.tool} status={self.status}\n")
        text.append(f"changed: {', '.join(self.changed_fields)}\n")
        return text
