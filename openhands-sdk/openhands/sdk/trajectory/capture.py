"""Record conversations' events, runs, model attempts and tools into journals."""

from __future__ import annotations

import asyncio
import inspect
import itertools
import json
import math
import os
import shutil
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import asdict, dataclass, is_dataclass
from functools import cache, wraps
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TYPE_CHECKING, Any, Concatenate, cast
from weakref import ReferenceType, WeakMethod, ref

from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
from litellm.llms.base_llm.base_utils import type_to_response_format_param
from litellm.responses.streaming_iterator import (
    ResponsesAPIStreamingIterator,
    SyncResponsesAPIStreamingIterator,
)
from litellm.types.decisions import DecisionsResponse
from litellm.types.llms.openai import ResponsesAPIResponse
from litellm.types.utils import ModelResponse
from openai.types.chat import ChatCompletionChunk
from pydantic import BaseModel

from openhands.sdk.logger import get_logger
from openhands.sdk.trajectory.journal import (
    SPOOL_ENV,
    JournalWriter,
    Payload,
    Row,
)


if TYPE_CHECKING:
    from openhands.sdk.conversation.state import ConversationState
    from openhands.sdk.event.base import Event
    from openhands.sdk.event.llm_convertible import ActionEvent
    from openhands.sdk.llm import LLMResponse
    from openhands.sdk.llm.utils.provider_usage import (
        ResponsesUsageObservation,
    )


logger = get_logger(__name__)

_FRAGMENT_BATCH = 128
_FRAGMENT_BYTES = 1024**2
_FRAGMENT_SECONDS = 2.0
_COST_HEADERS = ("x-litellm-response-cost", "llm_provider-x-litellm-response-cost")
_INPUT_KEYS = {"chat": "messages", "responses": "input", "decision": "state"}
_PARAMS = frozenset(
    """model instructions tools tool_choice max_tokens max_completion_tokens
    max_output_tokens temperature top_p top_k stream stream_options
    parallel_tool_calls reasoning reasoning_effort response_format include store
    truncation previous_response_id text stop seed thinking frequency_penalty
    presence_penalty n logprobs top_logprobs prompt_cache_retention
    prompt_cache_key allowed_openai_params safety_settings modalities audio
    service_tier questions""".split()
)
_EXTRA_BODY_PARAMS = frozenset(
    {"return_token_ids", "chat_template_kwargs", "thinking", "reasoning"}
)


@cache
def _sdk_version() -> str | None:
    try:
        return version("openhands-sdk")
    except PackageNotFoundError:
        return None


def capture_enabled() -> bool:
    return bool(os.environ.get(SPOOL_ENV)) and sys.platform != "win32"


def _checkpoint(state: ConversationState | None) -> dict[str, Any]:
    if state is None:
        return {}
    summary: dict[str, Any] = {}
    try:
        events = state.events
        summary.update(
            execution_status=state.execution_status.value,
            leaf_event_id=state.leaf_event_id,
            event_count=len(events),
            last_event_seq=events.get_seq(-1) if events else None,
        )
        metrics = state.stats.get_combined_metrics()
        cost = metrics.accumulated_cost
        tokens = metrics.accumulated_token_usage
        usage = (
            tokens.model_dump(
                include={
                    "prompt_tokens",
                    "completion_tokens",
                    "cache_read_tokens",
                    "cache_write_tokens",
                    "reasoning_tokens",
                }
            )
            if tokens is not None
            else {}
        )
        summary["sdk_metrics"] = {
            "response_entries": len(metrics.response_latencies),
            "cost_entries": len(metrics.costs),
            "token_entries": len(metrics.token_usages),
            "cost": cost if math.isfinite(cost) and (metrics.costs or cost) else None,
            "usage": usage if metrics.token_usages or any(usage.values()) else None,
        }
    except Exception as error:
        logger.warning("Incomplete trajectory checkpoint (%s)", type(error).__name__)
    return summary


