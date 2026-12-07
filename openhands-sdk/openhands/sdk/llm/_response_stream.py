from collections.abc import AsyncIterable, AsyncIterator, Iterable, Iterator, Mapping
from typing import Literal, Protocol, runtime_checkable
from weakref import WeakMethod

from litellm.responses.streaming_iterator import (
    MockResponsesAPIStreamingIterator,
    ResponsesAPIStreamingIterator,
    SyncResponsesAPIStreamingIterator,
)
from litellm.types.llms.base import BaseLiteLLMOpenAIResponseObject
from litellm.types.llms.openai import (
    OutputTextDeltaEvent,
    ReasoningSummaryTextDeltaEvent,
    RefusalDeltaEvent,
    ResponseCompletedEvent,
    ResponsesAPIResponse,
    ResponsesAPIStreamEvents,
    ResponsesAPIStreamingResponse,
)
from pydantic import BaseModel, ConfigDict, ValidationError

from openhands.sdk.llm.exceptions import LLMNoResponseError
from openhands.sdk.llm.utils.provider_usage import (
    ObservedCostHeader,
    observed_cost_header,
)
from openhands.sdk.llm.utils.trajectory_usage import responses_stream_usage
from openhands.sdk.observability.trajectory_capture import (
    Attempt,
    active_usage_attempt,
    transport_delivery,
)


def _wire_mode(headers: object) -> Literal["streaming", "non_streaming", "unknown"]:
    if isinstance(headers, Mapping):
        content_type = headers.get("content-type")
        if isinstance(content_type, str):
            mime_type = content_type.partition(";")[0].strip().lower()
            if mime_type == "text/event-stream":
                return "streaming"
            if mime_type == "application/json" or mime_type.endswith("+json"):
                return "non_streaming"
    return "unknown"


def responses_stream_cost_header(stream: object) -> ObservedCostHeader | None:
    if isinstance(
        stream, (ResponsesAPIStreamingIterator, SyncResponsesAPIStreamingIterator)
    ):
        return observed_cost_header(stream.response.headers)
    return None


def record_responses_delivery(response: object) -> None:
    attempt = active_usage_attempt()
    if attempt is None:
        return
    wire_mode: Literal["streaming", "non_streaming", "unknown"] = "unknown"
    delivery_mode: Literal["streaming", "non_streaming"] = "streaming"
    if isinstance(response, ResponsesAPIResponse):
        delivery_mode = "non_streaming"
        wire_mode = _wire_mode(response._hidden_params.get("headers"))
    elif isinstance(
        response, (ResponsesAPIStreamingIterator, SyncResponsesAPIStreamingIterator)
    ):
        headers = response.response.headers
        wire_mode = _wire_mode(headers)
        if (
            type(response)
            in (ResponsesAPIStreamingIterator, SyncResponsesAPIStreamingIterator)
            and response.call_type in {"responses", "aresponses"}
            and response.response.is_success
        ):
            cost_header = observed_cost_header(headers)
            attempt.header_cost_observed = cost_header is not None
            attempt.header_cost = cost_header.cost if cost_header is not None else None
            if wire_mode == "streaming":
                _observe_terminal_usage(response, attempt)
    elif isinstance(
        response, MockResponsesAPIStreamingIterator
    ) and response.call_type in {"responses", "aresponses"}:
        # LiteLLM's HTTP handler sets call_type when wrapping a buffered response.
        wire_mode = "non_streaming"
    attempt.responses_stream = delivery_mode == "streaming"
    transport_delivery(delivery_mode, boundary="litellm_return", wire_mode=wire_mode)


def _observe_terminal_usage(
    stream: ResponsesAPIStreamingIterator | SyncResponsesAPIStreamingIterator,
    attempt: Attempt,
) -> None:
    if "_process_chunk" in vars(stream):
        return
    process_chunk = WeakMethod(stream._process_chunk)

    def observe(chunk: str) -> ResponsesAPIStreamingResponse | None:
        parse = process_chunk()
        assert parse is not None
        event = parse(chunk)
        if isinstance(event, ResponseCompletedEvent) and isinstance(
            event.response, ResponsesAPIResponse
        ):
            with attempt.request.capture._guard("responses_stream_usage"):
                attempt.responses_usage = responses_stream_usage(chunk, event.response)
        return event

    # LiteLLM can stamp usage and cost before it yields the terminal response.
    stream._process_chunk = observe


@runtime_checkable
class OutputItemEvent(Protocol):
    @property
    def type(self) -> str: ...

    @property
    def item(self) -> object: ...


@runtime_checkable
class _CompletionSource(Protocol):
    @property
    def completed_response(self) -> object: ...


class _GenericOutputItemEvent(BaseModel):
    # Pydantic extras are exposed dynamically, so runtime Protocol checks
    # cannot see them on Python 3.12+. Project only the fields we consume.
    model_config = ConfigDict(from_attributes=True)

    type: str = ""
    item: object = None


ResponseStreamEvent = (
    ResponseCompletedEvent
    | OutputTextDeltaEvent
    | RefusalDeltaEvent
    | ReasoningSummaryTextDeltaEvent
    | OutputItemEvent
)


def completed_response(
    stream: object, observed: ResponseCompletedEvent | None = None
) -> ResponseCompletedEvent | None:
    if isinstance(stream, _CompletionSource):
        completion = stream.completed_response
        if completion is not None:
            if not isinstance(completion, ResponseCompletedEvent):
                raise LLMNoResponseError(
                    f"Unexpected completed event: {type(completion)}"
                )
            return completion
    return observed


def _response_event(event: object) -> ResponseStreamEvent | None:
    if isinstance(
        event,
        (
            ResponseCompletedEvent,
            OutputTextDeltaEvent,
            RefusalDeltaEvent,
            ReasoningSummaryTextDeltaEvent,
            OutputItemEvent,
        ),
    ):
        return event
    if isinstance(event, BaseLiteLLMOpenAIResponseObject):
        try:
            normalized = _GenericOutputItemEvent.model_validate(event)
        except ValidationError:
            return None
        if normalized.type == ResponsesAPIStreamEvents.OUTPUT_ITEM_DONE:
            return normalized
    return None


def response_events(stream: Iterable[object]) -> Iterator[ResponseStreamEvent]:
    for event in stream:
        normalized = _response_event(event)
        if normalized is not None:
            yield normalized


async def async_response_events(
    stream: AsyncIterable[object],
) -> AsyncIterator[ResponseStreamEvent]:
    async for event in stream:
        normalized = _response_event(event)
        if normalized is not None:
            yield normalized
