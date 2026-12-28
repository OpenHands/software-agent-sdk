from __future__ import annotations

import copy
import itertools
import os
import shutil
from collections.abc import Callable, Mapping, Sequence
from enum import Enum
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Literal,
    Self,
    TypeVar,
    get_args,
    get_origin,
)
from uuid import UUID

from pydantic import (
    BaseModel,
    Discriminator,
    Field,
    SecretStr,
    Tag,
    TypeAdapter,
    field_validator,
    model_validator,
)
from pydantic.fields import FieldInfo

from openhands.sdk.agent.base import AgentBase
from openhands.sdk.context.agent_context import AgentContext
from openhands.sdk.conversation.message_request import SendMessageRequest
from openhands.sdk.conversation.types import (
    ConversationObservabilityMetadata,
    ConversationObservabilitySpanName,
    ConversationObservabilityTags,
)
from openhands.sdk.hooks import HookConfig
from openhands.sdk.llm import LLM
from openhands.sdk.llm.meta_profile_store import MetaProfile
from openhands.sdk.llm.utils.openhands_provider import (
    canonicalize_openhands_llm_payload,
)
from openhands.sdk.logger import get_logger
from openhands.sdk.mcp.config import (
    MCPOAuthState,
    MCPServer,
    drop_mcp_servers_without_endpoint,
)
from openhands.sdk.plugin import PluginSource
from openhands.sdk.subagent.schema import AgentDefinition
from openhands.sdk.tool import Tool
from openhands.sdk.tool.builtins import BUILT_IN_TOOLS, ClassifyAndSwitchLLMTool
from openhands.sdk.tool.defaults import (
    drop_retired_tool_switches,
    effective_builtin_class,
    fold_retired_tool_switches,
    merge_duplicate_tools,
    resolve_tool_specs,
)
from openhands.sdk.utils.command import which_on_windows_path
from openhands.sdk.utils.pydantic_secrets import SecretField, client_context
from openhands.sdk.workspace import LocalWorkspace

from .acp_providers import (
    ACPFileSecretSpec,
    ACPProviderInfo,
    default_acp_file_secrets,
    get_acp_provider,
)
from .metadata import (
    SETTINGS_METADATA_KEY,
    SETTINGS_SECTION_METADATA_KEY,
    SettingProminence,
    SettingsFieldMetadata,
    SettingsSectionMetadata,
)


if TYPE_CHECKING:
    from openhands.sdk.agent import ACPAgent, Agent
    from openhands.sdk.context.condenser import CondenserBase, LLMSummarizingCondenser
    from openhands.sdk.critic.base import CriticBase


logger = get_logger(__name__)


SettingsValueType = Literal[
    "string",
    "integer",
    "number",
    "boolean",
    "array",
    "object",
]
SettingsChoiceValue = bool | int | float | str


class SettingsChoice(BaseModel):
    value: SettingsChoiceValue
    label: str


class SettingsFieldSchema(BaseModel):
    key: str
    label: str
    description: str | None = None
    section: str
    section_label: str
    value_type: SettingsValueType
    default: Any = None
    prominence: SettingProminence = SettingProminence.MINOR
    depends_on: list[str] = Field(default_factory=list)
    secret: bool = False
    choices: list[SettingsChoice] = Field(default_factory=list)
    variant: str | None = Field(
        default=None,
        description=(
            "When set, the field only applies to the named ``AgentSettings`` "
            "variant (``'openhands'`` or ``'acp'``). The GUI filters fields by the "
            "user's current variant; fields with ``variant=None`` are shown "
            "regardless."
        ),
    )


class SettingsSectionSchema(BaseModel):
    key: str
    label: str
    fields: list[SettingsFieldSchema]
    variant: str | None = Field(
        default=None,
        description=(
            "When set, this section only applies to the named ``AgentSettings`` "
            "variant (e.g. ``'openhands'`` or ``'acp'``). The GUI filters sections by "
            "the current ``agent_kind`` value; sections with ``variant=None`` "
            "are always shown."
        ),
    )


class SettingsSchema(BaseModel):
    model_name: str
    sections: list[SettingsSectionSchema]


CriticMode = Literal["finish_and_message", "all_actions"]
SecurityAnalyzerType = Literal["llm", "none"]
WorktreeBase = Literal["default_branch", "head", "ref"]
"""What a conversation worktree branches from: the repository's default branch
(fetched from ``origin`` when there is one), the checkout's current ``HEAD``, or
a given ref."""
DEFAULT_WORKTREE_BRANCH_PREFIX = "openhands/"
"""Worktree branches are named ``<prefix><conversation id>``."""
GIT_REF_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._/-]*$"
"""A branch, tag or commit name. It never starts with ``-``, so git cannot read
it as an option."""
GIT_BRANCH_PREFIX_PATTERN = r"^([A-Za-z0-9][A-Za-z0-9._/-]*)?$"
"""A branch name prefix, possibly empty, under the same rule."""
ConversationRuntime = Literal["local", "docker"]
"""Where a conversation runs: on the agent-server's host or in its own container."""
DefaultRuntime = Literal["local", "worktree", "docker"]
"""Where new conversations run by default: the workspace on the host, a new git
worktree of it on the host, or their own container."""
DOCKER_MEMORY_PATTERN = r"^\d+(\.\d+)? ?[kKmMgGtTpP]?[iI]?[bB]?$"
"""What `docker run --memory` accepts (Docker's `RAMInBytes`), e.g. `512m`, `4g`."""
MIN_CONTAINER_CPUS = 0.01
"""The smallest `docker run --cpus` value Docker accepts."""


type CondenserKind = Literal["llm_summarizing", "no_op"]


class CondenserSettings(BaseModel):
    """Shared base for condenser-settings variants.

    Use :data:`CondenserSettingsConfig` for fields that may hold any supported
    condenser-settings variant.
    """

    condenser_kind: CondenserKind = Field(
        default="llm_summarizing",
        description="Discriminator for the condenser settings union.",
        json_schema_extra={SETTINGS_METADATA_KEY: SettingsFieldMetadata().model_dump()},
    )
    enabled: bool = Field(
        default=True,
        description="Enable conversation memory condensation.",
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Enable memory condensation",
                prominence=SettingProminence.CRITICAL,
            ).model_dump()
        },
    )
    max_size: int = Field(
        default=240,
        ge=20,
        description=(
            "Maximum number of events kept before the condenser runs. "
            "Kept on the base settings class for compatibility; concrete "
            "condenser-settings variants may opt out when this does not apply."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Max size",
                prominence=SettingProminence.MINOR,
                depends_on=("enabled",),
            ).model_dump()
        },
    )

    def build_condenser(self, llm: LLM) -> CondenserBase | None:
        """Create a condenser from these settings, or ``None`` if disabled."""
        raise NotImplementedError(
            f"{type(self).__name__} must implement build_condenser()"
        )


class LLMSummarizingCondenserSettings(CondenserSettings):
    """Settings for the default LLM summarizing condenser."""

    condenser_kind: Literal["llm_summarizing"] = Field(  # type: ignore[reportIncompatibleVariableOverride]
        default="llm_summarizing",
        description=(
            "Discriminator for the condenser settings union. ``'llm_summarizing'`` "
            "selects the default LLM summarizing condenser."
        ),
        json_schema_extra={SETTINGS_METADATA_KEY: SettingsFieldMetadata().model_dump()},
    )
    max_tokens: int | None = Field(
        default=None,
        gt=0,
        description=(
            "Maximum number of tokens allowed before the condenser runs. "
            "When unset, condensation is only based on event count."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Max tokens",
                prominence=SettingProminence.MINOR,
                depends_on=("enabled",),
            ).model_dump()
        },
    )
    keep_first: int = Field(
        default=2,
        ge=0,
        description="Minimum number of initial events to preserve before condensation.",
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Keep first",
                prominence=SettingProminence.MINOR,
                depends_on=("enabled",),
            ).model_dump()
        },
    )
    minimum_progress: float = Field(
        default=0.1,
        gt=0.0,
        lt=1.0,
        description=(
            "Minimum fraction of events that must be condensed for condensation "
            "to be considered successful."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Minimum progress",
                prominence=SettingProminence.MINOR,
                depends_on=("enabled",),
            ).model_dump()
        },
    )
    hard_context_reset_max_retries: int = Field(
        default=5,
        gt=0,
        description="Number of hard context reset attempts before raising an error.",
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Hard reset retries",
                prominence=SettingProminence.MINOR,
                depends_on=("enabled",),
            ).model_dump()
        },
    )
    hard_context_reset_context_scaling: float = Field(
        default=0.8,
        gt=0.0,
        lt=1.0,
        description=(
            "Factor used to reduce event string size after a hard context reset "
            "summarization failure."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Hard reset scaling",
                prominence=SettingProminence.MINOR,
                depends_on=("enabled",),
            ).model_dump()
        },
    )

    def build_condenser(self, llm: LLM) -> LLMSummarizingCondenser | None:
        """Create a condenser from these settings, or ``None`` if disabled."""
        if not self.enabled:
            return None

        from openhands.sdk.context.condenser import LLMSummarizingCondenser

        condenser_llm = llm.model_copy(update={"usage_id": "condenser"})
        condenser_kwargs = self.model_dump(
            exclude={"enabled", "condenser_kind"},
            exclude_none=True,
        )
        # If the user didn't explicitly configure a condenser token limit, inherit
        # the agent LLM's effective max input tokens so condensation can be
        # triggered by token count, not just event count.
        if "max_tokens" not in self.model_fields_set:
            effective_max_input_tokens = llm.effective_max_input_tokens
            if effective_max_input_tokens is not None:
                condenser_kwargs["max_tokens"] = effective_max_input_tokens
        return LLMSummarizingCondenser(llm=condenser_llm, **condenser_kwargs)


class NoOpCondenserSettings(CondenserSettings):
    """Settings for a condenser that leaves conversation views unchanged."""

    max_size: ClassVar[int] = 240  # type: ignore[reportIncompatibleVariableOverride]
    condenser_kind: Literal["no_op"] = Field(  # type: ignore[reportIncompatibleVariableOverride]
        default="no_op",
        description=(
            "Discriminator for the condenser settings union. ``'no_op'`` selects "
            "a condenser that leaves conversation views unchanged."
        ),
        json_schema_extra={SETTINGS_METADATA_KEY: SettingsFieldMetadata().model_dump()},
    )

    def build_condenser(self, llm: LLM) -> CondenserBase | None:  # noqa: ARG002
        """Create a condenser from these settings, or ``None`` if disabled."""
        if not self.enabled:
            return None

        from openhands.sdk.context.condenser import NoOpCondenser

        return NoOpCondenser()


class ContextCompactingSettings(BaseModel):
    """Server-level settings for context compaction (summarization).

    Unlike :class:`CondenserSettings` (which live per-conversation in
    ``AgentSettings.condenser``), these settings are server-level: they apply
    to every conversation started by this agent server regardless of the
    model the conversation itself runs on.

    The single most important knob is :attr:`llm`: when set, context
    compaction is always executed on this LLM (for example a dedicated,
    stable endpoint such as ``GPU0``), instead of reusing the conversation
    model. This keeps compaction on a predictable endpoint even when the
    active conversation model is busy or on a different endpoint.
    """

    enabled: bool = Field(
        default=True,
        description=(
            "Enable server-level context compaction. When disabled, no "
            "summarizing condenser is built for any conversation."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Enable context compaction",
                prominence=SettingProminence.CRITICAL,
            ).model_dump()
        },
    )
    llm: LLM | None = Field(
        default=None,
        description=(
            "LLM to use for context compaction. When set, compaction always "
            "runs on this model (including its base_url/api_key), independent "
            "of the model the conversation itself uses. Leave ``None`` to "
            "fall back to the conversation's own model."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Compaction LLM",
                prominence=SettingProminence.CRITICAL,
            ).model_dump()
        },
    )

    def build_condenser(self, llm: LLM) -> CondenserBase | None:
        """Create a condenser, honoring a dedicated compaction LLM when set.

        ``llm`` is the conversation model; it is only used as a fallback for
        the compaction token budget and (when no dedicated LLM is configured)
        as the compaction model itself.
        """
        if not self.enabled:
            return None

        from openhands.sdk.context.condenser import LLMSummarizingCondenser

        # A dedicated compaction LLM wins over the conversation model. This
        # is the whole point of the server-level ``context_compacting``
        # section: compaction always runs on one predictable endpoint even
        # when the conversation runs on a different (or busy) model.
        base_llm = self.llm if self.llm is not None else llm
        condenser_llm = base_llm.model_copy(update={"usage_id": "condenser"})

        condenser_kwargs = self.model_dump(
            exclude={"enabled", "llm"}, exclude_none=True
        )
        if "max_tokens" not in self.model_fields_set:
            effective_max_input_tokens = base_llm.effective_max_input_tokens
            if effective_max_input_tokens is not None:
                condenser_kwargs["max_tokens"] = effective_max_input_tokens
        return LLMSummarizingCondenser(llm=condenser_llm, **condenser_kwargs)



