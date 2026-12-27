# LLM core: completion, streaming, reasoning, metrics, retries

A Python program creates `LLM(model=..., api_key=..., base_url=..., usage_id=...)` and either hands it to an `Agent` or calls it directly. `llm.completion(messages=[Message(...)], tools=[...])` goes through LiteLLM's Chat Completions path and `llm.responses(...)` through the OpenAI Responses path; `llm.generate(...)`, which the agent uses, picks one from `api_mode` (`auto` resolves from model features). Either returns an `LLMResponse` whose `.message` is an SDK `Message` (text, tool calls, `reasoning_content`, Anthropic `thinking_blocks`, Responses reasoning items). With `stream=True` chunks reach an `on_token` callback (`Conversation(token_callbacks=[...])` in an agent run). Every call adds cost (kept per currency; the SDK prices in US dollars), token usage (prompt, completion, cache read and write, reasoning) and latency to `llm.metrics`; a conversation aggregates all its LLMs by `usage_id` in `conversation.conversation_stats`. Transient failures (rate limit, connection, timeout, empty response) are retried with exponential backoff, and provider errors are mapped to typed `LLMError` subclasses. Models without native tool calling (or with `native_tool_calling=False`) get tools described in the prompt and their text reply parsed back into tool calls. Per-model capability tables decide reasoning effort, thinking mode, sampling parameters, prompt caching, vision and the string serializer.

Source: `openhands-sdk/openhands/sdk/llm/llm.py`, `openhands-sdk/openhands/sdk/llm/llm_response.py`, `openhands-sdk/openhands/sdk/llm/message.py`, `openhands-sdk/openhands/sdk/llm/streaming.py`, `openhands-sdk/openhands/sdk/llm/_response_stream.py`, `openhands-sdk/openhands/sdk/llm/options/`, `openhands-sdk/openhands/sdk/llm/mixins/`, `openhands-sdk/openhands/sdk/llm/exceptions/`, `openhands-sdk/openhands/sdk/llm/utils/`, `openhands-sdk/openhands/sdk/conversation/conversation_stats.py`, `openhands-sdk/openhands/sdk/event/llm_convertible/`

Needs: `llm`, `network`

Examples: `examples/01_standalone_sdk/13_get_llm_metrics.py`, `examples/01_standalone_sdk/21_generate_extraneous_conversation_costs.py`, `examples/01_standalone_sdk/22_anthropic_thinking.py`, `examples/01_standalone_sdk/23_responses_reasoning.py`, `examples/01_standalone_sdk/29_llm_streaming.py`, `examples/01_standalone_sdk/36_event_json_to_openai_messages.py`

## Sub-features

