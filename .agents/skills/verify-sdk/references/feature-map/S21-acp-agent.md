# ACP agent (in-process)

A Python program can swap the built-in LLM loop for an external coding agent that speaks the Agent Client Protocol: `ACPAgent(acp_command=[...])` (for example `ACP_PROVIDERS["claude-code"].default_command`, an `npx` launch of `claude-agent-acp`) is passed to an ordinary `Conversation`. On the first `send_message()`/`run()` the SDK spawns that subprocess in the workspace, runs the `initialize` / `authenticate` / `new_session` (or `load_session` to resume) handshake, sets the session mode, model and reasoning effort, and forwards the agent's `mcp_config`. Each `run()` sends one ACP `prompt` built from the user message (text and images, plus a one-time context suffix with skills, repo context and secret names) and turns the server's streamed `session_update` notifications into SDK events: tool-call events as they happen, then a `FinishAction` carrying the reply and reasoning, with token usage and cost recorded on a sentinel `LLM`'s metrics. OpenHands tools, condensers, critics and confirmation do not apply; the ACP server owns its tools, context window and permissions (the SDK auto-approves every permission request). `conversation.ask_agent(...)` forks the ACP session for a side question, `set_acp_model` / `Conversation.switch_acp_model` switch the model and `set_acp_effort` / `Conversation.switch_acp_effort` the reasoning effort at runtime, secrets reach the subprocess env and are masked in everything relayed back, and `agent.close()` terminates the subprocess (on POSIX its whole process group). Providers known to the registry: `claude-code`, `codex`, `gemini-cli`, `kimi-code`, `pi`, `opencode` (launched through `npx`), `antigravity` (the user-installed native `agy acp`), or a custom command.

Source: `openhands-sdk/openhands/sdk/agent/acp_agent.py`, `openhands-sdk/openhands/sdk/agent/acp_contracts.py`, `openhands-sdk/openhands/sdk/agent/acp_models.py`, `openhands-sdk/openhands/sdk/agent/acp_model_discovery.py`, `openhands-sdk/openhands/sdk/agent/acp_file_credentials.py`, `openhands-sdk/openhands/sdk/agent/acp_tracing.py`, `openhands-sdk/openhands/sdk/settings/acp_providers.py`, `openhands-sdk/openhands/sdk/settings/acp_install_catalog.py`, `openhands-sdk/openhands/sdk/settings/model.py`, `openhands-sdk/openhands/sdk/conversation/impl/remote_conversation.py` (only the ACP tool-call merge in `RemoteEventsList`)

Needs: `node`, `network`, `llm`

Examples: `examples/01_standalone_sdk/40_acp_agent_example.py`

## Sub-features