def _guarded[S: TrajectoryCapture | _Attempt, **P, R](
    method: Callable[Concatenate[S, P], R],
) -> Callable[Concatenate[S, P], R | None]:
    """Never let a capture problem reach the caller: record a gap and stop."""

    @wraps(method)
    def wrapper(self: S, *args: P.args, **kwargs: P.kwargs) -> R | None:
        writer = self._writer
        if not writer.enabled:
            return None
        try:
            return method(self, *args, **kwargs)
        except Exception as error:
            writer.fail("hook_failed", error)
            return None

    return wrapper


class TrajectoryCapture:
    """Records one conversation, or a conversation it delegated to, into a journal."""

    def __init__(
        self, writer: JournalWriter, conversation_id: str | None = None
    ) -> None:
        self._writer = writer
        self._conversation_id = conversation_id

    @property
    def enabled(self) -> bool:
        return self._writer.enabled

    @classmethod
    def for_conversation(
        cls,
        conversation_id: str,
        *,
        resumed: bool,
        delegated: bool = False,
        state: ConversationState | None = None,
    ) -> TrajectoryCapture | None:
        """Start the capture; a delegated conversation records into its parent's."""
        if not capture_enabled() or _SUPPRESSED.get():
            return None
        parent = _CAPTURE.get()
        try:
            metadata = {f"initial_{k}": v for k, v in _checkpoint(state).items()}
            if state is not None:
                metadata["configured_model"] = state.agent.llm.model
            if delegated and parent is not None:
                return parent._delegate(conversation_id, metadata)
            conversation_hex = uuid.UUID(conversation_id).hex
            start = {
                "conversation_id": conversation_hex,
                "sdk_version": _sdk_version(),
                "reason": "resume" if resumed else "new",
                **metadata,
            }
            writer = JournalWriter(
                Path(os.environ[SPOOL_ENV]), conversation_hex, start, resumed=resumed
            )
        except Exception as error:
            logger.error(
                "Could not start the trajectory capture of %s (%s)",
                conversation_id,
                type(error).__name__,
            )
            return None
        return cls(writer)

    def close(self, state: ConversationState | None = None) -> None:
        if self._conversation_id is None:
            self._writer.close(_checkpoint(state))

    def _record(
        self, kind: str, data: dict[str, Any], row_id: str | None = None
    ) -> None:
        if self._conversation_id is not None:
            data["conversation_id"] = self._conversation_id
        run = _RUN.get()
        row = Row(kind, data, run[1] if run and run[0] is self._writer else None)
        if row_id is not None:
            row.id = row_id
        self._writer.submit(row)

    @_guarded
    def _delegate(
        self, conversation_id: str, metadata: dict[str, Any]
    ) -> TrajectoryCapture:
        child = uuid.UUID(conversation_id).hex
        self._record(
            "child_operation",
            {"child_conversation_id": child, "action_id": _ACTION.get(), **metadata},
        )
        return TrajectoryCapture(self._writer, child)

    @_guarded
    def event(
        self,
        event: Event,
        *,
        event_index: int | None = None,
        state: ConversationState | None = None,
    ) -> None:
        origin = _EVENT_ORIGIN.get()
        attempt_id = None
        if origin is not None and origin[:2] == (self, event.id):
            attempt_id = origin[2]
        child = self._conversation_id
        self._record(
            "event",
            {
                "event_id": event.id,
                "event_kind": type(event).__name__,
                "event_index": event_index,
                "event_seq": state.events.get_seq(event_index)
                if state is not None and event_index is not None
                else None,
                "attempt_id": attempt_id,
                "body": Payload(event),
            },
            f"child_event:{child}:{event.id}" if child else f"event:{event.id}",
        )

    @_guarded
    def fork(self, source_id: str, from_event_id: str | None) -> None:
        self._record(
            "fork",
            {
                "source_conversation_id": uuid.UUID(source_id).hex,
                "from_event_id": from_event_id,
            },
        )

    @_guarded
    def gap(self, kind: str) -> None:
        self._record("capture_gap", {"kind": kind, "error_type": None})

    @_guarded
    def _run_start(self) -> None:
        self._record("run_start", {})

    @_guarded
    def _run_end(self, status: str | Callable[[], str]) -> None:
        self._record(
            "run_end", {"status": status if isinstance(status, str) else status()}
        )

    @_guarded
    def _tool_start(self, action: ActionEvent) -> None:
        self._record(
            "tool_start",
            {
                "action_id": action.id,
                "tool_name": action.tool_name,
                "tool_call_id": action.tool_call_id,
            },
        )

    @_guarded
    def _tool_result(
        self,
        action: ActionEvent,
        events: Sequence[Event] | None,
        error: BaseException | None,
    ) -> None:
        self._record(
            "tool_result",
            {
                "action_id": action.id,
                "tool_call_id": action.tool_call_id,
                "status": "completed" if error is None else "failed",
                "error_type": type(error).__name__ if error is not None else None,
                "results": [Payload(event) for event in events or ()],
            },
        )

    @_guarded
    def _tool_late_result(self, action_id: str) -> None:
        self._record("tool_late_result", {"action_id": action_id})

    @_guarded
    def _tool_batch_interrupted(
        self, actions: Sequence[ActionEvent], completed: Mapping[str, object]
    ) -> None:
        pending = [action.id for action in actions if action.id not in completed]
        self._record("tool_batch_interrupted", {"pending_action_ids": pending})


