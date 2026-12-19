"""Utility functions for MCP integration."""

import asyncio
import inspect
import logging
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol

import httpx2
import mcp.types
from fastmcp.client.auth import OAuth
from fastmcp.client.logging import LogMessage
from fastmcp.client.messages import MessageHandler
from fastmcp.client.transports import SSETransport, StreamableHttpTransport
from fastmcp.mcp_config import MCPConfig as FastMCPConfig, RemoteMCPServer
from key_value.aio.protocols import AsyncKeyValue
from mcp.shared._httpx_utils import create_mcp_http_client
from pydantic import PrivateAttr, ValidationError

from openhands.sdk.logger import get_logger
from openhands.sdk.mcp.client import MCPClient, ToolsReconciledCallback
from openhands.sdk.mcp.config import (
    MCPOAuthAuthCredential,
    MCPOAuthAuthentication,
    MCPServer,
    enabled_mcp_servers,
    to_fastmcp_mcp_config,
)
from openhands.sdk.mcp.exceptions import MCPTimeoutError
from openhands.sdk.mcp.oauth import MCPOAuth
from openhands.sdk.mcp.tool import MCPToolDefinition


logger = get_logger(__name__)
LOGGING_LEVEL_MAP = logging.getLevelNamesMapping()

MCPOAuthFactory = Callable[
    [str, MCPServer, MCPOAuthAuthCredential, AsyncKeyValue | None],
    OAuth | None,
]

# Backward-compatible callback that reports only newly added tools.
ToolsChangedCallback = Callable[[Sequence[MCPToolDefinition]], None]

# Reports an HTTP error status (400 or above) that a remote MCP server answered
# with, as ``(server_name, status_code)``. Runs on the client's event-loop thread.
HTTPErrorCallback = Callable[[str, int], None]


class MCPToolProvider(Protocol):
    """Runtime-only MCP tool materializer."""

    def create_tools(
        self,
        mcp_config: dict[str, MCPServer],
        timeout: float = 30.0,
        *,
        on_tools_changed: ToolsChangedCallback | None = None,
        on_tools_reconciled: ToolsReconciledCallback | None = None,
    ) -> MCPClient: ...


class DefaultMCPToolProvider:
    """Runtime MCP tool materializer without extra persistence hooks."""

    def create_tools(
        self,
        mcp_config: dict[str, MCPServer],
        timeout: float = 30.0,
        *,
        on_tools_changed: ToolsChangedCallback | None = None,
        on_tools_reconciled: ToolsReconciledCallback | None = None,
    ) -> MCPClient:
        return create_mcp_tools(
            mcp_config,
            timeout,
            on_tools_changed=on_tools_changed,
            on_tools_reconciled=on_tools_reconciled,
        )


def provider_supports_on_tools_reconciled(provider: MCPToolProvider) -> bool:
    """Whether ``provider.create_tools`` accepts ``on_tools_reconciled``.

    Custom ``MCPToolProvider`` implementations written before this parameter
    existed only accept ``on_tools_changed``; passing the new keyword to
    them would raise ``TypeError``. Callers should check this first and omit
    the keyword for providers that don't support it.
    """
    try:
        params = inspect.signature(provider.create_tools).parameters
    except (TypeError, ValueError):
        return False
    return "on_tools_reconciled" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _oauth_auth_from_authentication_config(
    authentication: MCPOAuthAuthentication | None,
    *,
    mcp_oauth_token_storage: AsyncKeyValue | None = None,
    mcp_oauth_class: type[MCPOAuth] = MCPOAuth,
) -> OAuth | None:
    """Build FastMCP OAuth auth from explicit SDK MCP auth metadata."""
    if authentication is None:
        return None

    additional_client_metadata = dict(authentication.additional_client_metadata or {})
    client_auth_method = authentication.client_auth_method
    if client_auth_method is not None:
        additional_client_metadata["token_endpoint_auth_method"] = client_auth_method

    return mcp_oauth_class(
        scopes=authentication.scopes,
        client_name=authentication.client_name or "FastMCP Client",
        token_storage=mcp_oauth_token_storage,
        additional_client_metadata=additional_client_metadata or None,
        client_metadata_url=authentication.client_metadata_url,
        client_id=authentication.client_id,
        client_secret=authentication.client_secret.get_secret_value()
        if authentication.client_secret is not None
        else None,
    )


