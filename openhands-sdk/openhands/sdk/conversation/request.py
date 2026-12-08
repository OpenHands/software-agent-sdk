"""Conversation request models.

These types define the payload for starting and interacting with
conversations.  They live in the SDK so that ``ConversationSettings``
can reference them without a cross-package dependency on the
agent-server.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, cast
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    Tag,
    field_serializer,
    model_validator,
)

from openhands.sdk.agent.acp_agent import ACPAgent as ACPAgent
from openhands.sdk.agent.agent import Agent as Agent
from openhands.sdk.agent.base import AgentBase
from openhands.sdk.conversation.message_request import (
    SendMessageRequest as SendMessageRequest,
)
from openhands.sdk.conversation.types import (
    ConversationObservabilityMetadata,
    ConversationObservabilitySpanName,
    ConversationObservabilityTags,
    ConversationTags,
)
from openhands.sdk.hooks import HookConfig
from openhands.sdk.plugin import PluginSource
from openhands.sdk.secret import SecretSource
from openhands.sdk.security.analyzer import SecurityAnalyzerBase
from openhands.sdk.security.confirmation_policy import (
    ConfirmationPolicyBase,
    NeverConfirm,
)
from openhands.sdk.settings.model import (
    DEFAULT_WORKTREE_BRANCH_PREFIX,
    DOCKER_MEMORY_PATTERN,
    GIT_BRANCH_PREFIX_PATTERN,
    GIT_REF_PATTERN,
    MIN_CONTAINER_CPUS,
    ConversationRuntime,
    WorktreeBase,
    validate_agent_settings,
)
from openhands.sdk.skills import Skill
from openhands.sdk.subagent.schema import AgentDefinition
from openhands.sdk.tool.client_tool import ClientToolSpec
from openhands.sdk.utils.models import kind_of
from openhands.sdk.workspace import LocalWorkspace


# ---------------------------------------------------------------------------
# Helper type alias
# ---------------------------------------------------------------------------

ACPEnabledAgent = Annotated[
    Annotated[Agent, Tag("Agent")] | Annotated[ACPAgent, Tag("ACPAgent")],
    Discriminator(kind_of),
]
"""Discriminated union: either a regular Agent or an ACP-capable Agent."""


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class StartChildConversationRequest(BaseModel):
    """Payload to start a child conversation on the same backend as its parent.

    Sent by the ``start_child_conversation`` tool to a child-launch endpoint:
    the agent-server's ``POST /api/conversations/{id}/children`` by default, or
    an equivalent launcher supplied by the backend hosting the parent.
    """

    task: str = Field(
        min_length=1,
        description=(
            "Self-contained brief delivered to the child as its first user message."
        ),
    )
    title: str | None = Field(
        default=None, description="Optional title for the child conversation."
    )
    isolation: Literal["worktree", "shared"] = Field(
        default="worktree",
        description=(
            "Workspace isolation for the child. 'worktree' runs it in a git "
            "worktree carved from the parent's workspace when that workspace is a "
            "git repository with a usable base commit; otherwise it shares the "
            "parent's directory. 'shared' always uses the parent's directory. "
            "Backends that manage workspaces themselves may ignore this."
        ),
    )


class StartChildConversationResponse(BaseModel):
    """Result of a child conversation launch, returned to the parent agent."""

    conversation_id: UUID
    parent_conversation_id: UUID
    status: str = Field(description="Initial launch status reported by the backend.")
    title: str | None = None
    url: str | None = Field(
        default=None,
        description="Link to the child conversation, when the backend knows it.",
    )
    workspace: str | None = Field(
        default=None, description="Working directory of the child, when known."
    )
    isolation: Literal["worktree", "shared"] | None = Field(
        default=None, description="Workspace isolation actually applied, when known."
    )


class GitIdentity(BaseModel):
    """The name and email an agent's git commits are authored and committed as.

    Delivered as git's own environment variables (``GIT_AUTHOR_NAME``,
    ``GIT_COMMITTER_NAME``, ``GIT_AUTHOR_EMAIL``, ``GIT_COMMITTER_EMAIL``), so it
    applies to this conversation's processes only and never writes a repository's
    or the user's git config. A field left unset keeps whatever git would
    otherwise use for it.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str | None = Field(
        default=None,
        min_length=1,
        description="Author and committer name for the agent's commits.",
    )
    email: str | None = Field(
        default=None,
        min_length=1,
        description="Author and committer email for the agent's commits.",
    )

    @model_validator(mode="after")
    def _has_name_or_email(self) -> GitIdentity:
        if self.name is None and self.email is None:
            raise ValueError("git_identity needs a name, an email, or both")
        return self

    def to_env(self) -> dict[str, str]:
        """The identity as git environment variables."""
        env: dict[str, str] = {}
        if self.name is not None:
            env["GIT_AUTHOR_NAME"] = self.name
            env["GIT_COMMITTER_NAME"] = self.name
        if self.email is not None:
            env["GIT_AUTHOR_EMAIL"] = self.email
            env["GIT_COMMITTER_EMAIL"] = self.email
        return env


