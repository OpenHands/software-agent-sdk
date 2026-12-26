"""Run the OpenHands agent server in an Amber microVM."""

import asyncio
import atexit
import threading
from collections.abc import AsyncIterator
from concurrent.futures import Future
from contextlib import asynccontextmanager, suppress
from importlib.metadata import version
from pathlib import PurePosixPath
from secrets import token_urlsafe
from typing import TYPE_CHECKING, Annotated, Any, Self
from uuid import uuid4

import httpx
from pydantic import BeforeValidator, ConfigDict, Field, PrivateAttr

from openhands.sdk.logger import get_logger
from openhands.sdk.utils.pydantic_secrets import SecretField
from openhands.sdk.workspace import RemoteWorkspace
from openhands.sdk.workspace.base import _convert_path_to_str


if TYPE_CHECKING:
    from amber_sdk import AsyncAmberClient, AsyncSandbox  # pyright: ignore[reportMissingImports]


logger = get_logger(__name__)
_LOOPBACK = "127.0.0.1"
_GUEST_PORT = 8000
_TTL_SECONDS = 600

_INSTALL_SERVER = """set -eu
version=$1
mkdir -p -- "$2"
case "$(uname -m)" in
    x86_64) arch=x86_64 ;;
    aarch64) arch=arm64 ;;
    *) exit 1 ;;
esac
asset="agent-server-$version-linux-$arch"
url="https://github.com/OpenHands/software-agent-sdk/releases/download/v$version"
cd "$(mktemp -d)"
curl -fsSL "$url/SHA256SUMS" -o SHA256SUMS
curl -fsSL "$url/$asset" -o "$asset"
awk -v asset="$asset" '$2 == asset {print}' SHA256SUMS | sha256sum --check --status
chmod 700 "$asset"
printf '%s/%s' "$PWD" "$asset"
"""

# Door transports the helper's stdin and stdout as binary streams. A local FIN
# ends the guest socket's write side while allowing its response to drain.
_CONNECT_GUEST = """import os
import socket
import sys
import threading

with socket.create_connection(("127.0.0.1", int(sys.argv[1]))) as sock:
    def send():
        while data := os.read(0, 65536):
            sock.sendall(data)
        sock.shutdown(socket.SHUT_WR)

    threading.Thread(target=send, daemon=True).start()
    while data := sock.recv(65536):
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
"""


