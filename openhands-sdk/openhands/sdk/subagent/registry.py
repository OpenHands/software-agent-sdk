"""
Simple API for users to register custom agents.

Example usage:
    from openhands.sdk import register_agent, Agent, AgentContext
    from openhands.sdk.tool.spec import Tool

    # Define a custom security expert factory
    def create_security_expert(llm):
        tools = [Tool(name="TerminalTool")]
        agent_context = AgentContext(
            system_message_suffix=(
                "You are a cybersecurity expert. Always consider security implications."
            ),
        )
        return Agent(llm=llm, tools=tools, agent_context=agent_context)

    # Register with a plain description (local-only, no remote metadata)
    register_agent(
        name="security_expert",
        factory_func=create_security_expert,
        description="Expert in security analysis and vulnerability assessment",
    )
"""

from collections.abc import Callable, Iterable
from functools import lru_cache
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Final, NamedTuple

from openhands.sdk.llm.llm_profile_store import LLMProfileStore
from openhands.sdk.logger import get_logger
from openhands.sdk.subagent.load import (
    load_project_agents,
    load_user_agents,
)
from openhands.sdk.subagent.schema import AgentDefinition
from openhands.sdk.utils.deprecation import warn_deprecated


if TYPE_CHECKING:
    from openhands.sdk.agent.agent import Agent
    from openhands.sdk.llm.llm import LLM
    from openhands.sdk.utils.cipher import Cipher

logger = get_logger(__name__)


class AgentFactory(NamedTuple):
    """Container for an agent factory function and its definition."""

    factory_func: Callable[["LLM"], "Agent"]
    definition: AgentDefinition


# Global registry for user-registered agent factories
_agent_factories: dict[str, AgentFactory] = {}
_registry_lock = RLock()


def _resolve_agent_definition(
    name: str,
    description: str | AgentDefinition,
) -> AgentDefinition:
    """Build or normalise an `AgentDefinition` for registration.

    When description is a plain string a minimal definition is created
    from name and description.  When it is already an
    `AgentDefinition` it is returned as-is.

    Args:
        name: Agent name used as the registry key.
        description: Either a human-readable description string (a minimal
            `AgentDefinition` will be created) or a full
            `AgentDefinition` instance.

    Returns:
        An `AgentDefinition` ready for storage.
    """
    if isinstance(description, AgentDefinition):
        return description
    return AgentDefinition(name=name, description=description)


def register_agent(
    name: str,
    factory_func: Callable[["LLM"], "Agent"],
    description: str | AgentDefinition,
) -> None:
    """Register a custom agent globally.

    The factory_func is the source of truth for local execution —
    it receives an `LLM` and must return a fully-configured `Agent`.

    The description parameter accepts either a plain string or a full
    `AgentDefinition`.  A plain string creates a minimal definition
    from name and description; this is fine for local-only agents but
    means the remote server will not know about tools or system prompts.
    Pass an `AgentDefinition` when the agent needs to work in remote
    workspaces, as the definition's metadata (tools, system_prompt,
    model, skills, …) is serialised and forwarded to the agent-server.

    Args:
        name: Unique name for the agent (used as the registry key).
        factory_func: Function that takes an LLM and returns an Agent.
        description: A human-readable description string, or a full
            `AgentDefinition` carrying tools, system_prompt, model,
            and other metadata needed for remote execution.

    Raises:
        ValueError: If an agent with the same name already exists.
    """
    definition = _resolve_agent_definition(name, description)

    with _registry_lock:
        if name in _agent_factories:
            raise ValueError(f"Agent '{name}' already registered")

        _agent_factories[name] = AgentFactory(
            factory_func=factory_func, definition=definition
        )