class AgentLaunchAdditions(BaseModel):
    """Add deployment context after agent resolution."""

    model_config = ConfigDict(extra="forbid")

    system_message_suffix_append: str | None = Field(
        default=None,
        max_length=32768,
        description=(
            "Deployment-controlled text appended to the resolved agent's "
            "system-message suffix."
        ),
    )
    skills: list[Skill] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "Deployment-supplied skills merged into the resolved agent's "
            "context. For a client that ships its own skill catalog and so "
            "cannot rely on the server's: an ``agent_profile_id`` launch sends "
            "no ``agent_settings``, leaving it no other way to supply them. "
            "Merged by name — a skill the resolved agent already carries wins, "
            "and the profile's ``disabled_skills`` deny-list still applies, so "
            "this cannot reintroduce something the profile turned off. None "
            "(the default) adds nothing."
        ),
    )
    git_identity: GitIdentity | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "Git identity for the agent's commits, such as the one a user "
            "entered in the client's settings. An OpenHands agent gets it in "
            "its terminal's environment and an ACP agent in its subprocess "
            "environment; an environment variable a profile already sets on "
            "the terminal tool wins over it. None (the default) leaves git to "
            "its own configuration."
        ),
    )
    selected_llm_profile_ref: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "LLM profile to use as the initial/default route for this "
            "conversation instead of the agent profile's own `llm_profile_ref`. "
            "If the selected agent profile scopes available LLM routes, the "
            "value must be one of those routes. Recorded in "
            "`launched_agent_profile`; the stored profile is not modified. "
            "Only valid with `agent_profile_id`."
        ),
    )
    llm_profile_ref: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "Deprecated alias for `selected_llm_profile_ref`. If both are set, "
            "they must be equal."
        ),
    )

    @model_validator(mode="after")
    def _selected_llm_aliases_agree(self) -> AgentLaunchAdditions:
        if (
            self.selected_llm_profile_ref is not None
            and self.llm_profile_ref is not None
            and self.selected_llm_profile_ref != self.llm_profile_ref
        ):
            raise ValueError(
                "selected_llm_profile_ref and llm_profile_ref must match "
                "when both are set"
            )
        return self

    @property
    def effective_selected_llm_profile_ref(self) -> str | None:
        return self.selected_llm_profile_ref or self.llm_profile_ref


class ConversationContainerOptions(BaseModel):
    """Resources for a conversation's container.

    Only the Docker runtime applies them, when it creates the conversation's
    container; a local conversation ignores them. An unset field keeps the
    server's configured limit; a set one replaces it and is not capped by it.
    """

    model_config = ConfigDict(extra="forbid")

    memory: str | None = Field(
        default=None,
        pattern=DOCKER_MEMORY_PATTERN,
        description=(
            "Container memory limit in `docker run --memory` syntax; replaces "
            "the server's limit and is not capped by it."
        ),
    )
    cpus: float | None = Field(
        default=None,
        ge=MIN_CONTAINER_CPUS,
        description=(
            "Number of CPUs the container may use (`docker run --cpus`); "
            "replaces the server's limit and is not capped by it."
        ),
    )
    browser: bool = Field(
        default=True,
        description=(
            "False turns the browser off. True cannot turn it on for an image "
            "without one."
        ),
    )


