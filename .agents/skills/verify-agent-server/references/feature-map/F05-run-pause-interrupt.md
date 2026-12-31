# Run, pause, interrupt and status transitions

How an agent or its host drives the agent loop of an existing conversation:
start it on pending input (`/run`, which returns at once and runs in the
background), stop it at the next step boundary (`/pause`) or cancel the
in-flight model or tool call (`/interrupt`), and follow `execution_status` through
`idle`, `running`, `paused`, `finished`, `error` and `stuck` on the
conversation, the status filters and the events socket. It also covers what a
consumer sees at the edges: a second run while one is active (409), the
server's run capacity (429), the per-run limits that stop a looping agent
(stuck detection and `max_iterations`), unknown ids, and conversations that
were running when the server stopped gracefully or was killed.

Source: `openhands-agent-server/openhands/agent_server/conversation_router.py`, `openhands-agent-server/openhands/agent_server/conversation_service.py`, `openhands-agent-server/openhands/agent_server/event_service.py`, `openhands-agent-server/openhands/agent_server/api.py`, `openhands-sdk/openhands/sdk/conversation/impl/local_conversation.py`, `openhands-sdk/openhands/sdk/conversation/state.py`

Needs: `llm`, `tmux`

Launch: `--config-json '{"max_concurrent_runs": 1}'`

Routes: `POST /api/conversations/{conversation_id}/run`,
`POST /api/conversations/{conversation_id}/pause`,
`POST /api/conversations/{conversation_id}/interrupt`

## Sub-features

- `F05.run-queued`: a message appended with `run: false` leaves the conversation `idle`; `POST /run` returns 200 at once and the agent runs on DeepSeek flash through `running` to `finished`, both transitions pushed on the events socket.
- `F05.run-finished-noop`: `POST /run` on a `finished` conversation without new input returns 200 and the run ends at once: no `execution_status` change on the socket, still `finished`, no new events (no model call).
- `F05.run-new-input`: a new user message moves a `finished` conversation back to `idle`, and `POST /run` runs it to `finished` again.
- `F05.pause-idle`: pausing an idle conversation returns 200, reports `paused` on GET, the status search and count and the events socket, and persists one `PauseEvent`.
- `F05.pause-repeat`: pausing a `paused` conversation again returns 200 and adds no second `PauseEvent`.
- `F05.run-resume-paused`: `POST /run` resumes a `paused` conversation through `running` to `finished`.
- `F05.interrupt-idle`: interrupt with nothing running falls back to pause: `paused`, one `PauseEvent`, no `InterruptEvent`.
- `F05.run-error`: a run whose model provider is unreachable ends in `error` with a `ConversationErrorEvent` (also pushed on the events socket) and is listed by `status=error`.
- `F05.pause-terminal`: pause and interrupt on a `finished` or `error` conversation return 200 and change neither the status nor the event log.
- `F05.run-error-responsive`: a run that fails does not stall the server: other requests keep answering while the error is handled.
- `F05.unknown-id-run`: `POST /run` on an unknown id returns 404.
- `F05.unknown-id-pause`: `POST /pause` and `POST /interrupt` on an unknown id return the documented 404.
- `F05.control-errors`: all three routes answer 401 without or with a wrong session key and 422 for a malformed id, and the idle conversation they targeted is untouched (still `idle`, no `PauseEvent`).
- `F05.archived-refused`: `POST /run`, `/pause` and `/interrupt` on an archived conversation return 404 `Not Found` and leave it untouched (still `idle`, no new event, no `PauseEvent`); after `POST .../unarchive` the same pause is accepted.
- `F05.run-conflict`: `POST /run` while a run is active returns 409 `Conversation already running...`, and the active run keeps going without a second model call.
- `F05.pause-running`: pause during a long model call returns 200 at once; the events socket, status search and event log say `paused`, and `/run` stays 409 while the step is still in flight.
- `F05.pause-running-get`: after a pause during a long model call, `GET /api/conversations/{id}` and `base_state.json` report `paused` like every other view.
- `F05.pause-running-release`: interrupting a paused conversation whose step is still in flight cancels it (`InterruptEvent`), GET catches up to `paused`, and the run slot is free again (a create that needs the slot succeeds).
- `F05.interrupt-running`: interrupt cancels a hanging model call well within the server's 5 s wait: 200, `paused`, an `InterruptEvent` and no `PauseEvent`, pushed on the events socket.
- `F05.run-after-interrupt`: after an interrupt, `POST /run` is accepted at once and the resumed run reaches `finished`.
- `F05.pause-tool-step`: pause while a tool call runs returns 200 at once and the status stays `running` until that step finishes (its observation is recorded); then the loop stops before the next model call: `paused`, one `PauseEvent`, one model request, and a later `/run` resumes it to `finished`.
- `F05.interrupt-tool-call`: interrupt while a tool call runs returns at once: `paused`, an `InterruptEvent`, an `AgentErrorEvent` for the unfinished call (same `tool_call_id`) and no observation; the resumed run sends that error to the model as the tool result and finishes.
- `F05.run-capacity`: with `max_concurrent_runs` 1, `POST /run` on a second conversation returns 429 while the first holds the slot, leaves it `idle`, and succeeds once the first is interrupted.
- `F05.stuck-detected`: with `stuck_detection` on (the default), a run whose model repeats the same tool call ends `stuck` after four identical action/observation pairs (four model calls), with no `ConversationErrorEvent`; GET, `status=stuck` search and count and the events socket say `stuck`.
- `F05.stuck-rerun`: `POST /run` on a `stuck` conversation with no new input returns 200 and resumes it with a fresh stuck-detection window: the model is called again, and a model that keeps looping ends `stuck` again after four more identical action/observation pairs (as the SDK does, `S01.stuck-recover`).
- `F05.stuck-new-input`: a new user message moves a `stuck` conversation to `idle`, and `POST /run` runs it again to `finished`.
- `F05.max-iterations-stop`: a conversation created with `max_iterations: 6` and `stuck_detection: false` whose model never finishes makes exactly six model calls (past the stuck threshold) and ends `error` with exactly one `ConversationErrorEvent` `code: MaxIterationsReached` naming the limit, on REST and the events socket, never `stuck`.
- `F05.max-iterations-resume`: `POST /run` after `MaxIterationsReached` is accepted and gets a fresh budget of six model calls (a second `MaxIterationsReached`), and once the model calls `finish` the next run ends `finished`.
- `F05.restart-running-graceful`: a conversation running at a graceful restart comes back `paused`, with a `PauseEvent` and an `InterruptEvent`.
- `F05.restart-keeps-status`: `finished`, `paused` and `error` statuses survive a restart unchanged.
- `F05.restart-hard-running`: a conversation running when the server is SIGKILLed comes back `error` on the next start, and `/run` resumes it.
- `F05.restart-hard-tool-call`: a conversation SIGKILLed while a tool call runs comes back `error` with one `AgentErrorEvent` for that `tool_call_id` that says where it came from: `recovery_reason` `server_restart` and `classification` `{"kind": "internal", "retryable": false}`, on search, get-one and the events socket replay; an interrupted call's `AgentErrorEvent` has no `recovery_reason`.
- `F05.pause-running-crash`: a pause accepted during a model call survives a SIGKILL: the conversation comes back `paused`, as its persisted `PauseEvent` and status update say, not `error`.
- `F05.pause-during-startup`: a pause that lands while `POST /run` is still making a cold agent ready (the first run after a restart, a stdio MCP server still starting) stops that run: the conversation ends `paused` with a trailing `PauseEvent` and no model call, and the next `/run` makes the call and finishes; an interrupt in the same window does the same with a trailing `InterruptEvent`. The SDK twin is `S04.pause-during-startup`.

## How to get to it (agent POV)

- REST: `POST /api/conversations/{conversation_id}/run` (no body). Returns
  200 `{"success": true}` as soon as the background run is scheduled; 404 for
  an unknown id (or one whose lease another live instance holds); 409
  `Conversation already running. Wait for completion or pause first.`; 429
  `Conversation run limit reached. Retry the request later.`; 409
  `{"detail": "credential_binding_activation_required", "retryable": true}`
  when a required credential binding is missing (credential family); 400 while
  the server shuts down. `/run` also resumes `paused` and `error`
  conversations (a `stuck` one with a fresh stuck-detection window) and approves actions
  waiting for confirmation.
- REST: `POST /api/conversations/{conversation_id}/pause` and
  `POST /api/conversations/{conversation_id}/interrupt` (no body), 200
  `{"success": true}`; 404 for an unknown id. Pause flips `idle` or
  `running` to `paused` and appends a `PauseEvent`; the current step
  finishes first (during a tool step the request returns at once and the
  flip happens when the step ends; `LocalConversation.pause_pending` is true
  meanwhile). Interrupt cancels the
  in-flight async run (`InterruptEvent`, synthetic error observations for
  unfinished actions) and falls back to pause when nothing runs.
- Second views (owned by other families, used here as proof):
  `GET /api/conversations/{conversation_id}` (`execution_status`),
  `GET /api/conversations/search` and `/count` with `status`,
  `GET /api/conversations/{conversation_id}/events/count` with a
  fully-qualified `kind`, `agent_final_response`, and the events socket
  `/sockets/events/{conversation_id}`: `ConversationStateUpdateEvent` frames
  with `key` `execution_status` (plus a `full_state` snapshot on connect and
  after each run), `PauseEvent`, `InterruptEvent`, `ConversationErrorEvent`.