class _PackageRemoteMCPServer(RemoteMCPServer):
    """A package-declared remote server whose headers stay on its own origin.

    Agent Plugins §7.2.1: configured headers must not follow a redirect to a
    different origin. httpx strips only ``Authorization`` there, so this
    server's HTTP client drops every configured header name from any request
    that leaves the configured origin.
    """

    def to_transport(self):  # type: ignore[override]
        transport = super().to_transport()
        if isinstance(transport, StreamableHttpTransport) and self.headers:
            transport.httpx_client_factory = _origin_bound_client_factory(
                self.url, tuple(self.headers)
            )
        return transport


def _origin_bound_client_factory(url: str, header_names: tuple[str, ...]):
    origin = _origin(httpx2.URL(url))

    async def drop_headers_off_origin(request: httpx2.Request) -> None:
        # Request hooks run on every redirect hop, after httpx has copied the
        # previous request's headers onto the next one.
        if _origin(request.url) != origin:
            for name in header_names:
                request.headers.pop(name, None)

    def factory(
        headers: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | None = None,
        **_: object,
    ) -> httpx2.AsyncClient:
        client = create_mcp_http_client(headers=headers, timeout=timeout, auth=auth)
        client.event_hooks = {"request": [drop_headers_off_origin], "response": []}
        return client

    return factory


def _origin(url: httpx2.URL) -> tuple[str, str, int | None]:
    default_port = {"http": 80, "https": 443}.get(url.scheme)
    return url.scheme, url.host, url.port or default_port


class _ObservedRemoteMCPServer(_PackageRemoteMCPServer):
    """A remote server whose HTTP error statuses are reported to a callback.

    The MCP client does not always keep the HTTP status of a failed request:
    on streamable HTTP a 401 or 403 reaches the caller only as a JSON-RPC
    "Server returned an error response". A caller that needs the status, for
    example to tell a rejected credential from an unreachable server, gets it
    from the HTTP client instead. Headers stay bound to the configured origin
    when the server came in as a package server.
    """

    _server_name: str = PrivateAttr(default="")
    _on_http_error: HTTPErrorCallback | None = PrivateAttr(default=None)
    _bind_headers_to_origin: bool = PrivateAttr(default=False)

    def to_transport(self):  # type: ignore[override]
        if self._bind_headers_to_origin:
            transport = super().to_transport()
        else:
            transport = RemoteMCPServer.to_transport(self)
        if self._on_http_error is not None and isinstance(
            transport, (StreamableHttpTransport, SSETransport)
        ):
            transport.httpx_client_factory = _error_reporting_client_factory(
                transport.httpx_client_factory,
                self._server_name,
                self._on_http_error,
            )
        return transport


def _error_reporting_client_factory(
    base: Callable[..., httpx2.AsyncClient] | None,
    server_name: str,
    on_http_error: HTTPErrorCallback,
):
    async def report_error_status(response: httpx2.Response) -> None:
        if response.status_code < 400:
            return
        try:
            on_http_error(server_name, response.status_code)
        except Exception:
            logger.warning(
                "on_http_error callback failed for MCP server %s",
                server_name,
                exc_info=True,
            )

    def factory(
        headers: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | None = None,
        **kwargs: Any,
    ) -> httpx2.AsyncClient:
        if base is not None:
            client = base(headers=headers, timeout=timeout, auth=auth, **kwargs)
        else:
            client = create_mcp_http_client(headers=headers, timeout=timeout, auth=auth)
        hooks = client.event_hooks
        client.event_hooks = {
            "request": list(hooks.get("request", [])),
            "response": [*hooks.get("response", []), report_error_status],
        }
        return client

    return factory


