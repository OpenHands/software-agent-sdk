import json
import sys
from base64 import b64decode, b64encode
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

import httpx
from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
from litellm.llms.base_llm.chat.transformation import BaseLLMException
from litellm.types.llms.openai import ResponseAPIUsage, ResponsesAPIResponse
from litellm.types.utils import ModelResponse, ModelResponseStream
from openai import APIStatusError

from openhands.sdk.llm.utils.provider_usage import (
    is_ambiguous_responses_cost,
    observed_cost_header,
    reported_cost,
    reported_usage_cost,
    response_without_usage_cost,
    usage_cost_value,
)
from openhands.sdk.observability.trajectory_capture import (
    Attempt,
    BodyCostSource,
    RawTerminalCost,
    ResponsesUsageObservation,
    UsageObservation,
    active_usage_attempt,
    record_usage,
)


_ESTIMATE_SOURCES = {"configured_token_rates", "litellm_pricing"}
_PRIMARY_TOKENS = {"prompt_tokens", "completion_tokens"}


def _header_cost(
    response: ModelResponse | ResponsesAPIResponse | CustomStreamWrapper,
) -> tuple[bool, float | None]:
    headers_from_transport = (
        response._response_headers
        if isinstance(response, (ModelResponse, CustomStreamWrapper))
        else None
    )
    hidden = response._hidden_params or {}
    for headers in (headers_from_transport, hidden.get("headers")):
        if (header := observed_cost_header(headers)) is not None:
            return True, header.cost
    return False, None


def _failed_response_cost(
    error: BaseException, enclosing_error: BaseException | None
) -> float | None:
    seen: set[int] = set()
    response = None
    current: BaseException | None = error
    while (
        current is not enclosing_error
        and isinstance(
            current, (APIStatusError, BaseLLMException, httpx.HTTPStatusError)
        )
        and id(current) not in seen
    ):
        seen.add(id(current))
        # LiteLLM may replace the wire response when translating an HTTP error.
        if type(current) is httpx.HTTPStatusError or (
            isinstance(current, APIStatusError) and type(current).__module__ == "openai"
        ):
            candidate = current.response
            if (
                not isinstance(candidate, httpx.Response)
                or not candidate.is_error
                or (response is not None and candidate is not response)
            ):
                return None
            response = candidate
        current = current.__cause__ or current.__context__
    header = observed_cost_header(response.headers) if response is not None else None
    return header.cost if header is not None else None


@contextmanager
def observe_transport_error() -> Iterator[None]:
    if active_usage_attempt() is None:
        yield
        return
    enclosing_error = sys.exception()
    try:
        yield
    except Exception as error:
        cost = _failed_response_cost(error, enclosing_error)
        if cost is not None:
            # Proxies can synthesize zero on HTTP errors.
            record_usage(
                served_model=None,
                tokens=None,
                cost=cost,
                cost_source="http_error_header" if cost == 0 else "provider_header",
            )
        raise


def _fields(
    usage: Mapping[str, Any], *, responses: bool, primary_zero: bool
) -> dict[str, int]:
    prompt = "input_tokens" if responses else "prompt_tokens"
    completion = "output_tokens" if responses else "completion_tokens"
    prompt_details = usage.get(f"{prompt}_details")
    completion_details = usage.get(f"{completion}_details")
    prompt_details = prompt_details if isinstance(prompt_details, Mapping) else {}
    completion_details = (
        completion_details if isinstance(completion_details, Mapping) else {}
    )
    fields = {
        "cache_read_tokens": prompt_details.get("cached_tokens"),
        "cache_write_tokens": prompt_details.get(
            "cache_write_tokens", prompt_details.get("cache_creation_tokens")
        ),
        "reasoning_tokens": completion_details.get("reasoning_tokens"),
    }
    return {
        name: value
        for name, value in {
            "prompt_tokens": usage.get(prompt),
            "completion_tokens": usage.get(completion),
            **fields,
        }.items()
        if type(value) is int and value >= (0 if primary_zero or name in fields else 1)
    }


def _body_cost(usage: Mapping[str, Any]) -> float | None:
    amount = reported_usage_cost(usage)
    return amount if amount is not None and amount > 0 else None


