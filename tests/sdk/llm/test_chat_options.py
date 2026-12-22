from dataclasses import dataclass, field
from typing import Any

import pytest
from litellm import get_optional_params

from openhands.sdk.llm import LLM, LLMCallContext
from openhands.sdk.llm.call_context import llm_call_context_scope
from openhands.sdk.llm.exceptions import LLMBadRequestError
from openhands.sdk.llm.options.chat_options import select_chat_options
from openhands.sdk.llm.options.responses_options import select_responses_options
from openhands.sdk.llm.utils.model_features import ModelFeatures, get_features


@dataclass
class DummyLLM:
    model: str
    base_url: str | None = None
    model_canonical_name: str | None = None
    model_info: dict[str, Any] | None = None
    capability_overrides: dict[str, bool | str | list[str]] = field(
        default_factory=dict
    )
    top_k: int | None = None
    top_p: float | None = 1.0
    temperature: float | None = 0.0
    max_output_tokens: int = 1024
    extra_headers: dict[str, str] | None = None
    reasoning_effort: str | None = None
    extended_thinking_budget: int | None = None
    litellm_extra_body: dict[str, Any] | None = None
    # Align with LLM default; only emitted for models that support it
    prompt_cache_retention: str | None = "24h"
    openrouter_site_url: str = ""
    openrouter_app_name: str = ""
    is_subscription: bool = False
    enable_encrypted_reasoning: bool = True
    reasoning_summary: str | None = None

    def _openrouter_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.openrouter_site_url:
            headers["HTTP-Referer"] = self.openrouter_site_url
        if self.openrouter_app_name:
            headers["X-Title"] = self.openrouter_app_name
        return headers

    def _model_name_for_capabilities(self) -> str:
        return self.model_canonical_name or self.model

    def _model_features(self) -> ModelFeatures:
        return get_features(
            self._model_name_for_capabilities(),
            model_info=self.model_info,
            overrides=self.capability_overrides,
        )

    @property
    def effective_max_output_tokens(self) -> int:
        return self.max_output_tokens


def test_opus_4_5_uses_reasoning_effort_and_strips_temp_top_p():
    llm = DummyLLM(
        model="claude-opus-4-5-20251101",
        top_p=0.9,
        temperature=0.7,
        reasoning_effort="medium",
    )
    out = select_chat_options(llm, user_kwargs={}, has_tools=True)

    # LiteLLM automatically maps reasoning_effort to output_config
    assert out.get("reasoning_effort") == "medium"
    assert "output_config" not in out

    # LiteLLM automatically adds the required beta header
    assert "extra_headers" not in out or "anthropic-beta" not in out.get(
        "extra_headers", {}
    )

    # Strips temperature/top_p for reasoning models
    assert "temperature" not in out
    assert "top_p" not in out


def test_gpt5_uses_reasoning_effort_and_strips_temp_top_p():
    llm = DummyLLM(
        model="gpt-5-mini-2025-08-07",
        temperature=0.5,
        top_p=0.8,
        reasoning_effort="high",
    )
    out = select_chat_options(llm, user_kwargs={}, has_tools=True)

    assert out.get("reasoning_effort") == "high"
    assert "output_config" not in out
    headers = out.get("extra_headers") or {}
    assert "anthropic-beta" not in headers
    assert "temperature" not in out
    assert "top_p" not in out


def test_kimi_k2_thinking_does_not_send_reasoning_effort():
    llm = DummyLLM(
        model="litellm_proxy/moonshot/kimi-k2-thinking",
        temperature=1.0,
        reasoning_effort="high",
    )
    out = select_chat_options(llm, user_kwargs={}, has_tools=True)

    assert "reasoning_effort" not in out
    assert out.get("temperature") == 1.0


def test_kimi_k3_uses_reasoning_effort_and_strips_temp_top_p():
    llm = DummyLLM(
        model="litellm_proxy/moonshot/kimi-k3",
        temperature=1.0,
        top_p=0.9,
        reasoning_effort="high",
    )
    out = select_chat_options(llm, user_kwargs={}, has_tools=True)

    assert out.get("reasoning_effort") == "high"
    assert "temperature" not in out
    assert "top_p" not in out