- `S02.completion`: `llm.completion(messages, tools)` calls LiteLLM and returns an `LLMResponse` with the converted `Message`, tool calls and a metrics snapshot; custom params (temperature, top_p, max_output_tokens, seed, extra headers, `litellm_extra_body`) are forwarded. Unit: `tests/sdk/llm/test_llm_completion.py`, `tests/sdk/llm/test_llm_litellm_extra_body.py`. Example: `examples/01_standalone_sdk/13_get_llm_metrics.py`. Real-LLM: `tests/integration/tests/t01_fix_simple_typo.py`.
- `S02.api-mode`: `generate()` / `agenerate()` dispatch to Chat Completions or Responses by `api_mode` (`auto`, `chat`, `responses`); `uses_responses_api()` reports the choice. Unit: `tests/sdk/llm/test_llm.py::test_generate_dispatches_to_configured_api`, `::test_agenerate_dispatches_to_configured_api`. Example: `examples/01_standalone_sdk/36_event_json_to_openai_messages.py`. Real-LLM: none.
- `S02.streaming`: with `stream=True` and an `on_token` callback, content, reasoning and tool-call chunks arrive as `ModelResponseStream` deltas and the final message (tool calls and cache-read tokens included) is reassembled; sync and async generators are accepted. Unit: `tests/sdk/llm/test_llm_completion.py::test_llm_completion_streaming_with_callback`, `::test_llm_completion_streaming_with_tools`, `::test_llm_streaming_preserves_cache_read_tokens`, `tests/sdk/event/test_streaming.py`, `tests/sdk/agent/test_stream_context.py`. Example: `examples/01_standalone_sdk/29_llm_streaming.py`. Real-LLM: none.
- `S02.stream-sync-iterable`: `llm.acompletion(..., stream=True, on_token=...)` also accepts a transport that returns a synchronous iterable of chunks (a wrapped or instrumented stream) and treats it like an async one: each chunk reaches `on_token` as it arrives, a chunk yielded before the provider raises reaches the callback before the error propagates, a callback that raises stops reading the stream, and the final message is the same. Known failure #7606: the synchronous iterable is read to its end before the first callback, so callbacks come only after the stream ends, chunks yielded before a provider error never reach the callback, and a callback error stops nothing. Unit: `tests/sdk/llm/test_llm_completion.py::test_streaming_accepts_sync_generator_in_async_path` (checks only that every chunk arrives). Example: none. Real-LLM: none.
- `S02.stream-no-callback`: `stream=True` without a callback degrades to a normal, non-streaming result instead of failing. Unit: `tests/sdk/llm/test_llm_completion.py::test_llm_streaming_without_callback_degrades`. Example: none. Real-LLM: none.
- `S02.timeouts`: `timeout` (default 300 s; `None` or 0 disables) is passed to LiteLLM and enforced per attempt; `stream_idle_timeout` (defaults to `timeout`, so 300 s unless `timeout` is set; `None` or 0 disables) aborts and retries a stalled async stream, and an exhausted stream timeout puts the conversation in ERROR. Known failure (reproduced 2026-12-21, [#7676](https://github.com/OpenHands/software-agent-sdk/issues/7676)): only `None` disables; with 0 every call fails at once (a stream on its first chunk). Timeouts stop being retried once the call has used twice `timeout` of wall-clock time, so attempts that each run into the full timeout end after two, whatever `num_retries` allows, while timeouts far shorter than `timeout` (a stream idle timeout, a connect timeout) keep every attempt. The final `LLMTimeoutError` of a call that ran out of attempts says that the model did not return a complete response within the LLM timeout, with the limit, the number of attempts and the total seconds, and points to a faster model, a shorter prompt or a higher timeout in the LLM settings. Unit: `tests/sdk/llm/test_llm_timeout.py` (`test_hard_timeouts_stop_retrying_after_the_timeout_budget`, `test_quick_timeouts_keep_every_retry`, `test_non_timeout_errors_are_reraised_unchanged` for the budget and the summary). Example: none. Real-LLM: none.
- `S02.responses-reasoning`: on the Responses path `reasoning_effort`, `reasoning_summary` and `enable_encrypted_reasoning` (default on) are sent only to reasoning models; output items, reasoning summaries and encrypted reasoning are parsed into the `Message` and replayed on the next turn; streamed Responses events are reconstructed with or without a callback. Unit: `tests/sdk/llm/test_responses_parsing_and_kwargs.py`, `tests/sdk/llm/test_responses_serialization.py`, `tests/sdk/llm/test_llm.py::test_enable_encrypted_reasoning_respects_flag_and_defaults_true`. Example: `examples/01_standalone_sdk/23_responses_reasoning.py`. Real-LLM: none.
- `S02.anthropic-thinking`: Anthropic thinking and redacted-thinking blocks (with or without signature) are kept on assistant messages and shown on `MessageEvent`/`ActionEvent`; the blocks of a tool-call reply are sent back unchanged, signature included, on the next request; `extended_thinking_budget` is clamped below `max_tokens`. Unit: `tests/sdk/llm/test_thinking_blocks.py`, `tests/sdk/llm/test_chat_options.py::test_extended_thinking_budget_clamped_below_max_tokens`, `tests/sdk/llm/test_joint_budget_clamp.py`. Example: `examples/01_standalone_sdk/22_anthropic_thinking.py`. Real-LLM: `tests/integration/tests/c01_thinking_block_condenser.py`.
- `S02.thinking-text-reply`: a reply without tool calls (text, or thinking only) keeps its thinking blocks on the `MessageEvent` with the provider's signature when no registered secret was masked in them, and they are sent back unchanged on the next request; a block whose text was masked has no signature (`S13.mask-thinking`). Unit: `tests/sdk/agent/test_response_dispatch.py::test_thinking_blocks_mask_registered_secret`, `tests/sdk/agent/test_response_dispatch.py::test_thinking_block_untouched_by_masking_keeps_signature`, `tests/sdk/agent/test_response_dispatch.py::test_only_the_thinking_block_holding_a_secret_loses_its_signature`. Example: none. Real-LLM: none.
- `S02.reasoning-content`: chat-path `reasoning_content` (DeepSeek-style) is captured on the `Message` and carried on the `ActionEvent`; when it is sent back is `S02.chat-replay-route`. Unit: `tests/sdk/llm/test_reasoning_content.py`. Example: `examples/01_standalone_sdk/29_llm_streaming.py` (prints streamed reasoning). Real-LLM: none.
- `S02.chat-replay-route`: a chat-path reply with reasoning stores, on the `Message` and the first `ActionEvent` of its turn, a `chat_replay` (`ChatReplay`: a fingerprint of provider, model and base URL as `route`, plus OpenRouter's `reasoning_details` blocks when the route is OpenRouter, merged by block index when streamed); it is part of the event's dump. When the turn goes back to the model, reasoning is replayed only on the route that produced it: on an OpenRouter route the `reasoning_details` blocks are echoed as they came (in place of `reasoning_content`); on other routes the scalar `reasoning_content` is sent when the model's `send_reasoning_content` capability is on (DeepSeek reasoner and V4, Kimi thinking, gpt-oss and others); after `conversation.switch_llm(...)` to another model or base URL neither is sent, and switching back sends them again. `capability_overrides={"send_reasoning_content": False}` turns off both the scalar and the OpenRouter replay. Unit: `tests/sdk/llm/test_chat_replay.py`. Example: none. Real-LLM: none.
- `S02.reasoning-options`: per model family the chat options send `reasoning_effort` or adaptive thinking and strip `temperature`/`top_p` where the model rejects them (GPT-5, Claude Opus 4.5 and Sonnet 4.6+, Kimi), keep them for non-reasoning models, rename Azure `max_completion_tokens`, and add `prompt_cache_key` and OpenRouter headers where supported. Unit: `tests/sdk/llm/test_chat_options.py`. Example: none. Real-LLM: none.
- `S02.model-features`: the feature table answers per model whether it supports reasoning effort, extended or adaptive thinking, sampling params, prompt cache (and key, retention), stop words, Responses API, vision and inline images, and whether to force string content; proxy prefixes are stripped before lookup. Each capability is decided by the first source that states it: the caller's `capability_overrides`, then what the endpoint's model info declares, then the SDK's own table, then discovery (LiteLLM's registry and name heuristics, which never outrank the SDK's table); `ModelFeatures.sources` names the source per capability (`caller`, `endpoint`, `sdk`, `litellm`, `discovery`). Unit: `tests/sdk/llm/test_model_features.py`, `tests/sdk/llm/test_model_info_proxy_lookup.py`, `tests/sdk/llm/test_model_canonical_name_resolution.py`. Example: none. Real-LLM: none.
- `S02.native-tool-calling`: `native_tool_calling` defaults to true and tools are sent as provider tool definitions; setting it false switches to the prompted path. Unit: `tests/sdk/llm/test_llm.py::test_llm_function_calling_enabled_by_default`, `::test_llm_function_calling_can_be_disabled`, `tests/sdk/llm/test_llm_completion.py::test_llm_completion_with_tools`. Example: none. Real-LLM: none.
- `S02.prompted-tool-calling`: on the prompted path tools are described in the system prompt with in-context examples, the model's text is parsed back into `MessageToolCall`s, and conversion errors raise `FunctionCallConversionError` / `FunctionCallValidationError`. Unit: `tests/sdk/llm/test_llm_fncall_converter.py`, `tests/sdk/llm/test_llm_completion.py::test_llm_completion_non_function_call_mode`, `::test_llm_completion_function_call_vs_non_function_call_mode`. Example: none. Real-LLM: none.
- `S02.metrics`: `llm.metrics` accumulates `accumulated_cost`, per-call `costs`, `token_usages` (prompt, completion, cache read, cache write, reasoning, context window), `response_latencies` and a cache hit rate; metrics merge, diff, deep-copy, reset and restore. Unit: `tests/sdk/llm/test_llm_metrics.py`, `tests/sdk/llm/test_llm_completion.py::test_llm_cost_tracking`, `::test_llm_token_usage_tracking`, `::test_llm_latency_tracking`, `tests/sdk/llm/test_llm.py::test_llm_reset_metrics`. Example: `examples/01_standalone_sdk/13_get_llm_metrics.py`. Real-LLM: none.
- `S02.conversation-stats`: `conversation.conversation_stats` keeps one `Metrics` per `usage_id` (agent, condenser, any LLM added to `conversation.llm_registry`) and `get_combined_metrics()` sums them; restored metrics keep tracking after a resume. Unit: `tests/sdk/conversation/test_conversation_stats.py`, `tests/sdk/llm/test_llm.py::test_conversation_stats_restore_then_track`. Example: `examples/01_standalone_sdk/21_generate_extraneous_conversation_costs.py`. Real-LLM: none.
- `S02.combined-metrics-model`: `get_combined_metrics()` names the model it sums when every usage that names one names the same model (`model_name` and `accumulated_token_usage.model`), and stays `"default"` when they differ or one entry is already a `"default"` rollup; a task sub-agent's `conversation_stats.usage_to_metrics["task:<id>"]` entry is built this way, so it carries the sub-agent's model. A total names a model only when that model served all its calls: a fallback that served some calls leaves it `"default"`, and one that served all of them gives its name. Known failure (reproduced 2026-12-27, [#7778](https://github.com/OpenHands/software-agent-sdk/issues/7778)): an entry is named after the role's first LLM whatever fallback served the calls, so a `gpt-4o` primary falling back to `gpt-4o-mini` yields `openai/gpt-4o` for a `task:<id>` entry and for `get_combined_metrics()` (`model_name` and `accumulated_token_usage.model`) whether the calls were mixed or all `gpt-4o-mini`; costs, tokens and each cost entry's `model` are correct. Unit: `tests/sdk/conversation/test_conversation_stats.py::test_get_combined_metrics_attributes_single_model`, `::test_get_combined_metrics_mixed_models_keep_default_fallback`, `::test_get_combined_metrics_keeps_default_when_child_rollup_is_mixed`, `tests/tools/task/test_task_manager.py::TestTaskMetrics`. Example: none. Real-LLM: none.
- `S02.cost-currency`: every `Metrics` keeps `accumulated_cost` split by ISO 4217 code in `cost_by_currency` (costs the SDK prices are `USD`; `add_cost(value, currency=...)` records another, as an ACP agent's reported cost does, `S21.usage-cost`); `currency` is the one code, `None` when the split mixes several and `USD` while nothing was spent; `merge`, `diff`, roll-ups, `get()`, `get_snapshot()` and `conversation_stats.get_combined_metrics()` keep the currencies apart, a saved conversation reopens with its split, and a store saved without the field reads its cost as `USD`. Server: `F36.usage`. Unit: `tests/sdk/llm/test_llm_metrics.py`, `tests/sdk/conversation/test_stats_update_event_snapshot.py::test_full_state_event_uses_snapshot_stats`. Example: none. Real-LLM: none.
- `S02.pricing-override`: `input_cost_per_token` / `output_cost_per_token` override LiteLLM pricing for cost calculation. Unit: `tests/sdk/llm/test_llm_pricing_passthrough.py`, `tests/sdk/llm/test_llm_span_cost.py`. Example: none. Real-LLM: none.
- `S02.retries`: rate-limit, connection and other transient errors are retried up to `num_retries` (default 5) with backoff from `retry_min_wait`/`retry_max_wait`/`retry_multiplier`; non-retryable errors raise at once; a retry listener sees each attempt. A LiteLLM `APIError` for a 2xx response whose body could not be parsed as JSON counts as transient and is retried; the same unparseable body with a 4xx status is not. Repeated timeouts are bounded separately (`S02.timeouts`), and each failed attempt is logged (`S20.llm-retry-log`). Unit: `tests/sdk/llm/test_api_connection_error_retry.py`, `tests/sdk/llm/test_llm.py::test_llm_retry_on_rate_limit`, `tests/sdk/llm/test_llm_retry_telemetry.py`, `tests/sdk/llm/test_auth_refresh_retry.py`, `tests/sdk/llm/test_retry_diagnostics.py::test_malformed_provider_response_uses_existing_retry_budget`, `::test_unrelated_api_errors_are_not_transient`, `::test_malformed_provider_response_recovers_on_async_retry`. Example: none. Real-LLM: none.
- `S02.no-response-retry`: an empty provider response is retried with a temperature bump and finally raises `LLMNoResponseError`, on both chat and Responses paths, sync and async. On the chat path that covers a reply with no choices and a reply whose only choice has no text, no tool calls and no reasoning, streamed or not; a choice with reasoning or thinking only is returned as it is, and so is a content-free choice whose `finish_reason` is `length` (the output-token cap; a retry would give the same answer). Unit: `tests/sdk/llm/test_llm_no_response_retry.py`, `tests/sdk/llm/test_responses_stream_without_completed_http.py`. Example: none. Real-LLM: none.
- `S02.error-mapping`: LiteLLM and HTTP errors map to `LLMContextWindowExceedError` (each provider's "prompt too long" wording; known failure #7480: DashScope, Z.AI, DeepInfra, Workers AI and Bedrock Nova wordings map to `LLMBadRequestError`), `LLMMalformedConversationHistoryError`, `LLMAuthenticationError`, `LLMRateLimitError`, `LLMTimeoutError`, `LLMServiceUnavailableError`, `LLMBadRequestError`, `LLMContentPolicyViolationError` and budget denials. Unit: `tests/sdk/llm/test_exception_mapping.py`, `tests/sdk/llm/test_exception_classifier.py`, `tests/sdk/llm/test_exception.py`, `tests/sdk/llm/test_budget_denial_http.py`. Example: none. Real-LLM: `tests/integration/tests/a01_unmatched_tool_use.py` (provider responses to malformed histories, run through `tests/integration/api_compliance/run_compliance.py`).
- `S02.prompt-caching`: with `caching_prompt=True` (default) cache markers or keys are added for supporting models, and a "prompt too small to cache" rejection is retried without caching. A normal turn and `ask_agent` share the tool schemas and conversation prefix on Anthropic. Unit: `tests/sdk/llm/test_prompt_caching_cross_conversation.py`, `tests/sdk/llm/test_llm_completion.py::test_completion_retries_without_caching_on_prompt_cache_too_small`, `tests/sdk/conversation/test_ask_agent.py::test_ask_agent_reuses_normal_tool_schemas`. Example: none. Real-LLM: none.
- `S02.token-count`: `llm.get_token_count(messages)` counts tokens with LiteLLM or a chat-template tokenizer (`custom_tokenizer`), including tool definitions, with fallbacks when the tokenizer is unavailable. Unit: `tests/sdk/llm/test_llm.py::test_llm_token_counting`, `::test_llm_token_counting_includes_tools`. Example: none. Real-LLM: none.
- `S02.context-window-guard`: a model whose context window is below the SDK minimum raises `LLMContextWindowTooSmallError` unless `ALLOW_SHORT_CONTEXT_WINDOWS` is set. Without an explicit `max_output_tokens` the output budget a request asks for (`effective_max_output_tokens`) is the model's advertised output limit capped at 16384, and 16384 when none is advertised; an explicit `max_output_tokens` is used as given. Unit: `tests/sdk/llm/test_llm.py::test_llm_raises_error_on_small_context_window`, `::test_llm_respects_allow_short_context_windows_env_var`, `::test_advertised_output_limit_is_not_a_request_default`, `::test_explicit_max_output_tokens_not_overridden`, `::test_default_manual_thinking_budget_is_bounded`. Example: none. Real-LLM: none.
- `S02.message-formatting`: persisted events reload with `Event.model_validate_json`, `LLMConvertibleEvent.events_to_messages` merges them into `Message`s, and `llm.format_messages_for_llm` / `format_messages_for_responses` produce the provider payload (string serializer, vision, cache markers). Unit: `tests/sdk/event/test_events_to_messages.py`, `tests/sdk/llm/test_message.py`, `tests/sdk/llm/test_message_serialization.py`. Example: `examples/01_standalone_sdk/36_event_json_to_openai_messages.py`. Real-LLM: none.
- `S02.image-inline`: with `inline_image_urls` (auto for providers that reject URLs, such as Moonshot Kimi) http image URLs are fetched and sent as base64 `data:` URLs, bounded by `OH_INLINE_IMAGE_MAX_MB`, `OH_INLINE_IMAGE_FETCH_TIMEOUT_S`, `OH_INLINE_IMAGE_CACHE_BYTES`. Unit: `tests/sdk/llm/test_image_inline.py`. Example: none. Real-LLM: none.
- `S02.image-request-guard`: `completion`, `acompletion`, `responses` and `aresponses` raise `LLMBadRequestError` before any HTTP request when the latest user message carries an image and `vision_is_active()` is false (a model without vision, or `disable_vision=True`); `get_token_count` and `format_messages_for_llm` still work on those messages; an image only in an older message does not block the call and is left out of the request; `capability_overrides={"supports_vision": True}` sends the image. Unit: `tests/sdk/llm/test_capability_wire.py::test_disabled_vision_rejects_request_but_not_token_count`, `::test_image_reaches_http_boundary`, `tests/sdk/agent/test_non_multimodal_image_input.py::test_llm_image_guard_scoped_to_latest_user_message`. Example: none. Real-LLM: none.
- `S02.image-adapter-loss`: on the native `deepseek/` route, when LiteLLM's adapter drops an image from the request body the call is refused as `LLMBadRequestError` before anything is sent and is not retried; an adapter that delivers every image sends the request as usual. Unit: `tests/sdk/llm/test_capability_wire.py::test_native_deepseek_adapter_must_deliver_or_reject_images`, `tests/sdk/llm/test_image_delivery.py::test_image_loss_surfaces_as_bad_request_through_litellm_wrapping`, `tests/sdk/llm/test_image_delivery.py::test_provider_failure_with_images_delivered_is_left_alone`. Example: none. Real-LLM: none.
- `S02.log-completions`: `log_completions_to_file=True` writes each request and response as JSON under `log_completions_folder`. The old `log_completions` key (removed in v1.68.0) is still accepted when loading a payload and maps onto that flag; a dump carries only `log_completions_to_file`. Unit: `tests/sdk/llm/test_llm_log_completions_integration.py`, `tests/sdk/llm/test_completion_logging_aliases.py`. Example: none. Real-LLM: none.
- `S02.serialization`: an `LLM` dumps with `api_key` and other secrets masked, round-trips through JSON, `model_copy` keeps configuration while refreshing provider info, and `LLM.load_from_env(prefix="LLM_")` builds an `LLM` from `LLM_*` variables, casting types. Unit: `tests/sdk/llm/test_llm_serialization.py`, `tests/sdk/llm/test_llm.py::test_llm_model_copy_preserves_configuration`, `tests/sdk/test_settings.py::test_llm_load_from_env_rehydrates_subscription_runtime` (the only `load_from_env` test; subscription case). Example: none. Real-LLM: none.

## How to get to it (agent POV)

- `LLM(model=..., api_key=SecretStr(...), base_url=..., usage_id="agent")` from `openhands.sdk`; most behavior is constructor fields: `api_mode`, `stream`, `timeout`, `stream_idle_timeout`, `num_retries`, `retry_min_wait`, `retry_max_wait`, `retry_multiplier`, `reasoning_effort` (default `high`), `reasoning_summary`, `enable_encrypted_reasoning`, `extended_thinking_budget`, `native_tool_calling`, `caching_prompt`, `prompt_cache_retention`, `disable_vision`, `inline_image_urls`, `force_string_serializer`, `input_cost_per_token`, `output_cost_per_token`, `max_input_tokens`, `max_output_tokens`, `log_completions_to_file`, `log_completions_folder`, `custom_tokenizer`, `extra_headers`, `litellm_extra_body`, `capability_overrides`.
- `llm.completion(...)`, `llm.responses(...)`, `llm.generate(...)` and their async forms; `on_token=` per call. Covers `S02.completion`, `S02.api-mode`, `S02.streaming`, `S02.responses-reasoning`.
- `Conversation(agent=..., token_callbacks=[on_token])` streams an agent run. Covers `S02.streaming` inside the loop.
- `llm.metrics` (`accumulated_cost`, `cost_by_currency`, `currency`, `accumulated_token_usage`, `token_usages`, `costs`, `response_latencies`), `llm.reset_metrics()`, `llm.restore_metrics(...)`; `conversation.conversation_stats.get_combined_metrics()`, `.usage_to_metrics`. Covers `S02.metrics`, `S02.conversation-stats`, `S02.combined-metrics-model`, `S02.cost-currency`.
- `llm.vision_is_active()`, `llm.is_caching_prompt_active()`, `llm.uses_responses_api()`, `llm.effective_max_input_tokens`, `llm.get_token_count(messages)`, `llm.format_messages_for_llm(...)`, `llm.format_messages_for_responses(...)`.
- `LLMConvertibleEvent.events_to_messages(events)` and `Message`, `TextContent`, `ImageContent`, `ThinkingBlock`, `RedactedThinkingBlock`, `ReasoningItemModel` from `openhands.sdk.llm`.
- Exceptions from `openhands.sdk.llm.exceptions` (`LLMContextWindowExceedError`, `LLMNoResponseError`, ...). Covers `S02.error-mapping`.
- Env vars: `ALLOW_SHORT_CONTEXT_WINDOWS`, `OH_INLINE_IMAGE_MAX_MB`, `OH_INLINE_IMAGE_FETCH_TIMEOUT_S`, `OH_INLINE_IMAGE_CACHE_BYTES`, `LOG_DIR` (default completions folder), and the `LLM_*` set read by `LLM.load_from_env`.

## Driving it

Preconditions:
- `uv sync --dev` has run; `control-sdk` is on `PATH` (`export PATH="$PWD/.agents/skills/verify-sdk/scripts:$PATH"`). `sdk-map run` does both.
- `tmux` on `PATH` (the agent runs use `TerminalTool`).
- Live bullets: `DEEPSEEK_API_KEY` exported.

The scripted bullets point a real `LLM` (`openai/...`, `anthropic/...`) at `programs/S02/fake_provider.py`, a local endpoint that answers Chat Completions, Responses and Anthropic Messages requests from a script. `TestLLM` would bypass LiteLLM; this way the SDK's own request building, parsing, streaming, retries, error mapping, metrics and logs run, and the program reports what reached the wire.

- **An agent run through the provider path (`S02.completion`, `S02.native-tool-calling`, `S02.metrics`, `S02.pricing-override`, `S02.log-completions`, `S02.reasoning-content`, `S02.api-mode`).** A priced `openai/gpt-4o-mini` with custom sampling params, headers, extra body and completion logging runs a two-step task (a terminal call with `reasoning_content`, then `finish`).
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/provider_run --arg chat \
    --check execution_status eq finished --check actions.0 eq terminal --check actions.1 eq finish \
    --check observation_text contains provider-run --check paths.0 eq /v1/chat/completions \
    --check uses_responses_api eq false --check request_tools contains terminal --check request_tools contains finish \
    --check sent.temperature eq 0.3 --check sent.top_p eq 0.9 --check sent.max_completion_tokens eq 123 \
    --check sent.seed eq 7 --check sent.verify_extra eq yes --check header_forwarded eq true \
    --check accumulated_cost eq 0.28 --check costs eq 2 --check token_usages eq 2 \
    --check response_latencies eq 2 --check prompt_tokens eq 200 --check log_files eq 2 \
    --check reasoning_content_on_action eq "think about echo"
  ```
  Native tool calling sends `terminal`, `finish` and `think` as provider tool definitions; two calls at 100 prompt and 20 completion tokens, priced at 0.001 and 0.002 per token, cost exactly 0.28 (the `input_cost_per_token`/`output_cost_per_token` override); `log_completions_to_file` wrote one JSON file per call.
- **Responses API and reasoning replay (`S02.api-mode`, `S02.responses-reasoning`).** `openai/gpt-5-mini` with `api_mode="responses"`, `reasoning_effort="low"` and `reasoning_summary="auto"`; the first reply carries a reasoning summary and encrypted content.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/provider_run --arg responses \
    --check execution_status eq finished --check paths.0 eq /v1/responses --check uses_responses_api eq true \
    --check reasoning_sent.effort eq low --check reasoning_sent.summary eq auto \
    --check include contains reasoning.encrypted_content --check first_body_keys contains prompt_cache_key \
    --check action_reasoning_summary.0 eq "plan the echo" --check action_encrypted eq ENC-1 \
    --check replayed_reasoning eq 1 --check replayed_encrypted.0 eq ENC-1
  ```
  The second request replays the reasoning item, encrypted content included.
- **Streaming in an agent run and direct calls (`S02.streaming`, `S02.stream-no-callback`, `S02.reasoning-content`).** `LLM(stream=True)` with `Conversation(token_callbacks=[...])`, then direct sync and async calls.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/provider_run --arg stream \
    --check execution_status eq finished --check stream_requested eq true --check chunks gt 10 \
    --check delta_kinds contains content --check delta_kinds contains reasoning --check delta_kinds contains tool_call \
    --check reasoning_content_on_action eq "think about echo" --check action_command eq "echo provider-run"
  control-sdk program S02/llm_calls --arg streaming \
    --check no_callback.text eq "plain reply" --check no_callback.stream_sent missing \
    --check async_callback.text eq "async streamed reply" --check async_callback.chunks gt 3 \
    --check async_callback.cache_read_tokens eq 40 \
    --check sync_callback.text eq "sync streamed reply" --check sync_callback.tool_calls.0 eq lookup \
    --check sync_callback.tool_arguments.0 eq '{"q": 1}'
  ```
  Content, reasoning and tool-call deltas reach the callback and the final message is reassembled (tool arguments and cache-read tokens included); `stream=True` without a callback sends a plain request and returns the full reply.
- **Chat reasoning replay stays on its route (`S02.chat-replay-route`, `S02.reasoning-content`).** `programs/S02/chat_replay.py` runs an agent against two local endpoints, A and B. On A the first reply carries reasoning with a terminal call and the second calls `finish`; the program then `switch_llm`s the conversation to the same model on B, back to A, and to A with `capability_overrides={"send_reasoning_content": False}`, sending one message each time, and reports the replayed assistant turn (the terminal call) in each request. Three modes: `openrouter` (`openrouter/openai/gpt-oss-120b`; the reply carries an encrypted and a text `reasoning_details` block), `openrouter-stream` (the same, streamed one block per delta with OpenRouter's `reasoning` text) and `reasoning-content` (`openai/deepseek-reasoner`, scalar `reasoning_content`).
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/chat_replay --arg openrouter \
    --check execution_status eq finished --check requests_a eq 4 --check requests_b eq 1 \
    --check action_tool eq terminal --check action_chat_replay.route_len eq 64 \
    --check action_chat_replay.reasoning_details eq 2 --check action_chat_replay.details_data.0 eq ENC-OR-1 \
    --check dumped_has_chat_replay eq true \
    --check same_route.reasoning_details eq 2 --check same_route.details_data.0 eq ENC-OR-1 \
    --check same_route.reasoning_content missing \
    --check other_route.found eq true --check other_route.reasoning_details missing --check other_route.reasoning_content missing \
    --check back_on_a.reasoning_details eq 2 \
    --check capability_off.found eq true --check capability_off.reasoning_details missing \
    --check capability_off.reasoning_content missing
  control-sdk program S02/chat_replay --arg openrouter-stream \
    --check execution_status eq finished --check requests_a eq 4 --check requests_b eq 1 \
    --check action_tool eq terminal --check action_chat_replay.route_len eq 64 \
    --check action_chat_replay.reasoning_details eq 2 --check action_chat_replay.details_data.0 eq ENC-OR-1 \
    --check dumped_has_chat_replay eq true \
    --check same_route.reasoning_details eq 2 --check same_route.details_data.0 eq ENC-OR-1 \
    --check same_route.reasoning_content missing \
    --check other_route.found eq true --check other_route.reasoning_details missing --check other_route.reasoning_content missing \
    --check back_on_a.reasoning_details eq 2 \
    --check capability_off.found eq true --check capability_off.reasoning_details missing \
    --check capability_off.reasoning_content missing
  control-sdk program S02/chat_replay --arg reasoning-content \
    --check execution_status eq finished --check action_reasoning_content eq "think about echo" \
    --check action_chat_replay.route_len eq 64 --check action_chat_replay.reasoning_details eq 0 \
    --check same_route.reasoning_content eq "think about echo" --check same_route.reasoning_details missing \
    --check other_route.found eq true --check other_route.reasoning_content missing \
    --check back_on_a.reasoning_content eq "think about echo" \
    --check capability_off.found eq true --check capability_off.reasoning_content missing
  ```
  Expected: the `ActionEvent` keeps the route fingerprint and, on OpenRouter, both detail blocks (the encrypted `ENC-OR-1` included), also in its dump; the next request to A echoes the blocks without `reasoning_content` (or, on DeepSeek, the scalar reasoning); the request to B carries neither; back on A they are echoed again; with the capability turned off neither is sent.
- **A synchronous stream through `acompletion` (`S02.stream-sync-iterable`).** `programs/S02/sync_stream.py` stands in for LiteLLM's `acompletion` (as the issue's reproduction does; LiteLLM itself returns an async stream) with a transport that yields three real `ModelResponseStream` chunks (`Hello`, ` world`, `!`), once as an async iterable and once as a synchronous generator, and records each chunk it yields and each `on_token` call in order. Three scenarios per kind: the full stream; the provider raising right after the first chunk; the callback raising on the first chunk.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/sync_stream \
    --check async.ok.text eq "Hello world!" --check async.ok.first_callback_before_second_yield eq true \
    --check async.provider_error.error contains "provider stopped" --check async.provider_error.callbacks contains "callback:Hello" \
    --check async.callback_error.error contains "callback stopped" --check async.callback_error.chunks_made eq 1 \
    --check sync.ok.transport_calls eq 1 --check sync.ok.stream_requested eq true \
    --check sync.ok.text eq "Hello world!" --check sync.ok.first_callback_before_second_yield eq true \
    --check sync.provider_error.error contains "provider stopped" --check sync.provider_error.callbacks contains "callback:Hello" \
    --check sync.callback_error.error contains "callback stopped" --check sync.callback_error.chunks_made eq 1
  ```
  Expected: both kinds behave alike: `Hello` reaches the callback before the provider makes the second chunk, it reaches the callback before a provider error propagates, and a callback error stops the stream after one chunk; both return `Hello world!`. Known failure (reproduced 2026-12-16, [#7606](https://github.com/OpenHands/software-agent-sdk/issues/7606)): the async kind does, the synchronous one does not. `LLM._atransport_call` reads a synchronous iterable with `run_in_executor(None, list, ...)` and only then calls `on_token`, so `sync.ok.events` is `yield:0, yield:1, yield:2, end` before the three callbacks; on a provider error the list is never returned and `sync.provider_error.callbacks` is empty (the error still propagates); and on a callback error all three chunks were already made (`sync.callback_error.chunks_made` is 3). The final text is the same for both kinds. Not a regression: synchronous streams have been read this way since `acompletion` first accepted them (v1.32.0, #3975); before that only LiteLLM's async stream was accepted.
- **A streamed Responses reasoning summary (`S02.streaming`, `S02.responses-reasoning`).** `openai/gpt-5-mini` with `api_mode="responses"`, `reasoning_summary="auto"` and `stream=True`; the reply streams a reasoning item (`response.reasoning_summary_text.delta` events) and then a message, and `llm.responses(..., on_token=...)` collects the deltas.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/llm_calls --arg responses-stream \
    --check final_text eq "the answer" --check final_summary.0 eq "plan the reply" --check content_text eq "the answer" \
    --check summary_as_reasoning eq "plan the reply"
  ```
  Expected: the summary reaches the callback as `delta.reasoning_content`, as chat-path reasoning does, and the answer as `delta.content`; the final message carries both. Known failure (reproduced 2026-11-20, [#6695](https://github.com/OpenHands/software-agent-sdk/issues/6695)): no summary delta reaches the callback at all (`summary_as_reasoning` is empty; every delta is the message's `content`, chunk id `msg_1`). With the installed LiteLLM (1.108.3) a `response.reasoning_summary_text.delta` event is parsed as a `GenericEvent`, never the `ReasoningSummaryTextDeltaEvent` that `LLM._process_stream_event` looks for, and that branch would emit it as `delta.content` rather than `delta.reasoning_content`. The final message still has the summary.
- **Cache-write tokens on the Responses path (`S02.metrics`).** The same program: the Responses reply reports `input_tokens_details.cache_write_tokens: 600`, and a Chat Completions reply reports `prompt_tokens_details.cache_creation_tokens: 600`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/llm_calls --arg responses-stream \
    --check chat_cache_write eq 600 --check responses_cache_read eq 200 --check responses_cache_write eq 600
  ```
  `TokenUsage.cache_write_tokens` is 600 on both paths: `normalize_usage` reads `cache_write_tokens` from the Responses `input_tokens_details` next to `cached_tokens`.
- **Timeouts (`S02.timeouts`).** A reply slower than `timeout=1`, a stream that stalls longer than `stream_idle_timeout=1` on `acompletion`, and the same stall inside `await conversation.arun()`. Then an endpoint that never answers, with `timeout=1` and `num_retries=5`, on `completion` and on a streamed `acompletion`; and a stream that stalls on every attempt with `stream_idle_timeout=0.3`, `timeout=30` and `num_retries=3`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/llm_calls --arg timeouts \
    --check timeout.error eq LLMTimeoutError --check timeout.seconds lt 3 \
    --check stream_idle.error eq LLMTimeoutError --check stream_idle.seconds lt 3 \
    --check conversation.status eq error --check conversation.error_events.0 eq LLMTimeoutError \
    --check hard.error eq LLMTimeoutError --check hard.requests eq 2 --check hard.seconds lt 4 \
    --check hard.names_limit eq true --check hard.names_attempts eq true --check hard.names_settings eq true \
    --check hard_async.error eq LLMTimeoutError --check hard_async.requests eq 2 --check hard_async.hard_timeout eq true \
    --check hard_async.names_limit eq true --check hard_async.names_attempts eq true --check hard_async.names_settings eq true \
    --check quick.error eq LLMTimeoutError --check quick.requests eq 3
  ```
  The never-answering endpoint gets two requests of the five allowed (about 2 s), and the error reads like `... Request timed out. The model did not return a complete response within the LLM timeout of 1s (gave up after 2 attempts, 2s in total). Try a faster model, a shorter prompt (fewer tools or MCP servers), or a higher timeout in the LLM settings.`; on the async path it starts `LLM hard timeout after 1 seconds`. The 0.3 s stalls are far inside the 2 x 30 s budget, so all three attempts run.
- **A timeout of 0 (`S02.timeouts`).** `programs/S02/llm_calls.py` against a reply that takes 0.5 s: `completion` and `acompletion` with `timeout=None` and with `timeout=0`, and a streamed `acompletion` whose stream pauses 0.5 s with `timeout=None` and `stream_idle_timeout=0`; one attempt each.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/llm_calls --arg zero-timeout \
    --check none.completion.text eq "slow ok" --check none.acompletion.text eq "slow ok" \
    --check zero.completion.text eq "slow ok" --check zero.completion.requests eq 1 \
    --check zero.acompletion.text eq "slow ok" --check zero.acompletion.requests eq 1 \
    --check zero_idle.acompletion.text eq "slow ok"
  ```
  Expected: 0 disables a timeout as `None` does, so all five calls return `slow ok`. Known failure (reproduced 2026-12-21, [#7676](https://github.com/OpenHands/software-agent-sdk/issues/7676)): the `None` calls succeed, but with `timeout=0` (which also makes `stream_idle_timeout` 0) no request reaches the endpoint: `acompletion` raises `LLMTimeoutError` `litellm.Timeout: LLM hard timeout after 0 seconds` at once (`asyncio.timeout(0)` in `LLM._async_hard_timeout_decorator`), and `completion` raises a misleading `LLMServiceUnavailableError` `litellm.InternalServerError: InternalServerError: OpenAIException - Connection error.` (the 0 is passed to the OpenAI client as its HTTP timeout). With `stream_idle_timeout=0` the request is sent but the stream fails on its first chunk with `LLMTimeoutError` `litellm.Timeout: LLM stream idle timeout after 0 seconds`.
- **Anthropic thinking (`S02.anthropic-thinking`, `S02.prompt-caching`).** `anthropic/claude-sonnet-4-5-20250929` with `extended_thinking_budget=200000` and `max_output_tokens=4096`; the first reply carries a signed thinking block.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/provider_run --arg anthropic \
    --check execution_status eq finished --check paths.0 eq /v1/messages \
    --check thinking_param.type eq enabled --check thinking_param.budget_tokens eq 4095 --check max_tokens eq 4096 \
    --check anthropic_beta contains interleaved-thinking --check action_thinking_blocks eq 1 \
    --check thinking_sent_back.0 eq sig-1 --check cache_control_markers eq 2
  ```
  The budget is clamped below `max_tokens`, the thinking block lands on the `ActionEvent` and goes back unchanged (signature included) on the next turn, and the system prompt and last user turn carry cache markers.
- **Thinking on a text reply (`S02.thinking-text-reply`).** The same model and no secrets: the first reply is text with a signed thinking block and no tool call; then a second user turn.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/provider_run --arg anthropic-text \
    --check execution_status eq finished --check agent_messages eq 2 \
    --check message_thinking.0 eq "considering the answer" \
    --check message_signatures.0 eq sig-1 --check thinking_sent_back.0 eq sig-1
  ```
  Expected: the `MessageEvent` holds the thinking block as the provider sent it, signature `sig-1`, and the second request carries it back in the assistant turn. Only a block whose text held a registered secret loses its signature.
- **Reasoning options and model features (`S02.reasoning-options`, `S02.model-features`).** The feature table for several models, and the chat parameters each model's request actually carried.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/llm_calls --arg features \
    --check features.openai/gpt-5-mini.reasoning_effort eq true --check features.openai/gpt-5-mini.responses_api eq true \
    --check features.openai/gpt-4o-mini.reasoning_effort eq false \
    --check features.anthropic/claude-sonnet-4-5-20250929.thinking_mode eq manual \
    --check features.anthropic/claude-sonnet-4-5-20250929.prompt_cache eq true \
    --check features.deepseek/deepseek-chat.vision eq false --check proxy_prefix_stripped eq true \
    --check 'features.deepseek/deepseek-v4\.1-flash.vision' eq true --check 'features.deepseek/deepseek-v4\.1-flash.force_string' eq false \
    --check 'features.litellm_proxy/deepseek-v4\.1-flash.vision' eq true \
    --check vision_precedence.sdk.vision eq true --check vision_precedence.sdk.source eq sdk \
    --check vision_precedence.registry.vision eq true --check vision_precedence.registry.source eq sdk \
    --check vision_precedence.endpoint.vision eq false --check vision_precedence.endpoint.source eq endpoint \
    --check vision_precedence.caller.vision eq true --check vision_precedence.caller.source eq caller \
    --check vision_precedence.unknown_model.source eq discovery \
    --check sent.gpt5.reasoning_effort eq high --check sent.gpt5.temperature missing --check sent.gpt5.top_p missing \
    --check sent.gpt4o.reasoning_effort missing --check sent.gpt4o.temperature eq 0.5 --check sent.gpt4o.top_p eq 0.9 \
    --check sent.azure.max_tokens eq true --check sent.azure.max_completion_tokens eq false \
    --check sent.openrouter.openrouter_headers eq true
  ```
  A reasoning model gets `reasoning_effort` (default `high`) and loses `temperature`/`top_p`; a non-reasoning model keeps them; Azure gets `max_tokens`. `deepseek-v4.1-flash`, which LiteLLM's registry does not mark as visual, is vision-capable from the SDK's own list, under a proxy prefix too, and keeps list content. For that model's vision, `sources` says `sdk`; LiteLLM registry metadata that says `supports_vision: false` does not change it, the same statement from the endpoint's model info does (`endpoint`), and a caller override beats the endpoint (`caller`); a model nobody describes resolves by `discovery`. (Prompt-cache keys show in the Responses bullet above.)
- **Hyphenated provider ids (`S02.model-features`).** Some providers (Venice) publish DeepSeek V4.1 Flash with hyphens and suffixes; the table treats them as the same model, and leaves the `e2ee-` variants, which reject images, text-only.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/llm_calls --arg features \
    --check features.openai/deepseek-v4-1-flash-1017-uncensored.vision eq true \
    --check features.openai/deepseek-v4-1-flash-1017-uncensored.vision_source eq sdk \
    --check features.deepseek-v4-1-flash.vision eq true \
    --check features.openai/e2ee-deepseek-v4-1-flash-1017.vision eq false
  ```
  Expected: `deepseek-v4-1-flash*` ids are vision-capable from the SDK's own list (`sdk`), with or without a provider prefix; `e2ee-deepseek-v4-1-flash-*` stays text-only.
- **Prompted tool calling (`S02.prompted-tool-calling`, `S02.native-tool-calling`).** `native_tool_calling=False`: the agent's tools are described in the prompt and the model's `<function=...>` text becomes real tool calls.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/provider_run --arg prompted \
    --check execution_status eq finished --check actions.0 eq terminal --check actions.1 eq finish \
    --check observation_text contains provider-run --check tools_param_sent eq false \
    --check prompt_describes_terminal eq true --check prompt_has_call_format eq true
  control-sdk program S02/llm_calls --arg prompted \
    --check tools_param_sent eq false --check parsed.valid.tool_calls.0.0 eq finish \
    --check parsed.valid.tool_calls.0.1.message eq bye \
    --check parsed.unknown_tool.error eq FunctionCallValidationError \
    --check parsed.unknown_parameter.error eq FunctionCallValidationError
  ```
- **Retries (`S02.retries`).** A 429 then a 503 then success; a 400; a 429 that never clears; a budget denial; an HTTP 200 and an HTTP 400 whose body is not JSON (`hosted_vllm/`, LiteLLM's OpenAI-compatible handler), each followed by a good reply.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/llm_calls --arg retries \
    --check transient.text eq hi --check transient.requests eq 3 --check transient.listener len-eq 2 \
    --check non_retryable.error eq LLMBadRequestError --check non_retryable.requests eq 1 \
    --check exhausted.error eq LLMRateLimitError --check exhausted.requests eq 3 \
    --check budget_denial.requests eq 1 \
    --check malformed_2xx.text eq hi --check malformed_2xx.requests eq 2 \
    --check malformed_4xx.error eq LLMBadRequestError --check malformed_4xx.requests eq 1
  ```
  `num_retries=3` means three attempts in all; the retry listener sees each retry; a bad request and a budget denial are not retried. The unparseable 200 body is retried and the next reply returned; the unparseable 400 body is raised at once.
- **No-response retry (`S02.no-response-retry`).** Empty replies on the chat path (a reply with no `choices`; a choice with empty text and no tool call or reasoning, plain and streamed) and on the Responses path (a stream that ends without its completed event), with `temperature=0`; a content-free choice with `finish_reason: "length"`, and a choice with only `reasoning_content`, each followed by a good reply.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/llm_calls --arg no-response \
    --check responses.text eq hi --check responses.requests eq 2 --check responses.temperatures.1 eq 1.0 \
    --check responses_async_exhausted.error eq LLMNoResponseError --check responses_async_exhausted.requests eq 2 \
    --check chat.text eq hi --check chat.temperatures.1 eq 1.0 \
    --check chat_exhausted.error eq LLMNoResponseError \
    --check content_free.text eq hi --check content_free.requests eq 2 --check content_free.temperatures.1 eq 1.0 \
    --check content_free_stream.text eq hi --check content_free_stream.requests eq 2 --check content_free_stream.temperatures.1 eq 1.0 \
    --check length_capped.error missing --check length_capped.text eq "" --check length_capped.requests eq 1 \
    --check reasoning_only.reasoning eq "only thinking" --check reasoning_only.requests eq 1
  ```
  Expected: both paths retry with temperature 1.0 and raise `LLMNoResponseError` once retries run out. LiteLLM raises `APIConnectionError` for a Responses stream that closes without a terminal event; the SDK reads that error as a no-response, so it gets the temperature bump rather than a plain transient retry. `tests/sdk/llm/test_responses_stream_without_completed_http.py` drives the real LiteLLM stream against a local server.
- **Error mapping (`S02.error-mapping`).** Each provider error body, as an OpenAI-compatible endpoint sends it, and a dead endpoint.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/llm_calls --arg errors \
    --check mapped.context_window eq LLMContextWindowExceedError \
    --check mapped.malformed_history eq LLMMalformedConversationHistoryError \
    --check mapped.auth_401_incorrect_key eq LLMAuthenticationError --check mapped.auth_401_invalid_key eq LLMAuthenticationError \
    --check mapped.rate_limit eq LLMRateLimitError --check mapped.service_unavailable eq LLMServiceUnavailableError \
    --check mapped.bad_request eq LLMBadRequestError --check mapped.content_policy eq LLMContentPolicyViolationError \
    --check mapped.timeout eq LLMTimeoutError --check mapped.connection_refused eq LLMServiceUnavailableError
  ```
- **"Prompt too long" in each provider's words (`S02.error-mapping`).** An OpenAI-compatible endpoint rejects one request at a time with the text each provider uses when the prompt exceeds the context window: OpenAI (the control), DashScope/Qwen, Z.AI (code 1261), Z.AI GLM, DeepInfra, Cloudflare Workers AI (HTTP 413) and Bedrock Nova. The SDK classifies on the text, so the one wire format stands in for each provider's.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/llm_calls --arg long-prompt-wordings \
    --check mapped.openai eq LLMContextWindowExceedError \
    --check mapped.dashscope eq LLMContextWindowExceedError --check mapped.zai_1261 eq LLMContextWindowExceedError \
    --check mapped.zai_glm eq LLMContextWindowExceedError --check mapped.deepinfra eq LLMContextWindowExceedError \
    --check mapped.workers_ai eq LLMContextWindowExceedError --check mapped.bedrock_nova eq LLMContextWindowExceedError
  ```
  Expected: every wording is `LLMContextWindowExceedError`, so the agent asks its condenser to condense (`S01.context-overflow`). Known failure (reproduced 2026-12-12, [#7480](https://github.com/OpenHands/software-agent-sdk/issues/7480)): only OpenAI's is; the other six (`Range of input length should be [1, 129024]`, `Prompt exceeds max length`, `tokens in request more than max tokens allowed`, `Requested input length 600010 exceeds maximum input length 131071`, `AiError: Ai: The estimated number of input and maximum output tokens (900047) exceeded this model context window limit (32000).`, `Input Tokens Exceeded: Number of input tokens exceeds maximum length.`) are `LLMBadRequestError`: LiteLLM raises a plain `BadRequestError` for them and no entry of `LONG_PROMPT_PATTERNS` (`openhands/sdk/llm/exceptions/classifier.py`) matches.
- **Prompt caching (`S02.prompt-caching`).** An Anthropic model whose first request is rejected as too small to cache.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/llm_calls --arg cache-too-small \
    --check caching_active eq true --check text eq uncached --check requests eq 2 \
    --check cache_markers.0 eq 2 --check cache_markers.1 eq 0 --check caching_off_markers eq 0
  ```
- **A side question between normal turns (`S02.prompt-caching`).** An Anthropic conversation writes a file and gets another user message with a configured suffix. Call `ask_agent` before running that pending turn. Compare the four requests received by the provider, including the tool definitions, system prompt, thinking settings, and message blocks through each prior breakpoint.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/ask_agent_cache \
    --check file_written eq true --check answer eq "The side answer." \
    --check changed_prefix_fields len-eq 0 --check missing_trailing_breakpoint len-eq 0 \
    --check user_prefix_replayed eq true --check tool_prefix_replayed eq true \
    --check ask_preserves_continued_prefix eq true --check question_in_ask_tail eq true \
    --check side_exchange_in_continuation eq false
  ```
- **Token counting, the context-window guard and the default output budget (`S02.token-count`, `S02.context-window-guard`).**
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/llm_calls --arg token-count --check plain gt 5 --check with_tools gt 100 --check longer gt 200
  control-sdk program S02/llm_calls --arg context-guard \
    --check short_window_error eq LLMContextWindowTooSmallError --check configured_max_output missing \
    --check fallback_max_output eq 16384 \
    --check advertised_64000.advertised eq 64000 --check advertised_64000.configured missing \
    --check advertised_64000.effective eq 16384 --check advertised_64000.sent eq 16384 \
    --check advertised_8192.effective eq 8192 --check advertised_8192.sent eq 8192 \
    --check explicit_32000.effective eq 32000 --check explicit_32000.sent eq 32000
  control-sdk program S02/llm_calls --arg context-guard --env ALLOW_SHORT_CONTEXT_WINDOWS=true \
    --check short_window_error missing
  ```
  `max_input_tokens=1000` is refused unless `ALLOW_SHORT_CONTEXT_WINDOWS` is set. Three models registered with LiteLLM and no `max_output_tokens` on the `LLM`: one with only `max_tokens=200000` and one advertising `max_output_tokens=64000` both resolve to 16384, one advertising 8192 to 8192, and that is the `max_completion_tokens` the request carries; `max_output_tokens=32000` on the 64000 model is sent as 32000.
- **Messages from saved events (`S02.message-formatting`).** A scripted conversation's saved event files, reloaded and formatted for each payload shape.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  CID=$(control-sdk conversation new --script S01/echo_parallel_finish.json --field id)
  control-sdk conversation send "$CID" --text "Write greeting.txt" --run --check execution_status eq finished
  control-sdk program S02/format_messages --arg "$CID" \
    --check event_files eq 10 --check chat_roles.0 eq system --check chat_has_tool_messages eq true \
    --check chat_list_content eq true --check string_content_text_turns eq true --check string_content_image_turn eq list \
    --check vision_image_sent eq true --check no_vision_image_sent eq false \
    --check anthropic_cache_markers eq 2 --check openai_cache_markers eq 0 \
    --check responses_instructions eq true --check responses_item_types contains function_call_output
  ```
  `force_string_serializer=True` turns every text turn into a plain string but keeps the list form for the turn with an image (a string would drop it).
- **Inline images (`S02.image-inline`).** An image URL served by the local endpoint, with `inline_image_urls=True` and `False`; private hosts are refused unless `OH_INLINE_IMAGE_ALLOW_PRIVATE_HOSTS=1`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/llm_calls --arg inline-image --env OH_INLINE_IMAGE_ALLOW_PRIVATE_HOSTS=1 \
    --check inline.image_urls.0 matches '^data:image/png' --check inline.image_urls.0 contains base64 --check as_url.image_urls.0 matches '^http://'
  control-sdk program S02/llm_calls --arg inline-image \
    --check inline.error missing --check inline.image_urls.0 matches '^http://'
  ```
- **An image the model cannot see is refused before the request (`S02.image-request-guard`).** A user message with an image, sent through all four call forms to `openai/gpt-3.5-turbo` (no vision) and to `openai/gpt-4o-mini` with `disable_vision=True`; then the same image in an older user turn; then the controls.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/llm_calls --arg image-guard \
    --check unsupported.vision_active eq false --check unsupported.errors.completion eq LLMBadRequestError \
    --check unsupported.errors.acompletion eq LLMBadRequestError --check unsupported.errors.responses eq LLMBadRequestError \
    --check unsupported.errors.aresponses eq LLMBadRequestError --check unsupported.requests eq 0 \
    --check unsupported.message contains "Image-bearing request cannot be sent" \
    --check unsupported.token_count gt 0 --check unsupported.formatted_messages eq 2 \
    --check disabled.vision_active eq false --check disabled.errors.completion eq LLMBadRequestError \
    --check disabled.errors.aresponses eq LLMBadRequestError --check disabled.requests eq 0 --check disabled.token_count gt 0 \
    --check older_image.error missing --check older_image.requests eq 1 --check older_image.image_parts_sent eq 0 \
    --check override.vision_active eq true --check override.error missing --check override.requests eq 1 \
    --check override.image_parts_sent gt 0 --check vision_model.requests eq 1 --check vision_model.image_parts_sent gt 0
  ```
  The endpoint receives nothing for the eight refused calls, while token counting and formatting of the same messages still work. With `capability_overrides={"supports_vision": True}` the same model sends the image, as a vision model does.
- **An image the native DeepSeek adapter drops (`S02.image-adapter-loss`).** `deepseek/deepseek-v4.1-flash` (vision-capable, so the guard above lets it through) with `num_retries=3` and zero waits: an image in the user message, then an image in a tool result.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/llm_calls --arg image-adapter-loss \
    --check user_image.vision_active eq true --check user_image.delivered_or_refused_once eq true \
    --check user_image.error eq LLMBadRequestError --check user_image.retries eq 0 --check user_image.requests eq 0 \
    --check tool_image.delivered_or_refused_once eq true \
    --check tool_image.error eq LLMBadRequestError --check tool_image.retries eq 0 --check tool_image.requests eq 0
  ```
  Expected: with the installed LiteLLM (1.108.3) the adapter drops both images, so each call is refused once as `LLMBadRequestError` and the endpoint receives nothing; the refusal is not retried, also when LiteLLM wraps it as a provider error, while a provider failure on a request whose images were all delivered keeps its usual mapping and retries.
- **The completion-log flag and the removed `log_completions` key (`S02.log-completions`).**
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/llm_calls --arg log-alias \
    --check default.to_file eq false --check default.dump_legacy eq false \
    --check new_name.to_file eq true --check new_name.dump_legacy eq false \
    --check legacy.error missing --check legacy.to_file eq true --check legacy.dump_legacy eq false \
    --check both_new_wins.to_file eq false
  ```
  `LLM(log_completions=True)` from an old payload turns on `log_completions_to_file`; a dump carries only the new key; when both are given the new key wins.
- **Serialization and env loading (`S02.serialization`).**
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/llm_calls --arg serialization \
    --env LLM_MODEL=openai/gpt-4o-mini --env LLM_API_KEY=sk-env --env LLM_NUM_RETRIES=2 \
    --env LLM_TEMPERATURE=0.25 --env LLM_NATIVE_TOOL_CALLING=false \
    --check api_key_dumped eq "**********" --check secret_in_json eq false --check exposed_key eq true \
    --check roundtrip_model eq openai/gpt-4o-mini --check roundtrip_temperature eq 0.2 \
    --check copy_temperature eq 0.7 --check copy_keeps_model eq true --check copy_keeps_key eq true \
    --check env.model eq openai/gpt-4o-mini --check env.num_retries eq 2 --check env.temperature eq 0.25 \
    --check env.native_tool_calling eq false --check env.key_set eq true
  ```
- **Conversation stats (`S02.conversation-stats`, `S02.metrics`).** A persisted priced conversation, a second LLM added to `conversation.llm_registry` after the run (as example 21 does), then a resume.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/conversation_stats \
    --check first_run.usage_ids contains secondary --check first_run.agent_cost eq 0.28 \
    --check first_run.secondary_cost eq 0.14 --check first_run.combined_cost eq 0.42 \
    --check first_run.combined_prompt_tokens eq 300 \
    --check resumed.restored_agent_cost eq 0.28 --check resumed.agent_cost_after eq 0.42 \
    --check resumed.agent_calls_after eq 3 --check resumed.status eq finished
  ```
- **The currency of a conversation's cost (`S02.cost-currency`, `S02.conversation-stats`, `S02.metrics`).** `programs/S02/cost_currency.py`: a persisted conversation whose agent is a priced `openai/gpt-4o-mini` runs two calls against the local endpoint, and a second conversation sends nothing; the first is reopened from disk and runs one more call. Then its `base_state.json` is rewritten without any `cost_by_currency` (the shape of a store saved before the field) and reopened. Last, `Metrics` on their own: 0.1 in USD and 2.0 in EUR merged into one, and a diff after 0.5 more EUR.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/cost_currency \
    --check run.cost eq 0.28 --check run.cost_by_currency.USD eq 0.28 --check run.cost_by_currency len-eq 1 \
    --check run.currency eq USD --check run.agent_get_cost_by_currency.USD eq 0.28 --check run.agent_snapshot_currency eq USD \
    --check nothing_spent.cost_by_currency len-eq 0 --check nothing_spent.currency eq USD \
    --check reopened.cost_by_currency.USD eq 0.28 --check resumed.cost_by_currency.USD eq 0.42 --check resumed.currency eq USD \
    --check saved_split.USD eq 0.42 \
    --check older_store.cost eq 0.42 --check older_store.cost_by_currency.USD eq 0.42 --check older_store.currency eq USD \
    --check metrics.usd_currency eq USD --check metrics.eur_currency eq EUR \
    --check metrics.merged_cost_by_currency.USD eq 0.1 --check metrics.merged_cost_by_currency.EUR eq 2 \
    --check metrics.merged_currency missing --check metrics.merged_get.EUR eq 2 \
    --check metrics.diff_cost_by_currency.EUR eq 0.5 --check metrics.diff_cost_by_currency len-eq 1 --check metrics.diff_currency eq EUR
  ```
  The SDK's own prices are dollars, so a priced conversation's split is `{"USD": ...}` beside the same `accumulated_cost`, also in `get()` and snapshots; it is saved in `base_state.json` and comes back on reopen; a store without the field reads as dollars. Costs in two currencies stay apart (`accumulated_cost` 2.1 has no unit then, and `currency` is `None`). A conversation mixing an ACP agent's euros with dollars is `S21.usage-cost`.
- **Sub-agent usage rolled up under one model name (`S02.combined-metrics-model`).** Two persisted priced parents (`openai/gpt-4o-mini`) with the task tool each delegate once: `kin` runs on the parent's LLM copy, `outsider` on `openai/gpt-4o`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S02/subagent_rollup \
    --check same.status eq finished --check same.task.model_name eq openai/gpt-4o-mini \
    --check same.task.usage_model eq openai/gpt-4o-mini --check same.task.cost eq 0.14 \
    --check same.combined.model_name eq openai/gpt-4o-mini --check same.combined.usage_model eq openai/gpt-4o-mini \
    --check same.combined.cost eq 0.42 --check same.combined.calls eq 3 \
    --check mixed.status eq finished --check mixed.task.model_name eq openai/gpt-4o \
    --check mixed.combined.model_name eq default --check mixed.combined.usage_model eq default \
    --check mixed.combined.cost eq 0.42 --check mixed.combined.call_models len-eq 2
  ```
  This recipe uses no fallback, so it passes. Known failure (reproduced 2026-12-27, [#7778](https://github.com/OpenHands/software-agent-sdk/issues/7778), fix proposed in #7779): with a fallback serving some or all of a role's calls, the total keeps the first LLM's name; the issue carries the scripted reproduction.
- **The same calls, live (`S02.completion`, `S02.streaming`, `S02.metrics`, `S02.api-mode`).**
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --llm deepseek-flash --field run)
  control-sdk program S02/live_llm \
    --check completion_text ne "" --check streamed_text ne "" --check stream_chunks gt 1 \
    --check generate_text ne "" --check calls_recorded eq 2 --check prompt_tokens gt 0 --check latencies eq 2
  CID=$(control-sdk conversation new --field id)
  control-sdk conversation send "$CID" --run \
    --text "Use the terminal to run: echo live-ok > live.txt. Then finish." \
    --check execution_status eq finished
  control-sdk exec --expect-output live-ok -- cat live.txt
  ```
- **Examples 13, 21, 29 and 36 (`S02.metrics`, `S02.conversation-stats`, `S02.streaming`, `S02.message-formatting`).** Live.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --llm deepseek-flash --field run)
  control-sdk exec --model-env --expect-output EXAMPLE_COST -- python examples/01_standalone_sdk/13_get_llm_metrics.py
  control-sdk exec --model-env --expect-output demo-secondary -- python examples/01_standalone_sdk/21_generate_extraneous_conversation_costs.py
  control-sdk exec --model-env --expect-output EXAMPLE_COST -- python examples/01_standalone_sdk/29_llm_streaming.py
  control-sdk exec --model-env -- python examples/01_standalone_sdk/36_event_json_to_openai_messages.py
  ```
- **API compliance of a real provider (`S02.error-mapping`).** Live. The eight malformed-history patterns of `tests/integration/tests/a*.py`, sent to the run's model with the compliance tests' own classes (their runner, `run_compliance.py`, knows only the All-Hands proxy models, and `run_infer.py` does not load `a*` tests).
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --llm deepseek-flash --field run)
  control-sdk program S02/api_compliance \
    --check patterns len-eq 8 --check rejections_typed eq true \
    --check results.unmatched_tool_use.error_type eq LLMMalformedConversationHistoryError \
    --check results.unmatched_tool_result.error_type eq LLMMalformedConversationHistoryError \
    --check results.duplicate_tool_call_id.error_type eq LLMMalformedConversationHistoryError \
    --check results.parallel_wrong_order.error_type eq LLMMalformedConversationHistoryError
  ```
  Expected: DeepSeek rejects all eight, each as `LLMMalformedConversationHistoryError`, including the three whose provider message is "Messages with role 'tool' must be a response to a preceding message with 'tool_calls'" (unmatched tool result, duplicate id, parallel results in the wrong order).
- **Examples 22 and 23 and the thinking-block condenser test (`S02.anthropic-thinking`, `S02.responses-reasoning`), blocked.** Example 22 and `c01_thinking_block_condenser` need an Anthropic extended-thinking model and key; example 23 hardcodes `openhands/gpt-5-mini-2025-08-07` and needs an OpenHands provider key. The run's DeepSeek key reaches neither.

## Gotchas

- `22_anthropic_thinking.py` asserts `LLM_MODEL` is set and only shows thinking blocks on an Anthropic model; `23_responses_reasoning.py` ignores `LLM_MODEL` and hardcodes `openhands/gpt-5-mini-2025-08-07`, so it needs a key valid for the OpenHands provider (it also accepts `OPENAI_API_KEY`).
- `36_event_json_to_openai_messages.py` sets `LOG_JSON`, `LOG_TO_FILE`, `LOG_DIR`, `LOG_LEVEL` via `os.environ.setdefault` and writes `.conversations/` and a log dir in the repo root.
- `reasoning_effort` defaults to `high`, which costs extra tokens on reasoning models; set `"none"` or `None` to avoid it.
- `stream=True` without any `on_token` callback silently falls back to a non-streamed result; streaming does not show until a callback is wired (per call or `Conversation(token_callbacks=...)`).
- `ALLOW_SHORT_CONTEXT_WINDOWS` must be set for small local models or `LLM` construction fails with `LLMContextWindowTooSmallError`.
- `num_retries=5` with `retry_min_wait=8` and `retry_max_wait=64` means a dead endpoint can block for minutes before raising; lower them in tests.
- `LLM.load_from_env` has no general unit test; the only test covers the subscription rehydration case.
- Cost is 0 and LiteLLM warns `Cost calculation failed` for models it has no pricing for (seen in test output); set `input_cost_per_token`/`output_cost_per_token` for proxies.
- A streamed OpenRouter `reasoning_details` delta survives LiteLLM's stream parsing only beside OpenRouter's `reasoning` key, as OpenRouter sends it; a delta carrying `reasoning_details` alone (or with only `role`/`content`) is dropped before the SDK merges blocks, so a local endpoint must send both (`S02.chat-replay-route`). The route fingerprint covers provider, model and base URL only: `capability_overrides` and other fields do not change it.
- `openrouter_site_url`/`openrouter_app_name` have defaults, so `HTTP-Referer` and `X-Title` headers go to every provider, not only OpenRouter.
- `num_retries` is the total number of attempts, not extra retries; the temperature bump on an empty response applies only when the temperature is exactly 0.
- LiteLLM picks the exception class from the error body's `type`, not only the HTTP status: a 503 or 401 whose body says `invalid_request_error` surfaces as a bad-request error. Fake servers must set a type that matches the status.
- `TestLLM` skips the response validation that decides a choice is content-free; a scripted empty reply is returned to the agent as it is. Prove `S02.no-response-retry` with a real `LLM` against the local endpoint.
- The image guard looks only at the latest user message. Images in older turns or in tool results never raise; for a model without vision they are dropped from the request.
- The output budget default (at most 16384) applies to every model, so a model that advertises 64000 output tokens still gets 16384 per request until `max_output_tokens` is set.
- Inline images from `localhost`/private addresses are refused unless `OH_INLINE_IMAGE_ALLOW_PRIVATE_HOSTS=1`; `force_string_serializer` keeps the list form for turns that carry an image.
- For `zai/` models `max_output_tokens` is sent as `max_completion_tokens`, which LiteLLM's zai provider does not accept: with the default `drop_params=True` the request carries no output limit, and with `drop_params=False` every call fails with `LLMBadRequestError` (`UnsupportedParamsError: zai does not support parameters: ['max_completion_tokens']`) before anything is sent; `openai/` models send `max_completion_tokens` ([#7118](https://github.com/OpenHands/software-agent-sdk/issues/7118), `S02.completion`).
