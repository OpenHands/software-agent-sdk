# Observability, tracing and logging

A Python program gets OpenTelemetry traces of its conversations by setting environment variables before it imports the SDK: `LMNR_PROJECT_API_KEY` sends them to Laminar, and `OTEL_ENDPOINT`, `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` or `OTEL_EXPORTER_OTLP_ENDPOINT` send them to any OTLP collector through Laminar's exporter. With none of these set (and no user-side `Laminar.initialize()`), every `@observe` decorator is a pass-through and `lmnr` is not even imported. When enabled, each `Conversation` owns a long-lived root span named `conversation` whose trace session id is the conversation id, with `user_id`, `observability_metadata` (also as span attributes), `observability_tags`, `conversation.tags.*` attributes and an optional named child span; `conversation.send_message` / `run` / `arun`, `agent.step`, tool calls (one TOOL span per call with `tool_call_id` metadata), MCP calls, condenser and hook calls, and LLM calls (an `LLM` span carrying the request and response messages, token totals, cost and cache buckets) nest under it, across threads and parallel tool workers. Sub-agent conversations start their own trace linked back to the parent. The `openhands.sdk.automation` helpers turn the generic `OPENHANDS_OBSERVABILITY_*` env vars an automation runner sets into `Conversation(...)` kwargs and HTTP headers. Separately, `get_logger(__name__)` returns standard loggers under a root configured on import from `LOG_*` env vars (Rich console, or JSON in CI or with `LOG_JSON`, optional rotating file), with LiteLLM, OpenAI, httpx and libtmux loggers quieted. With `OH_LLM_GATEWAY_ATTRIBUTION` set, LLM calls to an allowlisted OpenAI-compatible or native Anthropic Messages gateway carry the root conversation id and allowlisted conversation tags as `x-openhands-*` headers, so a gateway can attribute a whole delegation tree. Every failed attempt of an LLM call logs one `LLM request failed:` warning that says what failed and what the retry policy decided, without the provider's message. With `OPENHANDS_TRAJECTORY_SPOOL` naming a directory, every local conversation also records a durable trajectory journal there (one SQLite file per load of the conversation: its events, runs, tool calls and each model request and response, credentials left out), which `python -m openhands.sdk.trajectory export` turns into NDJSON rows. A journal deleted or replaced under a live conversation does not end its capture: the next write starts a new journal that records the loss as a `journal_lost` gap.

Source: `openhands-sdk/openhands/sdk/observability/`, `openhands-sdk/openhands/sdk/automation/`, `openhands-sdk/openhands/sdk/logger/`, `openhands-sdk/openhands/sdk/conversation/base.py`, `openhands-sdk/openhands/sdk/conversation/impl/local_conversation.py`, `openhands-sdk/openhands/sdk/agent/agent.py`, `openhands-sdk/openhands/sdk/agent/parallel_executor.py`, `openhands-sdk/openhands/sdk/llm/`, `openhands-sdk/openhands/sdk/trajectory/`

Needs: `llm`, `network`

Examples: `examples/01_standalone_sdk/27_observability_laminar.py`

## Sub-features