def test_gemini_2_5_pro_without_reasoning_effort_preserves_temp_and_top_p():
    llm = DummyLLM(model="gemini-2.5-pro", reasoning_effort=None)
    out = select_chat_options(llm, user_kwargs={}, has_tools=True)

    assert "reasoning_effort" not in out
    assert out.get("temperature") == 0.0
    assert out.get("top_p") == 1.0


def test_non_reasoning_model_preserves_temp_and_top_p():
    llm = DummyLLM(model="gpt-4o", temperature=0.6, top_p=0.7)
    out = select_chat_options(llm, user_kwargs={}, has_tools=True)

    # Non-reasoning models should retain temperature/top_p defaults
    assert out.get("temperature") == 0.6
    assert out.get("top_p") == 0.7


@pytest.mark.parametrize(
    "model",
    [
        "openai/gpt-4o",
        "openai/ft:gpt-4o-2024-08-06:acme::AbC123",
        "openai/Qwen/Qwen3-Coder-30B-A3B-Instruct",
    ],
)
def test_non_reasoning_openai_models_omit_reasoning_effort(model):
    llm = DummyLLM(model=model, temperature=0.6, top_p=0.7, reasoning_effort="high")
    out = select_chat_options(llm, user_kwargs={}, has_tools=True)

    assert "reasoning_effort" not in out
    assert out.get("temperature") == 0.6
    assert out.get("top_p") == 0.7


def test_azure_renames_max_completion_tokens_to_max_tokens():
    llm = DummyLLM(model="azure/gpt-4o")
    out = select_chat_options(llm, user_kwargs={}, has_tools=True)

    assert "max_completion_tokens" not in out
    assert out.get("max_tokens") == llm.max_output_tokens


def test_tools_removed_when_has_tools_false():
    llm = DummyLLM(model="gpt-4o")
    uk = {"tools": ["t1"], "tool_choice": "auto"}
    out = select_chat_options(llm, user_kwargs=uk, has_tools=False)

    assert "tools" not in out
    assert "tool_choice" not in out


def test_extra_body_is_forwarded():
    llm = DummyLLM(model="gpt-4o", litellm_extra_body={"x": 1})
    out = select_chat_options(llm, user_kwargs={}, has_tools=True)

    assert out.get("extra_body") == {"x": 1}


def test_claude_sonnet_4_6_strips_temp_and_top_p():
    """Test that claude-sonnet-4-6 strips temperature and top_p.

    This is a regression test for issue #2137 where Claude Sonnet 4.6
    rejects requests with both temperature AND top_p specified.
    """
    llm = DummyLLM(
        model="claude-sonnet-4-6",
        model_info={
            "supports_reasoning": True,
            "supports_adaptive_thinking": True,
        },
        top_p=1.0,  # SDK default
        temperature=0.1,  # Often overridden by benchmarks
    )
    out = select_chat_options(llm, user_kwargs={}, has_tools=True)

    # Extended thinking models should strip temperature/top_p to avoid API errors
    assert "temperature" not in out
    assert "top_p" not in out
    assert "thinking" not in out
    assert "anthropic-beta" not in out.get("extra_headers", {})


def test_claude_sonnet_5_uses_metadata_backed_adaptive_thinking_contract():
    llm = DummyLLM(
        model="anthropic/claude-sonnet-5",
        top_k=40,
        top_p=0.9,
        temperature=0.7,
        reasoning_effort="max",
        extended_thinking_budget=20_000,
        model_info={
            "litellm_provider": "anthropic",
            "supports_reasoning": True,
            "supports_adaptive_thinking": True,
            "supports_sampling_params": False,
            "supports_prompt_caching": True,
        },
    )

    out = select_chat_options(llm, user_kwargs={}, has_tools=True)

    assert out["reasoning_effort"] == "max"
    assert "thinking" not in out
    assert "anthropic-beta" not in out.get("extra_headers", {})
    assert "temperature" not in out
    assert "top_p" not in out
    assert "top_k" not in out


