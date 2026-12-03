import asyncio
import json
import os
import re
import tempfile
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cache, wraps
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from shutil import copyfileobj
from threading import Lock, RLock
from typing import Any
from uuid import uuid4
from zipfile import ZipFile

from pydantic import BaseModel

from openhands.sdk.logger import get_logger
from openhands.sdk.observability.trajectory_journal import (
    Journal,
    Origin,
    boundary_evidence,
    checkpoint_extends,
    encode,
    restore_checkpoint,
)


logger = get_logger(__name__)
_MAX_STREAM_BYTES = 256 * 1024
_REQUEST_FIELDS = frozenset(
    {
        "model",
        "instructions",
        "tools",
        "tool_choice",
        "max_tokens",
        "max_completion_tokens",
        "max_output_tokens",
        "temperature",
        "top_p",
        "stream",
        "stream_options",
        "parallel_tool_calls",
        "reasoning",
        "reasoning_effort",
        "response_format",
        "include",
        "store",
        "truncation",
        "previous_response_id",
        "text",
        "stop",
        "seed",
        "thinking",
        "top_k",
        "frequency_penalty",
        "presence_penalty",
        "n",
        "logprobs",
        "top_logprobs",
        "prompt_cache_retention",
        "prompt_cache_key",
        "allowed_openai_params",
        "safety_settings",
        "modalities",
        "audio",
        "service_tier",
    }
)
_TRANSPORT_FIELDS = {
    "messages",
    "input",
    "api_key",
    "api_base",
    "api_version",
    "base_url",
    "extra_headers",
    "headers",
    "timeout",
    "drop_params",
    "max_retries",
    "aws_access_key_id",
    "aws_secret_access_key",
    "aws_session_token",
    "aws_region_name",
    "custom_llm_provider",
    "client",
    "metadata",
    "vertex_credentials",
    "vertex_project",
    "vertex_location",
}
_EXTRA_BODY_FIELDS = {
    "return_token_ids",
    "chat_template_kwargs",
    "thinking",
    "reasoning",
}
_EXTRA_BODY_TRANSPORT_FIELDS = {"metadata"}
_INGRESS: ContextVar[str | None] = ContextVar("trajectory_ingress", default=None)
_INGRESS_HOLD: ContextVar[str | None] = ContextVar(
    "trajectory_ingress_held_event", default=None
)


@contextmanager
def use_ingress(
    reference: str | None, *, hold_event_id: str | None = None
) -> Iterator[None]:
    token = _INGRESS.set(reference)
    held_token = _INGRESS_HOLD.set(hold_event_id)
    try:
        yield
    finally:
        _INGRESS_HOLD.reset(held_token)
        _INGRESS.reset(token)


def current_ingress_reference() -> str | None:
    return _INGRESS.get()


def ingress_event_held(event_id: str) -> bool:
    return _INGRESS_HOLD.get() == event_id


def shadow_spool_for(conversation_id: str) -> str | None:
    cohort = os.environ.get("OPENHANDS_TRAJECTORY_SHADOW_IDS", "").split(",")
    if conversation_id in cohort:
        return os.environ.get("OPENHANDS_TRAJECTORY_SHADOW_SPOOL") or None
    return None


@cache
def _sdk_version() -> str | None:
    try:
        return version("openhands-sdk")
    except PackageNotFoundError:
        return None


class ShadowCheckpointError(RuntimeError):
    pass


