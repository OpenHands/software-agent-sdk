"""MCP configuration models and FastMCP normalization."""

from __future__ import annotations

import base64
import copy
from collections.abc import Mapping
from typing import Annotated, Any, Literal, cast

from fastmcp.mcp_config import MCPConfig as FastMCPConfig
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    GetCoreSchemaHandler,
    GetJsonSchemaHandler,
    PrivateAttr,
    SecretStr,
    SerializationInfo,
    TypeAdapter,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema

from openhands.sdk.logger import get_logger
from openhands.sdk.utils.cipher import Cipher
from openhands.sdk.utils.pydantic_secrets import (
    SecretField,
    cipher_context,
    client_context,
)


logger = get_logger(__name__)


_MCP_SECRET = SecretField(redact_as_text=True, serialized_as=str | None)
_MCP_SECRET_MAP = SecretField(
    redact_as_text=True, serialized_as=dict[str, str | None] | None
)


def _dump_model_nonempty(
    model: BaseModel, *, context: Mapping[str, object]
) -> dict[str, Any] | None:
    dumped = cast(
        dict[str, Any],
        model.model_dump(
            mode="json",
            context=context,
            exclude_none=True,
            exclude_defaults=True,
        ),
    )
    return dumped or None


def _drop_empty_fields(value: object) -> object:
    if not isinstance(value, dict):
        return value
    return {key: item for key, item in value.items() if item is not None and item != {}}


def _without_compact_serializer(core_schema: CoreSchema) -> CoreSchema:
    schema_without_serializer = copy.copy(cast(dict[str, Any], core_schema))
    current = schema_without_serializer
    while current.get("type") != "model":
        inner = current.get("schema")
        if not isinstance(inner, dict):
            return core_schema
        copied_inner = copy.copy(inner)
        current["schema"] = copied_inner
        current = copied_inner
    current.pop("serialization", None)
    return cast(CoreSchema, schema_without_serializer)


class _MCPBaseModel(BaseModel):
    @model_serializer(mode="wrap")
    def _serialize_compact(self, handler, _info: SerializationInfo) -> object:
        return _drop_empty_fields(handler(self))

    @classmethod
    def __get_pydantic_json_schema__(
        cls,
        core_schema: CoreSchema,
        handler: GetJsonSchemaHandler,
    ) -> JsonSchemaValue:
        if handler.mode != "serialization":
            return handler(core_schema)
        return handler(_without_compact_serializer(core_schema))


class MCPNoneAuthCredential(_MCPBaseModel):
    strategy: Literal["none"]

    def to_http_headers(self) -> dict[str, str] | None:
        return {}


class MCPApiKeyAuthCredential(_MCPBaseModel):
    strategy: Literal["api_key"]
    value: Annotated[SecretStr | None, _MCP_SECRET] = None
    header_name: str | None = None

    def to_http_headers(self) -> dict[str, str] | None:
        if self.value is None:
            return {}
        value = self.value.get_secret_value()
        if self.header_name:
            return {self.header_name: value}
        return {"Authorization": f"Bearer {value}"}


class MCPBearerAuthCredential(_MCPBaseModel):
    strategy: Literal["bearer"]
    value: Annotated[SecretStr | None, _MCP_SECRET] = None

    def to_http_headers(self) -> dict[str, str] | None:
        if self.value is None:
            return {}
        return {"Authorization": f"Bearer {self.value.get_secret_value()}"}


class MCPBasicAuthCredential(_MCPBaseModel):
    strategy: Literal["basic"]
    username: str
    password: Annotated[SecretStr | None, _MCP_SECRET] = None

    def to_http_headers(self) -> dict[str, str] | None:
        if self.password is None:
            return {}
        return {
            "Authorization": _basic_auth_header(
                self.username,
                self.password.get_secret_value(),
            )
        }


class MCPHeaderAuthCredential(_MCPBaseModel):
    strategy: Literal["header"]
    headers: Annotated[
        dict[str, SecretStr],
        SecretField(redact_as_text=True, serialized_as=dict[str, str | None]),
    ] = Field(default_factory=dict)

    def to_http_headers(self) -> dict[str, str] | None:
        return {name: value.get_secret_value() for name, value in self.headers.items()}


