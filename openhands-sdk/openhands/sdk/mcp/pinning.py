"""Detect MCP tools whose definition changed after they were first seen."""

import hashlib
import json
import threading
from collections.abc import Collection, Mapping, Sequence
from typing import Any, Literal

import mcp.types
from pydantic import BaseModel, ConfigDict, Field

from openhands.sdk.logger import get_logger
from openhands.sdk.mcp.config import MCPToolPinning
from openhands.sdk.mcp.tool import MCPToolDefinition, MCPToolExecutor


logger = get_logger(__name__)


def _digest(value: object) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


class MCPToolFingerprint(BaseModel):
    """SHA-256 digests of one MCP tool definition; never the definition itself."""

    model_config = ConfigDict(frozen=True)

    overall: str = Field(description="Digest of all fingerprinted fields together.")
    fields: dict[str, str] = Field(description="Digest of each fingerprinted field.")

    @classmethod
    def of(cls, tool: mcp.types.Tool, name: str | None = None) -> "MCPToolFingerprint":
        """Fingerprint ``tool``, as if called ``name`` when that is given."""
        annotations = tool.annotations and tool.annotations.model_dump(
            mode="json", by_alias=True, exclude_none=True
        )
        # `_meta` and `icons` are left out on purpose: they do not change what
        # the tool does or what the model is told.
        definition: dict[str, Any] = {
            "name": name or tool.name,
            "title": tool.title,
            "description": tool.description,
            "input_schema": tool.input_schema,
            "output_schema": tool.output_schema,
            "annotations": annotations or None,
        }
        return cls(
            overall=_digest(definition),
            fields={key: _digest(value) for key, value in definition.items()},
        )

    def changed_fields(self, other: "MCPToolFingerprint") -> list[str]:
        """Names of the fields that differ between the two definitions."""
        return [
            name
            for name, digest in self.fields.items()
            if digest != other.fields.get(name)
        ]


class MCPToolPin(BaseModel):
    """The pinned definition of one MCP tool, and its unapproved change if any."""

    model_config = ConfigDict(frozen=True)

    baseline: MCPToolFingerprint = Field(
        description="First definition seen, or the last one approved."
    )
    drift: MCPToolFingerprint | None = Field(
        default=None,
        description="Latest definition that differs from the baseline, once reported.",
    )


MCPToolPins = dict[str, dict[str, MCPToolPin]]
"""Pins keyed by server name, then by the tool name the server uses."""


class MCPToolState(BaseModel):
    """Pinning state of one MCP tool, as shown to the user."""

    model_config = ConfigDict(frozen=True)

    server: str
    tool: str = Field(description="The tool's name on its server, without any prefix.")
    status: Literal["pinned", "drifted", "quarantined"]
    changed_fields: list[str] = Field(
        default_factory=list,
        description="Fields that differ from the pinned definition.",
    )


def _tool_state(
    server: str, tool: str, pin: MCPToolPin, pinning: MCPToolPinning
) -> MCPToolState:
    if pin.drift is None:
        return MCPToolState(server=server, tool=tool, status="pinned")
    return MCPToolState(
        server=server,
        tool=tool,
        status="quarantined" if pinning == "quarantine" else "drifted",
        changed_fields=pin.baseline.changed_fields(pin.drift),
    )


def _server_side(tool: MCPToolDefinition) -> MCPToolExecutor:
    assert isinstance(tool.executor, MCPToolExecutor)
    return tool.executor