def _condenser_settings_discriminator(value: Any) -> str:
    """Discriminator for :data:`CondenserSettingsConfig`.

    Existing payloads predate ``condenser_kind`` and carried only the default
    LLM summarizing condenser fields. Treat missing discriminators as
    ``'llm_summarizing'`` so those payloads continue to validate.
    """
    if isinstance(value, CondenserSettings):
        return value.condenser_kind
    if isinstance(value, dict):
        return value.get("condenser_kind", "llm_summarizing")
    return "llm_summarizing"


CondenserSettingsConfig = Annotated[
    Annotated[LLMSummarizingCondenserSettings, Tag("llm_summarizing")]
    | Annotated[NoOpCondenserSettings, Tag("no_op")],
    Discriminator(_condenser_settings_discriminator),
]
"""Discriminated union over the condenser-settings variants."""


class VerificationSettings(BaseModel):
    """Critic and iterative-refinement settings for the agent."""

    # -- Critic --
    critic_enabled: bool = Field(
        default=False,
        description="Enable critic evaluation for the agent.",
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Enable critic",
                prominence=SettingProminence.CRITICAL,
            ).model_dump()
        },
    )
    critic_mode: CriticMode = Field(
        default="finish_and_message",
        description="When critic evaluation should run.",
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Critic mode",
                prominence=SettingProminence.MINOR,
                depends_on=("critic_enabled",),
            ).model_dump()
        },
    )
    enable_iterative_refinement: bool = Field(
        default=False,
        description=(
            "Automatically retry tasks when critic scores fall below the threshold."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Enable iterative refinement",
                prominence=SettingProminence.CRITICAL,
                depends_on=("critic_enabled",),
            ).model_dump()
        },
    )
    critic_threshold: float = Field(
        default=0.6,
        ge=0.0,
        le=1.0,
        description="Critic success threshold used for iterative refinement.",
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Critic threshold",
                prominence=SettingProminence.MINOR,
                depends_on=("critic_enabled", "enable_iterative_refinement"),
            ).model_dump()
        },
    )
    max_refinement_iterations: int = Field(
        default=3,
        ge=1,
        description="Maximum number of refinement attempts after critic feedback.",
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Max refinement iterations",
                prominence=SettingProminence.MINOR,
                depends_on=("critic_enabled", "enable_iterative_refinement"),
            ).model_dump()
        },
    )

    # -- Critic deployment --
    critic_server_url: str | None = Field(
        default=None,
        description=(
            "Override the critic service URL. "
            "When None, the APIBasedCritic default is used."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Critic server URL",
                prominence=SettingProminence.MINOR,
                depends_on=("critic_enabled",),
            ).model_dump()
        },
    )
    critic_model_name: str | None = Field(
        default=None,
        description=(
            "Override the critic model name. "
            "When None, the APIBasedCritic default is used."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Critic model name",
                prominence=SettingProminence.MINOR,
                depends_on=("critic_enabled",),
            ).model_dump()
        },
    )
    critic_api_key: Annotated[
        str | SecretStr | None, SecretField(serialized_as=Any)
    ] = Field(
        default=None,
        description=(
            "API key used to authenticate with the critic service. "
            "When None, the LLM's ``api_key`` is reused, which preserves "
            "the auto-configuration path for the All-Hands LLM proxy."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Critic API Key",
                prominence=SettingProminence.CRITICAL,
                depends_on=("critic_enabled",),
            ).model_dump()
        },
    )


class ACPVerificationSettings(BaseModel):
    """The server-wide part of :class:`VerificationSettings`."""

    critic_api_key: Annotated[
        str | SecretStr | None, SecretField(serialized_as=Any)
    ] = Field(
        default=None,
        description=(
            "API key used to authenticate with the critic service. ACP agents "
            "run no critic; the key is kept for OpenHands profiles on this server."
        ),
    )


def _default_llm_settings() -> LLM:
    model = LLM.model_fields["model"].get_default()
    assert isinstance(model, str)
    return LLM(model=model)


_RequestT = TypeVar("_RequestT")

type AgentKind = Literal["openhands", "llm", "acp"]
AGENT_SETTINGS_SCHEMA_VERSION = 11
CONVERSATION_SETTINGS_SCHEMA_VERSION = 1

_RUNTIME_SECTION_METADATA = SettingsSectionMetadata(
    key="runtime", label="Runtime"
).model_dump()


class AgentSettingsBase(BaseModel):
    """Shared base for all agent-settings variants.

    Provides the pieces common to every variant:

    - :attr:`schema_version` — used for persisted-payload migrations.
    - :meth:`export_schema` — structured field description for UIs.
    - :meth:`from_persisted` — load persisted settings through migrations.
    - :meth:`create_agent` — canonical construction path; concrete subclasses
      must override this.

    The ``llm`` field is intentionally *not* hoisted here: only
    :class:`OpenHandsAgentSettings` calls an LLM.

    Use :data:`AgentSettingsConfig` as the type for fields that may hold
    either the :class:`OpenHandsAgentSettings` or :class:`ACPAgentSettings`
    variant. Use :func:`validate_agent_settings` to validate raw payloads.
    """

    schema_version: int = Field(default=AGENT_SETTINGS_SCHEMA_VERSION, ge=1)
    agent_kind: AgentKind = Field(
        default="openhands",
        description="Discriminator for the agent settings union.",
    )

    @classmethod
    def export_schema(cls) -> SettingsSchema:
        """Export a structured schema describing configurable settings."""
        return export_settings_schema(cls)

    @classmethod
    def from_persisted(
        cls,
        data: Any,
        *,
        context: Mapping[str, Any] | None = None,
    ) -> Self:
        """Load persisted agent settings into this concrete variant.

        Applies registered schema migrations, then validates the migrated
        payload against ``cls`` directly. This method is intended for concrete
        subclasses; callers that want union dispatch across settings variants
        should use :func:`validate_agent_settings`. Current-schema payloads
        with the deprecated ``agent_kind='llm'`` discriminator are rejected by
        :meth:`OpenHandsAgentSettings.from_persisted`.

        When loading an encrypted persisted mapping, pass the same validation
        context used to write it (for example ``cipher_context(cipher)``) so
        secret-bearing fields can be decrypted. An already-validated instance
        of this concrete variant is returned unchanged, preserving its secrets
        without a lossy serialization round trip.

        Returns:
            An instance of ``cls``.

        Raises:
            TypeError: If *data* is not a mapping/BaseModel or has a
                non-integer ``schema_version``.
            ValueError: If ``schema_version`` is negative, newer than
                supported, or cannot be migrated.
            pydantic.ValidationError: If the migrated payload is invalid for
                ``cls``.
        """
        if isinstance(data, cls):
            return data
        if isinstance(data, BaseModel):
            data = data.model_dump(mode="json", context=client_context("plaintext"))
        payload = _migrate_agent_settings_payload(data, persisted=True)
        return cls.model_validate(payload, context=context)

    def create_agent(self) -> AgentBase:
        """Build an agent from these settings.

        Subclasses (:class:`OpenHandsAgentSettings`, :class:`ACPAgentSettings`)
        override this to return the appropriate
        :class:`~openhands.sdk.agent.base.AgentBase` subclass.
        Calling this on the base class directly raises :exc:`NotImplementedError`.
        """
        raise NotImplementedError(
            f"{type(self).__name__} must implement create_agent()"
        )


PersistedSettingsMigrator = Callable[[dict[str, Any]], dict[str, Any]]


def _copy_persisted_payload(data: Any) -> dict[str, Any]:
    if isinstance(data, BaseModel):
        payload = data.model_dump(mode="json")
        if not isinstance(payload, dict):
            raise TypeError("Persisted settings payload must serialize to a mapping.")
        return payload
    if isinstance(data, Mapping):
        return dict(data)
    raise TypeError("Persisted settings payload must be a mapping or BaseModel.")


def _apply_persisted_migrations(
    data: Any,
    *,
    current_version: int,
    migrations: dict[int, PersistedSettingsMigrator],
    payload_name: str,
) -> dict[str, Any]:
    payload = _copy_persisted_payload(data)
    version_raw = payload.get("schema_version", 0)
    if version_raw is None:
        version = 0
    elif isinstance(version_raw, int) and not isinstance(version_raw, bool):
        version = version_raw
    else:
        raise TypeError(
            f"{payload_name} schema_version must be an integer, got "
            f"{type(version_raw).__name__}."
        )

    if version < 0:
        raise ValueError(f"{payload_name} schema_version must be non-negative.")
    if version > current_version:
        raise ValueError(
            f"{payload_name} schema_version {version} is newer than supported "
            f"version {current_version}."
        )

    while version < current_version:
        migrate = migrations.get(version)
        if migrate is None:
            raise ValueError(
                f"No migration registered for {payload_name} schema_version {version}."
            )
        payload = migrate(dict(payload))
        next_version = payload.get("schema_version")
        if not isinstance(next_version, int) or isinstance(next_version, bool):
            raise ValueError(
                f"Migration for {payload_name} schema_version {version} did not "
                "produce a valid integer schema_version."
            )
        if next_version <= version:
            raise ValueError(
                f"Migration for {payload_name} schema_version {version} did not "
                "advance the schema_version."
            )
        version = next_version

    return payload


def _migrate_agent_settings_v0_to_v1(payload: dict[str, Any]) -> dict[str, Any]:
    migrated = dict(payload)
    migrated["schema_version"] = 1
    migrated.setdefault("agent_kind", _agent_settings_discriminator(migrated))
    return migrated


def _migrate_agent_settings_v1_to_v2(payload: dict[str, Any]) -> dict[str, Any]:
    """Canonicalize the deprecated ``agent_kind: 'llm'`` discriminator to
    ``'openhands'``.

    Before the v1.19.0 ``LLMAgentSettings`` → ``OpenHandsAgentSettings`` rename,
    persisted payloads carried ``agent_kind: 'llm'``. The two classes are
    field-compatible (``LLMAgentSettings`` is a subclass of
    ``OpenHandsAgentSettings`` that only narrows the discriminator literal),
    and ``LLMAgentSettings``'s import aliases were removed in v1.24.0. Rewriting
    the discriminator on read lets callers that explicitly validate as
    ``OpenHandsAgentSettings`` (the canonical class) accept legacy data
    without losing any fields.
    """
    migrated = dict(payload)
    migrated["schema_version"] = 2
    if migrated.get("agent_kind") == "llm":
        migrated["agent_kind"] = "openhands"
    return migrated


def _migrate_agent_settings_v2_to_v3(payload: dict[str, Any]) -> dict[str, Any]:
    """Drop deprecated verification fields moved to ``ConversationSettings``."""
    migrated = dict(payload)
    verification = migrated.get("verification")
    if isinstance(verification, Mapping):
        verification = dict(verification)
        verification.pop("confirmation_mode", None)
        verification.pop("security_analyzer", None)
        migrated["verification"] = verification
    migrated["schema_version"] = 3
    return migrated


def _migrate_agent_settings_v3_to_v4(payload: dict[str, Any]) -> dict[str, Any]:
    migrated = dict(payload)
    llm = migrated.get("llm")
    if isinstance(llm, dict):
        migrated["llm"] = canonicalize_openhands_llm_payload(llm)
    migrated["schema_version"] = 4
    return migrated


def _migrate_agent_settings_v4_to_v5(payload: dict[str, Any]) -> dict[str, Any]:
    """Persist MCP settings in the SDK-native server map/auth shape."""

    migrated = dict(payload)
    mcp_config = migrated.get("mcp_config")
    if isinstance(mcp_config, Mapping):
        migrated["mcp_config"] = _migrate_mcp_config_to_server_map(mcp_config)
    migrated["schema_version"] = 5
    return migrated


