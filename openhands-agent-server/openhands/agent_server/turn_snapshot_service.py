import contextlib
import os
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from openhands.agent_server.config import Config
from openhands.agent_server.persistence import ServerStores
from openhands.sdk.conversation.turn_snapshot import SOCKET_ENV
from openhands.sdk.logger import get_logger


logger = get_logger(__name__)
SOCKET_DIR = Path("/run/openhands-turn-snapshot")
API_KEY_ENV = "TURN_CAPTURE_API_KEY"
EXCLUDE_ENV = "TURN_CAPTURE_EXCLUDE"


def server_state_paths(config: Config) -> list[str]:
    stores = ServerStores.from_config(config)
    workspace = Path(os.path.abspath(config.workspace_path))
    working_paths = {workspace, workspace.resolve()}
    paths: dict[str, None] = {}
    for directory in (
        config.conversations_path,
        config.bash_events_dir,
        stores.profile_dir / "profiles",
        stores.profile_dir / "agent-profiles",
        stores.profile_dir / "provider-connections",
        *(
            stores.profile_dir / name
            for name in (
                "settings.json",
                "settings.tmp.*",
                ".settings.lock",
                "secrets.json",
                "secrets.tmp.*",
                ".secrets.lock",
            )
        ),
        *(
            stores.workspace_dir / name
            for name in (
                "workspaces.json",
                "workspaces.tmp.*",
                ".workspaces.lock",
                "projects.json",
                "projects.tmp.*",
                ".projects.lock",
            )
        ),
    ):
        absolute = Path(os.path.abspath(directory))
        candidates = (absolute, absolute.resolve())
        if any(path.is_relative_to(p) for path in working_paths for p in candidates):
            continue
        for candidate in candidates:
            paths[str(candidate)] = None
    return list(paths)


def _socket_path() -> str:
    return str(SOCKET_DIR / f"{os.getpid()}-{uuid.uuid4().hex[:12]}.sock")


@dataclass
class TurnSnapshotService:
    binary: str
    socket_path: str = field(default_factory=_socket_path)
    api_key: str | None = field(default=None, repr=False)
    exclude_paths: list[str] = field(default_factory=list)
    restart_delay: float = 1.0
    max_restart_delay: float = 60.0
    _config: Config | None = field(default=None, repr=False)
    _process: subprocess.Popen[bytes] | None = field(default=None, init=False)
    _supervisor: threading.Thread | None = field(default=None, init=False)
    _stopped: threading.Event = field(default_factory=threading.Event, init=False)
    _original_socket_env: str | None = field(default=None, init=False)

    @classmethod
    def from_config(cls, config: Config) -> "TurnSnapshotService | None":
        binary = config.turn_snapshot_binary
        if binary is None or os.name != "posix":
            return None
        return cls(
            binary=str(binary),
            socket_path=config.turn_snapshot_socket or _socket_path(),
            api_key=config.session_api_keys[0] if config.session_api_keys else None,
            _config=config,
        )

    async def start(self) -> None:
        if self._supervisor is not None:
            return
        self._original_socket_env = os.environ.get(SOCKET_ENV)
        os.environ[SOCKET_ENV] = self.socket_path
        try:
            supervisor = threading.Thread(
                target=self._supervise, name="turn-snapshot-supervisor", daemon=True
            )
            supervisor.start()
        except Exception:
            self._restore_socket_env()
            logger.warning("Could not schedule turn snapshot daemon", exc_info=True)
        else:
            self._supervisor = supervisor

    async def stop(self) -> None:
        if self._supervisor is None:
            return
        self._stopped.set()
        self._restore_socket_env()
        if (process := self._process) is not None:
            _terminate(process)

    def _restore_socket_env(self) -> None:
        if os.environ.get(SOCKET_ENV) != self.socket_path:
            return
        if self._original_socket_env is None:
            os.environ.pop(SOCKET_ENV, None)
        else:
            os.environ[SOCKET_ENV] = self._original_socket_env

    def _command(self) -> list[str]:
        uid = os.geteuid()
        command = [
            self.binary,
            "daemon",
            "--socket",
            self.socket_path,
            "--client-uid",
            str(uid),
            "--parent-pid",
            str(os.getpid()),
        ]
        return ["sudo", "-n", "-E", *command] if uid else command

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        if self.api_key and not env.get(API_KEY_ENV):
            env[API_KEY_ENV] = self.api_key
        exclusions = self.exclude_paths
        if self._config is not None:
            exclusions = [*exclusions, *server_state_paths(self._config)]
        if exclusions:
            env[EXCLUDE_ENV] = ":".join(
                [*filter(None, [env.get(EXCLUDE_ENV)]), *exclusions]
            )
        return env

    def _supervise(self) -> None:
        delay = self.restart_delay
        while not self._stopped.is_set():
            started = time.monotonic()
            try:
                env = self._env()
                if self._stopped.is_set():
                    return
                self._process = subprocess.Popen(
                    self._command(),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
                code = self._wait_for_process(self._process)
                if not self._stopped.is_set():
                    logger.warning("Turn snapshot daemon exited with status %d", code)
            except Exception:
                logger.warning("Could not run turn snapshot daemon", exc_info=True)
            finally:
                self._process = None
            if time.monotonic() - started > self.max_restart_delay:
                delay = self.restart_delay
            self._stopped.wait(delay)
            delay = min(delay * 2, self.max_restart_delay)

    def _wait_for_process(self, process: subprocess.Popen[bytes]) -> int:
        while not self._stopped.is_set():
            try:
                return process.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                pass
        _terminate(process)
        try:
            return process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                process.kill()
            return process.wait()


def _terminate(process: subprocess.Popen[bytes]) -> None:
    with contextlib.suppress(OSError):
        process.terminate()