def test_chat_options_resolve_capabilities_from_canonical_alias():
    llm = DummyLLM(
        model="litellm_proxy/customer-sonnet",
        model_canonical_name="anthropic/claude-sonnet-5",
        temperature=0.7,
        reasoning_effort="high",
        model_info={
            "supports_reasoning": True,
            "supports_adaptive_thinking": True,
            "supports_sampling_params": False,
        },
    )

    out = select_chat_options(llm, user_kwargs={}, has_tools=True)

    assert out["reasoning_effort"] == "high"
    assert "temperature" not in out
    assert "thinking" not in out


def test_chat_options_sampling_override_takes_precedence():
    llm = DummyLLM(
        model="litellm_proxy/future-reasoning-model",
        model_canonical_name="anthropic/claude-sonnet-5",
        top_k=40,
        top_p=0.9,
        temperature=0.7,
        reasoning_effort="high",
        model_info={
            "supports_reasoning": True,
            "supports_adaptive_thinking": True,
        },
        capability_overrides={"supports_sampling_params": True},
    )

    out = select_chat_options(llm, user_kwargs={}, has_tools=True)

    assert out["temperature"] == 0.7
    assert out["top_p"] == 0.9
    assert out["top_k"] == 40
    assert out["reasoning_effort"] == "high"


@pytest.mark.parametrize(
    "model,provider",
    [
        ("claude-sonnet-5", "anthropic"),
        ("us.anthropic.claude-sonnet-5-v1:0", "bedrock"),
        ("claude-opus-5", "anthropic"),
        ("us.anthropic.claude-opus-5-v1:0", "bedrock"),
    ],
)
def test_litellm_translates_claude_5_reasoning_to_adaptive_thinking(
    model: str, provider: str
):
    params = get_optional_params(
        model=model,
        custom_llm_provider=provider,
        reasoning_effort="high",
    )

    thinking = params["thinking"]
    assert isinstance(thinking, dict)
    assert thinking == {"type": "adaptive", "display": "summarized"}
    assert "budget_tokens" not in thinking


def test_bedrock_opus_4_8_strips_temp_top_p_without_thinking_block():
    llm = DummyLLM(
        model="bedrock/us.anthropic.claude-opus-4-8-v1:0",
        top_p=1.0,  # SDK default
        temperature=0.0,  # Often overridden by benchmarks (e.g. SWE-bench)
        reasoning_effort="high",
    )
    out = select_chat_options(llm, user_kwargs={}, has_tools=True)

    assert "temperature" not in out
    assert "top_p" not in out
    assert out.get("reasoning_effort") == "high"
    # Must NOT take the legacy extended-thinking path.
    assert "thinking" not in out
    assert "anthropic-beta" not in out.get("extra_headers", {})


def test_declared_reasoning_effort_levels_validate_chat_request():
    llm = DummyLLM(
        model="litellm_proxy/custom-alias",
        reasoning_effort="high",
        capability_overrides={
            "supports_reasoning_effort": True,
            "reasoning_effort_levels": ["low", "medium", "high"],
        },
    )

    out = select_chat_options(llm, user_kwargs={}, has_tools=False)
    assert out["reasoning_effort"] == "high"

    unsupported = DummyLLM(
        model="litellm_proxy/custom-alias",
        reasoning_effort="max",
        capability_overrides={
            "supports_reasoning_effort": True,
            "reasoning_effort_levels": ["low", "medium", "high"],
        },
    )
    with pytest.raises(
        LLMBadRequestError, match="Declared reasoning-effort levels: low, medium, high"
    ):
        select_chat_options(unsupported, user_kwargs={}, has_tools=False)