class ConversationWorktreeOptions(BaseModel):
    """How the server creates a conversation's worktree (``worktree=True``)."""

    model_config = ConfigDict(extra="forbid")

    base: WorktreeBase = Field(
        default="default_branch",
        description="What the worktree branches from; `ref` uses `ref`.",
    )
    ref: str | None = Field(
        default=None,
        pattern=GIT_REF_PATTERN,
        description="Branch, tag or commit to branch from when `base` is `ref`.",
    )
    branch_prefix: str = Field(
        default=DEFAULT_WORKTREE_BRANCH_PREFIX,
        pattern=GIT_BRANCH_PREFIX_PATTERN,
        description="Start of the worktree's branch name; the conversation id ends it.",
    )

    @model_validator(mode="after")
    def _ref_for_ref_base(self) -> ConversationWorktreeOptions:
        if self.base == "ref" and self.ref is None:
            raise ValueError("A `ref` base needs a `ref`")
        return self


class ConversationConfig(BaseModel):
    """Shared conversation configuration — everything except the agent.

    This is the common base for :class:`StartConversationRequest` (which adds the
    ``agent``/``agent_settings``/``agent_profile_id`` family) and the
    agent-server's ``StoredConversation`` (which does NOT persist the agent —
    the agent's single source of truth is ``ConversationState`` /
    ``base_state.json``). Keeping the agent off this base is what makes the
    duplication structurally impossible rather than something a reviewer has to
    remember to exclude.
    """

    workspace: LocalWorkspace = Field(
        ...,
        description="Working directory for agent operations and tool execution.",
    )
    worktree: bool = Field(
        default=False,
        description=(
            "If true and the workspace is already inside a git repository, create "
            "a dedicated git worktree for this conversation under the server's "
            "conversation worktree root (by default "
            "`/tmp/conversation-worktrees/<conversation_id>/<project_name>`)."
        ),
    )
    worktree_options: ConversationWorktreeOptions | None = Field(
        default=None,
        description="How the worktree is created (`worktree=True`); unset: defaults.",
    )
    conversation_id: UUID | None = Field(
        default=None,
        description=(
            "Optional conversation ID. If not provided, a random UUID will be "
            "generated."
        ),
    )
    parent_conversation_id: UUID | None = Field(
        default=None,
        description=(
            "Optional ID of an existing conversation that owns this one. The "
            "parent must already exist and share this conversation's workspace."
        ),
    )
    confirmation_policy: ConfirmationPolicyBase = Field(
        default=NeverConfirm(),
        description="Controls when the conversation will prompt the user before "
        "continuing. Defaults to never.",
    )
    security_analyzer: SecurityAnalyzerBase | None = Field(
        default=None,
        description="Optional security analyzer to evaluate action risks.",
    )
    initial_message: SendMessageRequest | None = Field(
        default=None, description="Initial message to pass to the LLM"
    )
    max_iterations: int = Field(
        default=500,
        ge=1,
        description="If set, the max number of iterations the agent will run "
        "before stopping. This is useful to prevent infinite loops.",
    )
    stuck_detection: bool = Field(
        default=True,
        description="If true, the conversation will use stuck detection to "
        "prevent infinite loops.",
    )
    secrets: dict[str, SecretSource] = Field(
        default_factory=dict,
        description="Secrets available in the conversation",
    )
    secrets_encrypted: bool = Field(
        default=False,
        description=(
            "If true, indicates that secret values in the agent configuration "
            "are cipher-encrypted and should be decrypted by the server before "
            "use. This enables secure round-tripping of settings through "
            "untrusted clients (e.g., frontend) that received encrypted values "
            "via the X-Expose-Secrets header. "
            "Flow: client calls GET /api/settings with X-Expose-Secrets: encrypted "
            "to receive cipher-encrypted secrets, then passes them in the agent "
            "config with secrets_encrypted=True so the server can decrypt them."
        ),
    )
    tool_module_qualnames: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Mapping of tool names to their module qualnames from the client's "
            "registry. These modules will be dynamically imported on the server "
            "to register the tools for this conversation."
        ),
    )
    client_tools: list[ClientToolSpec] = Field(
        default_factory=list,
        description=(
            "Tools defined by the client via JSON spec. These tools have "
            "no server-side executor — when the agent calls them, an "
            "ActionEvent is emitted over the WebSocket and the client "
            "handles execution. The SDK returns an acknowledgment "
            "observation immediately."
        ),
    )
    agent_launch_additions: AgentLaunchAdditions | None = Field(
        default=None,
        description=(
            "Deployment context applied after agent or Agent Profile "
            "resolution. The stored Agent Profile is not modified."
        ),
    )
    agent_definitions: list[AgentDefinition] = Field(
        default_factory=list,
        description=(
            "Agent definitions from the client's registry. These are "
            "registered on the server so that task tools "
            "can see user-registered subagents."
        ),
    )
    plugins: list[PluginSource] | None = Field(
        default=None,
        description=(
            "List of plugins to load for this conversation. Plugins are loaded "
            "and their skills/MCP config are merged into the agent. "
            "Hooks are extracted and stored for runtime execution."
        ),
    )
    hook_config: HookConfig | None = Field(
        default=None,
        description=(
            "Optional hook configuration for this conversation. Hooks are shell "
            "scripts that run at key lifecycle events (PreToolUse, PostToolUse, "
            "UserPromptSubmit, Stop, etc.). If both hook_config and plugins are "
            "provided, they are merged with explicit hooks running before plugin "
            "hooks."
        ),
    )
    tags: ConversationTags = Field(
        default_factory=dict,
        description=(
            "Key-value tags for the conversation. Keys must be lowercase "
            "alphanumeric. Values are arbitrary strings up to 256 characters."
        ),
    )
    user_id: str | None = Field(
        default=None,
        description=(
            "Optional user ID supplied by the hosting deployment, used to "
            "correlate this conversation with the identity that deployment "
            "already established. When set it is passed to "
            "Laminar.set_trace_user_id() so traces can be queried by user, "
            "and — where a host has enabled product analytics — it is reused "
            "verbatim as the analytics correlation id so events attach to the "
            "existing person rather than creating a duplicate identity. It is "
            "never generated by the SDK, and is omitted entirely when unset."
        ),
    )
    observability_metadata: ConversationObservabilityMetadata = Field(
        default_factory=dict,
        description=(
            "Trace-level metadata to attach to observability backends. Values must "
            "be scalars or homogeneous scalar lists supported by OpenTelemetry."
        ),
    )
    observability_tags: ConversationObservabilityTags = Field(
        default_factory=list,
        description="Tags to attach to the conversation root observability span.",
    )
    observability_span_name: ConversationObservabilitySpanName = Field(
        default="conversation",
        description=(
            "Optional named child span to emit under the conversation root. Use "
            "stable, low-cardinality names because observability backends may use "
            "span names for grouping or signal routing."
        ),
    )
    observability_parent_span_context: str | None = Field(
        default=None,
        description=(
            "Serialized parent span context used to attach this conversation to "
            "an upstream automation or integration trace."
        ),
    )

    autotitle: bool = Field(
        default=True,
        description=(
            "If true, automatically generate a title for the conversation from "
            "the first user message. Precedence: title_llm_profile (if set and "
            "loads) → agent.llm → message truncation."
        ),
    )
    title_llm_profile: str | None = Field(
        default=None,
        description=(
            "Optional LLM profile name for title generation. If set, the LLM "
            "is loaded from LLMProfileStore (~/.openhands/profiles/) and used "
            "for LLM-based title generation. This enables using a fast/cheap "
            "model for titles regardless of the agent's main model. If not "
            "set (or profile loading fails), title generation falls back to "
            "the agent's LLM."
        ),
    )
    prompt: str | None = Field(
        default=None,
        description=(
            "Optional prompt that replaces the default title-generation user "
            "message. Use {conversation_content} to place the first user "
            "message and {max_length} to place the title length limit. If the "
            "conversation placeholder is omitted, the message is appended "
            "automatically. Empty or unset values use the default prompt."
        ),
    )