- `S21.construct`: `ACPAgent` requires `acp_command`, defaults to a sentinel LLM, no tools and no default tools, is frozen, stores `acp_args`, and propagates `acp_model` to the sentinel LLM's model and metrics; it accepts `mcp_config` and an `agent_context`, while custom tools or a condenser raise `NotImplementedError` in `init_state`. Unit: `tests/sdk/agent/test_acp_agent.py::TestACPAgentInstantiation`, `::TestACPAgentValidation`, `::TestACPAgentSerialization`. Example: `examples/01_standalone_sdk/40_acp_agent_example.py`. Real-LLM: none.
- `S21.provider-registry`: `ACP_PROVIDERS` describes each provider (default command: `npx` for six, the native `agy acp` for `antigravity`; session-mode, model config mechanism, file secrets, data-dir env var); providers are detected by agent name or command (a native launcher only by its exact basename); the install catalog pins package versions for the `npx` providers that match the registry and renders Docker install plans. Unit: `tests/sdk/settings/test_acp_providers.py`, `tests/sdk/settings/test_acp_install_catalog.py`; live: `tests/sdk/settings/test_acp_install_catalog_pins_live.py` (`-m acp_live`). Example: `examples/01_standalone_sdk/40_acp_agent_example.py`. Real-LLM: none.
- `S21.settings`: `ACPAgentSettings(acp_server=..., acp_model=..., acp_effort=..., acp_command=...)` resolves the default or pinned-binary command (custom servers need an explicit command), carries the provider key, `acp_effort` and `acp_isolate_data_dir`, and `create_agent()` returns an `ACPAgent` with them. Unit: `tests/sdk/test_settings.py` (`test_acp_*`). Example: none. Real-LLM: none.
- `S21.handshake-live`: every `npx` provider's real server (the install catalog's) completes initialize, authenticate (with a bogus key), new_session, session mode and model selection, and reports models consistent with the registry. Unit: `tests/sdk/agent/test_acp_conformance.py` (`-m acp_live`, needs `npx` and the npm registry). Example: none. Real-LLM: none.
- `S21.init-state`: `init_state` starts the server, emits a placeholder `SystemPromptEvent` with the context suffix as dynamic context (including secret names), and surfaces auth-required, spawn and other init failures as one classified `ConversationErrorEvent` with truncated detail before re-raising; a startup timeout names the step that stalled and the server (`ACP startup timed out after Ns during initialize (server: <name>) ...`); a failed init leaves the agent reusable. Server: `F09.acp-startup-failure`. Unit: `tests/sdk/agent/test_acp_agent.py::TestACPAgentInitState`, `::TestClassifyACPInitError`, `::TestACPErrorDetail`, `::TestACPAgentCleanup::test_failed_init_keeps_agent_reusable`. Example: none. Real-LLM: none.
- `S21.npx-cache-warm`: before it starts a built-in provider's `npx` command, the SDK warms its own npm cache for the pinned packages (`npm-cache` next to the conversation store, or `<workspace>/.openhands/npm-cache` without persistence; never `~/.npm`); when npm cannot install the provider, startup fails with an error that names the package and carries npm's own error output. Unit: `tests/sdk/agent/test_acp_agent.py::test_warm_npx_cache_passes_every_pinned_package`, `::test_warm_npx_cache_uses_prefer_offline_and_durable_env`, `::test_npx_cache_warm_failure_continues_with_normal_startup`. Example: none. Real-LLM: none.
- `S21.auth-selection`: `_select_auth_method` prefers file-backed logins (`chat-gpt` with a ChatGPT `auth.json`, `vertex-ai` with `GOOGLE_APPLICATION_CREDENTIALS`, `oauth-personal`) over API keys present in the env, and logs why no method could be performed. Unit: `tests/sdk/agent/test_acp_agent.py::TestSelectAuthMethod`, `::TestPreconfiguredCredentials`, `::TestAuthSelectionFailureReason`, `::TestUnperformableAuthMethodLogging`. Example: none. Real-LLM: none.
- `S21.step`: `step`/`astep` send one prompt (all text blocks and images, skill catalog and repo context only on the first turn) and emit a `FinishAction` event with the reply and reasoning (text and thoughts said before a tool call go out first as their own agent message, so the finish keeps only what came after the last tool call), set FINISHED, fall back to placeholder text when the server sends none, stream tokens to `on_token`, and set ERROR on failure. Unit: `tests/sdk/agent/test_acp_agent.py::TestACPAgentStep`, `::TestACPAgentAstep`, `::TestImageUrlToAcpBlock`. Example: `examples/01_standalone_sdk/40_acp_agent_example.py`. Real-LLM: none.
- `S21.tool-call-events`: tool calls reported by the server are emitted as events live during the turn and before the final message, progress updates collapse into one entry, duplicates are dropped, oversized tool content is truncated, and in-flight calls are closed as failed on cancel. Unit: `tests/sdk/agent/test_acp_agent.py::TestACPToolCallEmission`, `::TestACPToolCallLiveEmission`, `::TestACPToolCallAccumulation`, `::TestACPToolCallProgressCollapse`, `::TestACPCancelInflightToolCalls`, `tests/sdk/agent/test_acp_dedup_and_truncation.py`. Example: `examples/01_standalone_sdk/40_acp_agent_example.py`. Real-LLM: none.
- `S21.remote-tool-call-merge`: a remote client's event cache (`RemoteEventsList`, behind `RemoteConversation.state.events`) shows one ACP tool call as one entry: the terminal `ACPToolCallEvent` (`completed`/`failed`) replaces the `in_progress` start in place, so the call ends at its terminal status with its `raw_output`, whether the events arrive live (`add_event()`, the WebSocket path) or from `reconcile()` (paged `GET .../events/search`, `limit=100`); replaying history the cache already holds, even when a later page fails to load, keeps the terminal status and output and counts no new events. Unit: `tests/sdk/agent/test_acp_dedup_and_truncation.py::TestACPToolCallDeduplication`. Example: none. Real-LLM: none.
- `S21.permissions-auto-approve`: the client bridge answers every `request_permission` with the first option ("allow once"), and its filesystem and terminal client methods raise (the server uses its own). Unit: `tests/sdk/agent/test_acp_agent.py::TestOpenHandsACPClient::test_fs_methods_raise`, `::test_terminal_methods_raise`; the auto-approval itself is **none (untested)**. Example: `examples/01_standalone_sdk/40_acp_agent_example.py`. Real-LLM: none.
- `S21.timeouts-retry`: a prompt is aborted only after `acp_prompt_timeout` seconds without any server activity (activity resets the clock); startup has a hard `acp_startup_timeout` per launch, and a launch that stalls or loses its connection during `initialize` is retried once with a fresh subprocess (so a permanent `initialize` stall fails after about twice the timeout); connection errors and retriable ACP server errors are retried a bounded number of times, timeouts and other errors are not; when the server process itself goes away mid-turn, the turn ends at once with `ACPPromptError` and is not replayed, and the next user turn starts a new server process, loads the saved ACP session and runs. Unit: `tests/sdk/agent/test_acp_agent.py::TestACPPromptIdleTimeout`, `::TestACPActivityHeartbeat`, `::TestACPPromptRetry`, `::TestClassifyACPTurnError`. Example: none. Real-LLM: none.
- `S21.cancel-pause`: cancelling `arun()` mid-prompt sends `session/cancel`, drains the prompt, emits failed tool calls, pauses without a turn error, and restarts the session on the next turn if the drain times out. Unit: `tests/sdk/agent/test_acp_agent.py::TestACPAgentAstep` (`test_astep_*cancel*`, `test_cleanup_interruption_*`). Example: none. Real-LLM: none.
- `S21.session-resume`: the ACP session id is persisted in `state.agent_state` and used with `load_session` when the conversation is reloaded; `acp_resume_session_id` overrides it; a failed load stops the run with an `ACPInitError` that says no new session was started, and keeps the saved id (in memory and in `base_state.json`), so a later run of the same conversation resumes that session once the server can load it; session ids are redacted in logs and serialization. Unit: `tests/sdk/agent/test_acp_agent.py::TestACPSessionIdPersistence`, `::TestHasLiveACPSession`, `::test_failed_resume_retains_session_id_in_agent_state`. Example: none. Real-LLM: none.
- `S21.model-selection`: `acp_model` is applied through `set_config_option` (codex, claude) or `set_session_model`, reapplied on resume, without silent fallback; `current_model_id` and `available_models` come from the server's session response, and `current_model_id` is the bare model id (a legacy `<model>/<effort>` id for a provider with an effort option is split into the model and the effort). Unit: `tests/sdk/agent/test_acp_agent.py::TestMaybeSetSessionModel`, `::TestReapplySessionModelOnResume`, `::TestConfigOptionModelMechanism`, `::TestApplyAcpModel`, `::TestApplyAcpModelNoFallback`, `::TestExtractSessionModels`, `::TestACPAgentCurrentModelIdProperty`, `::TestACPAgentAvailableModelsProperty`, `tests/sdk/agent/test_acp_contracts.py`. Example: none. Real-LLM: none.
- `S21.model-switch`: `agent.set_acp_model(model)` switches a live session (an invalid model or unsupported provider raises `ValueError`); `Conversation.switch_acp_model(...)` defers before the session starts, persists the authoritative model and refreshes `current_model_id`. Unit: `tests/sdk/agent/test_acp_agent.py::TestSetACPModel`, `::TestACPAgentSupportsRuntimeModelSwitch`, `tests/sdk/conversation/test_switch_model.py` (`-k acp`). Example: none. Real-LLM: none.
- `S21.model-switch-refusal`: on a live session, a model id the server refuses with JSON-RPC `-32603` (internal error, what claude-agent-acp answers when Claude Code refuses an id) raises `ValueError` naming the model and the session's listed models when the id (without a legacy `/<effort>` suffix) is not one of `available_models`; the same `-32603` for a listed model propagates as the protocol `RequestError` (a server fault), and another code (`-32602`) is a `ValueError` naming the rejected call. A refused switch leaves `acp_model` and `current_model_id` as they were, and a later switch and turn work. Unit: `tests/sdk/agent/test_acp_agent.py::TestSetACPModel::test_internal_error_for_unlisted_model_is_value_error`, `::test_internal_error_for_unlisted_model_with_effort_suffix`, `::test_internal_error_for_listed_model_propagates`, `::test_internal_error_without_model_list_propagates`, `::test_switch_invalid_model_raises_value_error`. Example: none. Real-LLM: none. Server: `F09.acp-model-live-unknown`.
- `S21.model-discovery`: `discover_acp_models(settings, secrets=...)` starts the server in a throwaway session and reports its default and offered models (config options or the legacy models block), the default model's `current_effort` and `available_efforts`, and `efforts_by_model` (the levels each model offers), passing secrets and reporting auth and spawn failures. Unit: `tests/sdk/agent/test_acp_model_discovery.py` (runs `tests/sdk/agent/fake_acp_models_server.py` as a real subprocess). Example: none. Real-LLM: none.
- `S21.effort`: `ACPAgent(acp_effort=...)` sets the reasoning effort after the model through the session config option the server tags `thought_level`, and `agent.current_effort` / `available_efforts` report what the session runs and offers for its current model; a level the model does not offer is skipped with a warning (the turn still runs at the server's default), and an explicit `acp_effort` wins over a legacy `<model>/<effort>` suffix. Unit: `tests/sdk/agent/test_acp_model_discovery.py::test_session_start_applies_the_requested_effort`, `::test_effort_is_skipped_for_a_model_that_offers_none`, `tests/sdk/agent/test_acp_contracts.py::TestSessionEffortContract`, `tests/sdk/agent/test_acp_agent.py::TestSplitEffortSuffix`. Example: none. Real-LLM: none.
- `S21.effort-switch`: `Conversation.switch_acp_effort(effort)` before the first run only persists `acp_effort` (no subprocess starts) and the first session applies it; on a live session it switches the effort in place (same session) and persists `acp_effort` and the `acp_current_effort` hint in `base_state.json`; a level the model does not offer, a blank level, a model that offers no effort and a non-ACP conversation raise `ValueError` and change nothing; after `switch_acp_model` the effort follows the new model's options, and switching back re-applies the pinned effort. Unit: `tests/sdk/conversation/test_switch_model.py::test_switch_acp_effort_before_session_persists`, `::test_switch_acp_effort_live_applies_and_persists`, `::test_switch_acp_effort_rejected_keeps_persisted_state`, `::test_switch_acp_effort_rejects_non_acp_agent`, `tests/sdk/agent/test_acp_model_discovery.py::test_switches_effort_at_runtime`, `::test_model_switch_keeps_the_pinned_effort`. Example: none. Real-LLM: none.
- `S21.ask-agent`: `conversation.ask_agent(question)` forks the ACP session, prompts the fork, records its token usage and cleans the fork state, leaving the main session untouched; it raises before the session exists. Unit: `tests/sdk/agent/test_acp_agent.py::TestACPAgentAskAgent`, `::TestClientForkTextRouting`. Example: `examples/01_standalone_sdk/40_acp_agent_example.py`. Real-LLM: none.
- `S21.usage-cost`: token usage and cost from `usage_update` notifications (or estimated from tokens) are recorded on the sentinel LLM's metrics per turn, incrementally, with latency and context window; partial metrics are kept on a usage timeout. A reported cost keeps the currency the server names (`cost_by_currency`, `S02.cost-currency`), so a conversation that also spends dollars on an SDK-priced LLM has a split of two currencies and `currency` `None`; a turn whose reported cumulative cost did not move adds nothing, and no token-based estimate is added on top of a reported cost. Estimates (sessions whose server never reported a cost) are in US dollars and price every token bucket the server reports: input and output, cached reads and writes (at the model's cache rates, or the input rate when it has none) and thought tokens (as output); a model LiteLLM has no price for stays at 0 with a warning. Unit: `tests/sdk/agent/test_acp_agent.py::TestACPAgentTelemetry`, `::TestExtractTokenUsage`, `::TestEstimateCostFromTokens`. Example: `examples/01_standalone_sdk/40_acp_agent_example.py` (prints `EXAMPLE_COST`). Real-LLM: none.
- `S21.mcp-forwarding`: the agent's `mcp_config` is converted to ACP stdio or HTTP/SSE servers (with headers) and passed to `new_session` and `load_session`; none gives an empty list. Unit: `tests/sdk/agent/test_acp_agent.py::TestMcpConfigToAcpServers`, `::TestACPMcpForwarding`. Example: none. Real-LLM: none.
- `S21.secrets-env`: conversation secrets and static secrets are injected into the subprocess env (empty or None values skipped); inherited npm env vars are stripped; env vars that conflict with the chosen auth are suppressed. Unit: `tests/sdk/agent/test_acp_agent.py::TestACPSecretsEnvInjection`, `::TestACPSecretRegistryEnvInjection`, `::TestACPEnvConflictSuppression`. Example: none. Real-LLM: none.
- `S21.file-secrets`: file-content credentials (`CODEX_AUTH_JSON`, `GOOGLE_APPLICATION_CREDENTIALS_JSON`, `KIMI_CODE_CONFIG_TOML`, `PI_AUTH_JSON`) are written to disk for the matching provider only, the env var pointed at them, rotated files written back and masked, and `acp_isolate_data_dir=True` gives the CLI a per-conversation data dir under `<persistence_dir>/acp/<provider>`. Unit: `tests/sdk/agent/test_acp_agent.py::TestACPFileSecretMaterialisation`, `::TestACPFileSecretProviderScoping`, `::TestACPDataDirIsolation`, `tests/sdk/agent/test_acp_file_credentials.py`. Example: none. Real-LLM: none.
- `S21.masking`: secret values are masked in relayed message and thought chunks, tool-call fields and terminal output, fork text and the persisted turn, also for a secret added with `update_secrets` after the session started; a masking failure fails safe. Unit: `tests/sdk/agent/test_acp_agent.py::TestACPBridgeMasking`, `::TestMaskJsonValue`, `::TestACPStepMasksPersistedTurn`, `::test_live_token_masking_follows_update_secrets_reassignment`. Example: none. Real-LLM: none.
- `S21.tracing`: with observability on, each turn emits an `LLM` span whose output is the assistant message and child TOOL spans with output and the ACP call id, all marked ACP with the server name; the prompt is capped and masked (dropped if masking fails); tracing is inert when disabled and a broken backend never breaks the turn. Unit: `tests/sdk/agent/test_acp_tracing.py`. Example: none. Real-LLM: none.
- `S21.cleanup`: on POSIX the server starts in its own process group, and `close()` (also through `Conversation.close()`) terminates that whole group, so helper processes the server started do not outlive it; it waits a bounded time before killing, closes the executor, is idempotent and error-tolerant, and an atexit hook (weak, not retaining the agent) cleans up forgotten agents. Unit: `tests/sdk/agent/test_acp_agent.py::TestACPAgentCleanup`, `::TestACPProcessGroupShutdown`, `::TestFilterJsonrpcLines`. Example: `examples/01_standalone_sdk/40_acp_agent_example.py` (calls `agent.close()`). Real-LLM: none.
- `S21.close-mid-prompt`: `agent.close()` called from another thread while `Conversation.run()` is inside a turn (prompt in flight, or waiting out a retry back-off) ends that turn at once, with no further attempt and no rest of the back-off. The step raises `ACPAgentClosedError` (`openhands.sdk.agent.acp_agent`, a `RuntimeError`), `run()` raises `ConversationRunError` caused by it, the status is `error`, and the conversation holds one `ConversationErrorEvent` with code `ACPAgentClosed`. Unit: `tests/sdk/agent/test_acp_agent.py::TestACPPromptRetry` (`test_close_during_*`, `test_*_reports_closed_agent*`). Example: none. Real-LLM: none.
- `S21.live-turn`: a full conversation against a real ACP server (text turn, image turn, `ask_agent`) produces a reply and a non-zero cost. Unit: **none (untested)**. Example: `examples/01_standalone_sdk/40_acp_agent_example.py`. Real-LLM: none (only the example on the `test-examples` label).