def _migrate_agent_settings_v5_to_v6(payload: dict[str, Any]) -> dict[str, Any]:
    """Drop the deprecated ``llm.modify_params`` compatibility field.

    ``LLM.modify_params`` was deprecated in v1.42.0 and removed in v1.47.0
    (LiteLLM parameter modification is enabled process-wide). Persisted payloads
    written by older releases still carry ``llm.modify_params``; drop it here so
    the migrated payload is a clean current-schema shape. (``LLM`` itself uses
    ``extra="ignore"``, so an un-migrated field would also be dropped on load,
    but migrations should still emit canonical payloads rather than lean on
    lenient validation.)
    """
    migrated = dict(payload)
    llm = migrated.get("llm")
    if isinstance(llm, Mapping):
        llm = dict(llm)
        llm.pop("modify_params", None)
        migrated["llm"] = llm
    migrated["schema_version"] = 6
    return migrated


def _migrate_agent_settings_v6_to_v7(payload: dict[str, Any]) -> dict[str, Any]:
    """Drop the deprecated ``llm`` from ACP settings."""
    migrated = dict(payload)
    if migrated.get("agent_kind") == "acp":
        migrated.pop("llm", None)
    migrated["schema_version"] = 7
    return migrated


def _migrate_agent_settings_v7_to_v8(payload: dict[str, Any]) -> dict[str, Any]:
    """Fold the retired tool switches into ``tools``."""
    if payload.get("agent_kind", "openhands") == "acp":
        migrated = drop_retired_tool_switches(payload)
    else:
        migrated = fold_retired_tool_switches(payload)
    migrated["schema_version"] = 8
    return migrated


def _migrate_agent_settings_v8_to_v9(payload: dict[str, Any]) -> dict[str, Any]:
    """Discard retired input fields without restoring their former behavior."""
    migrated = drop_retired_tool_switches(payload)
    if payload.get("agent_kind", "openhands") == "acp":
        migrated.pop("llm", None)
    migrated["schema_version"] = 9
    return migrated


def _migrate_agent_settings_v9_to_v10(payload: dict[str, Any]) -> dict[str, Any]:
    """Drop stored MCP servers that have neither ``command`` nor ``url``.

    Before v10 the settings API stored such a server (``{"enabled": true}``);
    ``MCPServer`` now rejects it, so drop it with a warning on load instead of
    failing to load the whole settings file.
    """
    migrated = dict(payload)
    mcp_config = migrated.get("mcp_config")
    if isinstance(mcp_config, Mapping):
        migrated["mcp_config"] = drop_mcp_servers_without_endpoint(mcp_config)
    migrated["schema_version"] = 10
    return migrated


def _rename_log_completions(llm: Any) -> Any:
    if not isinstance(llm, Mapping) or "log_completions" not in llm:
        return llm
    renamed = dict(llm)
    legacy = renamed.pop("log_completions")
    renamed.setdefault("log_completions_to_file", legacy)
    return renamed


def _migrate_agent_settings_v10_to_v11(payload: dict[str, Any]) -> dict[str, Any]:
    """Move the removed ``llm.log_completions`` key to ``log_completions_to_file``."""
    migrated = dict(payload)
    if "llm" in migrated:
        migrated["llm"] = _rename_log_completions(migrated["llm"])
    profile_llms = migrated.get("meta_profile_llms")
    if isinstance(profile_llms, Mapping):
        migrated["meta_profile_llms"] = {
            name: _rename_log_completions(llm) for name, llm in profile_llms.items()
        }
    migrated["schema_version"] = 11
    return migrated


def _migrate_agent_settings_payload(
    data: Any, *, persisted: bool = False
) -> dict[str, Any]:
    payload = _copy_persisted_payload(data)
    is_request = not persisted and payload.get("schema_version") is None
    if is_request:
        _reject_removed_settings_input(payload)
    return _apply_persisted_migrations(
        payload,
        current_version=AGENT_SETTINGS_SCHEMA_VERSION,
        migrations=(
            _REQUEST_AGENT_SETTINGS_MIGRATIONS
            if is_request
            else _AGENT_SETTINGS_MIGRATIONS
        ),
        payload_name="AgentSettings",
    )


def _reject_removed_settings_input(data: Any) -> Any:
    if isinstance(data, Mapping):
        removed = {"enable_sub_agents", "enable_switch_llm_tool"}.intersection(data)
        if data.get("agent_kind") == "acp" and "llm" in data:
            removed.add("llm")
        if removed:
            raise ValueError(f"Removed agent settings: {', '.join(sorted(removed))}")
    return data


_MCP_OAUTH_TOKEN_COLLECTION = "mcp-oauth-token"
_MCP_OAUTH_CLIENT_INFO_COLLECTION = "mcp-oauth-client-info"
_MCP_OAUTH_TOKEN_EXPIRY_COLLECTION = "mcp-oauth-token-expiry"
_LINEAR_DEPRECATED_SSE_URL = "https://mcp.linear.app/sse"
_LINEAR_SHTTP_URL = "https://mcp.linear.app/mcp"
_MCP_SERVER_KNOWN_FIELDS = frozenset(MCPServer.model_fields)


def _migrate_legacy_transport_field(server: Mapping[str, Any]) -> dict[str, Any]:
    migrated = copy.deepcopy(dict(server))
    typed_transport = migrated.pop("type", None)
    if "transport" not in migrated and typed_transport is not None:
        migrated["transport"] = (
            "http" if typed_transport == "shttp" else typed_transport
        )
    return migrated


def _is_deprecated_linear_sse(url: Any, transport: Any) -> bool:
    if not isinstance(url, str) or transport != "sse":
        return False
    return url.split("?", 1)[0].rstrip("/") == _LINEAR_DEPRECATED_SSE_URL


def _is_auto_mcp_server_key(name: Any, base: str) -> bool:
    if not isinstance(name, str):
        return False
    if name == base:
        return True
    prefix = f"{base}_"
    return name.startswith(prefix) and name[len(prefix) :].isdigit()


def _reserve_mcp_server_key(name: str, servers: Mapping[str, Any]) -> str:
    if name not in servers:
        return name
    index = 1
    while f"{name}_{index}" in servers:
        index += 1
    return f"{name}_{index}"


def _legacy_cache_entry_value(entry: Any) -> dict[str, Any] | None:
    if not isinstance(entry, Mapping):
        return None
    value = entry.get("value")
    if isinstance(value, Mapping):
        return copy.deepcopy(dict(value))
    return copy.deepcopy(dict(entry))


def _legacy_oauth_bucket_value(
    credentials: Mapping[str, Any],
    collection: str,
    key_suffix: str,
) -> dict[str, Any] | None:
    bucket = credentials.get(collection)
    if not isinstance(bucket, Mapping):
        return None
    fallback: dict[str, Any] | None = None
    for key, entry in bucket.items():
        value = _legacy_cache_entry_value(entry)
        if value is None:
            continue
        if isinstance(key, str) and key.endswith(key_suffix):
            return value
        if fallback is None:
            fallback = value
    return fallback


def _migrate_legacy_oauth_credentials(
    credentials: Any,
) -> dict[str, Any]:
    if not isinstance(credentials, Mapping):
        return {}

    state = MCPOAuthState()
    tokens = _legacy_oauth_bucket_value(
        credentials, _MCP_OAUTH_TOKEN_COLLECTION, "/tokens"
    )
    if tokens:
        state = state.with_token_storage_value("tokens", tokens)

    client_info = _legacy_oauth_bucket_value(
        credentials, _MCP_OAUTH_CLIENT_INFO_COLLECTION, "/client_info"
    )
    if client_info:
        state = state.with_token_storage_value("client_info", client_info)

    token_expiry = _legacy_oauth_bucket_value(
        credentials, _MCP_OAUTH_TOKEN_EXPIRY_COLLECTION, "/token_expiry"
    )
    if token_expiry:
        state = state.with_token_storage_value("token_expires_at", token_expiry)

    return state.to_plain_dict()


def _merge_oauth_state(
    existing_state: Any,
    legacy_credentials: Any,
) -> dict[str, Any] | None:
    state = (
        copy.deepcopy(dict(existing_state))
        if isinstance(existing_state, Mapping)
        else {}
    )
    for key, value in _migrate_legacy_oauth_credentials(legacy_credentials).items():
        state.setdefault(key, value)
    return state or None


def _migrate_authorization_header(headers: dict[str, Any]) -> dict[str, Any] | None:
    for key, value in list(headers.items()):
        if key.lower() != "authorization" or not isinstance(value, str) or not value:
            continue
        headers.pop(key, None)
        parts = value.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return {"strategy": "bearer", "value": parts[1]}
        return {"strategy": "header", "headers": {key: value}}
    return None


def _migrate_oauth_authentication(authentication: Any) -> Any:
    if not isinstance(authentication, Mapping):
        return authentication
    migrated = copy.deepcopy(dict(authentication))
    migrated.setdefault("type", "oauth")
    return migrated


def _finish_mcp_server_auth_migration(
    server: dict[str, Any], *, drop_unknown_fields: bool
) -> dict[str, Any]:
    server = _migrate_legacy_transport_field(server)
    if drop_unknown_fields:
        return {
            key: value
            for key, value in server.items()
            if key in _MCP_SERVER_KNOWN_FIELDS
        }
    return server


def _migrate_mcp_server_auth(server: Any, *, drop_unknown_fields: bool = True) -> Any:
    if not isinstance(server, Mapping):
        return server

    migrated = copy.deepcopy(dict(server))
    authentication = migrated.pop("authentication", None)
    oauth_credentials = migrated.pop("oauth_credentials", None)
    api_key = migrated.pop("api_key", None)
    auth = migrated.get("auth")

    if isinstance(auth, Mapping):
        auth = copy.deepcopy(dict(auth))
        if auth.get("strategy") == "oauth2":
            if authentication is not None and "authentication" not in auth:
                auth["authentication"] = _migrate_oauth_authentication(authentication)
            elif "authentication" in auth:
                auth["authentication"] = _migrate_oauth_authentication(
                    auth["authentication"]
                )
            state = _merge_oauth_state(
                auth.get("state"),
                auth.pop("credentials", None) or oauth_credentials,
            )
            if state is not None:
                auth["state"] = state
        migrated["auth"] = auth
        return _finish_mcp_server_auth_migration(
            migrated, drop_unknown_fields=drop_unknown_fields
        )

    if auth == "oauth":
        oauth_auth: dict[str, Any] = {"strategy": "oauth2"}
        if authentication is not None:
            oauth_auth["authentication"] = _migrate_oauth_authentication(authentication)
        state = _merge_oauth_state(None, oauth_credentials)
        if state is not None:
            oauth_auth["state"] = state
        migrated["auth"] = oauth_auth
        return _finish_mcp_server_auth_migration(
            migrated, drop_unknown_fields=drop_unknown_fields
        )

    if isinstance(auth, str) and auth:
        migrated["auth"] = {"strategy": "bearer", "value": auth}
        return _finish_mcp_server_auth_migration(
            migrated, drop_unknown_fields=drop_unknown_fields
        )

    if isinstance(api_key, str) and api_key:
        migrated["auth"] = {"strategy": "api_key", "value": api_key}
        return _finish_mcp_server_auth_migration(
            migrated, drop_unknown_fields=drop_unknown_fields
        )

    headers = migrated.get("headers")
    if isinstance(headers, Mapping):
        headers = copy.deepcopy(dict(headers))
        header_auth = _migrate_authorization_header(headers)
        if header_auth is not None:
            migrated["auth"] = header_auth
            if headers:
                migrated["headers"] = headers
            else:
                migrated.pop("headers", None)

    return _finish_mcp_server_auth_migration(
        migrated, drop_unknown_fields=drop_unknown_fields
    )


