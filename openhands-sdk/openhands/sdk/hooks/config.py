"""Hook configuration loading and management."""

import json
import logging
import re
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, Field, model_validator

from openhands.sdk.hooks.types import HookEventType
from openhands.sdk.utils.path import get_user_persistence_dir


logger = logging.getLogger(__name__)


def _pascal_to_snake(name: str) -> str:
    """Convert PascalCase to snake_case."""
    # Insert underscore before uppercase letters and lowercase everything
    result = re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()
    return result


# Valid snake_case field names for hook events.
# This is the single source of truth for hook event types.
HOOK_EVENT_FIELDS: frozenset[str] = frozenset(
    {
        "pre_tool_use",
        "post_tool_use",
        "user_prompt_submit",
        "session_start",
        "session_end",
        "stop",
    }
)


class HookType(StrEnum):
    """Types of hooks that can be executed."""

    COMMAND = "command"  # Shell command executed via subprocess
    PROMPT = "prompt"  # Single-completion LLM evaluation
    AGENT = "agent"  # Agent-based evaluation with tool access


class HookDefinition(BaseModel):
    """A single hook definition."""

    type: HookType = HookType.COMMAND
    name: str | None = None
    # `command` is kept a non-nullable string that is always present in the
    # serialized output and reported as required in the JSON schema (see
    # __get_pydantic_json_schema__). This preserves the published REST response
    # contract for ConversationInfo.hook_config: making it optional/nullable
    # would be flagged as a breaking change by the oasdiff REST API check.
    # Command-less hook types (PROMPT/AGENT) simply leave it as "".
    command: str = ""
    prompt: str | None = None
    system_prompt: str | None = None
    tools: list[str] = Field(default_factory=list)
    timeout: int = 60
    max_iterations: int = 3
    async_: bool = Field(default=False, alias="async")  # 'async' is a reserved keyword
    on_failure: Literal["continue", "block"] = Field(
        default="continue",
        validation_alias=AliasChoices("on_failure", "onFailure"),
        description="'block' makes a failure of this hook block, as exit 2 does.",
    )
    plugin_root: str | None = Field(
        default=None,
        description=(
            "Resolved root directory of the plugin that supplied this hook. Set by "
            "the plugin loader rather than in hooks.json, and exported to command "
            "hooks as the PLUGIN_ROOT environment variable. None for hooks that do "
            "not come from a plugin."
        ),
    )

    model_config = {
        "populate_by_name": True,  # Allow both 'async' and 'async_' in input
    }

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema, handler):  # type: ignore[override]
        # Report `command` as a required, non-defaulted string to keep the
        # published REST response contract identical to releases where the field
        # had no default. The runtime default ("") only eases construction of
        # command-less hook types; it never surfaces as null in responses.
        json_schema = handler(core_schema)
        json_schema = handler.resolve_ref_schema(json_schema)
        command_schema = json_schema.get("properties", {}).get("command")
        if command_schema is not None:
            command_schema.pop("default", None)
        required = json_schema.setdefault("required", [])
        if "command" not in required:
            required.append("command")
        return json_schema

    @model_validator(mode="after")
    def _validate_type_fields(self) -> "HookDefinition":
        if self.type == HookType.COMMAND and not self.command:
            raise ValueError("'command' is required when type is 'command'")
        if self.type == HookType.PROMPT and not self.prompt:
            raise ValueError("'prompt' is required when type is 'prompt'")
        if self.type == HookType.PROMPT and self.command:
            raise ValueError("'command' must not be set when type is 'prompt'")
        if self.type == HookType.PROMPT and self.async_:
            raise ValueError("'async' is not supported for prompt hooks")
        if self.type == HookType.AGENT and self.command:
            raise ValueError(
                "'command' must not be set when type is 'agent'; "
                "use 'system_prompt' instead"
            )
        if self.type == HookType.AGENT and self.async_:
            raise ValueError("'async' is not supported for agent hooks")
        if self.async_ and self.on_failure == "block":
            logger.warning(
                f"Hook {self.display_command!r} sets 'onFailure: block' with "
                "'async': an async hook runs in the background and can never block"
            )
        return self

    @property
    def display_command(self) -> str:
        """Human-readable label for this hook used in logs and events."""
        if self.command:
            return self.command
        prefix = f"{self.type.value}-hook"
        if self.name is not None:
            return f"{prefix}:{self.name}"
        if self.type == HookType.PROMPT and self.prompt:
            return f"{prefix}:{self.prompt[:20]}"
        if self.type == HookType.AGENT and self.system_prompt:
            return f"{prefix}:{self.system_prompt[:20]}"
        return f"{prefix}:{self.type.value}"


def _explicit_regex(matcher: str) -> str | None:
    if len(matcher) > 2 and matcher[0] == matcher[-1] == "/":
        return matcher[1:-1]
    return None