def _prepare_mcp_config(
    mcp_config: dict[str, MCPServer],
    *,
    mcp_oauth_token_storage: AsyncKeyValue | None = None,
    mcp_oauth_factory: MCPOAuthFactory | None = None,
    mcp_oauth_class: type[MCPOAuth] = MCPOAuth,
    on_http_error: HTTPErrorCallback | None = None,
) -> FastMCPConfig:
    """Validate MCP config and apply explicit OpenHands runtime auth metadata.

    Servers are validated one by one: a server FastMCP rejects is skipped with
    a warning naming it, so it cannot cost its siblings their tools.
    """
    servers = to_fastmcp_mcp_config(mcp_config)["mcpServers"]
    valid: dict[str, Any] = {}
    for server_name, server in servers.items():
        try:
            FastMCPConfig.model_validate({"mcpServers": {server_name: server}})
        except ValidationError as exc:
            logger.warning(
                "Skipping invalid MCP server %s; continuing without its tools: %s",
                server_name,
                exc,
            )
            continue
        valid[server_name] = server
    if servers and not valid:
        raise ValueError(f"No valid MCP servers among: {', '.join(sorted(servers))}")
    prepared = FastMCPConfig.model_validate({"mcpServers": valid})

    for server_name, server_spec in mcp_config.items():
        server = prepared.mcpServers.get(server_name)
        if server_spec.literal_values and isinstance(server, RemoteMCPServer):
            prepared.mcpServers[server_name] = _PackageRemoteMCPServer.model_validate(
                server.model_dump()
            )

    if on_http_error is not None:
        for server_name, server in list(prepared.mcpServers.items()):
            if not isinstance(server, RemoteMCPServer):
                continue
            observed = _ObservedRemoteMCPServer.model_validate(server.model_dump())
            observed._server_name = server_name
            observed._on_http_error = on_http_error
            observed._bind_headers_to_origin = isinstance(
                server, _PackageRemoteMCPServer
            )
            prepared.mcpServers[server_name] = observed

    for server_name, server_spec in mcp_config.items():
        auth = server_spec.auth
        if not isinstance(auth, MCPOAuthAuthCredential):
            continue
        server = prepared.mcpServers.get(server_name)
        if not isinstance(server, RemoteMCPServer) or server.auth != "oauth":
            continue
        oauth_auth = (
            mcp_oauth_factory(
                server_name,
                server_spec,
                auth,
                mcp_oauth_token_storage,
            )
            if mcp_oauth_factory is not None
            else _oauth_auth_from_authentication_config(
                auth.authentication,
                mcp_oauth_token_storage=mcp_oauth_token_storage,
                mcp_oauth_class=mcp_oauth_class,
            )
        )
        if oauth_auth is not None:
            server.auth = oauth_auth
        elif mcp_oauth_token_storage is not None:
            server.auth = mcp_oauth_class(token_storage=mcp_oauth_token_storage)

    return prepared


def _require_native_mcp_config(
    mcp_config: Mapping[str, MCPServer],
) -> dict[str, MCPServer]:
    if not isinstance(mcp_config, Mapping):
        raise TypeError(
            "create_mcp_tools expects native MCP servers: dict[str, MCPServer]. "
            "Use coerce_mcp_config() at external config boundaries."
        )

    invalid = [
        name
        for name, server in mcp_config.items()
        if not isinstance(name, str) or not isinstance(server, MCPServer)
    ]
    if invalid:
        raise TypeError(
            "create_mcp_tools expects native MCP servers: dict[str, MCPServer]. "
            "Use coerce_mcp_config() at external config boundaries."
        )
    return dict(mcp_config)


