import math
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from litellm.types.llms.openai import ResponsesAPIResponse
from litellm.types.utils import ModelResponse


_COST_HEADER = "x-litellm-response-cost"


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