- `S20.enable-gate`: `should_enable_observability()` is true when any of `LMNR_PROJECT_API_KEY`, `OTEL_ENDPOINT`, `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, `OTEL_EXPORTER_OTLP_ENDPOINT` is set, or when the user already imported and initialized `lmnr`; the positive result is cached for the process. Unit: `tests/sdk/observability/test_laminar.py::test_should_enable_observability_returns_true_when_env_set`, `::test_should_enable_observability_returns_false_when_no_env`. Example: none. Real-LLM: none.
- `S20.lazy-import`: with observability off, decorated calls run unwrapped without importing `lmnr`; async functions keep their coroutine signature; a cold `import openhands.sdk` stays under 10 s (the guard against eager Laminar imports). Unit: `tests/sdk/observability/test_laminar.py::test_observe_preserves_async_signature`, `tests/sdk/test_import_performance.py`. Example: none. Real-LLM: none.
- `S20.laminar-init`: `maybe_init_laminar()` (run when `openhands.sdk.agent` is imported) calls `Laminar.initialize` once, passing `LMNR_BASE_URL` (unless empty), `LMNR_HTTP_PORT`/`LMNR_GRPC_PORT`, `LMNR_FORCE_HTTP` and `LMNR_INSTRUMENTS` (invalid names ignored with a warning), and skips when already initialized. Unit: `tests/sdk/observability/test_laminar.py::test_lmnr_base_url_passed_to_laminar`, `::test_lmnr_base_url_not_passed_when_empty`, `::test_maybe_init_laminar_skips_when_already_initialized`, `::test_lmnr_force_http_passed_to_laminar`, `::test_lmnr_instruments_passed_to_laminar`. Example: `examples/01_standalone_sdk/27_observability_laminar.py`. Real-LLM: none.
- `S20.otel-backend`: without `LMNR_PROJECT_API_KEY` but with an `OTEL_*` endpoint, Laminar initializes against the generic OTLP backend with browser-session, Patchright and Playwright instruments disabled. Unit: **none (untested)**. Example: none. Real-LLM: none.
- `S20.root-span`: each conversation starts a `conversation` root span (session id = conversation id, `user_id`, metadata, tags, attributes) that `@observe` methods re-attach in any thread or task, ends exactly once on `close()`, and does nothing when disabled; two concurrent conversations keep separate traces. Unit: `tests/sdk/observability/test_laminar.py` (`test_root_span_*`, `test_observe_calls_use_span_with_owner_root_span_*`, `test_two_concurrent_conversations_do_not_collide`), `tests/sdk/conversation/test_base_span_management.py`, `tests/sdk/conversation/local/test_span_double_ending.py`. Example: `examples/01_standalone_sdk/27_observability_laminar.py`. Real-LLM: none.
- `S20.conversation-args`: `Conversation(user_id=..., observability_metadata=..., observability_tags=..., observability_span_name=..., observability_parent_span_context=..., tags=...)` reach the root span: metadata and `conversation.tags.<key>` become attributes, a non-default span name becomes a child span, a parent context makes the trace a child of the caller's. Unit: `tests/sdk/conversation/test_base_span_management.py::test_base_conversation_passes_observability_metadata_and_tag_attributes`, `::test_base_conversation_uses_custom_observability_span_name_as_child_span`, `tests/sdk/conversation/test_conversation_factory.py::test_conversation_factory_forwards_local_observability_span_name`. Example: none. Real-LLM: none.
- `S20.env-conversation-defaults`: a local conversation also merges `OPENHANDS_OBSERVABILITY_METADATA` (JSON), uses `OPENHANDS_OBSERVABILITY_SPAN_NAME` when no span name is passed, and `OPENHANDS_OBSERVABILITY_PARENT_SPAN_CONTEXT` or `LMNR_SPAN_CONTEXT` as parent. Unit: **none (untested)** at the conversation level (the env readers are tested through `tests/sdk/test_automation_observability.py`). Example: none. Real-LLM: none.
- `S20.step-and-tool-spans`: `agent.step`/`agent.astep` spans contain one TOOL span per declared tool call, including rejected and cancelled calls, whose input is the action only and whose metadata carries `tool_call_id`. Unit: `tests/sdk/agent/test_tool_span_input.py`, `tests/sdk/agent/test_tool_span_tool_call_id_metadata.py`, `tests/sdk/observability/test_laminar.py::test_async_agent_and_conversation_paths_are_observed`. Example: none. Real-LLM: none.
- `S20.parallel-span-context`: parallel tool workers copy the context so their spans nest under the dispatcher, with and without `lmnr`, and overlapping tasks get fresh contexts. Unit: `tests/sdk/agent/test_parallel_tool_span_context.py`. Example: none. Real-LLM: none.
- `S20.llm-span`: each LLM call opens a current `LLM` span named `llm.<model>` that records the authoritative proxy cost (matching `Metrics`, which keeps it as US dollars in `cost_by_currency`), cache read and write buckets, closes on error and does not leak across retries. Unit: `tests/sdk/llm/test_llm_span_cost.py`. Example: none. Real-LLM: none.
- `S20.llm-span-content`: with tracing on, and whether or not completion logging (`log_completions_to_file`) is, each `llm.<model>` span carries the request messages as `gen_ai.input.messages` and the reply as `gen_ai.output.messages` (JSON arrays, repeated as `lmnr.span.input`/`lmnr.span.output`) and the token totals `gen_ai.usage.input_tokens`/`gen_ai.usage.output_tokens`; that copy leaves out reasoning (`reasoning_content`, thinking blocks, reasoning items) and has credential-like entries replaced by `<redacted>`. Unit: `tests/sdk/llm/test_llm_span_content.py`, `tests/sdk/llm/test_log_completions_tracing_independence.py`. Example: none. Real-LLM: none.
- `S20.utility-operation-metadata`: side utilities (title generation and similar) mark their LLM spans with `openhands.operation` metadata (`OPERATION_METADATA_KEY`). Unit: `tests/sdk/conversation/test_utility_llm_span_metadata.py`. Example: none. Real-LLM: none.
- `S20.delegate-trace`: `detached_delegate_context()` makes a sub-agent conversation start a new trace instead of joining the parent's `task` span, yields `delegate.parent_trace_id`, `delegate.parent_span_id` and `tool_call_id`, restores the ambient span afterwards, and is a no-op when disabled. Unit: `tests/sdk/observability/test_laminar.py` (`test_detached_delegate_context_*`), `tests/tools/task/test_task_manager.py::TestTaskManager::test_delegate_metadata_includes_parent_span_link`. Example: none. Real-LLM: none.
- `S20.external-entry`: `init_laminar_for_external()` initializes Laminar and returns the current span context for a webhook-style caller to pass on. Unit: **none (untested)**. Example: none. Real-LLM: none.
- `S20.automation-context`: `automation_observability_context()` collects `OPENHANDS_OBSERVABILITY_METADATA`, `_TAGS` (comma list, deduplicated), `_SPAN_NAME` and `_PARENT_SPAN_CONTEXT` and merges caller additions. Unit: `tests/sdk/test_automation_observability.py::test_automation_observability_context_collects_generic_env`. Example: none. Real-LLM: none.
- `S20.automation-kwargs`: `automation_conversation_kwargs()` returns `Conversation(...)` kwargs with product `tags` built from `automation.*` metadata and the observability fields; an explicit span name overrides the env one. Unit: `tests/sdk/test_automation_observability.py::test_automation_conversation_tags_from_metadata`, `::test_automation_conversation_kwargs_include_product_and_observability_tags`, `::test_automation_conversation_kwargs_uses_env_span_name`, `::test_automation_conversation_kwargs_explicit_span_name_overrides_env`. Example: none. Real-LLM: none.
- `S20.automation-headers`: `automation_observability_headers()` / `observability_headers_from_env()` build `X-OpenHands-Observability-Metadata`, `-Tags`, `-Span-Name`, `-Parent-Span-Context` plus OTel propagation headers for direct agent-server calls; remote workspaces and remote conversations send them. Unit: `tests/sdk/test_automation_observability.py::test_automation_observability_headers_for_direct_api_calls`, `tests/sdk/workspace/remote/test_remote_workspace_mixin.py::test_headers_property_includes_observability_context`, `tests/sdk/workspace/remote/test_remote_workspace.py::test_send_completion_callback_includes_observability_headers`, `tests/sdk/conversation/remote/test_remote_conversation.py` (`-k observability`). Example: none. Real-LLM: none.
- `S20.get-env`: observability reads env vars straight from `os.environ`, never through python-dotenv's `find_dotenv()`. Unit: `tests/sdk/observability/test_utils.py`. Example: none. Real-LLM: none.
- `S20.logger-quiet-thirdparty`: importing the SDK sets LiteLLM and OpenAI loggers to ERROR (DEBUG only after a confirmed `DEBUG_LLM`), and httpx, httpcore and libtmux to WARNING, so LiteLLM INFO lines do not show. Unit: `tests/sdk/logger/test_litellm_log_suppression.py`. Example: none. Real-LLM: none.
- `S20.logger-config`: `get_logger(name)` returns a propagating stdlib logger; `setup_logging(...)` (auto-run on import unless `LOG_AUTO_CONFIG=false`) honors `LOG_LEVEL`, `DEBUG`, `LOG_JSON`, `CI`/`GITHUB_ACTIONS` (JSON console), `LOG_RICH_TRACEBACKS`, and `LOG_TO_FILE` with `LOG_DIR`, `LOG_ROTATE_WHEN`, `LOG_BACKUP_COUNT` (`<LOG_DIR>/app.log`), and does not add a second stream handler. Unit: **none (untested)**. Example: none. Real-LLM: none.
- `S20.llm-retry-log`: each failed LLM attempt logs one WARNING `LLM request failed: exception_type=<module.Class> status_code=<int or None> attempt=N max_attempts=M retry_eligible=<bool> will_retry=<bool>`, for retried, exhausted and non-retryable failures alike; the line never carries the exception message, so a provider error body (and any credential in it) stays out of the logs. Unit: `tests/sdk/llm/test_retry_diagnostics.py` (`test_failure_logging_explains_retry_decision`, `test_failure_logging_handles_optional_status_safely`, `test_async_retry_logs_failure_and_preserves_success`, `test_long_retry_after_logs_no_retry`). Example: none. Real-LLM: none.
- `S20.gateway-attribution`: with `OH_LLM_GATEWAY_ATTRIBUTION` set in the process to a JSON object mapping gateway base URLs to allowed tag keys (`{"https://gateway.example/v1": ["ticket", "team"]}`), every LLM call whose provider is `openai`, `openai_like`, `litellm_proxy` or `anthropic` (native Messages, `<base_url>/v1/messages`) and whose `base_url` matches an allowlisted base (scheme, host, port and path) sends `x-openhands-root-session-id: <root conversation id>` and one `x-openhands-tag-<key>` per conversation tag whose key is allowlisted (values with control characters are dropped); a sub-agent started by the task tool sends the root's id and the root's tags, while each conversation keeps its own `x-litellm-session-id`. Nothing is sent when the variable is unset, the base URL is not listed, the provider is another one, or the value is invalid (a warning `Ignoring invalid OH_LLM_GATEWAY_ATTRIBUTION configuration`, then ignored). Unit: `tests/tools/task/test_gateway_attribution.py` (`test_nested_profiles_gateway_headers`, `test_gateway_attribution_reserved_profile_headers`, `test_native_anthropic_messages_gateway_headers`). Example: none. Real-LLM: none. The agent-server twin is `F32.gateway-attribution`.
- `S20.rolling-log-view`: `rolling_log_view(logger, max_lines=...)` shows a live last-N-lines panel on a TTY, plain lines in CI, and one buffered JSON record on exit in JSON mode. Unit: **none (untested)**. Example: none. Real-LLM: none.
- `S20.trajectory-capture`: capture is on only when `OPENHANDS_TRAJECTORY_SPOOL` names a directory (never on Windows); without it nothing is created. Each load of a local conversation writes one journal, `<spool>/<conversation_hex>/<capture_hex>.sqlite3`, whose rows are numbered `seq` 1, 2, 3 … without gaps (`v: 1`): `capture_start` (`conversation_id`, `capture_id`, `sdk_version`, `reason: new`), one `event` row per persisted event (row id `event:<event_id>`, body stored once as a `{"$payload": <sha256>}` reference into `payloads`), `run_start`/`run_end` (`status` = the conversation's execution status) around each `run()`, `tool_start`/`tool_result` per tool call (the `finish` tool included) carrying the run's `run_id`, and `capture_end` when the conversation closes. Recording never raises into the agent. Unit: `tests/sdk/trajectory/test_capture.py::test_records_a_conversation`, `::test_capture_off_changes_nothing`, `::test_unset_spool_opens_nothing`, `::test_hook_failure_leaves_the_agent_alone`. Example: none. Real-LLM: none.
- `S20.trajectory-resume`: reopening a conversation that already has events (a new `Conversation` with the same id) starts a new capture in a second journal whose `capture_start.reason` is `resume` and which holds only that load's rows; the closed journal is never written again. A journal left without `capture_end` (a killed process) is reopened instead and gets `capture_gap{kind: "unclean_reopen"}`. Unit: `tests/sdk/trajectory/test_capture.py::test_resume_starts_a_new_capture`, `::test_reopen_after_kill_marks_the_crash`. Example: none. Real-LLM: none.
- `S20.trajectory-journal-lost`: before each write the writer checks that its path still names the journal it opened. If the journal was deleted, replaced or set aside while the conversation is loaded, capture goes on in a new journal (a new `capture_id`, `seq` from 1) whose first rows are `capture_start` and `capture_gap{kind: "journal_lost", lost_capture_id: <the lost capture hex>}`, followed by the rows written after the loss (rows already in the lost journal are not recovered); the lost journal's `*.lock` is deleted and an ERROR `Trajectory journal <path> was removed or replaced; capture goes on in <path>` is logged. A journal deleted between two loads whose `*.lock` is left behind is reported the same way by the next load, once (the lock is deleted with it). Unit: `tests/sdk/trajectory/test_capture.py::test_writer_goes_on_in_a_new_capture_when_its_journal_is_removed`, `::test_journal_removed_between_loads_is_reported_once`. Example: none. Real-LLM: none. The agent-server twin is `F32.trajectory-journal-lost`.
- `S20.trajectory-model-calls`: every call of a real `LLM` (through LiteLLM) records `attempt_start` (`attempt_id`, `request_id`, `attempt`, `usage_id`, `adapter` `chat`/`responses`/`decision`, `params`, `tools`, `input`, and `omitted_params` naming the transport fields left out, `api_key` among them) and `attempt_end` (`status`, normalized `usage`, `cost`, `cost_source`); the API key never appears in the journal. `TestLLM` bypasses LiteLLM and records no attempt rows. Unit: `tests/sdk/trajectory/test_capture.py::test_records_a_conversation`, `::test_retry_and_stream_are_recorded`. Example: none. Real-LLM: none.
- `S20.trajectory-export`: `python -m openhands.sdk.trajectory export <journal.sqlite3> [-o rows.ndjson]` writes the journal's rows as NDJSON (to stdout without `-o`, the same bytes), one JSON object per line; a path that is not a journal exits 2 with `No journal at <path>`; an `-o` that is the journal itself, or a symlink or hard link to it, is refused and the journal is left byte-for-byte unchanged (known failure #7517: the CLI truncates the journal to 0 bytes, then exits 2 with `no such table: rows`). Unit: `tests/sdk/trajectory/test_export.py`. Example: none. Real-LLM: none.

## How to get to it (agent POV)

- Env vars, set before `import openhands.sdk`: `LMNR_PROJECT_API_KEY`, `LMNR_BASE_URL`, `LMNR_HTTP_PORT`, `LMNR_GRPC_PORT`, `LMNR_FORCE_HTTP`, `LMNR_INSTRUMENTS`, `LMNR_SPAN_CONTEXT`; `OTEL_ENDPOINT`, `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_TRACES_HEADERS`, `OTEL_EXPORTER_OTLP_TRACES_PROTOCOL`, `OTEL_EXPORTER`. Covers `S20.enable-gate`, `S20.laminar-init`, `S20.otel-backend`.
- `Conversation(..., user_id=..., tags={...}, observability_metadata={...}, observability_tags=[...], observability_span_name="...", observability_parent_span_context="...")` (`S20.root-span`, `S20.conversation-args`).
- `openhands.sdk.observability`: `observe(name=..., span_type="TOOL", ...)` to trace a user function, `maybe_init_laminar()`, `init_laminar_for_external()`, `OPERATION_METADATA_KEY`.
- `OPENHANDS_OBSERVABILITY_METADATA` (JSON object), `OPENHANDS_OBSERVABILITY_TAGS`, `OPENHANDS_OBSERVABILITY_SPAN_NAME`, `OPENHANDS_OBSERVABILITY_PARENT_SPAN_CONTEXT`, and `openhands.sdk.automation`: `automation_observability_context`, `automation_conversation_kwargs`, `automation_conversation_tags`, `automation_observability_headers` (`S20.automation-*`, `S20.env-conversation-defaults`).
- `openhands.sdk.logger` (also `openhands.sdk.get_logger`): `get_logger`, `setup_logging`, `rolling_log_view`; env `LOG_LEVEL`, `DEBUG`, `LOG_JSON`, `LOG_TO_FILE`, `LOG_DIR`, `LOG_ROTATE_WHEN`, `LOG_BACKUP_COUNT`, `LOG_RICH_TRACEBACKS`, `LOG_AUTO_CONFIG`, `DEBUG_LLM` (`S20.logger-*`, `S20.rolling-log-view`).
- `OH_LLM_GATEWAY_ATTRIBUTION` (JSON: gateway base URL -> list of lowercase alphanumeric tag keys) in the environment of the process that makes the LLM calls, with `Conversation(tags={...})` (`S20.gateway-attribution`).
- A `logging.Handler` on the root logger (or `openhands.sdk.llm.utils.retry_mixin`) receives the retry lines (`S20.llm-retry-log`).
- `OPENHANDS_TRAJECTORY_SPOOL=<dir>` (and optionally `OPENHANDS_TRAJECTORY_SPOOL_MAX_BYTES`) in the environment before a `Conversation` is created; `python -m openhands.sdk.trajectory export <journal> [-o out.ndjson]` to read a journal; the protocol is `openhands-sdk/openhands/sdk/trajectory/README.md` (`S20.trajectory-*`).

## Driving it

Preconditions:
- `uv sync --dev` has run (`lmnr` and the OpenTelemetry protobuf packages are core dependencies); `control-sdk` is on `PATH` (`export PATH="$PWD/.agents/skills/verify-sdk/scripts:$PATH"`). `sdk-map run` does both.
- `tmux` on `PATH`. No external service: traces go to a local OTLP/HTTP collector the program runs (`programs/S20/otlp.py`, decoding `ExportTraceServiceRequest`), and the program sets the endpoint variables before it imports the SDK, as a user's program must. The `model` mode borrows the scripted OpenAI-compatible endpoint from `programs/S18/servers.py`.
- Live bullets: `DEEPSEEK_API_KEY`; example 27 also needs `LMNR_PROJECT_API_KEY`.

- **Traces of a conversation, settings passed to `Conversation(...)` (`S20.enable-gate`, `S20.otel-backend`, `S20.root-span`, `S20.conversation-args`, `S20.step-and-tool-spans`, `S20.parallel-span-context`).** `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` points at the local collector (generic OTLP backend, no Laminar key); a scripted agent runs one terminal call, then two in parallel (`tool_concurrency_limit=2`), then finishes.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S20/traced_conversation --arg args \
    --check status eq finished --check enabled eq true --check otlp_posts ge 1 \
    --check summary.traces eq 1 --check root.found eq true --check root.is_trace_root eq true \
    --check root_user_id eq user-7 --check root_session_id_is_conversation eq true \
    --check root_attr_ticket eq OPS-1 --check root_meta_ticket eq OPS-1 --check root_tag_team eq infra \
    --check root_tags contains nightly --check root_tags contains verify \
    --check summary.names contains nightly-run --check summary.names contains conversation.send_message \
    --check summary.names contains conversation.run --check summary.names contains agent.step \
    --check steps eq 3 --check terminal_spans eq 3 --check tool_spans eq 4 \
    --check tool_call_ids contains call_1_0 --check tool_call_ids contains call_1_1 \
    --check terminal_input_is_action eq true --check tools_under_step eq true --check parallel_terminal_parents eq 2
  ```
  The collector's root span `conversation` carries the session id (the conversation id), `user_id`, the metadata both as span attributes (`ticket`, `attempt`) and as trace metadata, the observability tags and `conversation.tags.team`; the custom span name is a child span `nightly-run`. Every TOOL span (three `TerminalAction`, one `FinishAction`) sits under an `agent.step`, carries its `tool_call_id`, and the two parallel calls share their step's span as parent.