## How to get to it (agent POV)

- `from openhands.sdk.agent import ACPAgent`; `ACPAgent(acp_command=[...], acp_args=[...], acp_server="claude-code", acp_model="sonnet", acp_effort="high", acp_session_mode=None, acp_prompt_timeout=1800.0, acp_startup_timeout=90.0, acp_resume_session_id=None, acp_isolate_data_dir=False, acp_file_secrets=[...], mcp_config={...}, agent_context=AgentContext(...))`. Covers most sub-features.
- `from openhands.sdk.settings.acp_providers import ACP_PROVIDERS`; `ACP_PROVIDERS[key].default_command` (`S21.provider-registry`).
- `ACPAgentSettings(acp_server=..., ...).create_agent()` and `discover_acp_models(settings, secrets=...)` (`S21.settings`, `S21.model-discovery`).
- `Conversation(agent=acp_agent, workspace=cwd, secrets={...}, persistence_dir=...)`, `conversation.send_message(Message(... ImageContent(image_urls=[...])))`, `conversation.run()` / `await conversation.arun()`, `conversation.ask_agent(q)`, `conversation.switch_acp_model(...)`, `conversation.switch_acp_effort(...)`; `agent.set_acp_model(...)`, `agent.set_acp_effort(...)`, `agent.current_model_id`, `agent.available_models`, `agent.current_effort`, `agent.available_efforts`, `agent.llm.metrics`, `agent.close()`.
- Env for the default Claude Code provider: `ANTHROPIC_API_KEY` and optionally `ANTHROPIC_BASE_URL` (Codex: `CODEX_API_KEY` / `OPENAI_API_KEY` or `~/.codex/auth.json`; Gemini: `GEMINI_API_KEY` or `GOOGLE_APPLICATION_CREDENTIALS`).
- Tests marker: `pytest -m acp_live` selects the live conformance and pin tests.

## Driving it

Preconditions:
- `uv sync --dev` has run; `control-sdk` is on `PATH` (`export PATH="$PWD/.agents/skills/verify-sdk/scripts:$PATH"`). `sdk-map run` does both.
- The scripted bullets need nothing else. The ACP server is `programs/S21/fake_acp.py`, a real stdio JSON-RPC subprocess that the SDK spawns through `ACPAgent(acp_command=[python, fake_acp.py])`. It reports models `m1` and `m2` as a `model` config option (with `FAKE_ACP_EFFORT` set, `m1` also offers a `thought_level` effort option); it streams thoughts, tool calls with progress, a permission request, reply chunks and `usage_update`s; behaves according to a tag in the prompt (`[slow]`, `[hang]`, `[flaky]`, `[fail]`, `[cancel]`, `[secret]`, `[big]`, `[silent]`, `[free]`: no new cost; `[nocost]`: no cost at all, with cached and thought tokens in its usage); `FAKE_ACP_INIT_SLEEP` stalls `initialize` (with `FAKE_ACP_INIT_STALL_ONCE`, only on the first launch); `FAKE_ACP_CURRENCY` names the currency of its cost (default `USD`) and `FAKE_ACP_EXTRA_MODELS` offers more models; with `FAKE_ACP_CHILD` set it starts a helper child (`sleep 300`); and journals every request it receives, so a program can check what the SDK sent as well as what it made of the replies.
- The live handshake bullet needs `npx` (Node 22 here) and the npm registry (exit 3 when either is missing). Example 40 needs `ANTHROPIC_API_KEY`.