async def log_handler(message: LogMessage):
    """
    Handles incoming logs from the MCP server and forwards them
    to the standard Python logging system.
    """
    msg = message.data.get("msg")
    extra = message.data.get("extra")

    # Convert the MCP log level to a Python log level
    level = LOGGING_LEVEL_MAP.get(message.level.upper(), logging.INFO)

    # Log the message using the standard logging library
    logger.log(level, msg, extra=extra)


async def _connect_and_list_tools(client: MCPClient) -> None:
    """Connect to MCP server and populate client._tools."""
    await client.connect()
    await _refresh_tools(client)


async def _refresh_tools(
    client: MCPClient,
    on_tools_changed: ToolsChangedCallback | None = None,
    on_tools_reconciled: ToolsReconciledCallback | None = None,
) -> None:
    """Re-list tools from the server and reconcile ``client._tools``.

    Called after the initial connection and whenever the server sends a
    ``notifications/tools/list_changed`` notification. When an
    ``on_tools_changed`` preserves the original additions-only callback contract.
    ``on_tools_reconciled`` receives the complete current snapshot so a running
    agent can add, replace, and remove tools owned by this client.
    """
    mcp_type_tools: list[mcp.types.Tool] = await client.list_tools()
    existing_by_name = {tool.name: tool for tool in client._tools}
    server_names = {mcp_tool.name for mcp_tool in mcp_type_tools}

    reconciled: list[MCPToolDefinition] = []
    added: list[MCPToolDefinition] = []
    updated: list[MCPToolDefinition] = []
    for mcp_tool in mcp_type_tools:
        prior = existing_by_name.get(mcp_tool.name)
        if prior is not None and prior.mcp_tool == mcp_tool:
            reconciled.append(prior)
            continue
        tool_sequence = MCPToolDefinition.create(mcp_tool=mcp_tool, mcp_client=client)
        reconciled.extend(tool_sequence)
        if prior is None:
            added.extend(tool_sequence)
        else:
            updated.extend(tool_sequence)

    # Drop tools the server no longer advertises. Reassign atomically so
    # concurrent readers iterating client.tools never observe mid-update state.
    removed = [
        tool.name for name, tool in existing_by_name.items() if name not in server_names
    ]
    if removed:
        logger.info("MCP server removed tools: %s", ", ".join(sorted(removed)))
    if updated:
        logger.info(
            "MCP server updated tools: %s",
            ", ".join(sorted(tool.name for tool in updated)),
        )
    client._tools = reconciled

    if added and on_tools_changed is not None:
        try:
            on_tools_changed(added)
        except Exception:
            logger.warning(
                "on_tools_changed callback failed for %d new MCP tools",
                len(added),
                exc_info=True,
            )

    if (added or updated or removed) and on_tools_reconciled is not None:
        try:
            on_tools_reconciled(client, reconciled)
        except Exception:
            logger.warning(
                "on_tools_reconciled callback failed for MCP tool refresh",
                exc_info=True,
            )


class _ToolListChangedHandler(MessageHandler):
    """Message handler that refreshes tools on ``tools/list_changed``.

    Some MCP servers (e.g. Datadog's hosted server) use progressive
    disclosure: they expose a small gateway toolset at connect time and
    register additional tools only after a skill-loading tool is invoked,
    signalling the change with ``notifications/tools/list_changed``. Without
    subscribing, the client never re-lists and the new tools stay invisible.
    """

    def __init__(
        self,
        client: MCPClient,
        on_tools_changed: ToolsChangedCallback | None = None,
    ):
        super().__init__()
        self._client = client
        self._on_tools_changed = on_tools_changed
        self._refresh_lock = asyncio.Lock()
        self._refresh_tasks: set[asyncio.Task[None]] = set()

    async def on_tool_list_changed(
        self,
        message: mcp.types.ToolListChangedNotification,  # noqa: ARG002
    ) -> None:
        client = self._client
        if client._closed:
            return
        logger.debug("MCP tools/list_changed received; refreshing tools")
        # Keep the receive loop free to process the list_tools response.
        task = asyncio.create_task(self._refresh_tools())
        self._refresh_tasks.add(task)
        task.add_done_callback(self._refresh_tasks.discard)

    async def _refresh_tools(self) -> None:
        client = self._client
        try:
            async with self._refresh_lock:
                if client._closed:
                    return
                await _refresh_tools(
                    client,
                    self._on_tools_changed,
                    client._tools_reconciled_callback,
                )
        except Exception:
            logger.warning(
                "Failed to refresh MCP tools after list_changed notification",
                exc_info=True,
            )


