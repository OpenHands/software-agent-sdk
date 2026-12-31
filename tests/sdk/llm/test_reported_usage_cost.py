"""Provider-reported charges must reach SDK metrics even for unknown aliases."""

import logging

import pytest
from litellm import stream_chunk_builder
from litellm.types.llms.openai import ResponseAPIUsage, ResponsesAPIResponse
from litellm.types.utils import (
    Delta,
    ModelResponse,
    ModelResponseStream,
    StreamingChoices,
    Usage,
)

from openhands.sdk.llm.utils.litellm_provider import LLMProvider
from openhands.sdk.llm.utils.metrics import Metrics
from openhands.sdk.llm.utils.telemetry import Telemetry


@pytest.mark.parametrize("alias", ["gpt-luna", "cost-auto"])
@pytest.mark.parametrize("streaming", [False, True])
def test_reported_usage_cost_reaches_metrics(alias, streaming):
    cost = 0.04
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 10,
        "total_tokens": 110,
        "cost": cost,
    }
    if streaming:
        chunks = [
            ModelResponseStream(
                id="synthetic",
                model=alias,
                choices=[
                    StreamingChoices(
                        index=0,
                        delta=Delta(role="assistant", content="ok"),
                        finish_reason=None,
                    )
                ],
            ),
            ModelResponseStream(
                id="synthetic",
                model=alias,
                choices=[
                    StreamingChoices(index=0, delta=Delta(), finish_reason="stop")
                ],
            ),
            ModelResponseStream(id="synthetic", model=alias, choices=[], usage=usage),
        ]
        response = stream_chunk_builder(
            chunks, messages=[{"role": "user", "content": "synthetic"}]
        )
        assert isinstance(response, ModelResponse)
    else:
        response = ModelResponse(id="synthetic", model=alias, choices=[], usage=usage)

    telemetry = Telemetry(model_name=alias, metrics=Metrics())
    provider = LLMProvider(model=alias, name="openai", api_base=None)
    assert telemetry._compute_cost(response, provider_info=provider) == cost
    metrics = telemetry.on_response(response, provider_info=provider)
    assert metrics.accumulated_cost == cost
    assert len(metrics.costs) == 1  # Count this reported charge exactly once.
    assert metrics.token_usages[0].prompt_tokens == 100


@pytest.mark.parametrize("header", ["0", "0.09"])
def test_authoritative_header_precedes_usage_cost(header):
    response = ModelResponse(model="cost-auto", choices=[], usage={"cost": 0.04})
    response._hidden_params["additional_headers"] = {
        "llm_provider-x-litellm-response-cost": header
    }
    telemetry = Telemetry(model_name="cost-auto", metrics=Metrics())
    metrics = telemetry.on_response(response)
    assert metrics.accumulated_cost == float(header)
    assert len(metrics.costs) == 1


@pytest.mark.parametrize("header", ["", "$0.04", "bad", "nan", "inf", "-0.1", None])
def test_invalid_header_falls_back_to_reported_usage(header, caplog):
    response = ModelResponse(model="cost-auto", choices=[], usage={"cost": 0.04})
    response._hidden_params["additional_headers"] = {
        "llm_provider-x-litellm-response-cost": header
    }
    telemetry = Telemetry(model_name="cost-auto", metrics=Metrics())
    with caplog.at_level(logging.DEBUG, logger="openhands.sdk.llm.utils.telemetry"):
        assert telemetry._compute_cost(response) == 0.04
    assert "Failed to get cost from LiteLLM headers:" in caplog.text


@pytest.mark.parametrize(
    ("wire_header", "hidden_header", "cost"),
    [(None, None, 0.23), (None, "nan", 0.04), ("inf", "0.19", 0.04), ("0", "0.19", 0)],
)
def test_chat_cost_uses_first_present_header(wire_header, hidden_header, cost):
    response = ModelResponse(model="cost-auto", choices=[], usage={"cost": 0.04})
    if wire_header is not None:
        response._response_headers = {"X-LiteLLM-Response-Cost": wire_header}
    if hidden_header is not None:
        response._hidden_params["headers"] = {"x-litellm-response-cost": hidden_header}
    response._hidden_params["additional_headers"] = {
        "llm_provider-x-litellm-response-cost": "0.23"
    }
    metrics = Telemetry(model_name="cost-auto", metrics=Metrics()).on_response(response)
    assert [entry.cost for entry in metrics.costs] == [cost]


@pytest.mark.parametrize("invalid_estimate", [float("nan"), float("inf")])
def test_nonfinite_estimate_does_not_poison_next_metrics_update(
    monkeypatch, invalid_estimate
):
    estimates = iter([invalid_estimate, 0.02])
    monkeypatch.setattr(
        "openhands.sdk.llm.utils.telemetry.litellm_completion_cost",
        lambda **_: next(estimates),
    )
    response = ModelResponse(
        model="gpt-4o",
        choices=[],
        usage={"prompt_tokens": 100, "completion_tokens": 10},
    )
    telemetry = Telemetry(model_name="gpt-4o", metrics=Metrics())
    first = telemetry.on_response(response)
    second = telemetry.on_response(response)
    assert not first.costs
    assert [entry.cost for entry in second.costs] == [0.02]
    assert second.accumulated_cost == 0.02
    assert [usage.prompt_tokens for usage in second.token_usages] == [100, 100]