- **Settings from the environment, and an external caller's span (`S20.env-conversation-defaults`, `S20.external-entry`).** A webhook-style handler opens a span, `init_laminar_for_external()` returns its context, and the runner hands it over in `OPENHANDS_OBSERVABILITY_PARENT_SPAN_CONTEXT` together with `OPENHANDS_OBSERVABILITY_METADATA` and `OPENHANDS_OBSERVABILITY_SPAN_NAME`; the conversation gets no observability arguments.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S20/traced_conversation --arg env \
    --check status eq finished --check external_context eq true \
    --check root.found eq true --check root_has_parent eq true --check parent_trace_joined eq true \
    --check root_automation_id eq auto-9 --check summary.names contains env-span \
    --check summary.names contains webhook-handler
  ```
- **Self-hosted Laminar backend (`S20.laminar-init`, `S20.enable-gate`).** `LMNR_PROJECT_API_KEY` with `LMNR_BASE_URL`/`LMNR_HTTP_PORT` aimed at the local collector, `LMNR_FORCE_HTTP=true`, and `LMNR_INSTRUMENTS=litellm,not-an-instrument`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S20/traced_conversation --arg laminar \
    --check status eq finished --check otlp_posts ge 1 --check auth_header eq "Bearer lmnr-verify-key" \
    --check root.found eq true --check steps eq 3 \
    --check warnings contains "Ignoring invalid LMNR_INSTRUMENTS value 'not-an-instrument'"
  ```
  The spans arrive over HTTP at `<LMNR_BASE_URL>:<LMNR_HTTP_PORT>` with the project key as Bearer token; the bad instrument name is logged and ignored.
