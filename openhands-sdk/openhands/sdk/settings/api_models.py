"""API request and response models for settings endpoints.

These models define the contract between SDK clients and agent-server settings
endpoints. They are defined in the SDK so both packages can share them without
circular dependencies (SDK cannot import from agent-server, but agent-server
can import from SDK).

Server-side usage:
    The agent-server imports these models and uses them as FastAPI response_model.

Client-side usage:
    RemoteWorkspace uses these models to validate responses from settings APIs.
    Use the typed accessor methods (``get_agent_settings()``,
    ``get_conversation_settings()``) to parse the raw dicts into typed models.

Note on dict fields:
    ``SettingsResponse`` keeps ``agent_settings`` and ``conversation_settings``
    as dictionaries because the server needs to control how secrets are serialized
    (plaintext/encrypted/redacted) via serialization context. Typed Pydantic fields
    would lose this context during FastAPI's automatic JSON serialization.

    The ``agent_settings`` dictionary has a separate OpenAPI schema that exposes
    known contract fields such as ``mcp_config`` while retaining an extension
    surface. Clients that need runtime type safety should use the accessor methods
    which validate the dictionaries into ``AgentSettingsConfig`` and
    ``ConversationSettings``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    GetJsonSchemaHandler,
    RootModel,
    SecretStr,
)
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema

from openhands.sdk.llm.llm_profile_store import PROFILE_NAME_PATTERN
from openhands.sdk.mcp.config import (
    MCPAuthCredential,
    MCPServer,
    MCPToolPinning,
    MCPTransport,
)
from openhands.sdk.utils.pydantic_secrets import SecretField


# An AgentProfile's stable id is a UUID (the pointer target); reject malformed
# values at the HTTP layer, mirroring ``active_profile``'s name pattern.
UUID_PATTERN = (
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


if TYPE_CHECKING:
    from .model import AgentSettingsConfig, ConversationSettings


# ── Settings API Models ───────────────────────────────────────────────────


class MCPConfig(RootModel[dict[str, MCPServer]]):
    """Canonical persisted MCP server map keyed by stable server name."""


class MCPServerPatch(BaseModel):
    """Sparse RFC 7386 merge patch for one persisted MCP server."""

    model_config = ConfigDict(extra="forbid")

    url: str | None = Field(default=None, min_length=1)
    transport: MCPTransport | None = None
    command: str | None = Field(default=None, min_length=1)
    args: list[str] | None = None
    env: dict[str, SecretStr | None] | None = None
    cwd: str | None = None
    description: str | None = None
    icon: str | None = None
    timeout: float | None = None
    sse_read_timeout: float | None = None
    keep_alive: bool | None = None
    headers: dict[str, SecretStr | None] | None = None
    auth: MCPAuthCredential | None = None
    enabled: bool | None = Field(
        default=None,
        description=(
            "Switch the server off (false) or back on (true) without touching "
            "the rest of its configuration. A null clears the override, which "
            "restores the canonical default (enabled)."
        ),
    )
    tool_pinning: MCPToolPinning | None = Field(
        default=None,
        description=(
            "What to do when a tool of this server changes. A null clears the "
            "override, which restores the canonical default (off)."
        ),
    )


class MCPConfigPatch(RootModel[dict[str, MCPServerPatch | None]]):
    """Sparse MCP map patch; a null map value deletes that named server."""


class _AgentSettingsContract(BaseModel):
    model_config = ConfigDict(extra="allow")

    schema_version: int | None = Field(default=None, ge=1)
    agent_kind: Literal["openhands", "acp"] | None = None
    mcp_config: MCPConfig


class _AgentSettingsPatchContract(BaseModel):
    model_config = ConfigDict(extra="allow")

    mcp_config: MCPConfigPatch | None = None


class _AgentSettingsJsonSchema:
    @classmethod
    def __get_pydantic_json_schema__(
        cls,
        _core_schema: CoreSchema,
        handler: GetJsonSchemaHandler,
    ) -> JsonSchemaValue:
        return handler(_AgentSettingsContract.__pydantic_core_schema__)


class _AgentSettingsPatchJsonSchema:
    @classmethod
    def __get_pydantic_json_schema__(
        cls,
        _core_schema: CoreSchema,
        handler: GetJsonSchemaHandler,
    ) -> JsonSchemaValue:
        return handler(_AgentSettingsPatchContract.__pydantic_core_schema__)


AgentSettingsDict = Annotated[dict[str, Any], _AgentSettingsJsonSchema]
AgentSettingsPatchDict = Annotated[dict[str, Any], _AgentSettingsPatchJsonSchema]


class SettingsResponse(BaseModel):
    """Response model for GET /api/settings.

    Contains the full settings payload including agent configuration,
    conversation settings, active LLM profile, miscellaneous frontend-owned
    settings, and a flag indicating whether an LLM API key is set.

    The ``agent_settings`` and ``conversation_settings`` fields are raw dicts
    because the server controls secret serialization via context. Use the
    typed accessor methods for validation:

    Example::

        response = SettingsResponse.model_validate(api_response.json())
        agent = response.get_agent_settings()  # Returns AgentSettingsConfig
        conv = response.get_conversation_settings()  # Returns ConversationSettings

    ``misc_settings`` is an opaque container for frontend-owned data that the
    agent-server persists but does not interpret — see the docstring of
    :class:`PersistedSettings.misc_settings`.
    """

    agent_settings: AgentSettingsDict
    conversation_settings: dict[str, Any]
    llm_api_key_is_set: bool
    active_profile: str | None = Field(
        default=None,
        description="Name of the currently active LLM profile, if one is selected.",
    )
    active_agent_profile_id: str | None = Field(
        default=None,
        description="Stable id of the currently active AgentProfile, if one is set.",
    )
    active_meta_profile: str | None = Field(
        default=None,
        description="Name of the currently active meta-profile, if one is selected.",
    )
    misc_settings: dict[str, Any] = Field(default_factory=dict)

    def get_agent_settings(self) -> AgentSettingsConfig:
        """Parse and validate ``agent_settings`` into a typed model.

        Returns:
            The validated agent settings as either ``OpenHandsAgentSettings``
            or ``ACPAgentSettings`` depending on the ``agent_kind`` discriminator.
        """
        from .model import validate_agent_settings

        return validate_agent_settings(self.agent_settings)

    def get_conversation_settings(self) -> ConversationSettings:
        """Parse and validate ``conversation_settings`` into a typed model.

        Returns:
            The validated conversation settings.
        """
        from .model import ConversationSettings

        return ConversationSettings.from_persisted(self.conversation_settings)


class SettingsUpdateRequest(BaseModel):
    """Request model for PATCH /api/settings.

    Supports partial updates via diff objects that are deep-merged with
    existing settings. ``misc_settings_diff`` is deep-merged into the
    persisted ``misc_settings`` block with the same semantics as
    ``agent_settings_diff`` and ``conversation_settings_diff``: nested dicts
    merge recursively, and lists are replaced wholesale rather than merged.
    Because ``misc_settings`` is opaque to the agent-server, callers are
    responsible for the shape of what they store there.
    """

    agent_settings_diff: AgentSettingsPatchDict | None = None
    conversation_settings_diff: dict[str, Any] | None = None
    misc_settings_diff: dict[str, Any] | None = None
    active_profile: str | None = Field(
        default=None,
        pattern=PROFILE_NAME_PATTERN,
        description="Name of the active LLM profile to persist; null clears it.",
    )
    active_agent_profile_id: str | None = Field(
        default=None,
        pattern=UUID_PATTERN,
        description="Stable id of the active AgentProfile to persist; null clears it.",
    )
    active_meta_profile: str | None = Field(
        default=None,
        pattern=PROFILE_NAME_PATTERN,
        description="Name of the active meta-profile to persist; null clears it.",
    )


# ── Secrets API Models ────────────────────────────────────────────────────


class SecretItemResponse(BaseModel):
    """Response model for a secret item (without value).

    Used in list responses and as the response for create/update operations.
    """

    name: str
    description: str | None = None
    scope: str | None = None
    scope_description: str | None = None


class SecretsListResponse(BaseModel):
    """Response model for GET /api/settings/secrets.

    Lists all available secrets with their names and descriptions.
    Values are never included in list responses.
    """

    secrets: list[SecretItemResponse]


class SecretCreateRequest(BaseModel):
    """Request model for PUT /api/settings/secrets.

    Creates or updates a secret with the given name and value.
    """

    name: str
    value: Annotated[SecretStr, SecretField(from_client=True)]
    description: str | None = None
