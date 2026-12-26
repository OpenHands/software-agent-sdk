from __future__ import annotations

from typing import TYPE_CHECKING, Any

from openhands.sdk.llm.call_context import (
    apply_llm_call_context,
    resolve_llm_call_context,
)
from openhands.sdk.llm.options.common import (
    apply_defaults_if_absent,
    apply_extra_body,
    apply_extra_headers,
    is_openrouter,
    resolve_reasoning_effort,
)


if TYPE_CHECKING:
    from openhands.sdk.llm.call_context import LLMCallContext
    from openhands.sdk.llm.utils.litellm_provider import LLMProvider


def select_responses_options(
    llm,
    user_kwargs: dict[str, Any],
    *,
    include: list[str] | None,
    store: bool | None,
    call_context: LLMCallContext | None = None,
    gateway_provider: LLMProvider | None = None,
) -> dict[str, Any]:
    """Behavior-preserving extraction of _normalize_responses_kwargs."""
    # Apply defaults for keys that are not forced by policy
    # Note: max_output_tokens is not supported in subscription mode
    defaults = {}
    if not llm.is_subscription:
        defaults["max_output_tokens"] = llm.effective_max_output_tokens
    out = apply_defaults_if_absent(user_kwargs, defaults)

    model_features = llm._model_features()
    if not llm.is_subscription and model_features.supports_sampling_params is False:
        out.pop("temperature", None)
        out.pop("top_p", None)
        out.pop("top_k", None)
    elif not llm.is_subscription and llm.temperature is not None:
        out.setdefault("temperature", llm.temperature)
    out["tool_choice"] = "auto"

    out = apply_extra_headers(out, llm)

    # Store defaults to False (stateless) unless explicitly provided
    if store is not None:
        out["store"] = bool(store)
    else:
        out.setdefault("store", False)

    supports_reasoning = model_features.supports_reasoning_effort
    if not llm.is_subscription:
        include_list = list(include) if include is not None else []

        if (
            not out.get("store", False)
            and llm.enable_encrypted_reasoning
            and supports_reasoning
        ):
            if "reasoning.encrypted_content" not in include_list:
                include_list.append("reasoning.encrypted_content")
        if include_list:
            out["include"] = include_list

    effective_effort = resolve_reasoning_effort(llm, model_features)
    if effective_effort and supports_reasoning:
        out["reasoning"] = {"effort": effective_effort}
        if llm.reasoning_summary and not llm.is_subscription:
            out["reasoning"]["summary"] = llm.reasoning_summary

    # Send prompt_cache_retention only if model supports it
    # Note: prompt_cache_retention is not supported in subscription mode
    if (
        not llm.is_subscription
        and model_features.supports_prompt_cache_retention
        and llm.prompt_cache_retention
    ):
        out["prompt_cache_retention"] = llm.prompt_cache_retention

    out = apply_extra_body(out, llm)
    context = resolve_llm_call_context(call_context)
    apply_llm_call_context(
        out,
        context,
        supports_prompt_cache_key=model_features.supports_prompt_cache_key,
        openrouter=is_openrouter(llm),
        gateway_provider=gateway_provider,
        codex_subscription=llm.is_subscription,
    )

    return out
