"""Curated lists of models that are known to work well with OpenHands.

These lists feed the model pickers (agent-server ``/llm/verified-models``) and
the ``openhands/`` provider allowlist. They are meant to be short.

Rule: for each model line, keep only the two latest versions. Variants of a kept
version (``-pro``, ``-mini``, ``-codex``, ``-flash``, dated aliases) stay with it.
Unversioned "current" aliases (for example ``deepseek-chat``, ``kimi-for-coding``)
stay. When a new version lands, drop the oldest one in the same line.
"""

# GPT: 6.3, 6.2, 6.1, 6 and 5.6. Codex: 5.3 and 5.2.
VERIFIED_OPENAI_MODELS = [
    "gpt-6.3-astra",
    "gpt-6.2-sol",
    "gpt-6.2-astra",
    "gpt-6.1-sol",
    "gpt-6.1-terra",
    "gpt-6-sol",
    "gpt-6-luna",
    "gpt-6-astra",
    "gpt-5.6",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-5.3-codex",
    "gpt-5.2-codex",
]

# Opus: 5.5 and 5. Sonnet: 5.5 and 5. Haiku: 5.5 and 4.5.
# Fable: 5.2 and 5.1; 5 remains available for existing users.
VERIFIED_ANTHROPIC_MODELS = [
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-sonnet-5-5",
    "claude-sonnet-5",
    "claude-haiku-5-5",
    "claude-haiku-4-5-20251001",
    "claude-fable-5-2",
    "claude-fable-5-1",
    "claude-fable-5",
]

# Devstral 2512 (two sizes).
VERIFIED_MISTRAL_MODELS = [
    "devstral-2512",
    "devstral-medium-2512",
]

# Gemini 4: Argon, Carbon, Hydrogen and Neon. Pro: 3.1. Flash: 3.8 and 3.7.
# Flash-lite: 3.5 and 3.1.
VERIFIED_GEMINI_MODELS = [
    "gemini-4-argon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    "gemini-4-neon",
    "gemini-3.1-pro",
    "gemini-3.1-pro-preview",
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]

# V4 and V3.2; ``deepseek-chat`` is the current alias.
VERIFIED_DEEPSEEK_MODELS = [
    "deepseek-chat",
    "deepseek-v4-pro",
    "deepseek-v4-flash",
    "deepseek-v4-flash-vision-exp",
    "deepseek-v4.1-flash",
    "deepseek-v3.2-reasoner",
]

# Kimi K3.1, K3 and K2.7; ``kimi-for-coding`` is Moonshot's own alias (direct API
# only; the OpenHands proxy does not serve it, so it is not in the openhands list).
VERIFIED_MOONSHOT_MODELS = [
    "kimi-k3.1-pro",
    "kimi-k3",
    "kimi-k2.7-code",
    "kimi-for-coding",
]

# M4, M3 (incl. flash), and M2.7. Catalog ids stay normalized; the MiniMax API
# id for M4 is ``MiniMax-M4`` (see ``MINIMAX_API_MODEL_IDS``).
VERIFIED_MINIMAX_MODELS = [
    "minimax-m4",
    "minimax-m3.1-flash",
    "minimax-m3",
    "minimax-m2.7",
]

# Official MiniMax presets only. Large is the main model; small is the
# title-generation model. M3 stays in the verified catalog and is not a preset.
OFFICIAL_MINIMAX_PRESETS = {
    "large": "minimax-m4",
    "small": "minimax-m3.1-flash",
}

# Normalized catalog id -> id the MiniMax API expects.
MINIMAX_API_MODEL_IDS = {
    "minimax-m4": "MiniMax-M4",
}

MINIMAX_M4_CONTEXT_WINDOW = 1_000_000
# Recommended ``max_completion_tokens``. The API hard maximum is 262144.
MINIMAX_M4_MAX_OUTPUT_TOKENS = 131_072
MINIMAX_M4_REASONING_EFFORTS = ("low", "medium", "high", "xhigh", "max")
MINIMAX_M4_DEFAULT_REASONING_EFFORT = "max"


def is_minimax_m4_model(model: str | None) -> bool:
    """Whether ``model`` is MiniMax-M4, including provider-prefixed forms."""
    if not model:
        return False
    return model.strip().lower().rsplit("/", 1)[-1] == "minimax-m4"


# GLM 5.4, 5.3 and 5.2.
VERIFIED_GLM_MODELS = [
    "glm-5.4",
    "glm-5.3",
    "glm-5.3-flash",
    "glm-5.3-flashx",
    "glm-5.2",
]

# Nemotron 3.5 and 3.
VERIFIED_NVIDIA_MODELS = [
    "nemotron-3.5-lightning-30b-a3b",
    "nemotron-3.5-super-vl-120b-a12b",
    "nemotron-3.5-bolt-e4b",
    "nemotron-3-nano",
    "nemotron-3-nano-omni-30b-a3b-reasoning",
    "nemotron-3-super-120b-a12b",
    "nemotron-3-ultra-550b-a55b",
]

# Plus: 3.7 and 3.6. Max: 4, 3.8 and 3.7. Flash: 3.8 and 3.7. Omni-flash: 3.8.
# Coder: unversioned.
VERIFIED_QWEN_MODELS = [
    "qwen3.7-plus",
    "qwen3.6-plus",
    "qwen4-max",
    "qwen3.8-max",
    "qwen3.7-max",
    "qwen3.8-flash",
    "qwen3.8-omni-flash",
    "qwen3.7-flash",
    "qwen3-coder-480b",
    "qwen3-coder-next",
    "qwen3-coder-plus",
    "qwen3-coder-flash",
]

