import sys
from unittest.mock import patch

import litellm
from pydantic import SecretStr

from openhands.sdk.llm.utils.unverified_models import (
    _list_bedrock_foundation_models,
    get_supported_llm_models,
    get_unverified_models,
)
from openhands.sdk.llm.utils.verified_models import (
    VERIFIED_MODELS,
    VERIFIED_OPENAI_MODELS,
    VERIFIED_OPENHANDS_MODELS,
)


def test_organize_models_and_providers():
    models = [
        "openai/gpt-5.6",
        "anthropic/claude-sonnet-5",
        "gpt-5.3-codex",
        "gpt-6-astra",
        "devstral-2512",
        "mistral/devstral-2512",
        "anthropic.claude-3-5",  # Ignore dot separator for anthropic
        "unknown-model",
        "custom-provider/custom-model",  # invalid provider -> bucketed under "other"
        "us.anthropic.claude-3-5-sonnet-20241022-v2:0",  # invalid provider prefix
        "1024-x-1024/gpt-image-1.5",  # invalid provider prefix
        "openai/another-model",
    ]

    with patch(
        "openhands.sdk.llm.utils.unverified_models.get_supported_llm_models",
        return_value=models,
    ):
        result = get_unverified_models()

        assert "openai" in result
        assert "anthropic" not in result  # don't include verified models
        assert "mistral" not in result
        assert "other" in result

        assert len(result["openai"]) == 1
        assert "another-model" in result["openai"]

        assert len(result["other"]) == 4
        assert "unknown-model" in result["other"]
        assert "custom-provider/custom-model" in result["other"]
        assert "us.anthropic.claude-3-5-sonnet-20241022-v2:0" in result["other"]
        assert "1024-x-1024/gpt-image-1.5" in result["other"]


def test_list_bedrock_models_without_boto3(monkeypatch):
    """Should warn and return empty list if boto3 is missing."""
    # Pretend boto3 is not installed
    monkeypatch.setitem(sys.modules, "boto3", None)

    # Mock the logger to verify warning is called
    with patch("openhands.sdk.llm.utils.unverified_models.logger") as mock_logger:
        result = _list_bedrock_foundation_models("us-east-1", "key", "secret")

    assert result == []
    mock_logger.warning.assert_called_once_with(
        "boto3 is not installed. To use Bedrock models,"
        "install with: openhands-sdk[boto3]"
    )


def test_list_bedrock_models_with_boto3(monkeypatch):
    """Should return prefixed bedrock model IDs if boto3 is present."""

    class FakeClient:
        def list_foundation_models(self, **kwargs):
            return {"modelSummaries": [{"modelId": "anthropic.claude-3"}]}

    class FakeBoto3:
        def client(self, *args, **kwargs):
            return FakeClient()

    # Inject fake boto3
    monkeypatch.setitem(sys.modules, "boto3", FakeBoto3())

    result = _list_bedrock_foundation_models("us-east-1", "key", "secret")

    assert result == ["bedrock/anthropic.claude-3"]


def test_openhands_models_all_have_provider_list():
    """Every model in VERIFIED_OPENHANDS_MODELS must also appear in at least one
    provider-specific list so that the UI can display it under its actual provider.

    Exception: models that are only available through the OpenHands provider
    (e.g. ``trinity-large-thinking``) are not exposed under any other provider.
    """
    openhands_only_models = {"trinity-large-thinking"}

    provider_models = set()
    for provider, models in VERIFIED_MODELS.items():
        if provider == "openhands":
            continue
        provider_models.update(models)

    missing = [
        m
        for m in VERIFIED_OPENHANDS_MODELS
        if m not in provider_models and m not in openhands_only_models
    ]
    assert not missing, (
        f"Models in VERIFIED_OPENHANDS_MODELS missing from any provider list: {missing}"
    )


def test_gpt_5_6_models_are_verified_for_openai():
    assert {
        "gpt-5.6",
        "gpt-5.6-sol",
        "gpt-5.6-terra",
        "gpt-5.6-luna",
        "gpt-6-astra",
    }.issubset(VERIFIED_OPENAI_MODELS)


def test_kimi_k3_and_claude_opus_5_are_verified():
    assert "kimi-k3" in VERIFIED_MODELS["moonshot"]
    assert "kimi-k3" in VERIFIED_OPENHANDS_MODELS
    assert "claude-opus-5" in VERIFIED_MODELS["anthropic"]
    assert "claude-opus-5" in VERIFIED_OPENHANDS_MODELS