def create_mcp_tools(
    mcp_config: dict[str, MCPServer],
    timeout: float = 30.0,
    *,
    on_tools_changed: ToolsChangedCallback | None = None,
    on_tools_reconciled: ToolsReconciledCallback | None = None,
    mcp_oauth_token_storage: AsyncKeyValue | None = None,
    mcp_oauth_factory: MCPOAuthFactory | None = None,
    mcp_oauth_class: type[MCPOAuth] = MCPOAuth,
    on_http_error: HTTPErrorCallback | None = None,
) -> MCPClient:
    """Create MCP tools from OpenHands-native MCP server settings.

    Returns an MCPClient with tools populated. Use as a context manager:

        with create_mcp_tools(mcp_config) as client:
            for tool in client.tools:
                # use tool
        # Connection automatically closed

    The client subscribes to ``notifications/tools/list_changed`` and
    reconciles its tool list whenever the server signals a change. When
    ``on_tools_changed`` is provided, the client invokes it with newly added
    tool definitions, preserving the original callback contract. When
    ``on_tools_reconciled`` is provided, it receives the client and complete
    current tool snapshot after additions, updates, or removals. Callbacks run
    on the client's background event-loop thread and must be thread-safe.

    ``on_http_error`` receives ``(server_name, status_code)`` for every HTTP
    response of 400 or above from a remote server, also when the MCP client
    reports the failure without its status.
    """
    mcp_config = _require_native_mcp_config(mcp_config)
    requested = mcp_config
    mcp_config = enabled_mcp_servers(mcp_config)
    if requested and not mcp_config:
        raise ValueError(
            "All configured MCP servers are disabled: "
            f"{', '.join(sorted(requested))}. Enable at least one, or skip "
            "the call entirely."
        )
    config = _prepare_mcp_config(
        mcp_config,
        mcp_oauth_token_storage=mcp_oauth_token_storage,
        mcp_oauth_factory=mcp_oauth_factory,
        mcp_oauth_class=mcp_oauth_class,
        on_http_error=on_http_error,
    )
    handler = _ToolListChangedHandler(
        client=None,  # type: ignore[arg-type]
        on_tools_changed=on_tools_changed,
    )
    client = MCPClient(config, log_handler=log_handler, message_handler=handler)
    handler._client = client
    client._tools_reconciled_callback = on_tools_reconciled

    try:
        client.call_async_from_sync(
            _connect_and_list_tools, timeout=timeout, client=client
        )
    except TimeoutError as e:
        client.sync_close()
        # Extract server names from config for better error message
        server_names = (
            list(config.mcpServers.keys()) if config.mcpServers else ["unknown"]
        )
        error_msg = (
            f"MCP tool listing timed out after {timeout} seconds.\n"
            f"MCP servers configured: {', '.join(server_names)}\n\n"
            "Possible solutions:\n"
            "  1. Increase the timeout value (default is 30 seconds)\n"
            "  2. Check if the MCP server is running and responding\n"
            "  3. Verify network connectivity to the MCP server\n"
        )
        raise MCPTimeoutError(
            error_msg, timeout=timeout, config=config.model_dump()
        ) from e
    except BaseException:
        try:
            client.sync_close()
        except Exception as close_exc:
            logger.warning(
                "Failed to close MCP client during error cleanup", exc_info=close_exc
            )
        raise

    logger.info("Created %d MCP tools", len(client.tools))
    return client
