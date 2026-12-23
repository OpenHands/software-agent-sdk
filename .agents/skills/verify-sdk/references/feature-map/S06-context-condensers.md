# Agent context, system prompt, condensers and memory

An SDK user shapes what the model sees in three places. `Agent(agent_context=AgentContext(...))` adds skills (triggered knowledge appended to a user message, or always-on repo skills in the system prompt), a `system_message_suffix` and `user_message_suffix`, the names and descriptions of available secrets, the current date and time, and, with `load_memory=True`, the agent-maintained `MEMORY.md` indexes from `~/.openhands/memory/` and `<workspace>/.openhands/memory/`. The system prompt itself comes from a registry of prompt sections (default or planning preset, model-specific sections for GPT-5 and Codex, vendor files for Claude and Gemini, an identity line from `~/.openhands/SOUL.md`) or from `Agent(system_prompt=...)` / `system_prompt_filename=...` / `system_prompt_kwargs=...`, and is emitted once as a `SystemPromptEvent` split into a static, cacheable block and a dynamic block. `Agent(condenser=...)` keeps long conversations within limits: before each LLM call the condenser looks at the current `View` of events and either passes it through or emits a `Condensation` event that forgets a range of events and inserts a summary. `LLMSummarizingCondenser(llm=..., max_size=240, max_tokens=None, keep_first=2)` summarizes with a separate LLM when the event count, the token count or an explicit `CondensationRequest` (from `conversation.condense()` or a context-window error) calls for it, and falls back to a hard context reset if summarizing fails; `NoOpCondenser` never condenses; `PipelineCondenser` chains condensers. Condensation never splits an action from its observation, a parallel batch, or an Anthropic thinking tool loop.

Source: `openhands-sdk/openhands/sdk/context/agent_context.py`, `openhands-sdk/openhands/sdk/context/memory.py`, `openhands-sdk/openhands/sdk/context/prompts/`, `openhands-sdk/openhands/sdk/context/condenser/`, `openhands-sdk/openhands/sdk/context/view/`, `openhands-sdk/openhands/sdk/event/condenser.py`, `openhands-sdk/openhands/sdk/agent/base.py`, `openhands-sdk/openhands/sdk/conversation/impl/local_conversation.py`

Needs: `llm`, `tmux`

Examples: `examples/01_standalone_sdk/14_context_condenser.py`, `examples/01_standalone_sdk/55_persistent_memory.py`, `examples/01_standalone_sdk/03_activate_skill.py`

## Sub-features