def _migrate_mcp_auth_shape(mcp_config: Any) -> Any:
    if not isinstance(mcp_config, Mapping):
        return mcp_config
    servers = mcp_config.get("mcpServers")
    if not isinstance(servers, Mapping):
        return mcp_config

    migrated = copy.deepcopy(dict(mcp_config))
    migrated_servers: dict[str, Any] = {}
    deferred_linear_servers: dict[str, Any] = {}
    linear_shttp_exists = any(
        isinstance(server, Mapping)
        and isinstance(server.get("url"), str)
        and server["url"].rstrip("/") == _LINEAR_SHTTP_URL
        for server in servers.values()
    )

    for name, server in servers.items():
        server = _migrate_mcp_server_auth(server)
        if isinstance(server, Mapping) and _is_deprecated_linear_sse(
            server.get("url"), server.get("transport")
        ):
            migrated_linear = copy.deepcopy(dict(server))
            migrated_linear["url"] = _LINEAR_SHTTP_URL
            migrated_linear.pop("transport", None)
            if not linear_shttp_exists:
                target_name = (
                    "shttp" if _is_auto_mcp_server_key(name, "sse") else str(name)
                )
                deferred_linear_servers[
                    _reserve_mcp_server_key(
                        target_name,
                        {**migrated_servers, **deferred_linear_servers},
                    )
                ] = migrated_linear
                linear_shttp_exists = True
            continue
        migrated_servers[name] = server

    migrated_servers.update(deferred_linear_servers)
    migrated["mcpServers"] = migrated_servers
    return migrated


def _migrate_mcp_config_to_server_map(
    mcp_config: Mapping[str, Any],
) -> dict[str, Any]:
    migrated = _migrate_mcp_auth_shape(mcp_config)
    if not isinstance(migrated, Mapping):
        return copy.deepcopy(dict(mcp_config))
    server_map = migrated.get("mcpServers")
    drop_unknown_fields = isinstance(server_map, Mapping)
    if not drop_unknown_fields:
        server_map = migrated

    return {
        str(name): _migrate_mcp_server_auth(
            server, drop_unknown_fields=drop_unknown_fields
        )
        if isinstance(server, Mapping)
        else server
        for name, server in server_map.items()
    }


def _migrate_conversation_settings_v0_to_v1(
    payload: dict[str, Any],
) -> dict[str, Any]:
    migrated = dict(payload)
    migrated["schema_version"] = 1
    return migrated


_AGENT_SETTINGS_MIGRATIONS: dict[int, PersistedSettingsMigrator] = {
    0: _migrate_agent_settings_v0_to_v1,
    1: _migrate_agent_settings_v1_to_v2,
    2: _migrate_agent_settings_v2_to_v3,
    3: _migrate_agent_settings_v3_to_v4,
    4: _migrate_agent_settings_v4_to_v5,
    5: _migrate_agent_settings_v5_to_v6,
    6: _migrate_agent_settings_v6_to_v7,
    7: _migrate_agent_settings_v7_to_v8,
    8: _migrate_agent_settings_v8_to_v9,
    9: _migrate_agent_settings_v9_to_v10,
    10: _migrate_agent_settings_v10_to_v11,
}
_REQUEST_AGENT_SETTINGS_MIGRATIONS: dict[int, PersistedSettingsMigrator] = {
    **_AGENT_SETTINGS_MIGRATIONS,
    7: lambda payload: {**payload, "schema_version": 8},
    8: lambda payload: {**payload, "schema_version": 9},
    9: lambda payload: {**payload, "schema_version": 10},
}
_CONVERSATION_SETTINGS_MIGRATIONS: dict[int, PersistedSettingsMigrator] = {
    0: _migrate_conversation_settings_v0_to_v1,
}


class ConversationSettings(BaseModel):
    schema_version: int = Field(default=CONVERSATION_SETTINGS_SCHEMA_VERSION, ge=1)

    # --- runtime fields (populated on-the-fly, not persisted) ---------------
    agent_settings: AgentSettingsConfig | None = Field(
        default=None,
        exclude=True,
        description=(
            "Agent settings used to build the Agent for the conversation. "
            "When set, create_request() will automatically build the agent "
            "and populate secrets from agent_context. Accepts either the "
            "``OpenHandsAgentSettings`` or ``ACPAgentSettings`` variant."
        ),
    )
    workspace: LocalWorkspace | None = Field(
        default=None,
        exclude=True,
        description="Working directory for the conversation.",
    )
    conversation_id: UUID | None = Field(
        default=None,
        exclude=True,
        description="Conversation UUID. Auto-generated if not set.",
    )
    initial_message: SendMessageRequest | None = Field(
        default=None,
        exclude=True,
        description="Initial message to send to the agent.",
    )
    tool_module_qualnames: dict[str, str] = Field(
        default_factory=dict,
        exclude=True,
        description="Mapping of tool names to module qualnames.",
    )
    agent_definitions: list[AgentDefinition] = Field(
        default_factory=list,
        exclude=True,
        description="Agent definitions for task tools.",
    )
    plugins: list[PluginSource] | None = Field(
        default=None,
        exclude=True,
        description="Plugin sources to load for this conversation.",
    )
    hook_config: HookConfig | None = Field(
        default=None,
        exclude=True,
        description="Hook configuration for lifecycle events.",
    )
    selected_repository: str | None = Field(
        default=None,
        exclude=True,
        description="Repository selected for the conversation.",
    )
    observability_metadata: ConversationObservabilityMetadata | None = Field(
        default=None,
        exclude=True,
        description="Trace-level metadata for observability backends.",
    )
    observability_tags: ConversationObservabilityTags | None = Field(
        default=None,
        exclude=True,
        description="Tags for the conversation root observability span.",
    )
    observability_span_name: ConversationObservabilitySpanName | None = Field(
        default=None,
        exclude=True,
        description="Optional named child span to emit under the conversation root.",
    )

    # --- persisted fields ---------------------------------------------------
    max_iterations: int = Field(
        default=500,
        ge=1,
        description=(
            "Maximum number of iterations the conversation will run before stopping."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Max iterations",
                prominence=SettingProminence.MAJOR,
            ).model_dump()
        },
    )
    max_budget_per_run: float | None = Field(
        default=None,
        gt=0,
        description=(
            "Default maximum accumulated LLM cost, in USD, for new "
            "conversations. Each new conversation stops once its cost reaches "
            "it. Changing it does not affect existing conversations. Leave "
            "empty for no limit."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Default budget per conversation (USD)",
                prominence=SettingProminence.MAJOR,
            ).model_dump()
        },
    )
    confirmation_mode: bool = Field(
        default=False,
        description="Require user confirmation before executing risky actions.",
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Confirmation mode",
                prominence=SettingProminence.CRITICAL,
            ).model_dump(),
            SETTINGS_SECTION_METADATA_KEY: SettingsSectionMetadata(
                key="verification",
                label="Verification",
            ).model_dump(),
        },
    )
    security_analyzer: SecurityAnalyzerType | None = Field(
        default="llm",
        description="Security analyzer that evaluates actions before execution.",
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Security analyzer",
                prominence=SettingProminence.MAJOR,
                depends_on=("confirmation_mode",),
            ).model_dump(),
            SETTINGS_SECTION_METADATA_KEY: SettingsSectionMetadata(
                key="verification",
                label="Verification",
            ).model_dump(),
        },
    )
    default_runtime: DefaultRuntime = Field(
        default="local",
        description=(
            "Where new conversations run: in the workspace on the host, in a "
            "new git worktree of it, or in their own Docker container (which "
            "needs a server that offers it)."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Default runtime",
                prominence=SettingProminence.MAJOR,
            ).model_dump(),
            SETTINGS_SECTION_METADATA_KEY: _RUNTIME_SECTION_METADATA,
        },
    )
    worktree_base: WorktreeBase = Field(
        default="default_branch",
        description=(
            "What a new conversation worktree branches from: the repository's "
            "default branch, the checkout's current HEAD, or `worktree_base_ref`."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Create worktrees from",
                prominence=SettingProminence.MAJOR,
                depends_on=("default_runtime=worktree",),
            ).model_dump(),
            SETTINGS_SECTION_METADATA_KEY: _RUNTIME_SECTION_METADATA,
        },
    )
    worktree_base_ref: str | None = Field(
        default=None,
        pattern=GIT_REF_PATTERN,
        description=(
            "Branch, tag or commit new worktrees branch from when "
            "`worktree_base` is `ref`, e.g. `develop` or `origin/release`."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Ref",
                prominence=SettingProminence.MAJOR,
                depends_on=("default_runtime=worktree", "worktree_base=ref"),
            ).model_dump(),
            SETTINGS_SECTION_METADATA_KEY: _RUNTIME_SECTION_METADATA,
        },
    )
    worktree_branch_prefix: str = Field(
        default=DEFAULT_WORKTREE_BRANCH_PREFIX,
        pattern=GIT_BRANCH_PREFIX_PATTERN,
        description=(
            "Start of each worktree's branch name, which ends in the "
            "conversation id, e.g. `openhands/` or `me/`."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Branch name prefix",
                prominence=SettingProminence.MAJOR,
                depends_on=("default_runtime=worktree",),
            ).model_dump(),
            SETTINGS_SECTION_METADATA_KEY: _RUNTIME_SECTION_METADATA,
        },
    )
    container_memory: str | None = Field(
        default=None,
        pattern=DOCKER_MEMORY_PATTERN,
        description=(
            "Memory limit for each new Docker conversation's container, in "
            "`docker run --memory` syntax such as `512m` or `4g`. Unset keeps "
            "the server default."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Container memory limit",
                prominence=SettingProminence.MAJOR,
                depends_on=("default_runtime=docker",),
            ).model_dump(),
            SETTINGS_SECTION_METADATA_KEY: _RUNTIME_SECTION_METADATA,
        },
    )
    container_cpus: float | None = Field(
        default=None,
        ge=MIN_CONTAINER_CPUS,
        description=(
            "CPUs each new Docker conversation's container may use, from 0.01 "
            "up to the machine's CPU count. Unset keeps the server default."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Container CPU limit",
                prominence=SettingProminence.MAJOR,
                depends_on=("default_runtime=docker",),
            ).model_dump(),
            SETTINGS_SECTION_METADATA_KEY: _RUNTIME_SECTION_METADATA,
        },
    )
    container_browser: bool = Field(
        default=True,
        description=(
            "Run a browser in new Docker conversations' containers. Has no "
            "effect when the server's image ships without one."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Browser in containers",
                prominence=SettingProminence.MAJOR,
                depends_on=("default_runtime=docker",),
            ).model_dump(),
            SETTINGS_SECTION_METADATA_KEY: _RUNTIME_SECTION_METADATA,
        },
    )

    @model_validator(mode="after")
    def _ref_for_ref_base(self) -> ConversationSettings:
        if self.worktree_base == "ref" and self.worktree_base_ref is None:
            raise ValueError("Branching worktrees from a ref needs worktree_base_ref")
        return self

    @classmethod
    def export_schema(cls) -> SettingsSchema:
        """Export a structured schema describing configurable conversation settings."""
        return export_settings_schema(cls)

    @classmethod
    def from_persisted(cls, data: Any) -> ConversationSettings:
        """Load persisted conversation settings, applying any schema migrations."""
        payload = _apply_persisted_migrations(
            data,
            current_version=CONVERSATION_SETTINGS_SCHEMA_VERSION,
            migrations=_CONVERSATION_SETTINGS_MIGRATIONS,
            payload_name="ConversationSettings",
        )
        return cls.model_validate(payload)

    def _build_confirmation_policy(self):
        from openhands.sdk.security.confirmation_policy import (
            AlwaysConfirm,
            ConfirmRisky,
            NeverConfirm,
        )

        if not self.confirmation_mode:
            return NeverConfirm()
        if (self.security_analyzer or "").lower() == "llm":
            return ConfirmRisky()
        return AlwaysConfirm()

    def _build_security_analyzer(self):
        analyzer_kind = (self.security_analyzer or "").lower()
        if not analyzer_kind or analyzer_kind == "none":
            return None
        if analyzer_kind == "llm":
            from openhands.sdk.security.llm_analyzer import LLMSecurityAnalyzer

            return LLMSecurityAnalyzer()
        return None

    def _start_request_kwargs(self, **kwargs: Any) -> dict[str, Any]:
        payload = dict(kwargs)

        # --- agent (from agent_settings) ------------------------------------
        # Both settings variants expose a .create_agent() method; the LLM
        # variant returns an ``Agent`` and the ACP variant returns an
        # ``ACPAgent``. Callers that want a narrowed type should access
        # ``self.agent_settings.create_agent()`` directly.
        has_agent_source = any(
            payload.get(name) is not None
            for name in ("agent", "agent_settings", "agent_profile_id")
        )
        if not has_agent_source and self.agent_settings is not None:
            payload["agent"] = self.agent_settings.create_agent()

        # --- secrets (from agent's context) ---------------------------------
        # ACPAgent may carry prompt-only context, but its execution context is
        # owned by the subprocess. ``getattr(..., None)`` keeps this no-op for
        # agents without AgentContext.
        agent = payload.get("agent")
        if "secrets" not in payload and agent is not None:
            if isinstance(agent, AgentBase) and agent.agent_context is not None:
                secrets = agent.agent_context.secrets
                if secrets:
                    payload["secrets"] = secrets

        # --- runtime fields -------------------------------------------------
        if self.workspace is not None:
            payload.setdefault("workspace", self.workspace)
        if self.conversation_id is not None:
            payload.setdefault("conversation_id", self.conversation_id)
        if self.initial_message is not None:
            payload.setdefault("initial_message", self.initial_message)
        if self.tool_module_qualnames:
            payload.setdefault("tool_module_qualnames", self.tool_module_qualnames)
        if self.agent_definitions:
            payload.setdefault("agent_definitions", self.agent_definitions)
        if self.plugins is not None:
            payload.setdefault("plugins", self.plugins)
        if self.hook_config is not None:
            payload.setdefault("hook_config", self.hook_config)
        if self.observability_metadata is not None:
            payload.setdefault("observability_metadata", self.observability_metadata)
        if self.observability_tags is not None:
            payload.setdefault("observability_tags", self.observability_tags)
        if self.observability_span_name is not None:
            payload.setdefault("observability_span_name", self.observability_span_name)

        # --- persisted defaults ---------------------------------------------
        payload.setdefault("confirmation_policy", self._build_confirmation_policy())
        payload.setdefault("security_analyzer", self._build_security_analyzer())
        payload.setdefault("max_iterations", self.max_iterations)
        payload.setdefault("max_budget_per_run", self.max_budget_per_run)
        return payload

    def create_request(
        self,
        request_type: Callable[..., _RequestT],
        /,
        **kwargs: Any,
    ) -> _RequestT:
        """Build a request from these settings.

        Every field on ``ConversationSettings`` is used as a default.
        Explicit *kwargs* override any setting.
        """
        return request_type(**self._start_request_kwargs(**kwargs))