def test_declared_reasoning_effort_levels_validate_responses_request():
    llm = DummyLLM(
        model="litellm_proxy/custom-alias",
        reasoning_effort="high",
        capability_overrides={
            "supports_reasoning_effort": True,
            "reasoning_effort_levels": ["low", "medium", "high"],
        },
    )

    out = select_responses_options(llm, user_kwargs={}, include=None, store=False)
    assert out["reasoning"] == {"effort": "high"}

    unsupported = DummyLLM(
        model="litellm_proxy/custom-alias",
        reasoning_effort="max",
        capability_overrides={
            "supports_reasoning_effort": True,
            "reasoning_effort_levels": ["low", "medium", "high"],
        },
    )
    with pytest.raises(LLMBadRequestError, match="Reasoning effort 'max'"):
        select_responses_options(unsupported, user_kwargs={}, include=None, store=False)


def test_proxy_declared_reasoning_effort_levels_are_enforced():
    llm = DummyLLM(
        model="litellm_proxy/custom-alias",
        reasoning_effort="max",
        model_info={
            "_capability_source": "proxy",
            "supports_reasoning_effort": True,
            "reasoning_effort_levels": ["low", "medium", "high"],
        },
    )

    with pytest.raises(LLMBadRequestError, match="Reasoning effort 'max'"):
        select_chat_options(llm, user_kwargs={}, has_tools=False)


def test_available_reasoning_efforts_uses_declared_levels():
    llm = LLM(
        model="litellm_proxy/custom-alias",
        capability_overrides={
            "supports_reasoning_effort": True,
            "reasoning_effort_levels": ["low", "high"],
        },
    )

    assert llm.available_reasoning_efforts() == ("low", "high")


def test_default_high_omitted_when_declared_levels_exclude_it_chat():
    llm = DummyLLM(
        model="litellm_proxy/custom-alias",
        reasoning_effort="high",
        capability_overrides={
            "supports_reasoning_effort": True,
            "reasoning_effort_levels": ["low", "medium"],
        },
    )

    out = select_chat_options(llm, user_kwargs={}, has_tools=False)
    assert "reasoning_effort" not in out


def test_default_high_omitted_when_declared_levels_exclude_it_responses():
    llm = DummyLLM(
        model="litellm_proxy/custom-alias",
        reasoning_effort="high",
        capability_overrides={
            "supports_reasoning_effort": True,
            "reasoning_effort_levels": ["low", "medium"],
        },
    )

    out = select_responses_options(llm, user_kwargs={}, include=None, store=False)
    assert "reasoning" not in out


def test_default_high_omission_survives_model_dump_roundtrip():
    llm = LLM(
        model="litellm_proxy/custom-alias",
        capability_overrides={
            "supports_reasoning_effort": True,
            "reasoning_effort_levels": ["low", "medium"],
        },
    )
    restored = LLM.model_validate(llm.model_dump())
    assert restored.reasoning_effort == "high"

    chat = select_chat_options(restored, user_kwargs={}, has_tools=False)
    assert "reasoning_effort" not in chat
    responses = select_responses_options(
        restored, user_kwargs={}, include=None, store=False
    )
    assert "reasoning" not in responses


def test_extended_thinking_budget_clamped_below_max_tokens():
    """Test that thinking.budget_tokens is clamped to max_output_tokens - 1."""
    # Case 1: extended_thinking_budget exceeds max_output_tokens
    llm = DummyLLM(
        model="claude-sonnet-4-5-20250929",
        max_output_tokens=1000,
        extended_thinking_budget=2000,
    )
    out = select_chat_options(llm, user_kwargs={}, has_tools=True)

    # budget_tokens should be clamped to max_output_tokens - 1 = 999
    assert out.get("thinking") == {
        "type": "enabled",
        "budget_tokens": 999,
    }
    assert out.get("max_tokens") == 1000

    # Case 2: extended_thinking_budget equals max_output_tokens
    llm = DummyLLM(
        model="claude-sonnet-4-5-20250929",
        max_output_tokens=1000,
        extended_thinking_budget=1000,
    )
    out = select_chat_options(llm, user_kwargs={}, has_tools=True)

    # budget_tokens should be clamped to max_output_tokens - 1 = 999
    assert out.get("thinking") == {
        "type": "enabled",
        "budget_tokens": 999,
    }
    assert out.get("max_tokens") == 1000

    # Case 3: extended_thinking_budget is already below max_output_tokens
    llm = DummyLLM(
        model="claude-sonnet-4-5-20250929",
        max_output_tokens=1000,
        extended_thinking_budget=500,
    )
    out = select_chat_options(llm, user_kwargs={}, has_tools=True)

    # budget_tokens should remain as-is
    assert out.get("thinking") == {
        "type": "enabled",
        "budget_tokens": 500,
    }
    assert out.get("max_tokens") == 1000


