"""Preview services: long-running servers a conversation declares for its Apps.

The agent declares them in ``<working_dir>/.openhands/services.json``::

    {"services": [{"name": "game", "command": "python3 -m http.server $PORT"}]}

Each service runs with a shell in the working directory, gets its port in
``$PORT`` and writes its output to ``.openhands/services/<name>.log``. The
server restarts a service that exits, with backoff, and stops a conversation's
services when it is deleted and every service on shutdown.

Commands come from the workspace, like ``.openhands/setup.sh``. They start only
for a conversation that is running or that a client asks to start, never when
the server boots.
"""

import asyncio
import os
import re
import signal
import socket
import time
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from openhands.sdk.logger import get_logger
from openhands.sdk.utils import sanitized_env


logger = get_logger(__name__)

SERVICES_FILE = Path(".openhands") / "services.json"
SERVICES_LOG_DIR = Path(".openhands") / "services"
MAX_SERVICES = 4
# Ports for a server without WORKER_<n> variables, which serves many
# conversations on one host.
LOCAL_PORTS = range(12000, 13000)
_WORKER_VARIABLE = re.compile(r"WORKER_(\d+)")
_STOP_TIMEOUT_SECONDS = 5.0

PreviewServiceState = Literal["starting", "running", "restarting", "failed", "stopped"]


class PreviewServiceDeclaration(BaseModel):
    """One entry of ``.openhands/services.json``."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(
        pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$",
        description="Short slug, unique in the file; names the log file",
    )
    command: str = Field(
        min_length=1,
        description="Shell command run in the working directory with $PORT set",
    )


class PreviewServicesFile(BaseModel):
    """The whole ``.openhands/services.json``."""

    model_config = ConfigDict(extra="forbid")

    services: list[PreviewServiceDeclaration] = Field(max_length=MAX_SERVICES)

    @field_validator("services")
    @classmethod
    def _unique_names(
        cls, services: list[PreviewServiceDeclaration]
    ) -> list[PreviewServiceDeclaration]:
        names = [service.name for service in services]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"duplicate service names: {', '.join(duplicates)}")
        return services


class PreviewServiceStatus(BaseModel):
    """What a preview service is doing now."""

    name: str
    command: str
    port: int | None = Field(description="The port in the service's $PORT")
    worker: str | None = Field(
        description="The WORKER_<n> variable the port came from, if any"
    )
    status: PreviewServiceState
    restarts: int = 0
    last_exit_code: int | None = None
    error: str | None = None


class PreviewServices(BaseModel):
    """The preview services of one conversation."""

    services: list[PreviewServiceStatus]
    error: str | None = Field(
        default=None,
        description="Why services.json declares no service, when it is invalid",
    )


def read_declarations(
    working_dir: Path,
) -> tuple[list[PreviewServiceDeclaration], str | None]:
    """The services ``working_dir`` declares, or none and the reason."""
    try:
        text = (working_dir / SERVICES_FILE).read_text()
    except FileNotFoundError:
        return [], None
    except (OSError, UnicodeDecodeError) as exc:
        return [], f"Cannot read {SERVICES_FILE}: {exc}"
    try:
        return PreviewServicesFile.model_validate_json(text).services, None
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(map(str, error['loc'])) or 'file'}: {error['msg']}"
            for error in exc.errors(include_url=False)
        )
        return [], f"Invalid {SERVICES_FILE}: {problems}"


def _bindable(port: int) -> bool:
    with socket.socket() as sock:
        try:
            sock.bind(("", port))
        except OSError:
            return False
    return True


class PortPool:
    """One port per (conversation, service), never shared.

    With ``WORKER_<n>`` variables (set by every Cloud sandbox provider) the
    pool is those ports, handed out in order. Without them it is the free
    ports of :data:`LOCAL_PORTS`. A service keeps its port, through restarts
    and command changes, until it is removed from the file or its conversation
    is deleted.
    """

    def __init__(self, workers: dict[str, int]) -> None:
        self._workers = workers
        self._held: dict[tuple[UUID, str], tuple[int, str | None]] = {}

    @classmethod
    def from_environ(cls) -> "PortPool":
        workers = sorted(
            (int(match[1]), name, int(value))
            for name, value in os.environ.items()
            if (match := _WORKER_VARIABLE.fullmatch(name)) and value.isdigit()
        )
        return cls({name: port for _, name, port in workers})

    def take(self, key: tuple[UUID, str]) -> tuple[int, str | None] | None:
        """The port held for ``key``, newly reserved if needed; None if none left."""
        if key in self._held:
            return self._held[key]
        in_use = {port for port, _ in self._held.values()}
        candidates = (
            [(port, worker) for worker, port in self._workers.items()]
            if self._workers
            else [(port, None) for port in LOCAL_PORTS]
        )
        free = next(
            (c for c in candidates if c[0] not in in_use and _bindable(c[0])), None
        )
        if free is not None:
            self._held[key] = free
        return free

    def give_back(self, key: tuple[UUID, str]) -> None:
        self._held.pop(key, None)


def _signal_group(pgid: int, sig: signal.Signals) -> None:
    # macOS answers EPERM for a group whose members are all zombies.
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _group_exited(pgid: int) -> bool:
    deadline = time.monotonic() + _STOP_TIMEOUT_SECONDS
    while _group_alive(pgid):
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.05)
    return True


async def _terminate(process: asyncio.subprocess.Process) -> None:
    """Stop the shell's whole process group, not just the shell."""
    _signal_group(process.pid, signal.SIGTERM)
    if not await _group_exited(process.pid):
        _signal_group(process.pid, signal.SIGKILL)
        await _group_exited(process.pid)
    await process.wait()