class ShadowCapture:
    def __init__(
        self,
        journal: Journal | None,
        witness: Journal | None = None,
        origin: Origin = "unknown",
        checkpoint_path: Path | None = None,
        conversation_id: str | None = None,
    ) -> None:
        self.journal = journal
        self.witness = witness
        self.origin = origin
        self.shadow_failed = journal is None
        self._checkpoint_path = checkpoint_path
        self._checkpoint_manifest: bytes | None = None
        self._checkpoint_witness = witness
        self._witness_required = witness is not None
        stream = journal if journal is not None else witness
        self.conversation_id = stream.conversation_id if stream else conversation_id
        self.capture_id = stream.instance_id if stream else uuid4().hex
        self._write_lock = RLock()
        self._ownership = ExitStack()
        self._fenced = False
        self._closed = False
        self._incomplete = False
        self._final_checkpointed = False
        self.on_write: Callable[[], None] | None = None

    @property
    def enabled(self) -> bool:
        return not self._fenced and (not self.shadow_failed or self.witness is not None)

    @classmethod
    def from_environment(
        cls, conversation_id: str, persistence_dir: str | None = None
    ) -> "ShadowCapture | None":
        # TODO: Remove the pilot allowlist once permanent enrollment is in place.
        # https://github.com/OpenHands/software-agent-sdk/issues/7036
        root = shadow_spool_for(conversation_id)
        if root is None:
            return None
        origin = os.environ.get("OPENHANDS_TRAJECTORY_SHADOW_ORIGIN")
        witness_root = os.environ.get("OPENHANDS_TRAJECTORY_WITNESS_SPOOL")
        witness_required = bool(witness_root)
        if witness_root and Path(witness_root).resolve() == Path(root).resolve():
            logger.error("Trajectory witness and shadow require distinct spools")
            witness_root = None
        checkpoint = (
            Path(persistence_dir) / f".trajectory-{conversation_id}.zip"
            if persistence_dir
            else None
        )
        capture = cls(
            None,
            None,
            origin
            if origin in ("interactive", "automation", "evaluation")
            else "unknown",
            checkpoint,
            conversation_id,
        )
        capture._witness_required = witness_required
        try:
            with ExitStack() as ownership:
                shadow, witness, manifest = _open_spools(
                    root, witness_root, conversation_id, checkpoint, ownership
                )
                capture._ownership = ownership.pop_all()
        except Exception as exc:
            logger.error(
                "Could not open trajectory capture for %s (%s)",
                conversation_id,
                type(exc).__name__,
            )
            return capture
        capture.journal = shadow
        capture.witness = capture._checkpoint_witness = witness
        capture._checkpoint_manifest = manifest
        capture.capture_id = shadow.instance_id
        capture.shadow_failed = False
        return capture

    def checkpoint(
        self,
        write_guard: Callable[[], AbstractContextManager[None]] | None,
        *,
        fence: bool = False,
        require_durable: bool = False,
    ) -> None:
        with self._write_lock:
            if fence and self._final_checkpointed:
                return
            try:
                if self._closed or (self._fenced and not fence):
                    raise ShadowCheckpointError("Trajectory capture is closed")
                if fence:
                    self._fence()
                path, journal = self._checkpoint_path, self.journal
                if path is None or journal is None:
                    if require_durable:
                        raise ShadowCheckpointError(
                            "Trajectory checkpoint is unavailable"
                        )
                    return
                healthy = not self.shadow_failed and (
                    not self._witness_required or self.witness is not None
                )
                if require_durable and not healthy:
                    raise ShadowCheckpointError(
                        "Trajectory capture has a failed stream"
                    )
                final = fence and healthy and not self._incomplete
                self._checkpoint(path, journal, write_guard, final=final)
                self._final_checkpointed = fence
            except Exception as exc:
                logger.error(
                    "Trajectory checkpoint failed for %s (%s)",
                    self.conversation_id,
                    type(exc).__name__,
                )
                if require_durable:
                    if isinstance(exc, ShadowCheckpointError):
                        raise
                    raise ShadowCheckpointError(
                        "Could not persist trajectory checkpoint"
                    ) from exc

    def mark_incomplete(self, error: BaseException) -> None:
        with self._write_lock:
            self._incomplete = True
            self.append(
                "capture_gap",
                {
                    "gap_id": uuid4().hex,
                    "kind": "shutdown",
                    "error_type": type(error).__name__,
                },
            )

    def close(self) -> None:
        with self._write_lock:
            try:
                self._fence()
            finally:
                self._closed = True
                self._ownership.close()

    def _fence(self) -> None:
        self._fenced = True
        try:
            if self.journal is not None:
                self.journal.fence()
        finally:
            if self._checkpoint_witness is not None:
                self._checkpoint_witness.fence()

    def _checkpoint(
        self,
        path: Path,
        journal: Journal,
        write_guard: Callable[[], AbstractContextManager[None]] | None,
        *,
        final: bool,
    ) -> None:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=f"{path.name}.", suffix=".tmp", delete=False
        ) as file:
            temporary = Path(file.name)
            try:
                with (
                    ZipFile(file, "w") as archive,
                    tempfile.TemporaryDirectory(dir=journal.path.parent) as spool,
                ):
                    manifest = {
                        "capture_id": journal.instance_id,
                        "checkpoint_id": uuid4().hex,
                        "final": final,
                    }
                    for name, stream in (
                        ("shadow", journal),
                        ("witness", self._checkpoint_witness),
                    ):
                        if stream is not None:
                            backup = Path(spool) / name
                            manifest[name] = stream.backup(backup)
                            archive.write(backup, name)
                            backup.unlink()
                    if self._checkpoint_witness is not None:
                        manifest["witness_capture_id"] = (
                            self._checkpoint_witness.instance_id
                        )
                    encoded_manifest = encode(manifest)
                    archive.writestr("watermarks.json", encoded_manifest)
                file.flush()
                os.fsync(file.fileno())
                file.close()
                with write_guard() if write_guard else Journal.writer_lock(path):
                    if _read_manifest(path) != self._checkpoint_manifest:
                        raise ShadowCheckpointError(
                            "Trajectory checkpoint ownership changed"
                        )
                    os.replace(temporary, path)
                    self._checkpoint_manifest = encoded_manifest
                    if os.name == "posix":
                        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                        try:
                            os.fsync(fd)
                        finally:
                            os.close(fd)
            finally:
                temporary.unlink(missing_ok=True)

    def append_event(self, event: BaseModel, *, action_id: str | None) -> None:
        if not self.enabled:
            return
        with self._guard("event"):
            body = event.model_dump(mode="json")
            data = {
                "event_id": body["id"],
                "event_kind": body["kind"],
                "parent_id": body.get("parent_id"),
                "event_time": body["timestamp"],
                "action_id": action_id,
            }
            if body["kind"] == "MessageEvent" and body["source"] != "agent":
                role = body["llm_message"]["role"]
                data["input_role"] = role
                data["input_author"] = (
                    "system" if body["source"] == "environment" else "unknown"
                )
                if body["source"] == "user" and (reference := _INGRESS.get()):
                    data["ingress_ref"] = reference
            self.append(
                "event",
                data,
                record_id=f"event:{body['id']}",
                payloads=(body,),
            )

    def append_tool_result(
        self,
        action_id: str,
        status: str,
        result: BaseModel,
        *,
        execution_id: str | None = None,
    ) -> None:
        if not self.enabled:
            return
        with self._guard("tool_result"):
            body = result.model_dump(mode="json")
            self.append(
                "tool_result",
                {
                    "action_id": action_id,
                    "status": status,
                    "event_id": body["id"],
                    "execution_id": execution_id,
                },
                record_id=f"tool_result:{body['id']}",
                payloads=(body,),
            )

    def admit(self, run_id: str | None = None) -> "AdmissionTicket | None":
        with self._write_lock:
            return self._admit(run_id) if not self._fenced else None

    def _admit(self, run_id: str | None) -> "AdmissionTicket | None":
        witness = self.witness
        if self.conversation_id is None:
            return None
        ticket = AdmissionTicket(self, run_id or uuid4().hex)
        if witness is None:
            return ticket
        try:
            witness.append("admitted", {"origin": self.origin}, run_id=ticket.run_id)
        except Exception as exc:
            self.witness = None
            logger.error(
                "Trajectory admission failed for %s (%s)",
                witness.conversation_id,
                type(exc).__name__,
            )
        else:
            if self.on_write is not None:
                self.on_write()
        return ticket

    @contextmanager
    def _guard(self, kind: str) -> Iterator[None]:
        try:
            yield
        except Exception as exc:
            logger.error(
                "Could not encode trajectory %s (%s)", kind, type(exc).__name__
            )
            self.append(
                "capture_gap",
                {"gap_id": uuid4().hex, "kind": kind, "error_type": type(exc).__name__},
            )

    def append(
        self,
        kind: str,
        data: dict[str, Any],
        *,
        record_id: str | None = None,
        payloads: tuple[Any, ...] = (),
    ) -> None:
        with self._write_lock:
            if not self._fenced:
                self._append(kind, data, record_id, payloads)

    def _append(
        self,
        kind: str,
        data: dict[str, Any],
        record_id: str | None,
        payloads: tuple[Any, ...],
    ) -> None:
        run = _RUN.get()
        run_id = run.id if run is not None and run.capture is self else None
        wrote = False
        witness = self.witness
        if witness is not None:
            try:
                evidence = boundary_evidence(kind, run_id, data, payloads)
                if evidence is not None:
                    key, checksum = evidence
                    witness.append(
                        "receipt",
                        {"key": key, "sha256": checksum},
                        run_id=run_id,
                        record_id=key,
                    )
                    wrote = True
            except Exception as exc:
                self.witness = None
                logger.error(
                    "Trajectory witness failed for %s at %s (%s)",
                    witness.conversation_id,
                    kind,
                    type(exc).__name__,
                )
        journal = self.journal
        if journal is not None and not self.shadow_failed:
            try:
                journal.append(
                    kind,
                    data,
                    run_id=run_id,
                    record_id=record_id,
                    payloads=payloads,
                )
                wrote = True
            except Exception as exc:
                self.shadow_failed = True
                logger.error(
                    "Trajectory shadow failed for %s at %s (%s)",
                    journal.conversation_id,
                    kind,
                    type(exc).__name__,
                )
        if wrote and self.on_write is not None:
            self.on_write()