# OpenRouter routes other vendors' models. Entries are the OpenRouter id with
# the ``openrouter/`` prefix stripped (so ``anthropic/claude-opus-5`` here
# corresponds to ``openrouter/anthropic/claude-opus-5``). Keep only the frontier
# routes the OpenHands proxy serves, using OpenRouter's actual model ids.
VERIFIED_OPENROUTER_MODELS = [
    "anthropic/claude-opus-5",
    "anthropic/claude-sonnet-5.5",
    "anthropic/claude-sonnet-5",
    "anthropic/claude-haiku-5.5",
    "anthropic/claude-haiku-4.5",
    "anthropic/claude-fable-5.2",
    "openai/gpt-6.2-sol",
    "openai/gpt-6.2-astra",
    "openai/gpt-6.1-sol",
    "openai/gpt-6.1-terra",
    "openai/gpt-6-astra",
    "openai/gpt-5.6-sol",
    "openai/gpt-5.3-codex",
    "openai/gpt-5.2-codex",
    "deepseek/deepseek-chat",
    "deepseek/deepseek-v4-pro",
    "deepseek/deepseek-v4-flash",
    "google/gemini-4-argon",
    "google/gemini-4-carbon",
    "google/gemini-4-hydrogen",
    "google/gemini-4-neon",
    "google/gemini-3.1-pro-preview",
    "google/gemini-3.8-flash",
    "google/gemini-3.7-flash",
    "google/gemini-3.5-flash-lite",
    "moonshotai/kimi-k3.1-pro",
    "moonshotai/kimi-k3",
    "moonshotai/kimi-k2.7-code",
    "mistralai/devstral-2512",
    "qwen/qwen3.8-2.4t-a95b",
    "z-ai/glm-5.3",
    "z-ai/glm-5.3-flash",
    "z-ai/glm-5.3-flashx",
    "z-ai/glm-5.2",
    "minimax/minimax-m3",
]

# DigitalOcean Inference ids (``GET https://inference.do-ai.run/v1/models``).
# Chat Completions models with tool calling only: the gpt-6 line needs the
# Responses API for tools, so it is left out.
VERIFIED_DIGITALOCEAN_MODELS = [
    "anthropic-claude-opus-5.5",
    "anthropic-claude-opus-5",
    "anthropic-claude-sonnet-5.5",
    "anthropic-claude-5-sonnet",
    "openai-gpt-5.6-sol",
    "openai-gpt-5.6-terra",
    "openai-gpt-5.6-luna",
    "deepseek-v4-pro",
    "glm-5.3",
    "glm-5.2",
    "kimi-k3",
    "qwen3.8-max",
]

# What the ``openhands/`` provider serves. Same rule; every entry must also be in
# a provider list above, except OpenHands-only models.
VERIFIED_OPENHANDS_MODELS = [
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-sonnet-5-5",
    "claude-sonnet-5",
    "claude-fable-5-2",
    "claude-fable-5-1",
    "claude-fable-5",
    "gpt-6.2-sol",
    "gpt-6.2-astra",
    "gpt-6.1-sol",
    "gpt-6.1-terra",
    "gpt-6-sol",
    "gpt-6-luna",
    "gpt-6-astra",
    "gpt-5.6",
    "gpt-5.3-codex",
    "gpt-5.2-codex",
    "minimax-m4",
    "minimax-m3.1-flash",
    "minimax-m3",
    "minimax-m2.7",
    "gemini-3.1-pro",
    "gemini-3.1-pro-preview",
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.5-flash-lite",
    "deepseek-chat",
    "deepseek-v4-pro",
    "deepseek-v4-flash",
    "deepseek-v4-flash-vision-exp",
    "deepseek-v4.1-flash",
    "deepseek-v3.2-reasoner",
    "kimi-k3.1-pro",
    "kimi-k3",
    "kimi-k2.7-code",
    "devstral-2512",
    "devstral-medium-2512",
    # The proxy does not serve ``glm-5.3`` or ``glm-5.3-flashx``; they stay in
    # the GLM, OpenRouter and DigitalOcean lists.
    "glm-5.3-flash",
    "glm-5.2",
    "nemotron-3.5-lightning-30b-a3b",
    "nemotron-3-nano",
    "nemotron-3-super-120b-a12b",
    "nemotron-3-ultra-550b-a55b",
    "qwen3.7-plus",
    "qwen3.6-plus",
    "qwen4-max",
    "qwen3.8-max",
    "qwen3.7-max",
    "qwen3.8-flash",
    "qwen3.7-flash",
    "qwen3-coder-480b",
    "qwen3-coder-next",
    "qwen3-coder-plus",
    "qwen3-coder-flash",
    "trinity-large-thinking",
]


VERIFIED_MODELS = {
    "openhands": VERIFIED_OPENHANDS_MODELS,
    "anthropic": VERIFIED_ANTHROPIC_MODELS,
    "openai": VERIFIED_OPENAI_MODELS,
    "mistral": VERIFIED_MISTRAL_MODELS,
    "gemini": VERIFIED_GEMINI_MODELS,
    "deepseek": VERIFIED_DEEPSEEK_MODELS,
    "moonshot": VERIFIED_MOONSHOT_MODELS,
    "minimax": VERIFIED_MINIMAX_MODELS,
    "glm": VERIFIED_GLM_MODELS,
    "nvidia": VERIFIED_NVIDIA_MODELS,
    "qwen": VERIFIED_QWEN_MODELS,
    "openrouter": VERIFIED_OPENROUTER_MODELS,
    "digitalocean": VERIFIED_DIGITALOCEAN_MODELS,
}