class HookMatcher(BaseModel):
    """Matches events to hooks based on patterns.

    Supports exact match, wildcard (*), and regex (auto-detected or /pattern/).
    """

    matcher: str = "*"
    hooks: list[HookDefinition] = Field(default_factory=list)

    # Regex metacharacters that indicate a pattern should be treated as regex
    _REGEX_METACHARACTERS = set("|.*+?[]()^$\\")

    @model_validator(mode="after")
    def _check_blocking_hooks_can_match(self) -> "HookMatcher":
        pattern = _explicit_regex(self.matcher) or self.matcher
        blocking = [h for h in self.hooks if h.on_failure == "block"]
        if blocking and self.matcher != "*":
            try:
                re.compile(pattern)
            except re.error as e:
                logger.warning(
                    f"Hook {blocking[0].display_command!r} sets 'onFailure: block' "
                    f"behind matcher {self.matcher!r}, which is not a valid regex: {e}"
                )
        return self

    def matches(self, tool_name: str | None) -> bool:
        """Check if this matcher matches the given tool name."""
        # Wildcard matches everything
        if self.matcher == "*" or self.matcher == "":
            return True

        if tool_name is None:
            return self.matcher in ("*", "")

        pattern = _explicit_regex(self.matcher)
        if pattern is not None:
            try:
                return bool(re.fullmatch(pattern, tool_name))
            except re.error:
                return False

        # Auto-detect regex: if matcher contains metacharacters, treat as regex
        if any(c in self.matcher for c in self._REGEX_METACHARACTERS):
            try:
                return bool(re.fullmatch(self.matcher, tool_name))
            except re.error:
                # Invalid regex, fall through to exact match
                pass

        # Exact match
        return self.matcher == tool_name