- **A conversation through an ACP server (`S21.construct`, `S21.step`, `S21.tool-call-events`, `S21.permissions-auto-approve`, `S21.usage-cost`, `S21.mcp-forwarding`, `S21.secrets-env`, `S21.masking`, `S21.model-selection`, `S21.model-switch`, `S21.init-state`, `S21.cleanup`).** The program builds `ACPAgent(acp_command=..., acp_model="m2", mcp_config={stdio server, http server with headers}, agent_context=a skill)`. It runs a `Conversation` with `secrets={"FAKE_TOKEN": ..., "EMPTY_SECRET": ""}` and a token callback, sending one text + inline PNG turn and then a `[secret]` turn whose reply, thought and tool output echo the secret. It then switches the model with `switch_acp_model("m1")`, tries an unknown model, closes the agent twice, and switches the model on a second conversation before its first run. `npm_config_*` and `CLAUDECODE` are set in the parent's environment.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S21/acp_conversation --arg turn \
    --check before_start.tools eq 0 --check before_start.llm_model eq m2 --check before_start.current_model_id missing \
    --check status eq finished --check after_first.status eq finished \
    --check finish_messages.0 eq "Done: listed 2 files." --check finish_reasoning.0 eq null --check agent_reasoning.0 eq "Thinking about turn 1." \
    --check after_first.tokens_streamed eq "Done: listed 2 files." \
    --check tool_events len-eq 6 --check tool_events contains t1-list:pending --check tool_events contains t1-list:completed \
    --check tool_events contains t1-read:completed --check tool_list_events_turn1 eq 2 \
    --check tool_list_final_output contains file_b --check tool_before_finish eq true \
    --check permission_answers len-eq 2 --check permission_answers.0.outcome.optionId eq allow_once \
    --check prompt_count eq 2 --check prompt1_types.1 eq image --check prompt1_image_mime eq image/png \
    --check prompt1_has_skill eq true --check prompt1_names_secret eq true --check prompt1_leaks_secret_value eq false \
    --check prompt2_blocks eq 1 --check prompt2_has_skill eq false \
    --check system_prompt_events eq 1 --check system_prompt_has_skill eq true --check system_prompt_names_secret eq true \
    --check session_new.0.mcp_servers.0.name eq files --check session_new.0.mcp_servers.0.command eq uvx \
    --check session_new.0.mcp_servers.0.env.0.name eq ROOT --check session_new.0.mcp_servers.1.type eq http \
    --check session_new.0.mcp_servers.1.headers.0.value eq verify \
    --check env_seen.FAKE_TOKEN eq tok-s3cret-4417 --check env_seen.EMPTY_SECRET missing \
    --check env_seen.npm_config_verify_marker missing --check env_seen.CLAUDECODE missing \
    --check secret_in_events eq false --check secret_in_tokens eq false --check secret_masked_in_finish eq true \
    --check agent_reasoning.1 contains secret-hidden \
    --check after_first.cost eq 0.25 --check cost_after_turns eq 0.5 --check prompt_tokens_after_turns eq 200 \
    --check completion_tokens eq 150 --check cache_read_tokens eq 30 --check context_window eq 200000 --check latencies eq 3 \
    --check after_first.current_model_id eq m2 --check after_first.available_models len-eq 2 \
    --check config_calls.0 eq model=m2 --check set_mode_calls eq 0 --check after_first.supports_switch eq false \
    --check switched_model eq m1 --check switched_current eq m1 --check switched_llm_model eq m1 \
    --check bad_switch contains "rejected set_config_option" \
    --check deferred.acp_model eq m2 --check deferred.current_model_id eq m2 --check deferred.config_calls.0 eq model=m2 \
    --check persisted_session_id eq true \
    --check alive_before_close eq true --check alive_after_close eq false --check second_close eq ok
  ```
  What this shows:
  - Each turn sends one `session/prompt` with the text, the image as an ACP image block, and (first turn only) the context suffix carrying the skill and the secret's name but never its value.
  - The two tool calls appear as `ACPToolCallEvent`s before the turn's `finish` action. The first appears twice: started, then completed with its final output. The progress frames are collapsed and the duplicate terminal update is dropped.
  - The permission request is answered with the first option.
  - Cost comes from `usage_update` deltas and tokens from the prompt response (completion and cache figures include the `ask_agent` fork).
  - The secret reaches the subprocess env and is masked everywhere it comes back.
  - `close()` leaves no process behind and is idempotent.
  - `supports_runtime_model_switch` is false for an unrecognised server, yet `switch_acp_model` still works through `set_config_option`.
- **`ask_agent` forks the session (`S21.ask-agent`).** Same program. After the two turns, the conversation's `ask_agent` forks the main session and prompts the fork; the fork answers and reports `usage_update` (cost 0.05) plus token usage. `ACPAgent.ask_agent` on an agent with no session raises.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S21/acp_conversation --arg turn \
    --check agent_ask_before_start eq RuntimeError --check ask_answer eq "Fork answer: Which files did you list?" \
    --check forks eq 1 --check fork_parent_is_main eq true --check main_prompts_after_ask eq 2 \
    --check ask_prompt_tokens_delta eq 100 \
    --check ask_cost_delta eq 0.05 --check ask_warnings len-eq 0 --check ask_seconds lt 1.5
  ```
  Expected: the fork's cost (0.05) is billed, no warning, and `ask_agent` returns as soon as the fork answers: the client bridge records the fork session's `usage_update` as well as its message chunks, so the call does not wait out the 2 s usage timeout.
- **Cost in the currency the ACP server reports (`S21.usage-cost`).** `programs/S21/acp_currency.py`: `fake_acp.py` reports its cumulative cost in euros and offers `gpt-4o-mini`, which LiteLLM has prices for, chosen with `acp_model="gpt-4o-mini"`. A persisted conversation runs a normal turn (0.25 EUR); then a priced `openai/gpt-4o-mini` `LLM` (usage `side`) added to `conversation.llm_registry` answers one call from `programs/S02/fake_provider.py` (0.14 USD); then a `[free]` turn uses 100 more prompt tokens while the reported cumulative cost stays 0.25. The conversation is closed and reopened with a new `ACPAgent`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S21/acp_currency \
    --check status eq finished --check estimate_per_turn gt 0 \
    --check first.acp_cost_by_currency.EUR eq 0.25 --check first.acp_cost_by_currency len-eq 1 --check first.acp_currency eq EUR \
    --check first.combined_currency eq EUR \
    --check mixed.combined_cost_by_currency.EUR eq 0.25 --check mixed.combined_cost_by_currency.USD eq 0.14 \
    --check mixed.combined_currency eq null \
    --check free.acp_prompt_tokens eq 200 --check free.acp_cost eq 0.25 --check free.acp_costs eq 1 \
    --check free.acp_cost_by_currency len-eq 1 --check free.acp_currency eq EUR \
    --check reopened.usage_ids contains side --check reopened.acp_cost_by_currency.EUR eq 0.25 \
    --check reopened.combined_cost_by_currency.USD eq 0.14 --check reopened.combined_currency eq null
  ```
  The euros stay euros on the ACP usage and beside the side LLM's dollars in the conversation's combined metrics, whose `currency` is then `None`; that split is saved and comes back on reopen. The `[free]` turn records its tokens but no cost: the reported cost did not move, and the dollar estimate the model's price would give (`estimate_per_turn`) is not added.
- **Cost estimated from tokens (`S21.usage-cost`).** `programs/S21/acp_estimate.py`: the `[nocost]` turn's `usage_update` has no `cost`, and its usage reports 100 input, 50 output, 1000 cached-read, 200 cached-write and 30 thought tokens. Three conversations: `acp_model="gpt-4o-mini"` (LiteLLM has its prices) runs one `[nocost]` turn (`priced`); the same model runs a normal turn (the server reports 0.25 USD) and then a `[nocost]` turn (`after_reported`); `acp_model="m1"` (no LiteLLM price) runs one `[nocost]` turn (`unpriced`). The program also prices the buckets from `litellm.model_cost` both ways (`price.all_buckets`, `price.input_output_only`).
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  P=$(control-sdk program S21/acp_estimate --field price.all_buckets)
  control-sdk program S21/acp_estimate \
    --check priced.status eq finished --check priced.cost eq "$P" --check priced.costs eq 1 \
    --check priced.currency eq USD --check priced.cache_read_tokens eq 1000 \
    --check priced.cache_write_tokens eq 200 --check priced.reasoning_tokens eq 30 \
    --check priced.pricing_warnings len-eq 0 \
    --check after_reported.cost eq 0.25 --check after_reported.costs eq 1 \
    --check unpriced.status eq finished --check unpriced.cost eq 0 --check unpriced.costs eq 0 \
    --check unpriced.reasoning_tokens eq 30 \
    --check unpriced.pricing_warnings.0 contains "No LiteLLM pricing for ACP model 'm1'"
  ```
  The estimate prices every bucket: cached reads at gpt-4o-mini's cache-read rate, cached writes at its input rate (it has no cache-write rate) and thought tokens at its output rate, 0.000168 USD rather than the 0.000045 that input and output alone give. A session that has reported a cost gets no estimate for a later turn without one (`after_reported` stays 0.25 with one cost entry). An unpriced model records its tokens, no cost, and says so in a warning.