- `S06.context-suffixes`: `AgentContext(system_message_suffix=..., user_message_suffix=...)` appends text to the system prompt and to user messages; empty values add nothing. Unit: `tests/sdk/context/test_agent_context.py`. Example: `examples/01_standalone_sdk/03_activate_skill.py`. Real-LLM: none.
- `S06.context-skills`: repo skills (no triggers) go into the system prompt and triggered skills into the user message whose text matches a trigger (case-insensitive), with already-activated skills skipped; `disabled_skills` drops named skills and duplicate names are rejected. Skill loading and discovery are family S07. Unit: `tests/sdk/context/test_agent_context.py`. Example: `examples/01_standalone_sdk/03_activate_skill.py`. Real-LLM: `tests/integration/tests/t09_invoke_skill.py`.
- `S06.context-secrets`: secret names and descriptions (never values) from `AgentContext(secrets=...)` and the conversation's secret registry are listed in the system prompt; raw string secrets are redacted on serialization and round-trip through a cipher. Unit: `tests/sdk/context/test_agent_context.py::test_get_system_message_suffix_with_secrets_only`, `tests/sdk/context/test_agent_context_serialization.py`, `tests/sdk/context/prompts/test_prompt_snapshot.py::test_dynamic_context_with_secret_registry`. Example: none. Real-LLM: none.
- `S06.context-datetime`: `current_datetime` (a `datetime` or a string; defaults to now) is rendered in the dynamic part of the system prompt. Unit: `tests/sdk/context/test_agent_context.py::test_get_system_message_suffix_with_datetime_only`, `::test_agent_context_default_datetime`. Example: none. Real-LLM: none.
- `S06.system-prompt-registry`: the built-in prompt is assembled from registered sections (default, planning, and the `project_coordinator` and `project_worker` presets that `system_prompt_filename="system_prompt_project_coordinator.j2"` / `"system_prompt_project_worker.j2"` select; `AgentContext.project_context`, which the agent server sets for a project's members, renders as a `<PROJECT>` block in the dynamic context), its rendering for fixed inputs matches checked-in snapshots, and the static block has no dynamic content. Unit: `tests/sdk/context/prompts/test_prompt_snapshot.py`, `tests/sdk/context/prompts/test_registry.py`, `tests/sdk/context/prompts/test_default_registry.py`, `tests/sdk/context/prompts/test_planning_registry.py`, `tests/sdk/context/prompts/test_project_registry.py`, `tests/sdk/context/prompts/test_section.py`. Example: none. Real-LLM: none.
- `S06.project-prompt-edits`: the project coordinator and worker presets edit the default prompt's wording, and every edit applies to the current default text, so importing the SDK and building any built-in prompt logs no `Default prompt text changed` warning. Unit: `tests/sdk/context/prompts/test_project_registry.py`. Example: none. Real-LLM: none.
- `S06.system-prompt-model-specific`: GPT-5 and GPT-5 Codex models get their own prompt section (detected from the canonical model name or a variant override); Claude and Gemini vendor files are included only for their models. Unit: `tests/sdk/context/test_prompt_model_spec.py`, `tests/sdk/context/test_agent_context_model_specific.py`. Example: none. Real-LLM: none.
- `S06.system-prompt-custom`: `Agent(system_prompt=...)` replaces the built-in prompt; `system_prompt_filename` accepts a relative or absolute template path (missing files raise); `system_prompt_kwargs` feed the template. Unit: `tests/sdk/context/test_prompt_absolute_path.py`, `tests/sdk/context/prompts/test_persona.py::test_inline_system_prompt_wins_over_persona`. Example: none. Real-LLM: none.
- `S06.persona-soul`: a persona replaces the persona sections and keeps capability and dynamic sections; the identity line comes from `~/.openhands/SOUL.md` when present, else a built-in default. Unit: `tests/sdk/context/prompts/test_persona.py`, `tests/sdk/context/prompts/test_prompt_snapshot.py::test_soul_default_snapshot`, `::test_soul_custom_snapshot`. Example: none. Real-LLM: none.
- `S06.memory-load`: with `AgentContext(load_memory=True)` the first `send_message()`/`run()` reads the user and project `MEMORY.md` indexes (user tier first) into the system prompt, truncating whole lines from the top past 6000 characters; empty, unreadable or missing files are treated as absent and never block startup; daily logs are not loaded. Unit: `tests/sdk/context/test_memory.py`, `tests/sdk/conversation/test_local_conversation_memory.py`. Example: `examples/01_standalone_sdk/55_persistent_memory.py`. Real-LLM: none.
- `S06.memory-write-path`: the prompt tells the agent where to write memory, and that path is the same one the loader reads (honoring `OH_PERSISTENCE_DIR`); the resolved memory text is not serialized with the `AgentContext`. Unit: `tests/sdk/context/test_memory.py::test_instructed_write_path_matches_loader_read_path_with_persistence_dir`, `tests/sdk/context/test_agent_context_serialization.py::test_memory_context_excluded_from_serialization`. Example: `examples/01_standalone_sdk/55_persistent_memory.py`. Real-LLM: none.
- `S06.view`: the `View` the condenser sees hides forgotten events, inserts the summary at `summary_offset`, keeps several summaries in order, and always drops `CondensationRequest` events. Unit: `tests/sdk/context/view/test_view.py`, `tests/sdk/context/view/test_view_multi_summary.py`, `tests/sdk/context/view/test_view_append_event.py`. Example: none. Real-LLM: none.
- `S06.view-atomicity`: forgetting never splits an action from its observation, a parallel tool batch (from its first action to its last, even when a validation error sits between them), or a tool loop (needed for Anthropic thinking blocks), and observations stay unique. Unit: `tests/sdk/context/view/properties/`, `tests/sdk/context/view/test_view_batch_atomicity.py`, `tests/sdk/context/view/test_view_condensation_batch_atomicity.py`, `tests/sdk/context/view/test_view_tool_loop_boundaries.py`, `tests/sdk/context/view/test_manipulation_indices.py`, `tests/sdk/context/view/test_view_manipulation_indices.py`. Example: none. Real-LLM: `tests/integration/tests/c01_thinking_block_condenser.py`.
- `S06.observation-dispositions`: `get_observation_dispositions(events)` (from `openhands.sdk.context.view`) returns one `ObservationDisposition(tool_call_id, canonical_event_id, out_of_view_event_ids)` per tool call, in input order, without changing the events: the first observation-like outcome (observation, rejection or `AgentErrorEvent`) is canonical and later ones are out of view, exactly the observations the `View` keeps. A recovery-synthesized `AgentErrorEvent` carries `recovery_reason` (`"server_restart"`, set by the agent server; `None` otherwise), which survives a JSON round trip. Unit: `tests/sdk/context/view/test_observation_disposition.py`, `tests/sdk/event/test_event_serialization.py`. Example: none. Real-LLM: none.
- `S06.summarizing-size`: `LLMSummarizingCondenser(max_size=N, keep_first=K)` condenses once the view exceeds N events, keeping the first K events and a tail, and summarizes the forgotten middle (building on the previous summary, sent in full, and on each forgotten action's tool arguments; known failure #7489: the summary LLM gets a 500-character preview of the previous summary and only each action's class name); `keep_first` must be below `max_size // 2`. Unit: `tests/sdk/context/condenser/test_llm_summarizing_condenser.py`. Example: `examples/01_standalone_sdk/14_context_condenser.py`. Real-LLM: `tests/integration/tests/c05_size_condenser.py`.
- `S06.summarizing-tokens`: with `max_tokens` (or the agent LLM's effective input limit, whichever is smaller) the condenser triggers on token count and forgets enough events to get under it. Unit: `tests/sdk/context/condenser/test_llm_summarizing_condenser.py::test_condense_with_token_limit_exceeded`, `::test_token_limit_uses_stricter_configured_or_agent_limit`, `tests/sdk/context/condenser/test_utils.py`. Example: none. Real-LLM: `tests/integration/tests/c04_token_condenser.py`.
- `S06.summarizing-reasons`: request, event-count and token reasons combine and the most aggressive condensation wins; `minimum_progress` (default 0.1) rejects condensations that forget too little. Unit: `tests/sdk/context/condenser/test_llm_summarizing_condenser.py::test_most_aggressive_condensation_chosen`, `::test_minimum_progress_threshold_not_met`. Example: none. Real-LLM: none.
- `S06.soft-vs-hard`: a soft requirement (size) with no valid range to forget leaves the view unchanged and the run continues; a hard requirement (explicit request, token pressure) with no valid range triggers a hard context reset. Unit: `tests/sdk/context/condenser/test_llm_summarizing_condenser.py::test_condense_with_soft_requirement_and_no_condensation_available`, `::test_condense_with_hard_requirement_and_no_condensation_available`, `tests/sdk/context/condenser/test_rolling_condenser.py`. Example: none. Real-LLM: `tests/integration/tests/c03_delayed_condensation.py`.
- `S06.hard-reset`: when summarizing fails (LLM error or invalid range) the condenser retries a hard context reset up to `hard_context_reset_max_retries` (5), shrinking event text by `hard_context_reset_context_scaling` (0.8) each time, and keeps the leading system prompt. Unit: `tests/sdk/context/condenser/test_llm_summarizing_condenser.py::test_llm_error_triggers_hard_context_reset`, `::test_hard_context_reset_preserves_leading_system_prompt`, `tests/sdk/context/condenser/test_rolling_condenser.py::test_hard_context_reset_condensation_is_returned`. Example: none. Real-LLM: `tests/integration/tests/c02_hard_context_reset.py`.
- `S06.summary-only-reset`: under token pressure, when the range `LLMSummarizingCondenser` would forget holds only previous summaries (the protected prefix, `keep_first` events, fits under `max_tokens` but the prefix plus a summary does not), it does not replace the summary with another one; a hard requirement then makes it reset hard (a `Condensation` with `summary_offset` 1 that forgets the first user message and keeps the system prompt), after which the view settles and the run finishes instead of summarizing again on every step until the iteration limit. Unit: `tests/sdk/context/condenser/test_llm_summarizing_condenser.py::test_token_condensation_resets_when_only_a_summary_can_be_forgotten`, `tests/sdk/conversation/test_condense.py::test_local_conversation_run_recovers_when_only_a_summary_can_be_forgotten`. Example: none. Real-LLM: none.
- `S06.summary-llm-streaming`: the summarizing LLM is a separate `LLM` (own `usage_id` for cost tracking); streaming is switched off for summaries unless the provider requires it, and `extra_body` is not passed. Unit: `tests/sdk/context/condenser/test_llm_summarizing_condenser.py::test_summarization_disables_streaming_when_llm_streams`, `::test_get_condensation_does_not_pass_extra_body`. Example: `examples/01_standalone_sdk/14_context_condenser.py`. Real-LLM: none.
- `S06.summary-llm-router`: a `RouterLLM` (such as `MultimodalRouter`) can be the summarizing condenser's `llm`: summaries go through its routes, and it stays a router with its routes through `model_dump()`/`model_validate()` of the condenser or the agent, and in a persisted conversation reopened from disk, whose `condense()` still summarizes through it (known failure [#7550](https://github.com/OpenHands/software-agent-sdk/issues/7550): every round trip and the reopen turn it into a plain `LLM` with `model=router` and no routes, so the reopened `condense()` fails with `LLM Provider NOT provided`). Unit: **none (untested)**. Example: none. Real-LLM: none.
- `S06.manual-condense`: `conversation.condense()` adds a `CondensationRequest` and calls the condenser directly, recording the `Condensation` it returns, without an agent step (no agent LLM call, no action runs); it raises `ValueError` with setup instructions when there is no condenser or the condenser does not handle requests. Unit: `tests/sdk/conversation/test_condense.py`. Example: none. Real-LLM: none.
- `S06.condense-pending-action`: `conversation.condense()` while an action waits for confirmation (`AlwaysConfirm`) does not run it: the command has not run, no observation is recorded, the status stays `waiting_for_confirmation`, and condense either records a `Condensation` or raises; a later `run()` (approval) runs the action exactly once. Unit: `tests/sdk/conversation/test_condense.py::test_local_conversation_condense_does_not_run_pending_actions`, `::test_local_conversation_condense_keeps_tool_loop_with_pending_action`. Example: none. Real-LLM: none.
- `S06.context-overflow-request`: a context-window or malformed-history error from the LLM becomes a `CondensationRequest` when the condenser handles requests, and is raised (with a warning) otherwise. Unit: `tests/sdk/agent/test_agent_context_window_condensation.py`. Example: none. Real-LLM: `tests/integration/tests/c02_hard_context_reset.py`. (Also listed as `S01.context-overflow`.)
- `S06.condenser-resume`: the state's cached `View` applies condensations incrementally and matches a full rebuild, and the resume path rebuilds it from the reloaded `Condensation` events. Unit: `tests/sdk/conversation/test_state_view_cache.py`. Example: `examples/01_standalone_sdk/14_context_condenser.py`. Real-LLM: none.
- `S06.noop-condenser`: `NoOpCondenser` returns the view unchanged, with or without an agent LLM. Unit: `tests/sdk/context/condenser/test_no_op_condenser.py`. Example: none. Real-LLM: none.
- `S06.pipeline-condenser`: `PipelineCondenser(condensers=[...])` runs condensers in order, stops at the first `Condensation`, and handles requests if any member does. Unit: **none (untested)**. Example: none. Real-LLM: none.
- `S06.agent-reset`: `AgentResetCondenser()` attaches a `condense` tool (`message_to_future_self`, optional, up to 16,384 characters) and otherwise leaves the view alone; a successful sole `condense` call is turned into a `Condensation` on the next step that forgets the earlier active history, including the call itself, and inserts a notice carrying the message verbatim, keeping the system prompt and user messages the agent has not answered (sent while the previous answer or the call was being generated, between the calls of the last response, while `condense` ran, or after its result); `condense` next to other calls returns an error and clears nothing; the reset replays like any condensation, so a reopened conversation has the same view. Unit: `tests/sdk/context/condenser/test_agent_reset_condenser.py`. Example: none. Real-LLM: none.
- `S06.context-warnings`: with `AgentResetCondenser(warning_thresholds=(0.75, 0.8, 0.85, 0.9))` the agent step records a `ContextWarningEvent` (a user-role advisory with the threshold, the estimated input tokens and the model's input limit) before a request that crosses a new threshold, once per threshold per context window; a reset starts a new window; no limit known means no warning; thresholds must ascend within (0, 1]. Unit: `tests/sdk/context/condenser/test_agent_reset_condenser.py::test_context_warning_reports_the_highest_new_threshold_once`, `::test_agent_step_records_warning_before_the_request`. Example: none. Real-LLM: none.
- `S06.agent-reset-emergency`: with `hard_condenser=LLMSummarizingCondenser(...)`, a context-window error or `conversation.condense()` summarizes the old history (`hard_context_reset`) behind an emergency notice and keeps unanswered user input verbatim; when only an earlier summary is left it raises instead of paying for another; without `hard_condenser` the error ends the run and `condense()` raises `ValueError`. Settings: `AgentResetCondenserSettings(warning_thresholds=..., emergency_summary=True)`. Unit: `tests/sdk/context/condenser/test_agent_reset_condenser.py`, `tests/sdk/test_settings.py::test_openhands_agent_settings_dispatches_agent_reset_condenser_payload`. Example: none. Real-LLM: none.

## How to get to it (agent POV)

- `Agent(llm=..., tools=..., agent_context=AgentContext(...))` with `skills`, `system_message_suffix`, `user_message_suffix`, `secrets`, `current_datetime`, `disabled_skills`, `load_user_skills`, `load_public_skills`, `load_project_skills`, `load_memory`: `S06.context-*`, `S06.memory-*`.
- `Agent(system_prompt=..., system_prompt_filename="system_prompt.j2" | "system_prompt_planning.j2" | "system_prompt_project_coordinator.j2" | "system_prompt_project_worker.j2" | path, system_prompt_kwargs={...})`: `S06.system-prompt-*`. Files: `~/.openhands/SOUL.md` (`S06.persona-soul`), `~/.openhands/memory/MEMORY.md` and `<workspace>/.openhands/memory/MEMORY.md` (`S06.memory-load`). `OH_PERSISTENCE_DIR` replaces `~/.openhands`.
- `Agent(condenser=LLMSummarizingCondenser(llm=llm.model_copy(update={"usage_id": "condenser"}), max_size=..., max_tokens=..., keep_first=..., minimum_progress=..., hard_context_reset_max_retries=..., hard_context_reset_context_scaling=...))`: `S06.summarizing-*`, `S06.soft-vs-hard`, `S06.hard-reset`, `S06.summary-llm-streaming`; `llm=` may be a `RouterLLM` (`openhands.sdk.llm.router`): `S06.summary-llm-router`.
- `from openhands.sdk.context.condenser import NoOpCondenser, PipelineCondenser, LLMSummarizingCondenser, CondenserBase, RollingCondenser`: `S06.noop-condenser`, `S06.pipeline-condenser`; subclass `RollingCondenser` for a custom condenser.
- `Agent(condenser=AgentResetCondenser(warning_thresholds=..., hard_condenser=LLMSummarizingCondenser(...)))`: the agent calls `condense` itself; `ContextWarningEvent` in `openhands.sdk.event`: `S06.agent-reset`, `S06.context-warnings`, `S06.agent-reset-emergency`.
- `conversation.condense()`: `S06.manual-condense`. Events: `Condensation(forgotten_event_ids, summary, summary_offset)`, `CondensationRequest`, `CondensationSummaryEvent` in `openhands.sdk.event`: `S06.view`.
- Settings path: `OpenHandsAgentSettings(condenser=LLMSummarizingCondenserSettings(enabled=True, max_size=...))` builds the same condenser (family S19).

## Driving it

Preconditions:
- `uv sync --dev` has run; `control-sdk` is on `PATH` (`export PATH="$PWD/.agents/skills/verify-sdk/scripts:$PATH"`). `sdk-map run` does both.
- `tmux` on `PATH` (the condenser conversations use `TerminalTool`).
- Live bullets: `DEEPSEEK_API_KEY` exported.

The programs under `programs/S06/` record every scripted LLM call (`recorder.py`, a `TestLLM` subclass), so checks read the exact system blocks, user messages and summary prompts the SDK sent.

- **What the model is sent from an `AgentContext` (`S06.context-suffixes`, `S06.context-skills`, `S06.context-secrets`, `S06.context-datetime`).** A conversation whose context has an always-on skill, a keyword skill, a disabled skill, both suffixes, two secrets and a fixed date runs three scripted turns: the keyword (in another case), the keyword again, and a plain message.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/context_prompt \
    --check llm_calls eq 3 --check system_blocks eq 2 \
    --check static_has_sys_suffix eq false --check dynamic_has_sys_suffix eq true \
    --check repo_skill_in_dynamic eq true --check repo_skill_in_static eq false \
    --check disabled_skill_in_prompt eq false --check keyword_skill_body_in_system eq false \
    --check keyword_skill_listed eq true \
    --check secret_names_in_dynamic len-eq 2 --check secret_description_in_dynamic eq true \
    --check secret_value_sent eq false --check secret_in_plain_dump eq false \
    --check secret_in_cipher_dump eq false --check secret_after_cipher_roundtrip eq true \
    --check secret_in_persisted_state eq false \
    --check datetime_in_dynamic eq true --check datetime_in_static eq false \
    --check turn1_has_skill eq true --check turn1_has_user_suffix eq true \
    --check turn2_has_skill eq false --check turn2_has_user_suffix eq true \
    --check turn3_has_user_suffix eq true --check activated_skills len-eq 1 \
    --check activated_skills.0 eq cat-voice --check duplicate_rejected eq true \
    --check blank_user_suffix missing
  ```
  The system message has two blocks: the static prompt, then the dynamic block with the repo skill, the `<available_skills>` entry for the keyword skill, the secret names and description (never a value), the date and the suffix. The keyword skill's body arrives once, appended to the first user message that matches; the user suffix is on every turn.
- **Which system prompt is built (`S06.system-prompt-registry`, `S06.system-prompt-model-specific`, `S06.system-prompt-custom`, `S06.persona-soul`).** Scripted one-turn conversations for each way of choosing the prompt; the saved `SystemPromptEvent` is read back. Then a `SOUL.md` is written into the run's `OH_PERSISTENCE_DIR` and a new program picks it up.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/prompt_variants \
    --check default_tags contains SOUL --check default_tags contains SECURITY --check default_tags contains MEMORY \
    --check static_same_across_contexts eq true --check static_has_dynamic_values eq false \
    --check dynamic_has_values eq true --check soul_default eq true \
    --check planning_differs eq true --check planning_tags contains PLAN_STRUCTURE \
    --check project_coordinator_tags contains ROUTING --check project_coordinator_tags contains BRIEFS \
    --check project_coordinator_tags not-contains CODE_QUALITY --check project_coordinator_context eq true \
    --check project_worker_tags contains WHO_IS_SPEAKING --check project_worker_tags contains YOUR_REPORT \
    --check project_worker_tags contains CODE_QUALITY --check project_worker_context eq true \
    --check plain_gpt5_section eq false --check gpt5_gpt5_section eq true --check gpt5_preamble eq true \
    --check codex_gpt5_section eq true --check codex_preamble eq false \
    --check canonical_gpt5_section eq true --check override_preamble eq true \
    --check claude_vendor eq '["Claude-Specific"]' --check gemini_vendor eq '["Gemini-Specific"]' \
    --check gpt4o_vendor len-eq 0 --check gpt4o_baseline eq true \
    --check inline_starts eq true --check inline_has_default_tags eq false \
    --check template_rendered eq "Team blue prompt for test-model." \
    --check missing_template_error eq FileNotFoundError --check missing_relative_error eq FileNotFoundError \
    --check inline_and_file_error eq ValidationError \
    --check persona_starts eq true --check persona_tags not-contains SOUL --check persona_tags not-contains ROLE \
    --check persona_tags contains SECURITY --check persona_tags contains MEMORY
  control-sdk exec -- sh -c 'printf "%s\n" "You are Bob, a terse build engineer." > "$OH_PERSISTENCE_DIR/SOUL.md"'
  control-sdk program S06/prompt_variants --check soul_custom eq true --check soul_default eq false
  ```
- **The project presets' wording edits (`S06.project-prompt-edits`).** A fresh interpreter builds the default, planning, project coordinator and project worker prompts with `Agent(system_prompt_filename=...)` and counts the `Default prompt text changed` warnings it logged.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/prompt_warnings --check prompts_built eq 4 \
    --check worker_troubleshooting_mentions_report eq true --check wording_warning_count eq 0
  ```
  Expected: no warning; the worker's `<TROUBLESHOOTING>` block asks in its report, and no preset edit targets text the default prompt no longer has.
- **Persistent memory (`S06.memory-load`, `S06.memory-write-path`).** User and project `MEMORY.md` indexes (and a daily log) are written to disk; conversations with `AgentContext(load_memory=True)` start over them, then over an oversized user index, then over an empty project index and an unreadable user index.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/memory \
    --check memory_before_first_message missing --check user_in_prompt eq true \
    --check project_in_prompt eq true --check user_before_project eq true \
    --check daily_log_in_prompt eq false --check memory_in_static eq false \
    --check write_path_advertised eq true --check memory_in_agent_context_dump eq false \
    --check memory_in_persisted_state eq false \
    --check big_first_line_kept eq false --check big_last_line_kept eq true \
    --check big_truncation_notice eq true --check big_partial_lines eq 0 --check big_kept_lines gt 50 \
    --check broken_status eq finished --check broken_has_memory_block eq false
  ```
  The `<MEMORY>` guidance names `$OH_PERSISTENCE_DIR/memory/`, the same directory the loader read.
- **Size-triggered summaries and the view (`S06.summarizing-size`, `S06.summary-llm-streaming`, `S06.view`, `S06.view-atomicity`).** A scripted agent runs ten terminal steps (one a parallel batch of two calls) under `LLMSummarizingCondenser(max_size=10, keep_first=2)` whose own scripted LLM has `stream=True` and an extra body.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/condense --arg size \
    --check status eq finished --check condensations ge 2 \
    --check first_summary eq "SUMMARY-1: echoed steps 0-3." --check first_offset eq 2 \
    --check kept_first_two eq true --check atomic eq true \
    --check view_kinds_head.2 eq CondensationSummaryEvent --check view_summaries eq 1 \
    --check forgotten_in_view eq false --check view_has_request eq false \
    --check summary_reached_agent eq true --check second_builds_on_first eq true \
    --check summary_usage_ids eq '["condenser"]' --check summary_call_streamed eq false \
    --check summary_call_kwargs not-contains extra_body --check summary_roles eq '["system", "user"]'
  ```
- **A router as the summarizing LLM (`S06.summary-llm-router`).** `programs/S06/router_condenser.py`: `LLMSummarizingCondenser(llm=MultimodalRouter(primary, secondary))` with both routes and the agent's LLM on a local OpenAI-compatible endpoint; the condenser and the agent are round-tripped through `model_dump()`/`model_validate()`; a persisted conversation (with a `Cipher`, so the keys survive) runs four commands, is reopened with `agent=None` and condensed; then the same agent condenses in a conversation that is never reopened.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/router_condenser \
    --check original.type eq MultimodalRouter \
    --check control_condense_error eq null --check control_summary_requests eq 1 --check control_condensations.0 eq ROUTED-SUMMARY. \
    --check first_status eq finished \
    --check condenser_roundtrip.type eq MultimodalRouter --check condenser_roundtrip.routes eq '["primary", "secondary"]' \
    --check agent_roundtrip.type eq MultimodalRouter --check reopened.type eq MultimodalRouter \
    --check condense_error eq null --check summary_requests eq 1 --check condensations.0 eq ROUTED-SUMMARY.
  ```
  Expected: the condenser's LLM is still a `MultimodalRouter` with both routes after each round trip and after the reopen, and the reopened conversation's `condense()` makes one summary request and records `ROUTED-SUMMARY.`. Known failure (reproduced 2026-12-14, [#7550](https://github.com/OpenHands/software-agent-sdk/issues/7550)): the control condenses through the router, but `model_dump()` drops every `RouterLLM` field because `LLMSummarizingCondenser.llm` is typed `LLM` (not `SerializeAsAny`), so each round trip and the reopened conversation get a plain `LLM` with `model` `router` and no routes; the reopened `condense()` sends no request and raises `NoCondensationAvailableException: Summarization LLM call failed: litellm.BadRequestError: LLM Provider NOT provided. ... You passed model=router`.
- **Token-triggered summaries (`S06.summarizing-tokens`).** `max_tokens` is three times the system prompt's token count; each command prints about 3 KB.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/condense --arg tokens \
    --check status eq finished --check condensations ge 1 --check events_total lt 200 \
    --check view_under_max_tokens eq true --check atomic eq true --check summary_reached_agent eq true
  ```
- **Reasons, minimum progress and the no-op condenser (`S06.summarizing-reasons`, `S06.view`, `S06.noop-condenser`).** The `View` of a finished 12-step conversation, with and without a `CondensationRequest`, is handed to condensers configured for each reason, as a custom condenser author would.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/condense --arg reasons \
    --check request_view_has_request eq false --check request_view_unhandled eq true \
    --check request_reasons eq '["request"]' --check events_reasons eq '["events"]' \
    --check request_events_tokens_reasons eq '["events", "request", "tokens"]' \
    --check most_aggressive_wins eq true \
    --check minimum_progress_result eq View --check minimum_progress_summary_calls eq 0 \
    --check keep_first_too_big_error eq ValidationError --check noop_same_view eq true
  ```
  Each reason forgets more: the request alone halves the view, the size reason forgets down to `max_size // 2`, and adding a token cap forgets the most; the combination takes the most aggressive.
- **Observation dispositions (`S06.observation-dispositions`).** The events of a finished scripted conversation (a parallel pair of terminal calls, one more call, `finish`), with an `AgentErrorEvent(recovery_reason="server_restart")` for the first call inserted ahead of that call's real observation, as a restarted agent server persists it, and reloaded with `Event.model_validate_json`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/condense --arg dispositions \
    --check recovery_reason_roundtrip eq server_restart --check recovery_reason_default eq null \
    --check tool_calls eq 4 --check dispositions eq 4 --check order_follows_input eq true \
    --check first_canonical_is_recovery eq true --check first_out_of_view_is_real eq true --check others_single eq true \
    --check view_observations_match eq true --check events_unchanged eq true --check actions_only eq 0
  ```
  The recovery outcome, being first, is canonical and the late real result is out of view; the `View` keeps exactly the canonical outcomes, and actions alone have no dispositions.
- **Soft versus hard requirements (`S06.soft-vs-hard`).** With `minimum_progress=0.95` nothing is worth forgetting: size pressure leaves the run alone (no summary call), while `conversation.condense()` (a hard request) resets the context.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/condense --arg soft \
    --check status eq finished --check events gt 10 --check condensations_soft eq 0 \
    --check summary_calls_soft eq 0 --check condensations_after_request eq 1 \
    --check view_kinds_after_request eq '["SystemPromptEvent", "CondensationSummaryEvent"]' --check hard_offset eq 1
  ```
- **Only a summary left to forget (`S06.summary-only-reset`, `S06.summarizing-tokens`).** `LLMSummarizingCondenser(max_size=100, max_tokens=<prefix + 300>, keep_first=2)`, where the prefix is the system prompt plus a long first user message (measured with `get_total_token_count`), and every summary is about 600 tokens; the scripted agent makes one `think` call with a large thought and then answers, with `max_iteration_per_run=12`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/summary_only \
    --check run_error missing --check execution_status eq finished \
    --check agent_calls eq 2 --check summarizer_calls eq 2 --check condensations len-eq 2 \
    --check condensations.0.summary_offset eq 2 --check condensations.0.forgets_first_user_message eq false \
    --check condensations.1.summary_offset eq 1 --check condensations.1.forgets_first_user_message eq true \
    --check condensations.1.forgets_system_prompt eq false
  ```
  Expected: the first condensation summarizes after the protected prefix (`summary_offset` 2); with that summary the prefix is over the limit and only the summary is left to forget, so the next one is a hard reset (`summary_offset` 1, the first user message forgotten, the system prompt kept); the view then fits, the agent's second call answers and the run finishes with two summary calls, not one per iteration.
- **A summary with no text (`S06.summarizing-size`, `S06.soft-vs-hard`).** `LLMSummarizingCondenser(max_size=10, keep_first=2)` over nine scripted terminal steps while the summary LLM answers every call with no text (`""`); then the same with only whitespace (`" "`).
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/condense --arg empty-summary \
    --check empty.status eq finished --check empty.summary_calls ge 1 \
    --check empty.empty_summary_condensations eq 0 --check empty.forgotten eq 0 \
    --check blank.status eq finished --check blank.empty_summary_condensations eq 0 --check blank.forgotten eq 0
  ```
  Expected: size pressure is a soft requirement, so with no usable summary the view stays as it was (nothing forgotten, no `Condensation`), as when there is nothing worth forgetting. Known failure (reproduced 2026-11-19, [#6957](https://github.com/OpenHands/software-agent-sdk/issues/6957)): both runs record two condensations whose summary is `""` (or `" "`) and forget 15 events between them; `LLMSummarizingCondenser` takes any successful reply's first text block as the summary. The issue's trigger is an empty reply with `finish_reason="length"`; the scripted LLM answers with `finish_reason="stop"`, which the condenser does not read either.
- **What the summary LLM is sent (`S06.summarizing-size`).** `LLMSummarizingCondenser(max_size=10, keep_first=2)` over nine scripted terminal steps with no thought, each command `true ARG-MARKER-<i>` (the marker is only in the arguments; the output is empty), and a first summary of 1410 characters between `SUMMARY-1-HEAD` and `SUMMARY-1-TAIL`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/condense --arg summary-input \
    --check status eq finished --check summary_calls eq 2 --check first_forgotten_actions ge 1 \
    --check first_input_args_missing len-eq 0 \
    --check second_input_has_summary_head eq true --check second_input_has_summary_tail eq true
  ```
  Expected: the first summary call is sent each forgotten action's arguments (its `ARG-MARKER-<i>`), and the second is sent the first summary in full, so a summary can record what was already done. Known failure (reproduced 2026-12-12, [#7489](https://github.com/OpenHands/software-agent-sdk/issues/7489)): the summary calls are made and the run finishes, but none of the four forgotten actions' markers reaches the first call (each action is `ActionEvent (agent)` / `Thought: ` / `Action: TerminalAction`), and the second call has the summary's head but not its tail: `_generate_condensation` builds its input from `str(event)`, where `ActionEvent.__str__` drops the tool arguments and `CondensationSummaryEvent` inherits `LLMConvertibleEvent.__str__`, which cuts the text to `N_CHAR_PREVIEW` (500).
- **Hard context reset (`S06.hard-reset`).** The summary LLM fails on the normal path and on the first reset attempt, then answers; with every attempt failing, `condense()` raises and nothing is forgotten.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/condense --arg hard \
    --check summary_calls eq 3 --check retry_shrank eq true --check condensations eq 1 \
    --check summary eq "SUMMARY-H: reset." --check offset eq 1 --check system_prompt_kept eq true \
    --check view_kinds eq '["SystemPromptEvent", "CondensationSummaryEvent"]' \
    --check exhausted_error eq NoCondensationAvailableException --check exhausted_calls eq 3 \
    --check exhausted_condensations eq 0
  ```
  The third summary prompt is shorter than the second: the retry capped each event at 0.8 of the longest one.
- **Manual condense (`S06.manual-condense`).** `conversation.condense()` after a finished run, then another turn; and the `ValueError` without a condenser or with `NoOpCondenser`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/condense --arg manual \
    --check request_events eq 1 --check condensations eq 1 --check view_after lt 12 \
    --check request_in_view eq false --check summary_calls eq 1 --check agent_calls_during_condense eq 0 \
    --check error_after missing --check summary_reached_agent eq true \
    --check none_error contains "No condenser configured" --check none_error contains LLMSummarizingCondenser \
    --check noop_error contains "does not handle condensation requests"
  ```
- **Condense while an action awaits confirmation (`S06.condense-pending-action`).** A scripted agent proposes one terminal command under `AlwaysConfirm`; `conversation.condense()` is called while it waits, then `run()` approves it.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/condense --arg pending \
    --check error missing --check status_before eq waiting_for_confirmation --check ran_before eq false \
    --check ran_after eq false --check observations_after eq 0 --check status_after eq waiting_for_confirmation \
    --check condensed_or_refused eq true --check approve_error missing --check runs_after_approve eq 1
  ```
  Expected: condense leaves the pending command alone and either condenses or raises; approving afterwards runs it once. The agent-server twin is `F10.condense-pending-action` (`POST /condense`).
- **Context-window errors (`S06.context-overflow-request`).** The agent's scripted LLM raises `LLMContextWindowExceedError` mid-task.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/condense --arg overflow \
    --check with_error missing --check with_status eq finished --check with_requests eq 1 \
    --check with_condensations eq 1 --check summary_reached_agent eq true \
    --check without_status eq error --check without_requests eq 0 \
    --check without_error_events eq '["LLMContextWindowExceedError"]'
  ```
- **Resume a condensed conversation (`S06.condenser-resume`).** The conversation is closed after two condensations, reopened from its persisted events by id, and sent another message.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/condense --arg resume \
    --check condensations ge 1 --check reopened_view_matches eq true --check rebuilt_view_matches eq true \
    --check reopened_summaries eq 1 --check error_after_resume missing \
    --check resumed_call_has_summary eq true --check resumed_status eq finished
  ```
- **Pipeline and no-op condensers in a conversation (`S06.pipeline-condenser`, `S06.noop-condenser`).** `PipelineCondenser([NoOpCondenser(), summarizer, second summarizer])` and a bare `NoOpCondenser` over the same long run.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/condense --arg pipeline \
    --check pipeline_handles_requests eq true --check noop_only_pipeline_handles_requests eq false \
    --check pipeline_status eq finished --check pipeline_condensations ge 1 --check pipeline_atomic eq true \
    --check pipeline_second_member_calls eq 0 --check pipeline_condensations_after_request gt 1 \
    --check noop_status eq finished --check noop_condensations eq 0 --check noop_view_len eq 20
  ```
  The second summarizer is never called: the pipeline stops at the first `Condensation`.
- **Agent-controlled reset, scripted (`S06.agent-reset`, `S06.context-warnings`, `S06.agent-reset-emergency`).** A scripted agent with the terminal and `AgentResetCondenser(warning_thresholds=(0.0001, 0.9))` writes `NOTES.md`, answers, is asked to condense, calls `condense` with a message, then reads the note back and finishes; the conversation is reopened from disk. Then: `condense` next to a terminal call; `conversation.condense()` without and with `hard_condenser`; a context-window error on the second turn with `hard_condenser`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/agent_reset --arg scripted \
    --check tools_offered contains condense --check warnings_first_run eq 1 --check warning_reached_model eq true \
    --check error eq null --check status eq finished --check agent_resets eq 1 \
    --check after_has_old_task eq false --check after_has_old_answer eq false \
    --check after_has_message eq true --check after_has_request eq true --check after_first_role eq system \
    --check warnings_total eq 2 --check note_read_back eq true --check resume_same_view eq true \
    --check mixed_condensations eq 0 --check mixed_condense_is_error eq true \
    --check host_condense_without_fallback eq ValueError --check host_condense_with_fallback eq 1 \
    --check host_summary_has_notice eq true --check overflow_error eq null --check overflow_status eq finished \
    --check overflow_summary_sent eq true --check overflow_old_answer_sent eq false --check overflow_pending_last eq true
  ```
  Expected: the request after the reset holds the system prompt, the user's "condense now" message and the notice with the message, and nothing from the first turn; a new window gets its warning again.
- **Agent-controlled reset with a real model (`S06.agent-reset`, `S06.context-warnings`).** Live: the run's model, `max_input_tokens=16384` (`ALLOW_SHORT_CONTEXT_WINDOWS=true`), thresholds 0.6/0.75/0.9 and a real emergency summarizer, works through twelve items, two terminal calls each, keeping notes in `NOTES.md`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --llm deepseek-flash --field run)
  ALLOW_SHORT_CONTEXT_WINDOWS=true control-sdk program S06/agent_reset --arg live \
    --check error eq null --check status eq finished --check warnings ge 1 --check agent_resets ge 1 \
    --check message_to_future_self eq true --check files_done len-eq 12 --check notes_exist eq true
  ```
  Seen 2026-12-13 (deepseek-flash): one warning at 60% (9,868 of 16,384 tokens), then the agent updated its notes and condensed after item 7 with a handoff listing the remaining items; the reset forgot 36 events and the agent finished items 8 to 12 from its notes.
- **Input sent while the model generates (`S06.agent-reset`).** Scripted, async, with a synthetic Chat Completions transport (no network). User message B is logged while the model writes its answer to A, so that answer never saw B. The next request sees B once and the model calls `condense`. After the reset the request must carry the notice, the handoff and B once, without A; the model answers B, and the reopened conversation has the same view.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/agent_reset_inflight \
    --check status eq finished --check ordered eq true --check first_saw_a_only eq true \
    --check deciding_copies eq 1 --check pending_copies eq 1 --check reset eq true \
    --check answered eq true --check reopened eq true
  ```
- **Follow-up while `condense` runs (`S06.agent-reset`).** The first file holds half of the next filename; a callback sends the other half as soon as the SDK records the `condense` action, before its observation. Check both file reads by call ID, that the request after the reset carries the handoff and the follow-up once, and that the active view matches a rebuild from the log. Scripted, then live (the model must read the prefix, call `condense` with the exact first line, and read the second file directly; extra tool calls fail the four-request check).
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S06/agent_reset_followup \
    --check status eq finished --check requests eq 4 --check resets eq 1 --check ordered eq true \
    --check before_pair eq true --check discarded eq true --check system_first eq true \
    --check exact_handoff eq true --check pending_copies eq 1 --check after_pair eq true \
    --check answered eq true --check replay_matches eq true
  export SDK_VERIFY_RUN=$(control-sdk new --llm deepseek-flash --field run)
  control-sdk program S06/agent_reset_followup \
    --check status eq finished --check requests eq 4 --check resets eq 1 \
    --check pending_copies eq 1 --check answered eq true --check replay_matches eq true --check shrank eq true
  ```
  Seen 2026-12-21 (deepseek-flash): 2 of 3 runs passed; the other read the file one extra time (five requests).
- **Summaries from a real model (`S06.summarizing-size`, `S06.manual-condense`, `S06.view-atomicity`).** Live: the agent and the summary LLM are the run's model.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --llm deepseek-flash --field run)
  control-sdk program S06/condense --arg live \
    --check status eq finished --check condensations ge 1 --check summary_nonempty eq true \
    --check atomic eq true --check condensations_after_request gt 1
  ```
- **Example 14 (`S06.summarizing-size`, `S06.condenser-resume`, `S06.summary-llm-streaming`).** Live.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --llm deepseek-flash --field run)
  control-sdk exec --model-env --expect-output "Conversation finished with LLM Summarizing Condenser." -- python examples/01_standalone_sdk/14_context_condenser.py
  ```
  The example runs several turns, serializes and reloads the conversation, and keeps going after the reload.
- **Example 55 (`S06.memory-load`, `S06.memory-write-path`).** Live: session 1 asks the agent to record a decision; session 2 starts over the same workspace.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --llm deepseek-flash --field run)
  control-sdk exec --model-env --expect-output "injected into session 2's system prompt: True" -- python examples/01_standalone_sdk/55_persistent_memory.py
  ```
- **Example 3 (`S06.context-suffixes`, `S06.context-skills`).** Live; also clones the public skills (needs network).
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --llm deepseek-flash --field run)
  control-sdk exec --model-env --expect-output "EXAMPLE_COST" -- python examples/01_standalone_sdk/03_activate_skill.py
  ```
- **Condenser integration tests (`S06.summarizing-size`, `S06.summarizing-tokens`, `S06.soft-vs-hard`, `S06.hard-reset`, `S06.context-overflow-request`).** Live, through the integration runner (c02 to c05).
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --llm deepseek-flash --field run)
  control-sdk exec --model-env -- python tests/integration/run_infer.py --llm-config '{"model": "deepseek/deepseek-flash"}' --eval-ids c02_hard_context_reset,c03_delayed_condensation,c04_token_condenser,c05_size_condenser
  ```
- **Thinking blocks across condensation (`S06.view-atomicity`), blocked.** `c01_thinking_block_condenser` needs an Anthropic model with extended thinking (and its key); with other models it reports a skip.

## Gotchas

- `LLMSummarizingCondenser` raises at construction when `keep_first >= max_size // 2 - 1` leaves no tail; small `max_size` values in experiments hit this.
- Give the condenser LLM its own `usage_id` (`llm.model_copy(update={"usage_id": "condenser"})`), otherwise its cost is merged into the agent's in `conversation_stats`.
- A size trigger (soft requirement) that finds nothing safe to forget silently does nothing; do not expect a `Condensation` exactly at `max_size` events (see c03).
- Example 14 writes `./.conversations` in the current directory and resumes from it.
- Example 55 runs in a temporary workspace, but the user tier is read from `~/.openhands/memory/MEMORY.md` (or `$OH_PERSISTENCE_DIR/memory/`); an existing file there changes what session 1 sees. Set `OH_PERSISTENCE_DIR` to a temp dir for a clean run.
- `~/.openhands/SOUL.md` changes the identity line of every built-in prompt; prompt snapshot tests guard against that, but ad-hoc prompt comparisons do not. Regenerate snapshots with `REGEN_PROMPT_SNAPSHOTS=1 uv run pytest tests/sdk/context/prompts/test_prompt_snapshot.py`.
- `memory_context` is resolved at the first `send_message()`/`run()` (the workspace is not known when `AgentContext` validates), so inspecting `agent.agent_context` before that shows no memory.
- `c01_thinking_block_condenser.py` skips models without `extended_thinking`; models with `reasoning_effort` (OpenAI o-series, GPT-5) produce reasoning items, not thinking blocks.
- `render_template` reports every template load failure as `FileNotFoundError: Prompt file <path> not found`, even when the file exists: a `system_prompt_filename` template with a Jinja syntax error fails at the first `send_message()` with that message (the `TemplateSyntaxError` is only the `__context__`), and when the Jinja bytecode cache (`$OH_PERSISTENCE_DIR/cache/jinja`) cannot be written (disk full) the condenser's `summarizing_system.j2` fails the same way, ending `run()`/`arun()` in ERROR with no LLM call, even for a soft (size) requirement ([#7103](https://github.com/OpenHands/software-agent-sdk/issues/7103), `S06.system-prompt-custom`, `S06.soft-vs-hard`).
- No failing tests were found in this family's commands at 4cc0582.