class StartConversationRequest(ConversationConfig):
    """Payload to create a new conversation.

    Extends :class:`ConversationConfig` with the agent source: a stored Agent
    Profile (``agent_profile_id``), resolved agent settings
    (``agent_settings``), or an ``agent`` built in code. The
    server turns the source into the conversation's agent at launch; this model
    only checks that exactly one source is given.

    Note: the agent and budget live here on the *request*, deliberately not on
    ``ConversationConfig``. The persisted record (``StoredConversation``) does
    not carry them — their single source of truth is ``ConversationState`` /
    ``base_state.json``.
    """

    agent_settings: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Reference-free agent settings, validated with the AgentSettingsBase "
            "`agent_kind` discriminator. The server builds the agent from them "
            "at launch. Ignored when `agent` is set."
        ),
    )
    agent_profile_id: UUID | None = Field(
        default=None,
        description=(
            "Stored Agent Profile to launch. The server resolves it with its own "
            "stores. Mutually exclusive with the other agent sources."
        ),
    )
    agent: AgentBase = Field(default=cast(AgentBase, None))
    max_budget_per_run: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        description=(
            "Hard cost ceiling in USD, checked against the conversation's "
            "accumulated LLM cost across all of its LLMs after each agent step, "
            "so a step may overshoot it. Despite the name, accumulated cost does "
            "not reset between runs. When reached, the run stops with a "
            "`MaxBudgetReached` error. `None` disables the check."
        ),
    )
    conversation_runtime: ConversationRuntime | None = Field(
        default=None,
        description=(
            "Runtime that executes this conversation. Unset uses the server's "
            "configured `conversation_runtime`; another value is only accepted "
            "when the server lists it in `available_conversation_runtimes`."
        ),
    )
    container: ConversationContainerOptions | None = Field(
        default=None,
        description="Resources for the conversation's container (Docker runtime).",
    )

    @model_validator(mode="before")
    @classmethod
    def _normalize_agent_source(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        # An explicit null means "not this source"; ``agent`` has no nullable
        # type of its own.
        payload: dict[str, Any] = {
            name: value
            for name, value in data.items()
            if value is not None or name not in ("agent", "agent_settings")
        }
        other_sources = [
            name
            for name in ("agent", "agent_settings")
            if payload.get(name) is not None
        ]
        if payload.get("agent_profile_id") is not None and other_sources:
            raise ValueError(
                "`agent_profile_id` is mutually exclusive with "
                + ", ".join(f"`{name}`" for name in other_sources)
            )
        if payload.get("agent") is not None:
            payload["agent_settings"] = None
        if payload.get("agent") is None and payload.get("agent_settings") is not None:
            try:
                validate_agent_settings(payload["agent_settings"])
            except (TypeError, ValueError) as exc:
                raise ValueError(str(exc)) from exc
        elif isinstance(payload.get("agent"), dict):
            agent_payload = dict(payload["agent"])
            if "kind" not in agent_payload and "llm" in agent_payload:
                agent_payload["kind"] = "Agent"
            payload["agent"] = agent_payload
        return payload

    @model_validator(mode="after")
    def _require_agent(self) -> StartConversationRequest:
        has_profile = self.agent_profile_id is not None
        if not has_profile and self.agent is None and self.agent_settings is None:
            raise ValueError(
                "One of `agent`, `agent_settings`, or `agent_profile_id` must be"
                " provided"
            )
        additions = self.agent_launch_additions
        if (
            additions is not None
            and additions.effective_selected_llm_profile_ref
            and not has_profile
        ):
            raise ValueError(
                "`agent_launch_additions.selected_llm_profile_ref` requires "
                "`agent_profile_id`"
            )
        return self

    @field_serializer("agent", mode="wrap")
    def _serialize_agent(self, value: AgentBase | None, handler: Any) -> Any:
        if value is None:
            return None
        return handler(value)