def _responses_usage(
    response: ResponsesAPIResponse,
    usage: object,
    *,
    wire_response_id: str | None = None,
) -> ResponsesUsageObservation:
    source: BodyCostSource = "raw_responses_usage"
    ambiguous = is_ambiguous_responses_cost(usage)
    if isinstance(usage, ResponseAPIUsage):
        source = "parsed_responses_usage"
        usage = usage.model_dump(exclude_unset=True)
    fields = usage if isinstance(usage, Mapping) else {}
    value = usage_cost_value(fields)
    cost = reported_cost(value)
    wire_cost: RawTerminalCost | None = None
    if wire_response_id is not None and isinstance(value, (bool, int, float, str)):
        if isinstance(value, bool) or cost == 1:
            wire_cost = {"response_id": wire_response_id, "value": value}
            if isinstance(value, str):
                try:
                    ambiguous = Decimal(value) != 1
                except InvalidOperation:
                    ambiguous = True
    return ResponsesUsageObservation(
        response,
        response.id,
        _fields(fields, responses=True, primary_zero=True),
        cost,
        source,
        ambiguous,
        wire_cost,
    )


def _matches_wire_id(wire_id: str, response_id: str) -> bool:
    if wire_id == response_id:
        return True
    if not response_id.startswith("resp_"):
        return False
    encoded = response_id.removeprefix("resp_")
    try:
        decoded = b64decode(encoded, validate=True)
        parts = decoded.decode().split(";", 2)
    except ValueError:
        return False
    return (
        len(parts) == 3
        and parts[0].startswith("litellm:custom_llm_provider:")
        and parts[1].startswith("model_id:")
        and parts[2] == f"response_id:{wire_id}"
        and b64encode(decoded).decode() == encoded
    )


def responses_stream_usage(
    data: str, response: ResponsesAPIResponse
) -> ResponsesUsageObservation | None:
    try:
        event = json.loads(data)
    except ValueError:
        return None
    if not isinstance(event, dict) or event.get("type") != "response.completed":
        return None
    body = event.get("response")
    if (
        not isinstance(body, dict)
        or not isinstance(wire_id := body.get("id"), str)
        or not wire_id
        or not isinstance(response.id, str)
        or not _matches_wire_id(wire_id, response.id)
    ):
        return None
    return _responses_usage(response, body.get("usage"), wire_response_id=wire_id)


def observe_chat_usage(kwargs: dict[str, Any]) -> dict[str, Any]:
    attempt = active_usage_attempt()
    if attempt is None or attempt.streaming or not attempt.openai_adapter:
        return kwargs
    attempt_id = attempt.id
    logger_fn = kwargs.get("logger_fn")

    def observe(details: dict[str, Any]) -> None:
        # LiteLLM initializes absent Chat counters to zero after this callback.
        current = active_usage_attempt()
        if (
            current is not None
            and current.id == attempt_id
            and details.get("log_event_type") == "post_api_call"
        ):
            body = details.get("original_response")
            if isinstance(body, str):
                try:
                    body = json.loads(body)
                except ValueError:
                    body = None
            if isinstance(body, Mapping) and body.get("object") == "chat.completion":
                response_id = body.get("id")
                if isinstance(response_id, str) and response_id:
                    usage = body.get("usage")
                    usage = usage if isinstance(usage, Mapping) else {}
                    current.usage_observation = UsageObservation(
                        response_id,
                        _fields(usage, responses=False, primary_zero=True),
                        _body_cost(usage),
                    )
        if callable(logger_fn):
            logger_fn(details)

    return {**kwargs, "logger_fn": observe}


def observe_chat_stream(stream: object, *, collect_usage: bool = True) -> None:
    attempt = active_usage_attempt()
    if attempt is None or not isinstance(stream, CustomStreamWrapper):
        return
    attempt.header_cost_observed, attempt.header_cost = _header_cost(stream)
    if (
        not collect_usage
        or not attempt.openai_adapter
        or type(stream) is not CustomStreamWrapper
        or stream.custom_llm_provider != "openai"
    ):
        return
    tokens = {}
    cost = None
    # LiteLLM appends synthesized usage to the yielded stream, outside chunks.
    for chunk in stream.chunks:
        if not isinstance(chunk, ModelResponseStream):
            continue
        usage = chunk.model_dump(include={"usage"}, exclude_unset=True).get("usage")
        if isinstance(usage, Mapping):
            tokens.update(_fields(usage, responses=False, primary_zero=False))
            if (amount := _body_cost(usage)) is not None:
                cost = amount
    attempt.usage_observation = UsageObservation(None, tokens, cost)


