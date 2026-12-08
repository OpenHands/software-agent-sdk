"""Record a conversation's trajectory: events, runs, model attempts and tools.

Capture is on only when ``OPENHANDS_TRAJECTORY_SPOOL`` is set. Every hook is a
no-op without an active capture, never blocks, and never raises: a capture
problem records a gap and stops the capture, never the agent.
"""

from __future__ import annotations

import asyncio
import inspect
import itertools
import json
import math
import os
import shutil
import sys
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, is_dataclass
from functools import cache, wraps
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TYPE_CHECKING, Any, Concatenate, cast

import httpx
from litellm.llms.base_llm.base_utils import type_to_response_format_param
from pydantic import BaseModel

from openhands.sdk.logger import get_logger
from openhands.sdk.observability.trajectory_journal import (
    SPOOL_ENV,
    JournalWriter,
    Payload,
    Row,
    canonical,
    open_writer,
)


if TYPE_CHECKING:
    from openhands.sdk.event.base import Event
    from openhands.sdk.event.llm_convertible import ActionEvent


logger = get_logger(__name__)

_MAX_FRAGMENTS = 4096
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


class _Recorder:
    _writer: JournalWriter


def _guarded[S: _Recorder, **P, R](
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


class TrajectoryCapture(_Recorder):
    """Records one conversation, or a conversation it delegated to, into a journal."""

    def __init__(
        self, writer: JournalWriter, conversation_id: str | None = None
    ) -> None:
        self._writer = writer
        self._conversation_id = conversation_id
        self.run_id: str | None = None

    @property
    def enabled(self) -> bool:
        return self._writer.enabled

    @classmethod
    def for_conversation(
        cls, conversation_id: str, *, resumed: bool, delegated: bool = False
    ) -> TrajectoryCapture | None:
        """Open the capture; a delegated conversation records into its parent's."""
        spool = os.environ.get(SPOOL_ENV)
        if not spool or sys.platform == "win32":
            return None
        parent = _CAPTURE.get()
        if delegated and parent is not None:
            return parent._delegate(conversation_id)
        conversation_hex = uuid.UUID(conversation_id).hex
        start = {
            "conversation_id": conversation_hex,
            "sdk_version": _sdk_version(),
            "reason": "resume" if resumed else "new",
        }
        try:
            writer = open_writer(Path(spool), conversation_hex, start, resumed=resumed)
        except Exception as error:
            logger.error(
                "Could not open the trajectory journal for %s (%s)",
                conversation_id,
                type(error).__name__,
            )
            return None
        if writer is None:
            logger.warning(
                "Another writer holds the trajectory journal of %s", conversation_id
            )
            return None
        return cls(writer)

    def close(self) -> None:
        if self._conversation_id is None:
            self._writer.close()

    def _record(
        self, kind: str, data: dict[str, Any], row_id: str | None = None
    ) -> None:
        if self._conversation_id is not None:
            data["conversation_id"] = self._conversation_id
        row = Row(kind, data, self.run_id)
        if row_id is not None:
            row.id = row_id
        self._writer.submit(row)

    @_guarded
    def _delegate(self, conversation_id: str) -> TrajectoryCapture:
        child = uuid.UUID(conversation_id).hex
        self._record(
            "child_operation",
            {"child_conversation_id": child, "action_id": _ACTION.get()},
        )
        return TrajectoryCapture(self._writer, child)

    @_guarded
    def event(self, event: Event) -> None:
        self._record(
            "event",
            {
                "event_id": event.id,
                "event_kind": type(event).__name__,
                "body": Payload(event, fresh=True),
            },
            f"event:{event.id}",
        )

    @_guarded
    def fork(
        self, source_id: str, from_event_id: str | None, events: Sequence[Event]
    ) -> None:
        self._record(
            "fork",
            {"source_conversation_id": source_id, "from_event_id": from_event_id},
        )
        for event in events:
            self.event(event)

    @_guarded
    def gap(self, kind: str) -> None:
        self._record("capture_gap", {"kind": kind, "error_type": None})

    @_guarded
    def _start_run(self) -> None:
        self.run_id = uuid.uuid4().hex
        self._record("run_start", {})

    @_guarded
    def _end_run(self, status: str | Callable[[], str]) -> None:
        try:
            ended = status if isinstance(status, str) else status()
            self._record("run_end", {"status": ended})
        finally:
            self.run_id = None

    @_guarded
    def _tool_start(self, action: ActionEvent) -> None:
        self._record(
            "tool_start", {"action_id": action.id, "tool_name": action.tool_name}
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
                "status": "completed" if error is None else "failed",
                "error_type": type(error).__name__ if error is not None else None,
                "results": [Payload(event, fresh=True) for event in events or ()],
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


_CAPTURE: ContextVar[TrajectoryCapture | None] = ContextVar(
    "trajectory_capture", default=None
)
_ATTEMPT: ContextVar[_Attempt | None] = ContextVar("trajectory_attempt", default=None)
_ACTION: ContextVar[str | None] = ContextVar("trajectory_action", default=None)


@contextmanager
def bind_capture(owner: object) -> Iterator[None]:
    """Record model calls made in this scope into ``owner``'s capture.

    ``owner`` is a capture, a conversation or None.
    """
    capture = (
        owner
        if isinstance(owner, TrajectoryCapture)
        else getattr(owner, "_trajectory", None)
    )
    if capture is None and _CAPTURE.get() is None:
        yield
        return
    token = _CAPTURE.set(capture if isinstance(capture, TrajectoryCapture) else None)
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
    if capture is None:
        with bind_capture(None):
            yield
        return
    token = _CAPTURE.set(capture)
    capture._start_run()
    try:
        yield
    except BaseException as error:
        cancelled = isinstance(error, asyncio.CancelledError)
        capture._end_run("cancelled" if cancelled else "error")
        raise
    else:
        capture._end_run(status)
    finally:
        _CAPTURE.reset(token)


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


def _plain(item: object) -> Any:
    if isinstance(item, BaseModel):
        return item.model_dump(mode="json", warnings=False)
    return json.loads(canonical(item))


def _cost_header(source: object) -> str | None:
    hidden = getattr(source, "_hidden_params", None)
    hidden = hidden if isinstance(hidden, Mapping) else {}
    response = getattr(source, "response", None)
    for headers in (
        getattr(source, "_response_headers", None),
        hidden.get("headers"),
        hidden.get("additional_headers"),
        response.headers if isinstance(response, httpx.Response) else None,
    ):
        if isinstance(headers, Mapping):
            for key, value in headers.items():
                if isinstance(key, str) and key.lower() in _COST_HEADERS:
                    return str(value)
    return None


def _cost_source(
    cost: float | None, header_cost: float | None, ambiguous: bool, token_rates: bool
) -> str | None:
    if header_cost is not None:
        return "provider_header"
    if ambiguous:
        return "ambiguous_responses_usage"
    if cost is None:
        return None
    return "configured_token_rates" if token_rates else "usage_or_pricing"


class _Attempt(_Recorder):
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
        self._fragments: list[Any] = []
        self._truncated = False
        self._raw_response: str | None = None
        self._cost_header: str | None = None
        self._usage: dict[str, Any] | None = None
        self._cost: float | None = None
        self._cost_source: str | None = None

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

    @_guarded
    def response(self, response: object) -> None:
        self._cost_header = _cost_header(response) or self._cost_header
        self._capture._record(
            "attempt_response",
            {"attempt_id": self.id, "body": Payload(_plain(response), fresh=True)},
        )

    @_guarded
    def fragment(self, item: object) -> None:
        if len(self._fragments) < _MAX_FRAGMENTS:
            self._fragments.append(_plain(item))
        else:
            self._truncated = True

    @_guarded
    def usage(self, usage: object, cost: float | None, cost_source: str | None) -> None:
        if is_dataclass(usage) and not isinstance(usage, type):
            self._usage = asdict(usage)
        self._cost = cost if cost is None or math.isfinite(cost) else None
        self._cost_source = cost_source

    def end(self, error: BaseException | None) -> None:
        if self._started:
            self._end(error)

    @_guarded
    def _end(self, error: BaseException | None) -> None:
        if self._fragments or self._truncated:
            self._capture._record(
                "stream_fragment",
                {
                    "attempt_id": self.id,
                    "count": len(self._fragments),
                    "truncated": self._truncated,
                    "fragments": Payload(self._fragments, fresh=True),
                },
            )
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
                "cost_source": self._cost_source,
                "raw_response": None if raw is None else Payload(raw, fresh=True),
                "cost_header": None if header is None else Payload(header, fresh=True),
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
                attempt.end(None)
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
            attempt.end(None)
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
    usage: object,
    cost: float | None,
    *,
    header_cost: float | None,
    ambiguous: bool,
    token_rates: bool,
) -> None:
    if (attempt := _ATTEMPT.get()) is not None:
        attempt.usage(
            usage, cost, _cost_source(cost, header_cost, ambiguous, token_rates)
        )