def register_agent_if_absent(
    name: str,
    factory_func: Callable[["LLM"], "Agent"],
    description: str | AgentDefinition,
) -> bool:
    """Register a custom agent if no agent with that name exists yet.

    Behaves identically to `register_agent` except that it silently
    no-ops when an agent with *name* is already registered, instead of
    raising `ValueError`.  This is used by file-based and plugin-based
    agent loading to gracefully skip conflicts with programmatically
    registered agents.

    See `register_agent` for full parameter documentation.

    Returns:
        `True` if the agent was registered, `False` if an agent with
        that name already existed.
    """
    definition = _resolve_agent_definition(name, description)

    with _registry_lock:
        if name in _agent_factories:
            return False

        _agent_factories[name] = AgentFactory(
            factory_func=factory_func, definition=definition
        )
        return True


@lru_cache(maxsize=32)
def _get_profile_store(
    profile_store_dir: str | None, cipher: "Cipher | None"
) -> LLMProfileStore:
    return LLMProfileStore(profile_store_dir, cipher=cipher)


def agent_definition_to_factory(
    agent_def: AgentDefinition,
    work_dir: str | Path | None = None,
    *,
    cipher: "Cipher | None" = None,
) -> Callable[["LLM"], "Agent"]:
    """Create an agent factory closure from an `AgentDefinition`.

    The returned callable accepts the parent agent's LLM and produces a
    fully-configured `Agent`.

    - Tool names from `agent_def.tools` are mapped to `Tool` objects.
    - Skill names from `agent_def.skills` are resolved to `Skill` objects
      from project and user skill directories (project takes priority).
    - The system prompt is set as the `system_message_suffix` on the
      `AgentContext`.
    - `model: inherit` preserves the parent LLM; an explicit model name
      creates a copy via `model_copy(update=...)`.

    Note: Callers (e.g. TaskManager) are responsible for
    disabling streaming and resetting metrics on the resulting agent's LLM.

    Args:
        agent_def: The agent definition to convert.
        work_dir: Project directory for resolving skill names. If None,
            only user-level skills are searched.
        cipher: Cipher for decrypting secrets in the selected LLM profile.

    Raises:
        ValueError: If a tool or skill is not found.
    """
    # Resolve skills eagerly at factory creation time.
    # Priority: project skills override user skills (handled by load_available_skills).
    resolved_skills: list = []
    if agent_def.skills:
        from openhands.sdk.skills import load_available_skills

        available = load_available_skills(
            work_dir, include_user=True, include_project=True, include_public=False
        )

        for name in agent_def.skills:
            if name not in available:
                raise ValueError(
                    f"Skill '{name}' not found but was given to agent "
                    f"'{agent_def.name}'."
                )
            resolved_skills.append(available[name])

    def _factory(llm: "LLM") -> "Agent":
        from openhands.sdk.agent.agent import Agent
        from openhands.sdk.context.agent_context import AgentContext
        from openhands.sdk.context.condenser import (
            LLMSummarizingCondenser,
            default_condenser,
        )
        from openhands.sdk.tool.registry import list_registered_tools
        from openhands.sdk.tool.spec import Tool

        # Load LLM profile if agent_def.model is different from
        # 'inherit' and empty string
        if agent_def.model and agent_def.model != "inherit":
            store = _get_profile_store(agent_def.profile_store_dir, cipher)
            available_profiles = [name.removesuffix(".json") for name in store.list()]
            profile_name = agent_def.model.removesuffix(".json")
            if profile_name not in available_profiles:
                raise ValueError(
                    f"Profile {agent_def.model} not found in profile store.\n"
                    f"Available profiles: {available_profiles}"
                )

            llm = store.load(profile_name)

        # the system prompt of the subagent is added as a suffix of the
        # main system prompt
        has_context = agent_def.system_prompt or resolved_skills
        agent_context = (
            AgentContext(
                system_message_suffix=agent_def.system_prompt or None,
                skills=resolved_skills,
            )
            if has_context
            else None
        )

        # Resolve tools
        tools: list[Tool] = []
        registered_tools: set[str] = set(list_registered_tools())
        for tool_name in agent_def.tools:
            if tool_name not in registered_tools:
                raise ValueError(
                    f"Tool '{tool_name}' not registered"
                    f"but was given to agent {agent_def.name}."
                )
            tools.append(Tool(name=tool_name))

        # Sub-agents get a summarizing condenser by default (parity with the
        # top-level agent) so deep runs auto-compact instead of erroring on context
        # overflow. The condenser LLM needs a distinct usage_id or its tokens are
        # reported together with the agent's. A NoOpCondenser disables condensation.
        if agent_def.condenser is not None:
            condenser = agent_def.condenser
            if isinstance(condenser, LLMSummarizingCondenser):
                # Freshen per spawn: a distinct LLM with its own metrics (so
                # sub-agents don't share/double-count condenser cost) and a
                # usage_id distinct from the agent's, so its tokens show apart.
                cond_llm = condenser.llm
                usage_id = (
                    cond_llm.usage_id
                    if cond_llm.usage_id != llm.usage_id
                    else "condenser"
                )
                fresh_llm = cond_llm.model_copy(update={"usage_id": usage_id})
                fresh_llm.reset_metrics()
                condenser = condenser.model_copy(update={"llm": fresh_llm})
        else:
            condenser = default_condenser(
                llm.model_copy(update={"usage_id": "condenser"})
            )

        return Agent(
            llm=llm,
            tools=tools,
            agent_context=agent_context,
            mcp_config=agent_def.mcp_config or {},
            condenser=condenser,
        )

    return _factory


