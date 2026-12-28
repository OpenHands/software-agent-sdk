"""Capability-detection tests.

LiteLLM fetches ``model_prices_and_context_window.json`` from its upstream
``main`` branch at import time, so pinning litellm in ``uv.lock`` pins its code
but not its model database — and the SDK sets no override, in tests or in
production. These tests therefore run against data that changes without us.

Assert what the SDK owns: its override lists, its model-name normalization, and
that a routing wrapper does not change the answer. A bare capability value with
no SDK rule behind it is upstream's to change, and pinning one here fails the
day it does (#4877).
"""

from dataclasses import asdict

import pytest
from litellm import get_supported_openai_params

from openhands.sdk.llm.utils.model_features import (
    get_features,
    model_matches,
)
from openhands.sdk.llm.utils.model_info import get_litellm_model_info


@pytest.mark.parametrize(
    "name,pattern,expected",
    [
        ("gpt-4o", "gpt-4o", True),
        ("openai/gpt-4o", "gpt-4o", True),
        ("litellm_proxy/gpt-4o-mini", "gpt-4o", True),
        ("claude-3-7-sonnet-20250219", "claude-3-7-sonnet", True),
        ("o1-2024-12-17", "o1", True),
        ("grok-4-0709", "grok-4-0709", True),
        ("grok-4-0801", "grok-4-0709", False),
    ],
)
def test_model_matches(name, pattern, expected):
    assert model_matches(name, [pattern]) is expected


@pytest.mark.parametrize(
    "model,expected_reasoning",
    [
        ("o1-2024-12-17", True),
        ("o1", True),
        ("o3-mini", True),
        ("o3", True),
        # Anthropic Opus 4.5 (dash variant only)
        ("claude-opus-4-5", True),
        ("nova-2-lite", False),
        # Gemini 3 family
        ("gemini-3.1-pro-preview", True),
        ("gemini-3-flash-preview", True),
        # GPT-5 family
        ("gpt-5.2", True),
        ("gpt-5.4", True),
        ("gpt-4o", False),
        ("claude-3-5-sonnet", False),
        ("gemini-1.5-pro", False),
        # DeepSeek Reasoner
        ("deepseek/deepseek-reasoner", True),
        # LiteLLM >=1.105 forwards reasoning_effort to Moonshot reasoning models.
        ("moonshot/kimi-k2.5", True),
        ("moonshot/kimi-k2-thinking", False),
        ("litellm_proxy/moonshot/kimi-k2-thinking", False),
        # Eval LiteLLM proxy wrapper should not affect capability detection.
        ("litellm_proxy/gpt-5", True),
        ("litellm_proxy/claude-opus-4-5", True),
        ("litellm_proxy/gemini-3-flash-preview", True),
        ("claude-fable-5", True),
        ("anthropic/claude-fable-5", True),
        ("litellm_proxy/anthropic/claude-fable-5", True),
        ("kimi-k3", True),
        ("moonshot/kimi-k3", True),
        ("litellm_proxy/moonshot/kimi-k3", True),
        ("claude-opus-5", True),
        ("anthropic/claude-opus-5", True),
        ("litellm_proxy/anthropic/claude-opus-5", True),
        ("claude-opus-4-8", True),
        ("anthropic/claude-opus-4-8", True),
        ("bedrock/us.anthropic.claude-opus-4-8-v1:0", True),
        ("bedrock/eu.anthropic.claude-opus-4-8-v1:0", True),
        ("bedrock/apac.anthropic.claude-opus-4-8-v1:0", True),
        ("bedrock/global.anthropic.claude-opus-4-8-v1:0", True),
        # LiteLLM proxy with deployment path prefixes (prod/, dev/, staging/, test/)
        ("litellm_proxy/prod/claude-opus-4-5-20251101", True),
        ("litellm_proxy/dev/claude-opus-4-5", True),
        ("litellm_proxy/staging/gpt-5", True),
        ("litellm_proxy/test/o1", True),
        ("unknown-model", False),
        # LiteLLM >=1.105 says any model missing from its OpenAI catalog takes
        # reasoning_effort; fine-tunes and custom servers mostly do not.
        ("openai/gpt-4o", False),
        ("ft:gpt-4o-2024-08-06", False),
        ("openai/ft:gpt-4o-2024-08-06:acme::AbC123", False),
        ("openai/ft:o4-mini-2025-04-16:acme::AbC123", True),
        ("openai/Qwen/Qwen3-Coder-30B-A3B-Instruct", False),
        ("openai/gpt-5-custom-deployment", True),
        # The kimi-k3 override applies to every host, not only Moonshot.
        ("deepinfra/moonshotai/Kimi-K3", True),
        ("litellm_proxy/deepinfra/moonshotai/Kimi-K3", True),
        ("perplexity/perplexity/kimi-k3", True),
    ],
)
def test_reasoning_effort_support(model, expected_reasoning):
    features = get_features(model)
    assert features.supports_reasoning_effort == expected_reasoning