- **LLM spans and utility calls (`S20.llm-span`, `S20.utility-operation-metadata`).** The agent's LLM is a real `LLM` (through LiteLLM) against the local scripted endpoint, which answers like a LiteLLM proxy with `x-litellm-response-cost: 0.0125` and 40 cached prompt tokens; afterwards the program calls `generate_title()` and `ask_agent()`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S20/traced_conversation --arg model \
    --check status eq finished --check llm_spans eq 5 --check llm_under_step eq 3 --check llm_under_conversation eq 5 \
    --check llm_costs len-eq 1 --check llm_costs.0 eq 0.0125 --check llm_cache_read.0 eq 40 \
    --check metrics_cost eq 0.05 --check metrics_cost_by_currency.USD eq 0.05 --check metrics_currency eq USD \
    --check title eq "Scripted title" --check answer eq "Scripted answer" \
    --check title_operation contains title_generation --check ask_operation contains ask_agent
  ```
  One `llm.<model>` LLM span per call, each holding the proxy's cost (the same figure `Metrics` accumulates, in dollars: four agent-LLM calls, 0.05) and the cache-read bucket; the three agent calls nest under `agent.step`, the title and `ask_agent` calls under their own spans marked `openhands.operation`.
- **What an LLM span says about the call (`S20.llm-span-content`).** A real `LLM` (`openai/gpt-4o-mini`, completion logging left off) against `programs/S02/fake_provider.py`; the user message quotes `{"api_token": "tok-span-123"}` and the first reply carries `reasoning_content`. Every call reports 100 prompt and 20 completion tokens.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S20/traced_conversation --arg content \
    --check status eq finished --check llm_spans eq 3 --check content.completion_logging eq false \
    --check content.spans_with_input eq 3 --check content.spans_with_output eq 3 \
    --check content.first_input_roles.0 eq system --check content.first_input_roles.1 eq user \
    --check content.input_has_user_text eq true --check content.output_has_text eq true \
    --check content.output_has_tool_call eq true --check content.laminar_copy_matches eq true \
    --check content.spans_with_token_totals eq 3 --check content.input_tokens.0 eq 100 --check content.output_tokens.0 eq 20 \
    --check content.reasoning_in_llm_spans eq false --check content.credential_in_llm_spans eq false \
    --check content.credential_redacted eq true --check content.api_key_in_any_span eq false
  ```
  Each of the three `llm.<model>` spans has the messages sent, the reply (text and tool call) and both token totals. The reply's reasoning is in none of them, the quoted token reads `<redacted>`, and the LLM's API key is in no span at all. (`content.reasoning_elsewhere` and `content.credential_elsewhere` list the other spans of the trace that do hold them; see Gotchas.)
