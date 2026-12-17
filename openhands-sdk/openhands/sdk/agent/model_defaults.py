"""Model-aware agent harness defaults (toolset, prompt preset, schema metadata).

Mirrors :mod:`openhands.sdk.llm.utils.model_features` by resolving harness-level
defaults through a four-layer precedence chain:

1. ``caller`` — explicit overrides passed by the caller.
2. ``endpoint`` — ``agent_defaults`` declared in endpoint ``model_info`` metadata
   (when ``_capability_source != "litellm"``).
3. ``sdk`` — curated ordered ``fnmatch`` rules keyed on normalized model names
   and canonical model identifiers.
4. ``default`` — standard OpenHands defaults (``file_editor``, ``PromptPreset.DEFAULT``,
   ``include_action_summary=True``, ``include_security_risk_prediction=True``,
   ``include_task_tracker=True``).

Stores canonical tool *spec names* (never ``openhands.tools`` classes) so
``openhands-sdk`` remains decoupled from ``openhands-tools``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any

from openhands.sdk.context.prompts.presets import PromptPreset
from openhands.sdk.llm.utils.model_features import _normalize_model_for_litellm


if TYPE_CHECKING:
    from openhands.sdk.llm.llm import LLM


__all__ = [
    "CONCISE_FLAT_FILE_PROMPT",
    "ModelAgentDefaults",
    "get_agent_defaults",
    "get_agent_defaults_for_llm",
    "prompt_filename_for_preset",
]


CONCISE_FLAT_FILE_PROMPT = "system_prompt_concise_flat_file.j2"

_FILENAME_BY_PRESET: dict[PromptPreset, str] = {
    PromptPreset.DEFAULT: "system_prompt.j2",
    PromptPreset.PLANNING: "system_prompt_planning.j2",
    PromptPreset.PROJECT_COORDINATOR: "system_prompt_project_coordinator.j2",
    PromptPreset.PROJECT_WORKER: "system_prompt_project_worker.j2",
    PromptPreset.CONCISE_FLAT_FILE: CONCISE_FLAT_FILE_PROMPT,
}


def prompt_filename_for_preset(preset: PromptPreset) -> str:
    """Return the built-in ``system_prompt_filename`` sentinel for ``preset``."""
    return _FILENAME_BY_PRESET[preset]


@dataclass(frozen=True)
class ModelAgentDefaults:
    """Resolved model-appropriate agent harness defaults."""

    file_tools: tuple[str, ...] = ("file_editor",)
    prompt_preset: PromptPreset = PromptPreset.DEFAULT
    include_action_summary: bool = True
    include_security_risk_prediction: bool = True
    include_task_tracker: bool = True
    sources: Mapping[str, str] = field(default_factory=dict)

    @property
    def system_prompt_filename(self) -> str:
        """Built-in ``system_prompt_filename`` sentinel for :attr:`prompt_preset`."""
        return prompt_filename_for_preset(self.prompt_preset)


_FLAT_FILE_LEAN_DEFAULTS: dict[str, Any] = {
    "file_tools": ("file_tool_set",),
    "prompt_preset": PromptPreset.CONCISE_FLAT_FILE,
    "include_action_summary": False,
    "include_task_tracker": False,
}

# Curated, ordered harness defaults. Later matches override earlier ones,
# matching ``_MODEL_CAPABILITIES`` in ``model_features.py``. Only tool names
# registered by default in ``openhands.tools`` (``file_editor``, ``file_tool_set``)
# should appear here so auto-selection never yields unregistered tools.
_MODEL_AGENT_DEFAULTS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("inkling*", _FLAT_FILE_LEAN_DEFAULTS),
    ("ripple*", _FLAT_FILE_LEAN_DEFAULTS),
    ("qwen*", _FLAT_FILE_LEAN_DEFAULTS),
    ("deepseek*", _FLAT_FILE_LEAN_DEFAULTS),
    ("kimi*", _FLAT_FILE_LEAN_DEFAULTS),
    ("minimax*", _FLAT_FILE_LEAN_DEFAULTS),
    ("glm*", _FLAT_FILE_LEAN_DEFAULTS),
)


def _match_identity(model: str | None) -> tuple[str, str]:
    route = (_normalize_model_for_litellm(model) or "").lower()
    identity = route if route.startswith("custom/") else route.rsplit("/", 1)[-1]
    identity = re.sub(
        r"^(?:(?:us|eu|apac|global)\.)?"
        r"(?:anthropic|openai|moonshotai)[.-]",
        "",
        identity,
    )
    return route, identity


def _owned_agent_defaults(
    model: str | None,
    canonical_name: str | None = None,
) -> dict[str, Any]:
    candidates: list[tuple[str, str, str]] = []
    for raw in (canonical_name, model):
        if raw:
            route, identity = _match_identity(raw)
            candidates.append((raw.strip().lower(), route, identity))

    values: dict[str, Any] = {}
    for pattern, defaults in _MODEL_AGENT_DEFAULTS:
        for raw_lower, route, identity in candidates:
            target = route if "/" in pattern else identity
            if fnmatchcase(target, pattern) or (
                "/" in pattern and fnmatchcase(raw_lower, pattern)
            ):
                values.update(defaults)
                break
    return values


def _coerce_file_tools(value: Any) -> tuple[str, ...] | None:
    if isinstance(value, (list, tuple)) and value:
        if all(isinstance(item, str) and item.strip() for item in value):
            return tuple(item.strip() for item in value)
    return None


def _coerce_prompt_preset(value: Any) -> PromptPreset | None:
    if isinstance(value, PromptPreset):
        return value
    if isinstance(value, str):
        try:
            return PromptPreset(value.strip().lower())
        except ValueError:
            return None
    return None


def _coerce_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _endpoint_agent_defaults(
    model_info: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    if not model_info:
        return None
    # Only trust explicit endpoint declarations, not static LiteLLM catalog rows.
    if model_info.get("_capability_source") == "litellm":
        return None
    raw = model_info.get("agent_defaults")
    return raw if isinstance(raw, Mapping) else None


def get_agent_defaults(
    model: str | None,
    *,
    model_info: Mapping[str, Any] | None = None,
    overrides: Mapping[str, Any] | None = None,
    canonical_name: str | None = None,
) -> ModelAgentDefaults:
    """Resolve model-appropriate agent defaults with caller > endpoint > sdk > default.

    Args:
        model: Model identifier string (e.g. ``"deepseek/deepseek-v3"``).
        model_info: Optional endpoint metadata dict; ``agent_defaults`` entries are
            honored when ``_capability_source != "litellm"``.
        overrides: Optional caller-supplied field overrides.
        canonical_name: Optional canonical model name (e.g. from
            ``LLM.model_canonical_name``) used when ``model`` is an alias.
    """
    endpoint = _endpoint_agent_defaults(model_info)
    owned = _owned_agent_defaults(model, canonical_name=canonical_name)
    sources: dict[str, str] = {}

    def resolve(key: str, coerce: Any, fallback: Any) -> Any:
        layers = (
            ("caller", overrides),
            ("endpoint", endpoint),
            ("sdk", owned),
        )
        for source_name, mapping in layers:
            if mapping is not None and key in mapping:
                coerced = coerce(mapping[key])
                if coerced is not None:
                    sources[key] = source_name
                    return coerced
        sources[key] = "default"
        return fallback

    return ModelAgentDefaults(
        file_tools=resolve("file_tools", _coerce_file_tools, ("file_editor",)),
        prompt_preset=resolve(
            "prompt_preset", _coerce_prompt_preset, PromptPreset.DEFAULT
        ),
        include_action_summary=resolve("include_action_summary", _coerce_bool, True),
        include_security_risk_prediction=resolve(
            "include_security_risk_prediction", _coerce_bool, True
        ),
        include_task_tracker=resolve("include_task_tracker", _coerce_bool, True),
        sources=sources,
    )


def get_agent_defaults_for_llm(
    llm: LLM,
    *,
    overrides: Mapping[str, Any] | None = None,
) -> ModelAgentDefaults:
    """Resolve :class:`ModelAgentDefaults` for an :class:`LLM` instance."""
    return get_agent_defaults(
        llm.model,
        model_info=llm.model_info,
        overrides=overrides,
        canonical_name=llm.model_canonical_name,
    )