@dataclass(frozen=True, slots=True)
class _Reply:
    response: ReferenceType[object]
    capture: ReferenceType[TrajectoryCapture]
    attempt_id: str


_CAPTURE: ContextVar[TrajectoryCapture | None] = ContextVar(
    "trajectory_capture", default=None
)
_RUN: ContextVar[tuple[JournalWriter, str] | None] = ContextVar(
    "trajectory_run", default=None
)
_ATTEMPT: ContextVar[_Attempt | None] = ContextVar("trajectory_attempt", default=None)
_REPLY: ContextVar[_Reply | None] = ContextVar("trajectory_reply", default=None)
_EVENT_ORIGIN: ContextVar[tuple[TrajectoryCapture, str, str] | None] = ContextVar(
    "trajectory_event_origin", default=None
)
_ACTION: ContextVar[str | None] = ContextVar("trajectory_action", default=None)
_SUPPRESSED: ContextVar[bool] = ContextVar("trajectory_suppressed", default=False)


@contextmanager
def suppress_capture() -> Iterator[None]:
    """Start no capture for conversations loaded in this scope."""
    token = _SUPPRESSED.set(True)
    try:
        yield
    finally:
        _SUPPRESSED.reset(token)


@contextmanager
def bind_capture(owner: object) -> Iterator[None]:
    """Record model calls in this scope into the capture of ``owner`` (or none)."""
    # Imported here: the conversation module imports this one.
    from openhands.sdk.conversation.impl.local_conversation import LocalConversation

    if isinstance(owner, LocalConversation):
        capture = owner._trajectory
    else:
        capture = owner if isinstance(owner, TrajectoryCapture) else None
    if capture is None and _CAPTURE.get() is None:
        yield
        return
    token = _CAPTURE.set(capture)
    try:
        yield
    finally:
        _CAPTURE.reset(token)


def captured[S, **P, R](
    method: Callable[Concatenate[S, P], R],
) -> Callable[Concatenate[S, P], R]:
    """Bind the conversation's capture while ``method`` runs."""

    @wraps(method)
    def wrapper(self: S, *args: P.args, **kwargs: P.kwargs) -> R:
        with bind_capture(self):
            return method(self, *args, **kwargs)

    return wrapper


@contextmanager
def capture_run(
    capture: TrajectoryCapture | None, status: Callable[[], str]
) -> Iterator[None]:
    """Record a run; rows of its work, even tools finishing late, carry its id."""
    if capture is None:
        with bind_capture(None):
            yield
        return
    capture_token = _CAPTURE.set(capture)
    run_token = _RUN.set((capture._writer, uuid.uuid4().hex))
    capture._run_start()
    try:
        yield
    except BaseException as error:
        cancelled = isinstance(error, asyncio.CancelledError)
        capture._run_end("cancelled" if cancelled else "error")
        raise
    else:
        capture._run_end(status)
    finally:
        _RUN.reset(run_token)
        _CAPTURE.reset(capture_token)