- **Resume a persisted session (`S21.session-resume`, `S21.model-selection`).** A conversation with `persistence_dir` runs a turn and closes. The program then reopens it by id with a new `ACPAgent` (a new subprocess). A third agent carries `acp_resume_session_id` with no saved state, and a fourth an id the server has forgotten. Last, a persisted conversation is reopened while the server has lost its session (`lost`), then run again once the server can load it (`lost_retry`).
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S21/acp_conversation --arg resume \
    --check first_error missing --check second_error missing --check new_process eq true \
    --check load_calls eq 1 --check load_used_persisted_id eq true --check load_known eq true --check session_new_calls eq 1 \
    --check same_session_after_resume eq true --check both_turns_same_session eq true \
    --check model_reapplied_after_load.0 eq model=m2 --check second_prompt_blocks eq 1 --check second_status eq finished \
    --check resume_id_serialized eq "**********" --check resume_id_plaintext_roundtrip eq true \
    --check explicit_error missing --check explicit_loaded.0 eq true \
    --check forgotten_error contains "No new session was started" --check forgotten_load_known.0 eq false \
    --check forgotten_new_sessions eq 0 --check forgotten_status eq error \
    --check forgotten_errors.0.code eq ACPInitError --check session_id_in_warnings eq false \
    --check lost.status eq error --check lost.errors.0.code eq ACPInitError --check lost.error contains "No new session was started" \
    --check lost.session_id_kept eq true --check lost.persisted_id_kept eq true --check lost.new_sessions eq 0 \
    --check lost_retry.error missing --check lost_retry.status eq finished --check lost_retry.loaded_known.0 eq true \
    --check lost_retry.prompt_sessions_same eq true --check lost_retry.session_id_kept eq true --check lost_retry.new_sessions eq 0
  ```
  The resumed process calls `session/load` with the id saved in `agent_state`, reapplies the model, and does not resend the context suffix. A forgotten id stops the run with an error instead of calling `session/new` (a new session would not have the earlier context), and the error names only a fingerprint of the id. The failed run keeps the saved id in `agent_state` and `base_state.json`, so the next run of the same conversation loads that session and its prompt goes to it.
- **Startup failures (`S21.init-state`, `S21.timeouts-retry`).** Five cases:
  - The server answers `session/new` with `-32000 Authentication required`; the user then sets the key and runs the same conversation again.
  - The command does not exist.
  - The server stalls in `initialize` past `acp_startup_timeout=2` on every launch.
  - The server stalls in `initialize` only on its first launch (`FAKE_ACP_INIT_STALL_ONCE`), as a cold `npx` start can.
  - The agent is given custom tools.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S21/acp_conversation --arg errors \
    --check cases.auth_required.errors.0.code eq ACPAuthRequired --check cases.auth_required.status eq error \
    --check cases.auth_required.raised contains "Authentication required" \
    --check cases.auth_required.retry_error missing --check cases.auth_required.retry_status eq finished \
    --check cases.missing_binary.errors.0.code eq ACPSpawnError --check cases.missing_binary.raised contains FileNotFoundError \
    --check cases.missing_binary.errors len-eq 1 --check cases.auth_required.errors len-eq 1 \
    --check cases.startup_timeout.errors.0.code eq ACPStartupTimeout --check cases.startup_timeout.errors len-eq 1 \
    --check cases.startup_timeout.errors.0.detail contains "ACP startup timed out after 2s during initialize (server: " \
    --check cases.startup_timeout.raised contains "during initialize (server: " \
    --check cases.startup_timeout.server_starts eq 2 --check cases.startup_timeout.prompts_sent eq 0 \
    --check cases.startup_timeout.seconds ge 3.5 --check cases.startup_timeout.seconds lt 10 \
    --check cases.startup_stall_once.status eq finished --check cases.startup_stall_once.raised eq null \
    --check cases.startup_stall_once.errors len-eq 0 --check cases.startup_stall_once.server_starts eq 2 \
    --check cases.startup_stall_once.startup_retries eq 1 --check cases.startup_stall_once.prompts_sent eq 1 \
    --check cases.startup_stall_once.finishes eq 1 --check cases.startup_stall_once.leftover_processes eq 0 \
    --check cases.startup_timeout.leftover_processes eq 0 --check cases.auth_required.leftover_processes eq 0 \
    --check cases.custom_tools.raised contains NotImplementedError
  ```
  Each startup failure leaves exactly one `ConversationErrorEvent` in the conversation. A stall in `initialize` is retried once with a fresh subprocess (the SDK warns `ACP startup failed during initialize; retrying once with a fresh subprocess`): a one-time stall costs one timeout and the turn then runs normally, with no error event. A stall on every launch fails after about two timeouts with one `ConversationErrorEvent(ACPStartupTimeout)` whose detail, like the raised `TimeoutError`, names the stage and the server (here `python`, the basename of the command, since `fake_acp.py` is no known provider). Stalls in later stages (authenticate, session/new, session/load) are not retried.
- **A provider npm cannot install (`S21.npx-cache-warm`).** `programs/S21/npx_warm.py` puts `ACPAgent(acp_command=ACP_PROVIDERS["claude-code"].default_command)` (`npx -y --prefer-offline <pinned package>`) in a `Conversation` with a persistence directory and runs one turn. The run's private HOME holds an `.npmrc` whose registry is a closed loopback port (`http://127.0.0.1:9/`, no retries), and the SDK's npm cache for ACP providers, `conversations/npm-cache` in the run, starts empty. npm therefore fails at once, and nothing is downloaded or written outside the run.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S21/npx_warm --timeout 300 \
    --check registry eq http://127.0.0.1:9/ --check npm_cache_dirs eq '["conversations/npm-cache"]' \
    --check tarballs_in_cache eq 0 --check home_npm_dir_created eq false \
    --check status eq error --check seconds lt 60 \
    --check raised_names_every_package eq true --check raised not-contains "Connection closed" \
    --check told contains ECONNREFUSED
  ```
  Expected: the run fails within seconds with an install error that names the pinned package (`raised_names_every_package`), and what the program is told (the exception, the `ConversationErrorEvent` and the SDK's warnings, joined in `told`) includes npm's own error, here `ECONNREFUSED` for the registry. Known failure (reproduced 2026-11-17, [#6809](https://github.com/OpenHands/software-agent-sdk/issues/6809)): the warm-up discards npm's output, so its only trace is the warning `ACP provider npx cache warm failed: provider=claude-code; continuing with normal startup: ACP provider cache warm failed for claude-code (exit code 1)`; startup then launches the same `npx` command, which fails the same way, and the run raises `ConnectionError: Connection closed` with an `ACPInitError` event whose detail is `Connection closed`. Neither names npm, the package or the cache directory. The other half of the issue, a cache whose saved version list predates the pinned version (`--prefer-offline` then reports `ETARGET` for a version that exists), needs the real registry and an aged cache and is not driven here.
- **Idle timeout and retries (`S21.timeouts-retry`).** `acp_prompt_timeout=2`:
  - A `[slow]` turn lasts 4 s but sends a thought every 0.5 s.
  - A `[flaky]` turn fails once with `-32603`.
  - A `[fail]` turn fails with `-32602`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S21/acp_conversation --arg timeouts \
    --check cases.slow.status eq finished --check cases.slow.seconds ge 3.5 --check cases.slow.prompts_sent eq 1 \
    --check cases.flaky.status eq finished --check cases.flaky.prompts_sent eq 2 --check cases.flaky.seconds ge 4 \
    --check cases.fail.status eq error --check cases.fail.prompts_sent eq 1 --check cases.fail.errors.0.code eq ACPPromptError \
    --check cases.fail.raised contains ConversationRunError
  ```
  Activity resets the idle clock. A `-32603` is retried after the first back-off (5 s). Any other error is not retried and ends the run with `ConversationErrorEvent(ACPPromptError)`.