@pytest.mark.parametrize(
    "model",
    [
        "openrouter/moonshotai/kimi-k2.5",
        "openrouter/moonshotai/kimi-k2-thinking",
        "openrouter/deepseek/deepseek-r1",
        "openrouter/anthropic/claude-opus-4.5",
        "openrouter/openai/gpt-5",
    ],
)
def test_openrouter_reasoning_effort_follows_supported_params(model):
    supported_params = get_supported_openai_params(model=model) or []
    expected = "reasoning_effort" in supported_params

    assert get_features(model).supports_reasoning_effort == expected
    assert get_features(f"litellm_proxy/{model}").supports_reasoning_effort == expected


@pytest.mark.parametrize(
    "model,expected_extended_thinking",
    [
        # Anthropic extended thinking models
        ("claude-sonnet-4-5", True),
        ("claude-sonnet-4-6", True),
        ("claude-haiku-4-5", True),
        # Provider prefixed variants
        ("anthropic/claude-sonnet-4-5", True),
        ("anthropic/claude-sonnet-4-6", True),
        ("anthropic/claude-haiku-4-5", True),
        # Claude Sonnet 5.5 uses adaptive thinking, not manual extended thinking.
        ("claude-sonnet-5-5", False),
        ("anthropic/claude-sonnet-5-5", False),
        # Models that don't support extended thinking
        ("claude-3-7-sonnet", False),
        ("claude-sonnet-4", False),
        ("claude-opus-4-5", False),
        ("claude-opus-4-6", False),
        ("gpt-4o", False),
        ("o1", False),
        ("unknown-model", False),
    ],
)
def test_extended_thinking_support(model, expected_extended_thinking):
    """Test that extended thinking models are correctly identified."""
    features = get_features(model)
    assert features.supports_extended_thinking == expected_extended_thinking


@pytest.mark.parametrize(
    "model,thinking_mode,prompt_cache",
    [
        ("openrouter/anthropic/claude-sonnet-4.6", "manual", True),
        ("openrouter/anthropic/claude-haiku-4.5", "manual", True),
        ("openrouter/anthropic/claude-sonnet-5.5", "adaptive", True),
        ("openrouter/anthropic/claude-haiku-5.5", "none", True),
    ],
)
def test_openrouter_dotted_claude_versions(model, thinking_mode, prompt_cache):
    """OpenRouter ids spell Claude versions with dots; match the hyphenated rules."""
    features = get_features(model)
    assert features.thinking_mode == thinking_mode
    assert features.supports_prompt_cache == prompt_cache


@pytest.mark.parametrize(
    "model,expected_cache",
    [
        ("claude-3-5-sonnet", True),
        ("claude-3-7-sonnet", True),
        ("claude-3-haiku-20240307", True),
        ("claude-3-opus-20240229", True),
        # AWS Bedrock model ids (provider-prefixed)
        ("bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0", True),
        ("bedrock/anthropic.claude-3-haiku-20240307-v1:0", True),
        # Anthropic 4.5 and 4.6 variants (dash only; official IDs use hyphens)
        ("claude-haiku-4-5", True),
        ("us.anthropic.claude-haiku-4-5-20251001", True),
        ("bedrock/anthropic.claude-3-opus-20240229-v1:0", True),
        ("claude-sonnet-4-5", True),
        ("claude-sonnet-4-6", True),
        ("claude-opus-4-5", True),
        ("claude-opus-4-6", True),
        # Claude Fable 5 supports prompt caching across model-name forms.
        ("claude-fable-5", True),
        ("anthropic/claude-fable-5", True),
        ("litellm_proxy/anthropic/claude-fable-5", True),
        ("claude-haiku-5-5", True),
        ("anthropic/claude-haiku-5-5", True),
        ("litellm_proxy/anthropic/claude-haiku-5-5", True),
        ("claude-opus-5-5", True),
        ("anthropic/claude-opus-5-5", True),
        ("litellm_proxy/anthropic/claude-opus-5-5", True),
        # Claude Opus 5 supports prompt caching across raw, direct-provider,
        # and proxy-prefixed forms.
        ("claude-opus-5", True),
        ("anthropic/claude-opus-5", True),
        ("litellm_proxy/anthropic/claude-opus-5", True),
        # claude-sonnet-5 is not matched by any claude-sonnet-4* entry and must
        # be listed explicitly, same as claude-fable-5.
        ("claude-sonnet-5", True),
        ("anthropic/claude-sonnet-5", True),
        ("litellm_proxy/anthropic/claude-sonnet-5", True),
        # Claude Sonnet 5.5 supports prompt caching across raw, direct-provider,
        # and proxy-prefixed forms.
        ("claude-sonnet-5-5", True),
        ("anthropic/claude-sonnet-5-5", True),
        ("litellm_proxy/anthropic/claude-sonnet-5-5", True),
        # User-facing model names (no provider prefix)
        ("anthropic.claude-3-5-sonnet-20241022", True),
        ("anthropic.claude-3-haiku-20240307", True),
        ("anthropic.claude-3-opus-20240229", True),
        # Gemini must NOT use explicit cache_control markers: they freeze the
        # cache at the static prefix and disable Google's implicit caching.
        ("gemini-2.5-pro", False),
        ("gemini-3.1-pro-preview", False),
        ("litellm_proxy/gemini-3.1-pro-preview", False),
        ("gpt-4o", False),  # OpenAI doesn't support explicit prompt caching
        ("gemini-1.5-pro", False),
        ("unknown-model", False),
    ],
)
def test_prompt_cache_support(model, expected_cache):
    features = get_features(model)
    assert features.supports_prompt_cache == expected_cache