- **Sub-agent traces (`S20.delegate-trace`).** Inside a `task` TOOL span carrying a `tool_call_id`, a sub-agent conversation is created within `detached_delegate_context()`, as the task tool does.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S20/traced_conversation --arg delegate \
    --check status eq finished --check conversation_traces eq 2 \
    --check link_keys contains delegate.parent_trace_id --check link_keys contains delegate.parent_span_id \
    --check link_keys contains tool_call_id \
    --check delegate.task_span eq true --check delegate.child_new_trace eq true --check delegate.child_is_trace_root eq true \
    --check delegate.child_parent_trace_ok eq true --check delegate.child_tool_call_id eq call_task_1
  ```
- **Observability off (`S20.lazy-import`, `S20.enable-gate`, `S20.external-entry`).** No endpoint variables: the same conversation runs, nothing is exported, `lmnr` is never imported, and `init_laminar_for_external()` returns `None`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S20/traced_conversation --arg off \
    --check status eq finished --check enabled eq false --check lmnr_imported eq false \
    --check otlp_posts eq 0 --check root.found eq false --check external_context missing --check import_seconds lt 10
  ```
- **Automation helpers and headers (`S20.automation-context`, `S20.automation-kwargs`, `S20.automation-headers`, `S20.get-env`, `S20.enable-gate`).** The runner's `OPENHANDS_OBSERVABILITY_*` variables become `Conversation(...)` kwargs (used for a scripted conversation) and agent-server headers; a `RemoteWorkspace` aimed at a local capture server sends them on its command call and its completion callback.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S20/automation_env \
    --check context.observability_tags len-eq 3 --check context.observability_metadata.extra eq 1 \
    --check context.observability_span_name eq automation-run --check context.observability_parent_span_context eq parent-ctx-token \
    --check kwargs.tags.automationtrigger eq automation --check kwargs.tags.automationid eq auto-1 \
    --check kwargs.tags.automationrunid eq run-5 --check kwargs.tags.team eq infra \
    --check kwargs.observability_tags len-eq 2 --check kwargs.observability_span_name eq automation-run \
    --check explicit_span_name eq explicit-span \
    --check headers.X-OpenHands-Observability-Tags eq nightly,verify \
    --check headers.X-OpenHands-Observability-Span-Name eq automation-run \
    --check headers.X-OpenHands-Observability-Parent-Span-Context eq parent-ctx-token \
    --check conversation_tags.automationname eq Nightly --check conversation_tags.team eq infra \
    --check workspace_headers.x-openhands-observability-span-name eq automation-run \
    --check workspace_headers.x-openhands-observability-parent-span-context eq parent-ctx-token \
    --check workspace_headers.x-openhands-observability-metadata contains auto-1 \
    --check callback_headers.x-openhands-observability-span-name eq automation-run \
    --check exec_thread.value.0 eq automation-run --check exec_thread.error missing \
    --check gate.OTEL_ENDPOINT eq True --check gate.OTEL_EXPORTER_OTLP_TRACES_ENDPOINT eq True \
    --check gate.OTEL_EXPORTER_OTLP_ENDPOINT eq True
  ```
  Reading the variables from code `exec`'d in a thread works (no `find_dotenv()` stack walk). `dotenv_enables` reports `True`: the SDK itself never reads `.env`, but importing it imports LiteLLM, which loads `./.env` into `os.environ` (see Gotchas).
- **Logging configuration (`S20.logger-config`, `S20.logger-quiet-thirdparty`, `S20.rolling-log-view`).** Fresh processes with different `LOG_*` environments log through `get_logger`, a LiteLLM and an httpx logger, and a `rolling_log_view`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S20/logging_setup \
    --check default.handlers contains RichHandler --check default.console_has_info eq true --check default.console_json_records eq 0 \
    --check default.propagate eq true --check default.litellm_level eq ERROR --check default.openai_level eq ERROR \
    --check default.litellm_line_shown eq false --check default.httpx_line_shown eq false \
    --check default.rolling_buffer len-eq 2 --check default.rolling_buffer.1 eq roll-3 \
    --check json_file.handlers contains TimedRotatingFileHandler --check json_file.console_json_records ge 5 \
    --check json_file.rolling_snapshot_records eq 1 --check json_file.file_exists eq true \
    --check json_file.file_has_info eq true --check json_file.file_is_json eq true \
    --check plain_file.file_has_info eq true --check plain_file.file_is_json eq false \
    --check ci.handlers len-eq 1 --check ci.console_json_records ge 1 --check ci.rolling_snapshot_records eq 0 \
    --check debug.root_level eq DEBUG --check debug.console_has_debug eq true \
    --check warning_level.console_has_info eq false --check no_auto_config.handlers len-eq 0
  ```
  Default: a Rich console handler; `LOG_JSON=1` a JSON stream handler and, with `LOG_TO_FILE`, a JSON `<LOG_DIR>/app.log`; `CI=true` JSON on the console; `DEBUG=true` lowers the root to DEBUG; `LOG_AUTO_CONFIG=false` adds no handler. In JSON mode `rolling_log_view` emits one record with the header and the last N lines on exit.
