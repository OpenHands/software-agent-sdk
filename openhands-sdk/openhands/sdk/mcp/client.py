"""Minimal sync helpers on top of fastmcp.Client, preserving original behavior."""

import asyncio
import contextlib
import inspect
import os
import signal
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from types import CoroutineType
from typing import TYPE_CHECKING, Any, Protocol, Self, cast
from weakref import WeakSet

import httpx2
from anyio.abc import Process
from fastmcp import Client as AsyncMCPClient
from fastmcp.client.transports import StdioTransport, StreamableHttpTransport
from fastmcp.client.transports.base import ClientTransport
from fastmcp.client.transports.config import MCPConfigTransport
from mcp.shared._httpx_utils import create_mcp_http_client

from openhands.sdk.logger import get_logger
from openhands.sdk.mcp.exceptions import MCPError
from openhands.sdk.utils.async_executor import AsyncExecutor


if TYPE_CHECKING:
    from openhands.sdk.mcp.tool import MCPToolDefinition


logger = get_logger(__name__)


class _ExitStackInternals(Protocol):
    _exit_callbacks: Iterable[tuple[bool, Callable[..., Any]]]


class _SessionAwareHTTPFactory:
    """Keep the legacy session's HTTP 404 before mcp parses its JSON-RPC body."""

    def __init__(self, transport: StreamableHttpTransport):
        self.expired: WeakSet[asyncio.Task] = WeakSet()
        self._transport = transport
        self._factory = transport.httpx_client_factory

    def __call__(
        self,
        headers: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | None = None,
        **kwargs: Any,
    ) -> httpx2.AsyncClient:
        if self._factory is None:
            factory = self._transport._make_verify_factory() or create_mcp_http_client
            http = factory(headers=headers, timeout=timeout, auth=auth)
        else:
            if timeout is not None:
                kwargs["timeout"] = timeout
            http = self._factory(headers=headers, auth=auth, **kwargs)

        # FastMCP opens the HTTP client on the owning session runner. Other
        # sessions (including client.new() clones) can share the transport.
        session_task = asyncio.current_task()

        async def observe_response(response: httpx2.Response) -> None:
            if (
                session_task is not None
                and response.status_code == 404
                and response.request.method == "POST"
                and "mcp-session-id" in response.request.headers
            ):
                self.expired.add(session_task)

        http.event_hooks["response"].append(observe_response)
        return http


ToolsChangedCallback = Callable[[Sequence["MCPToolDefinition"]], None]
ToolsReconciledCallback = Callable[
    ["MCPClient", Sequence["MCPToolDefinition"]],
    None,
]