class MCPOAuthTokenState(_MCPBaseModel):
    model_config = ConfigDict(extra="allow")

    access_token: Annotated[SecretStr | None, _MCP_SECRET] = None
    refresh_token: Annotated[SecretStr | None, _MCP_SECRET] = None


class MCPOAuthClientInfoState(_MCPBaseModel):
    model_config = ConfigDict(extra="allow")

    client_secret: Annotated[SecretStr | None, _MCP_SECRET] = None


class MCPOAuthTokenExpiryState(_MCPBaseModel):
    expires_at: float | None = None


MCPOAuthClientAuthMethod = Literal[
    "none",
    "client_secret_post",
    "client_secret_basic",
    "private_key_jwt",
]


class MCPOAuthAuthentication(_MCPBaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["oauth"]
    client_auth_method: MCPOAuthClientAuthMethod | None = None
    scopes: str | list[str] | None = None
    client_name: str | None = None
    client_metadata_url: str | None = None
    client_id: str | None = None
    client_secret: Annotated[SecretStr | None, _MCP_SECRET] = None
    additional_client_metadata: dict[str, Any] | None = None


class _MCPOAuthTokenStateDict(dict[str, Any]):
    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        _source_type: Any,
        handler: GetCoreSchemaHandler,
    ) -> CoreSchema:
        return handler(dict[str, Any])

    @classmethod
    def __get_pydantic_json_schema__(
        cls,
        _core_schema: CoreSchema,
        handler: GetJsonSchemaHandler,
    ) -> JsonSchemaValue:
        return handler(
            _without_compact_serializer(MCPOAuthTokenState.__pydantic_core_schema__)
        )


class _MCPOAuthClientInfoStateDict(dict[str, Any]):
    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        _source_type: Any,
        handler: GetCoreSchemaHandler,
    ) -> CoreSchema:
        return handler(dict[str, Any])

    @classmethod
    def __get_pydantic_json_schema__(
        cls,
        _core_schema: CoreSchema,
        handler: GetJsonSchemaHandler,
    ) -> JsonSchemaValue:
        return handler(
            _without_compact_serializer(
                MCPOAuthClientInfoState.__pydantic_core_schema__
            )
        )


class MCPOAuthStateResponse(_MCPBaseModel):
    tokens: _MCPOAuthTokenStateDict | None = None
    client_info: _MCPOAuthClientInfoStateDict | None = None
    token_expires_at: float | None = None


MCPOAuthTokenStorageField = Literal["tokens", "client_info", "token_expires_at"]