def _open_spools(
    root: str,
    witness_root: str | None,
    conversation_id: str,
    checkpoint: Path | None,
    ownership: ExitStack,
) -> tuple[Journal, Journal | None, bytes | None]:
    paths = {"shadow": Journal.spool_path(Path(root), conversation_id)}
    if witness_root:
        paths["witness"] = Journal.spool_path(Path(witness_root), conversation_id)
    writers = {}
    for name, path in paths.items():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = Journal.writer_lock(path)
        ownership.enter_context(lock.acquire())
        writers[name] = lock
    manifest = None
    if checkpoint is not None and checkpoint.exists():
        manifest = _restore_spools(checkpoint, paths)
        logger.info("Restored trajectory checkpoint for %s", conversation_id)
    streams = {
        name: Journal(path.parent, conversation_id, writer=writers[name])
        for name, path in paths.items()
    }
    return streams["shadow"], streams.get("witness"), manifest


def _read_manifest(checkpoint: Path) -> bytes | None:
    try:
        with ZipFile(checkpoint) as archive:
            return archive.read("watermarks.json")
    except FileNotFoundError:
        return None


def _restore_spools(checkpoint: Path, paths: dict[str, Path]) -> bytes:
    with ZipFile(checkpoint) as archive, ExitStack() as staging:
        encoded_manifest = archive.read("watermarks.json")
        manifest = json.loads(encoded_manifest)
        capture_id = manifest["capture_id"]
        if not isinstance(capture_id, str) or not capture_id:
            raise ValueError("Invalid trajectory checkpoint identity")
        replacements = {}
        for name, path in paths.items():
            if name == "witness" and name not in archive.namelist():
                if name in manifest or path.exists():
                    raise ValueError(
                        "Trajectory checkpoint is missing the witness spool"
                    )
                continue
            through = manifest[name]
            if type(through) is not int or through < 0:
                raise ValueError("Invalid trajectory checkpoint watermark")
            identity = (
                capture_id if name == "shadow" else manifest.get("witness_capture_id")
            )
            directory = staging.enter_context(
                tempfile.TemporaryDirectory(dir=path.parent)
            )
            backup = Path(directory) / path.name
            with archive.open(name) as source, backup.open("wb") as target:
                copyfileobj(source, target)
            if checkpoint_extends(path, backup, identity, through):
                replacements[path] = backup
        for path, backup in replacements.items():
            restore_checkpoint(path, backup)
        return encoded_manifest