- **Retry log lines (`S20.llm-retry-log`).** A real `LLM` against `programs/S02/fake_provider.py`, with a handler on the root logger; every error body carries the fake secret `sk-leak-RETRYLOG-7731`. A 503 then a reply (`num_retries=3`); a 400; a 429 that never clears (`num_retries=2`); and, on `hosted_vllm/`, an HTTP 200 whose body is not JSON, then a reply.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S20/retry_log \
    --check transient.lines eq 1 --check transient.levels.0 eq WARNING \
    --check transient.fields.0.exception_type eq litellm.exceptions.ServiceUnavailableError \
    --check transient.fields.0.status_code eq 503 --check transient.fields.0.attempt eq 1 \
    --check transient.fields.0.max_attempts eq 3 --check transient.fields.0.retry_eligible eq True \
    --check transient.fields.0.will_retry eq True \
    --check non_retryable.lines eq 1 --check non_retryable.fields.0.exception_type eq litellm.exceptions.BadRequestError \
    --check non_retryable.fields.0.retry_eligible eq False --check non_retryable.fields.0.will_retry eq False \
    --check exhausted.lines eq 2 --check exhausted.fields.0.will_retry eq True \
    --check exhausted.fields.1.attempt eq 2 --check exhausted.fields.1.retry_eligible eq True --check exhausted.fields.1.will_retry eq False \
    --check malformed_2xx.error missing --check malformed_2xx.fields.0.exception_type eq litellm.exceptions.APIError \
    --check malformed_2xx.fields.0.status_code eq 200 --check malformed_2xx.fields.0.will_retry eq True \
    --check marker_in_any_log eq false
  ```
  One line per failed attempt, naming the LiteLLM exception class with its module and the HTTP status; the last attempt of the exhausted call says it is eligible but will not retry. The fake secret is in no log record, exception text included.
- **Gateway attribution headers (`S20.gateway-attribution`).** A real `LLM` (`openai/gpt-4o-mini`) against `programs/S02/fake_provider.py`, which records each request's headers, runs a `Conversation(tags={"ticket": "DEMO-42", "team": "apps", "private": "excluded", "note": "bad\r\nX-Injected: yes"})`. `enabled` allowlists the endpoint for `ticket`, `team` and `note`, and the agent delegates once with the task tool to a sub-agent on a copy of its LLM (requests: parent, sub-agent, parent); `unset` has no variable; `other_base` allowlists only `<same host>/other/v1`; `invalid` lists an upper-case key; `provider` allowlists the endpoint but runs `hosted_vllm/gpt-4o-mini`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S20/gateway_attribution \
    --check enabled.status eq finished --check enabled.requests eq 3 \
    --check enabled.root_is_conversation.0 eq true --check enabled.root_is_conversation.1 eq true \
    --check enabled.root_is_conversation.2 eq true \
    --check enabled.session_is_conversation.0 eq true --check enabled.session_is_conversation.1 eq false \
    --check enabled.has_session.1 eq true \
    --check enabled.tags.0.ticket eq DEMO-42 --check enabled.tags.0.team eq apps \
    --check enabled.tags.1.ticket eq DEMO-42 --check enabled.tags.1.team eq apps \
    --check enabled.tags.0 len-eq 2 --check enabled.tags.1 len-eq 2 --check enabled.injected eq false \
    --check unset.status eq finished --check unset.has_session.0 eq true \
    --check unset.has_root.0 eq false --check unset.tags.0 len-eq 0 \
    --check other_base.has_session.0 eq true --check other_base.has_root.0 eq false --check other_base.tags.0 len-eq 0 \
    --check invalid.has_root.0 eq false --check invalid.tags.0 len-eq 0 \
    --check invalid.warnings contains "Ignoring invalid OH_LLM_GATEWAY_ATTRIBUTION configuration" \
    --check provider.status eq finished --check provider.has_session.0 eq true --check provider.has_root.0 eq false
  ```
  Expected: with the endpoint allowlisted, all three requests carry the root conversation's id and `ticket`/`team`; the sub-agent's request has the root's id and tags but its own `x-litellm-session-id`. `private` (not allowlisted) and `note` (a value with CR/LF) are never sent, and no `X-Injected` header appears. In every other case the session header is still sent and no `x-openhands-*` attribution header is.