def test_openrouter_is_a_verified_provider():
    """OpenRouter must be a verified provider (alongside openai/openhands) so the
    provider picker shows it as verified on the local backend. Its entries are
    namespaced ids with the ``openrouter/`` prefix stripped.
    """
    assert "openrouter" in VERIFIED_MODELS
    # The picker treats any key in VERIFIED_MODELS as a verified provider, so a
    # non-empty list is required for the OpenRouter section to render models.
    assert VERIFIED_MODELS["openrouter"]
    assert "anthropic/claude-opus-5" in VERIFIED_MODELS["openrouter"]
    assert "openai/gpt-6-astra" in VERIFIED_MODELS["openrouter"]
    # Entries must be real catalog ids (no alias-only ids like ``openai/gpt-5.6``).
    assert "openai/gpt-5.6-sol" in VERIFIED_MODELS["openrouter"]
    # Entries must not carry the openrouter/ prefix (it is the provider key).
    assert not any(m.startswith("openrouter/") for m in VERIFIED_MODELS["openrouter"])


def test_openrouter_models_remain_discoverable_without_litellm_catalog(monkeypatch):
    monkeypatch.setattr(
        litellm,
        "model_list",
        ["deepseek/deepseek-chat", "bedrock/anthropic.claude-3"],
    )
    monkeypatch.setattr(litellm, "model_cost", {})

    models = get_supported_llm_models()

    assert "openrouter/deepseek/deepseek-chat" in models
    assert "deepseek/deepseek-chat" in models
    assert "bedrock/anthropic.claude-3" not in models
    assert "openrouter/openai/gpt-5.6" not in models
    assert "openrouter" not in get_unverified_models()


def test_bedrock_ids_without_bedrock_prefix_are_excluded(monkeypatch):
    """LiteLLM files Bedrock ids like ``deepseek.r1-v1:0`` under a Bedrock
    provider; they must not leak into the list as other providers' models."""
    monkeypatch.setattr(litellm, "model_list", ["deepseek/deepseek-chat"])
    monkeypatch.setattr(
        litellm,
        "model_cost",
        {
            "deepseek.r1-v1:0": {"litellm_provider": "bedrock_converse"},
            "anthropic.claude-v2:1": {"litellm_provider": "bedrock"},
            "us.anthropic.claude-3-5-haiku-20241022-v1:0": {
                "litellm_provider": "bedrock_converse"
            },
            "bedrock_mantle/openai.gpt-oss-120b": {
                "litellm_provider": "bedrock_mantle"
            },
            "deepseek/deepseek-chat": {"litellm_provider": "deepseek"},
            "claude-3-5-haiku-20241022": {"litellm_provider": "anthropic"},
        },
    )

    models = get_supported_llm_models()

    assert "deepseek/deepseek-chat" in models
    assert "claude-3-5-haiku-20241022" in models
    assert not any(".claude-" in m or m.startswith("deepseek.") for m in models)
    assert not any(m.startswith("bedrock") for m in models)


def test_bedrock_models_from_aws_are_kept_when_credentials_are_set(monkeypatch):
    monkeypatch.setattr(litellm, "model_list", [])
    monkeypatch.setattr(
        litellm,
        "model_cost",
        {"deepseek.r1-v1:0": {"litellm_provider": "bedrock_converse"}},
    )
    with patch(
        "openhands.sdk.llm.utils.unverified_models._list_bedrock_foundation_models",
        return_value=["bedrock/deepseek.r1-v1:0"],
    ):
        models = get_supported_llm_models(
            "us-east-1", SecretStr("key"), SecretStr("secret")
        )

    assert "bedrock/deepseek.r1-v1:0" in models
    assert "deepseek.r1-v1:0" not in models


def test_nemotron_3_super_uses_full_infra_name():
    """The verified Nemotron Super entry must match the infra model name
    (``nemotron-3-super-120b-a12b``) and the short alias should not be listed.
    """
    full_name = "nemotron-3-super-120b-a12b"
    assert full_name in VERIFIED_MODELS["nvidia"]
    assert full_name in VERIFIED_OPENHANDS_MODELS
    for provider, models in VERIFIED_MODELS.items():
        assert "nemotron-3-super" not in models, (
            f"Short alias 'nemotron-3-super' should not be in provider {provider!r}"
        )


def test_openhands_haiku_uses_full_infra_name():
    """The OpenHands proxy serves dated snapshots for some Anthropic models
    (``claude-haiku-4-5-20251001``); bare aliases that the proxy does not know
    must not be offered under the OpenHands provider.
    """
    assert "claude-haiku-4-5" not in VERIFIED_OPENHANDS_MODELS
    # VERIFIED_ANTHROPIC_MODELS keeps the dated name; direct-Anthropic BYOK is fine.
    assert "claude-haiku-4-5-20251001" in VERIFIED_MODELS["anthropic"]


def test_openhands_glm_models_are_ones_the_proxy_serves():
    """The OpenHands proxy rejects ``glm-5.3`` and ``glm-5.3-flashx`` with
    "Invalid model name", so they must not be offered under the OpenHands
    provider. Direct GLM keeps them.
    """
    openhands_glm = {m for m in VERIFIED_OPENHANDS_MODELS if m.startswith("glm-")}
    assert openhands_glm == {"glm-5.3-flash", "glm-5.2"}
    assert {"glm-5.3", "glm-5.3-flashx"} <= set(VERIFIED_MODELS["glm"])