@dataclass(frozen=True)
class Run:
    capture: ShadowCapture
    id: str


@dataclass(frozen=True)
class AdmissionTicket:
    capture: ShadowCapture
    run_id: str


_ADMISSION: ContextVar[AdmissionTicket | None] = ContextVar(
    "trajectory_admission", default=None
)


@contextmanager
def use_admission(ticket: AdmissionTicket | None) -> Iterator[None]:
    token = _ADMISSION.set(ticket)
    try:
        yield
    finally:
        _ADMISSION.reset(token)


_RUN: ContextVar[Run | None] = ContextVar("trajectory_run", default=None)


def active_capture() -> ShadowCapture | None:
    run = _RUN.get()
    return run.capture if run is not None and run.capture.enabled else None


@contextmanager
def capture_run(
    capture: ShadowCapture | None,
    branch_head: Callable[[], str | None],
    outcome: Callable[[], str],
) -> Iterator[None]:
    ticket = _ADMISSION.get()
    if capture is None:
        run = None
    elif ticket is not None and ticket.capture is capture:
        run = Run(capture, ticket.run_id)
    else:
        run = Run(capture, uuid4().hex)
    token = _RUN.set(run)
    try:
        if capture is None:
            yield
            return
        build = os.environ.get("OPENHANDS_BUILD_GIT_SHA", "")
        capture.append(
            "run_start",
            {
                "branch_head": branch_head(),
                "origin": capture.origin,
                "sdk_version": _sdk_version(),
                "sdk_build_git_sha": build
                if re.fullmatch(r"[a-f0-9]{40}", build)
                else None,
            },
        )
        try:
            yield
        except BaseException as error:
            status = (
                "cancelled" if isinstance(error, asyncio.CancelledError) else "error"
            )
            capture.append("run_end", {"status": status, "branch_head": branch_head()})
            raise
        else:
            capture.append(
                "run_end", {"status": outcome(), "branch_head": branch_head()}
            )
    finally:
        _RUN.reset(token)


