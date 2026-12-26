from __future__ import annotations

from typing import TYPE_CHECKING, Any

from openhands.sdk.llm.exceptions import LLMBadRequestError


if TYPE_CHECKING:
    from openhands.sdk.llm.llm import LLM
    from openhands.sdk.llm.utils.model_features import ModelFeatures


def apply_defaults_if_absent(
    user_kwargs: dict[str, Any], defaults: dict[str, Any]
) -> dict[str, Any]:
    """Return a new dict with defaults applied when keys are absent.

    - Pure and deterministic; does not mutate inputs
    - Only applies defaults when the key is missing and default is not None
    - Does not alter user-provided values
    """
    out = dict(user_kwargs)
    for key, value in defaults.items():
        if key not in out and value is not None:
            out[key] = value
    return out


def apply_extra_headers(user_kwargs: dict[str, Any], llm: LLM) -> dict[str, Any]:
    """Return a new dict with the LLM's extra headers applied.

    Propagates ``llm.extra_headers`` when the caller did not set its own, then
    merges the OpenRouter attribution headers. These go through ``extra_headers``
    rather than ``os.environ`` so they don't leak across conversations in a
    multi-tenant server (see issue #3138). User-supplied headers win.

    - Pure and deterministic; does not mutate inputs
    """
    out = dict(user_kwargs)

    if llm.extra_headers is not None and "extra_headers" not in out:
        out["extra_headers"] = dict(llm.extra_headers)

    openrouter_headers = llm._openrouter_headers()
    if openrouter_headers:
        existing = out.get("extra_headers") or {}
        out["extra_headers"] = {**openrouter_headers, **existing}

    return out


def apply_extra_body(user_kwargs: dict[str, Any], llm: LLM) -> dict[str, Any]:
    """Return a new dict with the user-provided ``extra_body`` passed through.

    - Pure and deterministic; does not mutate inputs
    """
    out = dict(user_kwargs)
    if llm.litellm_extra_body:
        out["extra_body"] = llm.litellm_extra_body
    return out


def resolve_reasoning_effort(llm: LLM, model_features: ModelFeatures) -> str | None:
    """Return the validated reasoning effort for a request.

    Explicitly declared model/profile effort values are authoritative: an
    unsupported configured value fails clearly instead of being forwarded.
    When no value set is declared, existing behavior is preserved.
    """
    requested = llm.reasoning_effort
    if not model_features.supports_reasoning_effort or requested is None:
        return None
    levels = model_features.reasoning_effort_levels
    if levels is not None and requested not in levels:
        if requested == "high":
            return None
        allowed = ", ".join(levels) if levels else "(none)"
        raise LLMBadRequestError(
            f"Reasoning effort {requested!r} is not supported for "
            f"model {llm.model!r}. Declared reasoning-effort levels: {allowed}."
        )
    return requested


def is_openrouter(llm: LLM) -> bool:
    """Return whether this LLM routes through OpenRouter.

    Matches the ``openrouter/`` model prefix and the ``openrouter.ai`` base URL
    that the OpenRouter runtime-metadata resolver also keys off, so the two
    agree on what counts as OpenRouter.
    """
    model = llm.model or ""
    base_url = llm.base_url or ""
    return model.startswith("openrouter/") or "openrouter.ai" in base_url
