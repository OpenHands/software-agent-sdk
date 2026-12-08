from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator
from contextlib import (
    AbstractContextManager,
    ExitStack,
    asynccontextmanager,
    contextmanager,
)
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cache, wraps
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from shutil import copyfileobj
from threading import Lock, RLock, Thread
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4
from zipfile import ZipFile

from litellm.llms.base_llm.base_utils import type_to_response_format_param
from pydantic import BaseModel

from openhands.sdk.logger import get_logger
from openhands.sdk.observability.trajectory_journal import (
    Journal,
    JournalEntry,
    Origin,
    checkpoint_extends,
    encode,
    restore_checkpoint,
)
from openhands.sdk.observability.trajectory_writer import (
    JournalSessions,
    TrajectoryWriter,
)


if TYPE_CHECKING:
    from openhands.sdk.event.tool_outcomes import CommittedToolOutcome
    from openhands.sdk.llm.utils.provider_usage import (
        BodyCostSource,
        MalformedBodyCost,
        ResponsesUsageObservation,
    )


logger = get_logger(__name__)
CHECKPOINT_STAGING_PREFIX = ".trajectory-checkpoint-"
_MAX_STREAM_BYTES = 256 * 1024
_WRITE_LOCK_POLL_SECONDS = 1.0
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
    "logger_fn",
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
_TOOL_ACTION: ContextVar[str | None] = ContextVar(
    "trajectory_tool_action", default=None
)


@contextmanager
def bind_tool_action(action_id: str) -> Iterator[None]:
    token = _TOOL_ACTION.set(action_id)
    try:
        yield
    finally:
        _TOOL_ACTION.reset(token)


@cache
def _sdk_version() -> str | None:
    try:
        return version("openhands-sdk")
    except PackageNotFoundError:
        return None


def _event_body(event: BaseModel) -> dict[str, Any]:
    return event.model_dump(
        mode="json", context={"include_native_tool_outcome_fields": True}
    )


def trajectory_spool() -> Path | None:
    root = os.environ.get("OPENHANDS_TRAJECTORY_SPOOL")
    return Path(root) if root else None


def trajectory_checkpoint_path(persistence_dir: Path, conversation_id: str) -> Path:
    return persistence_dir / f".trajectory-{conversation_id}.zip"


class _CheckpointError(RuntimeError):
    pass