async def _relay(
    sandbox: "AsyncSandbox",
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    try:
        process = await sandbox.exec_stream(
            ["python3", "-c", _CONNECT_GUEST, str(_GUEST_PORT)]
        )

        async def send() -> None:
            while data := await reader.read(65536):
                await process.write(data)
            await process.close_stdin()

        async def drain_stderr() -> None:
            async for _ in process.stderr:
                pass

        try:
            async with asyncio.TaskGroup() as group:
                sender = group.create_task(send())
                group.create_task(drain_stderr())
                async for data in process.stdout:
                    writer.write(data)
                    await writer.drain()
                sender.cancel()
                await process.wait()
        finally:
            with suppress(Exception):
                await process.kill()
    except Exception:
        # Door failures may include private placement details.
        logger.debug("Amber workspace connection closed.")
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()


@asynccontextmanager
async def _tunnel(sandbox: "AsyncSandbox") -> AsyncIterator[str]:
    connections: dict[asyncio.Task[None], asyncio.StreamWriter] = {}

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(_relay(sandbox, reader, writer))
        connections[task] = writer
        task.add_done_callback(connections.pop)

    server = await asyncio.start_server(accept, _LOOPBACK, 0)
    try:
        yield f"http://{_LOOPBACK}:{server.sockets[0].getsockname()[1]}"
    finally:
        server.close()
        for task, writer in connections.items():
            writer.close()
            task.cancel()
        await asyncio.gather(*connections, return_exceptions=True)
        await server.wait_closed()


async def _delete_sandbox(
    client: "AsyncAmberClient", sandbox: "AsyncSandbox | None", name: str
) -> None:
    if sandbox is not None:
        try:
            await sandbox.delete()
            return
        except Exception:
            pass
    # The site can allocate a sandbox before Door provisioning fails.
    for info in await client.list(name=name):
        await client.delete(info.id)


async def _start_server(
    sandbox: "AsyncSandbox", working_dir: str, session_key: str
) -> None:
    install = await sandbox.exec(
        [
            "sh",
            "-c",
            _INSTALL_SERVER,
            "sh",
            version("openhands-agent-server"),
            working_dir,
        ],
        timeout=120,
    )
    if not install.ok:
        raise RuntimeError("Could not install the OpenHands agent server in Amber.")
    await sandbox.exec_detached(
        [install.stdout_text, "--host", _LOOPBACK, "--port", str(_GUEST_PORT)],
        cwd=working_dir,
        env={"SESSION_API_KEY": session_key},
    )
    ready = await sandbox.exec(
        [
            "sh",
            "-c",
            'until curl -fsS --max-time 1 "$1" >/dev/null 2>&1; do sleep 1; done',
            "sh",
            f"http://{_LOOPBACK}:{_GUEST_PORT}/health",
        ],
        timeout=60,
    )
    if not ready.ok:
        raise RuntimeError("The OpenHands agent server did not become ready in Amber.")


class _Runtime:
    def __init__(
        self, client: "AsyncAmberClient", size: str, working_dir: str, session_key: str
    ) -> None:
        self.ready: Future[str] = Future()
        self._stop = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._cleanup_failed = False
        self._thread = threading.Thread(
            target=self._run,
            args=(client, size, working_dir, session_key),
            name="openhands-amber",
            daemon=True,
        )
        self._thread.start()

    def _run(
        self, client: "AsyncAmberClient", size: str, working_dir: str, session_key: str
    ) -> None:
        try:
            asyncio.run(self._serve(client, size, working_dir, session_key))
        except (Exception, asyncio.CancelledError):
            if not self.ready.done():
                self.ready.set_exception(
                    RuntimeError("Could not start the Amber workspace.")
                )
            else:
                self._cleanup_failed = True

    async def _serve(
        self, client: "AsyncAmberClient", size: str, working_dir: str, session_key: str
    ) -> None:
        self._loop = asyncio.get_running_loop()
        name = f"openhands-{uuid4().hex}"
        sandbox = None
        async with client:
            try:
                sandbox = await client.create(
                    size,
                    name=name,
                    idempotency_key=name,
                    network="public",
                    ttl_seconds=_TTL_SECONDS,
                )
                async with sandbox.lease_heartbeat(ttl_seconds=_TTL_SECONDS):
                    await _start_server(sandbox, working_dir, session_key)
                    async with _tunnel(sandbox) as host:
                        self.ready.set_result(host)
                        await self._stop.wait()
            finally:
                try:
                    await _delete_sandbox(client, sandbox, name)
                except Exception:
                    self._cleanup_failed = True
                    logger.warning(
                        "Amber workspace deletion could not be confirmed. "
                        "Its lease will expire."
                    )

    def close(self) -> None:
        # If startup is still in flight, let the bounded setup finish so its
        # create response and cleanup stay owned by the same worker.
        with suppress(Exception):
            self.ready.result()
        if self._loop is not None:
            with suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join()
        if self._cleanup_failed:
            raise RuntimeError("Could not complete Amber workspace cleanup.")


class AmberWorkspace(RemoteWorkspace):
    """Remote OpenHands workspace using a disposable Amber microVM.

    Install `amber-sandbox>=0.2.0` and sign in with `amber login`, or set
    `AMBER_API_KEY`. The VM uses public egress to fetch the matching OpenHands
    release and reach model providers. The agent server listens on loopback.
    Use the workspace as a context manager and close its conversations first.
    """

    model_config = ConfigDict(hide_input_in_errors=True)

    working_dir: Annotated[str, BeforeValidator(_convert_path_to_str)] = (
        "/tmp/openhands-workspace"
    )
    host: str = Field(default="", exclude=True, repr=False)
    api_key: Annotated[str | None, SecretField()] = Field(
        default=None, exclude=True, repr=False
    )
    amber_api_key: Annotated[str | None, SecretField()] = Field(
        default=None, exclude=True, repr=False
    )
    size: str = "s"

    _runtime: _Runtime | None = PrivateAttr(default=None)

    def model_post_init(self, context: Any) -> None:
        if not PurePosixPath(self.working_dir).is_absolute():
            raise ValueError("AmberWorkspace requires an absolute guest working_dir.")
        try:
            from amber_sdk import AsyncAmberClient  # pyright: ignore[reportMissingImports]
        except ImportError:
            raise ImportError("AmberWorkspace requires amber-sandbox>=0.2.0.") from None

        try:
            client = AsyncAmberClient(api_key=self.amber_api_key, browser_login=False)
        except Exception:
            raise RuntimeError(
                "Could not configure Amber. Sign in with amber login or set "
                "AMBER_API_KEY."
            ) from None

        self.api_key = token_urlsafe(32)
        runtime = _Runtime(client, self.size, self.working_dir, self.api_key)
        self._runtime = runtime
        try:
            self.host = runtime.ready.result()
            super().model_post_init(context)
            self.client.get("/health", timeout=10).raise_for_status()
        except BaseException as exc:
            self._close_at_exit()
            if isinstance(exc, httpx.HTTPError):
                raise RuntimeError(
                    "Could not connect to the Amber agent server."
                ) from None
            raise
        atexit.register(self._close_at_exit)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        try:
            super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            if exc_type is None:
                self.close()
            else:
                self._close_at_exit()

    @property
    def client(self) -> httpx.Client:
        if self._runtime is None:
            raise RuntimeError("The Amber workspace is closed.")
        return super().client

    def _close_at_exit(self) -> None:
        with suppress(Exception):
            self.close()

    def close(self) -> None:
        """Close the tunnel and delete the Amber sandbox."""
        atexit.unregister(self._close_at_exit)
        runtime, self._runtime = self._runtime, None
        if runtime is not None:
            try:
                self.reset_client()
            finally:
                runtime.close()

    def cleanup(self) -> None:
        """Close the workspace and release its sandbox."""
        self.close()
