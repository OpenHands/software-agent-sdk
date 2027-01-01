"""Copy runtime telemetry created by the SDK's default LLM session."""

from openhands.sdk.settings.model import OpenHandsAgentSettings


def test_telemetry_deep_copy() -> None:
    telemetry = OpenHandsAgentSettings().llm.telemetry

    copied = telemetry.model_copy(deep=True)

    assert copied.model_name == telemetry.model_name
    assert copied.metrics is not telemetry.metrics


def test_llm_deep_copy_with_telemetry() -> None:
    llm = OpenHandsAgentSettings().llm

    copied = llm.model_copy(deep=True)

    assert copied.telemetry is not llm.telemetry
    assert copied.telemetry.metrics is copied.metrics
    assert copied.metrics is not llm.metrics