ACPServerKind = Literal[
    "claude-code",
    "codex",
    "gemini-cli",
    "antigravity",
    "kimi-code",
    "pi",
    "opencode",
    "custom",
]
"""Known ACP backend servers the GUI can pick from.

``custom`` means the user supplies the raw ``acp_command`` themselves;
the other choices map to a default ACP launch command stored in
:data:`~openhands.sdk.settings.acp_providers.ACP_PROVIDERS`.
"""


class OpenHandsAgentSettings(AgentSettingsBase):
    """Settings for a standard LLM-backed :class:`Agent`.

    This is the long-standing ``AgentSettings`` shape; fields here build
    the default ``Agent`` (LLM + tools + MCP + condenser + critic).
    """

    agent_kind: Literal["openhands"] = Field(  # type: ignore[reportIncompatibleVariableOverride]
        default="openhands",
        description=(
            "Discriminator for the ``AgentSettings`` union. ``'openhands'`` selects "
            "the standard built-in OpenHands agent."
        ),
    )
    agent: str = Field(
        default="CodeActAgent",
        description="Agent class to use.",
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Agent",
                prominence=SettingProminence.MAJOR,
                variant="openhands",
            ).model_dump()
        },
    )
    llm: LLM = Field(
        default_factory=_default_llm_settings,
        description="LLM settings for the agent.",
        json_schema_extra={
            SETTINGS_SECTION_METADATA_KEY: SettingsSectionMetadata(
                key="llm",
                label="LLM",
                variant="openhands",
            ).model_dump()
        },
    )
    tools: list[Tool] | None = Field(
        default=None,
        description=(
            "Tools available to the agent. None (the default) resolves to the "
            "standard exec set plus switch_llm (see openhands.sdk.tool.defaults); "
            "[] is an explicitly bare agent; a non-empty list is used exactly as "
            "given. Environment-dependent tools (browser) are injected by the "
            "serving layer, not the default."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Tools",
                prominence=SettingProminence.MAJOR,
                variant="openhands",
            ).model_dump()
        },
    )
    enable_classify_and_switch_llm_tool: bool = Field(
        default=False,
        description=(
            "Enable the built-in route_task_to_model tool, which routes the "
            "task to the best LLM profile using the active meta-profile. When no "
            "active_meta_profile is set, the first available meta-profile is used."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Enable intelligent model routing tool",
                prominence=SettingProminence.MINOR,
                variant="openhands",
            ).model_dump()
        },
    )
    active_meta_profile: str | None = Field(
        default=None,
        description=(
            "Name of the active meta-profile (in ~/.openhands/meta-profiles) used "
            "by the route_task_to_model tool to route tasks to LLM profiles."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Active meta-profile",
                prominence=SettingProminence.MINOR,
                variant="openhands",
            ).model_dump()
        },
    )
    meta_profile: MetaProfile | None = Field(
        default=None,
        description=(
            "Inline configuration for the active meta-profile. Cloud runtimes "
            "use this field because their ephemeral filesystem does not contain "
            "the control plane's meta-profile store."
        ),
    )
    meta_profile_llms: dict[str, LLM] = Field(
        default_factory=dict,
        description=(
            "Resolved LLM configurations referenced by the active meta-profile. "
            "Cloud control planes hydrate this map for ephemeral runtimes."
        ),
    )
    tool_concurrency_limit: int = Field(
        default=1,
        ge=1,
        description=(
            "Maximum number of tool calls to execute concurrently per agent step. "
            "1 = sequential (default). Values > 1 enable parallel tool calls; "
            "concurrent tools share the conversation object, filesystem, and "
            "working directory, so mutations to shared state may race."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="Parallel tool calls",
                prominence=SettingProminence.MAJOR,
                variant="openhands",
            ).model_dump()
        },
    )

    mcp_config: dict[str, MCPServer] = Field(
        default_factory=dict,
        description="MCP servers available to the agent.",
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="MCP servers",
                prominence=SettingProminence.MINOR,
                variant="openhands",
            ).model_dump()
        },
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
    agent_context: AgentContext = Field(
        default_factory=AgentContext,
        description="Context for the agent (skills, secrets, message suffixes).",
        json_schema_extra={
            SETTINGS_SECTION_METADATA_KEY: SettingsSectionMetadata(
                key="agent_context",
                label="Memory",
                variant="openhands",
            ).model_dump()
        },
    )
    context_compacting: ContextCompactingSettings = Field(
        default_factory=ContextCompactingSettings,
        description=(
            "Server-level context compaction settings. Applies to every "
            "conversation started by this agent server, independent of the "
            "model the conversation itself runs on. Set ``llm`` to force "
            "compaction onto a dedicated endpoint (for example GPU0)."
        ),
        json_schema_extra={
            SETTINGS_SECTION_METADATA_KEY: SettingsSectionMetadata(
                key="context_compacting",
                label="Context compaction",
                variant="openhands",
            ).model_dump()
        },
    )
    condenser: CondenserSettingsConfig = Field(
        default_factory=LLMSummarizingCondenserSettings,
        description="Condenser settings for the agent.",
        json_schema_extra={
            SETTINGS_SECTION_METADATA_KEY: SettingsSectionMetadata(
                key="condenser",
                label="Condenser",
                variant="openhands",
            ).model_dump()
        },
    )
    verification: VerificationSettings = Field(
        default_factory=VerificationSettings,
        description="Verification settings for the agent critic.",
        json_schema_extra={
            SETTINGS_SECTION_METADATA_KEY: SettingsSectionMetadata(
                key="verification",
                label="Verification",
                variant="openhands",
            ).model_dump()
        },
    )

    @model_validator(mode="before")
    @classmethod
    def _reject_removed_tool_switches(cls, data: Any) -> Any:
        return _reject_removed_settings_input(data)

    @field_validator("condenser", mode="before")
    @classmethod
    def _upgrade_base_condenser_settings(cls, value: Any) -> Any:
        if type(value) is CondenserSettings:
            return LLMSummarizingCondenserSettings.model_validate(value.model_dump())
        return value

    def build_condenser(self, llm: LLM) -> CondenserBase | None:  # noqa: F811
        """Build the agent condenser, honoring a server-level compaction LLM.

        When :attr:`context_compacting` is enabled and carries a dedicated
        ``llm`` (the server-level ``context_compacting`` section), compaction
        runs on that model instead of the conversation model ``llm``. This
        makes compaction deterministic across sessions regardless of which
        model the conversation itself uses. Otherwise we fall back to the
        conversation model (the pre-existing behavior).
        """
        if self.context_compacting.enabled and self.context_compacting.llm is not None:
            base_llm = self.context_compacting.llm
            return self.context_compacting.build_condenser(base_llm)
        else:
            # No dedicated compaction LLM: build the condenser from the regular
            # per-conversation ``condenser`` settings (the pre-existing behavior).
            base_llm = llm.model_copy(update={"usage_id": "condenser"})
            return self.condenser.build_condenser(base_llm)


    def create_agent(self) -> Agent:
        """Build an :class:`Agent` purely from these settings.

        Example::

            settings = OpenHandsAgentSettings(
                llm=LLM(model="m", api_key="k"),
                tools=[Tool(name="TerminalTool")],
            )
            agent = settings.create_agent()
        """
        from openhands.sdk.agent import Agent
        from openhands.sdk.llm.auth.openai import create_subscription_llm_from_config

        specs = merge_duplicate_tools(resolve_tool_specs(self.tools))
        include_default_tools = [tool.__name__ for tool in BUILT_IN_TOOLS]
        tools: list[Tool] = []
        for spec in specs:
            builtin = effective_builtin_class(spec.name)
            if builtin is None:
                tools.append(spec)
            elif spec.params:
                tools.append(Tool(name=builtin.__name__, params=spec.params))
                if builtin.__name__ in include_default_tools:
                    include_default_tools.remove(builtin.__name__)
            elif builtin.__name__ not in include_default_tools:
                include_default_tools.append(builtin.__name__)

        # The routing tool needs the active meta-profile name, which the
        # name-only ``include_default_tools`` path cannot pass, so add it as a
        # ``Tool`` spec carrying the param. When no meta-profile is active, the
        # tool falls back to the first available one, so we still wire it.
        if self.enable_classify_and_switch_llm_tool:
            params: dict[str, Any] = {}
            if self.active_meta_profile:
                params["active_meta_profile"] = self.active_meta_profile
            if self.meta_profile:
                params["meta_profile"] = self.meta_profile.model_dump(mode="json")
            if self.meta_profile_llms:
                params["meta_profile_llms"] = self.meta_profile_llms
            if ClassifyAndSwitchLLMTool.__name__ in include_default_tools:
                include_default_tools.remove(ClassifyAndSwitchLLMTool.__name__)
            tools = [
                spec for spec in tools if spec.name != ClassifyAndSwitchLLMTool.__name__
            ]
            tools.append(Tool(name=ClassifyAndSwitchLLMTool.__name__, params=params))

        llm = create_subscription_llm_from_config(self.llm)
        condenser = self.build_condenser(llm)
        return Agent(
            llm=llm,
            tools=tools,
            mcp_config=self.mcp_config,
            include_default_tools=include_default_tools,
            agent_context=self.agent_context,
            persona=self.persona,
            condenser=condenser,
            critic=self.build_critic(),
            tool_concurrency_limit=self.tool_concurrency_limit,
        )


    def build_critic(self) -> CriticBase | None:
        """Create an :class:`APIBasedCritic` from these settings.

        Returns ``None`` when the critic is disabled or when no API key
        is available (the critic service requires authentication).

        If ``verification.critic_api_key`` is set it is used to
        authenticate with the critic service; otherwise the LLM's
        ``api_key`` is reused. This preserves the existing
        auto-configuration path for the All-Hands LLM proxy while
        letting deployments route the critic through a different
        provider (e.g. an LLM proxy with its own credential).

        If ``verification.critic_server_url`` or
        ``verification.critic_model_name`` are set they override the
        ``APIBasedCritic`` defaults, allowing deployments to route
        through a custom endpoint (e.g. an LLM proxy).
        """
        if not self.verification.critic_enabled:
            return None

        api_key = self.verification.critic_api_key or self.llm.api_key
        if api_key is None:
            return None

        from openhands.sdk.critic.base import IterativeRefinementConfig
        from openhands.sdk.critic.impl.api import APIBasedCritic

        iterative_refinement = None
        if self.verification.enable_iterative_refinement:
            iterative_refinement = IterativeRefinementConfig(
                success_threshold=self.verification.critic_threshold,
                max_iterations=self.verification.max_refinement_iterations,
            )

        overrides: dict[str, Any] = {}
        if self.verification.critic_server_url is not None:
            overrides["server_url"] = self.verification.critic_server_url
        if self.verification.critic_model_name is not None:
            overrides["model_name"] = self.verification.critic_model_name

        return APIBasedCritic(
            api_key=api_key,
            mode=self.verification.critic_mode,
            iterative_refinement=iterative_refinement,
            **overrides,
        )