@pytest.mark.parametrize(
    "model,expected_stop_words",
    [
        ("gpt-4o", True),
        ("gpt-4o-mini", True),
        ("claude-3-5-sonnet", True),
        ("gemini-1.5-pro", True),
        ("llama-3.1-70b", True),
        ("unknown-model", True),  # Most models support stop words
        ("bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0", True),
        # Models that don't support stop words
        ("o1", False),
        ("o1-2024-12-17", False),
        ("grok-4-0709", False),
        ("grok-code-fast-1", False),
        ("xai/grok-4-0709", False),
        ("xai/grok-code-fast-1", False),
    ],
)
def test_stop_words_support(model, expected_stop_words):
    features = get_features(model)
    assert features.supports_stop_words == expected_stop_words


def test_get_features_with_provider_prefix():
    """Test that get_features works with provider prefixes.

    Reasoning-effort detection delegates provider parsing to LiteLLM (we only
    strip the `litellm_proxy/` wrapper).
    """
    assert get_features("openai/gpt-4o").supports_reasoning_effort is False
    assert (
        get_features("anthropic/claude-3-5-sonnet").supports_reasoning_effort is False
    )
    assert get_features("litellm_proxy/gpt-4o").supports_reasoning_effort is False

    # Known reasoning-capable model IDs should be recognized.
    assert get_features("claude-sonnet-4-5").supports_reasoning_effort is True
    assert get_features("anthropic/claude-sonnet-4-5").supports_reasoning_effort is True


def test_get_features_case_insensitive():
    """Test that get_features is case insensitive."""
    features_lower = get_features("gpt-4o")
    features_upper = get_features("GPT-4O")
    features_mixed = get_features("Gpt-4O")

    assert (
        features_lower.supports_reasoning_effort
        == features_upper.supports_reasoning_effort
    )
    assert features_lower.supports_stop_words == features_upper.supports_stop_words
    assert (
        features_lower.supports_reasoning_effort
        == features_mixed.supports_reasoning_effort
    )


def test_get_features_with_version_suffixes():
    """Test that get_features handles version suffixes correctly."""
    # Test that version suffixes are handled properly
    base_features = get_features("claude-3-5-sonnet")
    versioned_features = get_features("claude-3-5-sonnet-20241022")

    assert (
        base_features.supports_reasoning_effort
        == versioned_features.supports_reasoning_effort
    )
    assert base_features.supports_stop_words == versioned_features.supports_stop_words
    assert (
        base_features.supports_prompt_cache == versioned_features.supports_prompt_cache
    )


def test_model_matches_multiple_patterns():
    """Test model_matches with multiple patterns."""
    patterns = ["gpt-4", "claude-3", "gemini-"]

    assert model_matches("gpt-4o", patterns) is True
    assert model_matches("claude-3-5-sonnet", patterns) is True
    assert model_matches("gemini-1.5-pro", patterns) is True
    assert model_matches("llama-3.1-70b", patterns) is False


def test_model_matches_substring_semantics():
    """Test model_matches uses substring semantics (no globbing)."""
    patterns = ["gpt-4o", "claude-3-5-sonnet"]

    assert model_matches("gpt-4o", patterns) is True
    assert model_matches("claude-3-5-sonnet", patterns) is True
    # Substring match: 'gpt-4o' matches 'gpt-4o-mini'
    assert model_matches("gpt-4o-mini", patterns) is True
    assert model_matches("claude-3-haiku", patterns) is False


def test_get_features_unknown_model():
    """Test get_features with completely unknown model."""
    features = get_features("completely-unknown-model-12345")

    # Unknown models should have default feature values
    assert features.supports_reasoning_effort is False
    assert features.supports_prompt_cache is False
    assert features.supports_vision is False
    assert features.supports_stop_words is True  # Most models support stop words


def test_metadata_drives_adaptive_thinking_and_sampling():
    features = get_features(
        "anthropic/claude-sonnet-5",
        model_info={
            "litellm_provider": "anthropic",
            "supports_reasoning": True,
            "supports_adaptive_thinking": True,
            "supports_sampling_params": False,
            "supports_prompt_caching": True,
        },
    )

    assert features.supports_reasoning_effort is True
    assert features.thinking_mode == "adaptive"
    assert features.supports_extended_thinking is False
    assert features.supports_sampling_params is False
    assert features.supports_prompt_cache is True


def test_claude_sonnet_5_5_uses_adaptive_thinking():
    """Claude Sonnet 5.5 runs adaptive thinking by default and must not be
    forced onto the manual extended-thinking path used by Sonnet 4.5/4.6."""
    for model in (
        "claude-sonnet-5-5",
        "anthropic/claude-sonnet-5-5",
        "claude-sonnet-5-5-20250929",
        "vertex_ai/claude-sonnet-5-5",
        "bedrock/anthropic.claude-sonnet-5-5",
    ):
        features = get_features(model)
        assert features.thinking_mode == "adaptive", model
        assert features.supports_extended_thinking is False, model
        assert features.supports_prompt_cache is True, model
        assert features.sources["thinking_mode"] == "sdk", model


