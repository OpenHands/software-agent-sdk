from collections.abc import AsyncIterable, AsyncIterator, Iterable, Iterator
from typing import Literal, Protocol, runtime_checkable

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


def record_responses_delivery(response: object, transport: ResponsesTransport) -> None:
    attempt = active_usage_attempt()
    wire_mode: Literal["streaming", "non_streaming", "unknown"] = "unknown"
    delivery_mode: Literal["streaming", "non_streaming"] = "streaming"
    if isinstance(response, ResponsesAPIResponse):
        delivery_mode = "non_streaming"
        wire_mode = responses_wire_mode(response._hidden_params.get("headers"))
    elif isinstance(
        response, (ResponsesAPIStreamingIterator, SyncResponsesAPIStreamingIterator)
    ):
        header = transport.observe_stream(response)
        if attempt is not None:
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
    if attempt is not None:
        attempt.responses_stream = delivery_mode == "streaming"
        transport_delivery(
            delivery_mode, boundary="litellm_return", wire_mode=wire_mode
        )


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