class MCPClient(AsyncMCPClient):
    """MCP client with sync helpers and lifecycle management.

    Extends fastmcp.Client with:
      - call_async_from_sync(awaitable_or_fn, *args, timeout=None, **kwargs)
      - call_sync_from_async(fn, *args, **kwargs)  # await this from async code

    After create_mcp_tools() populates it, use as a sync context manager:

        with create_mcp_tools(config) as client:
            for tool in client.tools:
                # use tool
        # Connection automatically closed

    Or manage lifecycle manually by calling sync_close() when done.
    """

    _executor: AsyncExecutor
    _closed: bool
    _expired_http_sessions: Collection[asyncio.Task] = ()
    _tools: "list[MCPToolDefinition]"
    _tools_changed_callback: ToolsChangedCallback | None
    _tools_reconciled_callback: ToolsReconciledCallback | None

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("mode", "auto")
        super().__init__(*args, **kwargs)
        self._observe_http_sessions()
        self._executor = AsyncExecutor()
        self._closed = False
        self._recovery_lock = asyncio.Lock()
        self._tools = []
        self._tools_refresh_lock = asyncio.Lock()
        self._tools_changed_callback = None
        self._tools_reconciled_callback = None

    def _observe_http_sessions(self) -> None:
        transport = self.transport
        if isinstance(transport, MCPConfigTransport):
            if len(transport.config.mcpServers) != 1:
                return
            transport = transport.transport
        if not isinstance(transport, StreamableHttpTransport):
            return

        factory = transport.httpx_client_factory
        if not isinstance(factory, _SessionAwareHTTPFactory):
            factory = _SessionAwareHTTPFactory(transport)
            transport.httpx_client_factory = factory
        self._expired_http_sessions = factory.expired

    @property
    def tools(self) -> "list[MCPToolDefinition]":
        """The MCP tools using this client connection (returns a copy)."""
        return list(self._tools)

    def new(self) -> Self:
        """Create an independent session with its own recovery and refresh locks."""
        client = cast(Self, super().new())
        client._recovery_lock = asyncio.Lock()
        client._tools_refresh_lock = asyncio.Lock()
        return client

    async def connect(self) -> None:
        """Establish connection to the MCP server."""
        async with self._session_state.lock:
            session_task = self._session_state.session_task
            if session_task is not None and session_task.done():
                self._reset_session_state(full=True)
        try:
            await self.__aenter__()
        except RuntimeError as exc:
            raise MCPError("MCP Connection Failure") from exc

    async def _enter_context(self) -> asyncio.Task[Any]:
        # FastMCP uses this entry point for explicit and context-managed connections.
        async with self._recovery_lock:
            return await super()._enter_context()

    async def _ready_for_tool_call(self) -> bool:
        """Wait for any session change before deciding whether to reconnect."""
        async with self._recovery_lock:
            return self.is_connected()

    async def _drop_failed_session(
        self, failed_session: asyncio.Task[Any] | None
    ) -> None:
        """Retire the failed session only if it still owns the connection."""
        async with self._recovery_lock:
            if (
                failed_session is None
                or self._session_state.session_task is not failed_session
            ):
                return
            try:
                await self._disconnect(force=True)
            except Exception:
                logger.debug("Error dropping lost MCP session", exc_info=True)

    def call_async_from_sync(
        self,
        awaitable_or_fn: Callable[..., Any] | Any,
        *args,
        timeout: float,
        **kwargs,
    ) -> Any:
        """
        Run a coroutine or async function on this client's loop from sync code.

        Usage:
            mcp.call_async_from_sync(async_fn, arg1, kw=...)
            mcp.call_async_from_sync(coro)
        """
        return self._executor.run_async(
            awaitable_or_fn, *args, timeout=timeout, **kwargs
        )

    async def call_sync_from_async(
        self, fn: Callable[..., Any], *args, **kwargs
    ) -> Any:
        """
        Await running a blocking function in the default threadpool from async code.
        """
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, lambda: fn(*args, **kwargs))

    def _get_transport_subprocess_pids(self) -> list[int]:
        """Extract PIDs owned by active FastMCP stdio transports.

        FastMCP retains each stdio context manager on the connection task's
        ``AsyncExitStack``. Its async-generator frame owns the exact process
        object, so this avoids matching another client's subprocess by command.
        """
        pids: list[int] = []
        pending: list[ClientTransport] = [self.transport]
        seen: set[int] = set()

        while pending:
            transport = pending.pop()
            if id(transport) in seen:
                continue
            seen.add(id(transport))

            if isinstance(transport, MCPConfigTransport):
                pending.extend(transport._transports)
            if not isinstance(transport, StdioTransport):
                continue

            task = transport._connect_task
            coroutine = task.get_coro() if task is not None else None
            frame = coroutine.cr_frame if isinstance(coroutine, CoroutineType) else None
            stack = frame.f_locals.get("stack") if frame is not None else None
            stack_internals = (
                cast(_ExitStackInternals, stack)
                if isinstance(stack, contextlib.AsyncExitStack)
                else None
            )
            transport_pids: list[int] = []
            callbacks = (
                stack_internals._exit_callbacks if stack_internals is not None else ()
            )
            for _, callback in callbacks:
                if not inspect.ismethod(callback):
                    continue
                manager = callback.__self__
                if not isinstance(manager, contextlib._AsyncGeneratorContextManager):
                    continue
                generator = manager.gen
                if not inspect.isasyncgen(generator):
                    continue
                generator_frame = generator.ag_frame
                process = (
                    cast(Process | None, generator_frame.f_locals.get("process"))
                    if generator_frame is not None
                    else None
                )
                pid = process.pid if process is not None else None
                if isinstance(pid, int):
                    transport_pids.append(pid)
            if task is not None and not task.done() and not transport_pids:
                logger.warning("Could not extract active stdio transport process PID")
            pids.extend(transport_pids)

        return list(dict.fromkeys(pids))

    @staticmethod
    def _process_group_alive(pgid: int) -> bool:
        """Whether process group ``pgid`` still has at least one member."""
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            # E.g. PermissionError: the group exists, we just cannot signal it.
            return True
        return True

    @staticmethod
    def _signal_process_group(pgid: int, pid: int, sig: int) -> bool:
        """Signal ``pgid``, falling back to ``pid``; False once both are gone."""
        try:
            os.killpg(pgid, sig)
            return True
        except ProcessLookupError:
            return False
        except OSError:
            # The group exists but could not be signalled (e.g. permission
            # denied); still try the leader directly before giving up.
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                return False
            except OSError:
                pass
            return True

    @staticmethod
    def _resolve_process_group(pid: int) -> int | None:
        """Process group for ``pid``, tolerating a leader that already exited."""
        try:
            return os.getpgid(pid)
        except OSError:
            # The leader is gone (typically reaped), so its PGID can no longer
            # be looked up by PID. Stdio transports are spawned with
            # ``start_new_session=True``, which makes the PGID equal to the
            # leader PID; that ID stays allocated while any descendant keeps the
            # group alive, which is the only case where there is work left.
            return pid if MCPClient._process_group_alive(pid) else None

    @staticmethod
    def _wait_for_process_group_exit(pgid: int, timeout: float) -> bool:
        """Poll group existence until it empties or ``timeout`` elapses.

        Existence is probed with ``os.killpg(pgid, 0)`` on the group itself,
        never with the leader PID: a wrapper that exits on SIGTERM may be
        reaped while a descendant survives, and that survivor must still be
        there to receive SIGKILL when this returns ``False``.
        """
        deadline = time.monotonic() + timeout
        while True:
            if not MCPClient._process_group_alive(pgid):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    @staticmethod
    def _kill_process_group(pid: int) -> None:
        """Kill a process and its group (SIGTERM then SIGKILL).

        Liveness and group lookup deliberately do not key on the leader being
        alive. FastMCP starts each stdio server through
        ``anyio.open_process(..., start_new_session=True)``, so a wrapper such as
        ``npm exec`` leads a group that also holds the real ``node`` server. Once
        the wrapper is reaped, ``os.kill(pid, 0)`` raising must not hide the live
        descendant still sitting in that group.
        """
        pgid = MCPClient._resolve_process_group(pid)
        if pgid is None:
            return

        if not MCPClient._signal_process_group(pgid, pid, signal.SIGTERM):
            return
        if MCPClient._wait_for_process_group_exit(pgid, timeout=0.5):
            return
        # The leader may be gone and reaped by now; the group is the unit of
        # work, so SIGKILL it as long as any member still exists.
        MCPClient._signal_process_group(pgid, pid, signal.SIGKILL)

    def _force_kill_subprocesses(self, pids: Sequence[int]) -> None:
        """Kill stdio MCP subprocesses captured before async close."""
        if not pids:
            return
        logger.debug(
            "MCPClient: force-killing %d stdio subprocess(es) after async close: %s",
            len(pids),
            pids,
        )
        for pid in pids:
            self._kill_process_group(pid)

    def sync_close(self) -> None:
        """
        Synchronously close the MCP client and cleanup resources.

        This will attempt to call the async close() method if available,
        then shutdown the background event loop. Safe to call multiple times.

        As a safety net, any stdio MCP subprocesses that survived the async
        close (due to timeout or portal-thread abandonment) are killed
        unconditionally before the executor is shut down.  See issue #4598.
        """
        if self._closed:
            return

        # Best-effort: try async close if parent provides it
        if hasattr(self, "close") and inspect.iscoroutinefunction(self.close):
            try:
                self._executor.run_async(self.close, timeout=10.0)
            except Exception:
                pass  # Ignore close errors during cleanup

        try:
            # Capture only processes still owned by active transports after close.
            # This avoids acting on an exited process's PID if the OS reuses it.
            subprocess_pids = self._get_transport_subprocess_pids()
            self._force_kill_subprocesses(subprocess_pids)
        except Exception:
            logger.warning(
                "Error force-killing stdio subprocesses during MCPClient cleanup",
                exc_info=True,
            )
        finally:
            self._executor.close()
            self._closed = True

    def __del__(self):
        """Cleanup on deletion."""
        try:
            self.sync_close()
        except Exception:
            pass  # Ignore cleanup errors during deletion

    # Sync context manager support
    def __enter__(self) -> "MCPClient":
        return self

    def __exit__(self, *args: object) -> None:
        self.sync_close()

    # Iteration support for tools
    def __iter__(self) -> "Iterator[MCPToolDefinition]":
        return iter(self._tools)

    def __len__(self) -> int:
        return len(self._tools)

    def __getitem__(self, index: int) -> "MCPToolDefinition":
        return self._tools[index]
