from __future__ import annotations

from typing import TYPE_CHECKING

from openhands.sdk.agent.agent import Agent
from openhands.sdk.agent.base import AgentBase
from openhands.sdk.agent.model_defaults import (
    CONCISE_FLAT_FILE_PROMPT,
    ModelAgentDefaults,
    get_agent_defaults,
    get_agent_defaults_for_llm,
)


if TYPE_CHECKING:
    from openhands.sdk.agent.acp_agent import ACPAgent


# Lazy import: eagerly importing ACPAgent registers it in the
# DiscriminatedUnionMixin, which makes `kind` required in Agent payloads
# that previously defaulted.
def __getattr__(name: str):
    if name == "ACPAgent":
        from openhands.sdk.agent.acp_agent import ACPAgent

        return ACPAgent
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "Agent",
    "AgentBase",
    "ACPAgent",
    "CONCISE_FLAT_FILE_PROMPT",
    "ModelAgentDefaults",
    "get_agent_defaults",
    "get_agent_defaults_for_llm",
]