- **A server that goes silent (`S21.timeouts-retry`).** `[hang]` sends nothing until it is cancelled.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S21/acp_conversation --arg timeouts \
    --check cases.hang.agent_messages.0 contains "ACP prompt timed out after 2s" \
    --check cases.hang.prompts_sent eq 1 --check cases.hang.cancel_sent eq 1 --check cases.hang.status eq error \
    --check cases.hang.seconds lt 5
  ```
  Expected: one prompt, one cancel, status `error`: `run()` stops when `ACPAgent._step` sets ERROR, as `arun()` does, so the prompt is not sent again. The synchronous step sends `session/cancel` without waiting for it, so the server can receive it just after `run()` returns; the program waits up to 3 s for it.
- **A server that dies mid-turn (`S21.timeouts-retry`, `S21.session-resume`).** A persisted conversation runs a normal turn; the next prompt is `[die] work`, on which `fake_acp.py` exits (its stdio closes); then the user sends `carry on`. Once with `run()`, once with `arun()`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S21/acp_conversation --arg transport-lost \
    --check cases.sync.first.status eq finished --check cases.async.first.status eq finished \
    --check cases.sync.died.status eq error --check cases.sync.died.errors.0.code eq ACPPromptError \
    --check cases.sync.died.prompts_sent eq 1 --check cases.sync.died.seconds lt 10 \
    --check cases.sync.next.server_starts eq 1 --check cases.sync.next.session_loads eq 1 \
    --check cases.sync.next.status eq finished --check cases.sync.next.finished eq true \
    --check cases.async.died.status eq error --check cases.async.died.errors.0.code eq ACPPromptError \
    --check cases.async.died.prompts_sent eq 1 --check cases.async.died.seconds lt 10 \
    --check cases.async.next.server_starts eq 1 --check cases.async.next.session_loads eq 1 \
    --check cases.async.next.status eq finished --check cases.async.next.finished eq true
  ```
  Expected: the interrupted turn is sent once and ends in ERROR with `ACPPromptError` without waiting through retries on a closed connection, and it is not replayed (its tools may have run); the next turn starts a new server process, loads the saved session and finishes.
- **Cancel a running turn (`S21.cancel-pause`).** `arun()` runs as a task. The server starts a long tool call and waits, and the program cancels the task. Then it runs another turn.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S21/acp_conversation --arg cancel \
    --check status_after_cancel eq paused --check cancel_sent eq 1 --check long_tool_statuses contains failed \
    --check long_tool_failed eq true --check errors len-eq 0 --check event_kinds contains InterruptEvent \
    --check next_error missing --check next_status eq finished --check next_finishes eq 1 --check sessions_used eq 1
  ```
  The SDK sends `session/cancel` and drains the prompt (the server answers `cancelled`). It closes the in-flight tool card as failed and pauses without a turn error. The next turn reuses the session.
- **Shut down a server that started a helper (`S21.cleanup`).** With `FAKE_ACP_CHILD=1` the server starts `sleep 300` at startup. The program runs one turn, then calls `agent.close()`; then the same with `Conversation.close()` alone.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S21/acp_conversation --arg close \
    --check agent_close.turn_error missing --check agent_close.leader_own_group eq true \
    --check agent_close.leader_group_is_programs eq false --check agent_close.child_in_leader_group eq true \
    --check agent_close.alive_before eq '[true, true]' --check agent_close.alive_after eq '[false, false]' \
    --check agent_close.close_seconds lt 5 \
    --check conversation_close.alive_before eq '[true, true]' --check conversation_close.alive_after eq '[false, false]' \
    --check program_survived eq true
  ```
  The server runs as the leader of its own process group, not the program's, and its helper child is in that group. Closing the agent (or only the conversation) signals the whole group, so neither the server nor its helper is left running, and the program itself is not signalled.
- **Close the agent while a turn runs (`S21.close-mid-prompt`, `S21.cleanup`).** `programs/S21/acp_close_mid_prompt.py`: `run()` runs on a thread and the main thread calls `agent.close()`. Two cases, reported as `hang` and `backoff`: a `[hang]` prompt, whose `session/prompt` never answers, closed 1.5 s after the server journals the prompt; and a `[flaky]` prompt, whose first attempt fails with `-32603`, closed 1.5 s into the SDK's 5 s retry back-off.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S21/acp_close_mid_prompt --timeout 300 \
    --check hang.prompts_sent eq 1 --check hang.run_returned eq true --check hang.seconds_after_close lt 2 \
    --check hang.raised.0.type eq ConversationRunError --check hang.raised.1.type eq ACPAgentClosedError \
    --check hang.raised.1.is_runtime_error eq true --check hang.status eq error \
    --check hang.error_codes eq '["ACPAgentClosed"]' \
    --check backoff.prompts_sent eq 1 --check backoff.run_returned eq true --check backoff.seconds_after_close lt 2 \
    --check backoff.raised.1.type eq ACPAgentClosedError --check backoff.status eq error \
    --check backoff.error_codes eq '["ACPAgentClosed"]'
  ```
  In both cases `run()` returns within a fraction of a second of `close()`, the prompt was sent once (the back-off is not slept out and no retry is sent), `run()` raises `ConversationRunError` caused by `ACPAgentClosedError`, the status is `error`, and the one error event has code `ACPAgentClosed`.
- **A Codex binary with file credentials (`S21.file-secrets`, `S21.auth-selection`, `S21.model-selection`, `S21.secrets-env`).** The server is launched by path as `<run>/bin/codex-acp`, the form a pinned install takes. It reports `codex-acp` and offers the auth methods `chat-gpt` and `api-key`. `acp_model="gpt-5.5/high"` (the legacy `<model>/<effort>` form), and `CODEX_HOME` points at an ambient directory. There are two runs:
  - `CODEX_API_KEY` only, no isolation.
  - A ChatGPT `CODEX_AUTH_JSON` plus `CODEX_API_KEY` and a Gemini `GOOGLE_APPLICATION_CREDENTIALS_JSON`, with `acp_isolate_data_dir=True`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S21/acp_conversation --arg codex \
    --check runs.api_key.status eq finished --check runs.api_key.auth_methods_used.0 eq api-key \
    --check runs.api_key.codex_home_is_ambient eq true --check runs.api_key.env_has_codex_api_key eq true \
    --check runs.api_key.config_calls.0 eq model=gpt-5.5 --check runs.api_key.config_calls.1 eq reasoning_effort=high \
    --check runs.api_key.session_modes.0 eq agent-full-access --check runs.api_key.current_model_id eq gpt-5.5 \
    --check runs.api_key.supports_switch eq true \
    --check runs.chatgpt_file.status eq finished --check runs.chatgpt_file.auth_methods_used.0 eq chat-gpt \
    --check runs.chatgpt_file.codex_home_is_ambient eq false --check runs.chatgpt_file.codex_home_under_conversation eq true \
    --check runs.chatgpt_file.codex_home_files contains auth.json --check runs.chatgpt_file.auth_file_mode eq 0o600 \
    --check runs.chatgpt_file.env_has_codex_auth_blob eq false --check runs.chatgpt_file.env_has_google_creds_path eq false \
    --check runs.chatgpt_file.acp_dir.0 eq codex
  ```
  For Codex:
  - The combined model id is split into `model` and `reasoning_effort` config options (the fake tags `reasoning_effort` with category `thought_level`, as codex-acp does), `current_model_id` is the bare `gpt-5.5`, and the session mode is `agent-full-access`.
  - A ChatGPT `auth.json` wins over the API key.
  - With isolation, `CODEX_HOME` moves to `<persistence_dir>/acp/codex`, where `auth.json` is written with mode 0600; the blob itself never reaches the env.
  - Gemini's credential is not materialised for Codex.