@dataclass
class Request:
    capture: ShadowCapture
    id: str
    attempts: int = 0
    selected_attempt: str | None = None


@dataclass
class Attempt:
    request: Request
    id: str
    number: int
    usage_scope: str = "unknown"
    dispatched: bool = False
    received: bool = False
    stream_index: int = 0
    stream_bytes: int = 0
    stream_truncated: bool = False
    closed: bool = False
    lock: Lock = field(default_factory=Lock)


_REQUEST: ContextVar[Request | None] = ContextVar("trajectory_request", default=None)
_ATTEMPT: ContextVar[Attempt | None] = ContextVar("trajectory_attempt", default=None)


@contextmanager
def _request_scope() -> Iterator[None]:
    capture = active_capture()
    existing = _REQUEST.get()
    if capture is None or (existing is not None and existing.capture is capture):
        yield
        return
    request = Request(capture, uuid4().hex)
    token = _REQUEST.set(request)
    status = "completed"
    try:
        yield
    except BaseException as error:
        status = "aborted" if isinstance(error, asyncio.CancelledError) else "failed"
        raise
    finally:
        if request.attempts:
            capture.append(
                "request_end",
                {
                    "request_id": request.id,
                    "status": status,
                    "selected_attempt": request.selected_attempt
                    if status == "completed"
                    else None,
                },
            )
        _REQUEST.reset(token)


def record_request[**P, T](fn: Callable[P, T]) -> Callable[P, T]:
    @wraps(fn)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> T:
        with _request_scope():
            return fn(*args, **kwargs)

    return wrapped


def record_async_request[**P, T](
    fn: Callable[P, Coroutine[Any, Any, T]],
) -> Callable[P, Coroutine[Any, Any, T]]:
    @wraps(fn)
    async def wrapped(*args: P.args, **kwargs: P.kwargs) -> T:
        with _request_scope():
            return await fn(*args, **kwargs)

    return wrapped


@contextmanager
def capture_attempt() -> Iterator[None]:
    request = _REQUEST.get()
    if request is None or active_capture() is not request.capture:
        yield
        return
    attempt = Attempt(request, uuid4().hex, request.attempts + 1)
    token = _ATTEMPT.set(attempt)
    status = "completed"
    error_type = None
    try:
        yield
    except BaseException as error:
        status = "aborted" if isinstance(error, asyncio.CancelledError) else "failed"
        error_type = type(error).__name__
        raise
    finally:
        with attempt.lock:
            attempt.closed = True
            if attempt.dispatched:
                if status == "completed":
                    request.selected_attempt = attempt.id
                request.capture.append(
                    "attempt_end",
                    {
                        "attempt_id": attempt.id,
                        "status": status,
                        "error_type": error_type,
                        "response_received": attempt.received,
                        "stream_truncated": attempt.stream_truncated,
                    },
                )
        _ATTEMPT.reset(token)