class TrajectoryCapture:
    def __init__(
        self,
        journal: Journal | None,
        origin: Origin = "unknown",
        checkpoint_path: Path | None = None,
        conversation_id: str | None = None,
        *,
        _sink: TrajectoryCapture | None = None,
    ) -> None:
        self.journal = journal
        self.origin: Origin = origin
        self.failed = journal is None
        self._checkpoint_path = checkpoint_path
        self._checkpoint_manifest: bytes | None = None
        self.conversation_id = (
            journal.conversation_id if journal is not None else conversation_id
        )
        self.capture_id = journal.instance_id if journal is not None else uuid4().hex
        self._write_lock = RLock()
        self._ownership = ExitStack()
        self._fenced = False
        self._closed = False
        self.writer_failed = False
        self._incomplete = False
        self._final_checkpointed = False
        self.on_write: Callable[[], None] | None = None
        self.last_run: tuple[str, str] | None = None
        self._sink = _sink if _sink is not None else self
        self.child_scope_data: dict[str, str] = {}
        if _sink is None:
            self._writer = TrajectoryWriter(
                self._persist_writes, self._checkpoint_writer_failure
            )

    @property
    def enabled(self) -> bool:
        sink = self._sink
        return not sink._fenced and not sink.failed

    @property
    def fenced(self) -> bool:
        return self._sink._fenced

    @classmethod
    def from_environment(
        cls,
        conversation_id: str,
        persistence_dir: str | None = None,
        *,
        resume: bool = False,
    ) -> TrajectoryCapture | None:
        root = trajectory_spool()
        if root is None:
            return None
        checkpoint = (
            trajectory_checkpoint_path(Path(persistence_dir), conversation_id)
            if persistence_dir
            else None
        )
        capture = cls(None, checkpoint_path=checkpoint, conversation_id=conversation_id)
        try:
            with ExitStack() as ownership:
                journal, manifest = _open_journal(
                    root, conversation_id, checkpoint, ownership, resume
                )
                capture._ownership = ownership.pop_all()
        except Exception as exc:
            logger.error(
                "Could not open trajectory capture for %s (%s)",
                conversation_id,
                type(exc).__name__,
            )
            return capture
        capture.journal = journal
        capture._checkpoint_manifest = manifest
        capture.capture_id = journal.instance_id
        capture.failed = False
        return capture

    def checkpoint(
        self,
        write_guard: Callable[[], AbstractContextManager[None]] | None,
        *,
        fence: bool = False,
    ) -> None:
        if self._sink is not self:
            return
        with self._lock_for_write() as acquired:
            if fence and self._final_checkpointed:
                return
            try:
                if not acquired:
                    raise _CheckpointError("Trajectory writer did not drain")
                if self._closed or (self._fenced and not fence):
                    raise _CheckpointError("Trajectory capture is closed")
                if not (self._fence() if fence else self.flush()):
                    raise _CheckpointError("Trajectory writer did not drain")
                path, journal = self._checkpoint_path, self.journal
                if path is None or journal is None:
                    return
                if monotonic() >= self._writer.shutdown_deadline:
                    raise _CheckpointError("Trajectory shutdown budget expired")
                final = fence and not self.failed and not self._incomplete
                self._checkpoint(path, journal, write_guard, final=final)
                self._final_checkpointed = fence
            except Exception as exc:
                logger.error(
                    "Trajectory checkpoint failed for %s (%s)",
                    self.conversation_id,
                    type(exc).__name__,
                )

    def mark_incomplete(self, error: BaseException) -> None:
        sink = self._sink
        with sink._lock_for_write() as acquired:
            if not acquired:
                return
            sink._incomplete = True
            self.append(
                "capture_gap",
                {
                    "gap_id": uuid4().hex,
                    "kind": "shutdown",
                    "error_type": type(error).__name__,
                },
            )

    def close(self) -> None:
        if self._sink is not self:
            self.flush()
            return
        self.begin_shutdown()
        with self._lock_for_write() as acquired:
            if self._closed:
                return
            try:
                if acquired:
                    self._fence()
            finally:
                self._closed = True
                self._writer.after_stop(self._release_ownership)

    def _release_ownership(self, *, wait: bool = False) -> None:
        if not self._write_lock.acquire(blocking=wait):
            Thread(
                target=self._release_ownership,
                kwargs={"wait": True},
                name="trajectory-cleanup",
                daemon=True,
            ).start()
            return
        try:
            self._ownership.close()
        finally:
            self._write_lock.release()

    def _fence(self) -> bool:
        self._fenced = True
        if not self._writer.close():
            self._fail_writer()
            return False
        if self.journal is not None:
            self.journal.fence()
        return True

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
                    tempfile.TemporaryDirectory(
                        dir=journal.path.parent, prefix=CHECKPOINT_STAGING_PREFIX
                    ) as staging,
                ):
                    backup = Path(staging) / "journal"
                    manifest = {
                        "capture_id": journal.instance_id,
                        "checkpoint_id": uuid4().hex,
                        "final": final,
                        "journal": journal.backup(
                            backup, deadline=lambda: self._writer.shutdown_deadline
                        ),
                    }
                    archive.write(backup, "journal")
                    encoded_manifest = encode(manifest)
                    archive.writestr("watermarks.json", encoded_manifest)
                file.flush()
                os.fsync(file.fileno())
                file.close()
                with write_guard() if write_guard else Journal.writer_lock(path):
                    if (
                        self.writer_failed
                        or monotonic() >= self._writer.shutdown_deadline
                    ):
                        raise _CheckpointError("Trajectory shutdown budget expired")
                    if _read_manifest(path) != self._checkpoint_manifest:
                        raise _CheckpointError(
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

    def append_event(
        self, event: BaseModel, *, tool_outcome: CommittedToolOutcome | None = None
    ) -> None:
        if not self.enabled:
            return
        with self._guard("event"):
            body = _event_body(event)
            event_id, kind = body["id"], body["kind"]
            data = {
                "event_id": event_id,
                "event_kind": kind,
                "parent_id": body.get("parent_id"),
                "event_time": body["timestamp"],
                "action_id": body.get("action_id")
                if tool_outcome is not None or kind == "AgentErrorEvent"
                else None,
            }
            if tool_outcome is not None:
                data["tool_outcome"] = tool_outcome
            if kind == "MessageEvent" and body["source"] != "agent":
                role = body["llm_message"]["role"]
                data["input_role"] = role
                data["input_author"] = (
                    "system" if body["source"] == "environment" else "unknown"
                )
            self.append(
                "event",
                data,
                record_id=f"event:{event_id}",
                payloads=(body,),
            )

    def for_child(self, conversation_id: str, operation_id: str) -> TrajectoryCapture:
        child = TrajectoryCapture(None, origin=self.origin, _sink=self._sink)
        child.child_scope_data = {
            "child_conversation_id": conversation_id,
            "child_operation_id": operation_id,
        }
        return child

    def append_tool_result(
        self,
        action_id: str,
        status: str,
        result: BaseModel,
        *,
        execution_id: str | None = None,
        late: bool = False,
    ) -> None:
        if not self.enabled:
            return
        kind = "tool_late_result" if late else "tool_result"
        with self._guard(kind):
            body = result.model_dump(mode="json")
            self.append(
                kind,
                {
                    "action_id": action_id,
                    "status": status,
                    "event_id": body["id"],
                    "execution_id": execution_id,
                },
                record_id=f"{kind}:{body['id']}",
                payloads=(body,),
            )

    def begin_shutdown(self) -> None:
        if self._sink is self:
            self._writer.begin_shutdown()

    @contextmanager
    def _lock_for_write(self) -> Iterator[bool]:
        acquired = self._write_lock.acquire(blocking=False)
        while not acquired:
            remaining = self._writer.shutdown_deadline - monotonic()
            if remaining <= 0:
                break
            acquired = self._write_lock.acquire(
                timeout=min(_WRITE_LOCK_POLL_SECONDS, remaining)
            )
        if not acquired:
            self._writer.close(incomplete=True)
            self._fail_writer()
        try:
            yield acquired
        finally:
            if acquired:
                self._write_lock.release()

    def flush(self, through: int | None = None) -> bool:
        sink = self._sink
        if sink._writer.flush(through):
            return True
        sink._fail_writer()
        return False

    def _fail_writer(self) -> None:
        self.writer_failed = True
        self._incomplete = True
        self.failed = True

    def _checkpoint_writer_failure(self, error_type: str) -> None:
        self._fail_writer()
        if self.journal is None:
            return
        try:
            self.journal.append(
                "capture_gap",
                {"gap_id": uuid4().hex, "kind": "checkpoint", "error_type": error_type},
            )
        except Exception as error:
            logger.error(
                "Trajectory journal checkpoint failed for %s (%s)",
                self.conversation_id,
                type(error).__name__,
            )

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

    def _scope(self) -> tuple[str | None, bool]:
        run = _RUN.get()
        if run is not None and run.capture is self:
            return run.run_id, True
        operation = _OPERATION.get()
        return None, operation is not None and operation.capture is self

    def append(
        self,
        kind: str,
        data: dict[str, Any],
        *,
        record_id: str | None = None,
        payloads: tuple[Any, ...] = (),
    ) -> None:
        through, scoped = self._submit_record(kind, data, record_id, payloads)
        if through is not None and (
            not scoped
            or kind in ("run_start", "run_end", "tool_result", "tool_late_result")
        ):
            self._sink.flush(through)

    def append_nowait(self, kind: str, data: dict[str, Any]) -> int | None:
        """Append without waiting for durability; return the watermark to flush."""
        return self._submit_record(kind, data, None, ())[0]

    def _submit_record(
        self,
        kind: str,
        data: dict[str, Any],
        record_id: str | None,
        payloads: tuple[Any, ...],
    ) -> tuple[int | None, bool]:
        sink = self._sink
        run_id, scoped = self._scope()
        with sink._lock_for_write() as acquired:
            if not acquired or sink._fenced or sink._closed:
                return None, scoped
            return self._append(kind, data, record_id, payloads, run_id), scoped

    def _append(
        self,
        kind: str,
        data: dict[str, Any],
        record_id: str | None,
        payloads: tuple[Any, ...],
        run_id: str | None,
    ) -> int | None:
        if self.child_scope_data:
            data = {**data, **self.child_scope_data}
        sink = self._sink
        journal = sink.journal
        if journal is None or sink.failed:
            return None
        try:
            entry = JournalEntry.prepare(
                kind, data, run_id=run_id, record_id=record_id, payloads=payloads
            )
        except Exception as exc:
            sink.flush()
            sink.failed = True
            logger.error(
                "Trajectory journal failed for %s at %s (%s)",
                journal.conversation_id,
                kind,
                type(exc).__name__,
            )
            return None
        return sink._submit(kind, entry)

    def _submit(self, kind: str, entry: JournalEntry) -> int | None:
        try:
            return self._writer.submit(entry)
        except Exception as error:
            self._fail_writer()
            logger.error(
                "Could not queue trajectory %s for %s (%s)",
                kind,
                self.conversation_id,
                type(error).__name__,
            )
            return None

    def _persist_writes(
        self, sessions: JournalSessions, writes: list[JournalEntry]
    ) -> None:
        journal = self.journal
        if journal is None or self.failed or not writes:
            return
        try:
            sessions.write(journal, writes)
        except Exception as error:
            self.failed = True
            logger.error(
                "Trajectory journal write failed for %s (%s)",
                self.conversation_id,
                type(error).__name__,
            )
            return
        if self.on_write is not None:
            try:
                self.on_write()
            except Exception as error:
                logger.error(
                    "Trajectory write notification failed for %s (%s)",
                    self.conversation_id,
                    type(error).__name__,
                )


def _open_journal(
    root: Path,
    conversation_id: str,
    checkpoint: Path | None,
    ownership: ExitStack,
    resume: bool,
) -> tuple[Journal, bytes | None]:
    path = Journal.spool_path(root, conversation_id)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = Journal.writer_lock(path)
    ownership.enter_context(lock.acquire())
    manifest = None
    if checkpoint is not None and checkpoint.exists():
        manifest = _restore_journal(checkpoint, path)
        logger.info("Restored trajectory checkpoint for %s", conversation_id)
    if resume and not path.is_file():
        raise _CheckpointError("Trajectory spool is missing on resume")
    journal = Journal(
        path.parent, conversation_id, writer=lock, require_existing=resume
    )
    return journal, manifest


def _read_manifest(checkpoint: Path) -> bytes | None:
    try:
        with ZipFile(checkpoint) as archive:
            return archive.read("watermarks.json")
    except FileNotFoundError:
        return None


def _restore_journal(checkpoint: Path, path: Path) -> bytes:
    with (
        ZipFile(checkpoint) as archive,
        tempfile.TemporaryDirectory(
            dir=path.parent, prefix=CHECKPOINT_STAGING_PREFIX
        ) as staging,
    ):
        encoded_manifest = archive.read("watermarks.json")
        manifest = json.loads(encoded_manifest)
        capture_id, through = manifest["capture_id"], manifest["journal"]
        if not isinstance(capture_id, str) or not capture_id:
            raise ValueError("Invalid trajectory checkpoint identity")
        if type(through) is not int or through < 0:
            raise ValueError("Invalid trajectory checkpoint watermark")
        backup = Path(staging) / path.name
        with archive.open("journal") as source, backup.open("wb") as target:
            copyfileobj(source, target)
        if checkpoint_extends(path, backup, capture_id, through):
            restore_checkpoint(path, backup)
        return encoded_manifest


# LiteLLM serves these through its OpenAI client, so the raw body is observable.
OPENAI_WIRE_PROVIDERS = frozenset({"openai", "litellm_proxy"})


@dataclass(frozen=True)
class Run:
    capture: TrajectoryCapture
    run_id: str


_RUN: ContextVar[Run | None] = ContextVar("trajectory_run", default=None)


@dataclass
class Operation:
    capture: TrajectoryCapture
    id: str
    kind: str
    purpose: str
    action_id: str | None
    result_event_id: str | None = None


_OPERATION: ContextVar[Operation | None] = ContextVar(
    "trajectory_operation", default=None
)


@dataclass(frozen=True)
class ToolExecution:
    run: Run | None
    action: object
    action_id: str
    execution_id: str


_TOOL_EXECUTION: ContextVar[ToolExecution | None] = ContextVar(
    "trajectory_tool_execution", default=None
)


@contextmanager
def bind_tool_execution(
    action: object, action_id: str, execution_id: str
) -> Iterator[None]:
    token = _TOOL_EXECUTION.set(
        ToolExecution(_RUN.get(), action, action_id, execution_id)
    )
    try:
        with bind_tool_action(action_id):
            yield
    finally:
        _TOOL_EXECUTION.reset(token)


def active_capture() -> TrajectoryCapture | None:
    operation = _OPERATION.get()
    if operation is not None:
        return operation.capture if operation.capture.enabled else None
    run = _RUN.get()
    return run.capture if run is not None and run.capture.enabled else None


def record_capture_gap(
    kind: str, error_type: str, *, operation_id: str | None = None
) -> None:
    capture = active_capture()
    if capture is not None:
        capture.append(
            "capture_gap",
            {
                "gap_id": uuid4().hex,
                "kind": kind,
                "error_type": error_type,
                **({"operation_id": operation_id} if operation_id is not None else {}),
            },
        )


type OperationOwner = TrajectoryCapture | Literal["active"] | None


@contextmanager
def capture_operation(
    operation: str,
    purpose: str,
    *,
    capture: OperationOwner = "active",
    expected_provider: bool = True,
    event_id: str | None = None,
    action_id: str | None = None,
    parent_run_id: str | None = None,
) -> Iterator[Operation | None]:
    if isinstance(capture, str):
        capture = active_capture()
        if capture is None:
            yield None
            return
    if capture is None or not capture.enabled:
        with _suspend_capture():
            yield None
        return
    parent = _OPERATION.get()
    run = _RUN.get()
    if parent is not None and parent.capture is not capture:
        parent = None
    if run is not None and run.capture is capture:
        action_id = action_id or _TOOL_ACTION.get()
    elif capture.last_run is not None and event_id == capture.last_run[1]:
        parent_run_id = parent_run_id or capture.last_run[0]
    if parent is not None:
        action_id = action_id or parent.action_id
    standalone = parent is None and (run is None or run.capture is not capture)
    current = Operation(capture, uuid4().hex, operation, purpose, action_id)
    operation_token = _OPERATION.set(current)
    request_token = _REQUEST.set(None)
    attempt_token = _ATTEMPT.set(None)
    capture.append(
        "operation_start",
        {
            "operation_id": current.id,
            "operation": operation,
            "purpose": purpose,
            "expected_provider": expected_provider,
            "parent_operation_id": parent.id if parent is not None else None,
            "parent_run_id": parent_run_id,
            "event_id": event_id,
            "action_id": action_id,
        },
        record_id=f"operation_start:{current.id}",
    )
    if standalone:
        capture.flush()
    status = "completed"
    try:
        yield current
    except BaseException as error:
        status = "aborted" if isinstance(error, asyncio.CancelledError) else "failed"
        raise
    finally:
        capture.append(
            "operation_end",
            {
                "operation_id": current.id,
                "status": status,
                "result_event_id": current.result_event_id,
            },
            record_id=f"operation_end:{current.id}",
        )
        if standalone:
            capture.flush()
        _ATTEMPT.reset(attempt_token)
        _REQUEST.reset(request_token)
        _OPERATION.reset(operation_token)


@contextmanager
def _suspend_capture() -> Iterator[None]:
    variables: list[ContextVar[Any]] = [
        _RUN,
        _REQUEST,
        _ATTEMPT,
        _TOOL_EXECUTION,
        _TOOL_ACTION,
        _OPERATION,
    ]
    tokens = [variable.set(None) for variable in variables]
    try:
        yield
    finally:
        for token in reversed(tokens):
            token.var.reset(token)


@contextmanager
def capture_child(
    parent: TrajectoryCapture | None,
    action: object | None,
    task_id: str,
    conversation_id: str,
    *,
    capture_history: bool,
) -> Iterator[TrajectoryCapture | None]:
    child = None
    execution = _TOOL_EXECUTION.get()
    run = _RUN.get()
    if (
        parent is not None
        and parent.enabled
        and run is not None
        and run.capture is parent
        and action is not None
        and execution is not None
        and execution.run is run
        and execution.action is action
    ):
        operation_id = uuid4().hex
        parent.append(
            "child_operation",
            {
                "operation_id": operation_id,
                "action_id": execution.action_id,
                "execution_id": execution.execution_id,
                "task_id": task_id,
                "child_id": conversation_id,
            },
        )
        child = parent.for_child(conversation_id, operation_id)
        if not capture_history:
            child.append(
                "capture_gap",
                {
                    "gap_id": uuid4().hex,
                    "kind": "child_operation",
                    "error_type": "uncaptured_child_history",
                },
            )
    with _child_capture_scope(child):
        yield child if capture_history else None


@contextmanager
def capture_operation_child(
    operation: Operation | None, conversation_id: str
) -> Iterator[TrajectoryCapture | None]:
    child = None
    if operation is not None:
        parent = operation.capture
        parent.append(
            "child_operation",
            {"operation_id": operation.id, "child_id": conversation_id},
        )
        child = parent.for_child(conversation_id, operation.id)
    with _child_capture_scope(child):
        yield child


@contextmanager
def _child_capture_scope(child: TrajectoryCapture | None) -> Iterator[None]:
    with _suspend_capture():
        status = "completed"
        try:
            yield
        except BaseException as error:
            status = (
                "cancelled" if isinstance(error, asyncio.CancelledError) else "error"
            )
            raise
        finally:
            if child is not None:
                child.append("child_operation_end", {"status": status})


@contextmanager
def _run_scope(capture: TrajectoryCapture | None) -> Iterator[Run | None]:
    run = Run(capture, uuid4().hex) if capture is not None else None
    run_token = _RUN.set(run)
    operation_token = _OPERATION.set(None)
    action_token = _TOOL_ACTION.set(None)
    request_token = _REQUEST.set(None)
    attempt_token = _ATTEMPT.set(None)
    try:
        yield run
    finally:
        _ATTEMPT.reset(attempt_token)
        _REQUEST.reset(request_token)
        _TOOL_ACTION.reset(action_token)
        _OPERATION.reset(operation_token)
        _RUN.reset(run_token)


def _run_start(
    capture: TrajectoryCapture, branch_head: Callable[[], str | None]
) -> dict[str, Any]:
    build = os.environ.get("OPENHANDS_BUILD_GIT_SHA", "")
    return {
        "branch_head": branch_head(),
        "origin": capture.origin,
        "sdk_version": _sdk_version(),
        "sdk_build_git_sha": build if re.fullmatch(r"[a-f0-9]{40}", build) else None,
    }


def _failed_status(error: BaseException) -> str:
    return "cancelled" if isinstance(error, asyncio.CancelledError) else "error"


@contextmanager
def capture_run(
    capture: TrajectoryCapture | None,
    branch_head: Callable[[], str | None],
    outcome: Callable[[], str],
) -> Iterator[None]:
    with _run_scope(capture) as run:
        if capture is None:
            yield
            return
        capture.append("run_start", _run_start(capture, branch_head))

        def finish(status: str) -> None:
            head = branch_head()
            capture.append("run_end", {"status": status, "branch_head": head})
            if run is not None and head is not None:
                capture.last_run = (run.run_id, head)

        try:
            yield
        except BaseException as error:
            finish(_failed_status(error))
            raise
        else:
            finish(outcome())


async def _flush_off_loop(capture: TrajectoryCapture, through: int | None) -> None:
    if through is None:
        return
    task = asyncio.current_task()
    flushed = asyncio.ensure_future(asyncio.to_thread(capture.flush, through))
    cancelled = False
    while not flushed.done():
        try:
            await asyncio.shield(flushed)
        except asyncio.CancelledError:
            if task is None:
                raise
            task.uncancel()
            cancelled = True
    flushed.result()
    if cancelled and task is not None:
        # Re-deliver where a blocking flush would have surfaced it.
        task.cancel()


@asynccontextmanager
async def acapture_run(
    capture: TrajectoryCapture | None,
    branch_head: Callable[[], str | None],
    outcome: Callable[[], str],
) -> AsyncIterator[None]:
    with _run_scope(capture) as run:
        if capture is None:
            yield
            return
        await _flush_off_loop(
            capture,
            capture.append_nowait("run_start", _run_start(capture, branch_head)),
        )

        async def finish(status: str) -> None:
            head = branch_head()
            await _flush_off_loop(
                capture,
                capture.append_nowait(
                    "run_end", {"status": status, "branch_head": head}
                ),
            )
            if run is not None and head is not None:
                capture.last_run = (run.run_id, head)

        try:
            yield
        except BaseException as error:
            await finish(_failed_status(error))
            raise
        else:
            await finish(outcome())


@dataclass
class Request:
    capture: TrajectoryCapture
    id: str
    operation: Operation | None = None
    attempts: int = 0
    selected_attempt: str | None = None

    @property
    def operation_id(self) -> str | None:
        return self.operation.id if self.operation is not None else None


@dataclass(frozen=True)
class UsageObservation:
    response_id: str | None
    tokens: dict[str, int]
    cost: float | None
    malformed_body_cost: MalformedBodyCost | None = None


@dataclass
class Attempt:
    request: Request
    id: str
    number: int
    usage_scope: str | None = None
    requested_model: str | None = None
    transport_model: str | None = None
    openai_adapter: bool = False
    streaming: bool = False
    responses_stream: bool = False
    responses_buffered_wire: bool = False
    usage_observation: UsageObservation | None = None
    responses_usage: ResponsesUsageObservation | None = None
    header_cost_observed: bool = False
    header_cost: float | None = None
    usage_recorded: bool = False
    received: bool = False
    stream_index: int = 0
    stream_bytes: int = 0
    stream_truncated: bool = False
    echo_refs: dict[str, tuple[str, str]] = field(default_factory=dict)
    closed: bool = False
    lock: Lock = field(default_factory=Lock)


_REQUEST: ContextVar[Request | None] = ContextVar("trajectory_request", default=None)
_ATTEMPT: ContextVar[Attempt | None] = ContextVar("trajectory_attempt", default=None)


def active_usage_attempt() -> Attempt | None:
    attempt = _ATTEMPT.get()
    if (
        attempt is not None
        and attempt.usage_scope is not None
        and active_capture() is attempt.request.capture
    ):
        return attempt
    return None


@contextmanager
def _request_scope() -> Iterator[None]:
    capture = active_capture()
    existing = _REQUEST.get()
    if capture is None or (existing is not None and existing.capture is capture):
        yield
        return
    request = Request(capture, uuid4().hex, _OPERATION.get())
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
                    **(
                        {"operation_id": request.operation_id}
                        if request.operation_id
                        else {}
                    ),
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
            if attempt.usage_scope is not None:
                if status == "completed":
                    request.selected_attempt = attempt.id
                elif (
                    status == "failed"
                    and attempt.streaming
                    and not attempt.usage_recorded
                    and attempt.header_cost is not None
                ):
                    record_usage(
                        served_model=None,
                        tokens=None,
                        cost=attempt.header_cost,
                        cost_source="provider_header",
                        cost_origin="stream_response",
                        observed_header_cost=attempt.header_cost
                        if attempt.responses_stream
                        else None,
                    )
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
    adapter: str,
    kwargs: dict[str, Any],
    *,
    usage_scope: str,
    requested_model: str,
) -> None:
    attempt = _ATTEMPT.get()
    if attempt is None or active_capture() is not attempt.request.capture:
        return
    input_key = "messages" if adapter == "chat" else "input"
    inputs = kwargs[input_key]
    request = {key: value for key, value in kwargs.items() if key in _REQUEST_FIELDS}
    extras = kwargs.get("extra_body")
    unsupported = set(kwargs) - _REQUEST_FIELDS - _TRANSPORT_FIELDS - {"extra_body"}
    response_format = request.get("response_format")
    if isinstance(response_format, type) and issubclass(response_format, BaseModel):
        try:
            request["response_format"] = type_to_response_format_param(response_format)
        except Exception:
            request.pop("response_format")
            unsupported.add("response_format")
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
    attempt.requested_model = requested_model
    model = request.get("model")
    attempt.transport_model = model if isinstance(model, str) else None
    attempt.openai_adapter = kwargs.get(
        "custom_llm_provider"
    ) in OPENAI_WIRE_PROVIDERS and not kwargs.get("use_chat_completions_api")
    attempt.streaming = kwargs.get("stream") is True
    attempt.request.attempts += 1
    operation = attempt.request.operation
    payloads = (tools, *(inputs if isinstance(inputs, list) else []))
    if adapter == "critic":
        payloads = (inputs,)
    attempt.request.capture.append(
        "attempt_start",
        {
            "adapter": adapter,
            "request_id": attempt.request.id,
            "attempt_id": attempt.id,
            "attempt": attempt.number,
            "input_key": input_key,
            "input_count": len(inputs) if isinstance(inputs, list) else None,
            "input_value": None
            if isinstance(inputs, list) or adapter == "critic"
            else inputs,
            "parameters": request,
            "unsupported_options": sorted(unsupported),
            "operation": operation.kind if operation else "agent_turn",
            "purpose": operation.purpose
            if operation
            else "Generate the agent's next response or actions",
            **({"operation_id": operation.id} if operation else {}),
        },
        payloads=payloads,
    )


