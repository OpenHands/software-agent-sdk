from __future__ import annotations

import asyncio
import copy
import json
import os
import threading
import warnings
from collections.abc import (
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Sequence,
)
from contextvars import ContextVar
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Literal,
    Self,
    TypeVar,
    get_args,
    get_origin,
)
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SecretStr,
    computed_field,
    model_serializer,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema
from pydantic_core import PydanticSerializationError

from openhands.sdk.llm._chat_transport import ChatTransport
from openhands.sdk.llm._response_stream import (
    OutputItemEvent,
    ResponseStreamEvent,
    aclose_responses_stream,
    async_response_events,
    close_responses_stream,
    completed_response as get_completed_response,
    response_events,
    responses_stream_cost_header,
)
from openhands.sdk.llm._responses_transport import ResponsesTransport
from openhands.sdk.llm._tokenizer import (
    ChatTemplateTokenizer,
    chat_template_tokenizer,
    count_tokenized_output,
    load_chat_template_tokenizer,
)
from openhands.sdk.llm.exceptions import LLMBadRequestError
from openhands.sdk.llm.fallback_strategy import FallbackStrategy
from openhands.sdk.llm.utils.image_delivery import image_delivery_client
from openhands.sdk.llm.utils.model_info import get_litellm_model_info
from openhands.sdk.llm.utils.runtime_metadata import (
    ModelRuntimeMetadata,
    aresolve_provider_metadata,
    cache_key as runtime_metadata_cache_key,
    cached_metadata,
    in_negative_cache,
    resolve_provider_metadata_sync,
    store_result,
)
from openhands.sdk.settings.metadata import SettingProminence, field_meta
from openhands.sdk.trajectory.capture import (
    capture_attempt,
    captured_attempt_id,
    raw_response_recorder,
    record_fragment,
    record_request,
    record_response,
    record_stream,
)
from openhands.sdk.utils.deprecation import warn_deprecated
from openhands.sdk.utils.pydantic_secrets import SecretField


if TYPE_CHECKING:  # type hints only, avoid runtime import cycle
    from openhands.sdk.llm.auth import SupportedVendor
    from openhands.sdk.llm.auth.openai import OpenAIAuthMethod
    from openhands.sdk.llm.call_context import LLMCallContext
    from openhands.sdk.llm.utils.provider_usage import ProviderUsage
    from openhands.sdk.tool.tool import ToolDefinition

from openhands.sdk.llm.auth.openai import transform_for_subscription


with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    import litellm

from typing import Final, cast

from litellm import (
    ChatCompletionToolParam,
    ResponseInputParam,
    acompletion as litellm_acompletion,
    completion as litellm_completion,
)
from litellm.exceptions import (
    APIConnectionError,
    BadGatewayError,
    InternalServerError,
    RateLimitError,
    ServiceUnavailableError,
    Timeout as LiteLLMTimeout,
)
from litellm.responses.main import (
    aresponses as litellm_aresponses,
    responses as litellm_responses,
)
from litellm.types.llms.openai import (
    OutputTextDeltaEvent,
    ReasoningSummaryTextDeltaEvent,
    RefusalDeltaEvent,
    ResponseCompletedEvent,
    ResponsesAPIResponse,
    ResponsesAPIStreamEvents,
)
from litellm.types.utils import (
    Choices,
    Delta,
    ModelResponse,
    ModelResponseStream,
    StreamingChoices,
)
from litellm.utils import (
    create_pretrained_tokenizer,
    token_counter,
)

from openhands.sdk.llm.call_context import resolve_llm_call_context

# OpenHands utilities
from openhands.sdk.llm.chat_replay import (
    ChatReplay,
    chat_route,
    merge_reasoning_details,
    read_details,
)
from openhands.sdk.llm.exceptions import (
    LLMContextWindowTooSmallError,
    LLMError,
    LLMNoResponseError,
    LLMServiceUnavailableError,
    is_prompt_cache_too_small,
    looks_like_auth_error,
    map_provider_exception,
)
from openhands.sdk.llm.llm_response import LLMResponse
from openhands.sdk.llm.llm_session import LLMSession
from openhands.sdk.llm.message import (
    Message,
    TextContent,
)
from openhands.sdk.llm.mixins.non_native_fc import NonNativeToolCallingMixin
from openhands.sdk.llm.options.chat_options import select_chat_options
from openhands.sdk.llm.options.responses_options import select_responses_options
from openhands.sdk.llm.streaming import (
    AnyTokenCallbackType,
    TokenCallbackType,
    _invoke_token_callback,
)
from openhands.sdk.llm.utils.image_inline import (
    amaybe_inline_image_urls,
    maybe_inline_image_urls,
)
from openhands.sdk.llm.utils.image_resize import maybe_resize_messages_for_provider
from openhands.sdk.llm.utils.litellm_provider import LLMProvider
from openhands.sdk.llm.utils.metrics import Metrics
from openhands.sdk.llm.utils.model_features import ModelFeatures, get_features
from openhands.sdk.llm.utils.openhands_provider import (
    OPENHANDS_SYSTEM_IDENTITY,
    LiteLLMCallKwargs,
    canonicalize_openhands_llm_payload,
    is_openhands_proxy_base_url,
    litellm_call_kwargs,
)
from openhands.sdk.llm.utils.retry_mixin import RetryMixin, transient_error_condition
from openhands.sdk.llm.utils.telemetry import Telemetry
from openhands.sdk.llm.utils.vertex_preflight import assert_vertex_sdk_available
from openhands.sdk.logger import ENV_LOG_DIR, get_logger


logger = get_logger(__name__)

REASONING_EFFORT_LEVELS: tuple[str, ...] = (
    "none",
    "low",
    "medium",
    "high",
    "xhigh",
)

litellm.modify_params = True

_serialized_is_subscription = ContextVar(
    "serialized_is_subscription",
    default=False,
)

__all__ = ["LLM"]


# Exceptions we retry on
LLM_RETRY_EXCEPTIONS: Final[tuple[type[Exception], ...]] = (
    APIConnectionError,
    BadGatewayError,
    RateLimitError,
    ServiceUnavailableError,
    LiteLLMTimeout,
    InternalServerError,
    LLMNoResponseError,
)

# Minimum context window size required for OpenHands to function properly.
# Based on typical usage: system prompt (~2k) + conversation history (~4k)
# + tool definitions (~2k) + working memory (~8k) = ~16k minimum.
MIN_CONTEXT_WINDOW_TOKENS: Final[int] = 16384

# Environment variable to override the minimum context window check
ENV_ALLOW_SHORT_CONTEXT_WINDOWS: Final[str] = "ALLOW_SHORT_CONTEXT_WINDOWS"

# Default max output tokens when model info only provides 'max_tokens' (ambiguous).
# Some providers use 'max_tokens' for the total context window, not output limit.
# This cap prevents requesting output that exceeds the context window.
# 16384 is a safe default that works for most models (GPT-4o: 16k, Claude: 8k).
DEFAULT_MAX_OUTPUT_TOKENS_CAP: Final[int] = 16384
DEFAULT_LLM_TIMEOUT_SECONDS: Final[int] = 300

# Some providers (notably AWS Bedrock for Anthropic models) enforce
# ``input_tokens + max_tokens <= context_window`` on a single shared window.
# For these providers we clamp the per-request output budget at request time so
# our injected default ``max_tokens`` (which defaults to the model's full
# ``max_output_tokens`` -- e.g. 64k for Sonnet 4.5) cannot push large-input
# requests past the context window. See BerriAI/litellm#17900 for the upstream
# default change that made this manifest.
JOINT_BUDGET_SAFETY_MARGIN_TOKENS: Final[int] = 256
JOINT_BUDGET_MIN_OUTPUT_TOKENS: Final[int] = 1024
# Provider name prefixes known to enforce a joint input/output token budget.
# Kept as a narrow allowlist so direct providers (Anthropic, OpenAI, etc.) --
# which have independent input/output windows -- are not affected. We match by
# prefix because LiteLLM uses both ``bedrock`` (raw provider inference) and
# ``bedrock_converse`` (the Anthropic-on-Bedrock route, surfaced via the model
# registry) for the same underlying API.
_JOINT_BUDGET_PROVIDER_PREFIXES: Final[tuple[str, ...]] = ("bedrock",)

# The ``SecretField`` fields of LLM, for callers that walk secrets (e.g.
# cipher-aware decryption on the save path).
LLM_SECRET_FIELDS: Final[tuple[str, ...]] = (
    "api_key",
    "aws_access_key_id",
    "aws_secret_access_key",
    "aws_session_token",
)

LLM_PROFILE_SCHEMA_VERSION: Final[int] = 1

_T = TypeVar("_T")


def __getattr__(name: str) -> Any:
    """Provide the deprecated pre-refactor import path for call context."""
    if name == "LLMCallContext":
        warn_deprecated(
            "openhands.sdk.llm.llm.LLMCallContext",
            deprecated_in="1.42.1",
            removed_in="2.0.0",
            details="Import LLMCallContext from openhands.sdk.llm instead.",
            stacklevel=2,
        )
        from openhands.sdk.llm.call_context import LLMCallContext

        return LLMCallContext
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _new_attempt_id() -> str:
    return captured_attempt_id() or uuid4().hex