- Other ways to start a run (other families): `initial_message` on create and
  `POST /api/conversations/{conversation_id}/events` with `"run": true`.
- SDK: `RemoteConversation.run(blocking=True, poll_interval, timeout)` posts
  `/run` (a 409 is logged and treated as "already running") and polls until the
  run ends; `RemoteConversation.pause()` and `interrupt()` post the other two
  routes (`openhands-sdk/openhands/sdk/conversation/impl/remote_conversation.py`).
  `LocalConversation.run()/arun()/pause()/interrupt()` implement the
  transitions in-process.
- TypeScript client: `ConversationClient.runConversation`,
  `pauseConversation`, `interruptConversation`
  (`clients/typescript/src/client/conversation-client.ts`) and
  `RemoteConversation.run()` / `pause()`
  (`clients/typescript/src/conversation/remote-conversation.ts`).
- Config: `max_concurrent_runs` (`OH_MAX_CONCURRENT_RUNS`, default 10) caps
  concurrent runs and conversation creation; set with `launch --config-json`.
- Per-conversation run limits, set at create (F04 owns the route) and read
  back on GET: `max_iterations` (default 500, `ge=1`: agent steps per run,
  then `error` with a `ConversationErrorEvent` `MaxIterationsReached`) and
  `stuck_detection` (default true: a repeating pattern ends the run
  `stuck`). The SDK's `ConversationSettings.create_request()` copies the
  stored `conversation_settings.max_iterations` into this field; the server
  itself does not read stored settings at create.
- Recipes below use REST through `api`, the events socket through `ws start`
  (opened before the action), real DeepSeek flash runs for every happy path,
  `fixture llm-stub` for a model call that hangs (the only way to hold a run
  in `running` on demand), for an exact `terminal` call that runs a slow
  command (the only way to hold a run inside a tool call) or for the same
  `think` call forever (the only way to make a model loop on demand, for the
  stuck detector and the iteration cap), and an unreachable `base_url` for a
  provider error.

## Driving it with control-agent-server

Preconditions:

- A run launched with this family's `Launch:` flags
  (`launch --new --config-json '{"max_concurrent_runs": 1}'`), `doctor` ok,
  and `$DEEPSEEK_API_KEY` set; the block below saves the DeepSeek profiles.
  With one run slot, every bullet that starts a run must find the slot free,
  so the bullets run strictly in order and each one that holds the slot
  releases it (interrupt) before it ends. `F05.run-capacity` depends on the
  limit of 1.
- `tmux` for the two tool-call bullets (`F05.pause-tool-step`,
  `F05.interrupt-tool-call`), whose agents have the `terminal` tool. Every
  other agent has `tools: []`, which keeps only the built-in `finish` and
  `think` tools. No browser.
- The block below creates, in order: an unknown id `$NOPE`, the
  fully-qualified event kinds that `events/count` and `events/search` filter
  on, an inline agent whose provider is unreachable (`$OFFLINE_AGENT`,
  `127.0.0.1:9`), an `llm-stub` that hangs every call for 300 s
  (`$HANG_AGENT`), a second hanging stub that `F05.run-after-interrupt` later
  rewrites to call `finish` (`$RESUME_AGENT`), a stub whose model asks for
  `terminal` `sleep 10 && echo QA_F05_STEP_DONE` and that
  `F05.pause-tool-step` later rewrites to call `finish` (`$STEP_AGENT`), a stub whose
  model asks for `terminal` `sleep 30` and that `F05.interrupt-tool-call`
  later rewrites to call `finish` (`$TOOL_AGENT`), two stubs whose model calls
  `think` with the same thought on every call and that later bullets rewrite
  to call `finish` (`$LOOP_AGENT` for the stuck detector, `$CAP_AGENT` for the
  iteration cap), and all thirteen conversations, without an initial message
  (an initial message always starts a run, and creating a conversation needs
  a free run slot): `A`, `B`, `C`, `Q` on DeepSeek flash, `E` offline, `P`,
  `G`, `K` on the hanging stub, `R` on the resumable stub, `W` on the step
  stub, `T` on the tool stub, `L` on the loop stub, and `M` on the cap stub
  with `max_iterations: 6` and `stuck_detection: false`. All start `idle`.

```sh
control-agent-server llm preset deepseek
NOPE=$(python3 -c 'import uuid; print(uuid.uuid4())')
PAUSE_KIND=openhands.sdk.event.user_action.PauseEvent
INTERRUPT_KIND=openhands.sdk.event.user_action.InterruptEvent
ERROR_KIND=openhands.sdk.event.conversation_error.ConversationErrorEvent
ACTION_KIND=openhands.sdk.event.llm_convertible.action.ActionEvent
OBSERVATION_KIND=openhands.sdk.event.llm_convertible.observation.ObservationEvent
AGENT_ERROR_KIND=openhands.sdk.event.llm_convertible.observation.AgentErrorEvent
OFFLINE_AGENT='{"llm": {"model": "openai/qa-offline", "api_key": "qa-offline-key", "base_url": "http://127.0.0.1:9/v1", "num_retries": 0}, "tools": []}'
HANG=$(control-agent-server fixture llm-stub --name qa-f05-hang --step hang:300 --print-path)
HANG_AGENT="{\"llm\": {\"model\": \"openai/qa-stub\", \"api_key\": \"qa-stub-key\", \"base_url\": \"$HANG/v1\", \"num_retries\": 0}, \"tools\": []}"
RESUME=$(control-agent-server fixture llm-stub --name qa-f05-resume --step hang:300 --print-path)
RESUME_AGENT="{\"llm\": {\"model\": \"openai/qa-stub\", \"api_key\": \"qa-stub-key\", \"base_url\": \"$RESUME/v1\", \"num_retries\": 0}, \"tools\": []}"
STEP=$(control-agent-server fixture llm-stub --name qa-f05-step --step 'tool:terminal:{"command":"sleep 10 && echo QA_F05_STEP_DONE"}' --print-path)
STEP_AGENT="{\"llm\": {\"model\": \"openai/qa-stub\", \"api_key\": \"qa-stub-key\", \"base_url\": \"$STEP/v1\", \"num_retries\": 0}, \"tools\": [{\"name\": \"terminal\"}]}"
TOOL=$(control-agent-server fixture llm-stub --name qa-f05-tool --step 'tool:terminal:{"command":"sleep 30"}' --print-path)
TOOL_AGENT="{\"llm\": {\"model\": \"openai/qa-stub\", \"api_key\": \"qa-stub-key\", \"base_url\": \"$TOOL/v1\", \"num_retries\": 0}, \"tools\": [{\"name\": \"terminal\"}]}"
LOOP=$(control-agent-server fixture llm-stub --name qa-f05-loop --step 'tool:think:{"thought":"QA_F05_LOOP"}' --print-path)
LOOP_AGENT="{\"llm\": {\"model\": \"openai/qa-stub\", \"api_key\": \"qa-stub-key\", \"base_url\": \"$LOOP/v1\", \"num_retries\": 0}, \"tools\": [{\"name\": \"think\"}]}"
CAP=$(control-agent-server fixture llm-stub --name qa-f05-cap --step 'tool:think:{"thought":"QA_F05_CAP"}' --print-path)
CAP_AGENT="{\"llm\": {\"model\": \"openai/qa-stub\", \"api_key\": \"qa-stub-key\", \"base_url\": \"$CAP/v1\", \"num_retries\": 0}, \"tools\": [{\"name\": \"think\"}]}"
A=$(control-agent-server conversation start --tools none --no-autotitle --print-id)
B=$(control-agent-server conversation start --tools none --no-autotitle --print-id)
C=$(control-agent-server conversation start --tools none --no-autotitle --print-id)
Q=$(control-agent-server conversation start --tools none --no-autotitle --print-id)
E=$(control-agent-server conversation start --body-json "{\"agent\": $OFFLINE_AGENT}" --no-autotitle --print-id)
P=$(control-agent-server conversation start --body-json "{\"agent\": $HANG_AGENT}" --no-autotitle --print-id)
G=$(control-agent-server conversation start --body-json "{\"agent\": $HANG_AGENT}" --no-autotitle --print-id)
K=$(control-agent-server conversation start --body-json "{\"agent\": $HANG_AGENT}" --no-autotitle --print-id)
R=$(control-agent-server conversation start --body-json "{\"agent\": $RESUME_AGENT}" --no-autotitle --print-id)
W=$(control-agent-server conversation start --body-json "{\"agent\": $STEP_AGENT}" --no-autotitle --print-id)
T=$(control-agent-server conversation start --body-json "{\"agent\": $TOOL_AGENT}" --no-autotitle --print-id)
L=$(control-agent-server conversation start --body-json "{\"agent\": $LOOP_AGENT}" --no-autotitle --print-id)
M=$(control-agent-server conversation start --body-json "{\"agent\": $CAP_AGENT, \"max_iterations\": 6, \"stuck_detection\": false}" --no-autotitle --print-id)
control-agent-server api GET /api/conversations/count --query status=idle --check . eq 13
```