def transport_delivery(
    delivery_mode: Literal["streaming", "non_streaming"],
    *,
    boundary: Literal["litellm_return", "http_response"],
    wire_mode: Literal["streaming", "non_streaming", "unknown"],
    http_status: int | None = None,
) -> None:
    attempt = active_usage_attempt()
    if attempt is not None:
        attempt.request.capture.append(
            "attempt_transport",
            {
                "attempt_id": attempt.id,
                "delivery_mode": delivery_mode,
                "boundary": boundary,
                "wire_mode": wire_mode,
                **({"http_status": http_status} if http_status is not None else {}),
            },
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


def _finite_usage(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _finite_usage(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_finite_usage(item) for item in value]
    return None if isinstance(value, float) and not math.isfinite(value) else value


def _response_snapshot(response: BaseModel | dict[str, Any]) -> dict[str, Any]:
    body = (
        response.model_dump(mode="json")
        if isinstance(response, BaseModel)
        else response
    )
    if (usage := body.get("usage")) is not None:
        body = {**body, "usage": _finite_usage(usage)}
    if (
        isinstance(nested := body.get("response"), dict)
        and (usage := nested.get("usage")) is not None
    ):
        body = {**body, "response": {**nested, "usage": _finite_usage(usage)}}
    return body


_ECHO_FIELDS = ("instructions", "tools")


def _omit_repeated_echo(
    attempt: Attempt, body: dict[str, Any], locator: str
) -> tuple[dict[str, Any], dict[str, Any], dict[str, tuple[str, str]]]:
    nested = isinstance(body.get("response"), dict)
    response = body["response"] if nested else body
    if response.get("object") != "response":
        return body, {}, {}
    kept, omitted, first = dict(response), {}, {}
    for name in _ECHO_FIELDS:
        if not (value := response.get(name)):
            continue
        digest = hashlib.sha256(encode(value)).hexdigest()
        ref = attempt.echo_refs.get(name)
        if ref is None:
            first[name] = (digest, locator)
        elif ref[0] == digest:
            del kept[name]
            omitted[name] = {"sha256": digest, "stored_in": ref[1]}
    if not omitted:
        return body, {}, first
    return ({**body, "response": kept} if nested else kept), omitted, first


def transport_response(response: BaseModel | dict[str, Any]) -> None:
    attempt = _ATTEMPT.get()
    if attempt is not None and attempt.usage_scope is not None:
        with attempt.request.capture._guard("attempt_response"):
            body = _response_snapshot(response)
            body, omitted, first = _omit_repeated_echo(
                attempt, body, "attempt_response"
            )
            attempt.received = True
            observation = attempt.responses_usage
            raw_cost = (
                observation.raw_terminal_cost
                if observation is not None
                and observation.matches(response, body.get("id"))
                else None
            )
            attempt.request.capture.append(
                "attempt_response",
                {
                    "attempt_id": attempt.id,
                    "readable_reasoning": "available"
                    if _readable_reasoning(body)
                    else "unavailable",
                    **({"raw_terminal_cost": raw_cost} if raw_cost is not None else {}),
                    **({"echo_omitted": omitted} if omitted else {}),
                },
                payloads=(body,),
            )
            attempt.echo_refs.update(first)


def record_usage(
    *,
    served_model: str | None,
    tokens: dict[str, int] | None,
    cost: float | None,
    cost_source: str | None,
    cost_origin: Literal[
        "stream_response",
        "raw_responses_stream_usage",
        "raw_responses_buffered_usage",
        "raw_responses_usage",
        "strict_responses_usage",
    ]
    | None = None,
    cost_status: Literal["ambiguous_responses_usage"] | None = None,
    malformed_body_cost: MalformedBodyCost | None = None,
    usage_status: Literal["usage_missing"] | None = None,
    observed_body_cost: float | None = None,
    body_cost_source: BodyCostSource | None = None,
    observed_header_cost: float | None = None,
    estimated_cost: float | None = None,
    cost_estimate_source: str | None = None,
    malformed_header_cost: bool = False,
) -> None:
    attempt = active_usage_attempt()
    if attempt is None:
        return
    attempt.usage_recorded = True
    scope = attempt.usage_scope
    attempt.request.capture.append(
        "attempt_usage",
        {
            "attempt_id": attempt.id,
            "evidence_version": 1,
            "scope": scope,
            "requested_model": attempt.requested_model,
            "transport_model": attempt.transport_model,
            "served_model": served_model,
            "tokens": tokens,
            "cost_usd": cost,
            "cost_source": cost_source,
            **({"cost_origin": cost_origin} if cost_origin is not None else {}),
            **({"cost_status": cost_status} if cost_status is not None else {}),
            **(
                {"malformed_body_cost": malformed_body_cost}
                if malformed_body_cost is not None
                else {}
            ),
            **({"usage_status": usage_status} if usage_status is not None else {}),
            **({"malformed_header_cost": True} if malformed_header_cost else {}),
            **(
                {
                    "observed_body_cost_usd": observed_body_cost,
                    "body_cost_source": body_cost_source,
                }
                if observed_body_cost is not None
                else {}
            ),
            **(
                {"observed_header_cost_usd": observed_header_cost}
                if observed_header_cost is not None
                else {}
            ),
            **(
                {
                    "estimated_cost_usd": estimated_cost,
                    "cost_estimate_source": cost_estimate_source,
                }
                if estimated_cost is not None
                else {}
            ),
            "priced_model": attempt.requested_model
            if "configured_token_rates" in (cost_source, cost_estimate_source)
            else None,
        },
        record_id=f"attempt_usage:{attempt.id}:{scope}",
    )


def transport_fragment(fragment: object) -> None:
    attempt = _ATTEMPT.get()
    if attempt is None or attempt.usage_scope is None:
        return
    with attempt.lock:
        if attempt.closed or attempt.stream_truncated:
            return
        with attempt.request.capture._guard("stream_fragment"):
            if isinstance(fragment, BaseModel):
                body, omitted, first = _omit_repeated_echo(
                    attempt,
                    _response_snapshot(fragment),
                    f"stream_fragment:{attempt.stream_index}",
                )
                attempt.stream_bytes += len(encode(body))
                if attempt.stream_bytes <= _MAX_STREAM_BYTES:
                    attempt.request.capture.append(
                        "stream_fragment",
                        {
                            "attempt_id": attempt.id,
                            "index": attempt.stream_index,
                            **({"echo_omitted": omitted} if omitted else {}),
                        },
                        payloads=(body,),
                    )
                    attempt.echo_refs.update(first)
                    attempt.stream_index += 1
                    return
            attempt.stream_truncated = True
            attempt.request.capture.append("stream_limit", {"attempt_id": attempt.id})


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
