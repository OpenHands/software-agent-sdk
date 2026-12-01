"""Run and supervise the sandbox capture daemon behind turn snapshots."""

import asyncio
import contextlib
import os
from dataclasses import dataclass, field
from pathlib import Path

from openhands.agent_server.config import Config
from openhands.agent_server.persistence import ServerStores
from openhands.sdk.conversation.turn_snapshot import SOCKET_ENV, TurnSnapshotter
from openhands.sdk.logger import get_logger


logger = get_logger(__name__)

DEFAULT_SOCKET = "/var/openhands/turn-capture.sock"
API_KEY_ENV = "TURN_CAPTURE_API_KEY"
EXCLUDE_ENV = "TURN_CAPTURE_EXCLUDE"


def server_state_paths(config: Config) -> list[str]:
    """Absolute directories the server writes its own state to."""
    stores = ServerStores.from_config(config)
    workspace = Path(os.path.abspath(config.workspace_path))
    paths: list[str] = []
    for directory in (
        config.conversations_path,
        config.bash_events_dir,
        stores.profile_dir,
        stores.workspace_dir,
    ):
        absolute = Path(os.path.abspath(directory))
        if workspace.is_relative_to(absolute):
            logger.warning("Not excluding %s: it contains the workspace", absolute)
            continue
        for candidate in (absolute, absolute.resolve()):
            if str(candidate) not in paths:
                paths.append(str(candidate))
    return paths


@dataclass
class TurnSnapshotService:
    binary: str
    socket_path: str = DEFAULT_SOCKET
    api_key: str | None = field(default=None, repr=False)
    exclude_paths: list[str] = field(default_factory=list)
    start_timeout: float = 10.0
    flush_timeout: float = 10.0
    restart_delay: float = 1.0
    max_restart_delay: float = 60.0
    _process: asyncio.subprocess.Process | None = field(default=None, init=False)
    _supervisor: asyncio.Task[None] | None = field(default=None, init=False)
    _original_socket_env: str | None = field(default=None, init=False)
    _started: bool = field(default=False, init=False)

    @classmethod
    def from_config(cls, config: Config) -> "TurnSnapshotService | None":
        binary = config.turn_snapshot_binary
        if binary is None:
            return None
        if not binary.is_file():
            logger.warning("Turn snapshots disabled: %s does not exist", binary)
            return None
        return cls(
            binary=str(binary),
            socket_path=config.turn_snapshot_socket or DEFAULT_SOCKET,
            api_key=config.session_api_keys[0] if config.session_api_keys else None,
            exclude_paths=server_state_paths(config),
        )

    @property
    def _snapshotter(self) -> TurnSnapshotter:
        return TurnSnapshotter(self.socket_path, self.flush_timeout)

    async def start(self) -> bool:
        """Launch the daemon and point conversations at it once it answers."""
        self._started = True
        self._original_socket_env = os.environ.get(SOCKET_ENV)
        try:
            started = await self._launch()
        except Exception:
            logger.warning("Turn snapshot daemon failed to start", exc_info=True)
            started = False
        if not started:
            os.environ.pop(SOCKET_ENV, None)
            logger.warning("Turn snapshots disabled: daemon did not answer")
            return False
        os.environ[SOCKET_ENV] = self.socket_path
        self._supervisor = asyncio.create_task(self._supervise())
        return True

    async def stop(self) -> None:
        """Flush pending uploads, then terminate the daemon."""
        if not self._started:
            return
        try:
            if self._supervisor is not None:
                self._supervisor.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._supervisor
                self._supervisor = None
            if self._process is not None and self._process.returncode is None:
                reply = await asyncio.to_thread(
                    self._snapshotter.flush, self.flush_timeout
                )
                if reply.get("status") != "ok":
                    logger.warning("Turn snapshot flush incomplete: %s", reply)
                await self._terminate()
        except Exception:
            logger.warning("Error stopping the turn snapshot daemon", exc_info=True)
        if self._original_socket_env is None:
            os.environ.pop(SOCKET_ENV, None)
        else:
            os.environ[SOCKET_ENV] = self._original_socket_env

    def _command(self) -> list[str]:
        command = [self.binary, "daemon", "--socket", self.socket_path]
        if os.name == "nt" or os.geteuid() == 0:
            return command
        return ["sudo", "-n", "-E", *command]

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        if self.api_key and not env.get(API_KEY_ENV):
            env[API_KEY_ENV] = self.api_key
        if self.exclude_paths:
            env[EXCLUDE_ENV] = ":".join(
                [*filter(None, [env.get(EXCLUDE_ENV)]), *self.exclude_paths]
            )
        return env

    async def _launch(self) -> bool:
        try:
            self._process = await asyncio.create_subprocess_exec(
                *self._command(),
                env=self._env(),
                stdin=asyncio.subprocess.DEVNULL,
            )
        except OSError as e:
            logger.warning("Could not launch %s: %s", self.binary, e)
            return False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.start_timeout
        while self._process.returncode is None and loop.time() < deadline:
            reply = await asyncio.to_thread(self._snapshotter.ping)
            if reply.get("status") == "ok":
                logger.info(
                    "Turn snapshot daemon ready (pid %s, version %s)",
                    reply.get("pid"),
                    reply.get("version"),
                )
                return True
            await asyncio.sleep(0.1)
        await self._terminate()
        return False

    async def _supervise(self) -> None:
        loop = asyncio.get_running_loop()
        delay = self.restart_delay
        while True:
            process = self._process
            assert process is not None
            started = loop.time()
            code = await process.wait()
            if loop.time() - started > self.max_restart_delay:
                delay = self.restart_delay
            logger.warning(
                "Turn snapshot daemon exited with %s; restarting in %.1fs", code, delay
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, self.max_restart_delay)
            try:
                await self._launch()
            except Exception:
                logger.warning("Turn snapshot daemon restart failed", exc_info=True)

    async def _terminate(self) -> None:
        process = self._process
        if process is None or process.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 2)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