- **Run queued input on a real model (`F05.run-queued`).** Append a message
  without running, then start the loop with `/run` while the events socket
  listens.
  ```sh
  control-agent-server conversation send "$A" --text 'Reply with the single word ok, then finish.' --no-run
  control-agent-server api GET "/api/conversations/$A" --check execution_status eq idle
  NA=$(control-agent-server api GET "/api/conversations/$A/events/count" --query source=agent --field .)
  control-agent-server ws start "/sockets/events/$A" --name f05-a-run --duration 300
  control-agent-server api POST "/api/conversations/$A/run" --expect 200 --check success eq true --expect-max-ms 2000 --save F05.run-queued/run
  control-agent-server conversation wait "$A" --until finished --timeout 180
  control-agent-server api GET "/api/conversations/$A" --check execution_status eq finished --save F05.run-queued/after
  control-agent-server api GET "/api/conversations/$A/events/count" --query source=agent --check . gt "$NA"
  control-agent-server ws read f05-a-run --contains '"key": "execution_status", "value": "finished"' --wait 30
  control-agent-server ws stop f05-a-run --contains '"key": "execution_status", "value": "running"' --save F05.run-queued/frames
  ```
  The status stays `idle` after the append, `/run` answers 200
  `{"success": true}` within 2 s (it only schedules the run), the wait
  reports the transitions `running`, `finished`, the model's answer added
  agent events (a `finish` call or a plain reply, whichever the model chose),
  and the socket pushed `execution_status` `running` and `finished`.
- **Run with nothing to do (`F05.run-finished-noop`).** The proof is an
  absence, so the socket first proves the background run ended: the server
  pushes a `full_state` snapshot on connect and another when a run ends.
  ```sh
  N=$(control-agent-server api GET "/api/conversations/$A/events/count" --field .)
  control-agent-server ws start "/sockets/events/$A" --name f05-a-noop --duration 300
  control-agent-server api POST "/api/conversations/$A/run" --expect 200 --check success eq true --save F05.run-finished-noop/run
  control-agent-server ws read f05-a-noop --contains '"key": "full_state"' --expect-min 2 --wait 30
  control-agent-server ws stop f05-a-noop --contains '"key": "execution_status"' --expect-none --save F05.run-finished-noop/frames
  control-agent-server api GET "/api/conversations/$A/events/count" --check . eq "$N" --save F05.run-finished-noop/count
  control-agent-server api GET "/api/conversations/$A" --check execution_status eq finished
  ```
  `/run` returns 200, the run's closing `full_state` frame arrives without a
  single `execution_status` frame before it, the event count is unchanged and
  the status is still `finished`: a finished conversation without new input
  exits the loop before calling the model.
- **New input after finishing (`F05.run-new-input`).** A user message resets
  `finished` to `idle`; `/run` picks it up.
  ```sh
  control-agent-server conversation send "$A" --text 'Reply with the single word again, then finish.' --no-run
  control-agent-server api GET "/api/conversations/$A" --check execution_status eq idle --save F05.run-new-input/idle
  NA=$(control-agent-server api GET "/api/conversations/$A/events/count" --query source=agent --field .)
  control-agent-server api POST "/api/conversations/$A/run" --expect 200 --check success eq true
  control-agent-server conversation wait "$A" --until finished --timeout 180
  control-agent-server api GET "/api/conversations/$A/events/count" --query source=agent --check . gt "$NA" --save F05.run-new-input/agent-events
  ```
  The status reads `idle` after the append and `finished` after the second
  run, which added agent events for the new answer.
- **Pause an idle conversation (`F05.pause-idle`).** `B` has pending input and
  has never run.
  ```sh
  control-agent-server conversation send "$B" --text 'Reply with the single word ok, then finish.' --no-run
  control-agent-server ws start "/sockets/events/$B" --name f05-b-pause --duration 300
  control-agent-server api POST "/api/conversations/$B/pause" --expect 200 --check success eq true --save F05.pause-idle/pause
  control-agent-server api GET "/api/conversations/$B" --check execution_status eq paused --save F05.pause-idle/get
  control-agent-server api GET "/api/conversations/$B/events/count" --query kind=$PAUSE_KIND --check . eq 1
  control-agent-server api GET /api/conversations/search --query status=paused --check items contains "$B"
  control-agent-server api GET /api/conversations/count --query status=paused --check . eq 1
  control-agent-server ws stop f05-b-pause --contains '"key": "execution_status", "value": "paused"' --save F05.pause-idle/frames
  control-agent-server ws read f05-b-pause --expect-kind PauseEvent
  ```
  Every view agrees on `paused`: GET, `search`/`count` with `status=paused`,
  one persisted `PauseEvent`, and the socket's `execution_status` frame and
  `PauseEvent` frame.
- **Pause twice (`F05.pause-repeat`).**
  ```sh
  control-agent-server api POST "/api/conversations/$B/pause" --expect 200 --check success eq true --save F05.pause-repeat/pause
  control-agent-server api GET "/api/conversations/$B/events/count" --query kind=$PAUSE_KIND --check . eq 1
  control-agent-server api GET "/api/conversations/$B" --check execution_status eq paused
  ```
  The second pause is accepted and changes nothing: still one `PauseEvent`.
- **Resume a paused conversation (`F05.run-resume-paused`).**
  ```sh
  NA=$(control-agent-server api GET "/api/conversations/$B/events/count" --query source=agent --field .)
  control-agent-server ws start "/sockets/events/$B" --name f05-b-resume --duration 300
  control-agent-server api POST "/api/conversations/$B/run" --expect 200 --check success eq true --save F05.run-resume-paused/run
  control-agent-server conversation wait "$B" --until finished --timeout 180
  control-agent-server api GET "/api/conversations/$B/events/count" --query source=agent --check . gt "$NA" --save F05.run-resume-paused/agent-events
  control-agent-server ws read f05-b-resume --contains '"key": "execution_status", "value": "finished"' --wait 30
  control-agent-server ws stop f05-b-resume --contains '"key": "execution_status", "value": "running"' --save F05.run-resume-paused/frames
  ```
  The paused conversation runs its pending message on DeepSeek flash (new
  agent events) and the socket shows `running` and `finished`.
- **Interrupt with nothing running (`F05.interrupt-idle`).** `C` is idle and
  has no input.
  ```sh
  control-agent-server api POST "/api/conversations/$C/interrupt" --expect 200 --check success eq true --save F05.interrupt-idle/interrupt
  control-agent-server api GET "/api/conversations/$C" --check execution_status eq paused
  control-agent-server api GET "/api/conversations/$C/events/count" --query kind=$PAUSE_KIND --check . eq 1
  control-agent-server api GET "/api/conversations/$C/events/count" --query kind=$INTERRUPT_KIND --check . eq 0 --save F05.interrupt-idle/interrupt-events
  ```
  The interrupt falls back to pause: `paused`, one `PauseEvent`, no
  `InterruptEvent`.
- **A run that fails (`F05.run-error`).** `E`'s provider is unreachable
  (connection refused, no retries).
  ```sh
  control-agent-server conversation send "$E" --text 'hi' --no-run
  control-agent-server ws start "/sockets/events/$E" --name f05-e-error --duration 300
  control-agent-server api POST "/api/conversations/$E/run" --expect 200 --check success eq true --save F05.run-error/run
  control-agent-server conversation wait "$E" --until error --timeout 120
  control-agent-server api GET "/api/conversations/$E/events/count" --query kind=$ERROR_KIND --check . eq 1
  control-agent-server api GET "/api/conversations/$E/events/search" --query kind=$ERROR_KIND \
    --check items.0.code exists --check items.0.detail exists --save F05.run-error/error-event
  control-agent-server api GET /api/conversations/search --query status=error --check items contains "$E"
  control-agent-server ws read f05-e-error --expect-kind ConversationErrorEvent --wait 30
  control-agent-server ws stop f05-e-error --contains '"key": "execution_status", "value": "error"' --save F05.run-error/frames
  ```
  `/run` still answers 200 (the failure happens in the background); the
  status becomes `error`, one `ConversationErrorEvent` carries a `code`
  (`LLMServiceUnavailableError` here) and a `detail`, `status=error` lists
  `E`, and the socket pushed the error event and the `error` transition.
- **Pause and interrupt a terminal conversation (`F05.pause-terminal`).**
  ```sh
  for CASE in "$A:finished" "$E:error"; do
    CID=${CASE%%:*}
    S=${CASE#*:}
    control-agent-server api GET "/api/conversations/$CID" --check execution_status eq "$S"
    N=$(control-agent-server api GET "/api/conversations/$CID/events/count" --field .)
    control-agent-server api POST "/api/conversations/$CID/pause" --expect 200 --check success eq true --save F05.pause-terminal/pause
    control-agent-server api POST "/api/conversations/$CID/interrupt" --expect 200 --check success eq true --save F05.pause-terminal/interrupt
    control-agent-server api GET "/api/conversations/$CID" --check execution_status eq "$S"
    control-agent-server api GET "/api/conversations/$CID/events/count" --check . eq "$N"
  done
  ```
  Both calls are accepted on the `finished` and the `error` conversation, and
  neither the status nor the event count moves.