async def _spawn(
    command: str, working_dir: Path, port: int | None, log: BinaryIO
) -> asyncio.subprocess.Process:
    """Start ``command`` in its own process group.

    Cancelled midway, asyncio would kill only the shell and leave whatever it
    already forked running, so the start is shielded and its group stopped.
    """
    start = asyncio.ensure_future(
        asyncio.create_subprocess_shell(
            command,
            cwd=working_dir,
            env={**sanitized_env(), "PORT": str(port)},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=log,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
    )
    try:
        return await asyncio.shield(start)
    except asyncio.CancelledError:
        with suppress(OSError):
            await _terminate(await start)
        raise


async def _accepts_connections(port: int) -> bool:
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection("localhost", port), timeout=1
        )
    except (OSError, TimeoutError):
        return False
    writer.close()
    with suppress(OSError):
        await writer.wait_closed()
    return True


def _open_log(path: Path) -> BinaryIO:
    path.parent.mkdir(parents=True, exist_ok=True)
    gitignore = path.parent / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text("*\n")
    return path.open("wb", buffering=0)


@dataclass(eq=False)
class _Service:
    declaration: PreviewServiceDeclaration
    port: int | None
    worker: str | None
    status: PreviewServiceState = "starting"
    restarts: int = 0
    last_exit_code: int | None = None
    error: str | None = None
    process: asyncio.subprocess.Process | None = None
    task: asyncio.Task | None = None

    def snapshot(self) -> PreviewServiceStatus:
        return PreviewServiceStatus(
            name=self.declaration.name,
            command=self.declaration.command,
            port=self.port,
            worker=self.worker,
            status=self.status,
            restarts=self.restarts,
            last_exit_code=self.last_exit_code,
            error=self.error,
        )


@dataclass(eq=False)
class _ConversationState:
    working_dir: Path
    services: dict[str, _Service] = field(default_factory=dict)
    error: str | None = None