class HookConfig(BaseModel):
    """Configuration for all hooks.

    Hooks can be configured either by loading from `.openhands/hooks.json` or
    by directly instantiating with typed fields:

        # Direct instantiation with typed fields (recommended):
        config = HookConfig(
            pre_tool_use=[
                HookMatcher(
                    matcher="terminal",
                    hooks=[HookDefinition(command="block_dangerous.sh")]
                )
            ]
        )

        # Load from JSON file:
        config = HookConfig.load(".openhands/hooks.json")
    """

    model_config = {
        "extra": "forbid",
    }

    pre_tool_use: list[HookMatcher] = Field(
        default_factory=list,
        description="Hooks that run before tool execution",
    )
    post_tool_use: list[HookMatcher] = Field(
        default_factory=list,
        description="Hooks that run after tool execution",
    )
    user_prompt_submit: list[HookMatcher] = Field(
        default_factory=list,
        description="Hooks that run when user submits a prompt",
    )
    session_start: list[HookMatcher] = Field(
        default_factory=list,
        description="Hooks that run when a session starts",
    )
    session_end: list[HookMatcher] = Field(
        default_factory=list,
        description="Hooks that run when a session ends",
    )
    stop: list[HookMatcher] = Field(
        default_factory=list,
        description="Hooks that run when the agent attempts to stop",
    )

    def is_empty(self) -> bool:
        """Check if this config has no hooks configured."""
        return not any(
            [
                self.pre_tool_use,
                self.post_tool_use,
                self.user_prompt_submit,
                self.session_start,
                self.session_end,
                self.stop,
            ]
        )

    @model_validator(mode="before")
    @classmethod
    def _normalize_hooks_input(cls, data: Any) -> Any:
        """Support JSON format with PascalCase keys and 'hooks' wrapper.

        We intentionally continue supporting these formats for interoperability with
        existing integrations (e.g. Claude Code plugin hook files).
        """
        if not isinstance(data, dict):
            return data

        # Unwrap legacy format: {"hooks": {"PreToolUse": [...]}}
        if "hooks" in data:
            if len(data) != 1:
                logger.warning(
                    'HookConfig legacy wrapper format should be {"hooks": {...}}. '
                    "Extra top-level keys will be ignored."
                )
            data = data["hooks"]
            if not isinstance(data, dict):
                # A wrapper holding a scalar or a list is malformed input, not a
                # crash: report it as a validation error like any other bad value.
                raise ValueError(
                    "HookConfig legacy wrapper must be an object, e.g. "
                    '{"hooks": {"PreToolUse": [...]}}; '
                    f"got {type(data).__name__}"
                )

        # Convert PascalCase keys to snake_case field names
        normalized: dict[str, Any] = {}
        seen_fields: set[str] = set()

        for key, value in data.items():
            snake_key = _pascal_to_snake(key)
            is_pascal_case = snake_key != key

            if is_pascal_case:
                # Validate that PascalCase key maps to a known field
                if snake_key not in HOOK_EVENT_FIELDS:
                    valid_types = ", ".join(sorted(HOOK_EVENT_FIELDS))
                    raise ValueError(
                        f"Unknown event type '{key}'. Valid types: {valid_types}"
                    )

            # Check for duplicate keys (both PascalCase and snake_case provided)
            if snake_key in seen_fields:
                raise ValueError(
                    f"Duplicate hook event: both '{key}' and its snake_case "
                    f"equivalent '{snake_key}' were provided"
                )
            seen_fields.add(snake_key)
            normalized[snake_key] = value

        # Preserve backwards compatibility without deprecating any supported formats.
        # The legacy 'hooks' wrapper and PascalCase keys are accepted for
        # interoperability and should not emit a deprecation warning.

        return normalized

    @model_validator(mode="after")
    def _check_blocking_prompt_hooks_can_run(self) -> "HookConfig":
        for matcher in self.user_prompt_submit:
            blocking = [h for h in matcher.hooks if h.on_failure == "block"]
            if blocking and not matcher.matches(None):
                logger.warning(
                    f"Hook {blocking[0].display_command!r} sets 'onFailure: block' "
                    f"behind matcher {matcher.matcher!r}, but UserPromptSubmit has no "
                    "tool to match: the hook never runs. Remove the matcher"
                )
        return self

    @classmethod
    def load(
        cls, path: str | Path | None = None, working_dir: str | Path | None = None
    ) -> "HookConfig":
        """Load config from path or search .openhands/hooks.json locations.

        Args:
            path: Explicit path to hooks.json file. If provided, working_dir is ignored.
            working_dir: Project directory for discovering .openhands/hooks.json.
                Falls back to cwd if not provided.
        """
        if path is None:
            # Search for hooks.json in standard locations
            base_dir = Path(working_dir) if working_dir else Path.cwd()
            search_paths = [
                base_dir / ".openhands" / "hooks.json",
                get_user_persistence_dir() / "hooks.json",
            ]
            for search_path in search_paths:
                if search_path.exists():
                    path = search_path
                    break

        if path is None:
            return cls()

        path = Path(path)
        if not path.exists():
            return cls()

        with open(path) as f:
            data = json.load(f)
        # Use model_validate which triggers the model_validator
        return cls.model_validate(data)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "HookConfig":
        """Create HookConfig from a dictionary.

        Supports both legacy format with "hooks" wrapper and direct format:
            # Legacy format:
            {"hooks": {"PreToolUse": [...]}}

            # Direct format:
            {"PreToolUse": [...]}
        """
        return cls.model_validate(data)

    def _get_matchers_for_event(self, event_type: HookEventType) -> list[HookMatcher]:
        """Get matchers for an event type."""
        match event_type:
            case HookEventType.PRE_TOOL_USE:
                return self.pre_tool_use
            case HookEventType.POST_TOOL_USE:
                return self.post_tool_use
            case HookEventType.USER_PROMPT_SUBMIT:
                return self.user_prompt_submit
            case HookEventType.SESSION_START:
                return self.session_start
            case HookEventType.SESSION_END:
                return self.session_end
            case HookEventType.STOP:
                return self.stop
            case _:
                raise RuntimeError(f"Unhandled hook event type: {event_type}")

    def get_hooks_for_event(
        self, event_type: HookEventType, tool_name: str | None = None
    ) -> list[HookDefinition]:
        """Get all hooks that should run for an event."""
        matchers = self._get_matchers_for_event(event_type)

        result: list[HookDefinition] = []
        for matcher in matchers:
            if matcher.matches(tool_name):
                result.extend(matcher.hooks)

        return result

    def has_hooks_for_event(self, event_type: HookEventType) -> bool:
        """Check if there are any hooks configured for an event type."""
        matchers = self._get_matchers_for_event(event_type)
        return len(matchers) > 0

    def save(self, path: str | Path) -> None:
        """Save hook configuration to a JSON file using snake_case field names."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)

        with open(path, "w") as f:
            json.dump(self.model_dump(mode="json", exclude_defaults=True), f, indent=2)

    @classmethod
    def merge(cls, configs: list["HookConfig"]) -> "HookConfig | None":
        """Merge multiple hook configs by concatenating handlers per event type.

        Each hook config may have multiple event types (pre_tool_use,
        post_tool_use, etc.). This method combines all matchers from all
        configs for each event type.

        Args:
            configs: List of HookConfig objects to merge.

        Returns:
            A merged HookConfig with all matchers concatenated, or None if no configs
            or if the result is empty.

        Example:
            >>> config1 = HookConfig(pre_tool_use=[HookMatcher(matcher="*")])
            >>> config2 = HookConfig(pre_tool_use=[HookMatcher(matcher="terminal")])
            >>> merged = HookConfig.merge([config1, config2])
            >>> len(merged.pre_tool_use)  # Both matchers combined
            2
        """
        if not configs:
            return None

        merged = cls(
            pre_tool_use=[m for c in configs for m in c.pre_tool_use],
            post_tool_use=[m for c in configs for m in c.post_tool_use],
            user_prompt_submit=[m for c in configs for m in c.user_prompt_submit],
            session_start=[m for c in configs for m in c.session_start],
            session_end=[m for c in configs for m in c.session_end],
            stop=[m for c in configs for m in c.stop],
        )

        # Return None if the merged config is empty
        if merged.is_empty():
            return None

        return merged