class ACPAgentSettings(AgentSettingsBase):
    """Settings for an ACP (Agent Client Protocol) agent.

    ``create_agent()`` returns an :class:`ACPAgent` that delegates to a
    subprocess ACP server.  The ACP server manages its own system prompt,
    tools, MCP, and (primary) LLM calls; those fields from
    :class:`OpenHandsAgentSettings` do not apply here.

    :attr:`acp_model` is the model identity. The created ``ACPAgent`` keeps its
    own metrics LLM, so title generation can tell it is never callable.
    Provider credentials ride the conversation secrets channel
    (``request.secrets`` / ``agent_context.secrets`` → ``state.secret_registry``)
    keyed by the provider's env var name (:attr:`api_key_env_var`).
    """

    agent_kind: Literal["acp"] = Field(  # type: ignore[reportIncompatibleVariableOverride]
        default="acp",
        description=(
            "Discriminator for the ``AgentSettings`` union. ``'acp'`` selects "
            "an ACP-delegating agent."
        ),
    )
    acp_server: ACPServerKind = Field(
        default="claude-code",
        description=(
            "Which ACP-compatible backend to launch. Each choice maps to a "
            "default subprocess command (see ``acp_command`` to override)."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="ACP server",
                prominence=SettingProminence.CRITICAL,
            ).model_dump(),
            SETTINGS_SECTION_METADATA_KEY: SettingsSectionMetadata(
                key="acp",
                label="ACP (Agent Client Protocol)",
                variant="acp",
            ).model_dump(),
        },
    )
    acp_command: list[str] = Field(
        default_factory=list,
        description=(
            "Optional explicit command to launch the ACP subprocess. Leave "
            "empty to use the default for :attr:`acp_server` (e.g. ``npx -y "
            "@agentclientprotocol/claude-agent-acp`` for ``claude-code``). "
            "Must be set when :attr:`acp_server` is ``'custom'``."
        ),
        json_schema_extra={
            # Deliberately no ``depends_on=("acp_server",)``: the frontend's
            # ``depends_on`` filter does a boolean check, which would evaluate
            # to false for the string-valued ``acp_server`` and hide the
            # field outright. Users see ``acp_command`` in the "all" view of
            # the ACP Server page if they need to supply a custom command.
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="ACP command (custom override)",
                prominence=SettingProminence.MINOR,
            ).model_dump(),
            SETTINGS_SECTION_METADATA_KEY: SettingsSectionMetadata(
                key="acp",
                label="ACP (Agent Client Protocol)",
                variant="acp",
            ).model_dump(),
        },
    )
    acp_args: list[str] = Field(
        default_factory=list,
        description="Additional arguments appended to the ACP server command.",
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="ACP extra args",
                prominence=SettingProminence.MINOR,
            ).model_dump(),
            SETTINGS_SECTION_METADATA_KEY: SettingsSectionMetadata(
                key="acp",
                label="ACP (Agent Client Protocol)",
                variant="acp",
            ).model_dump(),
        },
    )
    acp_model: str | None = Field(
        default=None,
        description=(
            "Model identifier for the ACP server to use (e.g. ``'sonnet'`` or "
            "``'gpt-5.5'``). Applied via the protocol — set_config_option(model) "
            "for configOptions-based servers (codex, claude), else "
            "set_session_model. Codex and Claude also accept "
            "``'<model>/<effort>'`` (e.g. ``'gpt-5.5/high'`` or "
            "``'opus[1m]/high'``); prefer ``acp_effort``, which wins over the "
            "suffix. Leave blank to let the server pick its default."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="ACP model",
                prominence=SettingProminence.CRITICAL,
            ).model_dump(),
            SETTINGS_SECTION_METADATA_KEY: SettingsSectionMetadata(
                key="acp",
                label="ACP (Agent Client Protocol)",
                variant="acp",
            ).model_dump(),
        },
    )
    acp_effort: str | None = Field(
        default=None,
        description=(
            "Reasoning effort for the ACP server to use (e.g. ``'high'``), "
            "applied after the model through the session's reasoning-effort "
            "option. Ignored when the model offers no effort setting. Leave "
            "blank to let the server pick its default."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="ACP reasoning effort",
                prominence=SettingProminence.MAJOR,
            ).model_dump(),
            SETTINGS_SECTION_METADATA_KEY: SettingsSectionMetadata(
                key="acp",
                label="ACP (Agent Client Protocol)",
                variant="acp",
            ).model_dump(),
        },
    )
    acp_session_mode: str | None = Field(
        default=None,
        description=(
            "Session mode ID (e.g. ``bypassPermissions``). Leave blank to "
            "auto-detect from the ACP server type."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="ACP session mode",
                prominence=SettingProminence.MINOR,
            ).model_dump(),
            SETTINGS_SECTION_METADATA_KEY: SettingsSectionMetadata(
                key="acp",
                label="ACP (Agent Client Protocol)",
                variant="acp",
            ).model_dump(),
        },
    )
    acp_prompt_timeout: float = Field(
        default=1800.0,
        gt=0,
        description=(
            "Inactivity timeout (seconds) for a single ACP prompt() round-trip. "
            "The deadline resets on every update from the ACP server, so a "
            "steadily-progressing agent keeps running; the prompt is only "
            "aborted after this many seconds with no activity at all."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="ACP prompt inactivity timeout (seconds)",
                prominence=SettingProminence.MINOR,
            ).model_dump(),
            SETTINGS_SECTION_METADATA_KEY: SettingsSectionMetadata(
                key="acp",
                label="ACP (Agent Client Protocol)",
                variant="acp",
            ).model_dump(),
        },
    )
    acp_startup_timeout: float = Field(
        default=90.0,
        gt=0,
        description=(
            "Timeout (seconds) for ACP server startup: spawning the "
            "subprocess, the initialize/authenticate handshake, and "
            "new_session()/load_session(). A hard deadline, unlike "
            "acp_prompt_timeout, since startup has no intermediate progress "
            "signal to reset it against."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="ACP startup timeout (seconds)",
                prominence=SettingProminence.MINOR,
            ).model_dump(),
            SETTINGS_SECTION_METADATA_KEY: SettingsSectionMetadata(
                key="acp",
                label="ACP (Agent Client Protocol)",
                variant="acp",
            ).model_dump(),
        },
    )
    mcp_config: dict[str, MCPServer] = Field(
        default_factory=dict,
        description=(
            "MCP servers to make available to the ACP subprocess. Unlike the "
            "OpenHands agent — where these become in-process MCP tools — the "
            "servers are forwarded to the ACP server at session creation and it "
            "owns the connection. Remote (http/sse) servers are only forwarded "
            "when the ACP server advertises support for that transport; stdio "
            "servers (which run inside the runtime) are always forwarded."
        ),
        json_schema_extra={
            SETTINGS_METADATA_KEY: SettingsFieldMetadata(
                label="MCP servers",
                prominence=SettingProminence.MINOR,
                variant="acp",
            ).model_dump(),
        },
    )

    # Programmatic / downstream-facing knob, deliberately NOT surfaced in the
    # settings-form UI (no SETTINGS_METADATA_KEY): the deploying application sets
    # it (e.g. when conversations share a sandbox under grouping), not the end
    # user. See ``ACPAgent.acp_isolate_data_dir`` for the full rationale.
    acp_isolate_data_dir: bool = Field(
        default=False,
        description=(
            "Give the ACP subprocess a per-conversation CLI data/config root "
            "instead of the shared user HOME. Forwarded to "
            ":attr:`~openhands.sdk.agent.ACPAgent.acp_isolate_data_dir`; off by "
            "default. Enable from the deploying application when several "
            "conversations share one sandbox (see #1019)."
        ),
    )
    # Programmatic / downstream-facing knob, deliberately NOT surfaced in the
    # settings-form UI (no SETTINGS_METADATA_KEY): it's a list of structured
    # specs a downstream application supplies in code to support other ACP CLIs,
    # not an end-user field. The built-in providers work via the default.
    acp_file_secrets: list[ACPFileSecretSpec] = Field(
        default_factory=lambda: list(default_acp_file_secrets()),
        description=(
            "Reserved 'file-content' credential secrets the SDK materialises to "
            "disk before launching the ACP subprocess (e.g. Codex auth.json, "
            "Gemini Vertex SA JSON). Defaults to the built-in supported "
            "providers; override to support other ACP servers with different "
            "file-auth schemes."
        ),
    )
    agent_context: AgentContext | None = Field(
        default=None,
        description=(
            "Prompt-only context for the ACP server. ``secrets`` here are "
            "advertised to the agent (names/descriptions) and reach the "
            "subprocess env through ``state.secret_registry``: "
            "``LocalConversation`` seeds ``agent_context.secrets`` into the "
            "registry at conversation init (below ``request.secrets``), so "
            "callers that build the request outside Python (e.g. canvas-local) "
            "are covered too, not just the ``create_request`` path. Provider "
            "credentials belong here (or in ``request.secrets``) keyed by the "
            "provider's env var name."
        ),
    )

    verification: ACPVerificationSettings = Field(
        default_factory=ACPVerificationSettings,
        description="Verification state shared with OpenHands profiles.",
    )

    @model_validator(mode="before")
    @classmethod
    def _reject_removed_llm(cls, data: Any) -> Any:
        if isinstance(data, Mapping) and "llm" in data:
            raise ValueError("ACPAgentSettings.llm was removed; use acp_model instead.")
        return _reject_removed_settings_input(data)

    @property
    def provider_info(self) -> ACPProviderInfo | None:
        """Registry entry for :attr:`acp_server`, or ``None`` for ``'custom'``."""
        return get_acp_provider(self.acp_server)

    @property
    def api_key_env_var(self) -> str | None:
        """Env var name the ACP subprocess expects for its API key.

        Delegates to the :data:`~openhands.sdk.settings.acp_providers.ACP_PROVIDERS`
        registry.  Returns ``None`` for ``'custom'`` servers — users manage
        credentials entirely via the conversation secrets channel in that case.
        """
        info = self.provider_info
        return info.api_key_env_var if info is not None else None

    @property
    def base_url_env_var(self) -> str | None:
        """Env var for proxy/base-URL routing, or ``None`` if unsupported.

        Delegates to the :data:`~openhands.sdk.settings.acp_providers.ACP_PROVIDERS`
        registry.
        """
        info = self.provider_info
        return info.base_url_env_var if info is not None else None

    def resolve_acp_command(self) -> list[str]:
        """Return the effective subprocess command for this settings block.

        Uses :attr:`acp_command` verbatim when non-empty; otherwise looks
        up the default from :data:`~openhands.sdk.settings.acp_providers.ACP_PROVIDERS`.
        Raises ``ValueError`` when :attr:`acp_server` is ``'custom'`` but
        no explicit command is set (there is no sensible default to fall back to).

        The result is routed through :meth:`_prefer_pinned_binary`, which swaps
        an ``npx`` command for the pinned binary when it is on ``PATH`` (a no-op
        otherwise).
        """
        if self.acp_command:
            command = list(self.acp_command)
        elif self.acp_server == "custom":
            raise ValueError(
                "ACPAgentSettings.acp_command must be set when "
                "acp_server='custom' — there is no default to fall back to"
            )
        else:
            info = get_acp_provider(self.acp_server)
            if info is None:
                raise ValueError(
                    f"No default ACP command for acp_server={self.acp_server!r}"
                )
            command = list(info.default_command)
        return self._prefer_pinned_binary(command)

    @staticmethod
    def _parse_npx_invocation(command: Sequence[str]) -> tuple[str, list[str]] | None:
        """Parse an ``npx``-style launch command into ``(package, extra_args)``.

        ``["npx", "-y", "@scope/pkg", "--flag"]`` → ``("@scope/pkg", ["--flag"])``,
        skipping any leading ``npx`` flags such as ``-y`` / ``--yes``. Returns
        ``None`` when *command* is not an ``npx`` invocation (e.g. an
        already-resolved binary path), so callers leave it untouched.
        """
        if not command or command[0] != "npx":
            return None
        # Drop leading npx flags (-y, --yes, ...) to find the package name.
        rest = list(itertools.dropwhile(lambda arg: arg.startswith("-"), command[1:]))
        if not rest:
            return None
        package, *extra_args = rest
        return package, extra_args

    @staticmethod
    def _npm_package_name(package: str) -> str:
        """Strip any ``@version`` specifier from an npm package spec.

        ``@scope/pkg@1.2.3`` → ``@scope/pkg``; ``pkg@1.2.3`` → ``pkg``; an
        unversioned spec is returned unchanged. The version separator is the
        ``@`` *after* the name — for scoped specs that is the second ``@`` (the
        first introduces the scope), so a leading ``@`` is skipped.
        """
        start = 1 if package.startswith("@") else 0
        at = package.find("@", start)
        return package[:at] if at != -1 else package

    def _prefer_pinned_binary(self, command: list[str]) -> list[str]:
        """Swap an ``npx -y <pkg>`` command for the provider's pinned binary.

        When *command* is an ``npx`` invocation of this provider's package and
        the provider's ``binary_name`` resolves via :func:`shutil.which`, return
        ``[binary_name, *extra]`` (preserving trailing args like gemini's
        ``--acp``) — running the agent-server image's pinned wrapper instead of
        downloading npm-latest. Returned unchanged otherwise: no pinned binary
        (custom server), a non-matching/non-npx command, or the binary not on
        ``PATH`` (local dev).

        Package matching ignores any ``@version`` suffix: the registry default
        is version-pinned (so the native fallback can't drift to npm ``latest``),
        but a client may still send the bare or a differently-pinned package
        name. In the image the pinned binary stands in for the provider's package
        regardless of the requested version, so the rewrite compares names only.
        """
        info = get_acp_provider(self.acp_server)
        if info is None or info.binary_name is None:
            return command

        default_parsed = self._parse_npx_invocation(info.default_command)
        actual_parsed = self._parse_npx_invocation(command)
        if default_parsed is None or actual_parsed is None:
            return command

        default_pkg, _ = default_parsed
        actual_pkg, extra = actual_parsed
        same_package = self._npm_package_name(actual_pkg) == self._npm_package_name(
            default_pkg
        )
        if not same_package:
            return command
        executable = (
            which_on_windows_path(info.binary_name, os.environ.get("PATH", ""))
            if os.name == "nt"
            else shutil.which(info.binary_name)
        )
        if executable is None:
            return command

        return [info.binary_name, *extra]

    def create_agent(self) -> ACPAgent:
        """Build an :class:`ACPAgent` from these settings.

        The subprocess command is resolved via :meth:`resolve_acp_command`
        which maps :attr:`acp_server` to a default when no explicit
        :attr:`acp_command` is set.

        :attr:`llm` is not read: the agent keeps its default ``acp-managed``
        metrics LLM, relabelled with :attr:`acp_model` when set. Provider
        credentials ride the conversation secrets channel
        (``agent_context.secrets`` / ``StartConversationRequest.secrets``,
        which route through ``state.secret_registry``) keyed by the
        provider's env var name (:attr:`api_key_env_var`), and reach the
        subprocess from the registry.
        """
        from openhands.sdk.agent import ACPAgent

        return ACPAgent(
            acp_command=self.resolve_acp_command(),
            # Carry the authoritative provider key onto the agent: acp_command
            # alone does not reliably reverse-map to a provider, so consumers
            # (e.g. the conversation UI resolving a brand label / model list)
            # read it from ConversationInfo.agent.acp_server.
            acp_server=self.acp_server,
            acp_args=list(self.acp_args),
            acp_model=self.acp_model,
            acp_effort=self.acp_effort,
            acp_session_mode=self.acp_session_mode,
            acp_prompt_timeout=self.acp_prompt_timeout,
            acp_startup_timeout=self.acp_startup_timeout,
            acp_isolate_data_dir=self.acp_isolate_data_dir,
            acp_file_secrets=list(self.acp_file_secrets),
            agent_context=self.agent_context,
            mcp_config=self.mcp_config,
        )


