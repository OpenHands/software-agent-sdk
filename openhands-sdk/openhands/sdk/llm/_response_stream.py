from collections.abc import AsyncIterable, AsyncIterator, Iterable, Iterator
from typing import Literal, Protocol, runtime_checkable

import httpx
from litellm.exceptions import APIConnectionError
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
)
from pydantic import BaseModel, ConfigDict, ValidationError

from openhands.sdk.llm._responses_transport import (
    ResponsesTransport,
    responses_wire_mode,
)
from openhands.sdk.llm.exceptions import LLMNoResponseError
from openhands.sdk.llm.utils.provider_usage import (
    ObservedCostHeader,
    ResponsesUsageObservation,
    observed_cost_header,
)
from openhands.sdk.observability.trajectory_capture import (
    active_usage_attempt,
    transport_delivery,
)


def responses_stream_cost_header(stream: object) -> ObservedCostHeader | None:
    if isinstance(
        stream, (ResponsesAPIStreamingIterator, SyncResponsesAPIStreamingIterator)
    ) and "response" in vars(stream):
        return observed_cost_header(stream.response.headers)
    return None


def _provider_response(stream: object) -> httpx.Response | None:
    if isinstance(
        stream, (ResponsesAPIStreamingIterator, SyncResponsesAPIStreamingIterator)
    ) and isinstance(vars(stream).get("response"), httpx.Response):
        return stream.response
    return None


def close_responses_stream(stream: object) -> None:
    """Release the provider connection; never leave it to the garbage collector.

    LiteLLM stops reading at ``[DONE]``, and httpcore's pool lock is not
    reentrant: a stream finalized by the GC during a later request on the same
    pool deadlocks that request.
    """
    response = _provider_response(stream)
    if response is not None and not response.is_closed:
        if isinstance(response.stream, httpx.SyncByteStream):
            response.close()


async def aclose_responses_stream(stream: object) -> None:
    response = _provider_response(stream)
    if response is None or response.is_closed:
        return
    if isinstance(response.stream, httpx.AsyncByteStream):
        await response.aclose()
    else:
        response.close()


def record_responses_delivery(response: object, transport: ResponsesTransport) -> None:
    attempt = active_usage_attempt()
    if attempt is None:
        transport.observe_stream(response)
        return
    wire_mode: Literal["streaming", "non_streaming", "unknown"] = "unknown"
    delivery_mode: Literal["streaming", "non_streaming"] = "streaming"
    if isinstance(response, ResponsesAPIResponse):
        delivery_mode = "non_streaming"
        wire_mode = responses_wire_mode(response._hidden_params.get("headers"))
    elif isinstance(
        response, (ResponsesAPIStreamingIterator, SyncResponsesAPIStreamingIterator)
    ):
        header = transport.observe_stream(response)
        if "response" in vars(response):
            wire_mode = responses_wire_mode(response.response.headers)
        if header is not None:
            attempt.header_cost_observed = True
            attempt.header_cost = header.cost
    elif isinstance(
        response, MockResponsesAPIStreamingIterator
    ) and response.call_type in {"responses", "aresponses"}:
        # LiteLLM's HTTP handler sets call_type when wrapping a buffered response.
        wire_mode = "non_streaming"
    attempt.responses_stream = delivery_mode == "streaming"
    transport_delivery(delivery_mode, boundary="litellm_return", wire_mode=wire_mode)


def bind_responses_usage(
    transport: ResponsesTransport, response: ResponsesAPIResponse
) -> ResponsesUsageObservation | None:
    usage = transport.bind(response)
    if usage is not None and (attempt := active_usage_attempt()) is not None:
        attempt.responses_usage = usage
        attempt.responses_buffered_wire = transport.buffered
        if (header := transport.buffered_header) is not None and transport.buffered:
            attempt.header_cost_observed = True
            attempt.header_cost = header.cost
    return usage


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


# LiteLLM's wording when a Responses stream closes cleanly but never sent
# response.completed, response.incomplete or response.failed. Transport errors
# (reset, protocol error) are raised differently and stay transient errors.
_ENDED_WITHOUT_TERMINAL_EVENT = "closed the responses stream before any terminal event"


def _ended_without_terminal_event(error: BaseException) -> bool:
    """Whether ``error`` (or what it wraps) says the stream simply ended early.

    Before any output LiteLLM wraps its ``APIConnectionError`` in a
    ``MidStreamFallbackError``, so the cause chain is walked as well.
    """
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, APIConnectionError) and (
            _ENDED_WITHOUT_TERMINAL_EVENT in str(current)
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


_NO_RESPONSE = "Responses stream finished without a completed response"


def response_events(stream: Iterable[object]) -> Iterator[ResponseStreamEvent]:
    try:
        for event in stream:
            normalized = _response_event(event)
            if normalized is not None:
                yield normalized
    except Exception as e:
        if _ended_without_terminal_event(e):
            raise LLMNoResponseError(_NO_RESPONSE) from e
        raise


async def async_response_events(
    stream: AsyncIterable[object],
) -> AsyncIterator[ResponseStreamEvent]:
    try:
        async for event in stream:
            normalized = _response_event(event)
            if normalized is not None:
                yield normalized
    except Exception as e:
        if _ended_without_terminal_event(e):
            raise LLMNoResponseError(_NO_RESPONSE) from e
        raise