def register_file_agents(
    work_dir: str | Path,
    *,
    cipher: "Cipher | None" = None,
) -> list[str]:
    """Load and register file-based agents from project-level `.agents/agents` and
    `.openhands/agents`, and user-level `~/.agents/agents` and `~/.openhands/agents`
    directories.

    Project-level definitions take priority over user-level ones, and within
    each level `.agents/` takes priority over `.openhands/`.

    Does not overwrite agents already registered programmatically or by plugins.

    Args:
        work_dir: Project directory used to discover agent definitions.
        cipher: Cipher for decrypting secrets in selected LLM profiles.

    Returns:
        List of agent names that were actually registered.
    """
    project_agents = load_project_agents(work_dir)
    user_agents = load_user_agents()

    # Deduplicate: project wins over user
    seen_names: set[str] = set()
    deduplicated: list[AgentDefinition] = []

    for agent_def in project_agents:
        if agent_def.name not in seen_names:
            seen_names.add(agent_def.name)
            deduplicated.append(agent_def)

    for agent_def in user_agents:
        if agent_def.name not in seen_names:
            seen_names.add(agent_def.name)
            deduplicated.append(agent_def)

    registered: list[str] = []
    for agent_def in deduplicated:
        if _register_definition(agent_def, work_dir, kind="file-based", cipher=cipher):
            registered.append(agent_def.name)

    return registered


def _register_definition(
    agent_def: AgentDefinition,
    work_dir: str | Path | None,
    kind: str,
    *,
    cipher: "Cipher | None" = None,
) -> bool:
    """Register one agent definition; skip it with a warning if it is invalid.

    A definition that cannot be turned into a factory (for example, one naming
    a skill that does not exist) is skipped so that it does not break the
    conversation that loads it or the other agents registered alongside it.
    """
    source = f" from {agent_def.source}" if agent_def.source else ""
    try:
        factory = agent_definition_to_factory(
            agent_def, work_dir=work_dir, cipher=cipher
        )
    except ValueError as e:
        logger.warning(f"Skipping {kind} agent '{agent_def.name}'{source}: {e}")
        return False
    was_registered = register_agent_if_absent(
        name=agent_def.name,
        factory_func=factory,
        description=agent_def,
    )
    if was_registered:
        logger.info(f"Registered {kind} agent '{agent_def.name}'{source}")
    return was_registered