def transport_request(
    adapter: str, kwargs: dict[str, Any], *, usage_scope: str
) -> None:
    attempt = _ATTEMPT.get()
    if attempt is None or active_capture() is not attempt.request.capture:
        return
    input_key = "messages" if adapter == "chat" else "input"
    inputs = kwargs[input_key]
    request = {key: value for key, value in kwargs.items() if key in _REQUEST_FIELDS}
    extras = kwargs.get("extra_body")
    unsupported = set(kwargs) - _REQUEST_FIELDS - _TRANSPORT_FIELDS - {"extra_body"}
    if isinstance(extras, dict):
        request["extra_body"] = {
            k: v for k, v in extras.items() if k in _EXTRA_BODY_FIELDS
        }
        unsupported.update(
            f"extra_body.{k}"
            for k in extras.keys() - _EXTRA_BODY_FIELDS - _EXTRA_BODY_TRANSPORT_FIELDS
        )
    elif extras is not None:
        unsupported.add("extra_body")
    tools = request.pop("tools", None)
    attempt.usage_scope = usage_scope
    attempt.dispatched = True
    attempt.request.attempts += 1
    attempt.request.capture.append(
        "attempt_start",
        {
            "adapter": adapter,
            "request_id": attempt.request.id,
            "attempt_id": attempt.id,
            "attempt": attempt.number,
            "input_key": input_key,
            "input_count": len(inputs) if isinstance(inputs, list) else None,
            "input_value": None if isinstance(inputs, list) else inputs,
            "parameters": request,
            "unsupported_options": sorted(unsupported),
        },
        payloads=(tools, *(inputs if isinstance(inputs, list) else [])),
    )


def _readable_reasoning(value: Any) -> bool:
    if isinstance(value, dict):
        if any(
            isinstance(value.get(key), str) and bool(value[key])
            for key in ("reasoning_content", "thinking", "reasoning")
        ):
            return True
        if value.get("type") == "reasoning":
            return any(
                isinstance(item, dict) and bool(item.get("text"))
                for item in value.get("summary") or []
            )
        return any(
            _readable_reasoning(value.get(key))
            for key in ("choices", "message", "thinking_blocks", "output", "content")
        )
    return isinstance(value, list) and any(map(_readable_reasoning, value))


def transport_response(response: BaseModel) -> None:
    attempt = _ATTEMPT.get()
    if attempt is not None and attempt.dispatched:
        with attempt.request.capture._guard("attempt_response"):
            body = response.model_dump(mode="json")
            attempt.received = True
            attempt.request.capture.append(
                "attempt_response",
                {
                    "attempt_id": attempt.id,
                    "readable_reasoning": "available"
                    if _readable_reasoning(body)
                    else "unavailable",
                },
                payloads=(body,),
            )


def record_usage(
    *,
    requested_model: str,
    served_model: str | None,
    tokens: dict[str, int] | None,
    cost: float | None,
    cost_source: str | None,
) -> None:
    attempt = _ATTEMPT.get()
    if attempt is None or not attempt.dispatched:
        return
    scope = attempt.usage_scope
    attempt.request.capture.append(
        "attempt_usage",
        {
            "attempt_id": attempt.id,
            "scope": scope,
            "requested_model": requested_model,
            "served_model": served_model,
            "tokens": tokens,
            "cost_usd": cost,
            "cost_source": cost_source,
        },
        record_id=f"attempt_usage:{attempt.id}:{scope}",
    )


def transport_fragment(fragment: object) -> None:
    attempt = _ATTEMPT.get()
    if attempt is None or not attempt.dispatched:
        return
    with attempt.lock:
        if attempt.closed or attempt.stream_truncated:
            return
        with attempt.request.capture._guard("stream_fragment"):
            if not isinstance(fragment, BaseModel):
                attempt.stream_truncated = True
                attempt.request.capture.append(
                    "stream_limit", {"attempt_id": attempt.id}
                )
                return
            body = fragment.model_dump(mode="json")
            attempt.stream_bytes += len(encode(body))
            if attempt.stream_bytes > _MAX_STREAM_BYTES:
                attempt.stream_truncated = True
                attempt.request.capture.append(
                    "stream_limit", {"attempt_id": attempt.id}
                )
                return
            attempt.request.capture.append(
                "stream_fragment",
                {"attempt_id": attempt.id, "index": attempt.stream_index},
                payloads=(body,),
            )
            attempt.stream_index += 1


def record_attempt[**P, T](fn: Callable[P, T]) -> Callable[P, T]:
    @wraps(fn)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> T:
        with capture_attempt():
            return fn(*args, **kwargs)

    return wrapped


def record_async_attempt[**P, T](
    fn: Callable[P, Awaitable[T]],
) -> Callable[P, Coroutine[Any, Any, T]]:
    @wraps(fn)
    async def wrapped(*args: P.args, **kwargs: P.kwargs) -> T:
        with capture_attempt():
            return await fn(*args, **kwargs)

    return wrapped


def selected_attempt_id() -> str | None:
    request = _REQUEST.get()
    if request is not None and request.capture is active_capture():
        return request.selected_attempt
    return None