class MCPToolPinner:
    """Screens a conversation's MCP tools against their pins.

    Tool updates arrive on an MCP client's event-loop thread, which a thread
    holding the conversation state lock may be waiting for. So this class has its
    own lock, never takes the state lock, and keeps what must be saved until
    :meth:`take_unsaved` is called.
    """

    def __init__(self, pins: Mapping[str, Mapping[str, MCPToolPin]]) -> None:
        # Hold it while applying screened tools to the agent, so an approval
        # cannot land between the two.
        self.lock = threading.RLock()
        self._pins: MCPToolPins = {name: dict(tools) for name, tools in pins.items()}
        self._withheld: dict[str, dict[str, MCPToolDefinition]] = {}
        self._unsaved = False
        self._new_drifts: list[MCPToolState] = []

    @property
    def unsaved(self) -> bool:
        return self._unsaved

    def pins(self) -> MCPToolPins:
        with self.lock:
            return {name: dict(tools) for name, tools in self._pins.items()}

    def take_unsaved(self) -> tuple[MCPToolPins, list[MCPToolState]] | None:
        """Pins to persist and drifts to report since the last call, if any."""
        with self.lock:
            if not self._unsaved:
                return None
            self._unsaved = False
            drifts, self._new_drifts = self._new_drifts, []
            return self.pins(), drifts

    def screen(
        self,
        server: str,
        pinning: MCPToolPinning,
        tools: Sequence[MCPToolDefinition],
        *,
        complete: bool,
    ) -> list[MCPToolDefinition]:
        """Pin new tools, record changed ones, and return those to offer.

        ``complete`` says that ``tools`` is all the server has, so a withheld
        tool missing from it is gone.
        """
        with self.lock:
            pins = self._pins.setdefault(server, {})
            withheld = {} if complete else dict(self._withheld.get(server, {}))
            offered: list[MCPToolDefinition] = []
            for tool in tools:
                name = _server_side(tool).server_tool_name
                fingerprint = MCPToolFingerprint.of(tool.mcp_tool, name)
                pin = self._update_pin(server, name, pins, fingerprint, pinning)
                if pin.drift is not None and pinning == "quarantine":
                    withheld[name] = tool
                else:
                    withheld.pop(name, None)
                    offered.append(tool)
            self._withheld[server] = withheld
            for tool in tools:
                _server_side(tool).client._withheld_tools = frozenset(withheld)
            return offered

    def _update_pin(
        self,
        server: str,
        name: str,
        pins: dict[str, MCPToolPin],
        fingerprint: MCPToolFingerprint,
        pinning: MCPToolPinning,
    ) -> MCPToolPin:
        old = pins.get(name)
        if old is None:
            new = MCPToolPin(baseline=fingerprint)
        elif fingerprint == old.baseline:
            new = MCPToolPin(baseline=old.baseline)
        else:
            new = MCPToolPin(baseline=old.baseline, drift=fingerprint)
        if new == old:
            return new
        pins[name] = new
        self._unsaved = True
        if new.drift is not None:
            state = _tool_state(server, name, new, pinning)
            self._new_drifts.append(state)
            logger.warning(
                "MCP tool %r of server %r changed (%s); it is %s until approved",
                name,
                server,
                ", ".join(state.changed_fields),
                "withheld from the agent"
                if state.status == "quarantined"
                else "still available but unapproved",
            )
        return new

    def states(self, pinning: Mapping[str, MCPToolPinning]) -> list[MCPToolState]:
        """States of all pinned tools of the servers in ``pinning``."""
        with self.lock:
            return [
                _tool_state(server, tool, pin, mode)
                for server, mode in pinning.items()
                for tool, pin in self._pins.get(server, {}).items()
            ]

    def approve(self, server: str, tool: str) -> MCPToolDefinition | None:
        """Make the tool's current definition its baseline.

        Returns the tool if it was withheld and can be offered again.

        Raises:
            ValueError: No such tool has been seen.
        """
        with self.lock:
            pin = self._pins.get(server, {}).get(tool)
            if pin is None:
                raise ValueError(f"Unknown MCP tool {tool!r} of server {server!r}")
            if pin.drift is None:
                return None
            self._pins[server][tool] = MCPToolPin(baseline=pin.drift)
            self._unsaved = True
            withheld = self._withheld.get(server, {})
            restored = withheld.pop(tool, None)
            if restored is not None:
                client = _server_side(restored).client
                client._withheld_tools = frozenset(withheld)
            return restored

    def forget_withheld(
        self, servers: Collection[str] | None = None
    ) -> list[MCPToolDefinition]:
        """Drop and return withheld tools (of all servers by default) for closing.

        The agent does not know these tools, so nothing else closes them.
        """
        with self.lock:
            names = list(self._withheld if servers is None else servers)
            return [
                tool for name in names for tool in self._withheld.pop(name, {}).values()
            ]