class MCPOAuthState(_MCPBaseModel):
    tokens: MCPOAuthTokenState | None = None
    client_info: MCPOAuthClientInfoState | None = None
    token_expires_at: float | None = None

    @property
    def has_values(self) -> bool:
        return bool(self.to_plain_dict())

    def _to_storage_dict(self, *, context: Mapping[str, object]) -> dict[str, Any]:
        data: dict[str, Any] = {}
        if self.tokens is not None and self.tokens.access_token is not None:
            tokens = _dump_model_nonempty(self.tokens, context=context)
            if tokens is not None:
                data["tokens"] = tokens
        if self.client_info is not None:
            client_info = _dump_model_nonempty(self.client_info, context=context)
            if client_info is not None:
                data["client_info"] = client_info
        if self.token_expires_at is not None:
            data["token_expires_at"] = self.token_expires_at
        return data

    def get_token_storage_value(
        self, field: MCPOAuthTokenStorageField
    ) -> dict[str, Any] | None:
        if field == "tokens":
            if self.tokens is None or self.tokens.access_token is None:
                return None
            return _dump_model_nonempty(
                self.tokens,
                context=client_context("plaintext"),
            )
        if field == "client_info":
            if self.client_info is None:
                return None
            return _dump_model_nonempty(
                self.client_info,
                context=client_context("plaintext"),
            )
        if self.token_expires_at is None:
            return None
        return cast(
            dict[str, Any],
            MCPOAuthTokenExpiryState(expires_at=self.token_expires_at).model_dump(
                mode="json",
                exclude_none=True,
            ),
        )

    def with_token_storage_value(
        self, field: MCPOAuthTokenStorageField, value: Mapping[str, Any]
    ) -> MCPOAuthState:
        if field == "tokens":
            return self.model_copy(
                update={"tokens": MCPOAuthTokenState.model_validate(value)}
            )
        if field == "client_info":
            return self.model_copy(
                update={"client_info": MCPOAuthClientInfoState.model_validate(value)}
            )

        expires_at = MCPOAuthTokenExpiryState.model_validate(value).expires_at
        return self.model_copy(update={"token_expires_at": expires_at})

    def without_token_storage_value(
        self, field: MCPOAuthTokenStorageField
    ) -> tuple[MCPOAuthState, bool]:
        if field == "tokens":
            return self.model_copy(update={"tokens": None}), self.tokens is not None
        if field == "client_info":
            return (
                self.model_copy(update={"client_info": None}),
                self.client_info is not None,
            )
        return (
            self.model_copy(update={"token_expires_at": None}),
            self.token_expires_at is not None,
        )

    def to_plain_dict(self, *, cipher: Cipher | None = None) -> dict[str, Any]:
        """Dump OAuth state with secret values in plaintext.

        When ``cipher`` is provided, encrypted Fernet token strings are first
        validated back through the DataModel so stored/API ciphertext becomes
        usable FastMCP token-storage state.
        """
        if cipher is None:
            return self._to_storage_dict(context=client_context("plaintext"))
        decrypted = type(self).model_validate(
            self._to_storage_dict(context=client_context("plaintext")),
            context=cipher_context(cipher),
        )
        return decrypted._to_storage_dict(context=client_context("plaintext"))

    def to_response(self, *, cipher: Cipher | None = None) -> MCPOAuthStateResponse:
        """Dump OAuth state for API responses: plaintext locally, encrypted remotely."""
        context = (
            client_context("plaintext")
            if cipher is None
            else client_context("encrypted", cipher)
        )
        return MCPOAuthStateResponse.model_validate(
            self._to_storage_dict(context=context)
        )


class MCPOAuthAuthCredential(_MCPBaseModel):
    strategy: Literal["oauth2"]
    authentication: MCPOAuthAuthentication | None = None
    state: MCPOAuthState | None = None

    @field_validator("state", mode="after")
    @classmethod
    def _drop_empty_state(cls, value: MCPOAuthState | None) -> MCPOAuthState | None:
        return value if value is not None and value.has_values else None

    def to_http_headers(self) -> dict[str, str] | None:
        return None


MCPAuthCredential = Annotated[
    MCPNoneAuthCredential
    | MCPApiKeyAuthCredential
    | MCPBearerAuthCredential
    | MCPBasicAuthCredential
    | MCPHeaderAuthCredential
    | MCPOAuthAuthCredential,
    Field(discriminator="strategy"),
]

MCPTransport = Literal["stdio", "http", "streamable-http", "sse"]

MCPToolPinning = Literal["off", "warn", "quarantine"]