class LLM(BaseModel, RetryMixin, NonNativeToolCallingMixin):
    """Language model interface for OpenHands agents.

    The LLM class provides a unified interface for interacting with various
    language models through the litellm library. It handles model configuration,
    API authentication, retry logic, and tool calling capabilities.

    Attributes:
        model: Model name (e.g., "gpt-5.6").
        api_key: API key for authentication.
        base_url: Custom API base URL.
        num_retries: Number of retry attempts for failed requests.
        timeout: Request timeout in seconds.

    Example:
        ```python
        from openhands.sdk import LLM
        from pydantic import SecretStr

        llm = LLM(
            model="gpt-5.6",
            api_key=SecretStr("your-api-key"),
            usage_id="my-agent"
        )
        # Use with agent or conversation
        ```
    """

    # The session of the conversation whose LLMRegistry this object was added
    # to (see ``session_for``). It says where the object is used, not what it
    # is, so it sits in a slot: pydantic neither compares nor copies it.
    __slots__ = ("_registry_session",)

    # =========================================================================
    # Config fields
    # =========================================================================

    model: str = Field(
        default="gpt-5.6",
        description="Model name.",
        json_schema_extra=field_meta(SettingProminence.CRITICAL),
    )
    api_key: Annotated[str | SecretStr | None, SecretField()] = Field(
        default=None,
        description="API key.",
        json_schema_extra=field_meta(
            SettingProminence.CRITICAL,
            label="API Key",
        ),
    )
    provider_connection_id: str | None = Field(
        default=None,
        description=(
            "Optional provider connection whose shared API key and base URL "
            "are resolved and applied each time this LLM profile is loaded "
            "(read-at-use). When set, the profile stores no inline api_key or "
            "base_url of its own."
        ),
        json_schema_extra=field_meta(SettingProminence.MAJOR),
    )
    auth_type: Literal["api_key", "subscription"] = Field(
        default="api_key",
        description="Authentication mode for the LLM.",
        json_schema_extra=field_meta(
            SettingProminence.CRITICAL,
            label="Authentication",
        ),
    )
    subscription_vendor: Literal["openai"] | None = Field(
        default=None,
        description="Subscription provider for subscription-backed LLM access.",
        json_schema_extra=field_meta(
            SettingProminence.CRITICAL,
            label="Subscription provider",
            depends_on=("auth_type",),
        ),
    )
    base_url: str | None = Field(
        default=None,
        description="Custom base URL.",
        json_schema_extra=field_meta(SettingProminence.MAJOR),
    )
    api_version: str | None = Field(
        default=None,
        description="API version (e.g., Azure).",
        json_schema_extra=field_meta(),
    )

    aws_access_key_id: Annotated[str | SecretStr | None, SecretField()] = Field(
        default=None,
        json_schema_extra=field_meta(),
    )
    aws_secret_access_key: Annotated[str | SecretStr | None, SecretField()] = Field(
        default=None,
        json_schema_extra=field_meta(),
    )
    aws_session_token: Annotated[str | SecretStr | None, SecretField()] = Field(
        default=None,
        json_schema_extra=field_meta(),
    )
    aws_region_name: str | None = Field(
        default=None,
        json_schema_extra=field_meta(),
    )
    aws_profile_name: str | None = Field(
        default=None,
        json_schema_extra=field_meta(),
    )
    aws_role_name: str | None = Field(
        default=None,
        json_schema_extra=field_meta(),
    )
    aws_session_name: str | None = Field(
        default=None,
        json_schema_extra=field_meta(),
    )
    aws_bedrock_runtime_endpoint: str | None = Field(
        default=None,
        json_schema_extra=field_meta(),
    )

    # OpenRouter uses HTTP-Referer as the app identity for rankings.
    # Keep this stable unless the OpenRouter app attribution is migrated.
    openrouter_site_url: str = Field(
        default="https://docs.all-hands.dev/",
        json_schema_extra=field_meta(),
    )
    openrouter_app_name: str = Field(
        default="OpenHands",
        json_schema_extra=field_meta(),
    )

    num_retries: int = Field(default=5, ge=0, json_schema_extra=field_meta())
    retry_multiplier: float = Field(default=8.0, ge=0, json_schema_extra=field_meta())
    retry_min_wait: int = Field(default=8, ge=0, json_schema_extra=field_meta())
    retry_max_wait: int = Field(
        default=64,
        ge=0,
        description=(
            "Maximum retry wait in seconds. A longer provider Retry-After hint "
            "stops retries instead of retrying before the requested delay."
        ),
        json_schema_extra=field_meta(),
    )

    timeout: int | None = Field(
        default=DEFAULT_LLM_TIMEOUT_SECONDS,
        ge=0,
        description=(
            "HTTP and hard per-attempt timeout in seconds. Default is 300s "
            "(5 minutes). Set to None to disable the hard timeout."
        ),
        json_schema_extra=field_meta(),
    )
    stream_idle_timeout: float | None = Field(
        default=300,
        ge=0,
        description=(
            "Maximum seconds between chunks in an asynchronous streaming "
            "response. Default is 300s (5 minutes); set to None to disable."
        ),
        json_schema_extra=field_meta(),
    )

    max_message_chars: int = Field(
        default=30_000,
        ge=1,
        description="Approx max chars in each event/content sent to the LLM.",
        json_schema_extra=field_meta(),
    )

    temperature: float | None = Field(
        default=None,
        ge=0,
        description=(
            "Sampling temperature for response generation. "
            "Defaults to None (uses provider default temperature). "
            "Set to 0.0 for deterministic outputs, "
            "or higher values (0.7-1.0) for more creative responses."
        ),
        json_schema_extra=field_meta(),
    )
    top_p: float | None = Field(
        default=None,
        ge=0,
        le=1,
        description=(
            "Nucleus sampling parameter. "
            "Defaults to None (uses provider default). "
            "Set to a value between 0 and 1 to control diversity of outputs."
        ),
        json_schema_extra=field_meta(),
    )
    top_k: float | None = Field(default=None, ge=0, json_schema_extra=field_meta())

    max_input_tokens: int | None = Field(
        default=None,
        ge=1,
        description="The maximum number of input tokens. "
        "Note that this is currently unused, and the value at runtime is actually"
        " the total tokens in OpenAI (e.g. 128,000 tokens for GPT-4).",
        json_schema_extra=field_meta(),
    )
    max_output_tokens: int | None = Field(
        default=None,
        ge=1,
        description="The maximum number of output tokens. This is sent to the LLM.",
        json_schema_extra=field_meta(),
    )
    model_canonical_name: str | None = Field(
        default=None,
        description=(
            "Optional canonical model name for feature registry lookups. "
            "The OpenHands SDK maintains a model feature registry that "
            "maps model names to capabilities (e.g., vision support, "
            "prompt caching, responses API support). When using proxied or "
            "aliased model identifiers, set this field to the canonical "
            "model name (e.g., 'openai/gpt-4o') to ensure correct "
            "capability detection. If not provided, the 'model' field "
            "will be used for capability lookups."
        ),
        json_schema_extra=field_meta(),
    )
    api_mode: Literal["auto", "chat", "responses"] = Field(
        default="auto",
        description=(
            "LLM API endpoint mode. 'auto' resolves from model metadata and "
            "SDK fallbacks; use 'chat' or 'responses' to override endpoint "
            "selection for proxy aliases and newly released models."
        ),
        json_schema_extra=field_meta(),
    )
    capability_overrides: dict[str, bool | str] = Field(
        default_factory=dict,
        description=(
            "Explicit model capability overrides. Supported keys include "
            "supports_reasoning_effort, thinking_mode (adaptive, manual, none, "
            "or unknown), supports_sampling_params, supports_prompt_cache, "
            "supports_stop_words, supports_responses_api, supports_vision, "
            "send_reasoning_content (False also disables OpenRouter details), and "
            "supports_prompt_cache_retention. Overrides take precedence over "
            "LiteLLM metadata and SDK fallbacks."
        ),
        json_schema_extra=field_meta(),
    )
    extra_headers: dict[str, str] | None = Field(
        default=None,
        description="Optional HTTP headers to forward to LiteLLM requests.",
        json_schema_extra=field_meta(),
    )
    input_cost_per_token: float | None = Field(
        default=None,
        ge=0,
        description="The cost per input token. This will available in logs for user.",
        json_schema_extra=field_meta(),
    )
    output_cost_per_token: float | None = Field(
        default=None,
        ge=0,
        description="The cost per output token. This will available in logs for user.",
        json_schema_extra=field_meta(),
    )
    ollama_base_url: str | None = Field(
        default=None,
        json_schema_extra=field_meta(),
    )

    stream: bool = Field(
        default=False,
        description=(
            "Enable streaming responses from the LLM. "
            "When enabled, the provided `on_token` callback in .completions "
            "and .responses will be invoked for each chunk of tokens."
        ),
        json_schema_extra=field_meta(),
    )
    drop_params: bool = Field(default=True, json_schema_extra=field_meta())
    disable_vision: bool | None = Field(
        default=None,
        description="If model is vision capable, this option allows to disable image "
        "processing (useful for cost reduction).",
        json_schema_extra=field_meta(),
    )
    disable_stop_word: bool | None = Field(
        default=False,
        description="Disable using of stop word.",
        json_schema_extra=field_meta(),
    )
    caching_prompt: bool = Field(
        default=True,
        description="Enable caching of prompts.",
        json_schema_extra=field_meta(),
    )
    log_completions_to_file: bool = Field(
        default=False,
        description="Enable completion JSON logging to log_completions_folder or a "
        "configured completion-log callback. OpenTelemetry tracing is configured "
        "separately and can export LLM message content while completion logging "
        "is disabled.",
        json_schema_extra=field_meta(),
    )
    log_completions_folder: str = Field(
        default=os.path.join(ENV_LOG_DIR, "completions"),
        description="The folder to log LLM completions to. "
        "Required if log_completions_to_file is True.",
        json_schema_extra=field_meta(),
    )
    custom_tokenizer: str | None = Field(
        default=None,
        description="A custom tokenizer to use for token counting.",
        json_schema_extra=field_meta(),
    )
    native_tool_calling: bool = Field(
        default=True,
        description="Whether to use native tool calling.",
        json_schema_extra=field_meta(),
    )
    force_string_serializer: bool | None = Field(
        default=None,
        description=(
            "Force using string content serializer when sending to LLM API. "
            "If None (default), auto-detect based on model. "
            "Useful for providers that do not support list content, "
            "like HuggingFace and Groq."
        ),
        json_schema_extra=field_meta(),
    )
    inline_image_urls: bool | None = Field(
        default=None,
        description=(
            "If True, fetch any http(s) image URL in outgoing messages and "
            "inline it as a base64 ``data:`` URL before sending. If None "
            "(default), auto-detect based on model (some APIs such as "
            "Moonshot's public Kimi endpoint reject URL-formatted images "
            "and require base64). Set this explicitly when the model is "
            "reached through a proxy alias that hides the underlying "
            "provider (e.g. ``litellm_proxy/<custom-alias>``). Note: "
            "inlining only runs when ``vision_is_active()`` is True, so "
            "the alias must still be recognised as vision-capable by the "
            "SDK feature registry or proxy model metadata."
        ),
        json_schema_extra=field_meta(),
    )
    reasoning_effort: (
        Literal["low", "medium", "high", "xhigh", "none"] | SkipJsonSchema[str] | None
    ) = Field(
        default="high",
        description=(
            "Provider-neutral reasoning effort. Common values include 'none', "
            "'minimal', 'low', 'medium', 'high', 'xhigh', and 'max'. The SDK "
            "accepts future provider values and lets LiteLLM translate them."
        ),
        json_schema_extra=field_meta(),
    )
    reasoning_summary: Literal["auto", "concise", "detailed"] | None = Field(
        default=None,
        description="The level of detail for reasoning summaries. "
        "This is a string that can be one of 'auto', 'concise', or 'detailed'. "
        "Requires verified OpenAI organization. Only sent when explicitly set.",
        json_schema_extra=field_meta(),
    )
    enable_encrypted_reasoning: bool = Field(
        default=True,
        description="If True, ask for ['reasoning.encrypted_content'] "
        "in Responses API include.",
        json_schema_extra=field_meta(),
    )
    # Prompt cache retention is filtered per model features in chat options.
    prompt_cache_retention: str | None = Field(
        default="24h",
        description=(
            "Retention policy for prompt cache. Only sent for supported models "
            "(GPT-5+ and GPT-4.1, excluding Azure deployments); explicitly "
            "stripped for all others."
        ),
        json_schema_extra=field_meta(),
    )
    extended_thinking_budget: int | None = Field(
        default=200_000,
        description=(
            "Legacy token budget for models confirmed to use manual Anthropic "
            "extended thinking. Ignored for adaptive-thinking models. Prefer "
            "reasoning_effort for new integrations."
        ),
        json_schema_extra=field_meta(),
    )
    seed: int | None = Field(
        default=None,
        description="The seed to use for random number generation.",
        json_schema_extra=field_meta(),
    )
    usage_id: str = Field(
        default="default",
        serialization_alias="usage_id",
        description=(
            "Unique usage identifier for the LLM. Used for registry lookups, "
            "telemetry, and spend tracking."
        ),
        json_schema_extra=field_meta(),
    )
    litellm_extra_body: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Additional key-value pairs to pass to litellm's extra_body parameter. "
            "This is useful for custom inference endpoints that need additional "
            "parameters for configuration, routing, or advanced features. "
            "NOTE: Not all LLM providers support extra_body parameters. Some providers "
            "(e.g., OpenAI) may reject requests with unrecognized options. "
            "This is commonly supported by: "
            "- LiteLLM proxy servers (routing metadata, tracing) "
            "- vLLM endpoints (return_token_ids, etc.) "
            "- Custom inference clusters "
            "Examples: "
            "- Proxy routing: {'trace_version': '1.0.0', 'tags': ['agent:my-agent']} "
            "- vLLM features: {'return_token_ids': True}"
        ),
        json_schema_extra=field_meta(),
    )

    fallback_strategy: FallbackStrategy | None = Field(
        default=None,
        description=(
            "Optional ordered fallback chain of LLM profile names for retryable "
            "transient provider failures after per-call retries. Construct with "
            "FallbackStrategy(fallback_llms=[...])."
        ),
        json_schema_extra=field_meta(
            SettingProminence.MAJOR,
            label="Fallback LLM profiles",
        ),
    )

    # =========================================================================
    # Internal fields (excluded from dumps)
    # =========================================================================
    retry_listener: SkipJsonSchema[
        Callable[[int, int, BaseException | None], None] | None
    ] = Field(
        default=None,
        exclude=True,
    )
    # Usage metrics and telemetry live in a session, not on the configuration.
    # This is the one behind ``llm.metrics`` / ``llm.telemetry``; see
    # ``session_for`` for how it relates to a conversation's.
    _session: LLMSession | None = PrivateAttr(default=None)
    # Runtime-only private attrs
    _model_info: Any = PrivateAttr(default=None)
    _tokenizer: dict[str, object] | None = PrivateAttr(default=None)
    _chat_template_tokenizer: ChatTemplateTokenizer | None = PrivateAttr(default=None)
    _is_subscription: bool = PrivateAttr(default=False)
    _subscription_credential_store: Any = PrivateAttr(default=None)
    _subscription_credentials: Any = PrivateAttr(default=None)
    _provider_info: LLMProvider | None = PrivateAttr(default=None)
    _effective_max_input_tokens: int | None = PrivateAttr(default=None)
    _effective_max_output_tokens: int | None = PrivateAttr(default=None)
    # Provider-aware runtime metadata resolved lazily (see
    # `utils/runtime_metadata.py`). `fetched_at` and `negative_until` are
    # monotonic timestamps used for the positive/negative caches;
    # `generation` is bumped each time a lookup is *started* so that a stale
    # (earlier-started, later-finished) probe can never overwrite the result
    # of a newer one (single-flight by generation, see `resolve_runtime_metadata`).
    _runtime_metadata: ModelRuntimeMetadata | None = PrivateAttr(default=None)
    _runtime_metadata_fetched_at: float | None = PrivateAttr(default=None)
    _runtime_metadata_negative_until: float | None = PrivateAttr(default=None)
    _runtime_metadata_key: tuple[str, str, str] | None = PrivateAttr(default=None)
    # Single-flight / stale-proofing for runtime-metadata resolution. Each
    # *started* lookup records the generation it belongs to (see above); a
    # completed probe only publishes its result if that generation is still the
    # latest, so a slow earlier-started probe can never overwrite a newer one.
    _runtime_metadata_generation: int = PrivateAttr(default=0)
    # Guards the runtime-metadata cache fields above. The synchronous resolver
    # may be driven from a worker thread, and the async resolver can also store
    # a result, so the read/check and store are kept atomic. ClassVar (shared);
    # critical sections are tiny and never cover network I/O.
    _runtime_metadata_lock: ClassVar[threading.Lock] = threading.Lock()
    # Optional callback that returns a freshly-resolved API key. When set, an
    # authentication failure (HTTP 401, e.g. a rotated/healed managed proxy key
    # that LiteLLM reports as ``token_not_found_in_db``) triggers a single
    # re-resolve of the key followed by one retry of the call. This is a
    # near-term mitigation for stale credentials reaching a sandbox runtime
    # agent; the durable fix is reference-only credential delivery (#4288).
    # Held as a PrivateAttr so it is never serialized into conversation state.
    _api_key_refresh_hook: Callable[[], str | SecretStr | None] | None = PrivateAttr(
        default=None
    )
    # Recursion guard: set on the refreshed copy so a still-failing key does not
    # loop. One refresh + one retry per call chain.
    _auth_refresh_attempted: bool = PrivateAttr(default=False)
    model_config: ClassVar[ConfigDict] = ConfigDict(
        extra="ignore", arbitrary_types_allowed=True
    )

    # =========================================================================
    # Validators
    # =========================================================================
    @model_validator(mode="before")
    @classmethod
    def _capture_serialized_is_subscription(cls, data):
        if isinstance(data, dict):
            _serialized_is_subscription.set(bool(data.get("is_subscription")))
        return data

    @model_validator(mode="before")
    @classmethod
    def _coerce_inputs(cls, data):
        if not isinstance(data, dict):
            return data
        d = dict(data)

        model_val = d.get("model")
        if not model_val:
            raise ValueError("model must be specified in LLM")

        if "stream_idle_timeout" not in d:
            d["stream_idle_timeout"] = d.get("timeout", 300)

        # Payloads from before v1.63 carry only the old key.
        legacy_log_completions = d.pop("log_completions", None)
        if legacy_log_completions is not None:
            d.setdefault("log_completions_to_file", legacy_log_completions)

        # Azure default version
        if model_val.startswith("azure") and not d.get("api_version"):
            d["api_version"] = "2024-12-01-preview"

        # Fix base_url for direct OpenAI - API expects /v1 suffix
        # If base_url is "https://api.openai.com", set to None to use LiteLLM default
        if model_val.startswith("openai/"):
            base = d.get("base_url")
            if base == "https://api.openai.com" or base == "https://api.openai.com/":
                d["base_url"] = None  # Let LiteLLM use its default which includes /v1

        return d

    @model_validator(mode="after")
    def _post_init(self):
        # NOTE: AWS credentials and OpenRouter site/app identifiers are NOT
        # written to ``os.environ`` here. Doing so in a multi-tenant agent
        # server would let one conversation's credentials bleed into another
        # via the shared process environment (see issue #3138). Instead,
        # AWS credentials flow per-call through ``_aws_kwargs()`` and the
        # OpenRouter ``HTTP-Referer`` / ``X-Title`` headers flow per-call
        # through ``_openrouter_headers()``.

        # Guarded: this validator re-runs whenever the LLM is passed into
        # another Pydantic model (e.g. RegistryEvent), and a new session would
        # silently drop the usage recorded so far and any callback callers
        # have attached via telemetry.set_*_callback().
        if self._session is None:
            self._session = LLMSession(self)

        # Tokenizer
        if self.custom_tokenizer:
            self._chat_template_tokenizer = load_chat_template_tokenizer(
                self.custom_tokenizer
            )
            if self._chat_template_tokenizer is None:
                try:
                    self._tokenizer = create_pretrained_tokenizer(self.custom_tokenizer)
                except Exception:
                    logger.debug(
                        "Unable to load LiteLLM tokenizer for %s",
                        self.custom_tokenizer,
                        exc_info=True,
                    )
                    self._tokenizer = None

        self._refresh_litellm_metadata()

        logger.debug(
            f"LLM ready: model={self.model} base_url={self.base_url} "
            f"reasoning_effort={self.reasoning_effort} "
            f"temperature={self.temperature}"
        )
        return self

    def _refresh_litellm_metadata(self) -> None:
        call_kwargs = self._litellm_call_kwargs()
        self._provider_info = LLMProvider.from_model(
            model=call_kwargs["model"],
            api_base=call_kwargs["api_base"],
        )
        self._init_model_info_and_caps()

    def model_copy(
        self,
        *,
        update: Mapping[str, Any] | None = None,
        deep: bool = False,
    ) -> Self:
        # Pydantic copies private attrs without re-running validators, even for
        # deep copies, so routing-field updates must rebuild derived metadata.
        copied = super().model_copy(update=update, deep=deep)
        route_changed = update is not None and any(
            k in update for k in ("model", "base_url", "litellm_extra_body")
        )
        if route_changed:
            copied._refresh_litellm_metadata()
            copied._reset_runtime_metadata_for_key()
        if copied.usage_id != self.usage_id:
            # Sessions follow the role. A copy made for another role is a
            # different user of the model, so it starts its own accounting.
            copied.reset_metrics()
        else:
            if not deep:
                # Same role, same session: the shallow copy shares
                # ``_session`` already, and stays with the conversation the
                # original is in.
                copied._registry_session = self._registered_session()
            # A deep copy never shares ``_registry_session``: it is a raw
            # slot, not a ``PrivateAttr``, so pydantic's deepcopy leaves it
            # unset on the copy (``_registered_session()`` below returns
            # ``None`` for it via the ``AttributeError`` fallback).
            logging_changed = update is not None and (
                "log_completions_to_file" in update
                or "log_completions_folder" in update
            )
            if logging_changed and copied._registered_session() is None:
                # Not part of a conversation: ``session_for`` won't run
                # ``LLMSession.follow`` to resync these settings before the
                # next call, so give the copy its own ``Telemetry`` now.
                # For a shallow copy this starts from ``self``'s telemetry
                # (shared ``_session`` otherwise), carrying over ``metrics``
                # and attached callbacks by reference. For a deep copy,
                # ``copied.session.telemetry`` is already an independent
                # deep copy (own ``Metrics``); rebuilding from ``self``'s
                # telemetry instead would silently re-merge the two copies'
                # usage into one shared ``Metrics`` instance.
                source_telemetry = (
                    copied.session.telemetry if deep else self.session.telemetry
                )
                copied._session = LLMSession._wrapping(
                    source_telemetry.model_copy(
                        update={
                            "completion_logging_enabled": (
                                copied.log_completions_to_file
                            ),
                            "log_dir": copied.log_completions_folder
                            if copied.log_completions_to_file
                            else None,
                        }
                    )
                )
        return copied

    def _openrouter_headers(self) -> dict[str, str]:
        """Build OpenRouter HTTP-Referer / X-Title headers for per-call use.

        Returns an empty dict when neither field is set. Passed via
        ``extra_headers`` so litellm forwards them on the OpenRouter request
        without us having to mutate ``os.environ`` (which would leak across
        conversations in a multi-tenant server; see issue #3138).
        """
        headers: dict[str, str] = {}
        if self.openrouter_site_url:
            headers["HTTP-Referer"] = self.openrouter_site_url
        if self.openrouter_app_name:
            headers["X-Title"] = self.openrouter_app_name
        return headers

    def _aws_kwargs(self) -> dict[str, str]:
        """Build kwargs dict for AWS params to pass to litellm calls."""
        kw: dict[str, str] = {}
        if self.aws_access_key_id:
            assert isinstance(self.aws_access_key_id, SecretStr)
            kw["aws_access_key_id"] = self.aws_access_key_id.get_secret_value()
        if self.aws_secret_access_key:
            assert isinstance(self.aws_secret_access_key, SecretStr)
            kw["aws_secret_access_key"] = self.aws_secret_access_key.get_secret_value()
        if self.aws_session_token:
            assert isinstance(self.aws_session_token, SecretStr)
            kw["aws_session_token"] = self.aws_session_token.get_secret_value()
        if self.aws_region_name:
            kw["aws_region_name"] = self.aws_region_name
        if self.aws_profile_name:
            kw["aws_profile_name"] = self.aws_profile_name
        if self.aws_role_name:
            kw["aws_role_name"] = self.aws_role_name
        if self.aws_session_name:
            kw["aws_session_name"] = self.aws_session_name
        if self.aws_bedrock_runtime_endpoint:
            kw["aws_bedrock_runtime_endpoint"] = self.aws_bedrock_runtime_endpoint
        return kw

    def _retry_listener_fn(
        self, attempt_number: int, num_retries: int, _err: BaseException | None
    ) -> None:
        if self.retry_listener is not None:
            self.retry_listener(attempt_number, num_retries, _err)
        # NOTE: don't call Telemetry.on_error here.
        # This function runs for each retried failure (before the next attempt),
        # which would create noisy duplicate error logs.
        # The completion()/responses() exception handlers call Telemetry.on_error
        # after retries are exhausted (final failure), which is what we want to log.

    # =========================================================================
    # Public API
    # =========================================================================
    @property
    def session(self) -> LLMSession:
        """The session of this LLM instance itself.

        It counts everything recorded through this object. Once a conversation
        registers the LLM this is that conversation's session for the LLM's
        role (see :meth:`session_for`).
        """
        if self._session is None:
            self._session = LLMSession(self)
        return self._session

    @property
    def metrics(self) -> Metrics:
        """Get usage metrics for this LLM instance.

        These cover all the usage of this object. A conversation reports its
        own usage through ``conversation.conversation_stats``; the two differ
        when the same LLM object is used in more than one conversation.

        Returns:
            Metrics object containing token usage, costs, and other statistics.

        Example:
            ```python
            cost = llm.metrics.accumulated_cost
            print(f"Total cost: ${cost}")
            ```
        """
        return self.session.metrics

    @property
    def telemetry(self) -> Telemetry:
        """Get telemetry handler for this LLM instance.

        Returns:
            Telemetry object for managing logging and metrics callbacks.

        Example:
            ```python
            llm.telemetry.set_log_completions_callback(my_callback)
            ```
        """
        return self.session.telemetry

    def session_for(self, call_context: LLMCallContext | None = None) -> LLMSession:
        """Return the session a call made with ``call_context`` records in.

        That is the session the conversation keeps for this LLM's role
        (``usage_id``). Without a conversation in the context it is the session
        of the registry this object was last added to, and failing that the
        object's own.

        The first conversation to register an LLM takes the LLM's own session,
        so there ``llm.metrics`` is the conversation's ledger. An object that
        records in a second session keeps one of its own apart, and every
        session it records in also counts there.
        """
        sessions = resolve_llm_call_context(call_context).sessions
        session = sessions.get(self.usage_id) if sessions is not None else None
        if session is None:
            session = self._registered_session()
        if session is None:
            session = self.session
        if session is not self._session:
            self._keep_own_session_apart()
        session.follow(self)
        return session

    def _registered_session(self) -> LLMSession | None:
        try:
            return self._registry_session
        except AttributeError:  # never added to a registry: the slot is empty
            return None

    def _join_registry_session(self, session: LLMSession) -> None:
        """Record in ``session``, which a registry keeps for this LLM's role."""
        registered = self._registered_session()
        if registered is session:
            return
        if registered is None:
            # Not part of a conversation yet: its session is this object's own
            # from now on, as if the usage had always been recorded there.
            self._session = session
        else:
            self._keep_own_session_apart()
        self._registry_session = session
        session.follow(self)

    def _keep_own_session_apart(self) -> None:
        """Give this object a session of its own if a registry holds its current one.

        Needed before it records in another session: usage of one conversation
        must not land in the ledger of another. The new session starts from
        what the shared one holds, so ``llm.metrics`` keeps its totals.
        """
        registered = self._registered_session()
        if registered is None or self._session is not registered:
            return
        own = LLMSession(self)
        own.metrics.merge(registered.metrics)
        self._session = own
        registered.follow(self)

    @computed_field(
        return_type=bool,
        description=(
            "Whether this LLM uses subscription-based authentication. "
            "Serialized so that subscription-specific request handling "
            "survives transport to a remote agent-server."
        ),
    )
    @property
    def is_subscription(self) -> bool:
        """Check if this LLM uses subscription-based authentication."""
        return self._is_subscription

    @is_subscription.setter
    def is_subscription(self, value: bool) -> None:
        self._is_subscription = value

    @property
    def requires_streaming(self) -> bool:
        """Whether the provider requires stream=True for all requests.

        Set when the underlying endpoint rejects non-streaming requests;
        callers must leave streaming enabled and must not require an
        on_token callback because the response is drained internally.
        """
        return self._is_subscription

    @model_validator(mode="wrap")
    @classmethod
    def _restore_is_subscription(cls, data, handler):
        token = _serialized_is_subscription.set(False)
        try:
            llm = handler(data)
            if _serialized_is_subscription.get():
                llm._is_subscription = True
            return llm
        finally:
            _serialized_is_subscription.reset(token)

    def restore_metrics(self, metrics: Metrics) -> None:
        """Make ``metrics`` the usage metrics of this LLM instance."""
        self.session.restore_metrics(metrics)

    def reset_metrics(self) -> None:
        """Give this LLM instance a fresh session of its own.

        A copy made with ``model_copy()`` shares the session of the LLM it was
        copied from unless it is given another ``usage_id``, so both count into
        the same ``llm.metrics``. Call this on a copy that should be counted
        apart, such as the LLM handed to a sub-agent. It also detaches the
        instance from the session a conversation's registry opened for it.
        """
        self._session = LLMSession(self)
        self._registry_session = None

    def _pinned_fallback_target(
        self, context: LLMCallContext
    ) -> tuple[FallbackStrategy, str, int, LLM] | None:
        strategy = self.fallback_strategy
        if strategy is None or strategy.mode != "sticky_session":
            return None
        state = context.fallback_state
        if state is None:
            return None
        profile = state.pinned_profile(self.usage_id)
        if not profile:
            return None
        if profile not in strategy.fallback_llms:
            state.clear(self.usage_id)
            return None
        fallback = strategy.fallback_for_profile(
            profile,
            cipher=context.cipher,
            profile_store=context.profile_store,
        )
        if fallback is None:
            state.clear(self.usage_id)
            return None
        index = strategy.fallback_llms.index(profile)
        return strategy, profile, index, strategy.prepare_fallback(fallback, self)

    def _call_pinned_fallback(
        self,
        fallback_call_fn: Callable[[LLM], LLMResponse],
        call_context: LLMCallContext | None,
    ) -> LLMResponse | None:
        context = resolve_llm_call_context(call_context)
        target = self._pinned_fallback_target(context)
        if target is None:
            return None
        strategy, profile, index, fallback = target
        logger.info(
            "[Fallback Strategy] Using pinned fallback profile %s for this session",
            profile,
        )
        try:
            return fallback_call_fn(fallback)
        except Exception as e:
            mapped = map_provider_exception(e)
            if mapped is not e:
                mapped.__cause__ = e
            effective_error = mapped if mapped is not e else e
            if not strategy.should_fallback(effective_error):
                if mapped is not e:
                    raise mapped from e
                raise
            result = strategy.try_fallback(
                primary_model=self.model,
                primary_error=effective_error,
                primary_metrics=self.session_for(context).metrics,
                call_fn=fallback_call_fn,
                primary=self,
                cipher=context.cipher,
                profile_store=context.profile_store,
                on_event=context.event_callback,
                session_state=context.fallback_state,
                start_index=index + 1,
            )
            if result is not None:
                return result
            self._log_fallback_exhausted(e)
            raise self._fallback_exhausted_error(e, mapped) from e

    async def _acall_pinned_fallback(
        self,
        fallback_call_fn: Callable[[LLM], LLMResponse],
        call_context: LLMCallContext | None,
    ) -> LLMResponse | None:
        context = resolve_llm_call_context(call_context)
        target = self._pinned_fallback_target(context)
        if target is None:
            return None
        strategy, profile, index, fallback = target
        logger.info(
            "[Fallback Strategy] Using pinned fallback profile %s for this session",
            profile,
        )
        try:
            return await asyncio.to_thread(fallback_call_fn, fallback)
        except Exception as e:
            mapped = map_provider_exception(e)
            if mapped is not e:
                mapped.__cause__ = e
            effective_error = mapped if mapped is not e else e
            if not strategy.should_fallback(effective_error):
                if mapped is not e:
                    raise mapped from e
                raise
            pending_events: list[Any] = []
            try:
                result = await asyncio.to_thread(
                    strategy.try_fallback,
                    self.model,
                    effective_error,
                    self.session_for(context).metrics,
                    fallback_call_fn,
                    primary=self,
                    cipher=context.cipher,
                    profile_store=context.profile_store,
                    on_event=pending_events.append,
                    session_state=context.fallback_state,
                    start_index=index + 1,
                )
            except Exception:
                self._emit_pending_fallback_events(
                    context.event_callback, pending_events
                )
                raise
            self._emit_pending_fallback_events(context.event_callback, pending_events)
            if result is not None:
                return result
            self._log_fallback_exhausted(e)
            raise self._fallback_exhausted_error(e, mapped) from e

    def _fallback_exhausted_error(
        self, original_error: Exception, mapped_error: Exception
    ) -> Exception:
        """Build a safe, clearly retryable error for a failed fallback chain."""
        total = (
            len(self.fallback_strategy.fallback_llms)
            if self.fallback_strategy is not None
            else 0
        )
        message = (
            "Transient provider failure: retries and "
            f"{total} configured fallback(s) were exhausted for primary model "
            f"'{self.model}'; no fallback model succeeded "
            f"(primary error type: {type(original_error).__name__})."
        )
        error_cls: type[Exception] = (
            type(mapped_error)
            if isinstance(mapped_error, LLMError)
            else LLMServiceUnavailableError
        )
        try:
            return error_cls(message)
        except TypeError:
            return LLMServiceUnavailableError(message)

    @staticmethod
    def _emit_pending_fallback_events(
        callback: Callable[[Any], None] | None, events: list[Any]
    ) -> None:
        if callback is None:
            return
        for event in events:
            try:
                callback(event)
            except Exception:
                logger.warning("Failed to emit LLM fallback event", exc_info=True)

    def _log_fallback_exhausted(self, original_error: Exception) -> None:
        total = (
            len(self.fallback_strategy.fallback_llms)
            if self.fallback_strategy is not None
            else 0
        )
        logger.error(
            "[Fallback Strategy] Exhausted per-call retries and %d configured "
            "fallback(s) for primary model %s (%s); raising terminal error",
            total,
            self.model,
            type(original_error).__name__,
        )

    def _handle_error(
        self,
        error: Exception,
        fallback_call_fn: Callable[[LLM], LLMResponse],
        session: LLMSession | None = None,
        call_context: LLMCallContext | None = None,
    ) -> LLMResponse:
        """Handle an error from completion/responses: try fallback, then map and raise.

        Must be called from within an except block. Either returns an
        LLMResponse (fallback succeeded) or re-raises (mapped or original).
        A fallback profile is decrypted with the cipher of ``call_context``.
        """
        if session is None:
            session = self.session
        session.telemetry.on_error(error)
        context = resolve_llm_call_context(call_context)
        mapped = map_provider_exception(error)
        if mapped is not error:
            # Preserve the provider cause chain before eligibility checks so
            # quota/auth classifiers can inspect the original error.
            mapped.__cause__ = error
        effective_error = mapped if mapped is not error else error
        if (
            self.fallback_strategy
            and self.fallback_strategy.fallback_llms
            and self.fallback_strategy.should_fallback(effective_error)
        ):
            result = self.fallback_strategy.try_fallback(
                primary_model=self.model,
                primary_error=effective_error,
                primary_metrics=session.metrics,
                call_fn=fallback_call_fn,
                primary=self,
                cipher=context.cipher,
                profile_store=context.profile_store,
                on_event=context.event_callback,
                session_state=context.fallback_state,
            )
            if result is not None:
                return result
            self._log_fallback_exhausted(error)
            raise self._fallback_exhausted_error(error, mapped) from error
        if mapped is not error:
            raise mapped from error
        raise

    async def _ahandle_error(
        self,
        error: Exception,
        fallback_call_fn: Callable[[LLM], LLMResponse],
        session: LLMSession | None = None,
        call_context: LLMCallContext | None = None,
    ) -> LLMResponse:
        """Async variant of :meth:`_handle_error`.

        The *fallback_call_fn* is synchronous (it calls the fallback LLM's
        sync ``completion``/``responses``), so the fallback attempt is
        offloaded to a thread via :func:`asyncio.to_thread` to
        avoid blocking the event loop.
        """
        if session is None:
            session = self.session
        session.telemetry.on_error(error)
        context = resolve_llm_call_context(call_context)
        mapped = map_provider_exception(error)
        if mapped is not error:
            # Preserve the provider cause chain before eligibility checks so
            # quota/auth classifiers can inspect the original error.
            mapped.__cause__ = error
        effective_error = mapped if mapped is not error else error
        if (
            self.fallback_strategy
            and self.fallback_strategy.fallback_llms
            and self.fallback_strategy.should_fallback(effective_error)
        ):
            pending_events: list[Any] = []
            try:
                result = await asyncio.to_thread(
                    self.fallback_strategy.try_fallback,
                    self.model,
                    effective_error,
                    session.metrics,
                    fallback_call_fn,
                    primary=self,
                    cipher=context.cipher,
                    profile_store=context.profile_store,
                    on_event=pending_events.append,
                    session_state=context.fallback_state,
                )
            except Exception:
                self._emit_pending_fallback_events(
                    context.event_callback, pending_events
                )
                raise
            self._emit_pending_fallback_events(context.event_callback, pending_events)
            if result is not None:
                return result
            self._log_fallback_exhausted(error)
            raise self._fallback_exhausted_error(error, mapped) from error
        if mapped is not error:
            raise mapped from error
        raise

    # =========================================================================
    # Authentication refresh (refresh-on-401)
    # =========================================================================
    def set_api_key_refresh_hook(
        self, hook: Callable[[], str | SecretStr | None] | None
    ) -> None:
        """Register a callback that re-resolves this LLM's API key on a 401.

        When a completion/responses call fails with an authentication error,
        the hook is invoked once to obtain a fresh key; if it returns a new
        value the call is retried a single time with that key. This mitigates
        stale managed/proxy credentials reaching a sandbox runtime agent (e.g.
        after a server-side managed-key rotation or heal), where the first call
        would otherwise fail with ``401 token_not_found_in_db``.

        The hook must be non-blocking / cheap; on the async paths it is invoked
        in a worker thread. It is stored as a private attribute and is never
        serialized into conversation state.
        """
        self._api_key_refresh_hook = hook

    def _resolve_refreshed_api_key(self, error: Exception) -> SecretStr | None:
        """Return a fresh API key to retry with, or ``None`` to skip refresh.

        Returns ``None`` unless every condition holds: the error looks like an
        authentication failure, a refresh hook is configured, no refresh has
        already been attempted in this call chain, this LLM uses ``api_key``
        auth, and the hook yields a key that differs from the current one.
        """
        if self._auth_refresh_attempted:
            return None
        if self._api_key_refresh_hook is None:
            return None
        if self.auth_type != "api_key":
            return None
        if not looks_like_auth_error(error):
            return None
        try:
            new_key = self._api_key_refresh_hook()
        except Exception:
            # A flaky hook must not mask the original authentication error;
            # log and skip the refresh so the caller sees the real 401.
            logger.warning(
                "API key refresh hook raised; skipping refresh and "
                "surfacing the original authentication error.",
                exc_info=True,
            )
            return None
        if new_key is None:
            return None
        new_secret = new_key if isinstance(new_key, SecretStr) else SecretStr(new_key)
        if not new_secret.get_secret_value():
            return None
        current = self._get_api_key_value()
        if current is not None and current == new_secret.get_secret_value():
            # A refresh that returns the same (still-rejected) key is useless;
            # skip the retry and surface the original error.
            return None
        return new_secret

    def _auth_refreshed_llm(self, new_api_key: SecretStr) -> LLM:
        """Copy this LLM with a refreshed key and the recursion guard set."""
        refreshed = self.model_copy(update={"api_key": new_api_key})
        refreshed._auth_refresh_attempted = True
        return refreshed

    # =========================================================================
    # Shared helpers for completion / acompletion / responses / aresponses
    # =========================================================================

    def _make_retry_decorator(
        self,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Return a configured retry decorator using this LLM's retry settings.

        Exhausted allowances skip backoff. Provider quota errors may fall back;
        explicit budget denials stop without trying another model.
        """
        return self.retry_decorator(
            num_retries=self.num_retries,
            retry_exceptions=transient_error_condition(LLM_RETRY_EXCEPTIONS),
            retry_min_wait=self.retry_min_wait,
            retry_max_wait=self.retry_max_wait,
            retry_multiplier=self.retry_multiplier,
            retry_listener=self._retry_listener_fn,
            timeout=self.timeout,
        )

    def _timeout_error(self, detail: str, seconds: float) -> LiteLLMTimeout:
        return LiteLLMTimeout(
            message=f"LLM {detail} after {seconds:g} seconds",
            model=self.model,
            llm_provider=self._infer_litellm_provider() or "unknown",
        )

    def _async_hard_timeout_decorator(
        self,
    ) -> Callable[[Callable[..., Awaitable[_T]]], Callable[..., Awaitable[_T]]]:
        def decorate(
            function: Callable[..., Awaitable[_T]],
        ) -> Callable[..., Awaitable[_T]]:
            async def wrapped(*args: Any, **kwargs: Any) -> _T:
                if self.timeout is None:
                    return await function(*args, **kwargs)
                timeout_context = asyncio.timeout(self.timeout)
                try:
                    async with timeout_context:
                        return await function(*args, **kwargs)
                except TimeoutError as error:
                    if not timeout_context.expired():
                        raise
                    raise self._timeout_error("hard timeout", self.timeout) from error

            return wrapped

        return decorate

    async def _anext_with_idle_timeout(
        self,
        iterator: AsyncIterator[_T],
        timeout: float,  # noqa: ASYNC109 - this function is the cancel scope
    ) -> _T:
        """Await one chunk, converting only this idle timer's own expiry.

        ``asyncio.timeout`` is used instead of ``asyncio.wait_for`` so that a
        ``TimeoutError`` raised by the transport itself (for example a
        provider-side read timeout) keeps its original identity instead of
        being relabelled as an idle timeout.
        """
        timeout_context = asyncio.timeout(timeout)
        try:
            async with timeout_context:
                return await anext(iterator)
        except TimeoutError as error:
            if not timeout_context.expired():
                raise
            raise self._timeout_error("stream idle timeout", timeout) from error

    async def _aiter_with_idle_timeout(
        self, stream: AsyncIterable[_T]
    ) -> AsyncIterable[_T]:
        timeout = self.stream_idle_timeout
        iterator = aiter(stream)
        while True:
            try:
                if timeout is None:
                    item = await anext(iterator)
                else:
                    item = await self._anext_with_idle_timeout(iterator, timeout)
            except StopAsyncIteration:
                return
            yield item

    def _chat_replay_base(self) -> str | None:
        provider = self._provider_info
        if provider is None or provider.api_base:
            return provider.api_base if provider else self.base_url
        if provider.name == "litellm_proxy":
            return os.getenv("LITELLM_PROXY_API_BASE")
        if provider.name == "openrouter":
            return (
                litellm.api_base
                or os.getenv("OPENROUTER_API_BASE")
                or "https://openrouter.ai/api/v1"
            )
        if provider.name == "openai":
            return (
                litellm.api_base
                or os.getenv("OPENAI_BASE_URL")
                or os.getenv("OPENAI_API_BASE")
                or "https://api.openai.com/v1"
            )
        return self.base_url

    def _chat_replay_route(self) -> str:
        return chat_route(
            self._infer_litellm_provider(), self.model, self._chat_replay_base()
        )

    def _is_openrouter_chat(self) -> bool:
        return (
            self._infer_litellm_provider() == "openrouter"
            or urlsplit(self._chat_replay_base() or "").hostname == "openrouter.ai"
        )

    def _build_completion_result(
        self,
        resp: ModelResponse,
        session: LLMSession | None = None,
        *,
        attempt_id: str | None = None,
        provider_usage: ProviderUsage | None = None,
    ) -> LLMResponse:
        """Convert a raw :class:`ModelResponse` into an :class:`LLMResponse`."""
        if session is None:
            session = self.session
        first_choice = resp["choices"][0]
        raw_message = first_choice["message"]
        message = Message.from_llm_chat_message(raw_message)
        details = read_details(raw_message) if self._is_openrouter_chat() else None
        if message.reasoning_content or message.thinking_blocks or details:
            message.chat_replay = ChatReplay(
                route=self._chat_replay_route(), reasoning_details=details or []
            )
        return LLMResponse(
            message=message,
            metrics=session.metrics.get_snapshot(),
            raw_response=resp,
            attempt_id=attempt_id,
            provider_usage=provider_usage,
        )

    def _build_responses_result(
        self,
        resp: ResponsesAPIResponse,
        session: LLMSession | None = None,
        *,
        attempt_id: str | None = None,
        provider_usage: ProviderUsage | None = None,
    ) -> LLMResponse:
        """Convert a raw :class:`ResponsesAPIResponse` into an :class:`LLMResponse`."""
        if session is None:
            session = self.session
        message = Message.from_llm_responses_output(resp.output)
        return LLMResponse(
            message=message,
            metrics=session.metrics.get_snapshot(),
            raw_response=resp,
            attempt_id=attempt_id,
            provider_usage=provider_usage,
        )

    def _build_responses_call_kwargs(
        self,
        input_items: list[dict[str, Any]],
        instructions: str | None,
        resp_tools: list[Any] | None,
        final_kwargs: dict[str, Any],
        auth_values: tuple[str | None, dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Build the shared kwargs dict for litellm_responses / litellm_aresponses."""
        typed_input: ResponseInputParam | str = (
            cast(ResponseInputParam, input_items) if input_items else ""
        )
        provider_info = self._provider_info
        assert provider_info is not None
        api_key_value, subscription_headers = (
            auth_values if auth_values is not None else self._get_litellm_auth_values()
        )
        if subscription_headers:
            final_kwargs = {
                **final_kwargs,
                "extra_headers": {
                    **(final_kwargs.get("extra_headers") or {}),
                    **subscription_headers,
                },
            }
        return {
            **provider_info.as_litellm_call_kwargs(api_key=api_key_value),
            "input": typed_input,
            "instructions": instructions,
            "tools": resp_tools,
            "api_base": provider_info.api_base,
            "api_version": self.api_version,
            "timeout": self.timeout,
            "drop_params": self.drop_params,
            "seed": self.seed,
            **self._aws_kwargs(),
            **final_kwargs,
        }

    def _process_stream_event(
        self, event: ResponseStreamEvent, *, emit_deltas: bool = True
    ) -> tuple[object | None, ModelResponseStream | None]:
        """Extract output item and delta chunk from a Responses stream event.

        Args:
            event: A single Responses streaming event.
            emit_deltas: When ``False`` the delta chunk is never built — skip
                the allocation when there is no stream callback to receive it.

        Returns:
            (output_item, delta_chunk) — either or both may be ``None``.
        """
        output_item: object | None = None
        delta_chunk: ModelResponseStream | None = None

        # Collect finished output items
        if (
            isinstance(event, OutputItemEvent)
            and event.type == ResponsesAPIStreamEvents.OUTPUT_ITEM_DONE
        ):
            output_item = event.item

        if emit_deltas and isinstance(
            event,
            (
                OutputTextDeltaEvent,
                RefusalDeltaEvent,
                ReasoningSummaryTextDeltaEvent,
            ),
        ):
            delta = event.delta
            if delta:
                # ModelResponseStream mints a fresh id per instance, and a
                # changed chunk id reads as a retry (StreamContext._emit_delta).
                delta_chunk = ModelResponseStream(
                    id=event.item_id,
                    choices=[StreamingChoices(delta=Delta(content=delta))],
                )

        return output_item, delta_chunk

    def _finalize_stream_response(
        self,
        completed_response: ResponseCompletedEvent | None,
        collected_output_items: list[Any],
        session: LLMSession | None = None,
        *,
        stream: object = None,
        transport: ResponsesTransport | None = None,
        attempt_id: str | None = None,
    ) -> tuple[ResponsesAPIResponse, ProviderUsage | None]:
        """Validate and patch the completed response from a Responses stream.

        Raises:
            LLMNoResponseError: If the stream finished without a completed
                response or with an unexpected event type.
        """
        if completed_response is None:
            raise LLMNoResponseError(
                "Responses stream finished without a completed response"
            )
        if not isinstance(completed_response, ResponseCompletedEvent):
            raise LLMNoResponseError(
                f"Unexpected completed event: {type(completed_response)}"
            )

        completed_resp = completed_response.response
        # Patch empty output with items collected from stream
        if not completed_resp.output and collected_output_items:
            completed_resp.output = collected_output_items

        if session is None:
            session = self.session
        wire_usage = transport.bind(completed_resp) if transport is not None else None
        provider_usage = wire_usage.reported() if wire_usage else None
        header = responses_stream_cost_header(stream)
        if header is None and wire_usage is not None and transport is not None:
            header = transport.buffered_header
        session.telemetry.on_response(
            completed_resp,
            provider_info=self._provider_info,
            attempt_id=attempt_id,
            provider_usage=provider_usage,
            wire_cost_header=header,
            wire_usage=wire_usage,
        )
        return completed_resp, provider_usage

    def _prepare_completion_params(
        self,
        messages: list[Message],
        tools: Sequence[ToolDefinition] | None,
        add_security_risk_prediction: bool,
        kwargs: dict[str, Any],
        call_context: LLMCallContext | None = None,
        add_summary: bool = True,
    ) -> tuple[
        list[dict[str, Any]],
        list[ChatCompletionToolParam],
        bool,
        dict[str, Any],
        dict[str, Any],
    ]:
        """Shared setup for :meth:`completion`.

        Returns:
            (formatted_messages, cc_tools, use_mock_tools, call_kwargs,
             telemetry_ctx)
        """
        self._validate_image_request(messages)
        formatted_messages = self.format_messages_for_llm(messages)
        return self._finalize_completion_params(
            formatted_messages,
            tools,
            add_security_risk_prediction,
            kwargs,
            call_context=call_context,
            add_summary=add_summary,
        )

    async def _aprepare_completion_params(
        self,
        messages: list[Message],
        tools: Sequence[ToolDefinition] | None,
        add_security_risk_prediction: bool,
        kwargs: dict[str, Any],
        call_context: LLMCallContext | None = None,
        add_summary: bool = True,
    ) -> tuple[
        list[dict[str, Any]],
        list[ChatCompletionToolParam],
        bool,
        dict[str, Any],
        dict[str, Any],
    ]:
        """Async variant of :meth:`_prepare_completion_params`.

        Uses :meth:`aformat_messages_for_llm` so the (potentially blocking)
        image-inlining pass is offloaded to a worker thread instead of running
        on the event loop.
        """
        self._validate_image_request(messages)
        formatted_messages = await self.aformat_messages_for_llm(messages)
        return self._finalize_completion_params(
            formatted_messages,
            tools,
            add_security_risk_prediction,
            kwargs,
            call_context=call_context,
            add_summary=add_summary,
        )

    def _finalize_completion_params(
        self,
        formatted_messages: list[dict[str, Any]],
        tools: Sequence[ToolDefinition] | None,
        add_security_risk_prediction: bool,
        kwargs: dict[str, Any],
        call_context: LLMCallContext | None = None,
        add_summary: bool = True,
    ) -> tuple[
        list[dict[str, Any]],
        list[ChatCompletionToolParam],
        bool,
        dict[str, Any],
        dict[str, Any],
    ]:
        """Finalize chat completion params from already-formatted messages.

        Shared post-formatting steps for :meth:`_prepare_completion_params`
        and :meth:`_aprepare_completion_params`: tool conversion, mock-tool
        prompt substitution, kwargs normalization and telemetry context.
        """
        # Defensive copy — this method mutates kwargs (e.g. kwargs["tools"])
        # and the caller should not observe those side-effects.
        kwargs = dict(kwargs)

        # 2) choose function-calling strategy
        use_native_fc = self.native_tool_calling
        original_fncall_msgs = copy.deepcopy(formatted_messages)

        # Convert Tool objects to ChatCompletionToolParam once here
        cc_tools: list[ChatCompletionToolParam] = []
        if tools:
            cc_tools = [
                t.to_openai_tool(
                    add_security_risk_prediction=add_security_risk_prediction,
                    add_summary=add_summary,
                )
                for t in tools
            ]

        use_mock_tools = self.should_mock_tool_calls(cc_tools)
        if use_mock_tools:
            logger.debug(
                "LLM.completion: mocking function-calling via prompt "
                f"for model {self.model}"
            )
            formatted_messages, kwargs = self.pre_request_prompt_mock(
                formatted_messages,
                cc_tools or [],
                kwargs,
                include_security_params=add_security_risk_prediction,
                include_summary_param=add_summary,
            )

        # 3) normalize provider params
        # Only pass tools when native FC is active
        kwargs["tools"] = cc_tools if (bool(cc_tools) and use_native_fc) else None
        has_tools_flag = bool(cc_tools) and use_native_fc
        # Behavior-preserving: delegate to select_chat_options
        call_kwargs = select_chat_options(
            self,
            kwargs,
            has_tools=has_tools_flag,
            call_context=call_context,
            gateway_provider=None if self.is_subscription else self._provider_info,
        )

        # 3a) joint input/output budget clamp (e.g. Bedrock-Anthropic)
        call_kwargs = self._clamp_max_tokens_for_joint_budget(
            call_kwargs,
            formatted_messages,
            [] if use_mock_tools else cc_tools,
        )

        # 4) request context for telemetry (always include context_window for metrics)
        # Always pass context_window so metrics are tracked even when
        # logging is disabled.
        telemetry = self.session_for(call_context).telemetry
        telemetry_ctx: dict[str, Any] = {
            "context_window": self.effective_max_input_tokens or 0,
            "messages": formatted_messages[:],  # already simple dicts
        }
        if telemetry.completion_logging_enabled:
            telemetry_ctx.update(
                {
                    "tools": tools,
                    "kwargs": {k: v for k, v in call_kwargs.items()},
                }
            )
            if tools and not use_native_fc:
                telemetry_ctx["raw_messages"] = original_fncall_msgs

        return (
            formatted_messages,
            cc_tools,
            use_mock_tools,
            call_kwargs,
            telemetry_ctx,
        )

    def _prepare_responses_params(
        self,
        messages: list[Message],
        tools: Sequence[ToolDefinition] | None,
        include: list[str] | None,
        store: bool | None,
        add_security_risk_prediction: bool,
        kwargs: dict[str, Any],
        call_context: LLMCallContext | None = None,
        add_summary: bool = True,
    ) -> tuple[
        str | None,
        list[dict[str, Any]],
        list[Any] | None,
        dict[str, Any],
        dict[str, Any],
    ]:
        """Shared setup for :meth:`responses`.

        Returns:
            (instructions, input_items, resp_tools, call_kwargs,
             telemetry_ctx)
        """
        self._validate_image_request(messages)
        instructions, input_items = self.format_messages_for_responses(messages)
        return self._finalize_responses_params(
            instructions,
            input_items,
            tools,
            include,
            store,
            add_security_risk_prediction,
            kwargs,
            call_context=call_context,
            add_summary=add_summary,
        )

    async def _aprepare_responses_params(
        self,
        messages: list[Message],
        tools: Sequence[ToolDefinition] | None,
        include: list[str] | None,
        store: bool | None,
        add_security_risk_prediction: bool,
        kwargs: dict[str, Any],
        call_context: LLMCallContext | None = None,
        add_summary: bool = True,
    ) -> tuple[
        str | None,
        list[dict[str, Any]],
        list[Any] | None,
        dict[str, Any],
        dict[str, Any],
    ]:
        """Async variant of :meth:`_prepare_responses_params`.

        Uses :meth:`aformat_messages_for_responses` so the image-inlining
        pass runs off the event loop.
        """
        self._validate_image_request(messages)
        instructions, input_items = await self.aformat_messages_for_responses(messages)
        return self._finalize_responses_params(
            instructions,
            input_items,
            tools,
            include,
            store,
            add_security_risk_prediction,
            kwargs,
            call_context=call_context,
            add_summary=add_summary,
        )

    def _finalize_responses_params(
        self,
        instructions: str | None,
        input_items: list[dict[str, Any]],
        tools: Sequence[ToolDefinition] | None,
        include: list[str] | None,
        store: bool | None,
        add_security_risk_prediction: bool,
        kwargs: dict[str, Any],
        call_context: LLMCallContext | None = None,
        add_summary: bool = True,
    ) -> tuple[
        str | None,
        list[dict[str, Any]],
        list[Any] | None,
        dict[str, Any],
        dict[str, Any],
    ]:
        """Finalize Responses params from already-formatted inputs.

        Shared post-formatting steps for :meth:`_prepare_responses_params`
        and :meth:`_aprepare_responses_params`.
        """
        # Defensive copy — select_responses_options may mutate kwargs.
        kwargs = dict(kwargs)

        # Convert Tool objects to Responses ToolParam
        # (Responses path always supports function tools)
        resp_tools = (
            [
                t.to_responses_tool(
                    add_security_risk_prediction=add_security_risk_prediction,
                    add_summary=add_summary,
                )
                for t in tools
            ]
            if tools
            else None
        )

        # Normalize/override Responses kwargs consistently
        call_kwargs = select_responses_options(
            self,
            kwargs,
            include=include,
            store=store,
            call_context=call_context,
            gateway_provider=None if self.is_subscription else self._provider_info,
        )

        # Request context for telemetry (always include context_window for metrics)
        # Always pass context_window so metrics are tracked even when
        # logging is disabled.
        telemetry = self.session_for(call_context).telemetry
        telemetry_ctx: dict[str, Any] = {
            "context_window": self.effective_max_input_tokens or 0,
            "instructions": instructions,
            "input": input_items[:],
        }
        if telemetry.completion_logging_enabled:
            telemetry_ctx.update(
                {
                    "llm_path": "responses",
                    "tools": tools,
                    "kwargs": {k: v for k, v in call_kwargs.items()},
                }
            )

        return instructions, input_items, resp_tools, call_kwargs, telemetry_ctx

    def _validate_chat_response(
        self,
        resp: ModelResponse,
        *,
        use_mock_tools: bool,
        formatted_messages: list[dict[str, Any]],
        cc_tools: list[ChatCompletionToolParam],
        add_security_risk_prediction: bool,
        session: LLMSession | None = None,
        attempt_id: str | None = None,
        provider_usage: ProviderUsage | None = None,
        add_summary: bool = True,
    ) -> ModelResponse:
        """Post-process a chat completion response inside the retry boundary.

        The raw (pre-mock) response is consumed internally by
        ``Telemetry.on_response`` and is not returned to the caller.

        Raises:
            LLMNoResponseError: If the response has no choices, or its only
                choice carries no text content, no tool calls, and no
                reasoning. Raising here, inside the retry boundary, ensures
                both cases are retried.
        """
        raw_resp: ModelResponse | None = None
        if use_mock_tools:
            raw_resp = copy.deepcopy(resp)
            resp = self.post_response_prompt_mock(
                resp,
                nonfncall_msgs=formatted_messages,
                tools=cc_tools,
                include_security_params=add_security_risk_prediction,
                include_summary_param=add_summary,
            )

        # 6) telemetry
        if session is None:
            session = self.session
        session.telemetry.on_response(
            resp,
            raw_resp=raw_resp,
            attempt_id=attempt_id,
            provider_usage=provider_usage,
            provider_info=self._provider_info,
        )

        # Ensure at least one choice.
        # Gemini sometimes returns empty choices; we raise LLMNoResponseError here
        # inside the retry boundary so it is retried.
        if not resp.get("choices") or len(resp["choices"]) < 1:
            raise LLMNoResponseError(
                "Response choices is less than 1. Response: " + str(resp)
            )

        # A content-free completion is a provider failure, not agent behaviour
        # (#6085): returning it would persist an empty agent message whose
        # corrective nudge does not break the stuck detector's agent streak.
        # A completion cut off by the output-token cap (e.g. the profile
        # pre-flight ping with max_tokens=1) is deterministic, so retrying it
        # would only repeat the same empty answer.
        choice = resp["choices"][0]
        message = Message.from_llm_chat_message(choice["message"])
        has_content = any(
            isinstance(c, TextContent) and bool(c.text.strip()) for c in message.content
        )
        if not (
            choice.get("finish_reason") == "length"
            or has_content
            or message.tool_calls
            or message.reasoning_content
            or message.thinking_blocks
            or (self._is_openrouter_chat() and read_details(choice["message"]))
        ):
            raise LLMNoResponseError(
                "Response choices[0] message has no content, tool calls, or "
                "reasoning. Response: " + str(resp)
            )
        return resp

    def generate(
        self,
        messages: list[Message],
        tools: Sequence[ToolDefinition] | None = None,
        include: list[str] | None = None,
        store: bool | None = None,
        add_security_risk_prediction: bool = False,
        on_token: TokenCallbackType | None = None,
        call_context: LLMCallContext | None = None,
        *,
        add_summary: bool = True,
        **kwargs,
    ) -> LLMResponse:
        """Generate a response using the configured API mode."""
        if self.uses_responses_api():
            return self.responses(
                messages=messages,
                tools=tools,
                include=include,
                store=store,
                add_security_risk_prediction=add_security_risk_prediction,
                add_summary=add_summary,
                on_token=on_token,
                call_context=call_context,
                **kwargs,
            )
        return self.completion(
            messages=messages,
            tools=tools,
            add_security_risk_prediction=add_security_risk_prediction,
            add_summary=add_summary,
            on_token=on_token,
            call_context=call_context,
            **kwargs,
        )

    async def agenerate(
        self,
        messages: list[Message],
        tools: Sequence[ToolDefinition] | None = None,
        include: list[str] | None = None,
        store: bool | None = None,
        add_security_risk_prediction: bool = False,
        on_token: AnyTokenCallbackType | None = None,
        call_context: LLMCallContext | None = None,
        *,
        add_summary: bool = True,
        **kwargs,
    ) -> LLMResponse:
        """Async variant of :meth:`generate`."""
        if self.uses_responses_api():
            return await self.aresponses(
                messages=messages,
                tools=tools,
                include=include,
                store=store,
                add_security_risk_prediction=add_security_risk_prediction,
                add_summary=add_summary,
                on_token=on_token,
                call_context=call_context,
                **kwargs,
            )
        return await self.acompletion(
            messages=messages,
            tools=tools,
            add_security_risk_prediction=add_security_risk_prediction,
            add_summary=add_summary,
            on_token=on_token,
            call_context=call_context,
            **kwargs,
        )

    # =========================================================================
    # Chat Completion API
    # =========================================================================

    def completion(
        self,
        messages: list[Message],
        tools: Sequence[ToolDefinition] | None = None,
        add_security_risk_prediction: bool = False,
        on_token: TokenCallbackType | None = None,
        call_context: LLMCallContext | None = None,
        *,
        add_summary: bool = True,
        **kwargs,
    ) -> LLMResponse:
        """Generate a completion from the language model.

        This is the method for getting responses from the model via Completion API.
        It handles message formatting, tool calling, and response processing.

        Args:
            messages: List of conversation messages.
            tools: Optional list of tools available to the model.
            add_security_risk_prediction: Add security_risk field to tool schemas.
            on_token: Optional callback for streaming tokens.
            **kwargs: Additional arguments passed to the LLM API.

        Returns:
            LLMResponse containing the model's response and metadata.

        Note:
            Summary field is always added to tool schemas for transparency and
            explainability of agent actions.
        """
        _pinned_kwargs = kwargs.copy()
        pinned = self._call_pinned_fallback(
            lambda fb: fb.completion(
                messages,
                tools,
                add_security_risk_prediction=add_security_risk_prediction,
                add_summary=add_summary,
                on_token=on_token,
                call_context=call_context,
                **_pinned_kwargs,
            ),
            call_context,
        )
        if pinned is not None:
            return pinned

        # Resolve provider-aware runtime metadata (e.g. OpenRouter route limits)
        # before the first completion so ``effective_max_input_tokens`` /
        # ``effective_max_output_tokens`` reflect the actual runtime route for
        # any context management that runs later in this call. The result is
        # cached (1h TTL) and negative-cached on failure, and the probe is a
        # no-op for providers without runtime metadata.
        self.resolve_runtime_metadata()
        session = self.session_for(call_context)

        _caller_kwargs = kwargs.copy()
        enable_streaming = bool(kwargs.get("stream", False)) or self.stream
        if enable_streaming and on_token is None:
            # Gracefully degrade to non-streaming rather than crashing a run when
            # streaming is requested without a callback wired. See #4014.
            logger.debug(
                "Streaming requested without an on_token callback; "
                "falling back to a non-streaming completion."
            )
            enable_streaming = False
            kwargs.pop("stream", None)
        elif enable_streaming:
            kwargs["stream"] = True

        (
            formatted_messages,
            cc_tools,
            use_mock_tools,
            call_kwargs,
            telemetry_ctx,
        ) = self._prepare_completion_params(
            messages,
            tools,
            add_security_risk_prediction,
            kwargs,
            call_context=call_context,
            add_summary=add_summary,
        )

        @self._make_retry_decorator()
        @capture_attempt(self.usage_id)
        def _one_attempt(
            **retry_kwargs: Any,
        ) -> tuple[ModelResponse, str, ProviderUsage | None]:
            attempt_id = _new_attempt_id()
            session.telemetry.on_request(telemetry_ctx=telemetry_ctx)
            final_kwargs = {**call_kwargs, **retry_kwargs}
            transport = ChatTransport(on_body=raw_response_recorder())
            resp = self._transport_call(
                observer=transport,
                messages=formatted_messages,
                **final_kwargs,
                enable_streaming=enable_streaming,
                on_token=on_token,
            )
            provider_usage = transport.bind(resp.id)
            resp = self._validate_chat_response(
                resp,
                use_mock_tools=use_mock_tools,
                formatted_messages=formatted_messages,
                cc_tools=cc_tools,
                add_security_risk_prediction=add_security_risk_prediction,
                add_summary=add_summary,
                session=session,
                attempt_id=attempt_id,
                provider_usage=provider_usage,
            )
            return resp, attempt_id, provider_usage

        try:
            result, attempt_id, provider_usage = _one_attempt()
            return self._build_completion_result(
                result, session, attempt_id=attempt_id, provider_usage=provider_usage
            )
        except Exception as e:
            # If the prompt cache content is too small for the provider's
            # minimum token threshold (e.g., Vertex AI requires ≥4096 tokens),
            # retry without prompt caching markers.
            if is_prompt_cache_too_small(e) and self.is_caching_prompt_active():
                logger.warning(
                    "Prompt cache content too small for provider minimum, "
                    "retrying without prompt caching"
                )
                no_cache_llm = self.model_copy(update={"caching_prompt": False})
                return no_cache_llm.completion(
                    messages,
                    tools,
                    add_security_risk_prediction=add_security_risk_prediction,
                    add_summary=add_summary,
                    on_token=on_token,
                    call_context=call_context,
                    **_caller_kwargs,
                )
            # If the credential was rejected (401) and a refresh hook can supply
            # a fresh key, re-resolve it and retry the call exactly once.
            refreshed_key = self._resolve_refreshed_api_key(e)
            if refreshed_key is not None:
                logger.warning(
                    "Authentication error; refreshing API key and retrying once."
                )
                return self._auth_refreshed_llm(refreshed_key).completion(
                    messages,
                    tools,
                    add_security_risk_prediction=add_security_risk_prediction,
                    add_summary=add_summary,
                    on_token=on_token,
                    call_context=call_context,
                    **_caller_kwargs,
                )
            return self._handle_error(
                e,
                lambda fb: fb.completion(
                    messages,
                    tools,
                    add_security_risk_prediction=add_security_risk_prediction,
                    add_summary=add_summary,
                    on_token=on_token,
                    call_context=call_context,
                    **_caller_kwargs,
                ),
                session,
                call_context,
            )

    # =========================================================================
    # Async Chat Completion API
    # =========================================================================
    async def acompletion(
        self,
        messages: list[Message],
        tools: Sequence[ToolDefinition] | None = None,
        add_security_risk_prediction: bool = False,
        on_token: AnyTokenCallbackType | None = None,
        call_context: LLMCallContext | None = None,
        *,
        add_summary: bool = True,
        **kwargs,
    ) -> LLMResponse:
        """Async variant of :meth:`completion`.

        Uses ``litellm.acompletion`` under the hood, freeing the event loop
        while waiting for the LLM provider response.
        """
        _pinned_kwargs = kwargs.copy()
        _pinned_token = cast("TokenCallbackType | None", on_token)
        pinned = await self._acall_pinned_fallback(
            lambda fb: fb.completion(
                messages,
                tools,
                add_security_risk_prediction=add_security_risk_prediction,
                add_summary=add_summary,
                on_token=_pinned_token,
                call_context=call_context,
                **_pinned_kwargs,
            ),
            call_context,
        )
        if pinned is not None:
            return pinned

        # Resolve provider-aware runtime metadata (e.g. OpenRouter route limits)
        # before the first completion on the agent-server async path so
        # ``effective_max_input_tokens`` reflects the actual runtime route.
        # The result is cached (1h TTL) and negative-cached on failure, and the
        # probe is a no-op for providers without runtime metadata, so repeated
        # calls are cheap.
        await self.aresolve_runtime_metadata()
        session = self.session_for(call_context)

        _caller_kwargs = kwargs.copy()
        enable_streaming = bool(kwargs.get("stream", False)) or self.stream
        if enable_streaming and on_token is None:
            # Gracefully degrade to non-streaming rather than crashing a run when
            # streaming is requested without a callback wired. See #4014.
            logger.debug(
                "Streaming requested without an on_token callback; "
                "falling back to a non-streaming completion."
            )
            enable_streaming = False
            kwargs.pop("stream", None)
        elif enable_streaming:
            kwargs["stream"] = True

        (
            formatted_messages,
            cc_tools,
            use_mock_tools,
            call_kwargs,
            telemetry_ctx,
        ) = await self._aprepare_completion_params(
            messages,
            tools,
            add_security_risk_prediction,
            kwargs,
            call_context=call_context,
            add_summary=add_summary,
        )

        @self._make_retry_decorator()
        @capture_attempt(self.usage_id)
        @self._async_hard_timeout_decorator()
        async def _one_attempt(
            **retry_kwargs: Any,
        ) -> tuple[ModelResponse, str, ProviderUsage | None]:
            attempt_id = _new_attempt_id()
            session.telemetry.on_request(telemetry_ctx=telemetry_ctx)
            final_kwargs = {**call_kwargs, **retry_kwargs}
            transport = ChatTransport(on_body=raw_response_recorder())
            resp = await self._atransport_call(
                observer=transport,
                messages=formatted_messages,
                **final_kwargs,
                enable_streaming=enable_streaming,
                on_token=on_token,
            )
            provider_usage = transport.bind(resp.id)
            resp = self._validate_chat_response(
                resp,
                use_mock_tools=use_mock_tools,
                formatted_messages=formatted_messages,
                cc_tools=cc_tools,
                add_security_risk_prediction=add_security_risk_prediction,
                add_summary=add_summary,
                session=session,
                attempt_id=attempt_id,
                provider_usage=provider_usage,
            )
            return resp, attempt_id, provider_usage

        try:
            result, attempt_id, provider_usage = await _one_attempt()
            return self._build_completion_result(
                result, session, attempt_id=attempt_id, provider_usage=provider_usage
            )
        except Exception as e:
            # If the prompt cache content is too small for the provider's
            # minimum token threshold (e.g., Vertex AI requires ≥4096 tokens),
            # retry without prompt caching markers.
            if is_prompt_cache_too_small(e) and self.is_caching_prompt_active():
                logger.warning(
                    "Prompt cache content too small for provider minimum, "
                    "retrying without prompt caching"
                )
                no_cache_llm = self.model_copy(update={"caching_prompt": False})
                return await no_cache_llm.acompletion(
                    messages,
                    tools,
                    add_security_risk_prediction=add_security_risk_prediction,
                    add_summary=add_summary,
                    on_token=on_token,
                    call_context=call_context,
                    **_caller_kwargs,
                )
            # If the credential was rejected (401) and a refresh hook can supply
            # a fresh key, re-resolve it (off the event loop) and retry once.
            loop = asyncio.get_running_loop()
            refreshed_key = await loop.run_in_executor(
                None, self._resolve_refreshed_api_key, e
            )
            if refreshed_key is not None:
                logger.warning(
                    "Authentication error; refreshing API key and retrying once."
                )
                return await self._auth_refreshed_llm(refreshed_key).acompletion(
                    messages,
                    tools,
                    add_security_risk_prediction=add_security_risk_prediction,
                    add_summary=add_summary,
                    on_token=on_token,
                    call_context=call_context,
                    **_caller_kwargs,
                )
            # Fallback is synchronous; cast the token callback since the
            # fallback LLM's sync path accepts TokenCallbackType.
            _fb_token = cast("TokenCallbackType | None", on_token)
            return await self._ahandle_error(
                e,
                lambda fb: fb.completion(
                    messages,
                    tools,
                    add_security_risk_prediction=add_security_risk_prediction,
                    add_summary=add_summary,
                    on_token=_fb_token,
                    call_context=call_context,
                    **_caller_kwargs,
                ),
                session,
                call_context,
            )

    # =========================================================================
    # Responses API (v1)
    # =========================================================================
    def responses(
        self,
        messages: list[Message],
        tools: Sequence[ToolDefinition] | None = None,
        include: list[str] | None = None,
        store: bool | None = None,
        add_security_risk_prediction: bool = False,
        on_token: TokenCallbackType | None = None,
        call_context: LLMCallContext | None = None,
        *,
        add_summary: bool = True,
        **kwargs,
    ) -> LLMResponse:
        """Alternative invocation path using OpenAI Responses API via LiteLLM.

        Maps Message[] -> (instructions, input[]) and returns LLMResponse.

        Args:
            messages: List of conversation messages
            tools: Optional list of tools available to the model
            include: Optional list of fields to include in response
            store: Whether to store the conversation
            add_security_risk_prediction: Add security_risk field to tool schemas
            on_token: Optional callback for streaming deltas
            **kwargs: Additional arguments passed to the API

        Note:
            Summary field is always added to tool schemas for transparency and
            explainability of agent actions.
        """
        _pinned_kwargs = kwargs.copy()
        pinned = self._call_pinned_fallback(
            lambda fb: fb.responses(
                messages,
                tools,
                include,
                store,
                add_security_risk_prediction=add_security_risk_prediction,
                add_summary=add_summary,
                on_token=on_token,
                call_context=call_context,
                **_pinned_kwargs,
            ),
            call_context,
        )
        if pinned is not None:
            return pinned

        # Resolve provider-aware runtime metadata before the first request so
        # ``effective_max_input_tokens`` / ``effective_max_output_tokens``
        # reflect the actual runtime route during subsequent context management.
        # Cached (1h TTL) / negative-cached; no-op for providers without runtime
        # metadata.
        self.resolve_runtime_metadata()
        session = self.session_for(call_context)

        _caller_kwargs = kwargs.copy()
        user_enable_streaming = bool(kwargs.get("stream", False)) or self.stream
        if user_enable_streaming and on_token is None and not self.requires_streaming:
            # Gracefully degrade to non-streaming rather than crashing a run when
            # streaming is requested without a callback wired. Providers that
            # require streaming are exempt — they drain the stream internally
            # without an on_token callback. See requires_streaming and #4014.
            logger.debug(
                "Streaming requested without an on_token callback; "
                "falling back to a non-streaming responses call."
            )
            user_enable_streaming = False
            kwargs.pop("stream", None)
        elif user_enable_streaming:
            kwargs["stream"] = True

        (
            instructions,
            input_items,
            resp_tools,
            call_kwargs,
            telemetry_ctx,
        ) = self._prepare_responses_params(
            messages,
            tools,
            include,
            store,
            add_security_risk_prediction,
            kwargs,
            call_context=call_context,
            add_summary=add_summary,
        )

        @self._make_retry_decorator()
        @capture_attempt(self.usage_id)
        def _one_attempt(
            **retry_kwargs: Any,
        ) -> tuple[ResponsesAPIResponse, str, ProviderUsage | None]:
            attempt_id = _new_attempt_id()
            session.telemetry.on_request(telemetry_ctx=telemetry_ctx)
            final_kwargs = {**call_kwargs, **retry_kwargs}
            litellm_kwargs = self._build_responses_call_kwargs(
                input_items, instructions, resp_tools, final_kwargs
            )
            transport = ResponsesTransport(collect_tokens=True)
            ret = litellm_responses(
                **transport.with_observed_client(
                    record_request(litellm_kwargs, "responses"), use_async=False
                )
            )

            if isinstance(ret, ResponsesAPIResponse):
                record_response(ret)
                wire_usage = transport.bind(ret)
                provider_usage = wire_usage.reported() if wire_usage else None
                if user_enable_streaming:
                    logger.warning(
                        "Responses streaming was requested, but the "
                        "provider returned a non-streaming response; "
                        "no on_token deltas will be emitted."
                    )
                session.telemetry.on_response(
                    ret,
                    provider_info=self._provider_info,
                    attempt_id=attempt_id,
                    provider_usage=provider_usage,
                    wire_cost_header=transport.buffered_header if wire_usage else None,
                    wire_usage=wire_usage,
                )
                return ret, attempt_id, provider_usage

            # When stream=True, LiteLLM returns a streaming
            # iterator rather than a single ResponsesAPIResponse.
            # Third-party wrappers may replace LiteLLM's concrete
            # iterator with another iterable, so drain by protocol.
            if final_kwargs.get("stream", False):
                stream_callback = on_token if user_enable_streaming else None
                # Collect output items from streaming events.
                # Some endpoints (e.g., Codex subscription) send
                # output items as separate events but the final
                # response.completed event has output=[].  We
                # accumulate them here and patch the completed
                # response if needed.
                collected_output_items: list[object] = []
                completed_response = get_completed_response(ret)
                if not isinstance(ret, Iterable):
                    raise TypeError(f"Expected a response stream, got {type(ret)}")
                transport.observe_stream(ret)
                record_stream(ret)
                try:
                    for event in response_events(ret):
                        record_fragment(event)
                        if isinstance(event, ResponseCompletedEvent):
                            completed_response = event
                        output_item, delta_chunk = self._process_stream_event(
                            event, emit_deltas=stream_callback is not None
                        )
                        if output_item is not None:
                            collected_output_items.append(output_item)
                        if stream_callback is not None and delta_chunk is not None:
                            stream_callback(delta_chunk)
                finally:
                    close_responses_stream(ret)

                completed_response = get_completed_response(ret, completed_response)
                response, provider_usage = self._finalize_stream_response(
                    completed_response,
                    collected_output_items,
                    session,
                    stream=ret,
                    transport=transport,
                    attempt_id=attempt_id,
                )
                record_response(response)
                return response, attempt_id, provider_usage

            raise AssertionError(f"Expected ResponsesAPIResponse, got {type(ret)}")

        try:
            result, attempt_id, provider_usage = _one_attempt()
            return self._build_responses_result(
                result, session, attempt_id=attempt_id, provider_usage=provider_usage
            )
        except Exception as e:
            # If the prompt cache content is too small for the provider's
            # minimum token threshold (e.g., Vertex AI requires ≥4096 tokens),
            # retry without prompt caching markers.
            if is_prompt_cache_too_small(e) and self.is_caching_prompt_active():
                logger.warning(
                    "Prompt cache content too small for provider minimum, "
                    "retrying without prompt caching"
                )
                no_cache_llm = self.model_copy(update={"caching_prompt": False})
                return no_cache_llm.responses(
                    messages,
                    tools,
                    include,
                    store,
                    add_security_risk_prediction=add_security_risk_prediction,
                    add_summary=add_summary,
                    on_token=on_token,
                    call_context=call_context,
                    **_caller_kwargs,
                )
            # If the credential was rejected (401) and a refresh hook can supply
            # a fresh key, re-resolve it and retry the call exactly once.
            refreshed_key = self._resolve_refreshed_api_key(e)
            if refreshed_key is not None:
                logger.warning(
                    "Authentication error; refreshing API key and retrying once."
                )
                return self._auth_refreshed_llm(refreshed_key).responses(
                    messages,
                    tools,
                    include,
                    store,
                    add_security_risk_prediction=add_security_risk_prediction,
                    add_summary=add_summary,
                    on_token=on_token,
                    call_context=call_context,
                    **_caller_kwargs,
                )
            return self._handle_error(
                e,
                lambda fb: fb.responses(
                    messages,
                    tools,
                    include,
                    store,
                    add_security_risk_prediction=add_security_risk_prediction,
                    add_summary=add_summary,
                    on_token=on_token,
                    call_context=call_context,
                    **_caller_kwargs,
                ),
                session,
                call_context,
            )

    # =========================================================================
    # Async Responses API
    # =========================================================================
    async def aresponses(
        self,
        messages: list[Message],
        tools: Sequence[ToolDefinition] | None = None,
        include: list[str] | None = None,
        store: bool | None = None,
        add_security_risk_prediction: bool = False,
        on_token: AnyTokenCallbackType | None = None,
        call_context: LLMCallContext | None = None,
        *,
        add_summary: bool = True,
        **kwargs,
    ) -> LLMResponse:
        """Async variant of :meth:`responses`.

        Uses ``litellm.aresponses`` under the hood, freeing the event loop
        while waiting for the LLM provider response.
        """
        _pinned_kwargs = kwargs.copy()
        _pinned_token = cast("TokenCallbackType | None", on_token)
        pinned = await self._acall_pinned_fallback(
            lambda fb: fb.responses(
                messages,
                tools,
                include,
                store,
                add_security_risk_prediction=add_security_risk_prediction,
                add_summary=add_summary,
                on_token=_pinned_token,
                call_context=call_context,
                **_pinned_kwargs,
            ),
            call_context,
        )
        if pinned is not None:
            return pinned

        # See :meth:`acompletion`: resolve provider-aware runtime metadata before
        # the first request so context management reads runtime (not model-level)
        # limits. No blocking network I/O in-process.
        await self.aresolve_runtime_metadata()
        session = self.session_for(call_context)

        _caller_kwargs = kwargs.copy()
        user_enable_streaming = bool(kwargs.get("stream", False)) or self.stream
        if user_enable_streaming and on_token is None and not self.requires_streaming:
            # Gracefully degrade to non-streaming rather than crashing a run when
            # streaming is requested without a callback wired. Providers that
            # require streaming are exempt — they drain the stream internally
            # without an on_token callback. See requires_streaming and #4014.
            logger.debug(
                "Streaming requested without an on_token callback; "
                "falling back to a non-streaming responses call."
            )
            user_enable_streaming = False
            kwargs.pop("stream", None)
        elif user_enable_streaming:
            kwargs["stream"] = True

        (
            instructions,
            input_items,
            resp_tools,
            call_kwargs,
            telemetry_ctx,
        ) = await self._aprepare_responses_params(
            messages,
            tools,
            include,
            store,
            add_security_risk_prediction,
            kwargs,
            call_context=call_context,
            add_summary=add_summary,
        )

        @self._make_retry_decorator()
        @capture_attempt(self.usage_id)
        @self._async_hard_timeout_decorator()
        async def _one_attempt(
            **retry_kwargs: Any,
        ) -> tuple[ResponsesAPIResponse, str, ProviderUsage | None]:
            attempt_id = _new_attempt_id()
            session.telemetry.on_request(telemetry_ctx=telemetry_ctx)
            final_kwargs = {**call_kwargs, **retry_kwargs}
            auth_values = await self._aget_litellm_auth_values()
            litellm_kwargs = self._build_responses_call_kwargs(
                input_items,
                instructions,
                resp_tools,
                final_kwargs,
                auth_values=auth_values,
            )
            transport = ResponsesTransport(collect_tokens=True)
            ret = await litellm_aresponses(
                **transport.with_observed_client(
                    record_request(litellm_kwargs, "responses"), use_async=True
                )
            )

            if isinstance(ret, ResponsesAPIResponse):
                record_response(ret)
                wire_usage = transport.bind(ret)
                provider_usage = wire_usage.reported() if wire_usage else None
                if user_enable_streaming:
                    logger.warning(
                        "Responses streaming was requested, but the "
                        "provider returned a non-streaming response; "
                        "no on_token deltas will be emitted."
                    )
                session.telemetry.on_response(
                    ret,
                    provider_info=self._provider_info,
                    attempt_id=attempt_id,
                    provider_usage=provider_usage,
                    wire_cost_header=transport.buffered_header if wire_usage else None,
                    wire_usage=wire_usage,
                )
                return ret, attempt_id, provider_usage

            # When stream=True, LiteLLM returns a streaming
            # iterator rather than a single ResponsesAPIResponse.
            # Third-party wrappers may replace LiteLLM's concrete
            # iterator with another sync or async iterable, so drain
            # by protocol.
            if final_kwargs.get("stream", False):
                stream_cb = on_token if user_enable_streaming else None
                # Collect output items from streaming events.
                # Some endpoints (e.g., Codex subscription) send
                # output items as separate events but the final
                # response.completed event has output=[].  We
                # accumulate them here and patch the completed
                # response if needed.
                collected_output_items: list[object] = []
                completed_response = get_completed_response(ret)
                transport.observe_stream(ret)
                record_stream(ret)
                if isinstance(ret, AsyncIterable):
                    try:
                        async for event in async_response_events(
                            self._aiter_with_idle_timeout(ret)
                        ):
                            record_fragment(event)
                            if isinstance(event, ResponseCompletedEvent):
                                completed_response = event
                            output_item, delta_chunk = self._process_stream_event(
                                event, emit_deltas=stream_cb is not None
                            )
                            if output_item is not None:
                                collected_output_items.append(output_item)
                            if stream_cb is not None and delta_chunk is not None:
                                await _invoke_token_callback(stream_cb, delta_chunk)
                    finally:
                        await aclose_responses_stream(ret)
                else:
                    if not isinstance(ret, Iterable):
                        raise TypeError(f"Expected a response stream, got {type(ret)}")
                    loop = asyncio.get_running_loop()
                    try:
                        events = await loop.run_in_executor(
                            None, list, response_events(ret)
                        )
                    finally:
                        close_responses_stream(ret)
                    for event in events:
                        record_fragment(event)
                        if isinstance(event, ResponseCompletedEvent):
                            completed_response = event
                        output_item, delta_chunk = self._process_stream_event(
                            event, emit_deltas=stream_cb is not None
                        )
                        if output_item is not None:
                            collected_output_items.append(output_item)
                        if stream_cb is not None and delta_chunk is not None:
                            await _invoke_token_callback(stream_cb, delta_chunk)

                completed_response = get_completed_response(ret, completed_response)
                response, provider_usage = self._finalize_stream_response(
                    completed_response,
                    collected_output_items,
                    session,
                    stream=ret,
                    transport=transport,
                    attempt_id=attempt_id,
                )
                record_response(response)
                return response, attempt_id, provider_usage

            raise AssertionError(f"Expected ResponsesAPIResponse, got {type(ret)}")

        try:
            result, attempt_id, provider_usage = await _one_attempt()
            return self._build_responses_result(
                result, session, attempt_id=attempt_id, provider_usage=provider_usage
            )
        except Exception as e:
            # If the prompt cache content is too small for the provider's
            # minimum token threshold (e.g., Vertex AI requires ≥4096 tokens),
            # retry without prompt caching markers.
            if is_prompt_cache_too_small(e) and self.is_caching_prompt_active():
                logger.warning(
                    "Prompt cache content too small for provider minimum, "
                    "retrying without prompt caching"
                )
                no_cache_llm = self.model_copy(update={"caching_prompt": False})
                return await no_cache_llm.aresponses(
                    messages,
                    tools,
                    include,
                    store,
                    add_security_risk_prediction=add_security_risk_prediction,
                    add_summary=add_summary,
                    on_token=on_token,
                    call_context=call_context,
                    **_caller_kwargs,
                )
            # If the credential was rejected (401) and a refresh hook can supply
            # a fresh key, re-resolve it (off the event loop) and retry once.
            loop = asyncio.get_running_loop()
            refreshed_key = await loop.run_in_executor(
                None, self._resolve_refreshed_api_key, e
            )
            if refreshed_key is not None:
                logger.warning(
                    "Authentication error; refreshing API key and retrying once."
                )
                return await self._auth_refreshed_llm(refreshed_key).aresponses(
                    messages,
                    tools,
                    include,
                    store,
                    add_security_risk_prediction=add_security_risk_prediction,
                    add_summary=add_summary,
                    on_token=on_token,
                    call_context=call_context,
                    **_caller_kwargs,
                )
            _fb_token = cast("TokenCallbackType | None", on_token)
            return await self._ahandle_error(
                e,
                lambda fb: fb.responses(
                    messages,
                    tools,
                    include,
                    store,
                    add_security_risk_prediction=add_security_risk_prediction,
                    add_summary=add_summary,
                    on_token=_fb_token,
                    call_context=call_context,
                    **_caller_kwargs,
                ),
                session,
                call_context,
            )

    # =========================================================================
    # Transport + helpers
    # =========================================================================

    def _litellm_call_kwargs(self) -> LiteLLMCallKwargs:
        return litellm_call_kwargs(self.model, self.base_url)

    def _infer_litellm_provider(self) -> str | None:
        provider_info = self._provider_info
        if provider_info is None:
            return None
        return provider_info.name

    def _infer_model_info_provider(self) -> str | None:
        if self._model_info is not None:
            provider = self._model_info.get("litellm_provider")
            if isinstance(provider, str) and provider:
                return provider

        return self._infer_litellm_provider()

    def _get_api_key_value(self) -> str | None:
        if self.api_key is None:
            return None
        assert isinstance(self.api_key, SecretStr)
        return self.api_key.get_secret_value()

    def _subscription_headers_from_credentials(
        self, auth: Any, credentials: Any
    ) -> dict[str, str]:
        account_id = auth.extract_chatgpt_account_id(credentials)
        if not account_id:
            return {}
        return {"chatgpt-account-id": account_id}

    def _subscription_api_key_from_credentials(self, credentials: Any) -> str:
        return credentials.access_token

    def _normalize_litellm_api_key_value(self, api_key_value: str | None) -> str | None:
        provider_info = self._provider_info
        if provider_info is None:
            return api_key_value
        return provider_info.api_key_for_litellm(api_key_value)

    def _get_litellm_auth_values(self) -> tuple[str | None, dict[str, str]]:
        api_key_value: str | None = None
        extra_headers: dict[str, str] = {}
        if self.is_subscription:
            from openhands.sdk.llm.auth.openai import OpenAISubscriptionAuth

            auth = OpenAISubscriptionAuth(
                credential_store=self._subscription_credential_store
            )
            credentials = self._subscription_credentials
            if credentials is None or credentials.is_expired():
                credentials = auth.refresh_if_needed_sync()
            if credentials is None:
                credentials = self._subscription_credentials
            if credentials is None:
                raise ValueError("OpenAI subscription login is required")
            api_key_value = self._subscription_api_key_from_credentials(credentials)
            extra_headers = self._subscription_headers_from_credentials(
                auth, credentials
            )
        elif self.api_key:
            api_key_value = self._get_api_key_value()

        return self._normalize_litellm_api_key_value(api_key_value), extra_headers

    def _get_litellm_api_key_value(self) -> str | None:
        api_key_value, _ = self._get_litellm_auth_values()
        return api_key_value

    async def _aget_litellm_auth_values(self) -> tuple[str | None, dict[str, str]]:
        if not self.is_subscription:
            return self._get_litellm_auth_values()

        from openhands.sdk.llm.auth.openai import OpenAISubscriptionAuth

        auth = OpenAISubscriptionAuth(
            credential_store=self._subscription_credential_store
        )
        credentials = await auth.refresh_if_needed()
        if credentials is None:
            credentials = self._subscription_credentials
        if credentials is None:
            raise ValueError("OpenAI subscription login is required")
        api_key_value = self._normalize_litellm_api_key_value(
            self._subscription_api_key_from_credentials(credentials)
        )
        return api_key_value, self._subscription_headers_from_credentials(
            auth, credentials
        )

    async def _aget_litellm_api_key_value(self) -> str | None:
        api_key_value, _ = await self._aget_litellm_auth_values()
        return api_key_value

    def _prepare_transport_kwargs(
        self,
        *,
        messages: list[dict[str, Any]],
        enable_streaming: bool,
        auth_values: tuple[str | None, dict[str, str]] | None = None,
        **kwargs,
    ) -> dict[str, Any]:
        """Build the keyword arguments for a litellm (a)completion call."""
        provider_info = self._provider_info
        assert provider_info is not None
        assert_vertex_sdk_available(provider_info.name)

        # When streaming, request usage in the final chunk so that detailed
        # token breakdowns (prompt_tokens_details with cached_tokens, etc.) are
        # not silently discarded by litellm's streaming handler.
        if enable_streaming:
            kwargs.setdefault("stream_options", {"include_usage": True})
        api_key_value, subscription_headers = (
            auth_values if auth_values is not None else self._get_litellm_auth_values()
        )
        if subscription_headers:
            kwargs["extra_headers"] = {
                **(kwargs.get("extra_headers") or {}),
                **subscription_headers,
            }
        return {
            **provider_info.as_litellm_call_kwargs(api_key=api_key_value),
            "api_base": provider_info.api_base,
            "api_version": self.api_version,
            "timeout": self.timeout,
            "drop_params": self.drop_params,
            "seed": self.seed,
            "messages": messages,
            # The SDK owns retries so budget denials reach its classifier immediately.
            "max_retries": 0,
            **self._aws_kwargs(),
            **kwargs,
        }

    @staticmethod
    def _combine_chat_stream(
        chunks: list[ModelResponseStream], messages: list[dict[str, Any]]
    ) -> ModelResponse:
        response = litellm.stream_chunk_builder(chunks, messages=messages)
        assert isinstance(response, ModelResponse), (
            f"Expected ModelResponse, got {type(response)}"
        )
        details = merge_reasoning_details(chunks)
        if details and response.choices:
            first = response.choices[0]
            if isinstance(first, Choices):
                first.message = first.message.model_copy(
                    update={"reasoning_details": details}
                )
        # LiteLLM's builder drops extra fields from its streamed chunks.
        for chunk in reversed(chunks):
            end_turn = (chunk.model_extra or {}).get("end_turn")
            if isinstance(end_turn, bool):
                return response.model_copy(update={"end_turn": end_turn})
        return response

    def _transport_call(
        self,
        *,
        messages: list[dict[str, Any]],
        enable_streaming: bool = False,
        observer: ChatTransport | None = None,
        on_token: TokenCallbackType | None = None,
        **kwargs,
    ) -> ModelResponse:
        provider = self._provider_info
        with image_delivery_client(
            provider.name if provider else None,
            messages,
            self.timeout,
            asynchronous=False,
        ) as guarded:
            params = record_request(
                self._prepare_transport_kwargs(
                    messages=messages,
                    enable_streaming=enable_streaming,
                    **{**kwargs, **guarded},
                ),
                "chat",
            )
            ret = litellm_completion(
                **(observer.observe_request(params) if observer else params)
            )
            if enable_streaming and on_token is not None:
                if observer is not None:
                    observer.observe_stream(ret)
                record_stream(ret)
                chunks: list[ModelResponseStream] = []
                stream = cast(Iterable[ModelResponseStream], ret)
                for chunk in stream:
                    record_fragment(chunk)
                    on_token(chunk)
                    chunks.append(chunk)
                ret = self._combine_chat_stream(chunks, messages)

            assert isinstance(ret, ModelResponse), (
                f"Expected ModelResponse, got {type(ret)}"
            )
            record_response(ret)
            return ret

    async def _atransport_call(
        self,
        *,
        messages: list[dict[str, Any]],
        enable_streaming: bool = False,
        observer: ChatTransport | None = None,
        on_token: AnyTokenCallbackType | None = None,
        **kwargs,
    ) -> ModelResponse:
        """Async variant of :meth:`_transport_call`."""
        auth_values = await self._aget_litellm_auth_values()
        provider = self._provider_info
        with image_delivery_client(
            provider.name if provider else None,
            messages,
            self.timeout,
            asynchronous=True,
        ) as guarded:
            try:
                params = record_request(
                    self._prepare_transport_kwargs(
                        messages=messages,
                        enable_streaming=enable_streaming,
                        auth_values=auth_values,
                        **{**kwargs, **guarded},
                    ),
                    "chat",
                )
                ret = await litellm_acompletion(
                    **(observer.observe_request(params) if observer else params)
                )
                if enable_streaming and on_token is not None:
                    if observer is not None:
                        observer.observe_stream(ret)
                    record_stream(ret)
                    chunks: list[ModelResponseStream] = []
                    # Some litellm wrappers (lmnr 0.7.47's instrumentor) hand
                    # back a plain sync generator from ``litellm_acompletion``
                    if isinstance(ret, AsyncIterable):
                        stream = cast(AsyncIterable[ModelResponseStream], ret)
                        async for chunk in self._aiter_with_idle_timeout(stream):
                            record_fragment(chunk)
                            await _invoke_token_callback(on_token, chunk)
                            chunks.append(chunk)
                    else:
                        loop = asyncio.get_running_loop()
                        synced_chunks: list[
                            ModelResponseStream
                        ] = await loop.run_in_executor(
                            None, list, cast(Iterable[ModelResponseStream], ret)
                        )
                        for chunk in synced_chunks:
                            record_fragment(chunk)
                            await _invoke_token_callback(on_token, chunk)
                            chunks.append(chunk)
                    ret = self._combine_chat_stream(chunks, messages)

                assert isinstance(ret, ModelResponse), (
                    f"Expected ModelResponse, got {type(ret)}"
                )
                record_response(ret)
                return ret

            finally:
                if guarded:
                    await guarded["client"].close()

    # =========================================================================
    # Capabilities, formatting, and info
    # =========================================================================
    def _validate_image_request(self, messages: list[Message]) -> None:
        # Token counting shares the formatters and must still work before an
        # agent delegates images to a vision tool. Reject only actual requests.
        # Only the latest user message is rejected: the agent can delegate
        # those images (or explain the capability gap). Images in tool
        # observations or older messages cannot be delegated after the fact,
        # so rejecting them would hard-fail previously working flows; the
        # formatter drops those pixels for text-only models instead.
        latest_user = next(
            (message for message in reversed(messages) if message.role == "user"),
            None,
        )
        if (
            latest_user is not None
            and latest_user.contains_image
            and not self.vision_is_active()
        ):
            raise LLMBadRequestError(
                f"Image-bearing request cannot be sent to {self.model!r}: vision "
                "is disabled or unsupported. Configure a vision-capable model, "
                "an explicit capability override, or delegate the images first."
            )

    def _model_name_for_capabilities(self) -> str:
        """Return canonical name for capability lookups (e.g., vision support)."""
        return self.model_canonical_name or self.model

    def _model_features(self) -> ModelFeatures:
        """Resolve capabilities consistently for every request path."""
        return get_features(
            self._model_name_for_capabilities(),
            model_info=self._model_info,
            overrides=self.capability_overrides,
        )

    def supports_reasoning_effort(self) -> bool:
        return self._model_features().supports_reasoning_effort

    def available_reasoning_efforts(self) -> tuple[str, ...]:
        if not self.supports_reasoning_effort():
            return ()
        current = self.reasoning_effort
        if current and current not in REASONING_EFFORT_LEVELS:
            return (*REASONING_EFFORT_LEVELS, current)
        return REASONING_EFFORT_LEVELS

    def _provider_has_joint_token_budget(self) -> bool:
        """Whether the provider enforces input + max_tokens <= context_window.

        Some providers (notably AWS Bedrock for Anthropic models) share a single
        token window between input and requested output. Direct providers
        (Anthropic, OpenAI, etc.) have independent input/output windows.
        """
        provider = self._infer_model_info_provider() or ""
        return any(provider.startswith(p) for p in _JOINT_BUDGET_PROVIDER_PREFIXES)

    def _clamp_max_tokens_for_joint_budget(
        self,
        call_kwargs: dict[str, Any],
        formatted_messages: list[dict[str, Any]],
        cc_tools: list[ChatCompletionToolParam],
    ) -> dict[str, Any]:
        """Clamp per-request output budget for joint-window providers.

        For providers like Bedrock-Anthropic, ``input_tokens + max_tokens`` must
        not exceed the context window. Our injected default for ``max_tokens`` is
        the model's full ``max_output_tokens`` (e.g. 64k for Sonnet 4.5), which
        for any input larger than roughly ``context_window - max_output_tokens``
        will fail with "Input is too long for requested model" -- even when the
        actual response would be small. Clamp to the headroom that actually
        remains, with a safety margin and a floor so we never send ``0``.

        For non-joint providers the parameters are independent budgets and we
        leave the kwargs untouched.
        """
        if not self._provider_has_joint_token_budget():
            return call_kwargs

        context_window = self.effective_max_input_tokens
        if not context_window:
            return call_kwargs

        # Both keys may appear depending on routing (Azure / extended thinking
        # use ``max_tokens``; everything else uses ``max_completion_tokens``).
        budget_key = next(
            (k for k in ("max_tokens", "max_completion_tokens") if k in call_kwargs),
            None,
        )
        if budget_key is None:
            return call_kwargs
        current_budget = call_kwargs.get(budget_key)
        if not isinstance(current_budget, int) or current_budget <= 0:
            return call_kwargs

        try:
            input_tokens = int(
                token_counter(
                    model=self.model,
                    messages=formatted_messages,
                    tools=cc_tools or None,
                    custom_tokenizer=self._tokenizer,
                )
            )
        except Exception:
            logger.debug(
                "Joint-budget clamp: token_counter failed for %s; "
                "leaving max_tokens unchanged",
                self.model,
                exc_info=True,
            )
            return call_kwargs

        headroom = context_window - input_tokens - JOINT_BUDGET_SAFETY_MARGIN_TOKENS
        clamped = max(min(current_budget, headroom), JOINT_BUDGET_MIN_OUTPUT_TOKENS)

        if clamped >= current_budget:
            return call_kwargs

        if headroom < JOINT_BUDGET_MIN_OUTPUT_TOKENS:
            logger.warning(
                "Input tokens (%s) leave only %s tokens of headroom in the %s "
                "context window for %s; sending the floor of %s. The provider "
                "may still reject this request -- consider condensing history.",
                input_tokens,
                max(headroom, 0),
                context_window,
                self.model,
                JOINT_BUDGET_MIN_OUTPUT_TOKENS,
            )
        else:
            logger.debug(
                "Clamping %s from %s to %s for %s "
                "(input_tokens=%s, context_window=%s, joint-budget provider)",
                budget_key,
                current_budget,
                clamped,
                self.model,
                input_tokens,
                context_window,
            )
        return {**call_kwargs, budget_key: clamped}

    def _init_model_info_and_caps(self) -> None:
        self._model_info = get_litellm_model_info(
            secret_api_key=self.api_key,
            base_url=self.base_url,
            model=self._model_name_for_capabilities(),
        )

        self._effective_max_input_tokens = self.max_input_tokens
        if (
            self._effective_max_input_tokens is None
            and self._model_info is not None
            and isinstance(self._model_info.get("max_input_tokens"), int)
        ):
            self._effective_max_input_tokens = self._model_info.get("max_input_tokens")

        # Validate context window size
        self._validate_context_window_size()

        # Advertised maximums constrain a request; they are not a requested
        # generation budget. In particular, requesting the largest proxy limit
        # can exclude otherwise valid lower-limit upstream routes (#5181).
        self._effective_max_output_tokens = self.max_output_tokens
        if self._effective_max_output_tokens is None:
            advertised_limit = (self._model_info or {}).get("max_output_tokens")
            self._effective_max_output_tokens = min(
                DEFAULT_MAX_OUTPUT_TOKENS_CAP,
                advertised_limit
                if isinstance(advertised_limit, int) and advertised_limit > 0
                else DEFAULT_MAX_OUTPUT_TOKENS_CAP,
            )

    def _validate_context_window_size(self) -> None:
        """Validate that the context window is large enough for OpenHands."""
        # Allow override via environment variable
        if os.environ.get(ENV_ALLOW_SHORT_CONTEXT_WINDOWS, "").lower() in (
            "true",
            "1",
            "yes",
        ):
            return

        # Unknown context window - cannot validate
        if self.effective_max_input_tokens is None:
            return

        # Check minimum requirement
        if self.effective_max_input_tokens < MIN_CONTEXT_WINDOW_TOKENS:
            raise LLMContextWindowTooSmallError(
                self.effective_max_input_tokens, MIN_CONTEXT_WINDOW_TOKENS
            )

    def vision_is_active(self) -> bool:
        return not self.disable_vision and self._model_features().supports_vision

    def is_caching_prompt_active(self) -> bool:
        """Check if prompt caching is supported and enabled for current model.

        Returns:
            boolean: True if prompt caching is supported and enabled for the given
                model.
        """
        if not self.caching_prompt:
            return False
        return self.caching_prompt and self._model_features().supports_prompt_cache

    def uses_responses_api(self) -> bool:
        """Whether this model uses the OpenAI Responses API path."""

        if self.api_mode != "auto":
            return self.api_mode == "responses"
        return self._model_features().supports_responses_api

    @property
    def model_info(self) -> dict | None:
        """Returns the model info dictionary."""
        return self._model_info

    @property
    def effective_max_input_tokens(self) -> int | None:
        """Resolved context window used at runtime.

        ``max_input_tokens`` remains the user-configured value and always wins.
        When it is unset, a previously resolved provider-aware runtime limit is
        used (this property performs no network I/O), falling back to the value
        discovered from model metadata.
        """
        if self.max_input_tokens:
            return self.max_input_tokens
        cached = cached_metadata(
            self._runtime_metadata, self._runtime_metadata_fetched_at
        )
        if cached is not None and cached.max_input_tokens is not None:
            return cached.max_input_tokens
        return self._effective_max_input_tokens

    @property
    def effective_max_output_tokens(self) -> int | None:
        """Resolved output token limit used at runtime.

        ``max_output_tokens`` remains the user-configured value and always
        wins. This property performs no network I/O and falls back to the value
        discovered from model metadata. Runtime (provider) resolution only
        refines the input/context limit, never the output limit, so no call
        here is needed for output tokens (see issue #4421).
        """
        return self.max_output_tokens or self._effective_max_output_tokens

    # =========================================================================
    # Runtime (provider-aware) metadata
    # =========================================================================
    def resolve_runtime_metadata(
        self, *, force: bool = False
    ) -> ModelRuntimeMetadata | None:
        """Resolve provider-aware runtime limits synchronously (lazy + cached).

        Discovery never runs during construction. Unsupported providers and
        unresolvable routes return ``None`` so callers fall back to static
        model metadata. Successful results are cached for
        ``RUNTIME_METADATA_TTL_SECONDS``; failures are negative-cached briefly.

        Prefer :meth:`aresolve_runtime_metadata` on the agent-server event loop,
        which performs no blocking network I/O in-process. A concurrent
        resolution already in flight cannot be overwritten by a stale
        (earlier-started) probe: each probe carries a generation, and only the
        latest generation may publish its result.
        """
        # The LLM may be shared across threads via the sync path, so the cache
        # read/check and the store must be atomic. The network probe itself runs
        # outside the lock so a slow endpoint cannot block other threads from
        # reading the cache.
        with self._runtime_metadata_lock:
            if not force:
                cached = cached_metadata(
                    self._runtime_metadata, self._runtime_metadata_fetched_at
                )
                if cached is not None:
                    return cached
                if in_negative_cache(self._runtime_metadata_negative_until):
                    return None
            generation = self._runtime_metadata_generation + 1
            self._runtime_metadata_generation = generation

        metadata = resolve_provider_metadata_sync(self)
        self._store_runtime_metadata(metadata, generation)
        return metadata

    async def aresolve_runtime_metadata(
        self, *, force: bool = False
    ) -> ModelRuntimeMetadata | None:
        """Async variant of :meth:`resolve_runtime_metadata`.

        Concurrent calls for the same route are deduplicated so only one
        upstream request is issued. If the caller is configuring the condenser
        or context management, resolve before computing a token threshold.

        Because the agent-server may drive a shared ``LLM`` from multiple event
        loops, a result is only published if no *newer* resolution (started via
        the sync path on another thread, or a forced re-resolution) has landed
        meanwhile.
        """
        if not force:
            cached = cached_metadata(
                self._runtime_metadata, self._runtime_metadata_fetched_at
            )
            if cached is not None:
                return cached
            if in_negative_cache(self._runtime_metadata_negative_until):
                return None

        with self._runtime_metadata_lock:
            generation = self._runtime_metadata_generation + 1
            self._runtime_metadata_generation = generation

        metadata = await aresolve_provider_metadata(self)
        self._store_runtime_metadata(metadata, generation)
        return metadata

    def _store_runtime_metadata(
        self, metadata: ModelRuntimeMetadata | None, generation: int
    ) -> None:
        fetched_at, negative_until, resolved = store_result(metadata)
        # Locked so a concurrent synchronous resolver (its probe runs outside the
        # lock) cannot observe a torn / interleaved cache state. Generation
        # guards against a stale (earlier-started) probe overwriting the result
        # of a newer resolution: only the latest generation may publish.
        with self._runtime_metadata_lock:
            if generation != self._runtime_metadata_generation:
                # Superseded by a newer resolution; drop this result.
                return
            self._runtime_metadata_fetched_at = fetched_at
            self._runtime_metadata_negative_until = negative_until
            if resolved is not None:
                self._runtime_metadata = resolved
            self._runtime_metadata_key = runtime_metadata_cache_key(self)

    def _reset_runtime_metadata_for_key(self) -> None:
        """Drop the runtime-metadata cache when the route (cache key) changes."""
        with self._runtime_metadata_lock:
            self._runtime_metadata = None
            self._runtime_metadata_fetched_at = None
            self._runtime_metadata_negative_until = None
            self._runtime_metadata_key = None
            self._runtime_metadata_generation += 1

    @property
    def resolved_runtime_metadata(self) -> ModelRuntimeMetadata | None:
        """Currently cached runtime metadata, without triggering discovery."""
        return cached_metadata(
            self._runtime_metadata, self._runtime_metadata_fetched_at
        )

    # =========================================================================
    # Utilities preserved from previous class
    # =========================================================================
    def _apply_prompt_caching(self, messages: list[Message]) -> None:
        """Applies caching breakpoints to the messages.

        For Anthropic's prefix caching, we mark specific content blocks:
        1. System message: Mark the first block (static prompt) for caching.
           If there are two blocks (static + dynamic), only the first is marked
           to enable cross-conversation cache sharing.
        2. Last user/tool message: Mark for caching to extend the cache prefix.
        """
        if len(messages) > 0 and messages[0].role == "system":
            sys_content = messages[0].content
            if len(sys_content) >= 2:
                # Two-block structure: static (index 0) + dynamic (index 1)
                # Mark only the static block; ensure dynamic is unmarked
                sys_content[0].cache_prompt = True
                sys_content[1].cache_prompt = False
            elif len(sys_content) == 1:
                # Single block: mark it for caching
                sys_content[0].cache_prompt = True

        # Second breakpoint: mark the last user/tool message so the cached prefix
        # extends every turn. Anthropic-only; Gemini is excluded from
        # PROMPT_CACHE_MODELS because its cache can't extend this way.
        for message in reversed(messages):
            if message.role in ("user", "tool"):
                message.content[
                    -1
                ].cache_prompt = True  # Last item inside the message content
                break

    def _inline_required(self) -> bool:
        """Resolve whether http(s) image URLs must be downloaded and inlined."""
        if self.inline_image_urls is not None:
            return self.inline_image_urls
        return self._model_features().requires_inline_image_data

    def _begin_chat_messages(
        self, messages: list[Message]
    ) -> tuple[list[Message], bool]:
        """Deepcopy ``messages`` and apply prompt-caching flags.

        Shared by the sync and async chat-formatting paths. Returns the
        detached message list and the resolved ``vision_enabled`` flag so
        callers can plug in their own (sync or async) inline-image pass
        without duplicating the boilerplate.
        """
        messages = copy.deepcopy(messages)
        if self.is_caching_prompt_active():
            self._apply_prompt_caching(messages)
        messages = self._apply_proxy_system_identity(messages)
        return messages, self.vision_is_active()

    def _uses_openhands_proxy(self) -> bool:
        """Whether this LLM's requests go to the OpenHands LLM proxy."""
        call_kwargs = self._litellm_call_kwargs()
        return is_openhands_proxy_base_url(call_kwargs["api_base"])

    def _apply_proxy_system_identity(self, messages: list[Message]) -> list[Message]:
        """Lead proxy calls with the default identity.

        The OpenHands LLM proxy rejects requests whose leading system text
        does not start with :data:`OPENHANDS_SYSTEM_IDENTITY` (HTTP 403
        ``Request rejected by proxy policy``). Agent conversations always
        lead with that identity via the SOUL prompt section, but bare
        ``LLM.completion()`` / ``generate()`` calls (registry demos, hooks,
        sub-LLM metering) send no system message — or a task-specific one
        such as a hook policy — and are rejected. When the call does not
        already lead with the identity, prepend it as its own system
        message; caller messages are kept verbatim and in order.
        """
        if not self._uses_openhands_proxy():
            return messages
        if messages and messages[0].role == "system":
            lead = "".join(
                part.text
                for part in messages[0].content
                if isinstance(part, TextContent)
            )
            if lead.startswith(OPENHANDS_SYSTEM_IDENTITY):
                return messages
        identity = Message(
            role="system",
            content=[TextContent(text=OPENHANDS_SYSTEM_IDENTITY)],
        )
        return [identity, *messages]

    def _proxy_instructions(self, instructions: str | None) -> str | None:
        """Responses-API counterpart of :meth:`_apply_proxy_system_identity`."""
        if not self._uses_openhands_proxy():
            return instructions
        if instructions is None:
            return OPENHANDS_SYSTEM_IDENTITY
        if instructions.startswith(OPENHANDS_SYSTEM_IDENTITY):
            return instructions
        return f"{OPENHANDS_SYSTEM_IDENTITY}\n\n{instructions}"

    def _prepare_chat_messages(self, messages: list[Message]) -> list[Message]:
        """Apply the cache+inline+resize passes, returning detached messages."""
        messages, vision_enabled = self._begin_chat_messages(messages)
        # Inline first (URL → data:), then resize (data: → smaller data:).
        # The resize pass only operates on ``data:image/*`` URLs, so chaining
        # gives us "free" large-image protection for inlined images.
        messages = maybe_inline_image_urls(
            messages,
            inline_required=self._inline_required(),
            vision_enabled=vision_enabled,
        )
        messages = maybe_resize_messages_for_provider(
            messages,
            provider=self._infer_model_info_provider(),
            vision_enabled=vision_enabled,
        )
        return messages

    def _to_chat_dicts(self, messages: list[Message]) -> list[dict]:
        model_features = self._model_features()
        cache_enabled = self.is_caching_prompt_active()
        vision_enabled = self.vision_is_active()
        function_calling_enabled = self.native_tool_calling
        force_string_serializer = (
            self.force_string_serializer
            if self.force_string_serializer is not None
            else model_features.force_string_serializer
        )
        send_reasoning_content = model_features.send_reasoning_content
        route = self._chat_replay_route()
        result = []
        for message in messages:
            replay = message.chat_replay
            same_route = replay is None or replay.route == route
            wire = message.to_chat_dict(
                cache_enabled=cache_enabled,
                vision_enabled=vision_enabled,
                function_calling_enabled=function_calling_enabled,
                force_string_serializer=force_string_serializer,
                send_reasoning_content=send_reasoning_content and same_route,
            )
            if not same_route:
                wire.pop("thinking_blocks", None)
            if (
                message.role == "assistant"
                and replay
                and same_route
                and replay.reasoning_details
                and self._is_openrouter_chat()
                and self.capability_overrides.get("send_reasoning_content") is not False
            ):
                wire.pop("reasoning_content", None)
                wire["reasoning_details"] = replay.reasoning_details
            result.append(wire)
        return result

    def format_messages_for_llm(self, messages: list[Message]) -> list[dict]:
        """Formats Message objects for LLM consumption."""
        return self._to_chat_dicts(self._prepare_chat_messages(messages))

    async def aformat_messages_for_llm(self, messages: list[Message]) -> list[dict]:
        """Async variant that runs the blocking inline/resize pass off-loop.

        Keep in sync with ``_prepare_chat_messages``: any new message
        preparation pass added there must also be added here (and in
        ``aformat_messages_for_responses``), because ``await`` cannot be
        used inside the synchronous helper.
        """
        messages, vision_enabled = self._begin_chat_messages(messages)
        messages = await amaybe_inline_image_urls(
            messages,
            inline_required=self._inline_required(),
            vision_enabled=vision_enabled,
        )
        messages = maybe_resize_messages_for_provider(
            messages,
            provider=self._infer_model_info_provider(),
            vision_enabled=vision_enabled,
        )
        return self._to_chat_dicts(messages)

    def _prepare_responses_messages(self, messages: list[Message]) -> list[Message]:
        """Detach messages and optionally strip reasoning items."""
        msgs = copy.deepcopy(messages)

        # Subscription mode (store=false): strip reasoning items from prior
        # assistant turns. The Codex endpoint doesn't persist items, so
        # referencing their IDs in follow-up requests causes a 404.
        if self.is_subscription:
            for m in msgs:
                if m.role == "assistant" and m.responses_reasoning_item is not None:
                    m.responses_reasoning_item = None
        return msgs

    def _build_responses_payload(
        self, msgs: list[Message]
    ) -> tuple[str | None, list[dict[str, Any]]]:
        vision_active = self.vision_is_active()
        instructions: str | None = None
        input_items: list[dict[str, Any]] = []
        system_chunks: list[str] = []

        for m in msgs:
            val = m.to_responses_value(vision_enabled=vision_active)
            if isinstance(val, str):
                s = val.strip()
                if s:
                    if self.is_subscription:
                        system_chunks.append(s)
                    else:
                        instructions = (
                            s
                            if instructions is None
                            else f"{instructions}\n\n---\n\n{s}"
                        )
            elif val:
                input_items.extend(val)

        if self.is_subscription:
            return transform_for_subscription(system_chunks, input_items)
        return self._proxy_instructions(instructions), input_items

    def format_messages_for_responses(
        self, messages: list[Message]
    ) -> tuple[str | None, list[dict[str, Any]]]:
        """Prepare (instructions, input[]) for the OpenAI Responses API.

        - Skips prompt caching flags and string serializer concerns
        - Uses Message.to_responses_value to get either instructions (system)
          or input items (others)
        - Concatenates system instructions into a single instructions string
        - For subscription mode, system prompts are prepended to user content
        - Inlines http(s) image URLs as base64 when the active model requires it
        """
        msgs = self._prepare_responses_messages(messages)
        msgs = maybe_inline_image_urls(
            msgs,
            inline_required=self._inline_required(),
            vision_enabled=self.vision_is_active(),
        )
        return self._build_responses_payload(msgs)

    async def aformat_messages_for_responses(
        self, messages: list[Message]
    ) -> tuple[str | None, list[dict[str, Any]]]:
        """Async variant that runs the blocking inline pass off-loop.

        Keep in sync with ``format_messages_for_responses``: any new
        message preparation pass added there must also be added here.
        """
        msgs = self._prepare_responses_messages(messages)
        msgs = await amaybe_inline_image_urls(
            msgs,
            inline_required=self._inline_required(),
            vision_enabled=self.vision_is_active(),
        )
        return self._build_responses_payload(msgs)

    def get_token_count(
        self,
        messages: list[Message],
        tools: Sequence[ToolDefinition] | None = None,
        add_security_risk_prediction: bool = False,
        add_summary: bool = True,
    ) -> int:
        logger.debug(
            "Message objects now include serialized tool calls in token counting"
        )
        formatted_messages = self.format_messages_for_llm(messages)
        cc_tools = [
            tool.to_openai_tool(
                add_security_risk_prediction=add_security_risk_prediction,
                add_summary=add_summary,
            )
            for tool in tools or []
        ]
        use_mock_tools = self.should_mock_tool_calls(cc_tools)
        if use_mock_tools:
            tool_call_state: dict[str, Any] = {}
            formatted_messages, _ = self.pre_request_prompt_mock(
                formatted_messages,
                cc_tools,
                tool_call_state,
                include_security_params=add_security_risk_prediction,
                include_summary_param=add_summary,
            )
            cc_tools = []

        template_count = self._get_chat_template_token_count(
            formatted_messages, cc_tools
        )
        if template_count is not None:
            return template_count

        try:
            return int(
                token_counter(
                    model=self.model,
                    messages=formatted_messages,
                    tools=cc_tools or None,
                    custom_tokenizer=self._tokenizer,
                )
            )
        except Exception as e:
            logger.error(
                f"Error getting token count for model {self.model}\n{e}"
                + (
                    f"\ncustom_tokenizer: {self.custom_tokenizer}"
                    if self.custom_tokenizer
                    else ""
                ),
                exc_info=True,
            )
            return 0

    def _get_chat_template_token_count(
        self,
        formatted_messages: list[dict],
        tools: list[ChatCompletionToolParam],
    ) -> int | None:
        """Count tokens with a tokenizer chat template when one is available.

        LiteLLM's generic token counter estimates OpenAI-style chat/tool overhead.
        Local OpenAI-compatible servers commonly apply the model tokenizer's chat
        template before tokenization, which can differ substantially once tool
        schemas are rendered into the prompt. If a caller configured a tokenizer
        that supports ``apply_chat_template``, prefer that exact rendered prompt
        shape for condenser token checks and fall back to LiteLLM otherwise.
        """
        tokenizer = chat_template_tokenizer(
            self._chat_template_tokenizer or self._tokenizer
        )
        if tokenizer is None:
            return None

        try:
            template_messages = self._messages_for_chat_template(formatted_messages)
            kwargs: dict[str, Any] = {
                "tokenize": True,
                "add_generation_prompt": True,
            }
            if tools:
                kwargs["tools"] = tools
            tokenized = tokenizer.apply_chat_template(template_messages, **kwargs)
            return count_tokenized_output(tokenized, tokenizer)
        except Exception:
            logger.warning(
                "Chat-template token counting failed for %d messages and %d tools; "
                "falling back to LiteLLM",
                len(formatted_messages),
                len(tools or []),
                exc_info=True,
            )
            return None

    @staticmethod
    def _messages_for_chat_template(messages: list[dict]) -> list[dict]:
        template_messages = copy.deepcopy(messages)
        for message in template_messages:
            content = message.get("content")
            if isinstance(content, list):
                text_parts: list[str] = []
                for block in content:
                    if not isinstance(block, dict) or block.get("type") != "text":
                        text_parts = []
                        break
                    text_parts.append(str(block.get("text", "")))
                if text_parts:
                    message["content"] = "".join(text_parts)

            for tool_call in message.get("tool_calls") or []:
                function = tool_call.get("function")
                if not isinstance(function, dict):
                    continue
                arguments = function.get("arguments")
                if not isinstance(arguments, str):
                    continue
                try:
                    parsed_arguments = json.loads(arguments)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed_arguments, dict):
                    function["arguments"] = parsed_arguments
        return template_messages

    @model_serializer(mode="wrap")
    def _serialize_explicit_null_reasoning_effort(self, handler, info):
        try:
            data = handler(self)
        except PydanticSerializationError as exc:
            # Pydantic can drop the original cause across wrap serializers; restore
            # it so API routes keep translating missing ciphers to 503 responses.
            if "MissingCipherError:" in str(exc):
                from openhands.sdk.utils.pydantic_secrets import MissingCipherError

                raise MissingCipherError(
                    "Cannot encrypt secret: no cipher configured. "
                    "Set OH_SECRET_KEY environment variable."
                ) from exc
            raise
        if (
            isinstance(data, dict)
            and info.exclude_none
            and self.reasoning_effort is None
            and "reasoning_effort" in self.model_fields_set
        ):
            data["reasoning_effort"] = None
        return data

    @classmethod
    def from_persisted(
        cls, data: Any, *, context: Mapping[str, Any] | None = None
    ) -> LLM:
        """Load a persisted LLM profile payload, applying schema migrations."""
        if not isinstance(data, dict):
            return cls.model_validate(data, context=context)

        payload = dict(data)
        version = payload.get("schema_version", 0) or 0
        if type(version) is not int:
            raise ValueError("LLM profile schema_version must be an integer")
        if version > LLM_PROFILE_SCHEMA_VERSION:
            raise ValueError(
                "LLM profile schema_version "
                f"{version} is newer than supported version "
                f"{LLM_PROFILE_SCHEMA_VERSION}"
            )

        payload.pop("schema_version", None)
        payload = canonicalize_openhands_llm_payload(payload)
        llm = cls.model_validate(payload, context=context)
        if llm.auth_type == "subscription":
            from openhands.sdk.llm.auth.openai import (
                create_subscription_llm_from_config,
            )

            return create_subscription_llm_from_config(llm)
        return llm

    def to_persisted(
        self, *, context: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """Serialize this LLM for profile persistence."""
        data = self.model_dump(mode="json", exclude_none=True, context=context)
        if data.get("auth_type") == "subscription":
            data.pop("api_key", None)
            data.pop("base_url", None)
            data.pop("extra_headers", None)
        data["schema_version"] = LLM_PROFILE_SCHEMA_VERSION
        return data

    # =========================================================================
    # Serialization helpers
    # =========================================================================
    @classmethod
    def load_from_json(
        cls, json_path: str, *, context: Mapping[str, Any] | None = None
    ) -> LLM:
        """Load an LLM instance from a JSON file.

        Args:
            json_path: Path to the JSON file containing LLM configuration.
            context: Optional validation context (e.g., ``cipher_context(cipher)``
                for decrypting secrets stored at rest).

        Returns:
            An LLM instance constructed from the JSON configuration.
        """
        with open(json_path) as f:
            data = json.load(f)
        return cls.from_persisted(data, context=context)

    @classmethod
    def load_from_env(cls, prefix: str = "LLM_") -> LLM:
        TRUTHY = {"true", "1", "yes", "on"}

        def _unwrap_type(t: Any) -> Any:
            origin = get_origin(t)
            if origin is None:
                return t
            args = [a for a in get_args(t) if a is not type(None)]
            return args[0] if args else t

        def _cast_value(raw: str, t: Any) -> Any:
            t = _unwrap_type(t)
            if t is SecretStr:
                return SecretStr(raw)
            if t is bool:
                return raw.lower() in TRUTHY
            if t is int:
                try:
                    return int(raw)
                except ValueError:
                    return None
            if t is float:
                try:
                    return float(raw)
                except ValueError:
                    return None
            origin = get_origin(t)
            if (origin in (list, dict, tuple)) or (
                isinstance(t, type) and issubclass(t, BaseModel)
            ):
                try:
                    return json.loads(raw)
                except Exception:
                    pass
            return raw

        data: dict[str, Any] = {}
        fields: dict[str, Any] = {
            name: f.annotation
            for name, f in cls.model_fields.items()
            if not getattr(f, "exclude", False)
        }

        for key, value in os.environ.items():
            if not key.startswith(prefix):
                continue
            field_name = key[len(prefix) :].lower()
            if field_name not in fields:
                continue
            v = _cast_value(value, fields[field_name])
            if v is not None:
                data[field_name] = v
        llm = cls(**data)
        if llm.auth_type == "subscription":
            from openhands.sdk.llm.auth.openai import (
                create_subscription_llm_from_config,
            )

            return create_subscription_llm_from_config(llm)
        return llm

    @classmethod
    def subscription_login(
        cls,
        vendor: SupportedVendor,
        model: str,
        force_login: bool = False,
        open_browser: bool = True,
        auth_method: OpenAIAuthMethod = "browser",
        **llm_kwargs,
    ) -> LLM:
        """Authenticate with a subscription service and return an LLM instance.

        This method provides subscription-based access to LLM models that are
        available through chat subscriptions (e.g., ChatGPT Plus/Pro) rather
        than API credits. It handles credential caching, token refresh, and
        the OAuth login flow.

        Currently supported vendors:
        - "openai": ChatGPT Plus/Pro subscription for Codex models

        Supported OpenAI models:
        - gpt-5.6
        - gpt-5.6-sol
        - gpt-5.6-terra
        - gpt-5.6-luna
        - gpt-5.5
        - gpt-5.4
        - gpt-5.4-mini

        Args:
            vendor: The vendor/provider. Currently only "openai" is supported.
            model: The model to use. Must be supported by the vendor's
                subscription service.
            force_login: If True, always perform a fresh login even if valid
                credentials exist.
            open_browser: Whether to automatically open the browser for the
                OAuth login flow.
            auth_method: Login method to use: "browser" or "device_code".
            **llm_kwargs: Additional arguments to pass to the LLM constructor.

        Returns:
            An LLM instance configured for subscription-based access.

        Raises:
            ValueError: If the vendor or model is not supported.
            RuntimeError: If authentication fails.

        Example:
            ```python
            from openhands.sdk import LLM

            # First time: opens browser for OAuth login
            llm = LLM.subscription_login(vendor="openai", model="gpt-5.6")

            # Subsequent calls: reuses cached credentials
            llm = LLM.subscription_login(vendor="openai", model="gpt-5.6")
            ```
        """
        from openhands.sdk.llm.auth.openai import subscription_login

        return subscription_login(
            vendor=vendor,
            model=model,
            force_login=force_login,
            open_browser=open_browser,
            auth_method=auth_method,
            **llm_kwargs,
        )