@dataclass
class PreviewServiceManager:
    """Runs the preview services of every conversation on this server."""

    ports: PortPool = field(default_factory=PortPool.from_environ)
    poll_interval: float = 2.0
    first_backoff: float = 1.0
    max_backoff: float = 30.0
    # A service that exits this many times in a row, each within
    # ``stable_after`` seconds of starting, is given up on.
    max_quick_exits: int = 5
    stable_after: float = 30.0
    _conversations: dict[UUID, _ConversationState] = field(
        default_factory=dict, init=False
    )
    _locks: defaultdict[UUID, asyncio.Lock] = field(
        default_factory=lambda: defaultdict(asyncio.Lock), init=False
    )
    _runs: dict[UUID, asyncio.Task] = field(default_factory=dict, init=False)
    _watchers: dict[UUID, asyncio.Task] = field(default_factory=dict, init=False)
    _closed: bool = field(default=False, init=False)

    async def status(self, conversation_id: UUID, working_dir: Path) -> PreviewServices:
        """What runs now, or what the file declares if nothing was started."""
        state = self._conversations.get(conversation_id)
        if state is not None:
            return PreviewServices(
                services=[service.snapshot() for service in state.services.values()],
                error=state.error,
            )
        declarations, error = await asyncio.to_thread(read_declarations, working_dir)
        return PreviewServices(
            services=[
                PreviewServiceStatus(
                    name=declaration.name,
                    command=declaration.command,
                    port=None,
                    worker=None,
                    status="stopped",
                )
                for declaration in declarations
            ],
            error=error,
        )

    async def reconcile(
        self, conversation_id: UUID, working_dir: Path
    ) -> PreviewServices:
        """Make the running services match ``services.json``.

        A service whose command is unchanged and whose supervisor still runs is
        left alone; removed or changed ones are stopped, and new, changed,
        failed or portless ones are started.
        """
        async with self._locks[conversation_id]:
            if self._closed:
                return await self.status(conversation_id, working_dir)
            declarations, error = await asyncio.to_thread(
                read_declarations, working_dir
            )
            state = self._conversations.setdefault(
                conversation_id, _ConversationState(working_dir)
            )
            state.error = error
            wanted = {declaration.name: declaration for declaration in declarations}
            for name, service in list(state.services.items()):
                if (
                    wanted.get(name) == service.declaration
                    and service.task is not None
                    and not service.task.done()
                ):
                    continue
                await self._stop(service)
                del state.services[name]
                if name not in wanted:
                    self.ports.give_back((conversation_id, name))
            services: dict[str, _Service] = {}
            for declaration in declarations:
                services[declaration.name] = state.services.get(
                    declaration.name
                ) or self._start(conversation_id, state.working_dir, declaration)
            state.services = services
            return await self.status(conversation_id, working_dir)

    def watch_run(
        self, conversation_id: UUID, working_dir: Path, run: asyncio.Task
    ) -> None:
        """Reconcile when ``services.json`` changes while ``run`` lasts, and
        once more when it ends."""
        if self._closed:
            return
        self._runs[conversation_id] = run
        if conversation_id not in self._watchers:
            self._watchers[conversation_id] = asyncio.create_task(
                self._watch(conversation_id, working_dir)
            )

    async def stop_conversation(self, conversation_id: UUID) -> None:
        """Stop a conversation's services and forget it."""
        watcher = self._watchers.pop(conversation_id, None)
        self._runs.pop(conversation_id, None)
        if watcher is not None:
            watcher.cancel()
            with suppress(asyncio.CancelledError):
                await watcher
        async with self._locks[conversation_id]:
            state = self._conversations.pop(conversation_id, None)
            if state is None:
                return
            await asyncio.gather(
                *(self._stop(service) for service in state.services.values())
            )
            for name in state.services:
                self.ports.give_back((conversation_id, name))

    async def close(self) -> None:
        """Stop every service; nothing starts afterwards."""
        self._closed = True
        conversation_ids = set(self._conversations) | set(self._watchers)
        await asyncio.gather(
            *(
                self.stop_conversation(conversation_id)
                for conversation_id in conversation_ids
            )
        )

    async def _watch(self, conversation_id: UUID, working_dir: Path) -> None:
        path = working_dir / SERVICES_FILE
        seen: float | None = None
        while True:
            run = self._runs[conversation_id]
            ended = run.done()
            try:
                mtime = path.stat().st_mtime
            except OSError:
                mtime = None
            if ended or mtime != seen:
                seen = mtime
                try:
                    await self.reconcile(conversation_id, working_dir)
                except Exception:
                    logger.exception(
                        "Failed to reconcile preview services of %s", conversation_id
                    )
            # No await between this check and the cleanup: a run started
            # meanwhile is watched by this loop rather than by nobody.
            if ended and self._runs.get(conversation_id) is run:
                del self._runs[conversation_id]
                del self._watchers[conversation_id]
                return
            await asyncio.wait([run], timeout=self.poll_interval)

    def _start(
        self,
        conversation_id: UUID,
        working_dir: Path,
        declaration: PreviewServiceDeclaration,
    ) -> _Service:
        reserved = self.ports.take((conversation_id, declaration.name))
        if reserved is None:
            return _Service(
                declaration, None, None, status="failed", error="no port left"
            )
        service = _Service(declaration, *reserved)
        service.task = asyncio.create_task(self._supervise(service, working_dir))
        return service

    async def _stop(self, service: _Service) -> None:
        if service.task is not None:
            service.task.cancel()
            with suppress(asyncio.CancelledError):
                await service.task
        service.status = "stopped"

    async def _supervise(self, service: _Service, working_dir: Path) -> None:
        declaration = service.declaration
        log_path = working_dir / SERVICES_LOG_DIR / f"{declaration.name}.log"
        try:
            log = _open_log(log_path)
        except OSError as exc:
            service.status = "failed"
            service.error = f"Cannot write {log_path}: {exc}"
            return
        worker = f" ({service.worker})" if service.worker else ""
        delay = self.first_backoff
        quick_exits = 0
        with log:
            log.write(
                f"[openhands] service {declaration.name!r} on port "
                f"{service.port}{worker}: {declaration.command}\n".encode()
            )
            try:
                while True:
                    service.status = "starting"
                    started = time.monotonic()
                    try:
                        service.process = await _spawn(
                            declaration.command, working_dir, service.port, log
                        )
                    except OSError as exc:
                        service.status = "failed"
                        service.error = f"Cannot start: {exc}"
                        return
                    await self._wait_until_listening(service, service.process)
                    exit_code = await service.process.wait()
                    # Descendants the shell left behind would hold the port.
                    _signal_group(service.process.pid, signal.SIGKILL)
                    service.last_exit_code = exit_code
                    if time.monotonic() - started >= self.stable_after:
                        delay, quick_exits = self.first_backoff, 0
                    else:
                        quick_exits += 1
                    if quick_exits >= self.max_quick_exits:
                        service.status = "failed"
                        service.error = (
                            f"Exited {quick_exits} times in a row, last with "
                            f"code {exit_code}; see {log_path}"
                        )
                        log.write(f"[openhands] {service.error}\n".encode())
                        return
                    service.status = "restarting"
                    log.write(
                        f"[openhands] exited with code {exit_code}; "
                        f"restarting in {delay:g}s\n".encode()
                    )
                    await asyncio.sleep(delay)
                    service.restarts += 1
                    delay = min(delay * 2, self.max_backoff)
            finally:
                process = service.process
                if process is not None and process.returncode is None:
                    await _terminate(process)

    async def _wait_until_listening(
        self, service: _Service, process: asyncio.subprocess.Process
    ) -> None:
        assert service.port is not None
        while process.returncode is None:
            if await _accepts_connections(service.port):
                service.status = "running"
                return
            await asyncio.sleep(0.25)
