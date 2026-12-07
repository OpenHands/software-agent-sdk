import math
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from functools import cache
from typing import Any

from litellm.types.llms.openai import ResponseAPIUsage, ResponsesAPIResponse
from litellm.types.utils import ModelResponse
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


def _usage_cost_value(usage: Mapping[str, object]) -> object:
    value = usage.get("cost")
    return value.get("total_cost") if isinstance(value, Mapping) else value


def reported_usage_cost(usage: Mapping[str, object]) -> float | None:
    return reported_cost(_usage_cost_value(usage))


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
        # LiteLLM normalizes JSON true and a numeric one to the same float.
        return isinstance(usage.cost, bool) or (
            usage.cost == 1.0 and not responses_usage_preserves_cost_type()
        )
    if isinstance(usage, Mapping):
        return isinstance(_usage_cost_value(usage), bool)
    return False


def response_without_usage_cost(response: ResponsesAPIResponse) -> ResponsesAPIResponse:
    usage: object = response.usage
    if isinstance(usage, ResponseAPIUsage):
        usage = usage.model_copy(update={"cost": None})
    elif isinstance(usage, Mapping):
        usage = {key: value for key, value in usage.items() if key != "cost"}
    result = response.model_copy(update={"usage": usage})
    result._hidden_params = {
        key: value
        for key, value in (response._hidden_params or {}).items()
        if key not in {"headers", "additional_headers", "response_cost"}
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


def json_safe_usage(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: json_safe_usage(item) for key, item in value.items()}
    if isinstance(value, list):
        return [json_safe_usage(item) for item in value]
    return None if isinstance(value, float) and not math.isfinite(value) else value