- **Responsive while a run fails (`F05.run-error-responsive`).**
  Re-run `E` and keep probing `/alive` and the error count, recording the
  slowest answer, until three rounds after the second
  `ConversationErrorEvent` lands (the failure is logged after the event is
  stored). A probe before the run is the positive control; the final
  assertion is that no probe during the failure took over 1.5 s (normally
  about 100 ms).
  ```sh
  NERR=$(control-agent-server api GET "/api/conversations/$E/events/count" --query kind=$ERROR_KIND --field .)
  control-agent-server api GET /alive --auth none --expect 200 --expect-max-ms 1500 --save F05.run-error-responsive/alive-before
  control-agent-server api POST "/api/conversations/$E/run" --expect 200
  SLOWEST=0
  AFTER=0
  for i in $(seq 1 60); do
    ALIVE=$(control-agent-server api GET /alive --auth none --expect 200 --timeout 60 --quiet)
    COUNT=$(control-agent-server api GET "/api/conversations/$E/events/count" --query kind=$ERROR_KIND --expect 200 --timeout 60)
    for OUT in "$ALIVE" "$COUNT"; do
      MS=$(printf '%s' "$OUT" | python3 -c 'import json, sys; print(json.load(sys.stdin)["elapsed_ms"])')
      if [ "$MS" -gt "$SLOWEST" ]; then SLOWEST=$MS; fi
    done
    NOW=$(printf '%s' "$COUNT" | python3 -c 'import json, sys; print(json.load(sys.stdin)["response"]["body"])')
    if [ "$NOW" -gt "$NERR" ]; then AFTER=$((AFTER + 1)); fi
    if [ "$AFTER" -ge 3 ]; then break; fi
  done
  test "$AFTER" -ge 3
  control-agent-server api GET "/api/conversations/$E" --check execution_status eq error --quiet --save F05.run-error-responsive/after
  echo "slowest probe while the run failed: $SLOWEST ms"
  control-agent-server assert --value "$SLOWEST" --check . le 1500
  ```
  Expected: every probe answers in about 100 ms, with the default console
  logging as with `LOG_JSON=true` (the Docker images' setting).
  `_run_and_publish` logs the failure ("Error during conversation run" in
  `event_service.py`) with its traceback as plain text rather than
  `exc_info`, because the default Rich console handler (`LOG_RICH_TRACEBACKS`
  defaults to true in `openhands-sdk/openhands/sdk/logger/logger.py`) would
  render a rich traceback of a chained LLM error synchronously on the event
  loop, blocking every request, socket and run for about 5 s.
- **Run an unknown id (`F05.unknown-id-run`).**
  ```sh
  control-agent-server api POST "/api/conversations/$NOPE/run" --expect 404 --check detail eq 'Not Found' --save F05.unknown-id-run/run
  ```
  404 `{"detail": "Not Found"}`.
- **Pause or interrupt an unknown id (`F05.unknown-id-pause`).**
  Both routes declare 404 "Item not found" (and no 400) in the OpenAPI
  document, like `/run` and `GET /api/conversations/{id}`.
  ```sh
  control-agent-server api GET /openapi.json --auth none --max-chars 200 \
    --check 'paths./api/conversations/{conversation_id}/pause.post.responses.404' exists \
    --check 'paths./api/conversations/{conversation_id}/interrupt.post.responses.404' exists
  control-agent-server api GET "/api/conversations/$NOPE" --expect 404
  control-agent-server api POST "/api/conversations/$NOPE/pause" --expect 404 --save F05.unknown-id-pause/pause
  control-agent-server api POST "/api/conversations/$NOPE/interrupt" --expect 404 --save F05.unknown-id-pause/interrupt
  ```
  The OpenAPI document and a GET of the same id (404) are the controls.
  Both return 404 `{"detail": "Not Found"}`, like `/run` for the same id:
  the handlers raise 404 when the service finds no conversation.
- **Auth and malformed ids (`F05.control-errors`).** The target is `Q`, which
  is `idle`, so an accepted pause or interrupt would visibly flip it to
  `paused`.
  ```sh
  N=$(control-agent-server api GET "/api/conversations/$Q/events/count" --field .)
  control-agent-server api POST "/api/conversations/$Q/run" --auth none --expect 401 --check detail eq Unauthorized --save F05.control-errors/run-no-key
  control-agent-server api POST "/api/conversations/$Q/pause" --auth none --expect 401 --check detail eq Unauthorized --save F05.control-errors/pause-no-key
  control-agent-server api POST "/api/conversations/$Q/interrupt" --auth none --expect 401 --check detail eq Unauthorized --save F05.control-errors/interrupt-no-key
  control-agent-server api POST "/api/conversations/$Q/run" --auth bad --expect 401
  control-agent-server api POST "/api/conversations/$Q/pause" --auth bad --expect 401
  control-agent-server api POST "/api/conversations/$Q/interrupt" --auth bad --expect 401
  control-agent-server api POST /api/conversations/not-a-uuid/run --expect 422 --check detail.0.loc contains conversation_id --save F05.control-errors/run-malformed
  control-agent-server api POST /api/conversations/not-a-uuid/pause --expect 422 --check detail.0.loc contains conversation_id
  control-agent-server api POST /api/conversations/not-a-uuid/interrupt --expect 422 --check detail.0.loc contains conversation_id
  control-agent-server api GET "/api/conversations/$Q" --check execution_status eq idle --save F05.control-errors/untouched
  control-agent-server api GET "/api/conversations/$Q/events/count" --check . eq "$N"
  control-agent-server api GET "/api/conversations/$Q/events/count" --query kind=$PAUSE_KIND --check . eq 0
  ```
  Each route rejects a missing and a wrong key with 401 and a malformed path
  id with 422 naming `conversation_id`; `Q` is still `idle` with no new
  event, while the same session key drives every other bullet (the positive
  control).
- **Archived conversations refuse control (`F05.archived-refused`).** `Z`
  is a fresh idle conversation with one queued message, archived with
  `POST .../archive` (owned by F04) and deleted at the end, so it changes
  no later status count.
  ```sh
  Z=$(control-agent-server conversation start --tools none --no-autotitle --print-id)
  control-agent-server conversation send "$Z" --text 'QA_F05_ARCHIVED' --no-run
  control-agent-server api POST "/api/conversations/$Z/archive" --expect 200 --check archived_at exists --quiet
  NZ=$(control-agent-server api GET "/api/conversations/$Z/events/count" --field .)
  control-agent-server api POST "/api/conversations/$Z/run" --expect 404 --check detail eq 'Not Found' --save F05.archived-refused/run
  control-agent-server api POST "/api/conversations/$Z/pause" --expect 404 --check detail eq 'Not Found' --save F05.archived-refused/pause
  control-agent-server api POST "/api/conversations/$Z/interrupt" --expect 404 --check detail eq 'Not Found' --save F05.archived-refused/interrupt
  control-agent-server api GET "/api/conversations/$Z" --check execution_status eq idle --check archived_at exists --quiet
  control-agent-server api GET "/api/conversations/$Z/events/count" --check . eq "$NZ"
  control-agent-server api GET "/api/conversations/$Z/events/count" --query kind=$PAUSE_KIND --check . eq 0
  control-agent-server api POST "/api/conversations/$Z/unarchive" --expect 200 --check archived_at eq null --quiet
  control-agent-server api POST "/api/conversations/$Z/pause" --expect 200
  control-agent-server api GET "/api/conversations/$Z/events/count" --query kind=$PAUSE_KIND --check . eq 1 --until-ok 15
  control-agent-server api DELETE "/api/conversations/$Z" --expect 200
  ```
  Archiving releases the runtime, so the three control routes find no
  conversation to act on and answer 404 `{"detail": "Not Found"}`, exactly
  as for an unknown id, while `GET` still returns it (`idle`, `archived_at`
  set) and its log gains nothing. Unarchiving restores it: the same pause
  is 200 and records one `PauseEvent`.
- **Run while running (`F05.run-conflict`).** `P`'s model call hangs, so the
  run stays `running`.
  ```sh
  control-agent-server conversation send "$P" --text 'hi' --no-run
  control-agent-server api POST "/api/conversations/$P/run" --expect 200 --check success eq true
  control-agent-server conversation wait "$P" --until running --timeout 60
  control-agent-server sink read --name qa-f05-hang --expect-min 1
  control-agent-server api POST "/api/conversations/$P/run" --expect 409 \
    --check detail eq 'Conversation already running. Wait for completion or pause first.' --save F05.run-conflict/run-409
  control-agent-server api GET "/api/conversations/$P" --check execution_status eq running
  control-agent-server api GET /api/conversations/count --query status=running --check . eq 1
  control-agent-server sink read --name qa-f05-hang --expect-min 1 --expect-max 1
  ```
  The second `/run` is refused with 409 and that exact detail; `P` is still
  the one running conversation and the stub saw exactly one model call.
- **Pause during a long model call (`F05.pause-running`).**
  ```sh
  control-agent-server ws start "/sockets/events/$P" --name f05-p-pause --duration 300
  control-agent-server api POST "/api/conversations/$P/pause" --expect 200 --check success eq true --expect-max-ms 3000 --timeout 60 --save F05.pause-running/pause
  control-agent-server api GET "/api/conversations/$P/events/count" --query kind=$PAUSE_KIND --check . eq 1
  control-agent-server api GET /api/conversations/search --query status=paused --check items contains "$P" --save F05.pause-running/search
  control-agent-server ws stop f05-p-pause --contains '"key": "execution_status", "value": "paused"' --save F05.pause-running/frames
  control-agent-server ws read f05-p-pause --expect-kind PauseEvent
  control-agent-server api POST "/api/conversations/$P/run" --expect 409 --save F05.pause-running/run-409
  ```
  The pause answers at once (the run loop releases the state lock for network
  waits), one `PauseEvent` is persisted, `status=paused` lists `P` and the
  socket pushes `paused` and the `PauseEvent`. The model call is still in
  flight, so `/run` is still 409 even though the status is `paused`.
- **GET after a mid-call pause (`F05.pause-running-get`).** Read
  the same conversation through its detail route and its state file.
  ```sh
  control-agent-server api GET /api/conversations/search --query status=paused --check items contains "$P"
  control-agent-server api POST "/api/conversations/$P/run" --expect 409
  control-agent-server api GET "/api/conversations/$P" --check execution_status eq paused --quiet --save F05.pause-running-get/get
  control-agent-server state cat "server/workspace/conversations/$(echo "$P" | tr -d -)/base_state.json" --check execution_status eq paused
  ```
  The status search (the live status says `paused`) and the 409 (the model
  call is still in flight) are the controls that the mid-call pause holds.
  Both say `paused`, like the socket, the event log and the status search,
  although the model call is still in flight: the run loop releases the
  state's deferred-save depth with the lock around the network wait
  (`_released_state_lock_during_io` in `local_conversation.py`), so the
  pause is written to `base_state.json` at once, and
  `GET /api/conversations/{id}` answers from that file. A consumer that
  pauses and polls GET (as `conversation wait` and SDK pollers do) sees
  `paused` right away, and a crash in that window keeps the pause
  (`F05.pause-running-crash`).
- **Release a paused step with interrupt (`F05.pause-running-release`).**
  ```sh
  control-agent-server ws start "/sockets/events/$P" --name f05-p-release --duration 300
  control-agent-server api POST "/api/conversations/$P/interrupt" --expect 200 --check success eq true --expect-max-ms 4000 --timeout 60 --save F05.pause-running-release/interrupt
  control-agent-server api GET "/api/conversations/$P" --check execution_status eq paused --save F05.pause-running-release/get
  control-agent-server api GET "/api/conversations/$P/events/count" --query kind=$INTERRUPT_KIND --check . eq 1
  control-agent-server api GET /api/conversations/count --query status=running --check . eq 0
  control-agent-server ws stop f05-p-release --expect-kind InterruptEvent --save F05.pause-running-release/frames
  X=$(control-agent-server conversation start --tools none --no-autotitle --print-id)
  control-agent-server api DELETE "/api/conversations/$X" --expect 200 --check success eq true
  ```
  The interrupt cancels the hanging call in well under the server's 5 s
  wait, appends an `InterruptEvent` (also on the socket), GET now reads
  `paused` and nothing is running. Creating a conversation needs the single
  run slot (it answers 429 while a run holds it), so the throwaway create
  (deleted again) proves the slot is free.
- **Interrupt a running conversation (`F05.interrupt-running`).** `R`'s model
  call hangs until its stub is rewritten.
  ```sh
  control-agent-server conversation send "$R" --text 'hi' --no-run
  control-agent-server ws start "/sockets/events/$R" --name f05-r-interrupt --duration 300
  control-agent-server api POST "/api/conversations/$R/run" --expect 200 --check success eq true
  control-agent-server conversation wait "$R" --until running --timeout 60
  control-agent-server sink read --name qa-f05-resume --expect-min 1
  control-agent-server api POST "/api/conversations/$R/interrupt" --expect 200 --check success eq true --expect-max-ms 4000 --timeout 60 --save F05.interrupt-running/interrupt
  control-agent-server api GET "/api/conversations/$R" --check execution_status eq paused --save F05.interrupt-running/get
  control-agent-server api GET "/api/conversations/$R/events/count" --query kind=$INTERRUPT_KIND --check . eq 1
  control-agent-server api GET "/api/conversations/$R/events/count" --query kind=$PAUSE_KIND --check . eq 0
  control-agent-server ws stop f05-r-interrupt --expect-kind InterruptEvent --save F05.interrupt-running/frames
  control-agent-server ws read f05-r-interrupt --contains '"key": "execution_status", "value": "paused"'
  ```
  The interrupt returns within 4 s (normally about 150 ms; the server waits at
  most 5 s for the cancelled run) although the model call would hang for
  300 s; GET reads `paused`, the log has one `InterruptEvent` and no
  `PauseEvent`, and the socket pushed both the `InterruptEvent` and the
  `paused` transition.
- **Resume after an interrupt (`F05.run-after-interrupt`).** The provider now
  answers with a `finish` call (an exact tool call a real model cannot be
  made to produce on demand).
  ```sh
  control-agent-server fixture llm-stub --name qa-f05-resume --step 'tool:finish:{"message":"QA_F05_RESUMED"}'
  control-agent-server api POST "/api/conversations/$R/run" --expect 200 --check success eq true --save F05.run-after-interrupt/run
  control-agent-server conversation wait "$R" --until finished --timeout 60
  control-agent-server api GET "/api/conversations/$R/agent_final_response" --check response eq QA_F05_RESUMED --save F05.run-after-interrupt/final
  control-agent-server sink read --name qa-f05-resume --expect-min 2
  ```
  `/run` is accepted at once (no lingering 409), the resumed run calls the
  model again and ends `finished` with the stub's `finish` message.
- **Pause during a tool call (`F05.pause-tool-step`).** `W`'s model asks for
  `terminal` `sleep 10 && echo QA_F05_STEP_DONE`; the pause lands while the
  command runs. Then the stub is rewritten to call `finish` and the run
  resumes.
  ```sh
  control-agent-server conversation send "$W" --text 'hi' --no-run
  control-agent-server ws start "/sockets/events/$W" --name f05-w-step --duration 300
  control-agent-server api POST "/api/conversations/$W/run" --expect 200 --check success eq true
  control-agent-server api GET "/api/conversations/$W/events/count" --query kind=$ACTION_KIND --check . eq 1 --until-ok 30
  control-agent-server api POST "/api/conversations/$W/pause" --expect 200 --check success eq true --expect-max-ms 3000 --timeout 60 --save F05.pause-tool-step/pause
  control-agent-server api GET "/api/conversations/$W" --check execution_status eq running --save F05.pause-tool-step/get-pending
  control-agent-server api GET "/api/conversations/$W/events/count" --query kind=$OBSERVATION_KIND --check . eq 0
  control-agent-server api GET "/api/conversations/$W/events/count" --query kind=$PAUSE_KIND --check . eq 0
  control-agent-server conversation wait "$W" --until paused --timeout 60
  control-agent-server api GET "/api/conversations/$W" --check execution_status eq paused --save F05.pause-tool-step/get
  control-agent-server api GET "/api/conversations/$W/events/search" --query kind=$OBSERVATION_KIND \
    --check items len-eq 1 --check items.0.observation.content.0.text contains QA_F05_STEP_DONE --save F05.pause-tool-step/observation
  control-agent-server api GET "/api/conversations/$W/events/count" --query kind=$PAUSE_KIND --check . eq 1
  control-agent-server api GET "/api/conversations/$W/events/count" --query kind=$ACTION_KIND --check . eq 1
  control-agent-server sink read --name qa-f05-step --expect-min 1 --expect-max 1
  control-agent-server ws stop f05-w-step --contains '"key": "execution_status", "value": "paused"' --save F05.pause-tool-step/frames
  control-agent-server ws read f05-w-step --expect-kind PauseEvent
  control-agent-server ws read f05-w-step --contains '"key": "full_state"' --expect-min 2
  control-agent-server fixture llm-stub --name qa-f05-step --step 'tool:finish:{"message":"QA_F05_STEP_RESUMED"}'
  control-agent-server api POST "/api/conversations/$W/run" --expect 200 --check success eq true
  control-agent-server conversation wait "$W" --until finished --timeout 60
  control-agent-server api GET "/api/conversations/$W/agent_final_response" --check response eq QA_F05_STEP_RESUMED --save F05.pause-tool-step/resumed
  control-agent-server api GET "/api/conversations/$W/events/count" --query kind=$PAUSE_KIND --check . eq 1
  control-agent-server sink read --name qa-f05-step --expect-min 2 --expect-max 2
  ```
  The `/pause` request answers within 3 s although the command runs for
  10 s. Until the step ends nothing changes: GET still reads `running`, and
  there is no observation and no `PauseEvent` yet. When the command finishes
  (its observation holds `QA_F05_STEP_DONE`) the loop stops before the next
  model call: `paused`, one `PauseEvent`, still one action and one model
  request, and the socket pushed `paused` and the `PauseEvent`. The socket
  carries a `full_state` frame on connect and another when the run ends. The next
  `/run` resumes and finishes on the stub's `finish`, with no second
  `PauseEvent`.
- **Interrupt during a tool call (`F05.interrupt-tool-call`).** `T`'s model
  asks for `terminal` `sleep 30`; the interrupt lands while it runs. Then the
  stub is rewritten to call `finish` and the run resumes.
  ```sh
  control-agent-server conversation send "$T" --text 'hi' --no-run
  control-agent-server api POST "/api/conversations/$T/run" --expect 200 --check success eq true
  control-agent-server api GET "/api/conversations/$T/events/count" --query kind=$ACTION_KIND --check . eq 1 --until-ok 30
  TCALL=$(control-agent-server api GET "/api/conversations/$T/events/search" --query kind=$ACTION_KIND --field items.0.tool_call_id)
  control-agent-server api POST "/api/conversations/$T/interrupt" --expect 200 --check success eq true --expect-max-ms 4000 --timeout 60 --save F05.interrupt-tool-call/interrupt
  control-agent-server api GET "/api/conversations/$T" --check execution_status eq paused
  control-agent-server api GET "/api/conversations/$T/events/search" --query kind=$AGENT_ERROR_KIND \
    --check items len-eq 1 --check items.0.tool_call_id eq "$TCALL" --save F05.interrupt-tool-call/agent-error
  control-agent-server api GET "/api/conversations/$T/events/count" --query kind=$INTERRUPT_KIND --check . eq 1
  control-agent-server api GET "/api/conversations/$T/events/count" --query kind=$OBSERVATION_KIND --check . eq 0
  control-agent-server fixture llm-stub --name qa-f05-tool --step 'tool:finish:{"message":"QA_F05_TOOL_RESUMED"}'
  control-agent-server api POST "/api/conversations/$T/run" --expect 200 --check success eq true
  control-agent-server conversation wait "$T" --until finished --timeout 60
  control-agent-server api GET "/api/conversations/$T/agent_final_response" --check response eq QA_F05_TOOL_RESUMED
  control-agent-server sink read --name qa-f05-tool --contains 'Tool call interrupted before completion' --expect-min 1 --save F05.interrupt-tool-call/resumed-request
  ```
  The interrupt answers at once although the command would run for 30 s:
  `paused`, one `InterruptEvent`, one `AgentErrorEvent` ("Tool call
  interrupted before completion...") answering the action's `tool_call_id`,
  and no observation. The resumed model request carries that error as the
  tool result, so the history stays valid, and `T` finishes.
- **Run capacity (`F05.run-capacity`).** One slot: `G` holds it on a hanging
  call while `Q` asks to run.
  ```sh
  control-agent-server conversation send "$Q" --text 'Reply with the single word ok, then finish.' --no-run
  control-agent-server conversation send "$G" --text 'hi' --no-run
  control-agent-server api POST "/api/conversations/$G/run" --expect 200 --check success eq true
  control-agent-server conversation wait "$G" --until running --timeout 60
  control-agent-server api POST "/api/conversations/$Q/run" --expect 429 \
    --check detail eq 'Conversation run limit reached. Retry the request later.' --save F05.run-capacity/run-429
  control-agent-server api GET "/api/conversations/$Q" --check execution_status eq idle --check last_user_message_id exists
  control-agent-server api GET /api/conversations/count --query status=running --check . eq 1
  control-agent-server api POST "/api/conversations/$G/interrupt" --expect 200 --check success eq true
  control-agent-server api POST "/api/conversations/$Q/run" --expect 200 --check success eq true --save F05.run-capacity/run-after-release
  control-agent-server conversation wait "$Q" --until finished --timeout 180
  ```
  `Q`'s run is refused with 429 while `G` runs, its queued message stays and
  it stays `idle`; after `G` is interrupted the same `/run` is accepted and
  `Q` finishes on DeepSeek flash.
- **A run that loops ends `stuck` (`F05.stuck-detected`).** `L`'s provider
  answers every call with the same `think` call (a loop a real model cannot
  be made to produce on demand); stuck detection is on, as by default.
  ```sh
  control-agent-server api GET "/api/conversations/$L" --check stuck_detection eq true --check execution_status eq idle
  control-agent-server conversation send "$L" --text 'hi' --no-run
  control-agent-server ws start "/sockets/events/$L" --name f05-l-stuck --duration 300
  control-agent-server api POST "/api/conversations/$L/run" --expect 200 --check success eq true --save F05.stuck-detected/run
  control-agent-server conversation wait "$L" --until stuck --timeout 60
  control-agent-server api GET "/api/conversations/$L" --check execution_status eq stuck --save F05.stuck-detected/get
  control-agent-server api GET /api/conversations/search --query status=stuck --check items len-eq 1 --check items.0.id eq "$L"
  control-agent-server api GET /api/conversations/count --query status=stuck --check . eq 1
  control-agent-server api GET "/api/conversations/$L/events/count" --query kind=$ACTION_KIND --check . eq 4
  control-agent-server api GET "/api/conversations/$L/events/count" --query kind=$OBSERVATION_KIND --check . eq 4
  control-agent-server api GET "/api/conversations/$L/events/count" --query kind=$ERROR_KIND --check . eq 0
  control-agent-server sink read --name qa-f05-loop --expect-min 4 --expect-max 4
  control-agent-server ws read f05-l-stuck --contains '"key": "full_state"' --expect-min 2 --wait 30
  control-agent-server ws stop f05-l-stuck --contains '"key": "execution_status", "value": "stuck"' --save F05.stuck-detected/frames
  control-agent-server ws read f05-l-stuck --kinds ConversationErrorEvent --expect-none
  ```
  After four identical `think` actions and observations the loop stops
  before a fifth model call: GET, the `status=stuck` search (only `L`) and
  count say `stuck`, the socket pushed the `stuck` transition, and no
  `ConversationErrorEvent` was recorded (stuck is not an error).
- **Run a stuck conversation again (`F05.stuck-rerun`).** No new input.
  ```sh
  control-agent-server ws start "/sockets/events/$L" --name f05-l-rerun --duration 300
  control-agent-server api POST "/api/conversations/$L/run" --expect 200 --check success eq true --save F05.stuck-rerun/run
  control-agent-server ws read f05-l-rerun --contains '"key": "full_state"' --expect-min 2 --wait 30
  control-agent-server ws read f05-l-rerun --contains '"key": "execution_status", "value": "running"'
  control-agent-server ws stop f05-l-rerun --contains '"key": "execution_status", "value": "stuck"' --save F05.stuck-rerun/frames
  control-agent-server api GET "/api/conversations/$L" --check execution_status eq stuck
  control-agent-server api GET "/api/conversations/$L/events/count" --query kind=$ACTION_KIND --check . eq 8
  control-agent-server api GET "/api/conversations/$L/events/count" --query kind=$OBSERVATION_KIND --check . eq 8
  control-agent-server sink read --name qa-f05-loop --expect-min 8 --expect-max 8
  ```
  `/run` is accepted and the run resumes: the stuck detector counts only the
  events after the resume (as it does after a new user message), so the
  four earlier pairs do not re-trigger it. The stub keeps looping, so after
  four more model calls, actions and observations (eight of each in all)
  the run ends `stuck` again (its closing `full_state` frame): the socket
  shows `running` then `stuck`.
- **New input un-sticks it (`F05.stuck-new-input`).** The provider now
  answers with a `finish` call.
  ```sh
  control-agent-server fixture llm-stub --name qa-f05-loop --step 'tool:finish:{"message":"QA_F05_UNSTUCK"}'
  control-agent-server conversation send "$L" --text 'Try something else.' --no-run
  control-agent-server api GET "/api/conversations/$L" --check execution_status eq idle --save F05.stuck-new-input/idle
  control-agent-server api POST "/api/conversations/$L/run" --expect 200 --check success eq true
  control-agent-server conversation wait "$L" --until finished --timeout 60
  control-agent-server api GET "/api/conversations/$L/agent_final_response" --check response eq QA_F05_UNSTUCK --save F05.stuck-new-input/final
  control-agent-server sink read --name qa-f05-loop --expect-min 9 --expect-max 9
  ```
  The message resets `stuck` to `idle`, and the next run makes one model call
  and ends `finished` with the stub's `finish` message.
- **Iteration cap (`F05.max-iterations-stop`).** `M` allows six steps per run
  and has stuck detection off; its provider loops on `think` like `L`'s did.
  ```sh
  control-agent-server api GET "/api/conversations/$M" --check max_iterations eq 6 --check stuck_detection eq false --check execution_status eq idle
  control-agent-server conversation send "$M" --text 'hi' --no-run
  control-agent-server ws start "/sockets/events/$M" --name f05-m-cap --duration 300
  control-agent-server api POST "/api/conversations/$M/run" --expect 200 --check success eq true --save F05.max-iterations-stop/run
  control-agent-server ws read f05-m-cap --contains '"key": "full_state"' --expect-min 2 --wait 60
  control-agent-server api GET "/api/conversations/$M" --check execution_status eq error --save F05.max-iterations-stop/get
  control-agent-server api GET "/api/conversations/$M/events/search" --query kind=$ERROR_KIND \
    --check items len-eq 1 --check items.0.code eq MaxIterationsReached --check items.0.detail contains '(6)' --save F05.max-iterations-stop/error-event
  control-agent-server api GET "/api/conversations/$M/events/count" --query kind=$ACTION_KIND --check . eq 6
  control-agent-server sink read --name qa-f05-cap --expect-min 6 --expect-max 6
  control-agent-server api GET /api/conversations/search --query status=error --check items contains "$M"
  control-agent-server ws stop f05-m-cap --kinds ConversationErrorEvent --contains MaxIterationsReached --expect-min 1 --save F05.max-iterations-stop/frames
  control-agent-server ws read f05-m-cap --contains '"key": "execution_status", "value": "error"'
  control-agent-server ws read f05-m-cap --contains '"value": "stuck"' --expect-none
  ```
  The run makes exactly six model calls and six actions (two past the stuck
  threshold, which is off here), then ends `error` with one
  `ConversationErrorEvent` `MaxIterationsReached` ("Agent reached maximum
  iterations limit (6).") on REST and the socket; `status=error` lists `M`
  and no `stuck` status was ever pushed.
- **Resume after the cap (`F05.max-iterations-resume`).** The cap counts
  steps per run, so a new `/run` gets a fresh six.
  ```sh
  control-agent-server ws start "/sockets/events/$M" --name f05-m-resume --duration 300
  control-agent-server api POST "/api/conversations/$M/run" --expect 200 --check success eq true --save F05.max-iterations-resume/run
  control-agent-server ws read f05-m-resume --contains '"key": "full_state"' --expect-min 2 --wait 60
  control-agent-server ws stop f05-m-resume --contains '"key": "execution_status", "value": "running"' --save F05.max-iterations-resume/frames
  control-agent-server api GET "/api/conversations/$M/events/count" --query kind=$ERROR_KIND --check . eq 2
  control-agent-server sink read --name qa-f05-cap --expect-min 12 --expect-max 12
  control-agent-server fixture llm-stub --name qa-f05-cap --step 'tool:finish:{"message":"QA_F05_CAP_DONE"}'
  control-agent-server api POST "/api/conversations/$M/run" --expect 200 --check success eq true
  control-agent-server conversation wait "$M" --until finished --timeout 60
  control-agent-server api GET "/api/conversations/$M/agent_final_response" --check response eq QA_F05_CAP_DONE --save F05.max-iterations-resume/final
  control-agent-server sink read --name qa-f05-cap --expect-min 13 --expect-max 13
  ```
  `/run` on the `error` conversation is accepted, goes `running` and spends
  another six model calls (twelve in all) before a second
  `MaxIterationsReached`; once the provider answers `finish`, the next run
  makes one call and ends `finished`.
- **Graceful restart while running (`F05.restart-running-graceful`).**
  ```sh
  control-agent-server conversation send "$K" --text 'hi' --no-run
  control-agent-server api POST "/api/conversations/$K/run" --expect 200 --check success eq true
  control-agent-server conversation wait "$K" --until running --timeout 60
  control-agent-server restart
  control-agent-server api GET "/api/conversations/$K" --check execution_status eq paused --save F05.restart-running-graceful/get
  control-agent-server api GET "/api/conversations/$K/events/count" --query kind=$PAUSE_KIND --check . eq 1
  control-agent-server api GET "/api/conversations/$K/events/count" --query kind=$INTERRUPT_KIND --check . eq 1
  control-agent-server doctor
  ```
  Shutdown pauses the running conversation and cancels its step, so `K`
  comes back `paused` with one `PauseEvent` and one `InterruptEvent`, and the
  restarted server is healthy.
- **Statuses survive the restart (`F05.restart-keeps-status`).** Read-only
  checks after the previous bullet's restart.
  ```sh
  for CID in "$A" "$B" "$Q" "$R" "$T" "$W" "$L" "$M"; do
    control-agent-server api GET "/api/conversations/$CID" --check execution_status eq finished
  done
  for CID in "$C" "$P" "$G"; do
    control-agent-server api GET "/api/conversations/$CID" --check execution_status eq paused
  done
  control-agent-server api GET "/api/conversations/$E" --check execution_status eq error --save F05.restart-keeps-status/error
  control-agent-server api GET /api/conversations/count --query status=paused --check . eq 4 --save F05.restart-keeps-status/paused-count
  control-agent-server api GET /api/conversations/count --query status=finished --check . eq 8
  control-agent-server api GET /api/conversations/count --query status=error --check . eq 1
  control-agent-server api GET /api/conversations/count --query status=running --check . eq 0
  ```
  Eight conversations are `finished`, four `paused` (`C`, `P`, `G`, `K`), `E` is still the one `error` and nothing is `running`.
- **Crash while running (`F05.restart-hard-running`).** SIGKILL leaves
  `running` on disk.
  ```sh
  control-agent-server api POST "/api/conversations/$K/run" --expect 200 --check success eq true
  control-agent-server conversation wait "$K" --until running --timeout 60
  control-agent-server state cat "server/workspace/conversations/$(echo "$K" | tr -d -)/base_state.json" --check execution_status eq running
  control-agent-server restart --hard
  control-agent-server api GET "/api/conversations/$K" --check execution_status eq error --save F05.restart-hard-running/get
  control-agent-server conversation events "$K" --kinds ConversationStateUpdateEvent --key execution_status --contains '"error"' --save F05.restart-hard-running/status-events
  control-agent-server api GET /api/conversations/count --query status=running --check . eq 0
  control-agent-server api POST "/api/conversations/$K/run" --expect 200 --check success eq true --save F05.restart-hard-running/rerun
  control-agent-server conversation wait "$K" --until running --timeout 60
  control-agent-server api POST "/api/conversations/$K/interrupt" --expect 200 --check success eq true
  control-agent-server api GET "/api/conversations/$K" --check execution_status eq paused
  control-agent-server doctor
  ```
  The killed server left `running` in `base_state.json`; the next start takes
  over the dead owner's lease, marks `K` `error` (a persisted
  `execution_status` update), nothing is `running`, and `/run` resumes `K`
  (interrupted again to free the slot).
- **Crash during a tool call (`F05.restart-hard-tool-call`).** A new
  conversation `X` on its own stub, whose model asks for `terminal`
  `sleep 120`, is SIGKILLed while that command runs (the slot is free:
  `K` was interrupted). `T`'s interrupted call is the contrast.

  Requires: `F05.interrupt-tool-call`
  Needs: `tmux`
  ```sh
  control-agent-server api GET "/api/conversations/$T/events/search" --query kind=$AGENT_ERROR_KIND \
    --check items len-eq 1 --check items.0.recovery_reason missing --save F05.restart-hard-tool-call/interrupt-error
  CRASH=$(control-agent-server fixture llm-stub --name qa-f05-crash --step 'tool:terminal:{"command":"sleep 120"}' --print-path)
  CRASH_AGENT="{\"llm\": {\"model\": \"openai/qa-stub\", \"api_key\": \"qa-stub-key\", \"base_url\": \"$CRASH/v1\", \"num_retries\": 0}, \"tools\": [{\"name\": \"terminal\"}]}"
  X=$(control-agent-server conversation start --body-json "{\"agent\": $CRASH_AGENT}" --no-autotitle --print-id)
  control-agent-server conversation send "$X" --text 'hi' --no-run
  control-agent-server api POST "/api/conversations/$X/run" --expect 200 --check success eq true
  control-agent-server api GET "/api/conversations/$X/events/count" --query kind=$ACTION_KIND --check . eq 1 --until-ok 30
  XCALL=$(control-agent-server api GET "/api/conversations/$X/events/search" --query kind=$ACTION_KIND --field items.0.tool_call_id)
  control-agent-server api GET "/api/conversations/$X" --check execution_status eq running
  control-agent-server restart --hard
  control-agent-server api GET "/api/conversations/$X" --check execution_status eq error --save F05.restart-hard-tool-call/get
  control-agent-server api GET "/api/conversations/$X/events/search" --query kind=$AGENT_ERROR_KIND \
    --check items len-eq 1 --check items.0.tool_call_id eq "$XCALL" --check items.0.recovery_reason eq server_restart \
    --check items.0.classification.kind eq internal --check items.0.classification.retryable eq false \
    --check items.0.error contains 'A restart occurred before the tool result was recorded' --save F05.restart-hard-tool-call/agent-error
  XERR=$(control-agent-server api GET "/api/conversations/$X/events/search" --query kind=$AGENT_ERROR_KIND --field items.0.id)
  control-agent-server api GET "/api/conversations/$X/events/$XERR" --check recovery_reason eq server_restart --save F05.restart-hard-tool-call/get-one
  control-agent-server api GET "/api/conversations/$X/events/count" --query kind=$OBSERVATION_KIND --check . eq 0
  control-agent-server ws listen "/sockets/events/$X" --query resend_mode=all --duration 5 \
    --until-kind AgentErrorEvent --until recovery_reason=server_restart --save F05.restart-hard-tool-call/replay
  control-agent-server doctor
  ```
  Before the crash `X` is `running` with one `ActionEvent` and no result.
  After it, `X` is `error` and carries exactly one `AgentErrorEvent`
  answering `XCALL` ("A restart occurred before the tool result was
  recorded..."), marked `recovery_reason` `server_restart` and classified
  `internal`, not retryable, the same on search, get-one and the socket
  replay, and no observation. `T`'s `AgentErrorEvent` from an interrupt has
  no `recovery_reason` (search omits null fields), so a consumer can tell a
  crash-synthesized outcome from an interrupted one.
- **Crash after a mid-call pause (`F05.pause-running-crash`).**
  `K` runs into the hanging stub again, is paused while the model call is in
  flight, and the server is SIGKILLed. The last bullet, so nothing depends on
  what it leaves behind.
  ```sh
  H=$(control-agent-server sink read --name qa-f05-hang | python3 -c 'import json, sys; print(json.load(sys.stdin)["requests"])')
  control-agent-server api POST "/api/conversations/$K/run" --expect 200 --check success eq true
  control-agent-server conversation wait "$K" --until running --timeout 60
  control-agent-server sink read --name qa-f05-hang --expect-min $((H + 1)) --wait 30
  control-agent-server api POST "/api/conversations/$K/pause" --expect 200 --check success eq true --expect-max-ms 3000
  control-agent-server api GET /api/conversations/search --query status=paused --check items contains "$K"
  control-agent-server api GET "/api/conversations/$K/events/count" --query kind=$PAUSE_KIND --check . eq 2
  control-agent-server restart --hard
  control-agent-server api GET "/api/conversations/$K/events/count" --query kind=$PAUSE_KIND --check . eq 2
  control-agent-server api GET "/api/conversations/$K" --check execution_status eq paused --quiet --save F05.pause-running-crash/get
  ```
  The stub's new request proves the model call was in flight when the pause
  landed, and the second `PauseEvent` is still in the event log after the
  crash (the control). `K` comes back `paused`, the last status the server
  accepted (the `PauseEvent` and the `execution_status` `paused` update are
  on disk, and the pause reached `base_state.json` at once,
  `F05.pause-running-get`), so the restart does not treat it as crashed
  mid-run.
- **A pause while a run is starting (`F05.pause-during-startup`).** Two
  conversations of their own, `SP` and `SI`, each on its own `llm-stub` that
  answers with plain text, and each with a stdio MCP server whose handshake
  is 4 s late (`verify-sdk/programs/S09/mcp_server.py --slow-start 4`). Each
  gets a message without a run, and a restart leaves both agents cold, so the
  next `/run` first starts the MCP server. `SP` is paused and `SI`
  interrupted 1 s into that startup; the 7 s wait outlasts the startup.
  ```sh
  MCP_PY=$(control-agent-server fixture mcp-server --name qa-f05-cold | jq -r .mcp_server.command)
  SLOW_MCP=$(jq -nc --arg py "$MCP_PY" --arg srv "$PWD/.agents/skills/verify-sdk/programs/S09/mcp_server.py" '{command: $py, args: [$srv, "--slow-start", "4"]}')
  COLDP=$(control-agent-server fixture llm-stub --name qa-f05-cold-p --step 'reply:QA_F05_COLD' --print-path)
  COLDI=$(control-agent-server fixture llm-stub --name qa-f05-cold-i --step 'reply:QA_F05_COLD' --print-path)
  SP=$(control-agent-server conversation start --body-json "$(jq -nc --arg b "$COLDP/v1" --argjson m "$SLOW_MCP" '{agent: {llm: {model: "openai/qa-stub", api_key: "qa-stub-key", base_url: $b, num_retries: 0}, tools: [], mcp_config: {"qa-f05-slow": $m}}}')" --no-autotitle --print-id)
  SI=$(control-agent-server conversation start --body-json "$(jq -nc --arg b "$COLDI/v1" --argjson m "$SLOW_MCP" '{agent: {llm: {model: "openai/qa-stub", api_key: "qa-stub-key", base_url: $b, num_retries: 0}, tools: [], mcp_config: {"qa-f05-slow": $m}}}')" --no-autotitle --print-id)
  control-agent-server conversation send "$SP" --text 'Reply with one word.' --no-run
  control-agent-server conversation send "$SI" --text 'Reply with one word.' --no-run
  control-agent-server restart
  control-agent-server api POST "/api/conversations/$SP/run" --expect 200 --check success eq true
  sleep 1
  control-agent-server api POST "/api/conversations/$SP/pause" --expect 200 --check success eq true --save F05.pause-during-startup/pause
  sleep 7
  control-agent-server api GET "/api/conversations/$SP" --quiet --check execution_status eq paused --save F05.pause-during-startup/paused
  control-agent-server sink read --name qa-f05-cold-p --expect-max 0 --save F05.pause-during-startup/no-model-call
  control-agent-server api GET "/api/conversations/$SP/events/search" --query sort_order=TIMESTAMP_DESC --query limit=1 --check items.0.kind eq PauseEvent
  control-agent-server api POST "/api/conversations/$SP/run" --expect 200 --check success eq true
  control-agent-server conversation wait "$SP" --until finished --timeout 60
  control-agent-server sink read --name qa-f05-cold-p --expect-min 1 --expect-max 1
  control-agent-server api POST "/api/conversations/$SI/run" --expect 200 --check success eq true
  sleep 1
  control-agent-server api POST "/api/conversations/$SI/interrupt" --expect 200 --check success eq true --save F05.pause-during-startup/interrupt
  sleep 7
  control-agent-server api GET "/api/conversations/$SI" --quiet --check execution_status eq paused
  control-agent-server sink read --name qa-f05-cold-i --expect-max 0
  control-agent-server api GET "/api/conversations/$SI/events/search" --query sort_order=TIMESTAMP_DESC --query limit=1 --check items.0.kind eq InterruptEvent --save F05.pause-during-startup/interrupt-last-event
  control-agent-server api POST "/api/conversations/$SI/run" --expect 200 --check success eq true
  control-agent-server conversation wait "$SI" --until finished --timeout 60
  control-agent-server sink read --name qa-f05-cold-i --expect-min 1 --expect-max 1
  ```
  The pause is accepted while the run is still starting the MCP server and
  stops that run: `SP` stays `paused`, its stub got no request, and its last
  event is the `PauseEvent`. The next `/run` makes exactly one model call and
  finishes. The interrupt lands in the same window, cancels the start and
  leaves `SI` `paused` with a trailing `InterruptEvent` and no model call;
  the next `/run` finishes it with one call. The SDK twin is
  `S04.pause-during-startup`.

## Gotchas

- `initial_message` on create always starts a run, whatever its `run` field
  says (`_start_conversation` calls `run()` after sending it; the known bug
  `F04.create-initial-message-run-false`). To
  stage pending input, create without one and append with
  `conversation send --no-run` (`POST .../events` with `"run": false`);
  `conversation start --prompt ... --no-run` does exactly that.
- Creating a conversation takes a run slot too (the create path is admitted
  like a run, by design: `tests/agent_server/test_run_admission.py`). With
  `max_concurrent_runs` 1 and a run in progress, `POST /api/conversations`
  itself returns 429, so create every conversation a recipe needs before the
  first run holds the slot.
- `GET /api/conversations/{id}` composes its answer from the autosaved
  `base_state.json`, while the events socket, the status filters of search
  and count, and the event log come from memory. A change made during a
  model call (the run loop has released the lock) is written at once
  (`F05.pause-running-get`); one made on the run loop's own thread inside a
  step is written only when the step ends (`F09.switch-llm-mid-run-get`).
- Pause does not stop a model call that is in progress: the status flips to
  `paused` at once, but the step finishes first, and until then `/run`
  answers 409 "Wait for completion or pause first" although the conversation
  is paused. `/interrupt` cancels the call (and is the way out); it waits at
  most 5 s for the run task, and if the task has not ended by then `/run`
  stays 409 until it does.
- Pause during a tool call is different: the run loop holds the state lock
  for the whole tool call (it releases it only around model calls), so the
  `/pause` request answers 200 at once but only records a pending pause. The
  status GET returns stays `running` until the tool returns; then it flips to `paused` with one `PauseEvent`. Wait
  for `paused` (`conversation wait --until paused`) rather than reading the
  status right after the pause. `/interrupt` stops the tool at once and turns
  the unfinished call into an `AgentErrorEvent`
  (`F05.pause-tool-step`, `F05.interrupt-tool-call`).
- `/run` returns before anything happens; observe the outcome with
  `conversation wait`, the events socket or the event log. A provider failure
  is a 200 from `/run` followed by `error` and a `ConversationErrorEvent`.
- `events/count` and `events/search` filter `kind` by the fully-qualified
  class path (`openhands.sdk.event.user_action.PauseEvent`) or the short
  `kind` value the events carry (`PauseEvent`, `F06.search-kind-short`).
- Every state change is also persisted as a `ConversationStateUpdateEvent`,
  so count specific kinds instead of total events, except to prove that
  nothing happened (`F05.run-finished-noop`).
- Graceful shutdown pauses and cancels running conversations (`PauseEvent`
  then `InterruptEvent`); SIGKILL leaves `running` on disk, and the next start
  turns it into `error` and appends an `AgentErrorEvent` for an unfinished
  tool call, if any, marked `recovery_reason: "server_restart"`
  (`F05.restart-hard-tool-call`). A lease held by a dead process on the same host is taken
  over immediately; a lease from another host must expire first
  (`OH_LEASE_TTL_SECONDS`, default 45), and until then `/run` answers 404.
- `F05.run-error-responsive` only means something with the default console
  logging (`launch` sets neither `LOG_JSON` nor `LOG_RICH_TRACEBACKS`): a
  rich traceback rendered on the event loop stalls the server only there, not
  with `LOG_JSON=true` or `LOG_RICH_TRACEBACKS=false`. Any such stall also
  delays the socket's error frames, so wait for them with `ws read --wait`.
- A run's end is visible on the socket as a `full_state`
  `ConversationStateUpdateEvent`; the server also sends one on connect and
  after every pause and interrupt that takes effect at once (not after a
  pause that waits for a tool step, `F05.pause-tool-step`). Counting them
  (`--expect-min`) is how the recipes prove a run ended when no status
  changes (`F05.run-finished-noop`).
- `stuck` is not an error: no `ConversationErrorEvent`. `/run` on a
  `stuck` conversation resumes it with a fresh detection window (only events
  after the resume count), so a model that keeps repeating itself makes four
  more calls and ends `stuck` again; new input also resets the window
  (`F05.stuck-rerun`, `F05.stuck-new-input`). A conversation created with
  `stuck_detection: false` never ends `stuck`.
- `max_iterations` counts agent steps per run, not per conversation: every
  `/run` starts from zero (`F05.max-iterations-resume`). A step that ends
  with `finish` on the last allowed iteration stays `finished`.
- The SDK's per-run cost cap (`MaxBudgetReached`) is not reachable through
  this API: `EventService` builds the conversation without
  `max_budget_per_run`, which only sub-agent definitions set (F27).
- `/run` on a conversation waiting for confirmation approves the pending
  actions; pause, interrupt, pause and resume of `/goal` loops, conversation
  webhooks on pause and interrupt, and credential bindings are covered by
  their own families.
- SDK and TypeScript `RemoteConversation.run()` post the same `/run`; the
  SDK accepts a 409 as "already running" and waits for that run to end
  instead of failing, so the 409 recipes here are the only place that status
  is visible.
