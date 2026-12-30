"""Tests for the Anthropic prompt-caching diagnostic warning."""

from unittest.mock import patch

from openhands.sdk.llm import LLM


def _cache_warnings(mock_warning):
    return [
        call
        for call in mock_warning.call_args_list
        if "not recognized as prompt-cache capable" in str(call.args[0])
    ]


def test_warns_for_unrecognized_anthropic_model():
    with patch("openhands.sdk.llm.llm.logger.warning") as mock_warning:
        llm = LLM(model="anthropic/experimental-model-9", api_key="sk-test")

    warnings = _cache_warnings(mock_warning)
    assert len(warnings) == 1
    assert "anthropic/experimental-model-9" in str(warnings[0].args)
    assert llm.is_caching_prompt_active() is False


def test_warning_is_not_repeated_for_same_instance():
    with patch("openhands.sdk.llm.llm.logger.warning") as mock_warning:
        llm = LLM(model="anthropic/experimental-model-9", api_key="sk-test")
        llm._warn_if_anthropic_prompt_caching_unavailable()
        llm._warn_if_anthropic_prompt_caching_unavailable()

    assert len(_cache_warnings(mock_warning)) == 1


def test_no_warning_for_non_anthropic_model():
    with patch("openhands.sdk.llm.llm.logger.warning") as mock_warning:
        LLM(model="openai/some-unknown-model", api_key="sk-test")

    assert _cache_warnings(mock_warning) == []


def test_no_warning_when_caching_prompt_disabled():
    with patch("openhands.sdk.llm.llm.logger.warning") as mock_warning:
        LLM(
            model="anthropic/experimental-model-9",
            api_key="sk-test",
            caching_prompt=False,
        )

    assert _cache_warnings(mock_warning) == []