def test_gemini_metadata_does_not_enable_explicit_prompt_cache():
    features = get_features(
        "litellm_proxy/gemini-3.1-pro-preview",
        model_info={
            "key": "gemini-3.1-pro-preview",
            "litellm_provider": "vertex_ai",
            "supports_prompt_caching": True,
        },
    )

    assert features.supports_prompt_cache is False


def test_sampling_support_uses_preserved_litellm_metadata():
    model_info = get_litellm_model_info(
        secret_api_key=None,
        base_url=None,
        model="anthropic/claude-sonnet-5",
    )
    assert model_info is not None

    features = get_features(
        "anthropic/claude-sonnet-5",
        model_info=model_info,
    )

    assert features.supports_sampling_params is False


def test_metadata_false_takes_precedence_over_name_fallbacks():
    features = get_features(
        "openai/gpt-5",
        model_info={
            "supports_reasoning": False,
            "supports_prompt_caching": False,
            "supported_endpoints": [],
        },
    )

    assert features.supports_reasoning_effort is False
    assert features.supports_prompt_cache is False
    assert features.supports_responses_api is False


def test_reasoning_effort_levels_resolution_and_precedence():
    proxy = get_features(
        "litellm_proxy/custom-alias",
        model_info={
            "_capability_source": "proxy",
            "supports_reasoning_effort": True,
            "reasoning_effort_levels": ["Low", "Medium", "High"],
        },
    )
    assert proxy.reasoning_effort_levels == ("low", "medium", "high")
    assert proxy.sources["reasoning_effort_levels"] == "endpoint"

    overridden = get_features(
        "litellm_proxy/custom-alias",
        model_info={
            "_capability_source": "proxy",
            "supports_reasoning_effort": True,
            "reasoning_effort_levels": ["low", "medium", "high"],
        },
        overrides={"reasoning_effort_levels": ["low", "high"]},
    )
    assert overridden.reasoning_effort_levels == ("low", "high")
    assert overridden.sources["reasoning_effort_levels"] == "caller"

    # LiteLLM registry metadata is discovery, not an endpoint declaration.
    litellm_meta = get_features(
        "litellm_proxy/custom-alias",
        model_info={
            "_capability_source": "litellm",
            "supports_reasoning_effort": True,
            "reasoning_effort_levels": ["low"],
        },
    )
    assert litellm_meta.reasoning_effort_levels is None


def test_capability_overrides_take_precedence_over_metadata():
    features = get_features(
        "proxy/future-model",
        model_info={
            "supports_reasoning": False,
            "supports_adaptive_thinking": False,
            "supports_sampling_params": True,
            "supports_vision": False,
        },
        overrides={
            "supports_reasoning_effort": True,
            "thinking_mode": "adaptive",
            "supports_sampling_params": False,
            "supports_responses_api": True,
            "supports_vision": True,
        },
    )

    assert features.supports_reasoning_effort is True
    assert features.thinking_mode == "adaptive"
    assert features.supports_sampling_params is False
    assert features.supports_responses_api is True
    assert features.supports_vision is True


def test_responses_api_is_discovered_from_model_metadata():
    features = get_features(
        "proxy/future-model",
        model_info={"supported_endpoints": ["/v1/chat/completions", "/v1/responses"]},
    )

    assert features.supports_responses_api is True


def test_get_features_empty_model():
    """Test get_features with empty or None model."""
    features_empty = get_features("")
    features_none = get_features(None)

    # Empty models should have default feature values
    assert features_empty.supports_reasoning_effort is False
    assert features_none.supports_reasoning_effort is False
    assert features_empty.supports_vision is False
    assert features_none.supports_vision is False
    assert features_empty.supports_stop_words is True
    assert features_none.supports_stop_words is True


@pytest.mark.parametrize(
    "model",
    [
        "kimi-k3",
        "moonshot/kimi-k3",
        "litellm_proxy/moonshot/kimi-k3",
        "openhands/kimi-k3",
    ],
)
def test_kimi_k3_supports_vision(model: str):
    assert get_features(model).supports_vision is True


@pytest.mark.parametrize(
    "model",
    [
        "gpt-4o",
        "openai/gpt-4o",
        "litellm_proxy/openai/gpt-4o",
        "openhands/gpt-4o",
        "litellm_proxy/prod/openai/gpt-4o",
    ],
)
def test_litellm_vision_support_is_exposed_as_model_feature(model: str):
    assert get_features(model).supports_vision is True


def test_model_matches_with_provider_pattern():
    """model_matches uses substring on raw model name incl. provider prefixes."""
    assert model_matches("openai/gpt-4", ["openai/"])
    assert model_matches("anthropic/claude-3", ["anthropic/claude"])
    assert not model_matches("openai/gpt-4", ["anthropic/"])


def test_stop_words_grok_provider_prefixed():
    """Test that grok models don't support stop words with and without provider prefixes."""  # noqa: E501
    assert get_features("xai/grok-4-0709").supports_stop_words is False
    assert get_features("grok-4-0709").supports_stop_words is False
    assert get_features("xai/grok-code-fast-1").supports_stop_words is False
    assert get_features("grok-code-fast-1").supports_stop_words is False


