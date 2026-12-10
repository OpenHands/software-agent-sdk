"""Tests for the log_completions_to_file / completion_logging_enabled names and
loading of payloads that still use the removed log_completions / log_enabled keys.
"""

import contextlib
import json

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from openhands.sdk import Message, TextContent
from openhands.sdk.llm import LLM
from openhands.sdk.llm.utils.metrics import Metrics
from openhands.sdk.llm.utils.telemetry import Telemetry
from openhands.sdk.settings import OpenHandsAgentSettings
from tests.conftest import create_mock_litellm_response


@pytest.fixture(autouse=True)
def disable_observability(monkeypatch):
    monkeypatch.setattr(
        "openhands.sdk.observability.laminar.should_enable_observability", lambda: False
    )


def _llm(**kwargs) -> LLM:
    return LLM(model="gpt-4o", usage_id="test", **kwargs)


def test_canonical_name_defaults_false():
    assert _llm().log_completions_to_file is False
    assert Telemetry(metrics=Metrics(model_name="test")).completion_logging_enabled is (
        False
    )


def test_canonical_name_only():
    assert _llm(log_completions_to_file=True).log_completions_to_file is True


def test_serialization_omits_removed_keys():
    dumped = _llm(log_completions_to_file=True).model_dump(mode="json")
    assert dumped["log_completions_to_file"] is True
    assert "log_completions" not in dumped
    telemetry = Telemetry(
        metrics=Metrics(model_name="test"), completion_logging_enabled=True
    )
    assert "log_enabled" not in telemetry.model_dump(mode="json")


@pytest.mark.parametrize("value", [True, False, "true", "false", 1, 0])
def test_llm_old_log_completions_key_maps_to_new_field(value):
    expected = value in (True, "true", 1)
    llm = LLM.model_validate(
        {"model": "gpt-4o", "usage_id": "t", "log_completions": value}
    )
    assert llm.log_completions_to_file is expected
    assert llm.telemetry.completion_logging_enabled is expected
    assert "log_completions" not in llm.model_dump()


def test_llm_old_key_never_overrides_new_field():
    llm = LLM.model_validate(
        {
            "model": "gpt-4o",
            "usage_id": "t",
            "log_completions": True,
            "log_completions_to_file": False,
        }
    )
    assert llm.log_completions_to_file is False


def test_llm_from_persisted_old_payload():
    saved = {"model": "gpt-4o", "usage_id": "t", "log_completions": True}
    assert LLM.from_persisted(saved).log_completions_to_file is True


def test_persisted_round_trip_uses_only_new_key():
    llm = _llm(log_completions_to_file=True)
    saved = json.loads(json.dumps(llm.to_persisted()))
    assert saved["log_completions_to_file"] is True
    assert "log_completions" not in saved
    assert LLM.from_persisted(saved).log_completions_to_file is True


def test_old_llm_key_loads_inside_agent_settings():
    settings = OpenHandsAgentSettings.model_validate(
        {"llm": {"model": "gpt-4o", "log_completions": True}}
    )
    assert settings.llm.log_completions_to_file is True


def test_telemetry_old_log_enabled_key_maps_to_new_field():
    telemetry = Telemetry.model_validate(
        {
            "model_name": "gpt-4o",
            "log_enabled": True,
            "metrics": Metrics(model_name="x"),
        }
    )
    assert telemetry.completion_logging_enabled is True
    assert "log_enabled" not in telemetry.model_dump()


def test_telemetry_old_key_never_overrides_new_field():
    telemetry = Telemetry.model_validate(
        {
            "log_enabled": True,
            "completion_logging_enabled": False,
            "metrics": Metrics(model_name="x"),
        }
    )
    assert telemetry.completion_logging_enabled is False


@pytest.mark.parametrize("deep", [False, True])
def test_model_copy_with_new_name_updates_telemetry(deep: bool):
    llm = _llm()
    callback_calls: list[tuple[str, str]] = []
    llm.telemetry.set_log_completions_callback(
        lambda filename, data: callback_calls.append((filename, data))
    )
    copied = llm.model_copy(deep=deep, update={"log_completions_to_file": True})
    assert copied.log_completions_to_file is True
    assert copied.telemetry.completion_logging_enabled is True
    # Deep copies own independent metrics; both modes retain the callback.
    if deep:
        assert copied.telemetry.metrics is not llm.telemetry.metrics
    else:
        assert copied.telemetry.metrics is llm.telemetry.metrics
    copied.telemetry.on_request({})
    copied.telemetry.on_response(create_mock_litellm_response(content="COPIED_OK"))
    assert len(callback_calls) == 1
    assert "COPIED_OK" in callback_calls[0][1]
    assert llm.telemetry.completion_logging_enabled is False


def test_telemetry_callback_path_independent_of_tracing():
    """Completion logging via callback fires regardless of OTel tracing config."""
    calls: list[tuple[str, str]] = []
    telemetry = Telemetry(
        model_name="gpt-4o",
        completion_logging_enabled=True,
        metrics=Metrics(model_name="gpt-4o"),
    )
    telemetry.set_log_completions_callback(
        lambda filename, data: calls.append((filename, data))
    )
    telemetry.on_request(telemetry_ctx={})
    telemetry.on_response(create_mock_litellm_response(content="CALLBACK_OK"))
    assert len(calls) == 1
    assert "CALLBACK_OK" in calls[0][1]


def test_new_public_option_writes_completion_file(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "openhands.sdk.llm.llm.litellm_completion",
        lambda **kwargs: create_mock_litellm_response(content="RENAMED_FILE_OK"),
    )
    llm = _llm(log_completions_to_file=True, log_completions_folder=str(tmp_path))
    llm.completion(
        [
            Message(role="system", content=[TextContent(text="SYSTEM")]),
            Message(role="user", content=[TextContent(text="REQUEST")]),
        ]
    )
    files = list(tmp_path.iterdir())
    assert len(files) == 1
    assert "RENAMED_FILE_OK" in files[0].read_text()


def test_copied_telemetry_preserves_original_active_span(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer(__name__)

    @contextlib.contextmanager
    def call_span(name):
        with tracer.start_as_current_span(name) as span:
            yield span

    monkeypatch.setattr("openhands.sdk.observability.laminar.llm_call_span", call_span)
    original = Telemetry(metrics=Metrics(model_name="test"))
    try:
        original.on_request({})
        copied = original.model_copy(update={"completion_logging_enabled": False})
        copied.on_request({})
        copied.on_error(RuntimeError("synthetic copied request failure"))
        assert len(exporter.get_finished_spans()) == 1
        original.on_error(RuntimeError("synthetic original request failure"))
        assert len(exporter.get_finished_spans()) == 2
    finally:
        provider.shutdown()


@pytest.mark.parametrize("mode", ["validation", "serialization"])
@pytest.mark.parametrize(
    "model,canonical,legacy",
    [
        (LLM, "log_completions_to_file", "log_completions"),
        (Telemetry, "completion_logging_enabled", "log_enabled"),
    ],
)
def test_schemas_omit_removed_keys(model, canonical, legacy, mode):
    properties = model.model_json_schema(mode=mode)["properties"]
    assert properties[canonical]["type"] == "boolean"
    assert legacy not in properties