- **Model discovery and settings (`S21.model-discovery`, `S21.settings`).** `discover_acp_models(ACPAgentSettings(acp_server="custom", acp_command=...))` runs against:
  - `configOptions` models;
  - the legacy `models` block;
  - a server that demands a key, without the key and then with it passed as a secret;
  - a missing binary.

  After that, `ACPAgentSettings.create_agent()` drives a turn.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S21/acp_conversation --arg discovery \
    --check config_options.agent_name eq fake-acp --check config_options.current_model_id eq m1 \
    --check config_options.models len-eq 2 --check legacy.models len-eq 2 --check legacy.current_model_id eq m1 \
    --check needs_key.error.code eq ACPAuthRequired --check with_key_secret.models contains premium \
    --check with_key_secret.error missing --check missing_binary.code eq ACPSpawnError \
    --check probe_dirs_left len-eq 0 --check leftover_processes eq 0 \
    --check custom_without_command contains "acp_command must be set" --check claude_default_command.0 eq npx \
    --check created.type eq ACPAgent --check created.acp_model eq m2 --check created.isolate eq true \
    --check created_status eq finished --check created_current_model eq m2
  ```
- **Reasoning effort (`S21.effort`, `S21.effort-switch`, `S21.model-discovery`, `S21.settings`).** `programs/S21/acp_effort.py` runs `fake_acp.py` with `FAKE_ACP_EFFORT=1`: model `m1` offers a `thought_level` select (`effort`: `low`/`medium`/`high`, server default `medium`, reset by a model switch) and `m2` offers none. It drives:
  - `ACPAgent(acp_model="m1", acp_effort="high")` for one turn, then `switch_acp_effort("low")` live, `"ultra"` and a blank level, `switch_acp_model("m2")`, `switch_acp_effort("low")` on `m2`, `switch_acp_model("m1")`, and another turn;
  - `acp_effort="ultra"` at construction, which `m1` does not offer;
  - `switch_acp_effort("high")` on a conversation that has not run, then its first turn;
  - a server named `codex-acp` with `acp_model="gpt-5.5/high"`, alone and with `acp_effort="low"`;
  - `switch_acp_effort` on a regular `Agent` conversation;
  - `discover_acp_models` and `ACPAgentSettings(acp_effort="low")`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S21/acp_effort --timeout 180 \
    --check start_error missing --check start.config_calls.0 eq model=m1 --check start.config_calls.1 eq effort=high \
    --check start.current_effort eq high --check start.available_efforts len-eq 3 --check start.hint_effort eq high \
    --check switched.config_calls.0 eq effort=low --check switched.current_effort eq low --check switched.acp_effort eq low \
    --check switched.same_session eq true --check switched.persisted.acp_effort eq low --check switched.persisted.hint_effort eq low \
    --check unoffered_error contains "Reasoning effort 'ultra' is not offered for the current model" \
    --check blank_error contains "effort must be a non-empty string" \
    --check after_refused.config_calls len-eq 0 --check after_refused.current_effort eq low --check after_refused.acp_effort eq low \
    --check on_m2.current_model_id eq m2 --check on_m2.current_effort eq null --check on_m2.available_efforts len-eq 0 \
    --check on_m2.acp_effort eq low --check on_m2_error contains "offers no reasoning effort setting" \
    --check back_on_m1.config_calls.0 eq model=m1 --check back_on_m1.config_calls.1 eq effort=low --check back_on_m1.current_effort eq low \
    --check next_turn_error missing --check next_turn.status eq finished --check next_turn.prompts eq 1 --check next_turn.same_session eq true \
    --check skipped_error missing --check skipped.status eq finished --check skipped.config_calls len-eq 1 \
    --check skipped.current_effort eq medium --check skipped.acp_effort eq ultra --check skipped.warned eq true \
    --check deferred.processes_started eq 0 --check deferred.acp_effort eq high --check deferred.hint_effort eq high \
    --check deferred.session_id eq null --check deferred.persisted.acp_effort eq high --check deferred.blank_error contains "non-empty" \
    --check deferred_error missing --check deferred_started.config_calls.0 eq effort=high --check deferred_started.current_effort eq high \
    --check legacy.suffix.current_model_id eq gpt-5.5 --check legacy.suffix.config_calls.1 eq reasoning_effort=high --check legacy.suffix.current_effort eq high \
    --check legacy.explicit.current_model_id eq gpt-5.5 --check legacy.explicit.config_calls.1 eq reasoning_effort=low --check legacy.explicit.current_effort eq low \
    --check native_error eq "ValueError: switch_acp_effort is only supported for ACP conversations." \
    --check discovery.error eq null --check discovery.current_model_id eq m1 --check discovery.current_effort eq medium \
    --check discovery.available_efforts len-eq 3 --check discovery.efforts_by_model.m1 len-eq 3 --check discovery.efforts_by_model.m2 len-eq 0 \
    --check settings_agent_effort eq low --check settings_roundtrip_effort eq low
  ```
  What this shows:
  - At session start the SDK sets the model, then the effort through the option tagged `thought_level`; `current_effort` and `available_efforts` come from the server's reply.
  - A live switch is one `set_config_option(effort)` on the same session, and `acp_effort` plus the `acp_current_effort` hint land in `base_state.json`.
  - A level the model does not offer, a blank level and a model with no effort option raise `ValueError` without a server call or a change.
  - On `m2` the session reports no effort while `acp_effort` stays `low`; back on `m1` (whose effort the server reset to `medium`) the SDK re-applies `low`. The next turn runs in the same session.
  - At start, an effort the model does not offer is skipped with a warning and the turn runs at the server default.
  - Before the first run, the switch starts no subprocess; the first session applies it (no model is pinned, so only the effort is set).
  - A legacy `gpt-5.5/high` id is split for codex-acp, `current_model_id` is the bare `gpt-5.5`, and an explicit `acp_effort` wins over the suffix.
  - Discovery reports the default model's effort and the levels of every model.

  The server's view of this is `F09.acp-effort-deferred`, `F09.acp-effort-live`, `F09.acp-effort-unoffered` and `F09.acp-effort-model-switch` (`POST /api/conversations/{id}/switch_acp_effort` calls `switch_acp_effort`).
- **A model the ACP server refuses with an internal error (`S21.model-switch-refusal`, `S21.model-switch`).** `programs/S21/acp_model_refusal.py`: `fake_acp.py` offers `m1`, `m2` and `busy`, and answers `set_config_option(model)` for `busy` and the unlisted `unlisted-x` with `-32603` (`FAKE_ACP_INTERNAL_ERROR_MODELS`). A conversation on `m1` runs a turn, then `switch_acp_model` tries `unlisted-x`, `busy` and `no-such-model` (refused with `-32602`), then switches to `m2` and runs a second turn. The same is repeated on a server named `codex-acp` with the legacy ids `unlisted-x/high` and `busy/high`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S21/acp_model_refusal \
    --check fake.start_status eq finished --check fake.listed eq '["busy", "m1", "m2"]' \
    --check fake.unlisted-x.type eq ValueError --check fake.unlisted-x.code eq -32603 \
    --check fake.unlisted-x.message contains "'unlisted-x', which is not one of the session's models (busy, m1, m2)" \
    --check fake.unlisted-x.sent eq '["unlisted-x"]' --check fake.unlisted-x.current_model_id eq m1 \
    --check fake.busy.type eq RequestError --check fake.busy.code eq -32603 --check fake.busy.current_model_id eq m1 \
    --check fake.no-such-model.type eq ValueError --check fake.no-such-model.code eq -32602 \
    --check fake.no-such-model.message contains "rejected set_config_option(model)" \
    --check fake.switch_m2.type eq null --check fake.switch_m2.current_model_id eq m2 --check fake.after_status eq finished \
    --check codex.unlisted-x_high.type eq ValueError --check codex.unlisted-x_high.sent eq '["unlisted-x"]' \
    --check codex.unlisted-x_high.current_model_id eq m1 \
    --check codex.busy_high.type eq RequestError --check codex.busy_high.sent eq '["busy"]' \
    --check codex.after_status eq finished
  ```
  Each refused id reached the server once and changed nothing. The `-32603` refusal of an unlisted id is a `ValueError` (the caller's choice, which the agent server answers as 400) whose message names the session's models and carries the server's `[-32603] Internal error`; for the listed `busy` it stays the server's `RequestError` (5xx on the server). A legacy `/high` suffix is judged by its bare id, which is what is sent. The server's view is `F09.acp-model-live-unknown`.
- **Traces of an ACP turn (`S21.tracing`).** `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` points at the local collector from `programs/S20/otlp.py`. The user's message contains the secret value.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S21/acp_traced \
    --check status eq finished --check turn_spans eq 1 --check turn_type eq LLM --check turn_agent_kind eq acp \
    --check turn_acp_server eq custom --check turn_acp_model eq m2 --check turn_under_conversation eq true \
    --check turn_output_has_reply eq true --check turn_input_masked eq true \
    --check tool_span_names contains "List files" --check tool_span_names contains "Read README" \
    --check tool_call_ids contains t1-list --check tools_under_turn eq true --check tool_output_recorded eq true \
    --check secret_in_acp_spans eq false
  ```