def response_events(
    response: LLMResponse, on_event: Callable[[Event], None]
) -> Callable[[Event], None]:
    """Link emitted events to the exact reply, even for reused provider IDs."""
    origin = _REPLY.get()
    capture = _CAPTURE.get()
    if (
        origin is None
        or capture is None
        or origin.capture() is not capture
        or origin.response() is not response.raw_response
    ):
        return on_event
    _REPLY.set(None)
    from openhands.sdk.event import ActionEvent, MessageEvent

    def emit(event: Event) -> None:
        if (
            not isinstance(event, (ActionEvent, MessageEvent))
            or event.llm_response_id != response.id
        ):
            on_event(event)
            return
        token = _EVENT_ORIGIN.set((capture, event.id, origin.attempt_id))
        try:
            on_event(event)
        finally:
            _EVENT_ORIGIN.reset(token)

    return emit


def record_gap(kind: str) -> None:
    if (capture := _CAPTURE.get()) is not None:
        capture.gap(kind)


def delete_journals(conversation_id: str) -> None:
    if spool := os.environ.get(SPOOL_ENV):
        shutil.rmtree(Path(spool) / uuid.UUID(conversation_id).hex, ignore_errors=True)


def record_tool(
    runner: Callable[[ActionEvent], list[Event]],
) -> Callable[[ActionEvent], list[Event]]:
    capture = _CAPTURE.get()
    if capture is None or not capture.enabled:
        return runner

    def run(action: ActionEvent) -> list[Event]:
        capture._tool_start(action)
        token = _ACTION.set(action.id)
        try:
            events = runner(action)
        except BaseException as error:
            capture._tool_result(action, None, error)
            raise
        finally:
            _ACTION.reset(token)
        capture._tool_result(action, events, None)
        return events

    return run


def record_late_result(action_id: str) -> None:
    if (capture := _CAPTURE.get()) is not None:
        capture._tool_late_result(action_id)


def record_batch_interrupted(
    actions: Sequence[ActionEvent], completed: Mapping[str, object]
) -> None:
    if (capture := _CAPTURE.get()) is not None:
        capture._tool_batch_interrupted(actions, completed)


def _cost_header(source: object) -> str | None:
    found: list[object] = []
    with suppress(AttributeError):
        if isinstance(
            source, (ResponsesAPIStreamingIterator, SyncResponsesAPIStreamingIterator)
        ):
            found.append(source.response.headers)
        if isinstance(source, (ModelResponse, CustomStreamWrapper)):
            found.append(source._response_headers)
    with suppress(AttributeError):
        if isinstance(
            source,
            (
                ModelResponse,
                ResponsesAPIResponse,
                DecisionsResponse,
                CustomStreamWrapper,
            ),
        ):
            hidden = source._hidden_params
            if isinstance(hidden, Mapping):
                found += [hidden.get("headers"), hidden.get("additional_headers")]
    for headers in found:
        if isinstance(headers, Mapping):
            for key, value in headers.items():
                if isinstance(key, str) and key.lower() in _COST_HEADERS:
                    return str(value)
    return None