@pytest.mark.parametrize(
    "model",
    [
        "o1-mini",
        "o1-2024-12-17",
        "xai/grok-4-0709",
        "xai/grok-code-fast-1",
        "bedrock/openai.gpt-oss-120b-1:0",
        "bedrock/us.openai.gpt-5.6-sol",
        "bedrock/us.openai.gpt-6-sol",
        "bedrock/global.openai.gpt-6-luna",
        "bedrock/us.openai.gpt-6-astra",
    ],
)
def test_supports_stop_words_false_models(model):
    """Test models that don't support stop words."""
    features = get_features(model)
    assert features.supports_stop_words is False


@pytest.mark.parametrize(
    "model,expected_responses",
    [
        ("gpt-5.1", True),
        ("openai/gpt-5.1-codex-mini", True),
        ("gpt-5", True),
        ("gpt-5.2", True),
        ("openai/gpt-5-mini", True),
        # GPT-6 family rejects function tools + reasoning_effort on
        # /v1/chat/completions; route via /v1/responses (saas-deploy #1144).
        ("gpt-6-sol", True),
        ("gpt-6-luna", True),
        ("gpt-6-astra", True),
        ("gpt-6.2-sol", True),
        ("gpt-6.2-astra", True),
        ("openai/gpt-6-sol", True),
        ("litellm_proxy/gpt-6-luna", True),
        ("codex-mini-latest", True),
        ("openai/codex-mini-latest", True),
        ("gpt-4o", False),
        ("unknown-model", False),
    ],
)
def test_responses_api_support(model, expected_responses):
    features = get_features(model)
    assert features.supports_responses_api is expected_responses


def test_force_string_serializer_full_model_names():
    """Ensure full model names match substring patterns for string serializer.

    Regression coverage for the legacy DeepSeek v3.2 and broad GLM patterns;
    Kimi should only match when provider-prefixed with groq/.
    """
    assert get_features("DeepSeek-V3.2-Exp").force_string_serializer is True
    assert get_features("deepseek-v3.2-reasoner").force_string_serializer is True
    assert get_features("GLM-4.5").force_string_serializer is True
    # Provider-agnostic Kimi should not force string serializer
    assert get_features("Kimi K2-Instruct-0905").force_string_serializer is False
    # Groq-prefixed Kimi should force string serializer
    assert get_features("groq/kimi-k2-instruct-0905").force_string_serializer is True


@pytest.mark.parametrize(
    "model",
    [
        "openhands/deepseek-v4.1-flash",
        "deepseek-v4-flash",
        "deepseek-v4-pro",
        "deepseek-v4-flash-vision-exp",
        "deepseek-chat",
    ],
)
def test_deepseek_v4_models_use_structured_content(model):
    """DeepSeek v4/v4.1 ids accept structured (list) content, not strings.

    Only the legacy v3.2 family needs the string serializer; these ids must
    keep list content so their image parts are preserved (#5360).
    """
    assert get_features(model).force_string_serializer is False


@pytest.mark.parametrize(
    "model,expected_key",
    [
        # OpenAI models accept the prompt_cache_key param
        ("gpt-4o", True),
        ("openai/gpt-5.2", True),
        # Anthropic/Gemini reject it with UnsupportedParamsError
        ("claude-opus-4-5-20251101", False),
        ("claude-sonnet-4-5-20250929", False),
        ("gemini/gemini-2.5-pro", False),
        # ``openai/prod/<upstream>`` is an OpenAI-compatible proxy route, not
        # an OpenAI upstream: the deployment segment must be stripped before
        # resolving the real provider, or Claude behind it is misread as
        # OpenAI and sent prompt_cache_key (examples 49 / 59 regression).
        ("openai/prod/claude-sonnet-4-5-20250929", False),
        ("openai/prod/gpt-5.5", True),
        ("litellm_proxy/prod/claude-opus-4-5-20251101", False),
        # Unresolved alias -> safe default False (call still succeeds)
        ("prod/my-unknown-alias", False),
    ],
)
def test_prompt_cache_key_support(model, expected_key):
    """supports_prompt_cache_key tracks litellm's supported_openai_params.

    Distinct from supports_prompt_cache (Anthropic cache_control breakpoints):
    Claude models support cache_control but must NOT receive prompt_cache_key.
    """
    features = get_features(model)
    assert features.supports_prompt_cache_key is expected_key


def test_prompt_cache_key_override():
    """Capability override can force prompt_cache_key on/off."""
    assert (
        get_features(
            "prod/my-openai-alias",
            overrides={"supports_prompt_cache_key": True},
        ).supports_prompt_cache_key
        is True
    )
    assert (
        get_features(
            "gpt-4o", overrides={"supports_prompt_cache_key": False}
        ).supports_prompt_cache_key
        is False
    )


@pytest.mark.parametrize(
    "model,provider",
    [
        # openhands/ aliases: the bare name is unresolvable by LiteLLM, so the
        # real upstream provider (from the proxy's model_info) must be threaded
        # into the lookup. These previously regressed to False after #5328.
        ("deepseek-chat", "deepseek"),
        ("minimax-m3", "minimax"),
        ("qwen3.8-max", "dashscope"),
        ("kimi-k2.7-code", "moonshot"),
        ("kimi-k3", "moonshot"),
        ("trinity-large-thinking", "openrouter"),
    ],
)
def test_prompt_cache_key_resolved_via_provider_hint(model, provider):
    """Proxied/aliased models resolve prompt_cache_key from the real provider.

    Regression test for the #5328 follow-up: ``openhands/`` and
    ``litellm_proxy/`` aliases strip to a bare name that LiteLLM cannot resolve,
    so ``get_supported_openai_params`` returns ``None`` and the param was
    silently dropped even though the upstream provider accepts it.
    """
    features = get_features(model, model_info={"litellm_provider": provider})
    assert features.supports_prompt_cache_key is True