- **Live: a real model traced to the local collector (`S20.root-span`, `S20.llm-span`, `S20.llm-span-content`, `S20.step-and-tool-spans`).**
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --llm deepseek-flash --field run)
  control-sdk program S20/traced_conversation --arg live \
    --check status eq finished --check root.found eq true --check llm_spans ge 1 --check terminal_spans ge 1 \
    --check tools_under_step eq true \
    --check content.spans_with_input ge 1 --check content.spans_with_output ge 1 \
    --check content.spans_with_token_totals ge 1 --check content.first_input_roles.0 eq system
  ```
- **Trajectory journal of a conversation, resumed, read with the CLI (`S20.trajectory-capture`, `S20.trajectory-resume`, `S20.trajectory-export`).** A scripted conversation runs first without `OPENHANDS_TRAJECTORY_SPOOL`, then with it: one terminal call, then `finish`; the program closes it, reopens it by id for a second run, closes it again, and exports both journals with `python -m openhands.sdk.trajectory export`. A child process then runs another conversation and exits without closing it, and the program reopens that one.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S20/trajectory --arg scripted \
    --check off_spool_exists eq false --check status eq finished \
    --check journals_after_first eq 1 --check journal_name_is_hex eq true --check export_exit eq 0 \
    --check first.first eq capture_start --check first.reason eq new --check first.conversation_hex_ok eq true \
    --check first.last eq capture_end --check first.seq_contiguous eq true --check first.v1 eq true \
    --check first.kinds contains run_start --check first.kinds contains run_end \
    --check first.run_end_status eq '["finished"]' --check first.tool_names eq '["terminal", "finish"]' \
    --check first.tool_result_status eq '["completed", "completed"]' --check first.run_ids_on_tools eq true \
    --check first.event_row_ids_ok eq true --check first.event_bodies_resolved eq true \
    --check journals_after_resume eq 2 --check first_journal_unchanged eq true --check first_rows_after_resume eq 14 \
    --check resume.first eq capture_start --check resume.reason eq resume --check resume.last eq capture_end \
    --check resume.seq_contiguous eq true --check resume.run_end_status eq '["finished"]' \
    --check resume.tool_names eq '["finish"]' \
    --check crash_before_last eq run_end --check crash_journals_after_reopen eq 1 \
    --check crash_reopen_rows eq '["unclean_reopen", "capture_end"]' --check crash_seq_contiguous eq true \
    --check missing_exit eq 2 --check missing_says_no_journal eq true --check stdout_matches_file eq true
  ```
  Expected: nothing is created without the variable. With it, the first load's journal runs `capture_start` (`reason: new`) to `capture_end`, `seq` 1..14 without gaps, `event` rows with their bodies in `payloads`, `run_start`/`run_end` (`finished`), and a `tool_start`/`tool_result` pair for `terminal` and for `finish`. The resumed load writes a second journal (`reason: resume`) holding only its own run; the first journal still has 14 rows afterwards. The killed process's journal ends at `run_end`; reopening it appends `capture_gap` `unclean_reopen` to the same journal, and closing adds `capture_end`. The CLI's stdout and `-o` output are the same bytes, and a missing journal exits 2.
- **The export CLI pointed at its own journal (`S20.trajectory-export`).** A scripted conversation is captured and closed; each case copies its journal to a fresh `scratch.sqlite3` and runs `python -m openhands.sdk.trajectory export scratch.sqlite3 -o <out>` with `<out>` the journal itself, a symlink to it, a hard link to it, and a separate `out.ndjson`. Only disposable copies are touched.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S20/trajectory --arg alias \
    --check separate.exit eq 0 --check separate.rows ge 1 --check separate.journal_unchanged eq true \
    --check same.exit ne 0 --check same.journal_unchanged eq true \
    --check symlink.exit ne 0 --check symlink.journal_unchanged eq true \
    --check hardlink.exit ne 0 --check hardlink.journal_unchanged eq true
  ```
  Expected: a separate output gets the rows and leaves the journal alone; each alias is refused before anything is written, and the journal keeps its size and bytes. Known failure (reproduced 2026-12-14, [#7517](https://github.com/OpenHands/software-agent-sdk/issues/7517)): for all three aliases the CLI opens the output for writing before it reads, so the journal shrinks to 0 bytes (`size_after` 0) and the command then exits 2 with `Cannot read ...: no such table: rows`.
- **A journal deleted under its writer, and between loads (`S20.trajectory-journal-lost`).** A scripted conversation runs once with the spool set; the program deletes its journal files (`*.sqlite3`, `-wal`, `-shm`) while the conversation is still open, then sends a second message, runs and closes it. A second conversation runs and closes, its journal files are deleted with its `*.lock` left in place, and the program loads it twice (each load closed right away).
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S20/trajectory --arg lost \
    --check live_rows_before ge 1 --check live_status eq finished \
    --check live_journals eq 1 --check live_old_journal_exists eq false --check live_old_lock_exists eq false \
    --check live_new.0 eq capture_start --check live_new.1 eq capture_gap:journal_lost \
    --check live_new.-1 eq capture_end --check live_new contains run_end \
    --check live_new_seq_contiguous eq true --check live_capture_id_is_new eq true \
    --check live_lost_capture_id_is_old eq true \
    --check live_new_has_after eq true --check live_new_has_before eq false --check live_logged eq true \
    --check between_lock_left eq true \
    --check between_first_reload eq '["capture_start", "capture_gap:journal_lost", "capture_end"]' \
    --check between_lost_capture_id_is_old eq true \
    --check between_second_reload eq '["capture_start", "capture_end"]' --check between_lock_exists_after eq false
  ```
  Expected: after the deletion the next write lands in a new journal (the only one in the folder) that starts `capture_start` (its own `capture_id`), `capture_gap` `journal_lost` naming the deleted capture, then the second message's rows through `run_end` and `capture_end`, `seq` contiguous from 1; the first message is not in it, the deleted journal's lock is gone, and the ERROR `... was removed or replaced; capture goes on in ...` was logged. The journal deleted between loads is reported by the next load (`capture_start`, `journal_lost` with its capture id, `capture_end`), and the load after that records no gap, its leftover lock deleted.