@pytest.mark.parametrize("cost", [0.0, -0.1, float("nan"), float("inf"), None])
def test_invalid_or_absent_usage_cost_stays_unavailable(cost):
    response = ModelResponse(model="cost-auto", choices=[], usage={"cost": cost})
    telemetry = Telemetry(model_name="cost-auto", metrics=Metrics())
    provider = LLMProvider(model="cost-auto", name="openai", api_base=None)
    with pytest.warns(UserWarning, match="Cost calculation failed"):
        assert telemetry._compute_cost(response, provider_info=provider) is None
    with pytest.warns(UserWarning, match="Cost calculation failed"):
        metrics = telemetry.on_response(response, provider_info=provider)
    assert metrics.accumulated_cost == 0.0
    assert not metrics.costs


def test_explicit_token_rates_override_usage_cost():
    response = ModelResponse(
        model="gpt-4o",
        choices=[],
        usage={"prompt_tokens": 100, "completion_tokens": 10, "cost": 0.04},
    )
    telemetry = Telemetry(
        model_name="gpt-4o",
        metrics=Metrics(),
        input_cost_per_token=0.001,
        output_cost_per_token=0.002,
    )
    assert telemetry._compute_cost(response) == pytest.approx(0.12)


def test_zero_usage_cost_preserves_known_model_pricing():
    telemetry = Telemetry(model_name="gpt-4o", metrics=Metrics())
    tokens = {"prompt_tokens": 100, "completion_tokens": 10}
    without_reported_cost = ModelResponse(model="gpt-4o", choices=[], usage=tokens)
    expected = telemetry._compute_cost(without_reported_cost)
    assert expected is not None and expected > 0
    with_placeholder_zero = ModelResponse(
        model="gpt-4o", choices=[], usage={**tokens, "cost": 0.0}
    )
    assert telemetry._compute_cost(with_placeholder_zero) == expected


def test_responses_api_reported_cost():
    cost = 0.04
    response = ResponsesAPIResponse(
        id="responses-cost",
        status="completed",
        created_at=1,
        output=[],
        usage=ResponseAPIUsage(
            input_tokens=100, output_tokens=10, total_tokens=110, cost=cost
        ),
    )
    telemetry = Telemetry(model_name="cost-auto", metrics=Metrics())
    metrics = telemetry.on_response(response)
    assert metrics.accumulated_cost == cost
    assert len(metrics.costs) == 1


def test_unverified_responses_unit_cost_is_kept_and_valued_without_it(
    monkeypatch,
):
    monkeypatch.setattr(
        "openhands.sdk.llm.utils.provider_usage.responses_usage_preserves_cost_type",
        lambda: False,
    )
    response = ResponsesAPIResponse(
        id="responses-cost",
        created_at=1,
        output=[],
        usage=ResponseAPIUsage(
            input_tokens=100, output_tokens=10, total_tokens=110, cost=1.0
        ),
    )
    headers = {"x-litellm-response-cost": "invalid"}
    hidden = {"headers": headers, "response_cost": 1.0}
    response._hidden_params = hidden

    def price(*, completion_response, **_):
        assert completion_response.usage.cost is None
        assert completion_response.usage.input_tokens == 100
        assert completion_response.usage.output_tokens == 10
        assert "headers" not in completion_response._hidden_params
        assert "response_cost" not in completion_response._hidden_params
        completion_response._hidden_params["estimated"] = True
        completion_response.usage.cost = 0.02
        return 0.02

    monkeypatch.setattr(
        "openhands.sdk.llm.utils.telemetry.litellm_completion_cost", price
    )
    telemetry = Telemetry(model_name="cost-auto", metrics=Metrics())
    assert [entry.cost for entry in telemetry.on_response(response).costs] == [1.0]
    assert response.usage is not None and response.usage.cost == 1.0
    assert response._hidden_params == hidden
    assert hidden == {"headers": headers, "response_cost": 1.0}


@pytest.mark.parametrize("header", [None, "0", "0.09"])
def test_missing_or_valid_header_does_not_log_rejection(header, caplog):
    response = ModelResponse(model="cost-auto", choices=[], usage={"cost": 0.04})
    if header is not None:
        response._hidden_params["additional_headers"] = {
            "llm_provider-x-litellm-response-cost": header
        }
    telemetry = Telemetry(model_name="cost-auto", metrics=Metrics())
    with caplog.at_level(logging.DEBUG, logger="openhands.sdk.llm.utils.telemetry"):
        assert telemetry._compute_cost(response) == (
            0.04 if header is None else float(header)
        )
    assert "Failed to get cost from LiteLLM headers:" not in caplog.text


def test_positive_usage_cost_does_not_serialize_usage(monkeypatch):
    response = ModelResponse(model="cost-auto", choices=[], usage={"cost": 0.04})

    def unexpected_serialization(*args, **kwargs):
        raise AssertionError("Reading reported cost must not serialize Usage")

    monkeypatch.setattr(Usage, "model_dump", unexpected_serialization)
    telemetry = Telemetry(model_name="cost-auto", metrics=Metrics())
    assert telemetry._compute_cost(response) == 0.04


def test_deleted_optional_cost_falls_back_to_model_pricing():
    usage = Usage(prompt_tokens=100, completion_tokens=10)
    # LiteLLM deletes optional fields that were not supplied.
    with pytest.raises(AttributeError):
        _ = usage.cost
    response = ModelResponse(model="gpt-4o", choices=[], usage=usage)
    telemetry = Telemetry(model_name="gpt-4o", metrics=Metrics())
    cost = telemetry._compute_cost(response)
    assert cost is not None and cost > 0