def test_chat_options_forwards_prompt_cache_key_when_set():
    """Regression test for #2904."""
    llm = LLM(model="gpt-4o")
    assert (
        select_chat_options(
            llm,
            user_kwargs={},
            has_tools=True,
            call_context=LLMCallContext(prompt_cache_key="conv-abc123"),
        ).get("prompt_cache_key")
        == "conv-abc123"
    )


def test_chat_options_omits_prompt_cache_key_when_unset():
    llm = LLM(model="gpt-4o")
    assert "prompt_cache_key" not in select_chat_options(
        llm, user_kwargs={}, has_tools=True
    )


@pytest.mark.parametrize("model", ["claude-opus-4-5-20251101", "gemini/gemini-2.5-pro"])
def test_chat_options_omits_prompt_cache_key_for_unsupported_provider(model: str):
    """Anthropic/Gemini reject `prompt_cache_key` with 400; must not be sent.

    Regression test for the UnsupportedParamsError reported on Anthropic models
    when running against a litellm proxy with `drop_params: false`. The param
    is OpenAI-specific and must be gated on provider support, unlike
    `supports_prompt_cache` which gates Anthropic `cache_control` breakpoints.
    """
    llm = DummyLLM(model=model)
    with llm_call_context_scope(LLMCallContext(prompt_cache_key="conv-abc123")):
        out = select_chat_options(llm, user_kwargs={}, has_tools=True)
    assert "prompt_cache_key" not in out


def test_chat_options_forwards_prompt_cache_key_when_override_enabled():
    """A capability override can force `prompt_cache_key` on for unresolved
    OpenAI proxy aliases where litellm's registry returns no supported params."""
    llm = DummyLLM(
        model="prod/my-openai-alias",
        capability_overrides={"supports_prompt_cache_key": True},
    )
    with llm_call_context_scope(LLMCallContext(prompt_cache_key="conv-abc123")):
        out = select_chat_options(llm, user_kwargs={}, has_tools=True)
    assert out.get("prompt_cache_key") == "conv-abc123"


def test_chat_options_injects_openrouter_headers_via_extra_headers():
    """OpenRouter site/app must flow per-call (issue #3138), not via env."""
    llm = DummyLLM(
        model="openrouter/anthropic/claude-3-5-sonnet",
        openrouter_site_url="https://app.example.com/",
        openrouter_app_name="ExampleApp",
    )
    out = select_chat_options(llm, user_kwargs={}, has_tools=False)
    assert out["extra_headers"]["HTTP-Referer"] == "https://app.example.com/"
    assert out["extra_headers"]["X-Title"] == "ExampleApp"


def test_chat_options_user_extra_headers_win_over_openrouter_defaults():
    """User-supplied extra_headers must override per-call OpenRouter values."""
    llm = DummyLLM(
        model="openrouter/anthropic/claude-3-5-sonnet",
        openrouter_site_url="https://app.example.com/",
        openrouter_app_name="ExampleApp",
        extra_headers={"X-Title": "UserOverride"},
    )
    out = select_chat_options(llm, user_kwargs={}, has_tools=False)
    assert out["extra_headers"]["X-Title"] == "UserOverride"
    # Site URL still injected since user didn't override it
    assert out["extra_headers"]["HTTP-Referer"] == "https://app.example.com/"


def test_chat_options_omits_openrouter_headers_when_unset():
    """Empty site/app must not add extra_headers."""
    llm = DummyLLM(model="gpt-4o")
    out = select_chat_options(llm, user_kwargs={}, has_tools=False)
    assert "extra_headers" not in out