def test_prompt_cache_key_passthrough_provider_not_used():
    """litellm_proxy/openhands hints over-report and must be ignored.

    LiteLLM returns the full OpenAI param set (including prompt_cache_key) for
    every model under the litellm_proxy provider -- even Claude. Using it as the
    hint would re-introduce the 400 UnsupportedParamsError fixed in #5325.
    """
    features = get_features(
        "claude-opus-5-5", model_info={"litellm_provider": "litellm_proxy"}
    )
    assert features.supports_prompt_cache_key is False


def test_prompt_cache_key_no_provider_hint_falls_back():
    """Without model_info, bare unresolvable names keep the safe False default.

    This preserves the original safe behavior for callers that cannot supply
    provider metadata (e.g. an unknown alias with no proxy model_info).
    """
    assert get_features("deepseek-chat").supports_prompt_cache_key is False
    assert get_features("claude-opus-5-5").supports_prompt_cache_key is False


def test_provider_hint_does_not_leak_into_reasoning_effort():
    """The provider hint must only move prompt_cache_key, not reasoning_effort.

    Regression test for the #5332 review: the provider-scoped param lookup
    broadens the whole set (for DeepSeek it also reports ``reasoning_effort``).
    Threading it into the shared ``supported_params`` flipped
    ``supports_reasoning_effort`` False -> True for ``deepseek-chat``, which made
    ``select_chat_options`` emit ``reasoning_effort`` and strip sampling params.
    Resolving prompt_cache_key separately keeps reasoning_effort on the
    bare-name set, so only the intended capability moves.
    """
    features = get_features(
        "deepseek-chat", model_info={"litellm_provider": "deepseek"}
    )
    # prompt_cache_key is recovered via the provider hint ...
    assert features.supports_prompt_cache_key is True
    # ... but reasoning_effort stays on the unhinted bare-name lookup.
    assert features.supports_reasoning_effort is False


# Unknown to LiteLLM's registry and to every SDK model-name list, so proxy
# metadata is the only possible source of a capability.
_UNKNOWN_PROXY_ALIAS = "litellm_proxy/acme-reasoner-7"


@pytest.mark.parametrize(
    "param,capability",
    [
        ("reasoning_effort", "supports_reasoning_effort"),
        ("prompt_cache_key", "supports_prompt_cache_key"),
        ("prompt_cache_retention", "supports_prompt_cache_retention"),
    ],
)
def test_advertised_request_param_enables_only_its_capability(param, capability):
    """A proxy-advertised request param enables exactly its capability (#5499)."""
    without = asdict(get_features(_UNKNOWN_PROXY_ALIAS, model_info={}))
    advertised = asdict(
        get_features(
            _UNKNOWN_PROXY_ALIAS, model_info={"allowed_openai_params": [param]}
        )
    )

    # ``sources`` records the provenance change alongside the capability.
    changed = {k for k in without if without[k] != advertised[k]} - {"sources"}
    assert changed == {capability}
    assert advertised[capability] is True


@pytest.mark.parametrize(
    "allowed",
    [
        ["supports_vision", "image_url", "thinking", "tools"],
        "reasoning_effort",
        [None, 1, {"name": "reasoning_effort"}],
        None,
    ],
)
def test_unmapped_or_malformed_advertised_params_change_nothing(allowed):
    """Vision and other non-request-param capabilities can never be advertised."""
    assert get_features(
        _UNKNOWN_PROXY_ALIAS, model_info={"allowed_openai_params": allowed}
    ) == get_features(_UNKNOWN_PROXY_ALIAS, model_info={})


def test_advertised_param_precedence():
    """Advertised params beat generic metadata; overrides beat both.

    Absence from the advertised list is not a denial.
    """
    advertised = {"allowed_openai_params": ["reasoning_effort"]}

    assert (
        get_features(
            _UNKNOWN_PROXY_ALIAS,
            model_info={**advertised, "supports_reasoning": False},
        ).supports_reasoning_effort
        is True
    )
    assert (
        get_features(
            _UNKNOWN_PROXY_ALIAS,
            model_info=advertised,
            overrides={"supports_reasoning_effort": False},
        ).supports_reasoning_effort
        is False
    )
    # Generic ``supports_reasoning`` alone does not authorize the exact
    # ``reasoning_effort`` request param in this PR's consolidated resolver.
    assert (
        get_features(
            _UNKNOWN_PROXY_ALIAS,
            model_info={"allowed_openai_params": [], "supports_reasoning": True},
        ).supports_reasoning_effort
        is False
    )