class MCPServer(_MCPBaseModel):
    """One MCP server in the settings DataModel.

    A server needs ``command`` (stdio) or ``url`` (remote).
    """

    model_config = ConfigDict(extra="forbid")

    url: str | None = Field(default=None, min_length=1)
    transport: MCPTransport | None = None
    command: str | None = Field(default=None, min_length=1)
    args: list[str] | None = None
    env: Annotated[dict[str, SecretStr] | None, _MCP_SECRET_MAP] = None
    cwd: str | None = None
    description: str | None = None
    icon: str | None = None
    timeout: float | None = None
    sse_read_timeout: float | None = None
    keep_alive: bool | None = None
    headers: Annotated[dict[str, SecretStr] | None, _MCP_SECRET_MAP] = None
    auth: MCPAuthCredential | None = None
    enabled: bool = Field(
        default=True,
        description=(
            "Whether this server is exposed to the agent. A disabled server "
            "stays fully configured -- including its secrets -- but is skipped "
            "when MCP tools are created and when servers are forwarded to an "
            "ACP subprocess."
        ),
    )
    tool_pinning: MCPToolPinning = Field(
        default="off",
        exclude_if=lambda value: value == "off",
        description=(
            "What to do when a tool of this server changes after a conversation "
            "first saw it. 'off': accept the change. 'warn': emit an "
            "MCPToolDriftEvent and keep the tool. 'quarantine': emit the event "
            "and withhold the tool from the agent until it is approved. Has no "
            "effect for ACP agents, which connect to MCP servers themselves."
        ),
    )
    # Never a field: data from outside must not be able to exempt a server from
    # expansion. Only code sets it, via ``as_literal()``.
    _literal_values: bool = PrivateAttr(default=False)

    @model_validator(mode="after")
    def _validate_server(self) -> MCPServer:
        declared_transport = self.effective_transport
        if declared_transport == "stdio" and not self.command:
            raise ValueError("stdio MCP servers require 'command'")
        if declared_transport in {"http", "streamable-http", "sse"} and not self.url:
            raise ValueError("remote MCP servers require 'url'")
        if not self.command and not self.url:
            raise ValueError("MCP servers require 'command' or 'url'")
        if self.auth is not None and self.headers is not None:
            has_authorization_header = any(
                key.lower() == "authorization" for key in self.headers
            )
            if has_authorization_header:
                raise ValueError(
                    "'auth' cannot be combined with an explicit top-level "
                    "'Authorization' header; use auth.strategy='header' instead."
                )
        return self

    @property
    def literal_values(self) -> bool:
        """True if built by :meth:`as_literal`: never ``${VAR}``-expanded.

        In memory only; input cannot set it and dumps do not write it.
        """
        return self._literal_values

    def as_literal(self) -> MCPServer:
        """Return a copy exempt from ``${VAR}`` expansion, for package servers."""
        server = self.model_copy()
        server._literal_values = True
        return server

    @property
    def effective_transport(self) -> MCPTransport | None:
        return self.transport

    @property
    def oauth_auth(self) -> MCPOAuthAuthCredential | None:
        return self.auth if isinstance(self.auth, MCPOAuthAuthCredential) else None

    def initial_oauth_state(
        self, *, cipher: Cipher | None = None
    ) -> MCPOAuthState | None:
        auth = self.oauth_auth
        if auth is None or auth.state is None:
            return None
        return MCPOAuthState.model_validate(
            auth.state.to_plain_dict(cipher=cipher),
            context=cipher_context(cipher),
        )

    def with_decrypted_secrets(self, *, cipher: Cipher | None = None) -> MCPServer:
        if cipher is None:
            return self
        data = self.model_dump(
            mode="json",
            context=client_context("plaintext"),
            exclude_none=True,
            exclude_defaults=True,
        )
        return type(self).model_validate(data, context=cipher_context(cipher))


_MCP_CONFIG_ADAPTER: TypeAdapter[dict[str, MCPServer]] = TypeAdapter(
    dict[str, MCPServer]
)
_MCP_SERVER_KNOWN_FIELDS = frozenset(MCPServer.model_fields)


def _normalize_transport_field(transport: object) -> object:
    return "http" if transport == "shttp" else transport


def _normalize_server_transport_field(
    server: Mapping[str, object],
) -> dict[str, object]:
    normalized = dict(server)
    typed_transport = normalized.pop("type", None)
    if "transport" not in normalized and typed_transport is not None:
        normalized["transport"] = _normalize_transport_field(typed_transport)
    elif "transport" in normalized:
        normalized["transport"] = _normalize_transport_field(normalized["transport"])
    return normalized


def drop_unknown_mcp_server_fields(server: Mapping[str, object]) -> dict[str, object]:
    server = _normalize_server_transport_field(server)
    return {
        key: value for key, value in server.items() if key in _MCP_SERVER_KNOWN_FIELDS
    }


def _extract_mcp_config(value: object) -> object:
    """Extract a server map from SDK-native or external FastMCP-shaped input."""
    if value in (None, {}):
        return {}
    if isinstance(value, FastMCPConfig):
        return value.model_dump(exclude_none=True, exclude_defaults=True).get(
            "mcpServers", {}
        )
    if isinstance(value, Mapping) and "mcpServers" in value:
        servers = value.get("mcpServers")
        return servers if servers is not None else {}
    return value


