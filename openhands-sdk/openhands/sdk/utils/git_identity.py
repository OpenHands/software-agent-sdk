"""Conversation-scoped Git author and committer identity."""

from typing import TYPE_CHECKING, Annotated, Self

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator


if TYPE_CHECKING:
    from openhands.sdk.agent.base import AgentBase
    from openhands.sdk.tool.spec import Tool


IdentityValue = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, pattern=r"^[^\x00]+$")
]

IDENTITY_ENV_KEYS = frozenset(
    f"GIT_{role}_{field}"
    for role in ("AUTHOR", "COMMITTER")
    for field in ("NAME", "EMAIL")
)
"""Environment variables that make up a Git identity."""

TERMINAL_TOOL_NAME = "terminal"
"""Canonical name of the built-in terminal tool."""


class GitIdentity(BaseModel):
    """Git identity supplied for one conversation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: IdentityValue | None = None
    email: IdentityValue | None = None

    @model_validator(mode="after")
    def _require_identity(self) -> Self:
        if self.name is None and self.email is None:
            raise ValueError("Git identity requires a name or an email")
        return self

    def as_env(self) -> dict[str, str]:
        return {
            f"GIT_{role}_{field}": value
            for role in ("AUTHOR", "COMMITTER")
            for field, value in (("NAME", self.name), ("EMAIL", self.email))
            if value is not None
        }


def _is_terminal_tool(tool: "Tool") -> bool:
    from openhands.sdk.tool.defaults import canonical_tool_name

    if canonical_tool_name(tool.name) == TERMINAL_TOOL_NAME:
        return True
    # Profiles may use the built-in class name, including in processes where the
    # tool registry has not loaded the implementation yet.
    return tool.name == "TerminalTool"


def _terminal_tools(tools: "list[Tool]") -> "list[Tool]":
    return [tool for tool in tools if _is_terminal_tool(tool)]


def identity_from_agent(agent: "AgentBase") -> GitIdentity | None:
    """Return the identity an agent applies to its terminals, if any."""
    from openhands.sdk.agent.acp_agent import ACPAgent

    if isinstance(agent, ACPAgent) and agent.git_identity is not None:
        return agent.git_identity
    for tool in _terminal_tools(agent.tools):
        env = tool.params.get("env") or {}
        name = env.get("GIT_AUTHOR_NAME") or env.get("GIT_COMMITTER_NAME")
        email = env.get("GIT_AUTHOR_EMAIL") or env.get("GIT_COMMITTER_EMAIL")
        if name or email:
            return GitIdentity(name=name, email=email)
    return None


def apply_git_identity[T: "AgentBase"](agent: T, identity: GitIdentity) -> T:
    """Return ``agent`` with ``identity`` applied.

    ACP agents carry the identity as their subprocess environment. Other agents
    get it on their terminal tool's environment, except when that environment
    already sets any identity variable: the profile's identity is treated as a
    unit and wins as a whole, so a commit never mixes authors from two sources.
    """
    from openhands.sdk.agent.acp_agent import ACPAgent

    if isinstance(agent, ACPAgent):
        return agent.model_copy(update={"git_identity": identity})

    env = identity.as_env()
    tools = []
    for tool in agent.tools:
        if not _is_terminal_tool(tool):
            tools.append(tool)
            continue
        current = dict(tool.params.get("env") or {})
        if IDENTITY_ENV_KEYS & current.keys():
            tools.append(tool)
            continue
        tools.append(
            tool.model_copy(
                update={"params": {**tool.params, "env": {**env, **current}}}
            )
        )
    return agent.model_copy(update={"tools": tools})


def inherit_git_identity[T: "AgentBase"](parent: "AgentBase", sub_agent: T) -> T:
    """Return ``sub_agent`` with the delegating conversation's Git identity.

    Sub-agents run their own terminals, so an identity set on the parent would
    otherwise silently fall back to the host's Git configuration.
    """
    identity = identity_from_agent(parent)
    if identity is None:
        return sub_agent
    return apply_git_identity(sub_agent, identity)
