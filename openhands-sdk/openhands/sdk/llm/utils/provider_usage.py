import math
from base64 import b64decode, b64encode
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from functools import cache
from typing import Any, Literal, TypedDict

from litellm.types.llms.openai import ResponseAPIUsage, ResponsesAPIResponse
from litellm.types.utils import ModelResponse, Usage
from pydantic import ValidationError


_COST_HEADER = "x-litellm-response-cost"
AMBIGUOUS_RESPONSES_USAGE = "ambiguous_responses_usage"


@dataclass(frozen=True, slots=True)
class ObservedCostHeader:
    cost: float | None


def reported_cost(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        cost = float(value)
    except (ValueError, OverflowError):
        return None
    return cost if math.isfinite(cost) and cost >= 0 else None


def usage_cost_value(usage: Mapping[str, object]) -> object:
    value = usage.get("cost")
    return value.get("total_cost") if isinstance(value, Mapping) else value


def reported_usage_cost(usage: Mapping[str, object]) -> float | None:
    return reported_cost(usage_cost_value(usage))


@cache
def responses_usage_preserves_cost_type() -> bool:
    tokens = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    try:
        numeric = ResponseAPIUsage.model_validate({**tokens, "cost": 1.0})
        if reported_cost(numeric.cost) != 1.0:
            return False
    except ValidationError:
        return False
    for boolean in (True, {"total_cost": True}):
        with suppress(ValidationError):
            parsed = ResponseAPIUsage.model_validate({**tokens, "cost": boolean})
            if reported_cost(parsed.cost) is not None:
                return False
    return True


def is_ambiguous_responses_cost(usage: object) -> bool:
    if isinstance(usage, ResponseAPIUsage):
        return usage.cost is True or is_unverified_responses_unit_cost(usage)
    if isinstance(usage, Mapping):
        return usage_cost_value(usage) is True
    return False


def is_unverified_responses_unit_cost(usage: object) -> bool:
    # LiteLLM normalizes JSON true and a numeric one to the same float.
    return (
        isinstance(usage, ResponseAPIUsage)
        and not isinstance(usage.cost, bool)
        and usage.cost == 1.0
        and not responses_usage_preserves_cost_type()
    )


# Hidden params through which LiteLLM carries a reported or computed charge.
# LiteLLM 1.109+ bills ``usage.cost`` (zero included) and its upstream copy
# ``upstream_usage_cost`` ahead of the price map, so a response priced from
# tokens must not carry them.
_HIDDEN_COST_PARAMS = frozenset(
    {"headers", "additional_headers", "response_cost", "upstream_usage_cost"}
)


def _usage(response: ModelResponse | ResponsesAPIResponse) -> object:
    # ``ModelResponse`` keeps ``usage`` in its extra mapping, not its fields.
    if isinstance(response, ResponsesAPIResponse):
        return response.usage
    return (response.model_extra or {}).get("usage")


def _usage_cost(usage: object) -> object:
    if isinstance(usage, Mapping):
        return usage.get("cost")
    if isinstance(usage, (Usage, ResponseAPIUsage)):
        # LiteLLM deletes absent optional Usage attributes after construction.
        try:
            return usage.cost
        except AttributeError:
            return None
    return None


def carries_reported_charge(response: ModelResponse | ResponsesAPIResponse) -> bool:
    """Whether LiteLLM would bill ``response`` from a reported charge."""
    if _usage_cost(_usage(response)) is not None:
        return True
    try:
        hidden = response._hidden_params or {}
    except AttributeError:  # a response without LiteLLM's private state
        return False
    return any(
        hidden.get(key) is not None for key in ("response_cost", "upstream_usage_cost")
    )


def response_without_usage_cost[R: ModelResponse | ResponsesAPIResponse](
    response: R,
) -> R:
    """Return a copy of ``response`` that LiteLLM can only price from tokens."""
    usage = _usage(response)
    if isinstance(usage, Mapping):
        usage = {key: value for key, value in usage.items() if key != "cost"}
    elif (
        isinstance(usage, (Usage, ResponseAPIUsage)) and _usage_cost(usage) is not None
    ):
        usage = usage.model_copy(update={"cost": None})
    result = response.model_copy(update={"usage": usage})
    result._hidden_params = {
        key: value
        for key, value in (response._hidden_params or {}).items()
        if key not in _HIDDEN_COST_PARAMS
    }
    return result


def observed_cost_header(
    headers: object, *, name: str = _COST_HEADER
) -> ObservedCostHeader | None:
    if isinstance(headers, Mapping):
        for key, value in headers.items():
            if isinstance(key, str) and key.lower() == name:
                return ObservedCostHeader(reported_cost(value))
    return None


def response_cost_header(
    response: ModelResponse | ResponsesAPIResponse,
) -> ObservedCostHeader | None:
    if isinstance(response, ModelResponse):
        with suppress(AttributeError):
            if (header := observed_cost_header(response._response_headers)) is not None:
                return header
    try:
        hidden = response._hidden_params
    except AttributeError:
        return None
    if not isinstance(hidden, Mapping):
        return None
    return observed_cost_header(hidden.get("headers")) or observed_cost_header(
        hidden.get("additional_headers"), name=f"llm_provider-{_COST_HEADER}"
    )


BodyCostSource = Literal["raw_responses_usage", "parsed_responses_usage"]


class RawTerminalCost(TypedDict):
    response_id: str
    value: bool | int | float | str


@dataclass(frozen=True, slots=True)
class ProviderUsage:
    """Preserve provider observations before SDK estimates and default values."""

    response_id: str | None = None
    model: str | None = None
    tokens: dict[str, int] | None = None
    cost: float | None = None
    source: str | None = None
    stream_id_conflict: bool = False
    stream_model_conflict: bool = False
    stream_usage_conflict: bool = False


@dataclass(frozen=True)
class ResponsesUsageObservation:
    response: object
    response_id: str
    tokens: dict[str, int]
    cost: float | None
    cost_source: BodyCostSource
    ambiguous: bool
    raw_terminal_cost: RawTerminalCost | None
    wire_response_id: str | None = None
    wire_model: str | None = None
    has_usage: bool = True

    def reported(self) -> ProviderUsage:
        return ProviderUsage(
            response_id=self.wire_response_id,
            model=self.wire_model,
            tokens=self.tokens if self.has_usage else None,
            cost=self.cost,
            source=self.cost_source if self.has_usage else None,
        )

    def matches(self, response: object, response_id: object) -> bool:
        return self.response is response and self.response_id == response_id


def reported_token_fields(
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


def observe_responses_usage(
    response: ResponsesAPIResponse | None,
    usage: object,
    *,
    wire_response_id: str | None = None,
    wire_model: object = None,
    collect_tokens: bool = True,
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
            if collect_tokens:
                wire_cost = {"response_id": wire_response_id, "value": value}
            if isinstance(value, str):
                try:
                    ambiguous = Decimal(value) != 1
                except InvalidOperation:
                    ambiguous = True
    response_id = response.id if response is not None else wire_response_id
    assert response_id is not None
    return ResponsesUsageObservation(
        response,
        response_id,
        reported_token_fields(fields, responses=True, primary_zero=True)
        if collect_tokens
        else {},
        cost,
        source,
        ambiguous,
        wire_cost,
        wire_response_id=wire_response_id,
        wire_model=wire_model if isinstance(wire_model, str) and wire_model else None,
        has_usage=collect_tokens and isinstance(usage, Mapping),
    )


def matches_responses_wire_id(wire_id: str, response_id: str) -> bool:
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
    event: Mapping[str, object], *, collect_tokens: bool
) -> ResponsesUsageObservation | None:
    if event.get("type") != "response.completed":
        return None
    body = event.get("response")
    if (
        not isinstance(body, dict)
        or not isinstance(wire_id := body.get("id"), str)
        or not wire_id
    ):
        return None
    return observe_responses_usage(
        None,
        body.get("usage"),
        wire_response_id=wire_id,
        wire_model=body.get("model"),
        collect_tokens=collect_tokens,
    )


def responses_buffered_usage(
    body: object, *, collect_tokens: bool
) -> ResponsesUsageObservation | None:
    if (
        not isinstance(body, dict)
        or body.get("object") != "response"
        or not isinstance(wire_id := body.get("id"), str)
        or not wire_id
    ):
        return None
    return observe_responses_usage(
        None,
        body.get("usage"),
        wire_response_id=wire_id,
        wire_model=body.get("model"),
        collect_tokens=collect_tokens,
    )


def json_safe_usage(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: json_safe_usage(item) for key, item in value.items()}
    if isinstance(value, list):
        return [json_safe_usage(item) for item in value]
    return None if isinstance(value, float) and not math.isfinite(value) else value