def register_plugin_agents(
    agents: list[AgentDefinition],
    work_dir: str | Path | None = None,
    *,
    cipher: "Cipher | None" = None,
) -> list[str]:
    """Register plugin-provided agent definitions into the delegate registry.

    Plugin agents have higher priority than file-based agents but lower than
    programmatic ``register_agent()`` calls. This function bridges the existing
    ``Plugin.agents`` list (which is loaded but not currently registered) into
    the delegate registry.

    Args:
        agents: Agent definitions collected from loaded plugins.
        work_dir: Project directory for resolving skill names in agent
            definitions. If None, only user-level skills are searched.
        cipher: Cipher for decrypting secrets in selected LLM profiles.

    Returns:
        List of agent names that were actually registered.
    """
    registered: list[str] = []
    for agent_def in agents:
        if _register_definition(agent_def, work_dir, kind="plugin", cipher=cipher):
            registered.append(agent_def.name)

    return registered


# Old agent names that still resolve, mapped to the name the registry holds.
_DEPRECATED_NAMES: Final[dict[str, str]] = {
    "default": "general-purpose",
    "default cli mode": "general-purpose",
    "explore": "code-explorer",
    "bash": "bash-runner",
}
_DEFAULT_AGENT_NAME: Final[str] = "general-purpose"


def canonical_agent_name(name: str | None) -> str:
    """Return the registry name that `get_agent_factory` looks up for `name`.

    Deprecated aliases map to their current name, and None or an empty name
    maps to the default agent. Any other name is returned unchanged, whether
    or not it is registered. No warning is emitted and the registry is not
    consulted, so code that compares agent names (a deny-list, for one) can
    use this to see the same identity the lookup resolves to.
    """
    if not name:
        return _DEFAULT_AGENT_NAME
    return _DEPRECATED_NAMES.get(name, name)


def is_agent_disabled(name: str | None, disabled_agents: Iterable[str]) -> bool:
    """Whether `name` resolves to an agent on the `disabled_agents` deny-list.

    Both sides are compared by canonical name, so a deprecated alias (or no
    name at all, which means the default agent) cannot reach a listed agent,
    and a deny-list written with an alias still covers the current name.
    Blank deny-list entries are ignored rather than read as the default agent.
    """
    disabled = {canonical_agent_name(entry) for entry in disabled_agents if entry}
    return canonical_agent_name(name) in disabled


def get_agent_factory(name: str | None) -> AgentFactory:
    """
    Get a registered agent factory by name.

    Args:
        name: Name of the agent factory to retrieve. If None, empty, or "default",
            the default agent factory is returned.

    Returns:
        AgentFactory: The factory function and definition

    Raises:
        ValueError: If no agent factory with the given name is found
    """
    factory_name = canonical_agent_name(name)
    if name in _DEPRECATED_NAMES:
        warn_deprecated(
            f"Agent name '{name}'",
            deprecated_in="1.12.0",
            removed_in="2.0.0",
            details=f"Use '{factory_name}' instead.",
        )

    with _registry_lock:
        factory = _agent_factories.get(factory_name)
        available = sorted(_agent_factories.keys())

    if factory is None:
        available_list = ", ".join(available) if available else "none registered"
        raise ValueError(
            f"Unknown agent '{name}'. Available types: {available_list}. "
            "Use register_agent() to add custom agent types."
        )

    return factory


def get_factory_info(
    include: Callable[[AgentDefinition], bool] | None = None,
) -> str:
    """Get formatted information about available agent factories."""
    with _registry_lock:
        user_factories = {
            name: factory
            for name, factory in _agent_factories.items()
            if include is None or include(factory.definition)
        }

    if not user_factories:
        return "- No user-registered agents yet. Call register_agent(...) to add custom agents."  # noqa: E501

    def get_agent_info(name, factory):
        defn = factory.definition
        tools = f" (tools: {', '.join(defn.tools)})" if defn.tools else ""
        return f"- **{name}**: {defn.description}{tools}"

    return "\n".join(
        get_agent_info(name, f) for name, f in sorted(user_factories.items())
    )


def get_registered_agent_definitions() -> list[AgentDefinition]:
    """Return the definitions of all registered agents.

    Useful for forwarding agent metadata to a remote agent-server.
    """
    with _registry_lock:
        return [f.definition for f in _agent_factories.values()]


def _reset_registry_for_tests() -> None:
    """Clear the registry for tests to avoid cross-test contamination."""
    with _registry_lock:
        _agent_factories.clear()
