# Events and the event log

Everything a conversation does is an immutable `Event` (a frozen, `extra="forbid"` pydantic model with `id`, `timestamp`, `source` in `agent`/`user`/`environment`/`hook`, and `parent_id`) appended to `conversation.state.events`, an `EventLog` that writes each event as its own JSON file when persistence is on. Events serialize with a `kind` discriminator, so `Event.model_validate_json(text)` turns any saved event file back into the right subclass. The subset that the LLM sees (`SystemPromptEvent`, `MessageEvent`, `ActionEvent`, `ObservationEvent`, `UserRejectObservation`, `AgentErrorEvent`, `CondensationSummaryEvent`) are `LLMConvertibleEvent`s with `to_llm_message()`; `LLMConvertibleEvent.events_to_messages(events)` folds them into a `Message` list, merging parallel tool calls of one LLM response into one assistant message and adjacent user messages into one. An SDK user can then hand that list to `llm.format_messages_for_llm(...)` (Chat Completions) or `llm.format_messages_for_responses(...)` (Responses API) to get the exact OpenAI-shaped payload. The other events record control flow and telemetry: `PauseEvent`, `InterruptEvent`, `ConversationStateUpdateEvent`, `ConversationErrorEvent`, `Condensation`/`CondensationRequest`, `SecurityAnalysisEvent`, `ConfirmationDecisionEvent` (a caller's approval or rejection of the actions waiting for confirmation; see `S13.confirm-decision-approve`), `HookExecutionEvent`, `StreamingDeltaEvent`, `TokenEvent`, `LLMCompletionLogEvent`, `ACPToolCallEvent`.

Source: `openhands-sdk/openhands/sdk/event/`, `openhands-sdk/openhands/sdk/conversation/event_store.py`, `openhands-sdk/openhands/sdk/conversation/events_list_base.py`, `openhands-sdk/openhands/sdk/conversation/persistence_const.py`, `openhands-sdk/openhands/sdk/conversation/state.py`, `openhands-sdk/openhands/sdk/utils/models.py`

Needs: `tmux`; live bullets need `DEEPSEEK_API_KEY`

Examples: `examples/01_standalone_sdk/36_event_json_to_openai_messages.py`

## Sub-features

- `S05.event-base`: every event gets a fresh id and an ISO 8601 timestamp in UTC with an explicit offset (`...+00:00`, whatever the process time zone), is frozen (assignment raises), rejects unknown fields, and rejects the reserved id `__root__`. Unit: `tests/sdk/event/test_event_immutability.py`, `tests/sdk/event/test_event_serialization.py::test_extra_fields_forbidden`, `tests/sdk/conversation/test_event_tree.py::test_event_id_cannot_equal_reserved_root_sentinel`. Example: none. Real-LLM: none.
- `S05.naive-stored-timestamp`: a saved event file whose `timestamp` has no UTC offset (naive, the form older event files carry) is read as the local time of the reading process and served in UTC with `+00:00`, so a reopened log holds one timestamp form; the file on disk is left as it is. Server: `F06.naive-stored-timestamp`. Unit: `tests/sdk/conversation/test_event_store.py::test_legacy_naive_timestamp_is_read_as_utc`, `::test_non_iso_timestamp_is_read_unchanged` (a timestamp that is not ISO 8601 is served unchanged). Example: none. Real-LLM: none.
- `S05.json-roundtrip`: each event type dumps to JSON with its `kind` and `Event.model_validate_json` restores the same subclass and fields (system prompt, action, observation, message, agent error, condensation in both the current and the legacy list format, condensation request). Unit: `tests/sdk/event/test_event_serialization.py`, `tests/sdk/utils/test_discriminated_union.py`. Example: `examples/01_standalone_sdk/36_event_json_to_openai_messages.py`. Real-LLM: none.
- `S05.to-llm-message`: each `LLMConvertibleEvent` turns into one `Message` with the right role; an `ActionEvent` whose `action` is `None` (non-executable) still round-trips and matches its observation. Unit: `tests/sdk/event/test_events_to_messages.py`, `tests/sdk/event/test_non_executable_action_event.py`. Example: `examples/01_standalone_sdk/06_interactive_terminal_w_reasoning.py`. Real-LLM: none.
- `S05.events-to-messages`: `events_to_messages` merges `ActionEvent`s sharing an `llm_response_id` into one assistant message (keeping the first event's reasoning and Responses reasoning item), merges consecutive plain user messages (not ones with tool calls, a tool call id or a name), and merges a condensation summary into the adjacent user message. A call of the batch that failed argument validation (an `ActionEvent` with no action, followed by its `AgentErrorEvent`, between sibling actions) does not split it: the batch stays one assistant message carrying every call, and the error becomes that call's tool result next to its siblings' results, so a saved history with such a batch reopens into a request providers accept. Unit: `tests/sdk/event/test_events_to_messages.py`, `tests/cross/test_validation_error_batch_resume.py`. Example: `examples/01_standalone_sdk/36_event_json_to_openai_messages.py`. Real-LLM: `tests/integration/tests/a01_unmatched_tool_use.py` through `a08_parallel_wrong_order.py` (API compliance of the produced history).
- `S05.batch-user-input`: a user message logged inside a parallel tool batch (sent from a callback between the batch's actions or between its results) is moved, in the messages `events_to_messages` builds, to after the batch's last tool result, so the next request carries the assistant turn, every tool result, then the user's words (merged into one user message); the event log keeps its order, and a batch whose results are not all in leaves the message where it was logged. Unit: `tests/sdk/event/test_events_to_messages.py::test_user_input_during_tool_batch_follows_all_results`, `::test_user_input_inside_an_unfinished_batch_keeps_its_place`. Example: none. Real-LLM: none.
- `S05.system-prompt-blocks`: a `SystemPromptEvent` with static and dynamic context becomes system content blocks in a fixed order, so the static block stays cacheable. Unit: `tests/sdk/event/test_dynamic_context_message_sequence.py`. Example: none. Real-LLM: none.
- `S05.openai-format`: the `Message` list from saved events formats into Chat Completions messages (`llm.format_messages_for_llm`) or Responses `instructions` plus input items (`llm.format_messages_for_responses`). Unit: `tests/sdk/llm/test_responses_serialization.py`. Example: `examples/01_standalone_sdk/36_event_json_to_openai_messages.py`. Real-LLM: none.
- `S05.unmatched-actions`: `ConversationState.get_unmatched_actions(events)` lists actions with no observation, rejection or matching `AgentErrorEvent`, ignores non-executable actions, and so prevents re-running a finished action after a crash. Unit: `tests/sdk/conversation/test_get_unmatched_actions.py`. Example: none. Real-LLM: none.
- `S05.event-log-append`: `EventLog.append` assigns consecutive indexes, rejects duplicate ids, supports negative indexing and `get_index`/`get_id`, serializes concurrent appends from threads, and does not rescan the directory on every append. Unit: `tests/sdk/conversation/test_event_store.py`. Example: none. Real-LLM: none.
- `S05.event-log-files`: the file name is `event-NNNNN-<event_id>.json` (5-digit minimum, wider past 99999), writer and reader agree on it, and a cold reload of more than 100k events works. Unit: `tests/sdk/conversation/test_event_store.py::test_event_filename_writer_reader_agree`, `::test_event_log_cold_reload_past_100k_events`, `::test_event_log_large_index_formatting`. Example: `examples/01_standalone_sdk/36_event_json_to_openai_messages.py` (reads `events/event-*.json`). Real-LLM: none.
- `S05.event-log-recovery`: missing files, corrupted JSON, index gaps, stale indexes, sidecar files and file-store exceptions are tolerated or reported without losing the rest of the log; another writer's appends are picked up. Unit: `tests/sdk/conversation/test_event_store.py`, `tests/sdk/conversation/local/test_state_serialization.py::test_conversation_state_corrupted_event_handling`. Example: none. Real-LLM: none.
- `S05.resume-tool-gone`: a persisted conversation reopens after the module that defined one of its custom tools is gone: the stored `SystemPromptEvent` keeps its id and loads without that tool, with a warning naming it (`SystemPromptEvent leaves out stored tool 'qa_echo' (kind 'QaEchoTool')`), the file on disk is left as it is, and the tool's action and observation files load as `UnreadableEventFile` stand-ins. The SDK does not drop the tool from the agent: a resumed agent without it is refused (`Cannot resume conversation: tools were removed mid-conversation`), one that still names it fails on `send_message()` with `KeyError: "ToolDefinition 'qa_echo' is not registered"`, and one whose program registers its own tool of that name runs a new message to `finished`. Server: `F27.custom-tool-missing-on-resume`. Unit: `tests/sdk/event/test_event_serialization.py::test_system_prompt_event_loads_without_stored_tools_it_cannot_load`, `tests/sdk/conversation/local/test_resume_damaged_event_file.py::test_conversation_resumes_when_stored_system_prompt_names_unknown_tool`. Example: none. Real-LLM: none.
- `S05.event-cache`: deserialized events are cached, so repeated iteration does not re-read and re-parse files. Unit: `tests/sdk/conversation/test_event_store.py::test_event_cache_eliminates_repeated_deserialization`, `::test_event_cache_survives_across_multiple_iterations`. Example: none. Real-LLM: none.
- `S05.event-tree`: events carry `parent_id`; `path_to_root` walks a branch, detects cycles, and `append` rejects a parent that does not exist. Unit: `tests/sdk/conversation/test_event_tree.py`. Example: none. Real-LLM: none. (Branch navigation from the conversation API is `S04.fork-branch`.)
- `S05.visualize`: each event has a Rich `visualize` rendering: action summaries, truncated system-prompt tool parameters, without mutating the event. Unit: `tests/sdk/event/test_action_event_summary.py`, `tests/sdk/event/test_system_prompt_event_visualize.py`, `tests/sdk/conversation/test_visualizer.py`. Example: `examples/01_standalone_sdk/26_custom_visualizer.py`. Real-LLM: none.
- `S05.error-classification`: `ConversationErrorEvent` and `AgentErrorEvent` carry a `FailureKind` classification derived from the error code before the detail text; a sensitive detail is classified without being serialized. An `LLMTimeoutError` whose detail is a hard timeout (`LLM hard timeout after ...`) or carries the exhausted-timeout summary (`did not return a complete response within the LLM timeout`, `S02.timeouts`) is `config`, not retryable, `user_action=settings`; a timeout that did not use the whole LLM timeout (`Connection timed out.`, `Request timed out.`) stays `transient`, retryable, `user_action=retry`, and so does an `LLMNoResponseError` from a run whose replies were all content-free. Unit: `tests/sdk/event/test_error_classification.py` (`test_exhausted_llm_timeout_points_to_settings_not_retry` and the timeout cases for the timeouts), `tests/sdk/llm/test_llm_timeout.py::test_hard_timeouts_stop_retrying_after_the_timeout_budget`, `tests/sdk/conversation/local/test_empty_response_retry.py::test_exhausted_empty_completions_end_as_retryable_error`. Example: none. Real-LLM: none.
- `S05.streaming-delta`: `StreamingDeltaEvent` holds a `content` and `reasoning_content` token delta, dumps with its `kind` and round-trips through JSON; it is transient (published by the agent server for WebSocket clients, never appended to the event log). Unit: `tests/sdk/event/test_streaming.py`. Example: none. Real-LLM: none.
- `S05.completion-log-event`: `LLMCompletionLogEvent` carries a completion log (filename, JSON data, model, usage id) as an event; the agent server emits it for remote conversations. Unit: `tests/sdk/event/test_llm_completion_log_event.py`. Example: none. Real-LLM: none.
- `S05.token-event`: with `litellm_extra_body={"return_token_ids": True}` (vLLM), the agent emits a `TokenEvent` with prompt and response token ids. Unit: **none (untested)**. Example: none. Real-LLM: none.
- `S05.resume-transcript`: `render_resume_transcript(events)` renders user and assistant messages, tool uses with status and I/O, and ACP tool calls into one text transcript (for re-bootstrapping an ACP session), or `None` when nothing relevant exists. Unit: `tests/sdk/event/test_resume_transcript.py`. Example: none. Real-LLM: none.

## How to get to it (agent POV)

- `from openhands.sdk.event import Event, LLMConvertibleEvent, MessageEvent, ActionEvent, ObservationEvent, SystemPromptEvent, ...`; `Event.model_validate_json(path.read_text())`: `S05.event-base`, `S05.json-roundtrip`.
- `event.to_llm_message()` and `LLMConvertibleEvent.events_to_messages([...])`: `S05.to-llm-message`, `S05.events-to-messages`, `S05.batch-user-input`, `S05.system-prompt-blocks`.
- `llm.format_messages_for_llm(messages)`, `llm.format_messages_for_responses(messages)`, `llm.uses_responses_api()`: `S05.openai-format`.
- `conversation.state.events` (an `EventLog`, a `Sequence[Event]`), `Conversation(callbacks=[fn])` receiving each event, and the files `<persistence_dir>/<id.hex>/events/event-NNNNN-<event_id>.json`: `S05.event-log-*`, `S05.event-cache`, `S05.event-tree`, `S05.naive-stored-timestamp`.
- `ConversationState.get_unmatched_actions(events)`: `S05.unmatched-actions`.
- `event.visualize` (a Rich `Text`), `str(event)`: `S05.visualize`.
- `openhands.sdk.event.resume_transcript.render_resume_transcript`: `S05.resume-transcript`. `openhands.sdk.event.error_classification.classify_error`: `S05.error-classification`.
- `LLM(litellm_extra_body={"return_token_ids": True})` against vLLM: `S05.token-event`.
- Env read by example 36 before importing the SDK: `LOG_JSON`, `LOG_TO_FILE`, `LOG_DIR`, `LOG_LEVEL` (set by `os.environ.setdefault`), plus `LLM_API_KEY`, `LLM_MODEL`, `LLM_BASE_URL`.

## Driving it

Preconditions:
- `uv sync --dev` has run; `control-sdk` is on `PATH` (`export PATH="$PWD/.agents/skills/verify-sdk/scripts:$PATH"`). `sdk-map run` does both.
- `tmux` on `PATH` (the conversations use `TerminalTool`).
- Live bullets: `DEEPSEEK_API_KEY` exported.

- **A conversation's events, saved and reloaded (`S05.event-base`, `S05.json-roundtrip`, `S05.to-llm-message`, `S05.events-to-messages`, `S05.openai-format`, `S05.unmatched-actions`, `S05.event-log-files`, `S05.event-cache`, `S05.event-tree`, `S05.visualize`, `S05.resume-transcript`).** A scripted agent writes a file with the terminal, reads it back with two parallel tool calls from one LLM response, and finishes; a program then reloads the saved event files the way a user's program would.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  CID=$(control-sdk conversation new --script S05/write_and_read.json --field id)
  control-sdk conversation send "$CID" --text "Write notes.txt with two lines, then read it back" --run \
    --check execution_status eq finished --check last_agent_message eq "notes.txt has two lines"
  control-sdk conversation events "$CID" --kind ActionEvent --check count eq 4
  control-sdk program S05/reload_events --arg "$CID" \
    --check event_files eq 10 --check file_names_ok eq true --check roundtrip_equal eq true \
    --check reopened_same_log eq true --check path_to_root eq 10 --check iteration_cached eq true \
    --check frozen eq true --check extra_forbidden eq true --check root_id_rejected eq true \
    --check action_events eq 4 --check assistant_messages_with_tool_calls eq 3 \
    --check chat_roles.0 eq system --check responses_instructions eq true \
    --check responses_item_types contains function_call_output \
    --check unmatched_actions eq 0 --check transcript_mentions_command eq true
  ```
  Ten event files named `event-NNNNN-<id>.json`, each restoring to an equal event of the same kind; four actions from three LLM responses fold into three assistant messages with tool calls; the Chat Completions payload starts with the system message and the Responses payload carries `instructions` and `function_call_output` items; nothing is left unmatched.
- **A parallel batch with a call that fails validation (`S05.events-to-messages`, `S06.view-atomicity`).** A scripted agent asks for three tools in one LLM response; the middle `file_editor` call has no `path`, so it fails validation and its `AgentErrorEvent` sits between the sibling actions. A program reopens the saved log and builds the next request from it.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  CID=$(control-sdk conversation new --script-json '[{"tools":[{"tool":"terminal","args":{"command":"echo one"}},{"tool":"file_editor","args":{"command":"view"}},{"tool":"terminal","args":{"command":"echo three"}}]},{"finish":"done"}]' --field id)
  control-sdk conversation send "$CID" --text "Run the three tools" --run --check execution_status eq finished
  control-sdk program S05/batch_errors --arg "$CID" \
    --check batch_calls eq 3 --check rejected_calls eq 1 --check error_matches_rejected eq true \
    --check batch_assistant_messages eq 1 --check batch_assistant_tool_calls eq 3 \
    --check answered_right_after eq true --check every_call_answered_in_order eq true \
    --check view_cuts_inside_batch eq 0
  ```
  One assistant message carries all three calls and is followed by their three tool messages (the validation error is one of them), and every call is answered before the next assistant turn. The view offers no condensation cut inside the batch (`S06.view-atomicity`).
- **A user message sent inside a tool batch (`S05.batch-user-input`).** A scripted agent asks for two `think` calls in one response; a conversation callback sends a user message when it sees the first `ActionEvent` (between the calls) and another at the first `ObservationEvent` (between the results). The program records the second LLM request.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S05/batch_interjection \
    --check status eq finished --check requests eq 2 \
    --check log.1 eq action:call_0_0 --check log.2 eq "user:between calls" --check log.4 eq result:call_0_0 \
    --check log.5 eq "user:between results" --check log.6 eq result:call_0_1 \
    --check after_batch_roles eq '["assistant", "tool", "tool", "user"]' \
    --check batch_calls eq '["call_0_0", "call_0_1"]' --check tool_results eq '["call_0_0", "call_0_1"]' \
    --check last_user_texts eq '["between calls", "between results"]'
  ```
  Expected: the log keeps both messages where they landed, while the request sends one assistant message with both calls, both tool results right after it, then one user message with both texts.
- **Timestamps in a non-UTC time zone (`S05.event-base`, `S05.naive-stored-timestamp`).** A program running with `TZ=Asia/Kolkata` (UTC+05:30, so local time and UTC differ) builds a fresh event and reads a finished conversation's saved events; it then rewrites one saved message event with the same instant as naive local wall-clock time and reopens the conversation.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  CID=$(control-sdk conversation new --script S05/write_and_read.json --field id)
  control-sdk conversation send "$CID" --text "Write notes.txt" --run --check execution_status eq finished
  control-sdk program S05/timestamps --arg "$CID" --arg Asia/Kolkata \
    --check local_offset_hours eq 5.5 --check fresh_tz_utc eq true --check fresh_timestamp matches '[+]00:00$' \
    --check saved_events eq 10 --check saved_all_utc eq true \
    --check naive_written not-contains + --check naive_on_disk eq true \
    --check served_timestamp matches '[+]00:00$' --check served_same_instant_utc eq true
  ```
  Expected: the fresh event and all ten saved events carry UTC timestamps ending in `+00:00` although the process is five and a half hours ahead of UTC; the event rewritten as naive Kolkata time stays naive on disk (its wall-clock time five and a half hours after the original) and is served by the reopened log as the original UTC timestamp, so the naive value was read as local time.
- **Control-flow and telemetry events (`S05.error-classification`, `S05.streaming-delta`, `S05.completion-log-event`).** A scripted authentication failure ends the run with a classified `ConversationErrorEvent`; the other event types round-trip.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  CID=$(control-sdk conversation new --script-json '[{"error": "LLMAuthenticationError", "message": "invalid api key"}]' --field id)
  control-sdk conversation send "$CID" --text hi --run --allow-error --check execution_status eq error
  control-sdk conversation events "$CID" --kind ConversationErrorEvent \
    --check count eq 1 --check events.0.code eq LLMAuthenticationError --check events.0.failure_kind eq auth
  control-sdk program S05/event_types \
    --check roundtrip.conversation_error eq true --check roundtrip.agent_error eq true \
    --check roundtrip.streaming_delta eq true --check roundtrip.completion_log eq true \
    --check auth_kind eq auth --check rate_limit_kind eq rate_limit --check code_beats_detail eq internal \
    --check secret_in_classification eq false
  ```
- **LLM failures that end a run (`S05.error-classification`).** A conversation whose real `LLM` (`openai/gpt-4o-mini`) talks to `programs/S02/fake_provider.py`: an endpoint that never answers (`timeout=1`, `num_retries=5`), and an endpoint whose every reply is content-free (`num_retries=2`); then `classify_error` on the text of one quick timeout.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S05/llm_failures --arg exhausted \
    --check hard_timeout.status eq error --check hard_timeout.requests eq 2 --check hard_timeout.errors eq 1 \
    --check hard_timeout.code eq LLMTimeoutError --check hard_timeout.detail contains "within the LLM timeout of 1s" \
    --check hard_timeout.classification.kind eq config --check hard_timeout.classification.retryable eq false \
    --check hard_timeout.classification.user_action eq settings \
    --check content_free.status eq error --check content_free.errors eq 1 --check content_free.code eq LLMNoResponseError \
    --check content_free.classification.kind eq transient --check content_free.classification.retryable eq true \
    --check content_free.classification.user_action eq retry \
    --check single_quick_timeout.kind eq transient --check single_quick_timeout.retryable eq true
  ```
  The timed-out run's `ConversationErrorEvent` points the user at the LLM settings rather than at another identical attempt; the content-free run's event stays a retryable transient failure.
- **A run of quick timeouts (`S05.error-classification`).** The same conversation with a streamed `LLM` whose every stream stalls past `stream_idle_timeout=0.3`, far inside `timeout=30` (`num_retries=3`, `await conversation.arun()`).
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S05/llm_failures --arg quick \
    --check quick_timeout.status eq error --check quick_timeout.requests eq 3 --check quick_timeout.errors eq 1 \
    --check quick_timeout.code eq LLMTimeoutError \
    --check quick_timeout.classification.kind eq transient --check quick_timeout.classification.retryable eq true \
    --check quick_timeout.classification.user_action eq retry
  ```
  Expected: the stalls never come near the LLM timeout, so the event stays `transient`, retryable, `user_action=retry`, like any timeout that did not use the whole LLM timeout.
- **Concurrent appends (`S05.event-log-append`).** Four threads append 40 events to a finished conversation's log, as two parts of one program would.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  CID=$(control-sdk conversation new --script S05/write_and_read.json --field id)
  control-sdk conversation send "$CID" --text "Write notes.txt" --run --check execution_status eq finished
  control-sdk program S05/event_log --arg "$CID" \
    --check appended eq 40 --check indexes_consecutive eq true --check duplicate_rejected eq true \
    --check negative_index_ok eq true --check lookup_ok eq true --check events eq 50
  ```
- **A damaged log (`S05.event-log-recovery`).** One saved event file of a finished conversation is corrupted (then, on a fresh run, deleted) and the conversation is reopened, as a program finds it after a crash or a bad copy.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  CID=$(control-sdk conversation new --script S05/write_and_read.json --field id)
  control-sdk conversation send "$CID" --text "Write notes.txt" --run --check execution_status eq finished
  control-sdk program S05/damaged_log --arg "$CID" --arg corrupt \
    --check reopen_error missing --check lost_beyond_damaged eq 0 --check stand_ins eq 1
  ```
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  CID=$(control-sdk conversation new --script S05/write_and_read.json --field id)
  control-sdk conversation send "$CID" --text "Write notes.txt" --run --check execution_status eq finished
  control-sdk program S05/damaged_log --arg "$CID" --arg delete \
    --check reopen_error missing --check lost_beyond_damaged eq 0
  ```
  Expected: the conversation reopens with every readable event, and the damaged file is reported once in the log. A corrupted, empty or deleted event file does not stop the reopen. The event log reads an unreadable file as a `ConversationErrorEvent` stand-in (code `UnreadableEventFile`) with the same id and place, so the event count is unchanged.
- **A custom tool's module gone on resume (`S05.resume-tool-gone`).** The program writes a module `qa_gone_tools` that registers a custom `qa_echo` tool. A child process that can import it starts a persisted conversation whose scripted agent calls `qa_echo` and finishes. The program then deletes the module and resumes the conversation in a second child process that cannot import it, as a program restarted without the tool's package does, three ways: `replace` (the program imports its own `qa_echo`, a different class in another module), `keep` (the agent still lists `Tool(name="qa_echo")`, nothing registers it) and `drop` (the agent leaves the tool out).
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S05/tool_module_gone --arg replace \
    --check start.status eq finished --check start.events_after eq 6 \
    --check resume.first_kind eq SystemPromptEvent --check same_prompt eq true \
    --check resume.prompt_tools eq '["finish"]' --check warned_left_out eq true \
    --check resume.status eq finished --check resume.events_after eq 9
  control-sdk program S05/tool_module_gone --arg keep \
    --check resume.first_kind eq SystemPromptEvent --check same_prompt eq true --check warned_left_out eq true \
    --check resume.error_in eq send_message --check resume.run_error contains "'qa_echo' is not registered"
  control-sdk program S05/tool_module_gone --arg drop \
    --check resume.load_error contains "tools were removed mid-conversation" --check warned_left_out eq true
  ```
  Expected: the stored system prompt is read with its own id and without `qa_echo`, and the warning names the tool. With a `qa_echo` registered again, the resumed conversation takes the new message and finishes (6 events become 9). Keeping the unregistered tool fails on `send_message()`, and leaving it out is refused when the conversation opens, so a program that lost a tool's package registers a tool of that name to go on.
- **The same, live (`S05.json-roundtrip`, `S05.events-to-messages`, `S05.openai-format`).** A real model does the task its own way; the reload must hold for whatever it produced.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --llm deepseek-flash --field run)
  CID=$(control-sdk conversation new --field id)
  control-sdk conversation send "$CID" --run \
    --text "Create notes.txt containing the lines alpha and beta using the terminal, show it with cat, then finish." \
    --check execution_status eq finished
  control-sdk exec --expect-output alpha --expect-output beta -- cat notes.txt
  control-sdk program S05/reload_events --arg "$CID" \
    --check roundtrip_equal eq true --check reopened_same_log eq true --check unmatched_actions eq 0 \
    --check responses_item_types contains function_call
  ```
- **Example 36 (`S05.json-roundtrip`, `S05.openai-format`).** Live.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --llm deepseek-flash --field run)
  control-sdk exec --model-env --expect-output "messages" -- python examples/01_standalone_sdk/36_event_json_to_openai_messages.py
  ```
  The example runs two turns with persistence, reloads every `events/event-*.json`, and logs either `Chat Completions messages:` or `Responses input:` with the formatted JSON.
- **API compliance of produced histories (`S05.events-to-messages`).** Live. The same malformed-history patterns as `S02.error-mapping`: each one the provider rejects must surface as a typed SDK error.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --llm deepseek-flash --field run)
  control-sdk program S02/api_compliance \
    --check patterns len-eq 8 --check rejections_typed eq true \
    --check results.unmatched_tool_use.error_type eq LLMMalformedConversationHistoryError
  ```
- **System prompt blocks (`S05.system-prompt-blocks`).** The saved `SystemPromptEvent` of a conversation with agent context turns into system content blocks, static first.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S05/system_prompt_blocks --check blocks_ge_2 eq true --check static_first eq true \
    --check dynamic_has_suffix eq true --check static_has_suffix eq false
  ```
- **TokenEvent (`S05.token-event`), blocked.** Needs a vLLM endpoint that returns `prompt_token_ids`; no recipe reaches it.

## Gotchas

- Example 36 sets `LOG_JSON`, `LOG_TO_FILE`, `LOG_DIR` and `LOG_LEVEL` with `setdefault` before importing the SDK; values already in your environment win, so a stale `LOG_DIR` sends the logs elsewhere.
- The formatted payload is logged, not printed: with `LOG_JSON=true` it lands in the JSON log under the example's log dir, so look there rather than at stdout.
- Which branch example 36 takes depends on `llm.uses_responses_api()`: `LLM(api_mode=...)` when set, otherwise whether the model's feature table lists Responses support. Run it with two models to cover both formatters.
- Event timestamps are UTC strings with `+00:00`; compare them as datetimes, not as strings, when one side may come from elsewhere (an old event file read with `Event.model_validate_json` directly keeps its naive value; only the `EventLog` converts it).
- Events are frozen: code that tries to edit an event in a callback raises a pydantic validation error. Build a new event instead.
- `events_to_messages` asserts that parallel `ActionEvent`s after the first in a batch have empty `thought`; hand-built event lists that break this raise `AssertionError` (`test_assertion_error_for_non_empty_thought_in_parallel_calls`).
- Unknown `kind` values (an event class from a module that is not imported) fail deserialization; import custom event or tool modules before loading old event files.
- No failing tests were found in this family's commands at 4cc0582.