class _Attempt:
    """One provider request attempt; retries of one call share ``request_id``."""

    def __init__(
        self, capture: TrajectoryCapture, usage_id: str, request_id: str, number: int
    ) -> None:
        self._writer = capture._writer
        self._capture = capture
        self.id = uuid.uuid4().hex
        self._usage_id = usage_id
        self._request_id = request_id
        self._number = number
        self._started = False
        self._fragments: list[Payload] = []
        self._fragment_bytes = 0
        self._fragment_count = 0
        self._last_flush = time.monotonic()
        self._raw_response: str | None = None
        self._cost_header: str | None = None
        self._usage: dict[str, Any] | None = None
        self._cost: float | None = None
        self._cost_basis: str | None = None
        self._response_id: str | None = None
        self._response_model: str | None = None
        self._provider_response_id: str | None = None
        self._provider_model: str | None = None
        self._stream_id: str | None = None
        self._stream_model: str | None = None
        self._stream_model_conflict = False
        self._stream_id_conflict = False
        self._stream_usage: dict[str, Any] | None = None
        self._usage_conflict = False
        self._reported_usage: dict[str, int] | None = None
        self._reported_usage_cost: float | None = None
        self._usage_source: str | None = None

    @_guarded
    def start(self, kwargs: dict[str, Any], adapter: str) -> dict[str, Any] | None:
        input_key = _INPUT_KEYS[adapter]
        params = {key: value for key, value in kwargs.items() if key in _PARAMS}
        omitted = [
            key
            for key in kwargs
            if key not in _PARAMS and key not in (input_key, "extra_body")
        ]
        response_format = params.get("response_format")
        if isinstance(response_format, type) and issubclass(response_format, BaseModel):
            params["response_format"] = type_to_response_format_param(response_format)
        extra_body = kwargs.get("extra_body")
        if isinstance(extra_body, Mapping):
            params["extra_body"] = {
                key: value
                for key, value in extra_body.items()
                if key in _EXTRA_BODY_PARAMS
            }
            omitted += [
                f"extra_body.{key}"
                for key in extra_body
                if key not in _EXTRA_BODY_PARAMS
            ]
        elif extra_body is not None:
            omitted.append("extra_body")
        tools = params.pop("tools", None)
        instructions = params.pop("instructions", None)
        inputs = kwargs.get(input_key)
        self._capture._record(
            "attempt_start",
            {
                "attempt_id": self.id,
                "request_id": self._request_id,
                "attempt": self._number,
                "usage_id": self._usage_id,
                "adapter": adapter,
                "params": Payload(params),
                "omitted_params": sorted(omitted),
                "instructions": None if instructions is None else Payload(instructions),
                "tools": None if tools is None else Payload(tools),
                "input": [Payload(item) for item in inputs]
                if isinstance(inputs, list)
                else None
                if inputs is None
                else Payload(inputs),
            },
        )
        self._started = True
        if adapter == "chat" and not kwargs.get("stream"):
            return {**kwargs, "logger_fn": self._observe_body(kwargs.get("logger_fn"))}
        return None

    def _observe_body(self, previous: object) -> Callable[[dict[str, Any]], None]:
        def observe(details: dict[str, Any]) -> None:
            if details.get("log_event_type") == "post_api_call":
                body = details.get("original_response")
                if isinstance(body, str) and body:
                    self._raw_response = body
            if callable(previous):
                previous(details)

        return observe

    @_guarded
    def stream(self, stream: object) -> None:
        self._cost_header = _cost_header(stream) or self._cost_header
        if type(stream) is CustomStreamWrapper and "chunk_creator" not in vars(stream):
            create = WeakMethod(stream.chunk_creator)

            def observe(chunk: Any) -> Any:
                # The adapter may synthesize usage and pad missing fields with zeros.
                if isinstance(chunk, ChatCompletionChunk):
                    try:
                        self._observe_chat_chunk(chunk)
                    except Exception:
                        self._usage_conflict = True
                convert = create()
                assert convert is not None
                return convert(chunk=chunk)

            stream.chunk_creator = observe

    def _observe_chat_chunk(self, chunk: ChatCompletionChunk) -> None:
        if self._stream_id is None:
            self._stream_id = chunk.id
        elif self._stream_id != chunk.id:
            self._stream_id_conflict = True
        if isinstance(chunk.model, str) and chunk.model:
            if self._stream_model is None:
                self._stream_model = chunk.model
            elif self._stream_model != chunk.model:
                self._stream_model_conflict = True
        if chunk.usage is None:
            return
        usage = chunk.usage.model_dump(exclude_unset=True, warnings=False)
        if self._stream_usage is not None and usage != self._stream_usage:
            self._usage_conflict = True
        self._stream_usage = usage

    @_guarded
    def response(self, response: object) -> None:
        self._cost_header = _cost_header(response) or self._cost_header
        if isinstance(response, DecisionsResponse):
            self._decision_usage(response)
        body = Payload(response)
        if isinstance(body.value, dict):
            if isinstance(response_id := body.value.get("id"), str):
                self._response_id = response_id
            if isinstance(model := body.value.get("model"), str):
                self._response_model = model
        self._capture._record(
            "attempt_response",
            {"attempt_id": self.id, "body": body},
        )

    def _decision_usage(self, response: DecisionsResponse) -> None:
        from openhands.sdk.llm.utils.provider_usage import reported_cost

        self._cost = reported_cost(response.hidden_params.get("response_cost"))
        if self._cost is not None:
            self._cost_basis = "litellm_response_cost"
        if (usage := response.usage) is not None:
            self._usage = {
                "prompt_tokens": usage.input_tokens,
                "completion_tokens": usage.output_tokens,
                "cache_read_tokens": usage.cached_tokens,
                "cache_write_tokens": usage.cache_write_tokens,
                "reasoning_tokens": 0,
            }

    @_guarded
    def fragment(self, item: object) -> None:
        part = Payload(item)
        if self._fragments and (
            self._fragment_bytes + part.size > _FRAGMENT_BYTES
            or isinstance(part.value, Exception)
            or isinstance(self._fragments[-1].value, Exception)
        ):
            self._flush_fragments()
        self._fragments.append(part)
        self._fragment_bytes += part.size
        self._fragment_count += 1
        if (
            len(self._fragments) >= _FRAGMENT_BATCH
            or self._fragment_bytes >= _FRAGMENT_BYTES
            or time.monotonic() - self._last_flush >= _FRAGMENT_SECONDS
        ):
            self._flush_fragments()

    def _flush_fragments(self) -> None:
        if not self._fragments:
            return
        self._capture._record(
            "stream_fragment",
            {
                "attempt_id": self.id,
                "offset": self._fragment_count - len(self._fragments),
                "count": len(self._fragments),
                "truncated": False,
                "fragments": Payload.collect(self._fragments),
            },
        )
        self._fragments.clear()
        self._fragment_bytes = 0
        self._last_flush = time.monotonic()

    @_guarded
    def usage(
        self,
        response: ModelResponse | ResponsesAPIResponse,
        usage: object,
        cost: float | None,
        *,
        wire_usage: ResponsesUsageObservation | None,
        cost_basis: str | None,
    ) -> None:
        if is_dataclass(usage) and not isinstance(usage, type):
            self._usage = asdict(usage)
        self._cost = cost if cost is None or math.isfinite(cost) else None
        self._cost_basis = cost_basis
        if wire_usage is not None and wire_usage.matches(response, response.id):
            self._provider_response_id = wire_usage.wire_response_id
            self._provider_model = wire_usage.wire_model
            self._reported_usage = wire_usage.tokens
            self._reported_usage_cost = wire_usage.cost
            self._usage_source = wire_usage.cost_source
        elif isinstance(response, ModelResponse):
            self._chat_usage(response.id)

    def _chat_usage(self, response_id: str) -> None:
        from openhands.sdk.llm.utils.provider_usage import (
            reported_token_fields,
            reported_usage_cost,
        )

        if not response_id:
            return
        if self._raw_response:
            try:
                body = json.loads(self._raw_response)
            except (ValueError, RecursionError):
                return
            if not isinstance(body, dict) or body.get("id") != response_id:
                return
            self._provider_response_id = response_id
            if isinstance(model := body.get("model"), str) and model:
                self._provider_model = model
            usage = body.get("usage")
            source = "raw_chat_usage"
        elif self._stream_id == response_id and not self._stream_id_conflict:
            self._provider_response_id = response_id
            if not self._stream_model_conflict:
                self._provider_model = self._stream_model
            if self._stream_usage is None or self._usage_conflict:
                return
            usage = self._stream_usage
            source = "chat_stream_usage"
        else:
            return
        if not isinstance(usage, dict):
            return
        self._usage_source = source
        self._reported_usage = reported_token_fields(
            usage, responses=False, primary_zero=True
        )
        self._reported_usage_cost = reported_usage_cost(usage)
        if (
            self._cost_basis == "response_usage"
            and self._reported_usage_cost == self._cost
        ):
            self._cost_basis = source

    def _cost_source(self) -> str | None:
        if self._cost_basis in (
            "provider_header",
            "configured_token_rates",
            "ambiguous_responses_usage",
        ):
            return self._cost_basis
        return "usage_or_pricing" if self._cost is not None else None

    def end(self, error: BaseException | None, result: object = None) -> None:
        if self._started:
            self._end(error, result)

    @_guarded
    def _end(self, error: BaseException | None, result: object) -> None:
        self._flush_fragments()
        if isinstance(result, (ModelResponse, ResponsesAPIResponse)):
            _REPLY.set(_Reply(ref(result), ref(self._capture), self.id))
        if error is None:
            status = "completed"
        elif isinstance(error, asyncio.CancelledError):
            status = "cancelled"
        else:
            status = "failed"
        raw, header = self._raw_response, self._cost_header
        self._capture._record(
            "attempt_end",
            {
                "attempt_id": self.id,
                "status": status,
                "error_type": type(error).__name__ if error is not None else None,
                "usage": self._usage,
                "cost": self._cost,
                "cost_source": self._cost_source(),
                "cost_basis": self._cost_basis,
                "response_id": self._response_id,
                "response_model": self._response_model,
                "provider_response_id": self._provider_response_id,
                "provider_model": self._provider_model,
                "stream_model_conflict": self._stream_model_conflict,
                "stream_usage_conflict": self._usage_conflict,
                "fragment_count": self._fragment_count,
                "stream_id_conflict": self._stream_id_conflict
                or (
                    self._stream_id is not None
                    and self._response_id is not None
                    and self._stream_id != self._response_id
                ),
                "reported_usage": self._reported_usage,
                "reported_usage_cost": self._reported_usage_cost,
                "usage_source": self._usage_source,
                "raw_response": None if raw is None else Payload(raw, owned=True),
                "cost_header": None if header is None else Payload(header, owned=True),
            },
        )