class LLMAgentSettings(OpenHandsAgentSettings):
    """Legacy ``agent_kind='llm'`` variant of :class:`OpenHandsAgentSettings`.

    ``LLMAgentSettings`` was the public class name before the v1.19.0 rename.
    The public import aliases (``from openhands.sdk import LLMAgentSettings`` and
    ``from openhands.sdk.settings import LLMAgentSettings``) were removed in
    v1.24.0 — use :class:`OpenHandsAgentSettings` for all new code.

    The class itself is retained (reachable at
    ``openhands.sdk.settings.model.LLMAgentSettings``) because it remains a
    member of the settings discriminated union: it keeps ``agent_kind='llm'`` so
    persisted legacy payloads still deserialize and the API-breakage checker
    sees no field-value change versus the published release.
    """

    # Keep agent_kind as Literal["llm"] so the API-breakage checker sees no
    # field-value change compared with the PyPI release (which had this class
    # as the primary class with agent_kind="llm").  The discriminated union
    # routes "llm" payloads here; validate_agent_settings({}) still defaults
    # to OpenHandsAgentSettings ("openhands").
    agent_kind: Literal["llm"] = Field(  # type: ignore[assignment]
        default="llm",
        description=(
            "Discriminator for the ``AgentSettings`` union. ``'llm'`` selects "
            "the standard LLM-backed agent. Deprecated; use ``'openhands'``."
        ),
    )


def _agent_settings_discriminator(value: Any) -> str:
    """Discriminator for :data:`AgentSettingsConfig` — defaults to ``'openhands'``.

    Existing persisted payloads predate ``agent_kind`` and carry only
    OpenHands-agent fields. Treating a missing discriminator as ``'openhands'``
    lets those payloads validate without a migration.

    ``'llm'`` is still a valid tag, routed to the deprecated
    :class:`LLMAgentSettings` subclass.
    """
    if isinstance(value, AgentSettingsBase):
        return value.agent_kind
    if isinstance(value, dict):
        return value.get("agent_kind", "openhands")
    return "openhands"


AgentSettingsConfig = Annotated[
    Annotated[OpenHandsAgentSettings, Tag("openhands")]
    | Annotated[LLMAgentSettings, Tag("llm")]
    | Annotated[ACPAgentSettings, Tag("acp")],
    Discriminator(_agent_settings_discriminator),
]
"""Discriminated union over the agent-settings variants.

Use :func:`validate_agent_settings` or a :class:`~pydantic.TypeAdapter`
to validate/construct instances from raw payloads. Use
:func:`default_agent_settings` for the default (LLM-agent) shape.

Named ``AgentSettingsConfig`` rather than ``AgentSettings`` because the
old concrete ``AgentSettings`` class was removed after its deprecation
deadline. Use this union for fields that accept any supported settings
variant.
"""


_AGENT_SETTINGS_ADAPTER: TypeAdapter[
    OpenHandsAgentSettings | LLMAgentSettings | ACPAgentSettings
] = TypeAdapter(AgentSettingsConfig)


def validate_agent_settings(
    data: Any,
    *,
    context: Mapping[str, Any] | None = None,
    persisted: bool = False,
) -> OpenHandsAgentSettings | LLMAgentSettings | ACPAgentSettings:
    """Load and validate an agent-settings payload.

    Persisted payloads are migrated to the current schema version before
    validation, including legacy ``agent_kind: "llm"`` payloads from before the
    ``OpenHandsAgentSettings`` rename. Pass ``persisted=True`` for stored data,
    so a payload without ``schema_version`` is migrated as a legacy row rather
    than validated as a request.
    """
    if isinstance(data, OpenHandsAgentSettings | ACPAgentSettings):
        return data
    payload = _migrate_agent_settings_payload(data, persisted=persisted)
    # The v1->v2 migration renames the deprecated ``agent_kind: 'llm'`` tag, but
    # only while advancing ``schema_version``. A payload already at the current
    # version keeps the ``llm`` tag and would dispatch to the deprecated
    # ``LLMAgentSettings`` subclass; canonicalize unconditionally so the loader
    # always returns a ``{openhands, acp}`` variant.
    if payload.get("agent_kind") == "llm":
        payload["agent_kind"] = "openhands"
    return _AGENT_SETTINGS_ADAPTER.validate_python(payload, context=context)


def _merge_patch(base: dict[str, Any], diff: Mapping[str, Any]) -> dict[str, Any]:
    """Apply an RFC 7386 JSON Merge Patch.

    Nested mappings merge recursively; ``None`` deletes a key; every other value
    overwrites. Matches the merge semantics used by the settings stores so call
    sites can delegate without a behavior change.
    """
    result = dict(base)
    for key, value in diff.items():
        if value is None:
            result.pop(key, None)
        elif isinstance(value, Mapping) and isinstance(result.get(key), Mapping):
            result[key] = _merge_patch(result[key], value)
        else:
            result[key] = value
    return result


def _server_wide_settings(dumped: Mapping[str, Any]) -> dict[str, Any]:
    """Project a settings dump onto the state no single agent variant owns."""
    carried: dict[str, Any] = {"mcp_config": dumped["mcp_config"]}
    if (dumped.get("agent_context") or {}).get("load_memory"):
        carried["agent_context"] = {"load_memory": True}
    if critic_api_key := dumped["verification"]["critic_api_key"]:
        carried["verification"] = {"critic_api_key": critic_api_key}
    return carried


def apply_agent_settings_diff(
    base: Any,
    diff: Mapping[str, Any] | None,
    *,
    context: Mapping[str, Any] | None = None,
) -> OpenHandsAgentSettings | ACPAgentSettings:
    """Apply a sparse agent-settings diff to a base, narrowing on ``agent_kind``.

    ``agent_kind`` is a one-way narrowing gate, never a conversion knob:

    * When ``diff`` changes ``agent_kind``, start from a *fresh* base for the
      target variant. Deep-merging across the union boundary would either fail
      validation (ACP's nullable ``agent_context`` is invalid for OpenHands) or
      silently drop the outgoing variant's fields (the variants ignore unknown
      keys), producing a mongrel row.
    * ``mcp_config``, ``agent_context.load_memory`` and
      ``verification.critic_api_key`` are server-wide, not variant state: they are
      preserved across a kind change and the diff patches them as it would within
      a variant.
    * When ``agent_kind`` is unchanged or omitted, deep-merge the diff within
      the variant (``None`` unsets a key, per :func:`_merge_patch`).

    ``base`` may be a raw persisted mapping or a settings instance; it is
    migrated and validated first. The merged result is re-validated against
    :data:`AgentSettingsConfig`, so the return is always a canonical variant.
    This is the single owner of agent-settings diff application; settings stores
    should delegate here instead of hand-rolling the dump/merge/validate dance.
    """
    base_settings = validate_agent_settings(base, context=context, persisted=True)
    if not diff:
        return base_settings
    merge_base = base_settings.model_dump(
        mode="json", context=client_context("plaintext")
    )
    new_kind = diff.get("agent_kind")
    if new_kind and new_kind != base_settings.agent_kind:
        merge_base = {"agent_kind": new_kind, **_server_wide_settings(merge_base)}
    return validate_agent_settings(_merge_patch(merge_base, diff), context=context)


def default_agent_settings() -> OpenHandsAgentSettings:
    """Return a default :class:`OpenHandsAgentSettings` instance.

    This is the drop-in replacement for the old bare ``AgentSettings()``
    constructor call — the default-ever-since variant is the LLM agent.
    """
    return OpenHandsAgentSettings()


def create_agent_from_settings(
    settings: OpenHandsAgentSettings | ACPAgentSettings,
) -> AgentBase:
    """Dispatch to the variant's ``create_agent()`` method.

    Returns either :class:`~openhands.sdk.agent.Agent` (LLM variant) or
    :class:`~openhands.sdk.agent.ACPAgent` (ACP variant).
    """
    return settings.create_agent()