@pytest.mark.parametrize(
    "model,expected_retention",
    [
        ("gpt-5.1", True),
        ("openai/gpt-5.1-codex-mini", True),
        ("gpt-5", True),
        # New GPT-5.2 family should support extended retention
        ("gpt-5.2", True),
        ("openai/gpt-5.2-chat-latest", True),
        ("openai/gpt-5.2-pro", True),
        ("openai/gpt-5-mini", False),
        ("gpt-4o", False),
        ("openai/gpt-4.1", True),
        ("azure/gpt-4.1", False),
        ("litellm/gpt-4.1", True),
        ("litellm_proxy/gpt-4.1", True),
        ("litellm_proxy/openai/gpt-4.1", True),
        ("litellm_proxy/openai/gpt-5", True),
        ("azure/gpt-5.1", False),
        ("litellm_proxy/openai/gpt-5-mini", False),
        ("openai/gpt-5.1-mini", False),
        ("openai/gpt-5-mini-2025-08-07", False),
    ],
)
def test_prompt_cache_retention_support(model, expected_retention):
    features = get_features(model)
    assert features.supports_prompt_cache_retention is expected_retention

    # piggyback on this test to verify that force_string_serializer is correctly set
    assert get_features("GLM-4.5").force_string_serializer is True
    # Provider-agnostic Kimi should not force string serializer
    assert get_features("Kimi K2-Instruct-0905").force_string_serializer is False
    # Groq-prefixed Kimi should force string serializer
    assert get_features("groq/kimi-k2-instruct-0905").force_string_serializer is True


@pytest.mark.parametrize(
    "model,expected_send_reasoning",
    [
        ("gpt-oss-120b", True),
        ("openai/gpt-oss-120b", True),
        ("openrouter/openai/gpt-oss-120b", True),
        ("kimi-k2-thinking", True),
        ("kimi-k2-thinking-0905", True),
        ("Kimi-K2-Thinking", True),  # Case insensitive
        ("moonshot/kimi-k2-thinking", True),  # With provider prefix
        ("kimi-k3", True),
        ("Kimi-K3", True),  # Case insensitive
        ("moonshot/kimi-k3", True),  # With provider prefix
        ("litellm_proxy/moonshot/kimi-k3", True),  # Through proxy
        ("kimi-k2.5", True),
        ("Kimi-K2.5", True),  # Case insensitive
        # DeepSeek reasoner model
        ("deepseek/deepseek-reasoner", True),
        ("DeepSeek/deepseek-reasoner", True),
        # DeepSeek V4 Pro (dual-mode thinking)
        ("deepseek/deepseek-v4-pro", True),
        ("litellm_proxy/deepseek/deepseek-v4-pro", True),
        # DeepSeek V4 Flash (dual-mode thinking)
        ("deepseek/deepseek-v4-flash", True),
        ("litellm_proxy/deepseek/deepseek-v4-flash", True),
        # Models that should NOT match
        ("deepseek/deepseek-chat", False),  # Different DeepSeek model
        ("kimi-k2-instruct", False),  # Different variant
        ("gpt-4o", False),
        ("claude-3-5-sonnet", False),
        ("o1", False),
        ("unknown-model", False),
    ],
)
def test_send_reasoning_content_support(model, expected_send_reasoning):
    """Test that models like kimi-k2-thinking require send_reasoning_content."""
    features = get_features(model)
    assert features.send_reasoning_content is expected_send_reasoning


@pytest.mark.parametrize(
    "model",
    [
        "deepseek-v4.1-flash",
        "deepseek/deepseek-v4.1-flash",
        "openai/deepseek-v4.1-flash",
        "openhands/deepseek-v4.1-flash",
        "litellm_proxy/deepseek/deepseek-v4.1-flash",
        "openrouter/deepseek/deepseek-v4.1-flash",
    ],
)
def test_owned_vision_capability_survives_stale_registry(model):
    features = get_features(
        model,
        model_info={"_capability_source": "litellm", "supports_vision": False},
    )
    assert features.supports_vision
    assert features.sources["supports_vision"] == "sdk"


@pytest.mark.parametrize(
    "model",
    [
        "deepseek-v4-1-flash",
        "deepseek-v4-1-flash-1017",
        "deepseek-v4-1-flash-1017-uncensored",
        "deepseek-v4-1-flash-uncensored",
        "openai/deepseek-v4-1-flash",
        "openai/deepseek-v4-1-flash-1017",
        "openai/deepseek-v4-1-flash-1017-uncensored",
        "litellm_proxy/deepseek-v4-1-flash-1017",
    ],
)
def test_hyphenated_deepseek_v4_1_flash_ids_are_vision_capable(model):
    features = get_features(model)
    assert features.supports_vision
    assert features.sources["supports_vision"] == "sdk"
    assert features.send_reasoning_content


@pytest.mark.parametrize(
    "model",
    [
        "e2ee-deepseek-v4-1-flash-1017",
        "openai/e2ee-deepseek-v4-1-flash-1017-uncensored",
    ],
)
def test_e2ee_deepseek_v4_1_flash_variants_stay_text_only(model):
    assert not get_features(model).supports_vision


@pytest.mark.parametrize("value", [True, False])
def test_endpoint_and_caller_vision_decisions_are_authoritative(value):
    model = "openhands/deepseek-v4.1-flash"
    metadata = {"_capability_source": "proxy", "supports_vision": value}
    endpoint = get_features(model, model_info=metadata)
    assert endpoint.supports_vision is value
    assert endpoint.sources["supports_vision"] == "endpoint"
    caller = get_features(
        model, model_info=metadata, overrides={"supports_vision": not value}
    )
    assert caller.supports_vision is not value
    assert caller.sources["supports_vision"] == "caller"


