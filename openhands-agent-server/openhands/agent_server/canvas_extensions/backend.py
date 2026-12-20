"""Owned lifecycle for optional Canvas App backend subprocesses."""

import asyncio
import codecs
import gzip
import hashlib
import os
import platform
import re
import shutil
import signal
import socket
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zlib
from collections import deque
from collections.abc import Callable
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Final, Literal
from urllib.parse import urljoin, urlsplit

import psutil
from pydantic import BaseModel, Field

from openhands.agent_server.canvas_extensions.installed import (
    get_installed_canvas_extension,
    get_installed_canvas_extension_manifest,
    get_installed_canvas_extensions_dir,
)
from openhands.agent_server.canvas_extensions.manifest import (
    BackendPlatform,
    CanvasExtensionBackend,
    CanvasExtensionBackendArtifact,
    CanvasExtensionManifest,
)
from openhands.agent_server.canvas_extensions.windows_job import (
    WindowsJob,
    create_windows_job,
)
from openhands.agent_server.canvas_extensions.windows_launcher import launcher_argv
from openhands.agent_server.persistence.store import SecretsStore
from openhands.sdk.conversation.secret_registry import StreamOutputMask
from openhands.sdk.utils.path import get_user_persistence_dir
from openhands.sdk.utils.pydantic_secrets import REDACTED_SECRET_VALUE


BackendState = Literal[
    "missing", "stopped", "starting", "ready", "unhealthy", "unsupported"
]
_SAFE_INHERITED_ENV: Final[frozenset[str]] = frozenset(
    {"LANG", "LC_ALL", "LC_CTYPE", "PATH", "TMPDIR", "TZ"}
)
_MAX_LOG_BYTES: Final[int] = 256 * 1024
_STOP_TIMEOUT_SECONDS: Final[float] = 5
_ARTIFACT_DOWNLOAD_TIMEOUT_SECONDS: Final[float] = 120
_MAX_ARTIFACT_BYTES: Final[int] = 1024 * 1024 * 1024
_MAX_ARTIFACT_REDIRECTS: Final[int] = 5
_PROBE_FAILED_DETAIL: Final[str] = "Backend health probe failed"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        del req, fp, code, msg, headers, newurl
        return None


class BackendRevisionRequest(BaseModel):
    """Explicit approval for one exact installed revision."""

    revision: str = Field(min_length=1)


class BackendSecretGrantRequest(BackendRevisionRequest):
    """Consent to the exact declared names, never credential values."""

    model_config = {"extra": "forbid"}
    secret_refs: list[str]


class BackendStatus(BaseModel):
    """Current state of an installed Canvas App backend."""

    name: str
    state: BackendState
    revision: str | None = None
    prepared_revision: str | None = None
    secret_refs: list[str] = Field(default_factory=list)
    secret_grant_revision: str | None = None
    pid: int | None = None
    port: int | None = None
    detail: str | None = None


class BackendLogs(BaseModel):
    """Bounded combined stdout and stderr output."""

    name: str
    logs: str
    truncated: bool


class _PreparedState(BaseModel):
    revision: str
    platform: BackendPlatform
    artifact_sha256: str
    artifact_dir: str


class _RunRecord(BaseModel):
    """Identifies a backend process group and the server that started it."""

    name: str
    pgid: int
    start_time: int
    server_pid: int
    server_start_time: int


def _process_start_time(pid: int) -> int | None:
    """Return a process's start time in clock ticks since boot (Linux)."""
    if platform.system() in {"Darwin", "Windows"}:
        try:
            return int(psutil.Process(pid).create_time() * 1_000_000)
        except psutil.Error:
            return None
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    # Field 22; the command name (field 2) may contain spaces and parentheses.
    return int(stat.rsplit(")", 1)[1].split()[19])


class _Runtime:
    def __init__(self) -> None:
        self.process: asyncio.subprocess.Process | None = None
        self.windows_job: WindowsJob | None = None
        self.exit_task: asyncio.Task[None] | None = None
        self.port: int | None = None
        self.revision: str | None = None
        self.state: BackendState = "stopped"
        self.detail: str | None = None
        self.secret_values: tuple[bytes, ...] = ()
        self.logs: deque[bytes] = deque()
        self.log_bytes = 0
        self.logs_truncated = False
        self.drain_tasks: list[asyncio.Task[None]] = []
        # The health wait runs in its own task so the name lock stays free for
        # status()/stop()/logs() while a backend is coming up.
        self.start_task: asyncio.Task[None] | None = None
        self.stop_requested = asyncio.Event()