def test_verified_lists_keep_two_latest_versions_per_line():
    """Check the curation rule for every provider: the two latest versions of a
    line are present and the version before them is gone (see the module
    docstring and ``llm/utils/AGENTS.md``). Update the table when a new version
    lands.
    """
    expectations = {
        "openai": (
            {
                "gpt-6.3-astra",
                "gpt-6.2-sol",
                "gpt-6.2-astra",
                "gpt-6.1-terra",
                "gpt-6-astra",
                "gpt-5.6",
            },
            {"gpt-5.5", "gpt-5.4", "gpt-4o", "o3"},
        ),
        "anthropic": (
            {
                "claude-opus-5-5",
                "claude-opus-5",
                "claude-sonnet-5-5",
                "claude-sonnet-5",
                "claude-haiku-5-5",
            },
            {"claude-opus-4-8", "claude-opus-4-7", "claude-sonnet-4-6"},
        ),
        "mistral": (
            {"devstral-2512", "devstral-medium-2512"},
            {"devstral-medium-2507"},
        ),
        "gemini": (
            {
                "gemini-4-argon",
                "gemini-4-carbon",
                "gemini-4-hydrogen",
                "gemini-4-neon",
                "gemini-3.8-flash",
            },
            {"gemini-3.6-flash"},
        ),
        "deepseek": ({"deepseek-v4-pro", "deepseek-v3.2-reasoner"}, set()),
        "moonshot": ({"kimi-k3.1-pro", "kimi-k3", "kimi-k2.7-code"}, {"kimi-k2.6"}),
        "minimax": (
            {"minimax-m4", "minimax-m3.1-flash", "minimax-m3", "minimax-m2.7"},
            {"minimax-m2.5"},
        ),
        "glm": ({"glm-5.3", "glm-5.2"}, {"glm-5.1"}),
        "nvidia": (
            {
                "nemotron-3.5-lightning-30b-a3b",
                "nemotron-3.5-super-vl-120b-a12b",
                "nemotron-3.5-bolt-e4b",
                "nemotron-3-nano",
            },
            set(),
        ),
        "qwen": (
            {"qwen4-max", "qwen3.8-max", "qwen3.7-max", "qwen3.8-omni-flash"},
            {"qwen3-max", "qwen3-6-plus"},
        ),
        # OpenRouter routes other vendors' models, so entries are namespaced
        # ids (``anthropic/claude-opus-5``) rather than bare model names.
        "openrouter": (
            {"anthropic/claude-opus-5", "openai/gpt-6-astra"},
            {"anthropic/claude-opus-4-7"},
        ),
        "digitalocean": (
            {"anthropic-claude-opus-5.5", "anthropic-claude-opus-5"},
            {"anthropic-claude-opus-4.8", "openai-gpt-6-astra"},
        ),
    }
    assert set(expectations) == set(VERIFIED_MODELS) - {"openhands"}
    for provider, (present, absent) in expectations.items():
        models = set(VERIFIED_MODELS[provider])
        assert present <= models, f"{provider}: missing {present - models}"
        assert not (absent & models), f"{provider}: stale {absent & models}"
    assert {"gpt-6-astra", "gpt-5.6", "claude-opus-5-5", "claude-opus-5"} <= set(
        VERIFIED_OPENHANDS_MODELS
    )
    assert not {"gpt-5.5", "claude-opus-4-8", "claude-opus-4-7", "minimax-m2.5"} & set(
        VERIFIED_OPENHANDS_MODELS
    )


def test_official_minimax_presets_are_the_large_and_small_pair():
    """M4 is the large preset and M3.1-Flash the small one; M3 stays verified."""
    from openhands.sdk.llm.utils.verified_models import (
        MINIMAX_API_MODEL_IDS,
        OFFICIAL_MINIMAX_PRESETS,
        VERIFIED_MINIMAX_MODELS,
    )

    assert OFFICIAL_MINIMAX_PRESETS == {
        "large": "minimax-m4",
        "small": "minimax-m3.1-flash",
    }
    assert set(OFFICIAL_MINIMAX_PRESETS.values()) <= set(VERIFIED_MINIMAX_MODELS)
    assert "minimax-m3" in VERIFIED_MINIMAX_MODELS
    assert "minimax-m3" not in OFFICIAL_MINIMAX_PRESETS.values()
    assert MINIMAX_API_MODEL_IDS["minimax-m4"] == "MiniMax-M4"


def test_trinity_model_is_openhands_only():
    """trinity-large-thinking should be available only via the OpenHands provider
    and must not be listed under any other provider.
    """
    assert "trinity-large-thinking" in VERIFIED_OPENHANDS_MODELS
    assert "trinity" not in VERIFIED_MODELS
    for provider, models in VERIFIED_MODELS.items():
        if provider == "openhands":
            continue
        assert "trinity-large-thinking" not in models, (
            f"trinity-large-thinking should not be in provider list {provider!r}"
        )