@pytest.mark.parametrize(
    "model",
    ["my-deepseek-v4.1-flash-deployment", "custom/deepseek-v4.1-flash"],
)
def test_unrecognized_deployment_names_do_not_acquire_owned_capabilities(model):
    features = get_features(
        model, model_info={"_capability_source": "litellm", "supports_vision": False}
    )
    assert not features.supports_vision
    assert features.sources["supports_vision"] == "litellm"


def test_reasoning_is_not_the_reasoning_effort_parameter():
    features = get_features(
        "minimax/MiniMax-M3", model_info={"supports_reasoning": True}
    )
    assert not features.supports_reasoning_effort


@pytest.mark.parametrize("field", ["supported_openai_params", "allowed_openai_params"])
def test_proxy_exact_parameter_declaration(field):
    features = get_features(
        "litellm_proxy/custom-deployment", model_info={field: ["reasoning_effort"]}
    )
    assert features.supports_reasoning_effort
    assert not features.supports_vision
    assert not features.supports_prompt_cache_key


@pytest.mark.parametrize("value", [True, False])
def test_exact_parameter_override_wins_over_advertised_allowance(value):
    features = get_features(
        "litellm_proxy/acme-alias",
        model_info={
            "supports_reasoning_effort": value,
            "allowed_openai_params": ["reasoning_effort"],
        },
    )
    assert features.supports_reasoning_effort is value


def test_nullable_exact_parameter_metadata_is_not_a_denial():
    features = get_features(
        "litellm_proxy/acme-alias",
        model_info={
            "supports_reasoning_effort": None,
            "allowed_openai_params": ["reasoning_effort"],
        },
    )
    assert features.supports_reasoning_effort
    assert features.sources["supports_reasoning_effort"] == "endpoint"


def test_stale_registry_cannot_disable_owned_manual_thinking():
    features = get_features(
        "anthropic/claude-sonnet-4-5",
        model_info={"_capability_source": "litellm", "supports_reasoning": False},
    )
    assert features.thinking_mode == "manual"
    assert features.sources["thinking_mode"] == "sdk"


@pytest.mark.parametrize(
    "model",
    [
        # Provider-prefixed routes must keep the family capabilities:
        # vertex_ai/azure_ai are not OpenAI-compatible family prefixes, and
        # Bedrock sub-routes sit between `bedrock/` and the vendor id.
        "vertex_ai/claude-sonnet-4-5",
        "vertex_ai/claude-haiku-4-5",
        "vertex_ai/claude-sonnet-4-6",
        "azure_ai/claude-sonnet-4-5",
        "bedrock/converse/anthropic.claude-sonnet-4-5-20250929-v1:0",
        "bedrock/invoke/anthropic.claude-sonnet-4-5-20250929-v1:0",
        "bedrock/anthropic.claude-sonnet-4-5-20250929-v1:0",
    ],
)
def test_provider_prefixed_claude_keeps_manual_thinking(model):
    features = get_features(model)
    assert features.thinking_mode == "manual"
    assert features.supports_extended_thinking
    assert features.supports_prompt_cache


@pytest.mark.parametrize(
    "model,capability,expected",
    [
        ("groq/openai/gpt-oss-120b", "send_reasoning_content", True),
        ("openrouter/openai/gpt-oss-120b", "send_reasoning_content", True),
        ("digitalocean/glm-5.3", "force_string_serializer", True),
        ("digitalocean/glm-5.2", "force_string_serializer", True),
        ("z-ai/glm-5.3", "force_string_serializer", True),
        ("digitalocean/kimi-k3", "send_reasoning_content", True),
        ("digitalocean/kimi-k3", "supports_reasoning_effort", True),
        ("openrouter/deepseek/deepseek-v4-pro", "send_reasoning_content", True),
        ("openrouter/deepseek/deepseek-v4-flash", "send_reasoning_content", True),
        ("bedrock/moonshotai.kimi-k2.6", "send_reasoning_content", True),
        ("digitalocean/openai-gpt-5.6-sol", "supports_responses_api", True),
        ("digitalocean/openai-gpt-5.6-terra", "supports_prompt_cache_retention", True),
        ("digitalocean/openai-gpt-5.6-luna", "supports_responses_api", True),
        ("digitalocean/anthropic-claude-opus-5", "supports_prompt_cache", True),
        ("digitalocean/anthropic-claude-opus-5.5", "supports_prompt_cache", True),
        ("digitalocean/anthropic-claude-sonnet-5.5", "supports_prompt_cache", True),
        ("nvidia/deepseek-r1-0528", "supports_stop_words", False),
        ("together_ai/deepseek-r1-0528", "supports_stop_words", False),
        ("sagemaker/anthropic.claude-sonnet-4-5", "thinking_mode", "manual"),
        ("watsonx/anthropic.claude-sonnet-4-5", "supports_extended_thinking", True),
        ("watsonx/anthropic.claude-sonnet-4-5", "supports_prompt_cache", True),
    ],
)
def test_family_capabilities_survive_provider_routes(model, capability, expected):
    assert getattr(get_features(model), capability) == expected
