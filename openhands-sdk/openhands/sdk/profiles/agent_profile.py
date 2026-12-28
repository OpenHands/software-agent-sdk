"""``AgentProfile`` — the named, reference-bearing agent launch spec.

A separate ``Discriminator("agent_kind")`` + ``Tag`` union from
:data:`~openhands.sdk.settings.model.AgentSettingsConfig`: the profile carries
*references* (``llm_profile_ref`` / ``mcp_server_refs``) and is secret-free at
rest, whereas the settings union embeds the resolved ``llm`` / ``mcp_config``.
See epic #3713 for the resolution model.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    Tag,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from openhands.sdk.settings.model import (
    ACPServerKind,
    AgentKind,
    CondenserSettingsConfig,
    CriticMode,
    LLMSummarizingCondenserSettings,
    VerificationSettings,
)
from openhands.sdk.tool import Tool
from openhands.sdk.tool.defaults import (
    drop_retired_tool_switches,
    fold_retired_tool_switches,
    merge_duplicate_tools,
    reject_builtin_params,
)


AGENT_PROFILE_SCHEMA_VERSION = 4


class ProfileVerificationSettings(BaseModel):
    """Secret-free critic/refinement policy for a profile.

    The non-credential subset of
    :class:`~openhands.sdk.settings.model.VerificationSettings`: ``critic_api_key``
    is omitted so the profile holds no secret. The critic reuses the resolved
    LLM profile's key (the existing ``critic_api_key=None`` behavior).
    """

    critic_enabled: bool = False
    critic_mode: CriticMode = "finish_and_message"
    enable_iterative_refinement: bool = False
    critic_threshold: float = Field(default=0.6, ge=0.0, le=1.0)
    max_refinement_iterations: int = Field(default=3, ge=1)
    critic_server_url: str | None = None
    critic_model_name: str | None = None


def build_profile_verification(
    v: VerificationSettings,
) -> ProfileVerificationSettings:
    """Project the secret-free subset of ``VerificationSettings`` onto a profile.

    Drops ``critic_api_key`` — the profile is secret-free; the critic reuses the
    resolved LLM profile's key. Hoisted from the agent-server router so the
    local and cloud seeds build verification identically.
    """
    return ProfileVerificationSettings(
        critic_enabled=v.critic_enabled,
        critic_mode=v.critic_mode,
        enable_iterative_refinement=v.enable_iterative_refinement,
        critic_threshold=v.critic_threshold,
        max_refinement_iterations=v.max_refinement_iterations,
        critic_server_url=v.critic_server_url,
        critic_model_name=v.critic_model_name,
    )


class ProfileSandboxSettings(BaseModel):
    """Sandbox launch metadata for a profile, read by the host that provisions
    sandboxes.

    Kept apart from the agent configuration: :func:`~openhands.sdk.launch.resolve`
    never copies it into ``AgentSettings``, and an agent server that does not
    create sandboxes ignores it.
    """

    model_config = ConfigDict(extra="forbid")

    spec_id: str = Field(
        min_length=1,
        description=(
            "Id of a sandbox spec (for example an agent-server image) the host "
            "advertises. Applies only when a new sandbox is created; the host "
            "decides how a spec it no longer offers is handled."
        ),
    )


class AgentProfileInfo(BaseModel):
    """Summary projection of a stored profile (no secret instantiation)."""

    id: str | None = None
    name: str
    agent_kind: str = "openhands"
    revision: int | None = None
    llm_profile_ref: str | None = None
    available_llm_profile_refs: list[str] | Literal["all"] | None = None
    mcp_server_refs: list[str] | None = None


class AgentProfileListResponse(BaseModel):
    """Response body returned by ``GET /api/agent-profiles``."""

    profiles: list[AgentProfileInfo]
    active_agent_profile_id: str | None = None


class AgentProfileBase(BaseModel):
    """Shared identity + provenance fields for every ``AgentProfile`` variant.

    ``extra="forbid"`` is what gives the union its cross-variant safety: a
    payload tagged ``agent_kind="acp"`` that also carries ``llm_profile_ref``
    (or an OpenHands payload carrying ``acp_*``) is rejected rather than
    silently dropping the foreign field into a mongrel profile.
    """

    model_config = ConfigDict(extra="forbid")

    schema_version: int = Field(default=AGENT_PROFILE_SCHEMA_VERSION, ge=1)
    agent_kind: AgentKind = Field(
        default="openhands",
        description="Discriminator for the agent profile union.",
    )
    id: UUID = Field(
        default_factory=uuid4,
        description=(
            "Stable provenance handle for this profile. Conversations record "
            "this UUID; it never changes, even when the profile is renamed."
        ),
    )
    name: str = Field(
        min_length=1,
        description="Human-facing, renameable key shown in the profile picker.",
    )
    revision: int = Field(
        default=0,
        ge=0,
        description="Monotonic revision counter, bumped on each saved edit.",
    )
    # null = all of the user's MCP servers; [] = none; a non-null list filters
    # to the named keys. null and [] are deliberately distinct. MCP servers are
    # user-configured and persisted, so this reference is safe: every name that
    # can be referenced is present in ``mcp_config``. Skills are NOT modeled this
    # way — they are discovered from many lazy/incomplete sources, so a profile
    # selects them by *exclusion* (``OpenHandsAgentProfile.disabled_skills``, a
    # deny-list) rather than by an allow-list of names that can dangle. See the
    # #4017 architecture discussion.
    mcp_server_refs: list[str] | None = Field(
        default=None,
        description=(
            "Which of the user's globally configured MCP servers to expose. "
            "null = all; [] = none; a non-null list = filter to the named keys."
        ),
    )
    # Names only — the values live in the user's secrets store and reach a
    # conversation as ``LookupSecret``s resolved at spawn time, so this keeps the
    # profile secret-free. Unlike ``mcp_server_refs`` a ref here can never
    # dangle: this is an allow-list applied to whatever the conversation was
    # given, so a name with no matching secret simply never matches.
    secret_refs: list[str] | None = Field(
        default=None,
        description=(
            "Which of the user's saved secrets to expose to this agent. "
            "null = all; [] = none; a non-null list = filter to the named keys. "
            "Strict: nothing is added back. An ACP profile must list its own "
            "provider credential to receive it."
        ),
    )
    # Built-in integrations (GitHub, GitLab, Bitbucket, Slack, Jira Data
    # Center, Azure DevOps, ...) are connected per user; a profile narrows
    # which of them a conversation may use. Same tri-state as ``secret_refs``:
    # an allow-list over whatever the launch supplies, so an unmatched name
    # is a harmless no-op and nothing is added back.
    integration_refs: list[str] | None = Field(
        default=None,
        description=(
            "Which of the user's connected built-in integrations to expose to "
            "this agent. null = all; [] = none; a non-null list = filter to the "
            "named integrations."
        ),
    )
    # Host-defined and never resolved into ``AgentSettings``, like ``sandbox``.
    # A host that keeps more than one set of secrets or MCP servers (a user's
    # own next to an organization's, say) reads these to decide which sets a
    # null ``secret_refs`` / ``mcp_server_refs`` stands for. A list names its
    # entries outright, so a scope adds nothing to it.
    secret_scope: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "Which of the host's sets of secrets a null secret_refs stands "
            "for. The values are the host's own. null = the host's default set."
        ),
    )
    mcp_server_scope: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "Which of the host's sets of MCP servers a null mcp_server_refs "
            "stands for. The values are the host's own. null = the host's "
            "default set."
        ),
    )
    sandbox: ProfileSandboxSettings | None = Field(
        default=None,
        description=(
            "Sandbox to start new conversations with. null = the host's own "
            "default selection."
        ),
    )
    # Host-defined and never resolved into ``AgentSettings``, like ``sandbox``.
    # It sits beside ``sandbox`` rather than inside it: the strategy decides
    # whether a new sandbox is started at all, so a profile can set it without
    # naming a spec.
    sandbox_grouping_strategy: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "How the host places a new conversation among the user's running "
            "sandboxes: in a new sandbox or in an existing one. The values are "
            "the host's own. null = the host's default strategy."
        ),
    )
    # Host-defined and never resolved into ``AgentSettings``, like ``sandbox``.
    # It sits beside ``sandbox`` for the same reason as the strategy: a profile
    # can limit what a sandbox may do without naming a spec.
    sandbox_permission_level: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "How much of the host's API the credentials inside a new sandbox "
            "may use. The values are the host's own. null = the host's default "
            "level."
        ),
    )


class OpenHandsAgentProfile(AgentProfileBase):
    """``agent_kind="openhands"`` profile — references an LLM profile by name.

    Mirrors the configurable surface of
    :class:`~openhands.sdk.settings.model.OpenHandsAgentSettings`, except the
    concrete ``llm`` is replaced by :attr:`llm_profile_ref` (resolved against
    the LLM profile store) and ``mcp_config`` by the inherited
    :attr:`~AgentProfileBase.mcp_server_refs`.
    """

    agent_kind: Literal["openhands"] = Field(  # type: ignore[reportIncompatibleVariableOverride]
        default="openhands",
        description=(
            "Discriminator for the ``AgentProfile`` union. ``'openhands'`` "
            "selects the standard built-in OpenHands agent."
        ),
    )
    llm_profile_ref: str = Field(
        min_length=1,
        description=(
            "Name of the saved LLM profile to use as this agent's default "
            "route. The profile itself stores no LLM credential — it lives on "
            "the referenced LLM profile."
        ),
    )
    available_llm_profile_refs: list[str] | Literal["all"] | None = Field(
        default=None,
        min_length=1,
        description=(
            "LLM profiles this agent may use. A list scopes the agent to those "
            "saved profiles; 'all' exposes every saved LLM profile at launch; "
            "null preserves legacy single-LLM behavior. When more than one "
            "route is available, launch materializes a RouterLLM with "
            "`llm_profile_ref` selected as the default route."
        ),
    )
    agent: str = Field(
        default="CodeActAgent",
        description="Agent class to build.",
    )
    # Secret-free by construction (name + params).
    tools: list[Tool] | None = Field(
        default=None,
        description=(
            "Tool selection for the resolved agent. None (the default) = the "
            "server's standard tool set; [] = an explicitly bare agent; a "
            "non-empty list is used exactly as given."
        ),
    )

    persona: str | None = Field(
        default=None,
        min_length=1,
        max_length=65536,
        description=(
            "Persona text that replaces OpenHands' built-in persona and "
            "coding-workflow guidance. Capability and policy guidance (memory, "
            "security policy, risk assessment, browser, external services, process "
            "management, model-specific notes) and the dynamic context are still "
            "included. None keeps the built-in persona."
        ),
    )
    system_message_suffix: str | None = Field(
        default=None,
        description="Optional suffix appended to the system prompt.",
    )
    disabled_skills: list[str] = Field(
        default_factory=list,
        description=(
            "Names of server-discovered skills to EXCLUDE from this agent's "
            "prompt — a deny-list over the discovered catalog. [] (the default) "
            "= all discovered skills; a listed name that is absent from the "
            "catalog is simply a no-op, so the field never fails a launch when "
            "the catalog drifts. Replaces the former allow-list ``skill_refs`` "
            "(#4017): skills are discovered from many incomplete sources, so "
            "exclusion is the only selection model that can't dangle."
        ),
    )
    public_skills: list[str] | None = Field(
        default=None,
        description=(
            "Which public-catalog skills to load. null = all; [] = none; a list "
            "= only the named skills, ignoring names the catalog lacks. User and "
            "project skills are not affected, and `disabled_skills` still "
            "applies to every skill."
        ),
    )
    condenser: CondenserSettingsConfig = Field(
        default_factory=LLMSummarizingCondenserSettings,
        description="Condenser settings for the agent.",
    )
    verification: ProfileVerificationSettings = Field(
        default_factory=ProfileVerificationSettings,
        description="Critic/verification policy (secret-free; no critic_api_key).",
    )
    enable_classify_and_switch_llm_tool: bool = Field(
        default=False,
        description=(
            "Enable the built-in route_task_to_model tool, which routes the "
            "task to an LLM profile using the meta-profile named by "
            "`meta_profile_ref`."
        ),
    )
    meta_profile_ref: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "Name of the saved meta-profile the routing tool uses. The launch "
            "copies it and the LLM profiles it routes to into the agent, so a "
            "runtime without the stores can still route. null lets the tool "
            "fall back to the first meta-profile in the runtime's store."
        ),
    )
    tool_concurrency_limit: int = Field(
        default=1,
        ge=1,
        description=(
            "Maximum number of tool calls to execute concurrently per agent "
            "step. 1 = sequential (default)."
        ),
    )

    @model_validator(mode="after")
    def _normalize_available_llm_profile_refs(self) -> OpenHandsAgentProfile:
        if (
            self.available_llm_profile_refs is None
            or self.available_llm_profile_refs == "all"
        ):
            return self
        refs = [self.llm_profile_ref, *self.available_llm_profile_refs]
        normalized = list(dict.fromkeys(refs))
        self.available_llm_profile_refs = normalized
        return self

    @model_validator(mode="before")
    @classmethod
    def _reject_removed_tool_switches(cls, data: Any) -> Any:
        if isinstance(data, Mapping) and (
            "enable_sub_agents" in data or "enable_switch_llm_tool" in data
        ):
            raise ValueError(
                "Retired tool switches were removed; select tools instead."
            )
        return data

    @field_validator("tools")
    @classmethod
    def _canonicalize_tools(cls, tools: list[Tool] | None) -> list[Tool] | None:
        if tools is None:
            return None
        reject_builtin_params(tools)
        return merge_duplicate_tools(tools)


class ACPAgentProfile(AgentProfileBase):
    """``agent_kind="acp"`` profile — names an ACP backend, stores no credential.

    There is no ``llm_profile_ref`` and no embedded credential: the ACP
    subprocess makes its own model calls, and the provider's credential
    (env-var name) is derived from :attr:`acp_server` via the
    :data:`~openhands.sdk.settings.acp_providers.ACP_PROVIDERS` registry. The
    value rides the conversation secrets channel, never the profile.
    """

    agent_kind: Literal["acp"] = Field(  # type: ignore[reportIncompatibleVariableOverride]
        default="acp",
        description=(
            "Discriminator for the ``AgentProfile`` union. ``'acp'`` selects an "
            "ACP-delegating agent."
        ),
    )
    # No skill-selection field: ACP agents own their tooling and prompt
    # construction. Project skills never reach one (the CLI reads the repo
    # itself, #4019); whether any managed skill does is a deployment choice the
    # caller expresses through ``openhands.sdk.launch.resolve``'s skill catalog.
    acp_server: ACPServerKind = Field(
        default="claude-code",
        description=(
            "Which ACP-compatible backend to launch. The provider's credential "
            "env-var name is derived from this via the ACP_PROVIDERS registry."
        ),
    )
    acp_model: str | None = Field(
        default=None,
        description=(
            "Model identifier for the ACP server (e.g. 'claude-opus-4-8'). "
            "Leave blank to let the server pick its default."
        ),
    )
    acp_effort: str | None = Field(
        default=None,
        description=(
            "Reasoning effort for the ACP server (e.g. 'high'). Leave blank to "
            "let the server pick its default."
        ),
    )
    acp_session_mode: str | None = Field(
        default=None,
        description=(
            "Session mode ID (e.g. 'bypassPermissions'). Leave blank to "
            "auto-detect from the ACP server type."
        ),
    )
    acp_prompt_timeout: float = Field(
        default=1800.0,
        gt=0,
        description=(
            "Inactivity timeout (seconds) for a single ACP prompt() round-trip; "
            "resets on every update from the server."
        ),
    )
    acp_startup_timeout: float = Field(
        default=90.0,
        gt=0,
        description=(
            "Timeout (seconds) for ACP server startup: spawn, "
            "initialize/authenticate, and new_session()/load_session()."
        ),
    )
    acp_command: str | None = Field(
        default=None,
        description=(
            "Optional explicit command to launch the ACP subprocess. Leave "
            "blank to use the default for ``acp_server``."
        ),
    )
    acp_args: list[str] | None = Field(
        default=None,
        description="Additional arguments appended to the ACP server command.",
    )


class LaunchedAgentProfile(BaseModel):
    """Provenance snapshot recorded when an agent profile launches a conversation.

    Stored on ``StoredConversation`` and projected onto ``ConversationInfo`` so
    ts-client ``deriveSwitchPlan`` can identify which agent profile is current
    without fragile settings-comparison. See #3720.
    """

    agent_profile_id: UUID = Field(
        description="Stable id of the agent profile that launched the conversation.",
    )
    revision: int = Field(
        ge=0,
        description="Revision of the agent profile at launch time.",
    )
    secret_refs: list[str] | None = Field(
        default=None,
        description=(
            "Secret allow-list captured at launch, also enforced on resume. "
            "null preserves unrestricted behavior for older conversations."
        ),
    )
    integration_refs: list[str] | None = Field(
        default=None,
        description=(
            "Built-in integration allow-list captured at launch. "
            "null preserves unrestricted behavior for older conversations."
        ),
    )
    llm_profile_ref: str | None = Field(
        default=None,
        description=(
            "Per-launch LLM profile override from `agent_launch_additions`. "
            "null means the profile's own `llm_profile_ref` was used."
        ),
    )

    def allows_secret(self, name: str) -> bool:
        return self.secret_refs is None or name in self.secret_refs

    def allows_integration(self, name: str) -> bool:
        return self.integration_refs is None or name in self.integration_refs


def _agent_profile_discriminator(value: Any) -> str:
    """Discriminator for :data:`AgentProfile` — defaults to ``'openhands'``.

    A payload without an explicit ``agent_kind`` is treated as the standard
    OpenHands variant, mirroring
    :func:`~openhands.sdk.settings.model._agent_settings_discriminator`.
    """
    if isinstance(value, AgentProfileBase):
        return value.agent_kind
    if isinstance(value, Mapping):
        return value.get("agent_kind", "openhands")
    return "openhands"


AgentProfile = Annotated[
    Annotated[OpenHandsAgentProfile, Tag("openhands")]
    | Annotated[ACPAgentProfile, Tag("acp")],
    Discriminator(_agent_profile_discriminator),
]
"""Discriminated union over the agent-profile variants.