- **Live: model calls in the journal (`S20.trajectory-model-calls`, `S20.trajectory-capture`).** The run's real model runs one terminal command and finishes with the spool set.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --llm deepseek-flash --field run)
  control-sdk program S20/trajectory --arg live \
    --check status eq finished --check journals eq 1 --check summary.last eq capture_end \
    --check summary.seq_contiguous eq true --check attempt_starts ge 1 --check attempt_ids_pair eq true \
    --check attempt_end_status eq '["completed"]' --check attempt_usage_ids eq '["agent"]' \
    --check attempt_adapters eq '["chat"]' --check usage_recorded eq true \
    --check api_key_omitted eq true --check secret_in_journal eq false --check secret_in_sqlite eq false
  ```
  Expected: each model call has an `attempt_start`/`attempt_end` pair (`completed`, `usage_id` `agent`, `chat` adapter, token usage recorded); `api_key` is listed in `omitted_params` and the key's value is in neither the exported rows nor the journal files.
- **Example 27 against Laminar (`S20.laminar-init`, `S20.root-span`), blocked: needs `LMNR_PROJECT_API_KEY` (a Laminar project) and network to api.lmnr.ai.** The trace shows up in the Laminar dashboard with the conversation id as session.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --llm deepseek-flash --field run)
  control-sdk exec --model-env --expect-output "All done" -- python examples/01_standalone_sdk/27_observability_laminar.py
  ```

## Gotchas

- Enablement is decided from env vars at import and at each decorated call, and `maybe_init_laminar()` runs when `openhands.sdk.agent` is imported: set `LMNR_PROJECT_API_KEY` / `OTEL_*` before importing the SDK, or call `Laminar.initialize()` yourself first.
- Once enabled, the process stays enabled (cached); tests that toggle it reset the module global.
- The condenser runs in `LocalConversation.run()`/`arun()` between agent steps, outside `agent.step`/`agent.astep`: a condenser's spans (an `LLMSummarizingCondenser`'s summary `llm.<model>` span included) are children of `conversation.run` (`conversation.arun` under `arun()`), and a step that only condenses records its `Condensation` without an `agent.step` span. No recipe asserts this placement yet.
- `27_observability_laminar.py` is in `_EXCLUDED_EXAMPLES`; it never runs in CI and does not print `EXAMPLE_COST`. Without a key it still runs the conversation, just without traces.
- `LOG_*` and `DEBUG_LLM` are read once at import. `DEBUG_LLM=true` calls `input()` at import to confirm, which blocks or raises `EOFError` in a non-interactive run.
- `setup_logging` never removes handlers and skips adding a stream handler if one exists (Uvicorn or a test runner may already have one), so `LOG_JSON` can appear to do nothing.
- `CI=true` or `GITHUB_ACTIONS` switches console logs to JSON.
- `tests/sdk/test_import_performance.py` measures import time and can be slow or flaky on a loaded machine; the S20 batch took about 50 s here.
- Agent-server telemetry (`tests/agent_server/telemetry/`) and server-side span routes belong to the server map, not here.
- Importing the SDK imports LiteLLM, which calls `load_dotenv()` on `./.env`: an `OTEL_*` or `LMNR_*` line in a `.env` in the program's working directory turns observability on even though the SDK itself never reads `.env`.
- `setup_logging` sets `httpx` and `libtmux` loggers to `LOG_LEVEL`, but they do not reach the SDK's handlers, so their INFO lines still do not show (their warnings go to Python's last-resort handler).
- `automation_observability_headers()` and `automation_conversation_kwargs()` deduplicate `OPENHANDS_OBSERVABILITY_TAGS`; the headers a `RemoteWorkspace` sends from the same variable do not (`nightly,verify,nightly`).
- `TestLLM` bypasses LiteLLM, so a scripted conversation produces no LLM spans; to see `llm.*` spans use a real `LLM` against an OpenAI-compatible endpoint (the `model` and `content` modes' local fakes).
- Turning tracing on exports conversation content: every `llm.<model>` span holds the full prompt (system prompt, user messages, tool results) and the reply, with completion logging off too. Send traces only to a collector that may hold that content.
- The reasoning filter and `<redacted>` substitution apply to the `llm.<model>` span only. In the same trace Laminar's LiteLLM instrument adds a nested `litellm.completion` span with the unfiltered request and reply (reasoning and quoted credentials included), and the `conversation.send_message` span records the message as sent; with `LMNR_INSTRUMENTS` set to a list without `litellm` (`mcp`, say) that nested span is not created. Whether the filter should cover those spans is open in [#6838](https://github.com/OpenHands/software-agent-sdk/issues/6838).
- The credential redaction matches quoted `"name": "value"` entries (and `api_key='...'`, URL query parameters) whose name contains key, secret, token, password or authorization; a bare value in running text is not recognized.
- Span attribute keys contain dots (`lmnr.association.properties.user_id`); control-sdk check paths split on every dot, so programs copy the ones a recipe checks to flat result fields.
- `OH_LLM_GATEWAY_ATTRIBUTION` is read at each LLM call, so it must be in the environment of the process that calls the model (the SDK program, or the agent server for remote conversations). When attribution applies, it replaces any `X-OpenHands-Root-Session-ID` or `X-OpenHands-Tag-*` the LLM's own `extra_headers` set; when it does not, those headers go out as configured (`test_gateway_attribution_reserved_profile_headers`). Configure the final API base the SDK calls: the match is on scheme, host, port (defaults filled in) and path, without a trailing slash.
- Trajectory journals hold the full model requests and responses, tool results and events: keep the spool private (the API key is left out, but anything the conversation saw is in it). Use local POSIX storage for the spool, not FUSE or network filesystems (SQLite WAL). Capture is off on Windows whatever the variable says.
- A journal is lost silently only when every file of it, its `*.lock` included, is deleted between two loads: that looks like a delivered journal (the uploader deletes the lock with it). Deleting the whole conversation folder is reported as `spool_lost`. Rows in a lost journal that were not uploaded yet are gone; the `journal_lost` gap is what records the loss.
- A scripted (`TestLLM`) conversation records events, runs and tool calls but no `attempt_*` rows, because `TestLLM` bypasses LiteLLM; the model-call rows need a real `LLM` (the live bullet).