class CanvasExtensionBackendManager:
    """Owns one optional backend process per installed Canvas App."""

    def __init__(
        self,
        installed_dir: Path | None = None,
        state_dir: Path | None = None,
        *,
        allow_insecure_artifact_urls: bool = False,
        max_artifact_bytes: int = _MAX_ARTIFACT_BYTES,
        secrets_store: Callable[[], SecretsStore] | None = None,
    ) -> None:
        """``secrets_store`` returns the store a backend's ``secret_refs`` are
        read from. It is called at each start, so a manager that outlives a
        server (re)initialisation reads the store of the current one."""
        self.installed_dir = installed_dir or get_installed_canvas_extensions_dir()
        root = (
            state_dir or get_user_persistence_dir() / "canvas-extensions" / "backends"
        )
        self.secrets_store = secrets_store
        self.state_dir = root
        self.artifacts_dir = root / "artifacts"
        self.downloads_dir = root / "downloads"
        self.data_dir = root / "data"
        self.approvals_dir = root / "approvals"
        self.run_dir = root / "run"
        self.allow_insecure_artifact_urls = allow_insecure_artifact_urls
        self.max_artifact_bytes = max_artifact_bytes
        self._runtimes: dict[str, _Runtime] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, name: str) -> asyncio.Lock:
        return self._locks.setdefault(name, asyncio.Lock())

    def _runtime(self, name: str) -> _Runtime:
        return self._runtimes.setdefault(name, _Runtime())

    def _manifest(self, name: str) -> CanvasExtensionManifest | None:
        return get_installed_canvas_extension_manifest(name, self.installed_dir)

    def revision(self, name: str) -> str | None:
        info = get_installed_canvas_extension(name, self.installed_dir)
        manifest = self._manifest(name)
        if info is None or manifest is None:
            return None
        payload = (
            str(info.resolved_ref or "") + manifest.model_dump_json(exclude_none=True)
        ).encode()
        return f"sha256:{hashlib.sha256(payload).hexdigest()}"

    @staticmethod
    def current_platform() -> BackendPlatform | None:
        system = platform.system()
        machine = platform.machine().lower()
        if system == "Windows" and machine in {"x86_64", "amd64"}:
            return "windows-amd64"
        if system == "Darwin":
            if machine in {"x86_64", "amd64"}:
                return "darwin-amd64"
            if machine in {"aarch64", "arm64"}:
                return "darwin-arm64"
        if system != "Linux":
            return None
        if machine in {"x86_64", "amd64"}:
            return "linux-amd64"
        if machine in {"aarch64", "arm64"}:
            return "linux-arm64"
        return None

    def _backend_parts(
        self, name: str
    ) -> (
        tuple[
            CanvasExtensionBackend,
            CanvasExtensionBackendArtifact,
            BackendPlatform,
        ]
        | None
    ):
        manifest = self._manifest(name)
        current_platform = self.current_platform()
        if manifest is None or manifest.backend is None or current_platform is None:
            return None
        artifacts: dict[str, CanvasExtensionBackendArtifact] = {
            **manifest.backend.additional_artifacts,
            **manifest.backend.artifacts,
        }
        artifact = artifacts.get(current_platform)
        if artifact is None:
            return None
        return manifest.backend, artifact, current_platform

    def _approval_path(self, name: str) -> Path:
        return self.approvals_dir / f"{name}.json"

    def _read_prepared(self, name: str) -> _PreparedState | None:
        try:
            return _PreparedState.model_validate_json(
                self._approval_path(name).read_text()
            )
        except (OSError, ValueError):
            return None

    def _write_prepared(self, name: str, state: _PreparedState) -> None:
        self.approvals_dir.mkdir(parents=True, exist_ok=True)
        destination = self._approval_path(name)
        temporary = destination.with_suffix(".tmp")
        temporary.write_text(state.model_dump_json())
        os.replace(temporary, destination)

    def _grant_path(self, name: str) -> Path:
        return self.state_dir / "secret-grants" / f"{name}.json"

    def _read_grant(self, name: str) -> BackendSecretGrantRequest | None:
        try:
            return BackendSecretGrantRequest.model_validate_json(
                self._grant_path(name).read_text()
            )
        except (OSError, ValueError):
            return None

    def _grant_valid(self, name: str) -> bool:
        manifest = self._manifest(name)
        grant = self._read_grant(name)
        return bool(
            manifest
            and manifest.backend
            and grant
            and grant.revision == self.revision(name)
            and sorted(grant.secret_refs) == sorted(manifest.backend.secret_refs)
        )

    async def grant_secrets(
        self, name: str, grant: BackendSecretGrantRequest
    ) -> BackendStatus:
        async with self._lock(name):
            manifest = await asyncio.to_thread(self._manifest, name)
            if (
                not manifest
                or not manifest.backend
                or grant.revision != await asyncio.to_thread(self.revision, name)
                or len(grant.secret_refs) != len(set(grant.secret_refs))
                or sorted(grant.secret_refs) != sorted(manifest.backend.secret_refs)
            ):
                raise ValueError(
                    "Grant must match installed revision and declared names"
                )
            destination = self._grant_path(name)
            destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            temporary = destination.with_suffix(".tmp")
            temporary.write_text(grant.model_dump_json())
            temporary.chmod(0o600)
            os.replace(temporary, destination)
            return await self._status_unlocked(name)

    async def revoke_secrets(self, name: str) -> BackendStatus:
        async with self._lock(name):
            self._grant_path(name).unlink(missing_ok=True)
            runtime = self._runtimes.get(name)
            if runtime:
                runtime.stop_requested.set()
                if runtime.start_task:
                    runtime.start_task.cancel()
                    runtime.start_task = None
                await self._terminate_runtime(runtime)
                runtime.state = "stopped"
                runtime.detail = None
            return await self._status_unlocked(name)

    def invalidate_approval(self, name: str) -> None:
        self._approval_path(name).unlink(missing_ok=True)
        self._grant_path(name).unlink(missing_ok=True)

    @staticmethod
    def _resolve_contained(root: Path, relative: str) -> Path:
        resolved_root = root.resolve()
        candidate = (resolved_root / relative).resolve()
        if not candidate.is_relative_to(resolved_root) or not candidate.is_file():
            raise ValueError("backend artifact is not a contained regular file")
        return candidate

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _validate_download_url(url: str, allow_http: bool) -> None:
        parsed = urlsplit(url)
        schemes = {"https", "http"} if allow_http else {"https"}
        if (
            parsed.scheme not in schemes
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
        ):
            raise ValueError("backend artifact URL is not allowed")

    def _download_archive(self, url: str, expected_sha256: str) -> Path:
        self.downloads_dir.mkdir(parents=True, exist_ok=True)
        destination = self.downloads_dir / f"{expected_sha256}.tar.gz"
        if destination.is_file() and self._sha256(destination) == expected_sha256:
            return destination
        destination.unlink(missing_ok=True)
        temporary = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
        opener = urllib.request.build_opener(_NoRedirect)
        current_url = url
        try:
            for redirect_count in range(_MAX_ARTIFACT_REDIRECTS + 1):
                self._validate_download_url(
                    current_url, self.allow_insecure_artifact_urls
                )
                request = urllib.request.Request(
                    current_url,
                    headers={
                        "Accept": "application/octet-stream",
                        "Accept-Encoding": "identity",
                        "User-Agent": "OpenHands-Agent-Server",
                    },
                )
                try:
                    response = opener.open(
                        request, timeout=_ARTIFACT_DOWNLOAD_TIMEOUT_SECONDS
                    )
                except urllib.error.HTTPError as exc:
                    if exc.code not in {301, 302, 303, 307, 308}:
                        raise ValueError(
                            f"backend artifact download failed with HTTP {exc.code}"
                        ) from exc
                    location = exc.headers.get("Location")
                    if not location or redirect_count == _MAX_ARTIFACT_REDIRECTS:
                        raise ValueError(
                            "backend artifact redirect limit exceeded"
                        ) from exc
                    current_url = urljoin(current_url, location)
                    continue
                with response:
                    length = response.headers.get("Content-Length")
                    if length is not None and int(length) > self.max_artifact_bytes:
                        raise ValueError("backend artifact exceeds maximum size")
                    digest = hashlib.sha256()
                    received = 0
                    with temporary.open("wb") as stream:
                        while chunk := response.read(1024 * 1024):
                            received += len(chunk)
                            if received > self.max_artifact_bytes:
                                raise ValueError(
                                    "backend artifact exceeds maximum size"
                                )
                            digest.update(chunk)
                            stream.write(chunk)
                    if digest.hexdigest() != expected_sha256:
                        raise ValueError(
                            "backend artifact checksum does not match manifest"
                        )
                    os.replace(temporary, destination)
                    return destination
            raise ValueError("backend artifact redirect limit exceeded")
        except (OSError, urllib.error.URLError) as exc:
            raise ValueError("backend artifact download failed") from exc
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _extract_archive(
        archive: Path, destination: Path, strip_components: int = 0
    ) -> None:
        root = destination.resolve()
        seen: set[PurePosixPath] = set()
        extracted = 0
        links: list[tuple[Path, Path]] = []
        with tarfile.open(archive, mode="r:gz") as tar:
            for member in tar:
                original = PurePosixPath(member.name)
                if (
                    original.is_absolute()
                    or ".." in original.parts
                    or (
                        os.name == "nt"
                        and (
                            any(c in member.name for c in '\\:<>"|?*')
                            or any(ord(c) < 32 for c in member.name)
                            or any(
                                part.endswith((".", " "))
                                or PureWindowsPath(part).is_reserved()
                                for part in original.parts
                            )
                        )
                    )
                ):
                    raise ValueError(
                        "backend artifact contains an unsafe archive entry"
                    )
                parts = original.parts[strip_components:]
                if not parts:
                    continue
                relative = PurePosixPath(*parts)
                identity = (
                    PurePosixPath(str(relative).casefold())
                    if os.name == "nt"
                    else relative
                )
                if identity in seen or not (
                    member.isfile() or member.isdir() or member.issym()
                ):
                    raise ValueError(
                        "backend artifact contains an unsafe archive entry"
                    )
                seen.add(identity)
                target = (root / Path(*relative.parts)).resolve()
                if not target.is_relative_to(root):
                    raise ValueError(
                        "backend artifact contains an unsafe archive entry"
                    )
                if member.issym():
                    source_path = (target.parent / member.linkname).resolve()
                    if (
                        Path(member.linkname).is_absolute()
                        or not source_path.is_relative_to(root)
                        or (
                            os.name == "nt" and any(c in member.linkname for c in "\\:")
                        )
                    ):
                        raise ValueError(
                            "backend artifact contains an unsafe archive entry"
                        )
                    links.append((target, source_path))
                elif member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    source = tar.extractfile(member)
                    if source is None:
                        raise ValueError(
                            "backend artifact contains an unsafe archive entry"
                        )
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with source, target.open("wb") as output:
                        shutil.copyfileobj(source, output)
                    target.chmod(member.mode & 0o555)
                extracted += 1
        # Materialize only in-archive regular-file links. Never create symlinks
        # that could redirect subsequent writes outside the extraction root.
        while links:
            remaining = []
            for target, source_path in links:
                if source_path.is_file():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source_path, target)
                    target.chmod(source_path.stat().st_mode & 0o555)
                else:
                    remaining.append((target, source_path))
            if len(remaining) == len(links):
                raise ValueError("backend artifact contains an unsafe archive entry")
            links = remaining
        if not extracted:
            raise ValueError("backend artifact contains no files after stripping")
        for path in sorted(destination.rglob("*"), reverse=True):
            if path.is_dir():
                path.chmod(0o555)
        # macOS requires write permission on a directory when renaming it.
        destination.chmod(0o755)

    async def prepare(self, name: str, revision: str) -> BackendStatus:
        async with self._lock(name):
            status = await self._status_unlocked(name)
            if status.state in {"missing", "unsupported"}:
                return status
            current_revision = await asyncio.to_thread(self.revision, name)
            if revision != current_revision:
                raise ValueError("approval revision does not match installed revision")
            prepared = await asyncio.to_thread(self._read_prepared, name)
            if (
                prepared is not None
                and prepared.revision == revision
                and await asyncio.to_thread(Path(prepared.artifact_dir).is_dir)
            ):
                return await self._status_unlocked(name)

            parts = await asyncio.to_thread(self._backend_parts, name)
            assert parts is not None
            _, artifact, current_platform = parts
            package_root = self.installed_dir / name
            if artifact.path:
                archive = self._resolve_contained(package_root, artifact.path)
                actual_sha256 = await asyncio.to_thread(self._sha256, archive)
                if actual_sha256 != artifact.sha256:
                    raise ValueError(
                        "backend artifact checksum does not match manifest"
                    )
            else:
                assert artifact.url is not None
                archive = await asyncio.to_thread(
                    self._download_archive, artifact.url, artifact.sha256
                )
                actual_sha256 = artifact.sha256

            artifact_dir = self.artifacts_dir / name / actual_sha256
            if not artifact_dir.exists():
                artifact_dir.parent.mkdir(parents=True, exist_ok=True)
                temporary = Path(
                    tempfile.mkdtemp(
                        prefix=f".{actual_sha256}.", dir=artifact_dir.parent
                    )
                )
                try:
                    try:
                        await asyncio.to_thread(
                            self._extract_archive,
                            archive,
                            temporary,
                            artifact.strip_components,
                        )
                    except (
                        tarfile.TarError,
                        gzip.BadGzipFile,
                        EOFError,
                        zlib.error,
                    ) as exc:
                        raise ValueError(
                            "backend artifact is not a valid gzip tar archive"
                        ) from exc
                    try:
                        os.replace(temporary, artifact_dir)
                        artifact_dir.chmod(0o555)
                    except OSError:
                        if not artifact_dir.is_dir():
                            raise
                finally:
                    shutil.rmtree(temporary, ignore_errors=True)
            self._write_prepared(
                name,
                _PreparedState(
                    revision=revision,
                    platform=current_platform,
                    artifact_sha256=actual_sha256,
                    artifact_dir=str(artifact_dir),
                ),
            )
            return await self._status_unlocked(name)

    def _read_status_metadata(
        self, name: str
    ) -> tuple[
        str | None, CanvasExtensionManifest | None, _PreparedState | None, bool, bool
    ]:
        # Batch disk reads in one worker. Runtime and process state stay on the loop.
        revision = self.revision(name)
        manifest = self._manifest(name)
        prepared = self._read_prepared(name)
        supported = bool(manifest and manifest.backend and self._backend_parts(name))
        return revision, manifest, prepared, supported, self._grant_valid(name)

    async def _status_unlocked(self, name: str) -> BackendStatus:
        revision, manifest, prepared, supported, granted = await asyncio.to_thread(
            self._read_status_metadata, name
        )
        runtime = self._runtimes.get(name)
        prepared_revision = prepared.revision if prepared else None
        if manifest is None:
            state: BackendState = "missing"
            detail = "Canvas App is not installed or its manifest is invalid"
        elif manifest.backend is None:
            state = "unsupported"
            detail = "Canvas App does not declare a backend"
        elif not supported:
            state = "unsupported"
            detail = "Canvas App backend does not support this platform"
        elif runtime is not None and runtime.state in {
            "starting",
            "ready",
            "unhealthy",
        }:
            state = runtime.state
            detail = runtime.detail
        else:
            state = "stopped"
            detail = None
        return BackendStatus(
            name=name,
            state=state,
            revision=revision,
            prepared_revision=prepared_revision,
            secret_refs=manifest.backend.secret_refs
            if manifest and manifest.backend
            else [],
            secret_grant_revision=revision if granted else None,
            pid=(
                runtime.process.pid
                if runtime and runtime.process and runtime.process.returncode is None
                else None
            ),
            port=(
                runtime.port
                if runtime and runtime.process and runtime.process.returncode is None
                else None
            ),
            detail=detail,
        )

    async def status(self, name: str) -> BackendStatus:
        async with self._lock(name):
            return await self._refresh_unlocked(name)

    async def _refresh_unlocked(self, name: str) -> BackendStatus:
        runtime = self._runtimes.get(name)
        if (
            runtime
            and runtime.process
            and runtime.revision != await asyncio.to_thread(self.revision, name)
        ):
            runtime.stop_requested.set()
            if runtime.start_task:
                runtime.start_task.cancel()
                runtime.start_task = None
            await self._terminate_runtime(runtime)
            runtime.state = "stopped"
        if runtime and runtime.process and runtime.process.returncode is not None:
            returncode = runtime.process.returncode
            runtime.port = None
            runtime.state = "unhealthy"
            runtime.detail = f"Backend exited with code {returncode}"
            await self._terminate_runtime(runtime)
        elif (
            runtime
            and runtime.port is not None
            and (
                runtime.state == "ready"
                # A live process that only missed a probe is probed again, so
                # one slow answer does not latch it `unhealthy`.
                or (
                    runtime.state == "unhealthy"
                    and runtime.detail == _PROBE_FAILED_DETAIL
                )
            )
        ):
            manifest = await asyncio.to_thread(self._manifest, name)
            if manifest is None or manifest.backend is None:
                # The on-disk manifest no longer validates (or stopped
                # declaring a backend); report that instead of tracing back
                # an AssertionError once `_probe` dereferences it.
                return await self._status_unlocked(name)
            probe_url = f"http://127.0.0.1:{runtime.port}{manifest.backend.health.path}"
            if await asyncio.to_thread(self._probe, probe_url):
                runtime.state = "ready"
                runtime.detail = None
            else:
                runtime.state = "unhealthy"
                runtime.detail = _PROBE_FAILED_DETAIL
        return await self._status_unlocked(name)

    @staticmethod
    def _allocate_port() -> int:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    def _environment(
        self, backend: CanvasExtensionBackend, data_dir: Path
    ) -> dict[str, str]:
        disallowed = set(backend.inherit_environment) - _SAFE_INHERITED_ENV
        if disallowed:
            names = ", ".join(sorted(disallowed))
            raise ValueError(
                f"backend requests disallowed environment variables: {names}"
            )
        home = data_dir / "home"
        home.mkdir(parents=True, exist_ok=True)
        environment = {
            name: os.environ[name]
            for name in backend.inherit_environment
            if name in os.environ
        }
        environment["HOME"] = str(home)
        if os.name == "nt":
            for name in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT"):
                if name in os.environ:
                    environment[name] = os.environ[name]
            temporary = home / "tmp"
            temporary.mkdir(exist_ok=True)
            environment.update(
                USERPROFILE=str(home), TEMP=str(temporary), TMP=str(temporary)
            )
        return environment

    @staticmethod
    def _expand_argv(
        backend: CanvasExtensionBackend,
        port: int,
        data_dir: Path,
        artifact_dir: Path,
    ) -> list[str]:
        replacements = {
            "{port}": str(port),
            "{data_dir}": str(data_dir),
            "{artifact_dir}": str(artifact_dir),
        }
        argv: list[str] = []
        for argument in backend.argv:
            for placeholder, value in replacements.items():
                argument = argument.replace(placeholder, value)
            argv.append(argument)

        artifact_root = artifact_dir.resolve()
        executable = Path(argv[0]).resolve()
        if (
            not executable.is_relative_to(artifact_root)
            or not executable.is_file()
            or not os.access(executable, os.X_OK)
        ):
            raise ValueError(
                "backend executable must be an executable regular file inside "
                "the prepared artifact"
            )
        if os.name == "nt" and executable.suffix.lower() != ".exe":
            raise ValueError("Windows backends require a native .exe entrypoint")
        argv[0] = str(executable)
        return argv

    async def _drain(
        self, runtime: _Runtime, stream: asyncio.StreamReader | None, label: bytes
    ) -> None:
        if stream is None:
            return
        values = sorted(
            (value.decode("utf-8") for value in runtime.secret_values),
            key=len,
            reverse=True,
        )
        pattern = (
            re.compile("|".join(re.escape(value) for value in values))
            if values
            else None
        )
        masker = StreamOutputMask(pattern, max(map(len, values), default=0))
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        while True:
            chunk = await stream.read(8192)
            text = decoder.decode(chunk, final=not chunk)
            output = masker.feed(text)
            if not chunk:
                output += masker.flush()
            if output:
                entry = label + output.encode("utf-8")
                runtime.logs.append(entry)
                runtime.log_bytes += len(entry)
                while runtime.log_bytes > _MAX_LOG_BYTES and runtime.logs:
                    runtime.log_bytes -= len(runtime.logs.popleft())
                    runtime.logs_truncated = True
            if not chunk:
                return

    @staticmethod
    def _probe(url: str) -> bool:
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                return 200 <= response.status < 400
        except (OSError, urllib.error.URLError):
            return False

    async def _await_healthy(
        self,
        runtime: _Runtime,
        backend: CanvasExtensionBackend,
        port: int,
    ) -> None:
        """Poll the backend's health endpoint until it is ready.

        Runs as ``runtime.start_task`` rather than inline so the name lock is
        free: ``status()`` can report ``starting`` and ``stop()`` can abandon a
        backend that never comes up.
        """
        try:
            deadline = time.monotonic() + backend.health.timeout_seconds
            probe_url = f"http://127.0.0.1:{port}{backend.health.path}"
            while time.monotonic() < deadline:
                if runtime.stop_requested.is_set():
                    return
                process = runtime.process
                if process is None or process.returncode is not None:
                    code = process.returncode if process is not None else None
                    raise RuntimeError(f"backend exited with code {code}")
                if await asyncio.to_thread(self._probe, probe_url):
                    runtime.state = "ready"
                    runtime.detail = None
                    return
                await asyncio.sleep(backend.health.interval_seconds)
            raise TimeoutError("backend health check timed out")
        except asyncio.CancelledError:
            runtime.state = "stopped"
            runtime.detail = None
            raise
        except Exception as exc:
            if runtime.stop_requested.is_set():
                # `stop()` owns the final state; don't clobber it with an
                # error raised purely because we tore the process down.
                runtime.state = "stopped"
                runtime.detail = None
            else:
                runtime.state = "unhealthy"
                runtime.detail = str(exc)

    async def start(self, name: str, revision: str) -> BackendStatus:
        async with self._lock(name):
            current = await self._refresh_unlocked(name)
            if current.state in {"missing", "unsupported"}:
                return current
            if revision != await asyncio.to_thread(self.revision, name):
                raise ValueError("approval revision does not match installed revision")
            manifest = await asyncio.to_thread(self._manifest, name)
            if (
                manifest
                and manifest.backend
                and manifest.backend.secret_refs
                and not await asyncio.to_thread(self._grant_valid, name)
            ):
                raise ValueError(
                    "Backend secrets require an exact revision-bound grant"
                )
            runtime = self._runtime(name)
            task = runtime.start_task
            if runtime.process and runtime.process.returncode is None:
                if runtime.revision != revision:
                    raise RuntimeError(
                        "a different backend revision is already running"
                    )
                if task is None:
                    return await self._refresh_unlocked(name)
            else:
                if revision != await asyncio.to_thread(self.revision, name):
                    raise ValueError(
                        "approval revision does not match installed revision"
                    )
                prepared = await asyncio.to_thread(self._read_prepared, name)
                if prepared is None or prepared.revision != revision:
                    raise RuntimeError("backend revision must be prepared before start")
                artifact_dir = Path(prepared.artifact_dir)
                if not await asyncio.to_thread(artifact_dir.is_dir):
                    raise RuntimeError("prepared backend artifact is missing")

                parts = await asyncio.to_thread(self._backend_parts, name)
                assert parts is not None
                backend, artifact, current_platform = parts
                expected_artifact_dir = await asyncio.to_thread(
                    (self.artifacts_dir / name / prepared.artifact_sha256).resolve
                )
                if (
                    prepared.platform != current_platform
                    or prepared.artifact_sha256 != artifact.sha256
                    or await asyncio.to_thread(artifact_dir.resolve)
                    != expected_artifact_dir
                ):
                    raise RuntimeError(
                        "prepared backend metadata does not match manifest"
                    )
                if runtime.process is not None:
                    await self._terminate_runtime(runtime)
                secret_environment: dict[str, str] = {}
                if backend.secret_refs:
                    if self.secrets_store is None:
                        raise ValueError("Backend secret store is not available")
                    store = self.secrets_store()
                    for secret_name in backend.secret_refs:
                        try:
                            value = await asyncio.to_thread(
                                store.get_secret, secret_name
                            )
                        except Exception:
                            raise ValueError(
                                "Backend secret store could not be read"
                            ) from None
                        if not value or "\x00" in value:
                            raise ValueError(
                                f"Backend secret is missing or invalid: {secret_name}"
                            )
                        secret_environment[secret_name] = value
                runtime.secret_values = tuple(
                    sorted(
                        {value.encode() for value in secret_environment.values()},
                        key=len,
                        reverse=True,
                    )
                )
                package_root = (self.installed_dir / name).resolve()
                data_dir = self.data_dir / name
                data_dir.mkdir(parents=True, exist_ok=True)
                port = self._allocate_port()
                runtime.state = "starting"
                runtime.detail = None
                runtime.port = port
                runtime.revision = revision
                runtime.logs.clear()
                runtime.log_bytes = 0
                runtime.logs_truncated = False
                runtime.stop_requested = asyncio.Event()
                try:
                    argv = self._expand_argv(backend, port, data_dir, artifact_dir)
                    if os.name == "nt":
                        runtime.windows_job = create_windows_job()
                        argv = launcher_argv(argv)
                    runtime.process = await asyncio.create_subprocess_exec(
                        *argv,
                        cwd=package_root,
                        env={
                            **self._environment(backend, data_dir),
                            **secret_environment,
                        },
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        stdin=asyncio.subprocess.PIPE if os.name == "nt" else None,
                        start_new_session=os.name != "nt",
                    )
                    if runtime.windows_job is not None:
                        runtime.windows_job.assign(runtime.process.pid)
                        assert runtime.process.stdout is not None
                        greeting = await asyncio.wait_for(
                            runtime.process.stdout.readline(), timeout=30
                        )
                        match = re.fullmatch(
                            rb"OPENHANDS_BACKEND_LAUNCHER:(\d+)\r?\n", greeting
                        )
                        if match is None:
                            raise RuntimeError("Backend launcher handshake failed")
                        launcher_pid = int(match[1])
                        # A one-file binary has a bootloader parent. Its Python
                        # child may predate assignment of that parent to the job.
                        if launcher_pid != runtime.process.pid:
                            parents = psutil.Process(launcher_pid).parents()
                            if not any(
                                parent.pid == runtime.process.pid for parent in parents
                            ):
                                raise RuntimeError(
                                    "Backend launcher is not an owned child"
                                )
                            runtime.windows_job.assign(launcher_pid)
                    self._write_run_record(name, runtime.process.pid)
                    if runtime.windows_job is not None:
                        assert runtime.process.stdin is not None
                        runtime.process.stdin.write(b"G")
                        await runtime.process.stdin.drain()
                        runtime.process.stdin.close()
                except asyncio.CancelledError:
                    await self._terminate_runtime(runtime)
                    runtime.state = "stopped"
                    raise
                except Exception as exc:
                    runtime.state = "unhealthy"
                    runtime.detail = str(exc)
                    for value in secret_environment.values():
                        runtime.detail = runtime.detail.replace(
                            value, REDACTED_SECRET_VALUE
                        )
                    await self._terminate_runtime(runtime)
                    return await self._status_unlocked(name)
                runtime.drain_tasks = [
                    asyncio.create_task(
                        self._drain(runtime, runtime.process.stdout, b"[stdout] ")
                    ),
                    asyncio.create_task(
                        self._drain(runtime, runtime.process.stderr, b"[stderr] ")
                    ),
                ]
                if runtime.windows_job is not None:
                    runtime.exit_task = asyncio.create_task(
                        self._watch_windows_exit(name, runtime, runtime.process)
                    )
                task = asyncio.create_task(self._await_healthy(runtime, backend, port))
                runtime.start_task = task
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        async with self._lock(name):
            # Clear the handle and reclaim a failed start's process group here,
            # where the runtime is known to still be ours.
            if runtime.start_task is task:
                runtime.start_task = None
            if runtime.state == "unhealthy":
                await self._terminate_runtime(runtime)
            return await self._status_unlocked(name)

    async def _watch_windows_exit(
        self, name: str, runtime: _Runtime, process: asyncio.subprocess.Process
    ) -> None:
        # Process.wait() also waits for pipe EOF, which surviving children can
        # hold open. Observe the leader's exit independently of its pipes.
        while process.returncode is None:  # noqa: ASYNC110 - poll child exit status
            await asyncio.sleep(0.05)
        async with self._lock(name):
            if runtime.process is not process:
                return
            if runtime.start_task is not None:
                runtime.start_task.cancel()
                await asyncio.gather(runtime.start_task, return_exceptions=True)
                runtime.start_task = None
            await self._refresh_unlocked(name)

    async def _finish_runtime(self, runtime: _Runtime) -> None:
        if runtime.process is not None:
            await runtime.process.wait()
        if runtime.drain_tasks:
            await asyncio.gather(*runtime.drain_tasks, return_exceptions=True)
        runtime.drain_tasks = []

    @classmethod
    def _signal_group(cls, pgid: int, sig: int) -> None:
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            pass
        except PermissionError:
            if cls._group_alive(pgid):
                raise

    @staticmethod
    def _group_alive(pgid: int) -> bool:
        try:
            os.killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            if platform.system() != "Darwin":
                raise
            # XNU excludes zombies from killpg's eligible targets and returns
            # EPERM when none remain. Confirm that there are no live members;
            # preserve a genuine permission failure instead of hiding it.
            for pid in psutil.pids():
                try:
                    if os.getpgid(pid) == pgid:
                        if psutil.Process(pid).status() != psutil.STATUS_ZOMBIE:
                            raise PermissionError(f"Cannot signal process group {pgid}")
                except (ProcessLookupError, psutil.NoSuchProcess):
                    continue
            return False

    def _runtime_group_alive(self, runtime: _Runtime) -> bool:
        process = runtime.process
        if runtime.windows_job is not None:
            return runtime.windows_job.active_processes() > 0
        return process is not None and (
            process.returncode is None
            or (os.name != "nt" and self._group_alive(process.pid))
        )

    async def _wait_for_group_exit(self, pgid: int) -> bool:
        """Whether the group exits within ``_STOP_TIMEOUT_SECONDS``.

        Nothing signals a process group's exit, so this polls.
        """
        deadline = time.monotonic() + _STOP_TIMEOUT_SECONDS
        while True:
            if not self._group_alive(pgid):
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.05)

    async def _terminate_runtime(self, runtime: _Runtime) -> None:
        watcher = runtime.exit_task
        runtime.exit_task = None
        if watcher is not None and watcher is not asyncio.current_task():
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        process = runtime.process
        if process is not None and process.stdin is not None:
            process.stdin.close()
        if runtime.windows_job is not None:
            runtime.windows_job.terminate()
            runtime.windows_job.close()
            runtime.windows_job = None
        if process is None:
            return
        pgid = process.pid
        if os.name == "nt":
            # Also covers assignment failure: the launcher is still waiting,
            # outside the job, and has not executed any backend code.
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await self._finish_runtime(runtime)
            self._run_record_path(pgid).unlink(missing_ok=True)
            runtime.process = None
            runtime.port = None
            runtime.secret_values = ()
            return
        # Signal the whole group and wait for the *group* to drain, not just the
        # leader: a backend may fork descendants, and one that outlives (or is
        # forked just after) the leader keeps the group alive. Escalating only
        # on the leader's exit code would leak those descendants.
        if process.returncode is None:
            self._signal_group(pgid, signal.SIGTERM)
            if not await self._wait_for_group_exit(pgid):
                self._signal_group(pgid, signal.SIGKILL)
                await self._wait_for_group_exit(pgid)
        elif self._group_alive(pgid):
            # With no leader left to shut down cleanly, its descendants are
            # orphaned; do not let one hold status or restart for the grace period.
            self._signal_group(pgid, signal.SIGKILL)
            await self._wait_for_group_exit(pgid)
        if process.returncode is None:
            await process.wait()
        await self._finish_runtime(runtime)
        self._run_record_path(pgid).unlink(missing_ok=True)
        runtime.process = None
        runtime.port = None
        runtime.secret_values = ()

    def _run_record_path(self, pgid: int) -> Path:
        return self.run_dir / f"{pgid}.json"

    def _write_run_record(self, name: str, pgid: int) -> None:
        start_time = _process_start_time(pgid)
        server_start_time = _process_start_time(os.getpid())
        if start_time is None or server_start_time is None:
            return
        self.run_dir.mkdir(parents=True, exist_ok=True)
        record = _RunRecord(
            name=name,
            pgid=pgid,
            start_time=start_time,
            server_pid=os.getpid(),
            server_start_time=server_start_time,
        )
        destination = self._run_record_path(pgid)
        temporary = destination.with_suffix(".tmp")
        temporary.write_text(record.model_dump_json())
        os.replace(temporary, destination)

    def _is_recorded_backend(self, record: _RunRecord) -> bool:
        if _process_start_time(record.pgid) != record.start_time:
            return False
        try:
            arguments = psutil.Process(record.pgid).cmdline()
        except psutil.Error:
            return False
        prefix = f"{(self.artifacts_dir / record.name).resolve()}/"
        return any(argument.startswith(prefix) for argument in arguments)

    async def reap_orphans(self) -> None:
        """Stop backends left running by a server that died without teardown.

        Call before serving requests: the in-memory runtimes are the only view
        `status`, `start` and `delete_data` have of a running backend.
        """
        for path in sorted(self.run_dir.glob("*.json")):
            try:
                record = _RunRecord.model_validate_json(path.read_text())
            except (OSError, ValueError):
                path.unlink(missing_ok=True)
                continue
            if _process_start_time(record.server_pid) == record.server_start_time:
                continue  # Its server is still running and owns it.
            # Windows closes the non-inheritable Job handle on server death.
            # Persisted PIDs are never a substitute for that kernel ownership.
            if os.name == "nt":
                path.unlink(missing_ok=True)
                continue
            if self._is_recorded_backend(record):
                self._signal_group(record.pgid, signal.SIGTERM)
                if not await self._wait_for_group_exit(record.pgid):
                    self._signal_group(record.pgid, signal.SIGKILL)
                    await self._wait_for_group_exit(record.pgid)
            path.unlink(missing_ok=True)

    def has_running_backends(self) -> bool:
        return any(
            runtime.start_task is not None or self._runtime_group_alive(runtime)
            for runtime in self._runtimes.values()
        )

    async def wait_until_ready(self, name: str) -> BackendStatus:
        runtime = self._runtimes.get(name)
        if runtime and runtime.start_task:
            await runtime.start_task
        return await self.status(name)

    async def stop(self, name: str) -> BackendStatus:
        task: asyncio.Task[None] | None = None
        async with self._lock(name):
            runtime = self._runtimes.get(name)
            if runtime is not None:
                # Ask an in-flight health wait to give up before cancelling it,
                # so a backend stuck in `starting` is stoppable instead of
                # holding the lock (and the REST handler) for the full timeout.
                runtime.stop_requested.set()
                task = runtime.start_task
                runtime.start_task = None
                if task is not None:
                    task.cancel()
                await self._terminate_runtime(runtime)
                runtime.state = "stopped"
                runtime.detail = None
            status = await self._status_unlocked(name)
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        return status

    async def logs(self, name: str, limit_bytes: int) -> BackendLogs:
        async with self._lock(name):
            runtime = self._runtimes.get(name)
            if runtime is None:
                return BackendLogs(name=name, logs="", truncated=False)
            content = b"".join(runtime.logs)
            truncated = runtime.logs_truncated or len(content) > limit_bytes
            return BackendLogs(
                name=name,
                logs=content[-limit_bytes:].decode(errors="replace"),
                truncated=truncated,
            )

    async def delete_data(self, name: str) -> BackendStatus:
        async with self._lock(name):
            runtime = self._runtimes.get(name)
            if runtime and (
                runtime.start_task is not None or self._runtime_group_alive(runtime)
            ):
                raise RuntimeError("stop the backend before deleting its data")
            shutil.rmtree(self.data_dir / name, ignore_errors=True)
            return await self._status_unlocked(name)

    def ready_endpoint(self, name: str) -> tuple[str, int] | None:
        """Internal registry boundary for the future authenticated router."""
        runtime = self._runtimes.get(name)
        if (
            runtime is None
            or runtime.state != "ready"
            or runtime.port is None
            or runtime.revision != self.revision(name)
        ):
            return None
        # `state` is only reconciled by status()/start()/stop(); a backend that
        # crashed since then must not be dialed (the next status poll reports
        # it `unhealthy` and reaps its process group).
        if runtime.process is None or runtime.process.returncode is not None:
            return None
        return "127.0.0.1", runtime.port

    async def shutdown(self) -> None:
        await asyncio.gather(
            *(self.stop(name) for name in list(self._runtimes)),
            return_exceptions=True,
        )