Use :func:`validate_agent_profile` (or a :class:`~pydantic.TypeAdapter`) to
validate/construct instances from raw payloads.
"""


PersistedProfileMigrator = Callable[[dict[str, Any]], dict[str, Any]]


def _migrate_v1_to_v2(payload: dict[str, Any]) -> dict[str, Any]:
    """Remove the retired embedded-skills configuration from v1 profiles."""
    migrated = dict(payload)
    # ``skills`` was removed from the persisted profile shape in v2.  It must
    # be discarded here, before strict model validation, so a v1 profile can
    # be opened and saved as its canonical v2 representation.
    migrated.pop("skills", None)
    if (
        migrated.get("agent_kind", "openhands") == "openhands"
        and migrated.get("name") == "default"
        and migrated.get("revision", 0) == 0
        and migrated.get("tools") == []
    ):
        migrated["tools"] = None
    migrated["schema_version"] = 2
    return migrated


def _migrate_v2_to_v3(payload: dict[str, Any]) -> dict[str, Any]:
    """Fold the retired tool switches into ``tools``."""
    if payload.get("agent_kind", "openhands") == "openhands":
        migrated = fold_retired_tool_switches(payload)
    else:
        migrated = drop_retired_tool_switches(payload)
    migrated["schema_version"] = 3
    return migrated


def _migrate_v3_to_v4(payload: dict[str, Any]) -> dict[str, Any]:
    """Discard retired switch inputs saved by v3."""
    migrated = drop_retired_tool_switches(payload)
    migrated["schema_version"] = 4
    return migrated


_AGENT_PROFILE_MIGRATIONS: dict[int, PersistedProfileMigrator] = {
    1: _migrate_v1_to_v2,
    2: _migrate_v2_to_v3,
    3: _migrate_v3_to_v4,
}


def _apply_persisted_migrations(payload: dict[str, Any]) -> dict[str, Any]:
    """Bring an ``AgentProfile`` payload up to the current schema."""
    migrated = dict(payload)
    version_raw = migrated.get("schema_version")
    if version_raw is None:
        migrated["schema_version"] = AGENT_PROFILE_SCHEMA_VERSION
        version = AGENT_PROFILE_SCHEMA_VERSION
    elif isinstance(version_raw, int) and not isinstance(version_raw, bool):
        version = version_raw
    else:
        raise TypeError(
            "AgentProfile schema_version must be an integer, got "
            f"{type(version_raw).__name__}."
        )

    if version < 0:
        raise ValueError("AgentProfile schema_version must be non-negative.")
    if version > AGENT_PROFILE_SCHEMA_VERSION:
        raise ValueError(
            f"AgentProfile schema_version {version} is newer than supported "
            f"version {AGENT_PROFILE_SCHEMA_VERSION}."
        )

    while version < AGENT_PROFILE_SCHEMA_VERSION:
        migrate = _AGENT_PROFILE_MIGRATIONS.get(version)
        if migrate is None:
            raise ValueError(
                f"No migration registered for AgentProfile schema_version {version}."
            )
        migrated = migrate(dict(migrated))
        next_version = migrated.get("schema_version")
        if not isinstance(next_version, int) or isinstance(next_version, bool):
            raise ValueError(
                f"Migration for AgentProfile schema_version {version} did not "
                "produce a valid integer schema_version."
            )
        if next_version <= version:
            raise ValueError(
                f"Migration for AgentProfile schema_version {version} did not "
                "advance the schema_version."
            )
        version = next_version

    return migrated


_AGENT_PROFILE_ADAPTER: TypeAdapter[OpenHandsAgentProfile | ACPAgentProfile] = (
    TypeAdapter(AgentProfile)
)


def validate_agent_profile(
    data: Any,
    *,
    context: Mapping[str, Any] | None = None,
) -> OpenHandsAgentProfile | ACPAgentProfile:
    """Load and validate an ``AgentProfile`` payload, narrowing on ``agent_kind``.

    Already-validated instances pass through unchanged. Raw mappings are
    migrated to the current schema version, then validated against
    :data:`AgentProfile`, so the return is always a canonical variant.
    """
    if isinstance(data, OpenHandsAgentProfile | ACPAgentProfile):
        return data
    if isinstance(data, BaseModel):
        payload = data.model_dump(mode="json")
    elif isinstance(data, Mapping):
        payload = dict(data)
    else:
        raise TypeError("AgentProfile payload must be a mapping or BaseModel.")
    payload = _apply_persisted_migrations(payload)
    return _AGENT_PROFILE_ADAPTER.validate_python(payload, context=context)


def safe_validation_error_detail(exc: ValidationError) -> list[dict[str, Any]]:
    """FastAPI-shaped ``detail`` for a 422 from a failed profile validation.

    Surfaces ``loc``/``type``/``msg`` per error. The profile carries no
    secret-bearing field — embedded ``skills[].mcp_tools`` was removed in #4017,
    and the ``disabled_skills`` deny-list holds only skill *names* — so the full
    validation message is safe to return, and a client needs it to see *why* a
    save failed (e.g. an invalid ``acp_server`` value). ``input`` is still
    dropped: it echoes the whole rejected payload, which is noisy and not needed
    to explain the error. Shaped like FastAPI's request-validation ``detail`` (a
    list of error objects) so routers can hand it straight to ``HTTPException``.
    Hoisted from the agent-server router so the local and cloud routers behave
    identically.
    """
    return [
        {"loc": list(err["loc"]), "type": str(err["type"]), "msg": str(err["msg"])}
        for err in exc.errors()
    ]