- **Provider registry (`S21.provider-registry`).** Reuses the S19 catalog program: launch commands pin the catalog versions, detection works by agent name and by command, and `antigravity` is a native provider outside the install catalog whose launcher `agy` is matched only by its exact basename. Then, over the network, every pinned package version must exist on npm.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S19/acp_catalog \
    --check providers len-eq 7 --check commands_pin_catalog.claude-code eq true --check commands_pin_catalog.codex eq true \
    --check native_commands.antigravity eq '["agy", "acp"]' --check catalog_is_npm_providers eq true \
    --check antigravity.default.command eq '["agy", "acp"]' \
    --check by_command.agy eq antigravity --check by_command.bin_agy eq antigravity --check by_command.legacy missing \
    --check by_agent_name.claude-agent-acp eq claude-code --check by_command.npx_codex eq codex --check by_command.custom missing
  control-sdk program S19/acp_catalog --arg npm --check pins ge 7 --check missing_pins len-eq 0
  ```
- **Live handshake with every `npx` provider (`S21.handshake-live`, `S21.provider-registry`).** Network, no account. For each provider in the install catalog, `ACPAgentSettings(acp_server=KEY)` resolves the default `npx` command, and `discover_acp_models` runs the real server's handshake with a bogus API key. kimi-code also gets `KIMI_MODEL_NAME`/`KIMI_MODEL_API_KEY`, and opencode gets `OPENCODE_API_KEY`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S21/live_handshake --timeout 900 \
    --check all_ok eq true --check failed len-eq 0 \
    --check probes.claude-code.current_in_models eq true --check probes.codex.current_in_models eq true \
    --check probes.gemini-cli.current_in_models eq true --check probes.pi.current_in_models eq true
  ```
  Antigravity is not probed: its `agy` binary is installed by the user (none here) and needs a Google sign-in. Here all six `npx` providers passed in about 90 s: claude-agent-acp 0.119.2, codex-acp 2.2.2, gemini-cli 0.46.0, Kimi Code CLI 0.38.0, OpenCode 1.18.23 and pi-acp 0.0.33 (the versions the install catalog pins).
- **Example 40 with Claude Code (`S21.live-turn`, `S21.step`, `S21.ask-agent`, `S21.usage-cost`), blocked: needs `ANTHROPIC_API_KEY` (optionally `ANTHROPIC_BASE_URL` for a LiteLLM proxy), plus `npx` and network for the image URL.** Run it from the repo root. The agent lists the `openhands-sdk/openhands/sdk/agent/` files, describes the python.org image and answers the `ask_agent` question. The example prints `EXAMPLE_COST` twice, then `Done!`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk exec --expect-output "ask_agent response:" --expect-output "Done!" -- python examples/01_standalone_sdk/40_acp_agent_example.py
  ```
- **A remote client's cache keeps a finished ACP tool call (`S21.remote-tool-call-merge`).** `programs/S21/remote_events_merge.py` builds a `RemoteEventsList` on an `httpx.Client` whose `httpx.MockTransport` serves `GET .../events/search` (no server runs). The history is 99 other `ACPToolCallEvent`s, then the start (`in_progress`) and end of call `calc`, which the cache also receives live through `add_event()`; `reconcile()` then pages the same 101 events, page 1 ending with the start. Four scenarios: page 2 answers 503 (end `completed`, output `42`), the same with a `failed` end (output `boom`), both pages answer, and a new call `fresh` that arrives only through `reconcile()`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S21/remote_events_merge \
    --check page2_fails.before.0.status eq completed \
    --check page2_fails.after.0.status eq completed --check page2_fails.after.0.raw_output eq 42 \
    --check page2_fails.entries eq 1 --check page2_fails.added eq 0 \
    --check page2_fails_failed.after.0.status eq failed --check page2_fails_failed.after.0.raw_output eq boom \
    --check all_pages.after.0.status eq completed --check all_pages.after.0.raw_output eq 42 --check all_pages.added eq 0 \
    --check new_call.after.0.status eq completed --check new_call.after.0.raw_output eq 7 --check new_call.entries eq 1
  ```
  Expected: the cached call stays `completed` with `42` (and `failed` with `boom`) after `reconcile()`, still one entry, and reconciling history the cache already holds adds 0 events; the new call collapses to one `completed` entry. Known failure (reproduced 2026-12-21, [#7671](https://github.com/OpenHands/software-agent-sdk/issues/7671)): when page 2 fails, the replayed start overwrites the cached terminal event, so the call reads `in_progress` with `raw_output` `null` (both for `completed`/`42` and `failed`/`boom`) and `reconcile()` returns 1; with both pages loaded the call ends `completed`/`42` but `reconcile()` returns 2 for history the cache already held. The new call works (one `completed` entry, output `7`). The in-place merge in `RemoteEventsList._add_event_unsafe` drops the start's id from the seen set when the end replaces it, so the start replays.

## Gotchas

- `pyproject.toml` `addopts` deselects `acp_live`; a plain `pytest tests/sdk/agent` silently skips the conformance probes. They are skipped (not failed) when `npx` or the npm registry is unreachable. CI runs them in a separate non-required `acp-live-tests` job.
- The first live run downloads the ACP packages through `npx` and is slow (about 2 minutes here for six providers); `acp_startup_timeout` (90 s) can trip on a cold npm cache for the example.
- Example 40 is not in `_EXCLUDED_EXAMPLES`, so it runs on the `test-examples` label; it needs network for `npx` and for the image URL, and its first prompt assumes the current directory is the repo root.
- The SDK auto-approves every ACP permission request: `set_confirmation_policy` and security analyzers do not gate ACP tool calls, and the server runs in `bypassPermissions` (claude) or `agent-full-access` (codex) mode by default.
- `agent.llm` is a sentinel; cost and tokens come from the server's usage notifications. Some servers report no cost, in which case it is estimated from tokens (in US dollars, from LiteLLM's price for `acp_model`; cached reads, cached writes and thought tokens are priced too) or, when LiteLLM has no price for the model, stays 0 with a warning `No LiteLLM pricing for ACP model '<model>' - cost stays 0 for this session` (once per model per process).
- `ACPProviderInfo.available_models` and `default_model` are deprecated since 1.54.0 (removal in 1.59.0); ask the server through `discover_acp_models()` instead. The conformance test emits these `DeprecatedWarning`s.
- Inherited `npm_*` env vars are stripped from the subprocess env, so a parent `npm run` context does not leak into `npx`. A registry or proxy the environment sets only through `npm_config_*` is therefore not seen by a provider start; `~/.npmrc` is.
- `npx` providers install into the SDK's own npm cache (`npm_config_cache`: `npm-cache` beside the conversation store), not `~/.npm`. Refreshing the user's cache changes nothing for a provider start, and the failing start does not say which cache it used ([#6809](https://github.com/OpenHands/software-agent-sdk/issues/6809)).
- Always call `agent.close()` (example 40 does it in `finally`); the atexit fallback is best-effort.
- On Windows, `close()` stops only the process the agent spawned. A server started through an npm `.cmd` shim (`npx.cmd`) runs under a `cmd.exe` wrapper, and the `node.exe`/`codex.exe` processes it started keep running until the program exits ([#7467](https://github.com/OpenHands/software-agent-sdk/issues/7467)). This is Windows-only: on Linux the `S21.cleanup` bullet reaps the server's whole process group, and this machine cannot reproduce it.
- `ACPAgent.mcp_config` takes the server map itself (`{"files": {"command": ...}, "search": {"url": ..., "headers": {...}}}`). The `{"mcpServers": {...}}` wrapper fails validation with `Extra inputs are not permitted`. Remote servers are forwarded only when the ACP server advertises `mcpCapabilities.http`/`sse` in `initialize`.
- `conversation.ask_agent()` before the first `run()` starts the ACP session (lazy init) and forks it. Only `ACPAgent.ask_agent()` on an agent with no session raises `RuntimeError`.
- Any `-32000` error is classified `ACPAuthRequired` (it is ACP's auth-required code), at init and per turn. A server that uses `-32000` for other failures is reported as an auth problem.
- `supports_runtime_model_switch` is false for an unrecognised server, but `switch_acp_model()` still issues `set_config_option(model)` and works when the server accepts it.
- A credential-free handshake with kimi-code needs `KIMI_MODEL_NAME` and `KIMI_MODEL_API_KEY` (its `KIMI_API_KEY` is read only from `config.toml`). Without them `session/new` returns `-32000 Authentication required`.
- ACP turn and tool spans mask secrets, but the generic `conversation.send_message` span records the user's message as typed, so a secret pasted into a message shows up there.
- When the ACP server sends a `usage_update` with `cost`, the SDK records the delta of the cumulative amount per session. A server that reports per-turn rather than cumulative cost is under-counted. Once a session has reported a cost (even 0), its later turns are never estimated from tokens, even a turn whose update carries no cost.
- Only `initialize` is retried at startup (once, with a fresh subprocess, after a timeout or a dropped connection). A permanent `initialize` stall therefore takes about twice `acp_startup_timeout` (180 s with the 90 s default) before `ACPStartupTimeout`; a stall in `spawn`, `authenticate`, `session/new`, `session/load` or `session/configure` fails after one timeout, and the next `run()` starts a fresh subprocess. The message names the stalled stage and the server: `ACP startup timed out after Ns during <stage> (server: <acp_server, provider key or command basename>) waiting for ...` (`S21.timeouts-retry`).