def record_response_usage(
    response: ModelResponse | ResponsesAPIResponse,
    estimated_cost: float | None,
    estimate_source: str | None,
    *,
    estimate_responses: Callable[[ResponsesAPIResponse], tuple[float, str] | None],
) -> None:
    attempt = active_usage_attempt()
    if attempt is None:
        return
    if isinstance(response, ResponsesAPIResponse):
        _record_responses_usage(
            attempt, response, estimated_cost, estimate_source, estimate_responses
        )
        return
    observation = attempt.usage_observation
    tokens: dict[str, int] = {}
    cost = attempt.header_cost
    if not attempt.header_cost_observed:
        _, cost = _header_cost(response)
    source = "provider_header" if cost is not None else None
    if observation is not None and observation.response_id in (None, response.id):
        tokens = observation.tokens
        if cost is None and observation.cost is not None:
            cost, source = observation.cost, "provider_usage"
    if (
        cost is None
        and estimated_cost is not None
        and estimate_source in _ESTIMATE_SOURCES
        and _PRIMARY_TOKENS <= tokens.keys()
    ):
        cost, source = estimated_cost, estimate_source
    record_usage(
        served_model=response.model if isinstance(response.model, str) else None,
        tokens=tokens or None,
        cost=cost,
        cost_source=source,
    )


def _record_responses_usage(
    attempt: Attempt,
    response: ResponsesAPIResponse,
    estimated_cost: float | None,
    estimate_source: str | None,
    estimate_responses: Callable[[ResponsesAPIResponse], tuple[float, str] | None],
) -> None:
    observation = attempt.responses_usage
    header = attempt.header_cost
    if attempt.responses_stream:
        if observation is not None and not observation.matches(response, response.id):
            observation = None
    else:
        _, header = _header_cost(response)
        if (
            attempt.openai_adapter
            and "headers" in response._hidden_params
            and not response._hidden_params.get("provider_response_model")
        ):
            observation = _responses_usage(response, response.usage)

    tokens = observation.tokens if observation is not None else {}
    body = observation.cost if observation is not None else None
    ambiguous = header is None and observation is not None and observation.ambiguous
    complete_usage = _PRIMARY_TOKENS <= tokens.keys()
    estimate = None
    if complete_usage and estimated_cost is not None:
        if estimate_source in _ESTIMATE_SOURCES:
            estimate = (estimated_cost, estimate_source)
        else:
            estimate = estimate_responses(response_without_usage_cost(response))

    cost, source = header, "provider_header" if header is not None else None
    origin: (
        Literal[
            "raw_responses_stream_usage",
            "raw_responses_usage",
            "strict_responses_usage",
        ]
        | None
    ) = None
    if header is None and not ambiguous:
        if observation is not None and body is not None and body > 0:
            cost, source = body, "provider_usage"
            if body == 1:
                if observation.raw_terminal_cost is not None:
                    origin = "raw_responses_stream_usage"
                elif observation.cost_source == "parsed_responses_usage":
                    origin = "strict_responses_usage"
                else:
                    origin = "raw_responses_usage"
        elif estimate is not None:
            cost, source = estimate
    record_usage(
        served_model=response.model if isinstance(response.model, str) else None,
        tokens=tokens or None,
        cost=cost,
        cost_source=source,
        cost_origin=origin,
        cost_status="ambiguous_responses_usage" if ambiguous else None,
        usage_status=None if complete_usage else "usage_missing",
        observed_body_cost=body,
        body_cost_source=observation.cost_source if observation is not None else None,
        observed_header_cost=header,
        estimated_cost=estimate[0] if estimate is not None else None,
        cost_estimate_source=estimate[1] if estimate is not None else None,
    )