def export_agent_settings_schema() -> SettingsSchema:
    """Export a combined schema for the :data:`AgentSettingsConfig` union.

    Walks both variants, tags each non-shared section with its variant,
    and returns a single :class:`SettingsSchema`. The discriminator
    (``agent_kind``) is intentionally **not** emitted as a schema field
    — each variant lives on its own settings page in the GUI, and the
    page injects the correct ``agent_kind`` value on save. Sections
    carry a ``variant`` tag (``'openhands'``, ``'acp'``, or ``None`` for
    shared) so the frontend can filter by the page's variant.
    """
    llm_schema = OpenHandsAgentSettings.export_schema()
    acp_schema = ACPAgentSettings.export_schema()

    merged_sections: list[SettingsSectionSchema] = []
    merged_by_key: dict[tuple[str, str | None], SettingsSectionSchema] = {}

    def _merge(schema: SettingsSchema, default_variant: str) -> None:
        for section in schema.sections:
            # "general" is shared across variants; tag non-shared keys
            # with the variant so the GUI can filter sections by variant.
            if section.key == _GENERAL_SECTION_KEY and section.variant is None:
                effective_variant: str | None = None
            else:
                effective_variant = section.variant or default_variant

            existing = merged_by_key.get((section.key, effective_variant))
            if existing is None:
                merged = section.model_copy(update={"variant": effective_variant})
                merged_by_key[(section.key, effective_variant)] = merged
                merged_sections.append(merged)
            else:
                # Same (key, variant) across invocations — union fields by key.
                seen_keys = {f.key for f in existing.fields}
                for field in section.fields:
                    if field.key not in seen_keys:
                        existing.fields.append(field)

    _merge(llm_schema, default_variant="openhands")
    _merge(acp_schema, default_variant="acp")

    return SettingsSchema(model_name="AgentSettings", sections=merged_sections)


def settings_section_metadata(field: FieldInfo) -> SettingsSectionMetadata | None:
    extra = field.json_schema_extra
    if not isinstance(extra, dict):
        return None

    metadata = extra.get(SETTINGS_SECTION_METADATA_KEY)
    if metadata is None:
        return None
    return SettingsSectionMetadata.model_validate(metadata)


def settings_metadata(field: FieldInfo) -> SettingsFieldMetadata | None:
    extra = field.json_schema_extra
    if not isinstance(extra, dict):
        return None

    metadata = extra.get(SETTINGS_METADATA_KEY)
    if metadata is None:
        return None
    return SettingsFieldMetadata.model_validate(metadata)


_GENERAL_SECTION_KEY = "general"
_GENERAL_SECTION_LABEL = "General"
_GENERAL_SECTION_METADATA = SettingsSectionMetadata(
    key=_GENERAL_SECTION_KEY,
    label=_GENERAL_SECTION_LABEL,
)


def export_settings_schema(model: type[BaseModel]) -> SettingsSchema:
    """Export a structured settings schema for a Pydantic settings model.

    The returned schema groups nested models into sections and describes each
    exported field with its label, type, default, dependencies, choices, and
    whether the value should be treated as secret input.
    """
    sections: list[SettingsSectionSchema] = []
    sections_by_key: dict[str, SettingsSectionSchema] = {}

    def ensure_section(metadata: SettingsSectionMetadata) -> SettingsSectionSchema:
        section = sections_by_key.get(metadata.key)
        if section is not None:
            return section
        section = SettingsSectionSchema(
            key=metadata.key,
            label=metadata.label or _humanize_name(metadata.key),
            fields=[],
            variant=metadata.variant,
        )
        sections_by_key[metadata.key] = section
        sections.append(section)
        return section

    for field_name, field in model.model_fields.items():
        explicit_section_metadata = settings_section_metadata(field)
        section_metadata = explicit_section_metadata or _GENERAL_SECTION_METADATA
        nested_models = _nested_model_types(field.annotation)

        # Nested section (e.g., llm, condenser, critic)
        if explicit_section_metadata is not None and nested_models:
            section_default = field.get_default(call_default_factory=True)
            section = ensure_section(explicit_section_metadata)
            seen_nested_fields: dict[str, SettingsFieldSchema] = {}
            for nested_model in nested_models:
                for nested_key, nested_field in nested_model.model_fields.items():
                    if nested_field.exclude:
                        continue
                    metadata = settings_metadata(nested_field)
                    if metadata is None:
                        continue
                    existing_field = seen_nested_fields.get(nested_key)
                    if existing_field is not None:
                        existing_choice_values = {
                            choice.value for choice in existing_field.choices
                        }
                        for choice in _extract_choices(nested_field.annotation):
                            if choice.value not in existing_choice_values:
                                existing_field.choices.append(choice)
                                existing_choice_values.add(choice.value)
                        continue
                    default_value = None
                    if (
                        isinstance(section_default, BaseModel)
                        and nested_key in type(section_default).model_fields
                    ):
                        default_value = dict(section_default).get(nested_key)
                    # Expand LLM fields into their sub-fields so the UI can
                    # render them as individual inputs instead of a single
                    # JSON textarea.
                    llm_sub_models = [
                        m for m in _nested_model_types(nested_field.annotation)
                        if m.__name__ == "LLM"
                    ]
                    if llm_sub_models:
                        for sub_key, sub_field in llm_sub_models[0].model_fields.items():
                            if sub_field.exclude:
                                continue
                            sub_meta = settings_metadata(sub_field)
                            if sub_meta is None:
                                continue
                            sub_default = (
                                dict(default_value).get(sub_key)
                                if isinstance(default_value, BaseModel)
                                else None
                            )
                            section.fields.append(
                                SettingsFieldSchema(
                                    key=f"{explicit_section_metadata.key}.{nested_key}.{sub_key}",
                                    label=(
                                        sub_meta.label
                                        if sub_meta.label is not None
                                        else _humanize_name(sub_key)
                                    ),
                                    description=sub_field.description,
                                    section=section.key,
                                    section_label=section.label,
                                    value_type=_infer_value_type(sub_field.annotation),
                                    default=_normalize_default(sub_default),
                                    prominence=sub_meta.prominence,
                                    depends_on=[
                                        f"{explicit_section_metadata.key}.{nested_key}.{dep}"
                                        for dep in sub_meta.depends_on
                                    ],
                                    secret=_contains_secret(sub_field.annotation),
                                    choices=_extract_choices(sub_field.annotation),
                                    variant=section.variant,
                                )
                            )
                    else:
                        field_schema = SettingsFieldSchema(
                            key=f"{explicit_section_metadata.key}.{nested_key}",
                            label=(
                                metadata.label
                                if metadata.label is not None
                                else _humanize_name(nested_key)
                            ),
                            description=nested_field.description,
                            section=section.key,
                            section_label=section.label,
                            value_type=_infer_value_type(nested_field.annotation),
                            default=_normalize_default(default_value),
                            prominence=metadata.prominence,
                            depends_on=[
                                f"{explicit_section_metadata.key}.{dependency}"
                                for dependency in metadata.depends_on
                            ],
                            secret=_contains_secret(nested_field.annotation),
                            choices=_extract_choices(nested_field.annotation),
                            # Field-level variant falls back to the enclosing
                            # section's variant — nested fields inherit their
                            # parent section's variant by default.
                            variant=metadata.variant or section.variant,
                        )
                        seen_nested_fields[nested_key] = field_schema
                        section.fields.append(field_schema)
            continue

        metadata = settings_metadata(field)
        if metadata is None:
            continue

        default_value = field.get_default(call_default_factory=True)
        section = ensure_section(section_metadata)
        section.fields.append(
            SettingsFieldSchema(
                key=field_name,
                label=(
                    metadata.label
                    if metadata.label is not None
                    else _humanize_name(field_name)
                ),
                description=field.description,
                section=section.key,
                section_label=section.label,
                value_type=_infer_value_type(field.annotation),
                default=_normalize_default(default_value),
                prominence=metadata.prominence,
                depends_on=list(metadata.depends_on),
                secret=_contains_secret(field.annotation),
                choices=_extract_choices(field.annotation),
                # Top-level field: use its own variant if set, otherwise
                # fall back to the enclosing section's variant.
                variant=metadata.variant or section.variant,
            )
        )

    return SettingsSchema(model_name=model.__name__, sections=sections)


def _nested_model_types(annotation: Any) -> tuple[type[BaseModel], ...]:
    seen: set[type[BaseModel]] = set()
    models: list[type[BaseModel]] = []
    for candidate in _annotation_options(annotation):
        if (
            isinstance(candidate, type)
            and issubclass(candidate, BaseModel)
            and candidate not in seen
        ):
            seen.add(candidate)
            models.append(candidate)
    return tuple(models)


def _annotation_options(annotation: Any) -> tuple[Any, ...]:
    origin = get_origin(annotation)
    if origin is None or origin is Literal:
        return (annotation,)
    if origin in (list, tuple, set, frozenset, dict):
        return (annotation,)

    options: list[Any] = []
    for arg in get_args(annotation):
        if arg is type(None):
            continue
        options.extend(_annotation_options(arg))
    return tuple(options) or (annotation,)


def _contains_secret(annotation: Any) -> bool:
    return any(option is SecretStr for option in _annotation_options(annotation))


def _infer_value_type(annotation: Any) -> SettingsValueType:
    choices = _choice_values(annotation)
    if choices:
        return _value_type_for_values(choices)

    options = _annotation_options(annotation)
    if all(_is_stringish(option) for option in options):
        return "string"
    if all(option is bool for option in options):
        return "boolean"
    if all(option is int for option in options):
        return "integer"
    if all(option in (int, float) for option in options):
        return "number"
    if all(_is_array_annotation(option) for option in options):
        return "array"
    if all(_is_object_annotation(option) for option in options):
        return "object"
    return "string"


def _is_stringish(annotation: Any) -> bool:
    return annotation in (str, SecretStr, Path)


def _is_array_annotation(annotation: Any) -> bool:
    return get_origin(annotation) in (list, tuple, set, frozenset)


def _is_object_annotation(annotation: Any) -> bool:
    origin = get_origin(annotation)
    if origin is dict:
        return True
    return isinstance(annotation, type) and issubclass(annotation, BaseModel)


def _choice_values(annotation: Any) -> list[SettingsChoiceValue]:
    inner = _annotation_options(annotation)
    if len(inner) != 1:
        return []

    candidate = inner[0]
    origin = get_origin(candidate)
    if origin is Literal:
        return [
            value
            for value in get_args(candidate)
            if isinstance(value, (bool, int, float, str))
        ]
    if isinstance(candidate, type) and issubclass(candidate, Enum):
        return [
            member.value
            for member in candidate
            if isinstance(member.value, (bool, int, float, str))
        ]
    return []


def _value_type_for_values(values: list[SettingsChoiceValue]) -> SettingsValueType:
    if all(isinstance(value, bool) for value in values):
        return "boolean"
    if all(isinstance(value, int) and not isinstance(value, bool) for value in values):
        return "integer"
    if all(
        isinstance(value, (int, float)) and not isinstance(value, bool)
        for value in values
    ):
        return "number"
    return "string"


def _extract_choices(annotation: Any) -> list[SettingsChoice]:
    inner = _annotation_options(annotation)
    if len(inner) != 1:
        return []

    candidate = inner[0]
    origin = get_origin(candidate)
    if origin is Literal:
        return [
            SettingsChoice(value=value, label=str(value))
            for value in get_args(candidate)
            if isinstance(value, (bool, int, float, str))
        ]
    if isinstance(candidate, type) and issubclass(candidate, Enum):
        return [
            SettingsChoice(
                value=member.value,
                label=_humanize_name(member.name),
            )
            for member in candidate
            if isinstance(member.value, (bool, int, float, str))
        ]
    return []


def _normalize_default(value: Any) -> Any:
    if isinstance(value, SecretStr):
        return None
    if isinstance(value, Enum):
        return _normalize_default(value.value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {str(key): _normalize_default(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_normalize_default(item) for item in value]
    if isinstance(value, (bool, int, float, str)) or value is None:
        return value
    return None


def _humanize_name(name: str) -> str:
    acronyms = {"api", "aws", "id", "llm", "url"}
    words = []
    for part in name.split("_"):
        words.append(part.upper() if part in acronyms else part.capitalize())
    return " ".join(words)