def capture_attempt[**P, R](
    usage_id: str,
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Record each call of the decorated function as one attempt of one request."""
    capture = _CAPTURE.get()
    if capture is None or not capture.enabled:
        return lambda fn: fn
    request_id = uuid.uuid4().hex
    numbers = itertools.count(1)

    def decorate(fn: Callable[P, R]) -> Callable[P, R]:
        if inspect.iscoroutinefunction(fn):

            @wraps(fn)
            async def run_async(*args: P.args, **kwargs: P.kwargs) -> Any:
                attempt = _Attempt(capture, usage_id, request_id, next(numbers))
                token = _ATTEMPT.set(attempt)
                try:
                    result = await fn(*args, **kwargs)
                except BaseException as error:
                    attempt.end(error)
                    raise
                finally:
                    _ATTEMPT.reset(token)
                attempt.end(None, result)
                return result

            return cast(Callable[P, R], run_async)

        @wraps(fn)
        def run(*args: P.args, **kwargs: P.kwargs) -> R:
            attempt = _Attempt(capture, usage_id, request_id, next(numbers))
            token = _ATTEMPT.set(attempt)
            try:
                result = fn(*args, **kwargs)
            except BaseException as error:
                attempt.end(error)
                raise
            finally:
                _ATTEMPT.reset(token)
            attempt.end(None, result)
            return result

        return run

    return decorate


def record_request(kwargs: dict[str, Any], adapter: str) -> dict[str, Any]:
    """Record the attempt's request; return the kwargs to send."""
    attempt = _ATTEMPT.get()
    if attempt is not None and (observed := attempt.start(kwargs, adapter)):
        return observed
    return kwargs


def record_stream(stream: object) -> None:
    if (attempt := _ATTEMPT.get()) is not None:
        attempt.stream(stream)


def record_fragment(item: object) -> None:
    if (attempt := _ATTEMPT.get()) is not None:
        attempt.fragment(item)


def record_response(response: object) -> None:
    if (attempt := _ATTEMPT.get()) is not None:
        attempt.response(response)


def capturing_attempt() -> bool:
    return _ATTEMPT.get() is not None


def record_usage(
    response: ModelResponse | ResponsesAPIResponse,
    usage: object,
    cost: float | None,
    *,
    wire_usage: ResponsesUsageObservation | None,
    cost_basis: str | None,
) -> None:
    if (attempt := _ATTEMPT.get()) is not None:
        attempt.usage(
            response,
            usage,
            cost,
            wire_usage=wire_usage,
            cost_basis=cost_basis,
        )