def drop_mcp_servers_without_endpoint(
    mcp_config: Mapping[str, object],
) -> dict[str, object]:
    """Drop raw servers with neither ``command`` nor ``url``, with a warning.

    For stored data only: such a server was accepted before ``MCPServer``
    required one of them, and keeping it would make the whole payload fail to
    load. Input from callers must still be validated and rejected.
    """
    dropped = sorted(
        name
        for name, server in mcp_config.items()
        if isinstance(server, Mapping)
        and not server.get("command")
        and not server.get("url")
    )
    if dropped:
        logger.warning(
            "Dropping stored MCP server(s) with neither 'command' nor 'url': %s",
            ", ".join(dropped),
        )
    return {name: server for name, server in mcp_config.items() if name not in dropped}


def coerce_mcp_config(
    value: object, *, context: Mapping[str, object] | None = None
) -> dict[str, MCPServer]:
    value = _extract_mcp_config(value)
    if isinstance(value, Mapping):
        value = {
            name: drop_unknown_mcp_server_fields(server)
            if isinstance(server, Mapping)
            else server
            for name, server in value.items()
        }
    return _MCP_CONFIG_ADAPTER.validate_python(
        value,
        context=context,
    )


def _basic_auth_header(username: str, password: str) -> str:
    token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    return f"Basic {token}"


def _normalize_server_for_fastmcp(
    server: Mapping[str, Any],
) -> dict[str, Any]:
    server = copy.deepcopy(dict(server))
    # ``enabled`` and ``tool_pinning`` are OpenHands-side; FastMCP server models
    # are ``extra="allow"``, so leaving them in would be silently absorbed rather
    # than rejected. Callers are expected to have dropped disabled servers
    # already (see ``enabled_mcp_servers``) -- this only keeps the keys from
    # leaking through the public ``to_fastmcp_mcp_config`` boundary.
    server.pop("enabled", None)
    server.pop("tool_pinning", None)
    auth = server.pop("auth", None)
    raw_headers = server.get("headers")
    headers = dict(raw_headers) if isinstance(raw_headers, Mapping) else {}

    if isinstance(auth, dict):
        strategy = auth.get("strategy")
        if strategy == "api_key":
            value = auth.get("value")
            header_name = auth.get("header_name")
            if isinstance(value, str) and value:
                if isinstance(header_name, str) and header_name:
                    headers[header_name] = value
                else:
                    server["auth"] = value
        elif strategy == "bearer":
            value = auth.get("value")
            if isinstance(value, str) and value:
                server["auth"] = value
        elif strategy == "basic":
            username = auth.get("username")
            password = auth.get("password")
            if isinstance(username, str) and isinstance(password, str):
                headers["Authorization"] = _basic_auth_header(username, password)
        elif strategy == "header":
            auth_headers = auth.get("headers")
            if isinstance(auth_headers, dict):
                headers.update(auth_headers)
        elif strategy == "oauth2":
            server["auth"] = "oauth"
            authentication = auth.get("authentication")
            if isinstance(authentication, Mapping):
                server["authentication"] = dict(authentication)
    elif isinstance(auth, str):
        server["auth"] = auth

    if headers:
        server["headers"] = headers
    elif "headers" in server:
        server.pop("headers", None)

    return server


def dump_mcp_config(
    mcp_config: Mapping[str, MCPServer],
    *,
    context: Mapping[str, object] | None = None,
) -> dict[str, dict[str, Any]]:
    dump_context = client_context("plaintext") if context is None else context
    return {
        name: cast(
            dict[str, Any],
            server.model_dump(
                mode="json",
                context=dump_context,
                exclude_none=True,
                exclude_defaults=True,
            ),
        )
        for name, server in mcp_config.items()
    }


def enabled_mcp_servers(
    mcp_config: Mapping[str, MCPServer],
) -> dict[str, MCPServer]:
    """Drop servers the user has switched off.

    Disabled servers stay in the settings map (so their configuration and
    secrets survive) but must never reach a live MCP connection, whether the
    agent turns them into SDK tools or an ACP subprocess connects to them
    itself.
    """
    return {name: server for name, server in mcp_config.items() if server.enabled}


def to_fastmcp_mcp_config(
    mcp_config: Mapping[str, MCPServer],
    *,
    cipher: Cipher | None = None,
) -> dict[str, Any]:
    context = client_context("plaintext", cipher) if cipher else None
    return {
        "mcpServers": {
            name: _normalize_server_for_fastmcp(server)
            for name, server in dump_mcp_config(
                mcp_config,
                context=context,
            ).items()
        },
    }