def test_chat_options_sends_openrouter_session_id_for_affinity():
    """OpenRouter keys sticky routing off `session_id` (issue #6164).

    Without it the routing key is derived from the opening messages, which agent
    conversations rewrite as they compact, so later turns lose the warm cache.
    """
    llm = DummyLLM(model="openrouter/meta/muse-glimmer-30b")
    out = select_chat_options(
        llm,
        user_kwargs={},
        has_tools=True,
        call_context=LLMCallContext(session_id="conv-abc123"),
    )
    assert out["extra_body"]["session_id"] == "conv-abc123"
    # litellm-internal tracing header is preserved alongside the affinity param.
    assert out["extra_headers"]["x-litellm-session-id"] == "conv-abc123"


def test_chat_options_sends_openrouter_session_id_from_scope():
    """The ambient conversation scope reaches the OpenRouter affinity param."""
    llm = DummyLLM(model="openrouter/meta/muse-glimmer-30b")
    with llm_call_context_scope(LLMCallContext(session_id="conv-scoped")):
        out = select_chat_options(llm, user_kwargs={}, has_tools=True)
    assert out["extra_body"]["session_id"] == "conv-scoped"


def test_chat_options_sends_openrouter_session_id_from_base_url():
    """A bare OpenRouter model id with an openrouter.ai base URL also qualifies."""
    llm = DummyLLM(model="meta/muse-glimmer-30b")
    llm.base_url = "https://openrouter.ai/api/v1"
    out = select_chat_options(
        llm,
        user_kwargs={},
        has_tools=True,
        call_context=LLMCallContext(session_id="conv-base-url"),
    )
    assert out["extra_body"]["session_id"] == "conv-base-url"


def test_chat_options_preserves_openrouter_provider_routing():
    """Affinity must merge into, not replace, caller-supplied routing."""
    llm = DummyLLM(
        model="openrouter/meta/muse-glimmer-30b",
        litellm_extra_body={
            "provider": {"only": ["deepinfra"], "allow_fallbacks": False}
        },
    )
    out = select_chat_options(
        llm,
        user_kwargs={},
        has_tools=True,
        call_context=LLMCallContext(session_id="conv-abc123"),
    )
    assert out["extra_body"]["session_id"] == "conv-abc123"
    assert out["extra_body"]["provider"] == {
        "only": ["deepinfra"],
        "allow_fallbacks": False,
    }


def test_chat_options_explicit_session_id_wins_over_conversation_id():
    """A caller-supplied affinity id is not overwritten by the conversation id."""
    llm = DummyLLM(
        model="openrouter/meta/muse-glimmer-30b",
        litellm_extra_body={"session_id": "caller-chosen"},
    )
    out = select_chat_options(
        llm,
        user_kwargs={},
        has_tools=True,
        call_context=LLMCallContext(session_id="conv-abc123"),
    )
    assert out["extra_body"]["session_id"] == "caller-chosen"


@pytest.mark.parametrize(
    "model", ["gpt-4o", "claude-opus-4-5-20251101", "gemini/gemini-2.5-pro"]
)
def test_chat_options_omits_openrouter_session_id_for_other_providers(model: str):
    """Non-OpenRouter providers must not receive an OpenRouter-only field."""
    llm = DummyLLM(model=model)
    out = select_chat_options(
        llm,
        user_kwargs={},
        has_tools=True,
        call_context=LLMCallContext(session_id="conv-abc123"),
    )
    assert "extra_body" not in out or "session_id" not in out.get("extra_body", {})


def test_chat_options_omits_openrouter_session_id_when_no_session():
    """No conversation id means no affinity param, even on OpenRouter."""
    llm = DummyLLM(model="openrouter/meta/muse-glimmer-30b")
    out = select_chat_options(llm, user_kwargs={}, has_tools=True)
    assert "extra_body" not in out or "session_id" not in out.get("extra_body", {})
