# Event webhooks and product telemetry

What the server pushes out on its own, with no route to call. Every entry in
`config.webhooks` (a `WebhookSpec`) subscribes to every conversation: it
buffers the conversation's events and POSTs them as a JSON array to
`{base_url}/events/<conversation id hex>`, and it POSTs the conversation's
`ConversationInfo` to `{base_url}/conversations` when a conversation is
created, paused, interrupted, updated or deleted. Requests carry the
configured `headers` and the server's own session key, batches flush when
`event_buffer_size` is reached or `flush_delay` seconds after the first queued
event (or when the queue reaches `max_batch_bytes`), failed batches are
retried and requeued, queue limits drop the oldest events, and queued events
are flushed when a conversation closes. `POST /api/conversations/unload`
closes every loaded conversation at once, posting their queues, before an
operator revokes the server's key. Automations and the OpenHands app server consume
these. With `OPENHANDS_TRAJECTORY_SPOOL` and `OPENHANDS_TRAJECTORY_CLOUD_URL`
set, the server also uploads each conversation's trajectory journal to that
URL (OpenHands Cloud in production); unload and delete upload it first. A row the receiver refuses goes out as a small `row_rejected` gap so the rest still arrives, and a journal deleted (or set aside because Cloud holds more rows than it) goes on in a new capture that starts with a `journal_lost` gap. Separately, product telemetry ships a small allowlisted set of
sanitized diagnostic events (`agent_server.server_started`,
`conversation_created`, `conversation_finished`, ...) to an exporter, but only
when an exporter is configured *and* consent is granted (by settings or the
environment), and never when `DO_NOT_TRACK` is set.
With `OH_LLM_GATEWAY_ATTRIBUTION` in the server's environment, the server's
LLM calls to an allowlisted OpenAI-compatible gateway also carry the
conversation's id and its allowlisted tags as `x-openhands-*` headers.

Source: `openhands-agent-server/openhands/agent_server/conversation_service.py`, `openhands-agent-server/openhands/agent_server/pub_sub.py`, `openhands-agent-server/openhands/agent_server/config.py`, `openhands-agent-server/openhands/agent_server/env_parser.py`, `openhands-agent-server/openhands/agent_server/telemetry/`, `openhands-agent-server/openhands/agent_server/init_router.py`, `openhands-agent-server/openhands/agent_server/settings_router.py`, `openhands-agent-server/openhands/agent_server/api.py`, `openhands-sdk/openhands/sdk/llm/call_context.py`, `openhands-agent-server/openhands/agent_server/trajectory_upload.py`, `openhands-sdk/openhands/sdk/trajectory/`

Needs: `llm`

Launch: `--webhook-sink`

Routes: `POST /api/conversations/unload`

## Sub-features

- `F32.events-post`: a run's events reach `POST {base_url}/events/<conversation id hex, no dashes>` as JSON arrays, through the agent's reply and the `finished` status update.
- `F32.events-session-key`: every webhook request carries `Content-Type: application/json` and the server's first session key as `X-Session-API-Key`.
- `F32.events-full-state`: each attach of a conversation (its creation, and its first use after a restart) posts a transient `ConversationStateUpdateEvent` with key `full_state`.
- `F32.events-no-deltas`: a streaming run's `StreamingDeltaEvent`s reach the events WebSocket but never a webhook.
- `F32.conversation-created`: creating a conversation POSTs its `ConversationInfo` to `{base_url}/conversations`.
- `F32.conversation-lifecycle`: pausing, interrupting, updating and deleting a conversation each POST its info again (`paused`, `paused`, the new title, `deleting`).
- `F32.custom-headers`: a webhook's `headers` and a `base_url` path prefix apply to both event and conversation posts.
- `F32.buffer-size`: once `event_buffer_size` events are queued they are posted at once, without waiting for `flush_delay`.
- `F32.buffer-stranded`: events that arrive while a batch is in flight are posted as soon as the buffer is full again, not held until `flush_delay` (see Gotchas).
- `F32.unload`: `POST /api/conversations/unload` closes every loaded conversation without stopping the server and answers 200 `{unloaded, trajectories_pending}`; an attached events WebSocket closes with code 1012, and each conversation's queued webhook events are posted before the response.
- `F32.unload-validation`: `timeout_seconds` 0 or above 60 answers 422 and unloads nothing (no post, the lease stays).
- `F32.unload-reload`: an unloaded conversation loads again on its next request with the same events and accepts a new message, and a second unload closes it again.
- `F32.trajectory-upload`: with `OPENHANDS_TRAJECTORY_SPOOL` and `OPENHANDS_TRAJECTORY_CLOUD_URL`, each conversation's journal is uploaded to `{url}/trajectories/<conversation hex>/<capture hex>` (GET, then POST `?first=N` NDJSON rows with the session key); unload sends it through `capture_end` before it returns and counts a journal the receiver has not acknowledged in `trajectories_pending`; deleting a conversation uploads its journal, then removes it.
- `F32.trajectory-webhook-credential`: trajectory requests also carry the headers of the first `config.webhooks` entry whose `base_url` covers `OPENHANDS_TRAJECTORY_CLOUD_URL` as a path prefix (Cloud's `X-Callback-Key`), next to the session key; a webhook that is only a string prefix, or a later covering one, lends nothing, and the credential is not written to the server's state or log.
- `F32.trajectory-refused-rows`: a receiver that refuses a trajectory `POST` with 403 (an edge WAF in front of Cloud blocking the content), 413 or 422 does not stall the capture: the uploader logs a WARNING `Cloud refused rows A..B of <journal>: <status>`, halves the batch and sends again down to one row, sends a row refused on its own as `capture_gap{kind: "row_rejected", row_kind, status}` at that row's `seq`, keeping only the replaced row's linking IDs (`event_index` and `event_seq` for an event row; `attempt_id`, `action_id`, `tool_call_id`, `child_conversation_id` when it has them) and no payloads or other content, and delivers the rest of the journal through `capture_end`, so unload reports `trajectories_pending: 0` and the delivered journal is deleted.
- `F32.trajectory-journal-lost`: a journal deleted under a loaded conversation does not end its upload: the conversation's next write goes to a new capture, uploaded at `{url}/trajectories/<conversation hex>/<new capture hex>` from `capture_start` and `capture_gap{kind: "journal_lost", lost_capture_id: <deleted capture hex>}` through `capture_end`, and the server logs `Trajectory journal <path> was removed or replaced; capture goes on in <path>`. The SDK twin is `S20.trajectory-journal-lost`.
- `F32.trajectory-cloud-ahead`: when the receiver acknowledges more rows than the journal holds (`acked_through` beyond its last `seq`), the server logs ERROR `Cloud holds rows 1..M of <journal> but the journal ends at N` and renames the journal (`*.sqlite3`, `-wal`, `-shm`) to `*.held` at once, even while its conversation is loaded; the conversation's next write goes on in a new capture (`journal_lost`), and held files are never sent again.
- `F32.flush-delay`: a partial buffer is posted `flush_delay` seconds after its first event; later events do not restart the timer.
- `F32.webhook-spec-docs`: the `WebhookSpec` field descriptions published in the OpenAPI schema (the item type of `POST /api/init`'s `webhooks`) state the real event path and flush timer (see Gotchas).
- `F32.flush-on-close`: deleting a conversation posts its queued events before the `DELETE` returns, and a graceful server stop posts every conversation's queue.
- `F32.backpressure`: `max_batch_bytes` caps each request (an event larger than it is posted alone), and `max_queue_size` and `max_queue_bytes` drop the oldest queued events with a warning.
- `F32.retry`: a receiver that answers 500 gets `num_retries + 1` attempts per event batch and per conversation post.
- `F32.requeue`: a batch that exhausted its retries is requeued and sent again on the next flush, not dropped.
- `F32.slow-receiver`: a slow webhook receiver must not keep a conversation that reports `finished` from accepting a new run (reproduces a real 409; see Gotchas).
- `F32.env-config`: `OH_WEBHOOKS_0_*` environment variables configure a webhook and override the config file's first webhook field by field.
- `F32.telemetry-off-by-default`: no exporter, or the `http` exporter without consent, delivers nothing.
- `F32.telemetry-lifecycle`: with the `http` exporter and consent, `server_started` arrives at boot and `server_stopped` at a graceful stop, as `{"schema_version": 1, "events": [...]}` with the configured Bearer token.
- `F32.telemetry-conversation`: a run emits `conversation_created` and `conversation_finished` under the request's `user_id`, with a pseudonymous `conversation_ref` and without the prompt or the conversation id.
- `F32.telemetry-request-failed`: an unhandled 500 emits `request_failed` with the route template (never the concrete path), the exception class and the response's `error_id`, attributed to `X-OpenHands-Telemetry-Distinct-Id`, without the exception message.
- `F32.telemetry-conversation-failed`: a run that ends in `error` emits `conversation_failed` (`terminal_status` `error`) and `conversation_error` with the error code as `error_class`, without the error's detail text.
- `F32.telemetry-usage-buckets`: `conversation_finished` reports token and cost buckets from the run's real usage.
- `F32.telemetry-consent-settings`: granting or denying consent with `PATCH /api/settings` `misc_settings_diff` starts or stops delivery immediately, and persisted consent enables telemetry after a restart.
- `F32.telemetry-env-override`: `OH_TELEMETRY_CONSENT=denied` with `OH_TELEMETRY_CONSENT_MODE=override` beats a granted setting.
- `F32.telemetry-kill-switch`: `DO_NOT_TRACK=1` beats every consent source.
- `F32.telemetry-salt-and-kind`: without a salt `conversation_ref` is keyed by `OH_SECRET_KEY` (the same ref across restarts); `OH_TELEMETRY_SALT` re-keys it (again the same across restarts), and `OH_TELEMETRY_DEPLOYMENT_KIND` tags every event.
- `F32.telemetry-salt-docs`: the `TelemetrySpec.salt` description published in the OpenAPI schema states the real fallback key (the secret key).
- `F32.gateway-attribution`: with `OH_LLM_GATEWAY_ATTRIBUTION` (JSON: gateway base URL -> allowed tag keys) in the server's environment, a conversation created with `tags` whose LLM (provider `openai`, `openai_like`, `litellm_proxy` or native `anthropic` Messages) uses an allowlisted `base_url` sends `x-openhands-root-session-id: <conversation id>` and `x-openhands-tag-<key>` for its allowlisted tags on every model call; a base URL that is not listed, or a server without the variable, sends neither, while `x-litellm-session-id` is always sent. The SDK twin is `S20.gateway-attribution`.
- `F32.deferred-init`: a dormant pod sends nothing until `POST /api/init` delivers `telemetry` and `webhooks`; then `server_started`, conversation telemetry and webhooks flow.
- `F32.deferred-init-flag`: events from an initialized deferred pod report `deferred_init: true`.

## How to get to it (agent POV)

- Config: `webhooks` in the JSON config file (`OPENHANDS_AGENT_SERVER_CONFIG_PATH`),
  each a `WebhookSpec`: `base_url`, `headers`, `event_buffer_size` (5),
  `flush_delay` (30 s), `num_retries` (3), `retry_delay` (5 s),
  `max_queue_size`, `max_batch_bytes`, `max_queue_bytes`. `launch
  --webhook-sink` starts a recording sink named `webhooks` and adds it with
  `flush_delay` 1; `restart --config-json '{"webhooks": [...]}'` replaces the
  list. Every recipe reads deliveries with `sink read`. The OpenAPI
  document (`GET /openapi.json`) publishes `WebhookSpec` and `TelemetrySpec`
  with their field descriptions, as parts of `POST /api/init`'s body
  (`InitRequest`); `F32.webhook-spec-docs` and `F32.telemetry-salt-docs`
  read them there.
- Environment: `OH_WEBHOOKS='[...]'` or `OH_WEBHOOKS_0_BASE_URL`,
  `OH_WEBHOOKS_0_EVENT_BUFFER_SIZE`, `OH_WEBHOOKS_0_FLUSH_DELAY`,
  `OH_WEBHOOKS_0_HEADERS` (JSON) and so on; they override the file
  (`F32.env-config`).
- REST (side effects, owned by other families): `POST /api/conversations`,
  `POST /api/conversations/{id}/events`, `/run`, `/pause`, `/interrupt`,
  `PATCH` and `DELETE /api/conversations/{id}` produce the deliveries; `PATCH /api/settings`
  with `misc_settings_diff.telemetry.consent` (`granted`, `denied`) is the
  consent switch Agent Canvas flips; `POST /api/init` can deliver `webhooks`
  and `telemetry` to a deferred pod.
- Telemetry config: `OH_TELEMETRY_EXPORTER` (`none`, `http`, `posthog`),
  `OH_TELEMETRY_HTTP_ENDPOINT`, `OH_TELEMETRY_HTTP_TOKEN`,
  `OH_TELEMETRY_FLUSH_DELAY`, `OH_TELEMETRY_EVENT_BUFFER_SIZE`,
  `OH_TELEMETRY_SALT`, `OH_TELEMETRY_DEPLOYMENT_KIND` (or `telemetry` in the
  config file); consent from `misc_settings.telemetry.consent`,
  `OH_TELEMETRY_CONSENT` (`granted`/`denied`) with
  `OH_TELEMETRY_CONSENT_MODE` (`seed`, default, or `override`), and the
  `DO_NOT_TRACK` kill switch. The recipes use `restart --env`.
- Environment: `OH_LLM_GATEWAY_ATTRIBUTION='{"<gateway base url>": ["<tag key>", ...]}'`
  on the server process (`launch --env`), with `tags` on
  `POST /api/conversations` (`conversation start --tag K=V`) and an agent LLM
  whose `base_url` is that gateway (`F32.gateway-attribution`). The
  recipe's gateway is an `llm-stub`, whose request log keeps each request's
  headers.
- SDK / TypeScript client: no client method; `StartConversationRequest.user_id`
  becomes the telemetry `distinct_id`, and `X-OpenHands-Telemetry-Distinct-Id`
  attributes `request_failed` events. Receivers are the automation service
  and the OpenHands app server (`/events/{id}` and `/conversations`).
- REST: `POST /api/conversations/unload` with `{"timeout_seconds": N}`
  (default 10, `0 < N <= 60`), answering `{unloaded, trajectories_pending}`.
  OpenHands Cloud calls it before it revokes a sandbox's key and pauses or
  deletes it; no SDK or TypeScript client method wraps it.
- Trajectory upload: `OPENHANDS_TRAJECTORY_SPOOL` (journal directory) and
  `OPENHANDS_TRAJECTORY_CLOUD_URL` (receiver base URL) in the server's
  environment (`launch --env`); the protocol is
  `openhands-sdk/openhands/sdk/trajectory/README.md`. Requests carry the
  session key and the headers of the first `config.webhooks` entry whose
  `base_url` covers the upload URL (OpenHands Cloud configures its webhook
  at the same `<web_url>/api/v1/webhooks` with `X-Callback-Key`). The recipes' receiver
  is an `http-sink`: with a fixed reply, or with `--trajectory` a receiver
  that stores rows per capture and answers `acked_through`, plus `--refuse
  TEXT` to answer 403 (HTML) to any request whose body contains `TEXT`, as
  an edge WAF does.

## Driving it with control-agent-server

Preconditions:

- A fresh run launched with `--webhook-sink` is live and exported: the CLI
  started a recording sink named `webhooks` and wrote it into
  `config.webhooks` with `flush_delay` 1 (default `event_buffer_size` 5,
  `num_retries` 3). `$DEEPSEEK_API_KEY` is set. The block below activates
  deepseek-flash and keeps the sink's URL in `$WH` for the bullets that
  rewrite `webhooks`.
  ```sh
  control-agent-server llm preset deepseek
  WH=$(control-agent-server fixture http-sink --name webhooks --print-path)
  test -n "$WH"
  ```
- Bullets run top to bottom on this one run. Several bullets `restart` it with
  a new `webhooks` list (`restart --config-json` replaces the whole list) or
  new telemetry variables; each says so. Asynchronous deliveries are awaited
  with `sink read --wait N`, which polls until `--expect-min` holds and then
  applies `--expect-max`; an exact count therefore means "no more had
  arrived when the minimum did".

- **A run's events reach the webhook (`F32.events-post`).** A real
  deepseek-flash run with the launch webhook (`flush_delay` 1, buffer 5).
  ```sh
  CID=$(control-agent-server conversation start --tools none --no-autotitle --prompt 'Reply with exactly: ok' --wait --print-id)
  HEX=${CID//-/}
  control-agent-server sink read --path "/events/$HEX" --contains '"key": "execution_status", "value": "finished"' --expect-min 1 --wait 15 --save F32.events-post/finished
  MID=$(control-agent-server api GET "/api/conversations/$CID/events/search" --query source=agent --query sort_order=TIMESTAMP_DESC --query limit=1 --field items.0.id)
  test -n "$MID"
  control-agent-server sink read --path "/events/$HEX" --contains "\"id\": \"$MID\"" --expect-min 1 --expect-max 1
  control-agent-server sink read --path "/events/$HEX" --contains '"body": {' --expect-max 0
  control-agent-server sink read --path "/events/$CID" --expect-max 0
  ```
  The deliveries go to `/events/<id without dashes>` (none to the dashed id),
  every body is a JSON array (no object body), one of them carries the
  `execution_status` → `finished` update, and the agent's last stored event
  (its reply, a `MessageEvent` or a `finish` `ActionEvent` depending on the
  model) arrives exactly once, with the id `GET .../events/search` returns.
- **Session key and content type on every request (`F32.events-session-key`).**
  The receiver can call back with the server's own key.
  ```sh
  test -s "$AGENT_SERVER_VERIFY_RUN/private/session_api_key"
  TOTAL=$(control-agent-server sink read | python3 -c 'import json, sys; print(json.load(sys.stdin)["requests"])')
  test "$TOTAL" -ge 2
  control-agent-server sink read --contains "\"X-Session-API-Key\": \"$(cat "$AGENT_SERVER_VERIFY_RUN/private/session_api_key")\"" --expect-min "$TOTAL" --save F32.events-session-key/all-requests
  control-agent-server sink read --contains '"Content-Type": "application/json"' --expect-min "$TOTAL"
  ```
  Every request recorded so far (event batches and conversation posts) has
  `X-Session-API-Key` equal to the run's key and a JSON content type. The
  saved evidence shows the header as `<redacted:session-api-key>`.
- **Conversation created (`F32.conversation-created`).** The run above posted
  its `ConversationInfo` once.

  Requires: `F32.events-post`
  ```sh
  control-agent-server sink read --path /conversations --contains "\"id\": \"$CID\"" --expect-min 1 --expect-max 1 --wait 15 --save F32.conversation-created/info
  control-agent-server sink read --path /conversations --contains '"body": [' --expect-max 0
  control-agent-server api GET "/api/conversations/$CID" --check execution_status eq finished
  ```
  Exactly one object body for the conversation reached `/conversations`: the
  run's completion is reported only on the events webhook (previous bullet),
  never as a second conversation post.
- **Full-state snapshot on every attach (`F32.events-full-state`).** The
  snapshot is transient: it is sent to subscribers, not stored. After a
  restart, the first route that loads the conversation re-attaches the
  webhook and sends a new one.

  Requires: `F32.events-post`
  ```sh
  control-agent-server sink read --path "/events/$HEX" --contains '"key": "full_state"' --expect-min 2 --expect-max 2 --wait 15
  control-agent-server sink read --path "/events/$HEX" --contains '"api_key": "**********"' --expect-min 1
  test -n "$DEEPSEEK_API_KEY"
  control-agent-server sink read --contains "$DEEPSEEK_API_KEY" --expect-max 0
  control-agent-server conversation events "$CID" --key full_state --expect-count 0
  control-agent-server restart
  control-agent-server api GET "/api/conversations/$CID/events/search" --query limit=1 --expect 200 --quiet
  control-agent-server sink read --path "/events/$HEX" --contains '"key": "full_state"' --expect-min 3 --expect-max 3 --wait 15 --save F32.events-full-state/after-restart
  ```
  Two snapshots arrived during the run (one when the webhook attached at
  creation, one with the final state); they carry the agent's LLM config
  with `api_key` masked, and the real DeepSeek key appears in no delivery.
  None is in the stored events, and the events search after the restart
  produced a third.
- **Conversation lifecycle posts (`F32.conversation-lifecycle`).** Pause,
  interrupt, rename and delete an idle conversation (no model is needed).
  ```sh
  LID=$(control-agent-server conversation start --placeholder-agent --no-run --prompt QA_F32_LIFE --no-autotitle --print-id)
  control-agent-server api POST "/api/conversations/$LID/pause" --expect 200
  control-agent-server api GET "/api/conversations/$LID" --check execution_status eq paused
  control-agent-server sink read --path /conversations --contains '"execution_status": "paused"' --expect-min 1 --expect-max 1 --wait 15
  control-agent-server api POST "/api/conversations/$LID/interrupt" --expect 200
  control-agent-server sink read --path /conversations --contains '"execution_status": "paused"' --expect-min 2 --expect-max 2 --wait 15
  control-agent-server api PATCH "/api/conversations/$LID" --json '{"title": "QA_F32_TITLE"}' --expect 200
  control-agent-server api GET "/api/conversations/$LID" --check title eq QA_F32_TITLE
  control-agent-server api DELETE "/api/conversations/$LID" --expect 200
  control-agent-server api GET "/api/conversations/$LID" --expect 404
  control-agent-server sink read --path /conversations --contains "\"id\": \"$LID\"" --expect-min 5 --expect-max 5 --wait 15 --save F32.conversation-lifecycle/posts
  control-agent-server sink read --path /conversations --contains '"execution_status": "paused"' --expect-min 3 --expect-max 3
  control-agent-server sink read --path /conversations --contains '"title": "QA_F32_TITLE"' --expect-min 2 --expect-max 2
  control-agent-server sink read --path /conversations --contains '"execution_status": "deleting"' --expect-min 1 --expect-max 1
  ```
  Five posts for the conversation: created (`idle`), paused, interrupted
  (still `paused`; each awaited before the next action, because the posts
  are unordered background tasks), renamed (still `paused`, new title) and
  deleting (with the title). This is the only paused or deleted conversation
  on this path so far, so the status counts are exact.
- **No streaming deltas on webhooks (`F32.events-no-deltas`).** A streaming
  run, with the events WebSocket as the positive control.
  ```sh
  SID=$(control-agent-server conversation start --tools none --no-autotitle --llm-json '{"stream": true}' --no-run --prompt 'Count from 1 to 20 separated by spaces.' --print-id)
  control-agent-server ws start "/sockets/events/$SID" --name qa-f32-deltas --duration 180
  control-agent-server api POST "/api/conversations/$SID/run" --expect 200
  control-agent-server conversation wait "$SID" --until finished --timeout 120
  control-agent-server ws stop qa-f32-deltas --expect-kind StreamingDeltaEvent --wait 10 --save F32.events-no-deltas/socket
  control-agent-server sink read --path "/events/${SID//-/}" --contains '"key": "execution_status", "value": "finished"' --expect-min 1 --wait 15
  control-agent-server sink read --path "/events/${SID//-/}" --contains StreamingDeltaEvent --expect-max 0 --save F32.events-no-deltas/webhook
  ```
  The socket received `StreamingDeltaEvent` frames; the webhook received the
  run's events through the `finished` update but no delta.
- **Custom headers, path prefix and buffer size (`F32.custom-headers`, `F32.buffer-size`).**
  Restart with one webhook under a path prefix, a custom header,
  `event_buffer_size` 2 and a 600 s `flush_delay`, so only a full buffer can
  trigger a post.
  ```sh
  control-agent-server restart --config-json "{\"webhooks\": [{\"base_url\": \"$WH/qa-f32-b\", \"event_buffer_size\": 2, \"flush_delay\": 600, \"headers\": {\"X-QA-F32\": \"qa-f32-header\"}}]}"
  BID=$(control-agent-server conversation start --placeholder-agent --no-autotitle --print-id)
  control-agent-server sink read --path "/qa-f32-b/events/${BID//-/}" --expect-max 0
  control-agent-server conversation send "$BID" --text QA_F32_BUFFER --no-run
  control-agent-server sink read --path "/qa-f32-b/events/${BID//-/}" --contains '"key": "full_state"' --expect-min 1 --expect-max 1 --wait 10 --save F32.buffer-size/first-batch
  control-agent-server sink read --path "/qa-f32-b/events/${BID//-/}" --contains SystemPromptEvent --expect-min 1 --expect-max 1
  control-agent-server sink read --path "/qa-f32-b/events/" --contains '"X-QA-F32": "qa-f32-header"' --expect-min 1 --save F32.custom-headers/events
  control-agent-server sink read --path /qa-f32-b/conversations --contains "\"id\": \"$BID\"" --expect-min 1
  control-agent-server sink read --path /qa-f32-b/conversations --contains '"X-QA-F32": "qa-f32-header"' --expect-min 1
  ```
  Creating the conversation queued only the snapshot (1 < 2: nothing posted);
  the message's first event filled the buffer and the pair (`full_state`,
  `SystemPromptEvent`) was posted within seconds although the timer is
  600 s. Both the event batch and the conversation post went under
  `/qa-f32-b/` with `X-QA-F32` (plus the session key).
- **Events published during an in-flight batch (`F32.buffer-stranded`).**
  Same conversation: the message and its `last_user_message_id` update were
  published while that first batch was being posted, so the buffer (2) is
  full again and they are posted as soon as that POST returns. The stored
  events come first, so the bullet can only fail on the delivery.

  Requires: `F32.custom-headers`
  ```sh
  control-agent-server conversation events "$BID" --kinds MessageEvent --contains QA_F32_BUFFER --expect-count 1
  control-agent-server conversation events "$BID" --key last_user_message_id --expect-count 1
  control-agent-server sink read --path "/qa-f32-b/events/${BID//-/}" --contains QA_F32_BUFFER --expect-min 1 --wait 10 --save F32.buffer-stranded/after-wait
  ```
  The message and its update are stored, and the user message reached the
  sink within 10 s in a second batch, without waiting for the 600 s timer,
  the next burst of events, or the conversation's close. See Gotchas.
- **Flush on delete and on shutdown (`F32.flush-on-close`).**
  Restart with `event_buffer_size` 100 and a 600 s timer, so nothing is
  posted unless the conversation closes. The `sleep` gives a wrongly short
  timer the chance to fire (the server's timer is under test). Both restarts
  are shutdowns under test.

  Requires: `F32.custom-headers`
  ```sh
  control-agent-server restart --config-json "{\"webhooks\": [{\"base_url\": \"$WH/qa-f32-c\", \"event_buffer_size\": 100, \"flush_delay\": 600}]}"
  control-agent-server sink read --path "/qa-f32-b/events/${BID//-/}" --contains QA_F32_BUFFER --expect-min 1 --save F32.flush-on-close/stranded-after-stop
  DID=$(control-agent-server conversation start --placeholder-agent --no-run --prompt QA_F32_DELETE --no-autotitle --print-id)
  ZID=$(control-agent-server conversation start --placeholder-agent --no-run --prompt QA_F32_SHUTDOWN --no-autotitle --print-id)
  sleep 2
  control-agent-server sink read --path /qa-f32-c/events/ --expect-max 0
  control-agent-server api DELETE "/api/conversations/$DID" --expect 200
  control-agent-server sink read --path "/qa-f32-c/events/${DID//-/}" --contains QA_F32_DELETE --expect-min 1 --expect-max 1 --save F32.flush-on-close/after-delete
  control-agent-server sink read --path "/qa-f32-c/events/${ZID//-/}" --expect-max 0
  control-agent-server restart
  control-agent-server sink read --path "/qa-f32-c/events/${ZID//-/}" --contains QA_F32_SHUTDOWN --expect-min 1 --save F32.flush-on-close/after-restart
  control-agent-server api GET "/api/conversations/$ZID" --expect 200
  ```
  `QA_F32_BUFFER` is at `/qa-f32-b/` after the first restart (already
  posted by `F32.buffer-stranded`, or by that graceful stop). Nothing was
  posted for either new conversation after 2 s; the `DELETE` returned only
  after the queued events (snapshot, system prompt, message and its
  `last_user_message_id` update) were posted in one batch, and the graceful
  stop of the second `restart` posted the other conversation's queue, which
  still exists afterwards.
- **Unload every conversation (`F32.unload`, `F32.unload-validation`, `F32.unload-reload`).**
  A second server whose one webhook holds events (buffer 100, 600 s timer),
  so only a close posts them. Its conversation has an events socket
  attached. Two invalid timeouts come first and must leave no trace.
  ```sh
  U=$(control-agent-server launch --new --name f32-unload --config-json "{\"webhooks\": [{\"base_url\": \"$WH/qa-f32-u\", \"event_buffer_size\": 100, \"flush_delay\": 600}]}" --print-run)
  trap 'control-agent-server stop --run "$U" >/dev/null' EXIT
  UC=$(control-agent-server conversation start --run "$U" --placeholder-agent --no-run --prompt QA_F32_UNLOAD --no-autotitle --print-id)
  NU=$(control-agent-server api GET "/api/conversations/$UC/events/count" --run "$U" --field .)
  test "$NU" -ge 2
  control-agent-server ws start "/sockets/events/$UC" --run "$U" --name qa-f32-unload --duration 120
  control-agent-server state ls --run "$U" --conversation "$UC" owner_lease.json --expect-count 1
  sleep 2
  control-agent-server sink read --path /qa-f32-u/events/ --expect-max 0
  control-agent-server api POST /api/conversations/unload --run "$U" --json '{"timeout_seconds": 0}' --expect 422 --save F32.unload-validation/zero
  control-agent-server api POST /api/conversations/unload --run "$U" --json '{"timeout_seconds": 61}' --expect 422 --save F32.unload-validation/above-max
  control-agent-server sink read --path /qa-f32-u/events/ --expect-max 0
  control-agent-server state ls --run "$U" --conversation "$UC" owner_lease.json --expect-count 1
  control-agent-server api POST /api/conversations/unload --run "$U" --json '{}' --expect 200 --check unloaded eq 1 --check trajectories_pending eq 0 --save F32.unload/unload
  control-agent-server sink read --path "/qa-f32-u/events/${UC//-/}" --contains QA_F32_UNLOAD --expect-min 1 --expect-max 1 --save F32.unload/events-posted
  control-agent-server ws stop qa-f32-unload --run "$U" --expect-close 1012 --wait 10 --save F32.unload/socket
  control-agent-server state ls --run "$U" --conversation "$UC" owner_lease.json --expect-count 0
  control-agent-server api GET "/api/conversations/$UC/events/count" --run "$U" --check . eq "$NU" --save F32.unload-reload/events-after-reload
  control-agent-server state ls --run "$U" --conversation "$UC" owner_lease.json --expect-count 1
  control-agent-server conversation events "$UC" --run "$U" --kinds MessageEvent --contains QA_F32_UNLOAD --expect-count 1
  control-agent-server conversation send "$UC" --run "$U" --text QA_F32_RELOADED --no-run
  control-agent-server conversation events "$UC" --run "$U" --kinds MessageEvent --contains QA_F32_RELOADED --expect-count 1
  control-agent-server api POST /api/conversations/unload --run "$U" --json '{"timeout_seconds": 5}' --expect 200 --check unloaded eq 1 --save F32.unload-reload/second-unload
  control-agent-server sink read --path "/qa-f32-u/events/${UC//-/}" --contains QA_F32_RELOADED --expect-min 1 --save F32.unload-reload/events-posted
  control-agent-server api GET "/api/conversations/$UC" --run "$U" --expect 200 --check execution_status eq idle
  control-agent-server stop --run "$U"
  ```
  Nothing was posted after 2 s. `timeout_seconds` 0 and 61 are 422 and the
  conversation stays loaded (lease present, nothing posted). The valid
  unload answers `unloaded: 1`, `trajectories_pending: 0` (no trajectory
  upload configured), and when it returns the queued events, the prompt
  among them, are already at the sink (read without waiting); the socket
  was closed with 1012 ("Server shutting down": clients reconnect) and the
  lease deleted. The events count then loads the conversation again (new
  lease) with the same events; a new message is stored, and a second unload
  closes it again and posts it.
- **Trajectory journals reach the receiver (`F32.trajectory-upload`).**
  A second server with a trajectory spool in its run directory and the
  upload URL pointing at an `http-sink` that answers every request
  `200 {"acked_through": 0}`: the receiver holds nothing yet (the `GET`)
  and never acknowledges what it is sent, so the uploader keeps the
  journal pending and backs off after each `POST` (see Gotchas).
  ```sh
  TRJ=$(control-agent-server fixture http-sink --name qa-f32-trajectories --status 200 --body '{"acked_through": 0}' --print-path)
  T=$(control-agent-server launch --new --name f32-trajectory --env "OPENHANDS_TRAJECTORY_SPOOL=$AGENT_SERVER_VERIFY_RUN/qa-f32-spool" --env "OPENHANDS_TRAJECTORY_CLOUD_URL=$TRJ" --print-run)
  trap 'control-agent-server stop --run "$T" >/dev/null' EXIT
  TC=$(control-agent-server conversation start --run "$T" --placeholder-agent --no-run --prompt QA_F32_TRAJECTORY --no-autotitle --print-id)
  ls "$AGENT_SERVER_VERIFY_RUN/qa-f32-spool/${TC//-/}/"*.sqlite3
  control-agent-server sink read --name qa-f32-trajectories --path "/trajectories/${TC//-/}/" --contains '"method": "GET"' --expect-min 1 --wait 20
  control-agent-server sink read --name qa-f32-trajectories --path "/trajectories/${TC//-/}/" --contains capture_end --expect-max 0
  control-agent-server api POST /api/conversations/unload --run "$T" --json '{"timeout_seconds": 2}' --expect 200 --check unloaded eq 1 --check trajectories_pending eq 1 --save F32.trajectory-upload/unload
  control-agent-server sink read --name qa-f32-trajectories --path "/trajectories/${TC//-/}/" --contains capture_end --expect-min 1 --save F32.trajectory-upload/after-unload
  control-agent-server sink read --name qa-f32-trajectories --path "/trajectories/${TC//-/}/" --contains 'first=1' --expect-min 1
  control-agent-server sink read --name qa-f32-trajectories --path "/trajectories/${TC//-/}/" --contains QA_F32_TRAJECTORY --expect-min 1
  control-agent-server sink read --name qa-f32-trajectories --path "/trajectories/${TC//-/}/" --contains application/x-ndjson --expect-min 1
  NT=$(control-agent-server sink read --name qa-f32-trajectories | jq .requests)
  control-agent-server sink read --name qa-f32-trajectories --contains "\"X-Session-API-Key\": \"$(cat "$T/private/session_api_key")\"" --expect-min "$NT"
  DC=$(control-agent-server conversation start --run "$T" --placeholder-agent --no-run --prompt QA_F32_TRAJ_DELETE --no-autotitle --print-id)
  ls "$AGENT_SERVER_VERIFY_RUN/qa-f32-spool/${DC//-/}/"*.sqlite3
  control-agent-server sink read --name qa-f32-trajectories --path "/trajectories/${DC//-/}/" --contains capture_end --expect-max 0
  control-agent-server api DELETE "/api/conversations/$DC" --run "$T" --expect 200
  control-agent-server sink read --name qa-f32-trajectories --path "/trajectories/${DC//-/}/" --contains capture_end --expect-min 1 --save F32.trajectory-upload/after-delete
  test ! -e "$AGENT_SERVER_VERIFY_RUN/qa-f32-spool/${DC//-/}"
  control-agent-server stop --run "$T"
  ```
  The journal exists as soon as the conversation loads and the uploader
  asks the receiver what it holds (`GET`) within seconds, but `capture_end`
  is sent only once the conversation closes. Unload closed it, sent the
  rows from `?first=1` through `capture_end` (the prompt among them) as
  `application/x-ndjson` with the server's session key before returning,
  and reports `trajectories_pending: 1` because the receiver acknowledged
  nothing. `DELETE` sent the deleted conversation's journal through
  `capture_end` before it answered, then removed its spool directory.
- **Uploads carry the Cloud webhook credential (`F32.trajectory-webhook-credential`).**
  A server whose upload URL is Cloud's shape (`<sink>/api/v1/webhooks`) and
  whose `webhooks` are, in order: a decoy whose `base_url`
  (`<sink>/api/v1/web`) is a string prefix of the upload URL but not a path
  prefix, the Cloud webhook (`base_url` equal to the upload URL, header
  `X-Callback-Key` with a per-run value), and a broader webhook
  (`<sink>/api/v1`) that also covers it. Every webhook has `num_retries` 0:
  the `--trajectory` sink answers their posts 409, which only adds noise.
  ```sh
  CW=$(control-agent-server fixture http-sink --name qa-f32-cred --trajectory --print-path)
  CB="$CW/api/v1/webhooks"
  CRED="QA_F32_CALLBACK_$(python3 -c 'import secrets; print(secrets.token_hex(8))')"
  K=$(control-agent-server launch --new --name f32-cred --env "OPENHANDS_TRAJECTORY_SPOOL=$AGENT_SERVER_VERIFY_RUN/qa-f32-cred-spool" --env "OPENHANDS_TRAJECTORY_CLOUD_URL=$CB" --config-json "{\"webhooks\": [{\"base_url\": \"$CW/api/v1/web\", \"num_retries\": 0, \"headers\": {\"X-QA-Decoy\": \"qa-f32-decoy\"}}, {\"base_url\": \"$CB\", \"num_retries\": 0, \"headers\": {\"X-Callback-Key\": \"$CRED\"}}, {\"base_url\": \"$CW/api/v1\", \"num_retries\": 0, \"headers\": {\"X-QA-Second\": \"qa-f32-second\"}}]}" --print-run)
  trap 'control-agent-server stop --run "$K" >/dev/null' EXIT
  KC=$(control-agent-server conversation start --run "$K" --placeholder-agent --no-run --prompt QA_F32_CRED --no-autotitle --print-id)
  KP="/api/v1/webhooks/trajectories/${KC//-/}/"
  control-agent-server sink read --name qa-f32-cred --path "$KP" --contains '"method": "GET"' --expect-min 1 --wait 20
  control-agent-server api POST /api/conversations/unload --run "$K" --json '{"timeout_seconds": 10}' --expect 200 --check unloaded eq 1 --check trajectories_pending eq 0 --save F32.trajectory-webhook-credential/unload
  control-agent-server sink read --name qa-f32-cred --path "$KP" --contains capture_end --expect-min 1
  NK=$(control-agent-server sink read --name qa-f32-cred --path "$KP" | jq .requests)
  test "$NK" -ge 2
  control-agent-server sink read --name qa-f32-cred --path "$KP" --contains "\"X-Callback-Key\": \"$CRED\"" --expect-min "$NK" --save F32.trajectory-webhook-credential/uploads
  control-agent-server sink read --name qa-f32-cred --path "$KP" --contains "\"X-Session-API-Key\": \"$(cat "$K/private/session_api_key")\"" --expect-min "$NK"
  control-agent-server sink read --name qa-f32-cred --path "$KP" --contains X-QA-Decoy --expect-max 0
  control-agent-server sink read --name qa-f32-cred --path "$KP" --contains X-QA-Second --expect-max 0
  control-agent-server sink read --name qa-f32-cred --path "/api/v1/web/events/${KC//-/}" --contains '"X-QA-Decoy": "qa-f32-decoy"' --expect-min 1 --save F32.trajectory-webhook-credential/decoy-webhook
  control-agent-server sink read --name qa-f32-cred --path "/api/v1/events/${KC//-/}" --contains '"X-QA-Second": "qa-f32-second"' --expect-min 1
  control-agent-server state grep QA_F32_CRED --run "$K" --glob 'server/workspace/conversations/**/*'
  control-agent-server state grep "$CRED" --run "$K" --glob 'server/**/*' --expect-none
  control-agent-server state grep "$CRED" --run "$K" --glob 'home/**/*' --expect-none
  control-agent-server logs --run "$K" --grep "$CRED" --expect-none
  control-agent-server stop --run "$K"
  ```
  Every trajectory request (the `GET` and the `POST`s through
  `capture_end`) carries both the server's session key and the Cloud
  webhook's `X-Callback-Key`, and none carries the decoy's or the broader
  webhook's header: only the first webhook whose `base_url` covers the
  upload URL as a path prefix lends its headers. The decoy and broader
  webhooks still send their own headers on their own event posts (the
  positive control). The receiver acknowledged everything, so unload
  reports `trajectories_pending: 0`. The credential is not in the server's
  conversations, persistence directory or log (the prompt is, which shows
  the search reaches the conversation files). `run.json` and `private/`
  hold the launch config with the value; they are the harness's, not the
  server's, so the searches stay under `server/` and `home/`.
- **Refused rows become gaps (`F32.trajectory-refused-rows`).** A server
  uploads to a `--trajectory` sink that refuses (403, HTML) every request
  whose body contains `QA_F32_WAF_MARKER`; the conversation's prompt is that
  marker, so its message row can never be stored.
  ```sh
  TRC=$(control-agent-server fixture http-sink --name qa-f32-cloud --trajectory --refuse QA_F32_WAF_MARKER --print-path)
  CL="$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f32-cloud.jsonl"
  R=$(control-agent-server launch --new --name f32-refused --env "OPENHANDS_TRAJECTORY_SPOOL=$AGENT_SERVER_VERIFY_RUN/qa-f32-refused-spool" --env "OPENHANDS_TRAJECTORY_CLOUD_URL=$TRC" --print-run)
  trap 'control-agent-server stop --run "$R" >/dev/null' EXIT
  RC=$(control-agent-server conversation start --run "$R" --placeholder-agent --no-run --prompt QA_F32_WAF_MARKER --no-autotitle --print-id)
  RJ=$(ls "$AGENT_SERVER_VERIFY_RUN/qa-f32-refused-spool/${RC//-/}/"*.sqlite3)
  control-agent-server sink read --name qa-f32-cloud --path "/trajectories/${RC//-/}/" --contains '"method": "GET"' --expect-min 1 --wait 20
  control-agent-server api POST /api/conversations/unload --run "$R" --json '{"timeout_seconds": 30}' --expect 200 --check unloaded eq 1 --check trajectories_pending eq 0 --save F32.trajectory-refused-rows/unload
  control-agent-server sink read --name qa-f32-cloud --path "/trajectories/${RC//-/}/" --contains '"status": 403' --expect-min 2 --save F32.trajectory-refused-rows/refused
  control-agent-server sink read --name qa-f32-cloud --path "/trajectories/${RC//-/}/" --contains '"data": {"error_type": null, "event_index": 1, "event_seq": 1, "kind": "row_rejected", "row_kind": "event", "status": 403}, "payloads": {}}, "status": 200}' --expect-min 1 --expect-max 1 --save F32.trajectory-refused-rows/gap
  test "$(jq -c --arg p "/trajectories/${RC//-/}/" 'select((.path | startswith($p)) and .status == 200) | tostring | select(contains("capture_end"))' "$CL" | wc -l)" -ge 1
  test "$(jq -c --arg p "/trajectories/${RC//-/}/" 'select((.path | startswith($p)) and .status == 403) | tostring | select(contains("QA_F32_WAF_MARKER"))' "$CL" | wc -l)" -ge 1
  test "$(jq -c --arg p "/trajectories/${RC//-/}/" 'select((.path | startswith($p)) and .status == 200) | tostring | select(contains("QA_F32_WAF_MARKER"))' "$CL" | wc -l)" -eq 0
  test ! -e "$RJ"
  control-agent-server logs --run "$R" --grep 'Cloud refused rows' --expect-min 2
  control-agent-server stop --run "$R"
  ```
  Every batch holding the message row was refused (403), each refusal
  logged with its row range, the batch halving until the message row was
  alone; that row then went out as a one-row `capture_gap` `row_rejected`
  (`row_kind` `event`, `status` 403, the message's `event_index` and
  `event_seq`, empty `payloads`) that the receiver
  stored (200). The rest of the journal through `capture_end` was stored
  too (the sink stores a batch only when it starts right after the last
  stored `seq`, so the stored rows are contiguous), the marker is in no
  stored request, and unload reports nothing pending and deleted the
  delivered journal.
- **A journal deleted under its conversation (`F32.trajectory-journal-lost`).**
  A server uploads to the same `--trajectory` sink. Its conversation's
  journal files are deleted while it is loaded, then a message is sent.
  ```sh
  TRC=$(control-agent-server fixture http-sink --name qa-f32-cloud --trajectory --refuse QA_F32_WAF_MARKER --print-path)
  LS="$AGENT_SERVER_VERIFY_RUN/qa-f32-lost-spool"
  L=$(control-agent-server launch --new --name f32-lost --env COLUMNS=400 --env "OPENHANDS_TRAJECTORY_SPOOL=$LS" --env "OPENHANDS_TRAJECTORY_CLOUD_URL=$TRC" --print-run)
  trap 'control-agent-server stop --run "$L" >/dev/null' EXIT
  LC=$(control-agent-server conversation start --run "$L" --placeholder-agent --no-run --prompt QA_F32_BEFORE_LOSS --no-autotitle --print-id)
  OLD=$(basename "$(ls "$LS/${LC//-/}/"*.sqlite3)" .sqlite3)
  control-agent-server sink read --name qa-f32-cloud --path "/trajectories/${LC//-/}/$OLD" --contains '"method": "GET"' --expect-min 1 --wait 20
  rm "$LS/${LC//-/}/$OLD".sqlite3*
  control-agent-server conversation send "$LC" --run "$L" --text QA_F32_AFTER_LOSS --no-run
  control-agent-server api POST /api/conversations/unload --run "$L" --json '{"timeout_seconds": 10}' --expect 200 --check unloaded eq 1 --check trajectories_pending eq 0 --save F32.trajectory-journal-lost/unload
  test ! -e "$LS/${LC//-/}/$OLD.lock"
  NEW=$(jq -r --arg p "/trajectories/${LC//-/}/" 'select((.path | startswith($p)) and .method == "POST") | .path' "$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f32-cloud.jsonl" | sed 's|.*/||; s|?.*||' | sort -u)
  test -n "$NEW" && test "$NEW" != "$OLD"
  control-agent-server sink read --name qa-f32-cloud --path "/trajectories/${LC//-/}/$NEW?first=1" --contains "{\\\"error_type\\\":null,\\\"kind\\\":\\\"journal_lost\\\",\\\"lost_capture_id\\\":\\\"$OLD\\\"}" --expect-min 1 --save F32.trajectory-journal-lost/new-capture
  control-agent-server sink read --name qa-f32-cloud --path "/trajectories/${LC//-/}/$NEW" --contains QA_F32_AFTER_LOSS --expect-min 1
  control-agent-server sink read --name qa-f32-cloud --path "/trajectories/${LC//-/}/$NEW" --contains capture_end --expect-min 1
  control-agent-server sink read --name qa-f32-cloud --path "/trajectories/${LC//-/}/" --contains QA_F32_BEFORE_LOSS --expect-max 0
  control-agent-server logs --run "$L" --grep 'removed or replaced; capture goes on' --expect-min 1
  control-agent-server stop --run "$L"
  ```
  The deleted capture was only ever asked what Cloud holds (`GET`); the
  message sent after the deletion went into a new capture, uploaded from
  `?first=1` with `capture_start` and `capture_gap` `journal_lost` naming
  the deleted capture, through `capture_end`. The deleted capture's lock is
  gone, and its rows (the first prompt) never reach the receiver: the gap
  is what records them.
- **Cloud ahead of the journal (`F32.trajectory-cloud-ahead`).** A server
  uploads to a plain `http-sink` that answers every request
  `200 {"acked_through": 1000}`, more rows than any journal here holds.
  ```sh
  AH=$(control-agent-server fixture http-sink --name qa-f32-ahead --body '{"acked_through": 1000}' --print-path)
  AS="$AGENT_SERVER_VERIFY_RUN/qa-f32-ahead-spool"
  A=$(control-agent-server launch --new --name f32-ahead --env COLUMNS=400 --env "OPENHANDS_TRAJECTORY_SPOOL=$AS" --env "OPENHANDS_TRAJECTORY_CLOUD_URL=$AH" --print-run)
  trap 'control-agent-server stop --run "$A" >/dev/null' EXIT
  AC=$(control-agent-server conversation start --run "$A" --placeholder-agent --no-run --prompt QA_F32_AHEAD --no-autotitle --print-id)
  control-agent-server sink read --name qa-f32-ahead --path "/trajectories/${AC//-/}/" --contains '"method": "GET"' --expect-min 1 --wait 20
  for _ in $(seq 30); do ls "$AS/${AC//-/}/"*.sqlite3.held >/dev/null 2>&1 && break; sleep 1; done
  H1=$(ls "$AS/${AC//-/}/"*.sqlite3.held | wc -l)
  test "$H1" -ge 1
  control-agent-server logs --run "$A" --grep 'Cloud holds rows 1..1000' --expect-min 1
  control-agent-server conversation send "$AC" --run "$A" --text QA_F32_AHEAD_AGAIN --no-run
  for _ in $(seq 30); do test "$(ls "$AS/${AC//-/}/"*.sqlite3.held | wc -l)" -gt "$H1" && break; sleep 1; done
  test "$(ls "$AS/${AC//-/}/"*.sqlite3.held | wc -l)" -gt "$H1"
  control-agent-server logs --run "$A" --grep 'removed or replaced; capture goes on' --expect-min 1
  control-agent-server sink read --name qa-f32-ahead --path "/trajectories/${AC//-/}/" --contains '"method": "POST"' --expect-max 0 --save F32.trajectory-cloud-ahead/no-rows-sent
  control-agent-server stop --run "$A"
  ```
  The first `GET` answered 1000 while the journal held a handful of rows:
  the server logged the mismatch and set the journal aside as `*.held`
  although the conversation was still loaded. The next message did not go
  into the held file: the writer went on in a new capture (logged), which
  this receiver also claims to hold, so it is set aside in turn. No row was
  ever posted. The first `GET` can land between the conversation's creation
  and its prompt (`conversation start --prompt` posts the prompt in a second
  request); the prompt then opens a second capture that is held as well, so
  the recipe counts held files before the new message and expects more after
  it, not an exact count.
- **Flush timer from the first event (`F32.flush-delay`).** Restart with a
  6 s timer and a large buffer. The second event arrives 3 s after the first;
  a timer reset by it would post at about 9 s, a timer from the first event
  at about 6 s.
  ```sh
  control-agent-server restart --config-json "{\"webhooks\": [{\"base_url\": \"$WH/qa-f32-d\", \"event_buffer_size\": 100, \"flush_delay\": 6}]}"
  T0=$SECONDS
  TID=$(control-agent-server conversation start --placeholder-agent --no-autotitle --print-id)
  sleep 3
  control-agent-server conversation send "$TID" --text QA_F32_TIMER --no-run
  control-agent-server sink read --path "/qa-f32-d/events/${TID//-/}" --expect-max 0
  control-agent-server sink read --path "/qa-f32-d/events/${TID//-/}" --expect-min 1 --wait 15
  ELAPSED=$((SECONDS - T0))
  test "$ELAPSED" -ge 5
  test "$ELAPSED" -le 8
  control-agent-server sink read --path "/qa-f32-d/events/${TID//-/}" --expect-min 1 --expect-max 1 --contains QA_F32_TIMER --save F32.flush-delay/one-batch
  control-agent-server sink read --path "/qa-f32-d/events/${TID//-/}" --contains '"key": "full_state"' --expect-min 1 --expect-max 1
  ```
  Nothing was posted after 3 s; one batch with the snapshot and the message
  arrived 5 to 8 s after creation, as the field's description says.
- **Webhook field descriptions (`F32.webhook-spec-docs`).** An
  orchestrator learns `WebhookSpec` from the OpenAPI document, where it is
  the item type of `POST /api/init`'s `webhooks`. Its descriptions
  match what `F32.events-post` and `F32.flush-delay` proved: events go to
  `{base_url}/events/<conversation id hex>`, and the timer starts at the
  first queued event and is not reset.
  ```sh
  control-agent-server api GET /openapi.json --auth none --quiet --check 'components.schemas.InitRequest.properties.webhooks.anyOf.0.items.$ref' eq '#/components/schemas/WebhookSpec' --check components.schemas.WebhookSpec.properties.base_url.description exists --check components.schemas.WebhookSpec.properties.flush_delay.description exists
  control-agent-server api GET /openapi.json --auth none --quiet --check components.schemas.WebhookSpec.properties.flush_delay.description not-contains 'Timer is reset on each new event'
  control-agent-server api GET /openapi.json --auth none --quiet --check components.schemas.WebhookSpec.properties.base_url.description not-contains 'Events will be sent to {base_url}/events and'
  ```
  The descriptions state the per-conversation path
  (`{base_url}/events/{conversation_id.hex}`) and a timer that starts at the
  first queued event and is not reset by later ones. A failing check prints
  the published text. See Gotchas.
- **Batch and queue limits (`F32.backpressure`).** Three webhooks on one
  restart, all with a large buffer and a 600 s timer: one with
  `max_batch_bytes` 1 (every event is bigger), one with `max_queue_size` 2,
  and one with `max_queue_bytes` 1500 (between the two small events
  together, about 800 bytes, and the snapshot alone, about 3 KB). The
  delete flushes whatever is still queued.
  ```sh
  control-agent-server restart --config-json "{\"webhooks\": [{\"base_url\": \"$WH/qa-f32-bytes\", \"event_buffer_size\": 100, \"flush_delay\": 600, \"max_batch_bytes\": 1}, {\"base_url\": \"$WH/qa-f32-queue\", \"event_buffer_size\": 100, \"flush_delay\": 600, \"max_queue_size\": 2}, {\"base_url\": \"$WH/qa-f32-qbytes\", \"event_buffer_size\": 100, \"flush_delay\": 600, \"max_queue_bytes\": 1500}]}"
  PID=$(control-agent-server conversation start --placeholder-agent --no-run --prompt QA_F32_LIMITS --no-autotitle --print-id)
  control-agent-server conversation events "$PID" --expect-count 3
  control-agent-server api DELETE "/api/conversations/$PID" --expect 200
  control-agent-server sink read --path "/qa-f32-bytes/events/${PID//-/}" --expect-min 4 --expect-max 4 --wait 10 --save F32.backpressure/one-event-per-request
  control-agent-server sink read --path "/qa-f32-bytes/events/${PID//-/}" --contains '"key": "full_state"' --expect-min 1 --expect-max 1
  control-agent-server sink read --path "/qa-f32-bytes/events/${PID//-/}" --contains SystemPromptEvent --expect-min 1 --expect-max 1
  control-agent-server sink read --path "/qa-f32-bytes/events/${PID//-/}" --contains QA_F32_LIMITS --expect-min 1 --expect-max 1
  control-agent-server sink read --path "/qa-f32-queue/events/${PID//-/}" --contains QA_F32_LIMITS --expect-min 1 --expect-max 1 --wait 10 --save F32.backpressure/trimmed-queue
  control-agent-server sink read --path "/qa-f32-queue/events/${PID//-/}" --contains '"key": "full_state"' --expect-max 0
  control-agent-server sink read --path "/qa-f32-qbytes/events/${PID//-/}" --contains QA_F32_LIMITS --expect-min 1 --expect-max 1 --wait 10 --save F32.backpressure/byte-trimmed-queue
  control-agent-server sink read --path "/qa-f32-qbytes/events/${PID//-/}" --expect-max 1
  control-agent-server sink read --path "/qa-f32-qbytes/events/${PID//-/}" --contains '"key": "full_state"' --expect-max 0
  control-agent-server sink read --path "/qa-f32-qbytes/events/${PID//-/}" --contains SystemPromptEvent --expect-max 0
  control-agent-server logs --grep 'Webhook queue exceeded' --expect-min 2
  ```
  The three stored events plus the transient snapshot reached the first
  webhook as four requests, one event each (the snapshot alone, the system
  prompt alone, the message alone). The second webhook got one batch: the
  newest events, with the message but without the snapshot, which was the
  oldest and was dropped. The third webhook also got one batch with the
  message, but neither the snapshot nor the system prompt (about 18 KB):
  each was over the byte bound on its own and was dropped as soon as it was
  queued. Each limited webhook logged one `Webhook queue exceeded its
  configured count or byte limit` warning (the first drop; later ones are
  logged every 100). The first webhook, on the same conversation, is the
  positive control that the snapshot and the system prompt were published.
- **Retries against a failing receiver (`F32.retry`).** A sink that answers
  500, `num_retries` 2 and no retry delay; the 600 s timer keeps the event
  batch queued until the delete closes the conversation.
  ```sh
  FAIL=$(control-agent-server fixture http-sink --name qa-f32-fail --status 500 --print-path)
  control-agent-server restart --config-json "{\"webhooks\": [{\"base_url\": \"$FAIL\", \"event_buffer_size\": 100, \"flush_delay\": 600, \"num_retries\": 2, \"retry_delay\": 0}]}"
  RID=$(control-agent-server conversation start --placeholder-agent --no-run --prompt QA_F32_RETRY --no-autotitle --print-id)
  control-agent-server sink read --name qa-f32-fail --path /events/ --expect-max 0
  control-agent-server api DELETE "/api/conversations/$RID" --expect 200
  control-agent-server sink read --name qa-f32-fail --path "/events/${RID//-/}" --contains QA_F32_RETRY --expect-min 3 --expect-max 3 --save F32.retry/event-attempts
  control-agent-server sink read --name qa-f32-fail --path /conversations --contains "\"id\": \"$RID\"" --expect-min 6 --expect-max 6 --wait 15 --save F32.retry/conversation-attempts
  ```
  The closing flush made exactly 3 attempts (1 + `num_retries`) with the
  same batch, and each conversation post (created, deleting) made 3, for 6.
  The `DELETE` still answered 200.
- **Failed batches are requeued (`F32.requeue`).** Same failing sink, a 1 s
  timer and `num_retries` 1 (2 attempts per flush): a dropped batch would be
  attempted twice, a requeued one again on every flush.

  Requires: `F32.retry`
  ```sh
  control-agent-server restart --config-json "{\"webhooks\": [{\"base_url\": \"$FAIL\", \"event_buffer_size\": 100, \"flush_delay\": 1, \"num_retries\": 1, \"retry_delay\": 0}]}"
  QID=$(control-agent-server conversation start --placeholder-agent --no-run --prompt QA_F32_REQUEUE --no-autotitle --print-id)
  control-agent-server sink read --name qa-f32-fail --path "/events/${QID//-/}" --contains QA_F32_REQUEUE --expect-min 6 --wait 30 --save F32.requeue/attempts
  control-agent-server sink read --name qa-f32-fail --path "/events/${QID//-/}" --contains '"key": "full_state"' --expect-min 6
  control-agent-server api DELETE "/api/conversations/$QID" --expect 200
  ```
  At least three flush cycles re-sent the same queue, oldest event (the
  snapshot) included. The delete ends the loop after one last cycle and
  still answers 200.
- **A slow receiver does not block the next run (`F32.slow-receiver`).**
  An `llm-stub` fixture stands in for a webhook receiver that takes 15 s to
  answer (its `hang` step; `http-sink` cannot delay). It expects
  chat-completion bodies, so after the hang it drops event-batch connections
  and the server logs a failed attempt; the 15 s, not the failure, is what
  would hold the run. With `event_buffer_size` 1 every event of the run
  fills the buffer and starts a POST to the receiver. The same stand-in answers
  at once first (`reply:ok`): that run is the positive control, so the 409
  would be the receiver's latency and nothing else. The `trap` makes the stand-in
  fast again so later restarts are not slowed.
  ```sh
  SLOW=$(control-agent-server fixture llm-stub --name qa-f32-slow --step reply:ok --print-path)
  trap 'control-agent-server fixture llm-stub --name qa-f32-slow --step reply:ok >/dev/null' EXIT
  control-agent-server restart --config-json "{\"webhooks\": [{\"base_url\": \"$SLOW\", \"event_buffer_size\": 1, \"flush_delay\": 600, \"num_retries\": 0}]}"
  FASTID=$(control-agent-server conversation start --tools none --no-autotitle --prompt 'Reply with exactly: ok' --wait --print-id)
  control-agent-server api POST "/api/conversations/$FASTID/run" --expect 200 --save F32.slow-receiver/control-fast-receiver
  control-agent-server fixture llm-stub --name qa-f32-slow --step hang:15
  WCID=$(control-agent-server conversation start --tools none --no-autotitle --prompt 'Reply with exactly: ok' --wait --print-id)
  control-agent-server api GET "/api/conversations/$WCID" --check execution_status eq finished
  control-agent-server sink read --name qa-f32-slow --path "/events/${WCID//-/}" --expect-min 1
  control-agent-server api POST "/api/conversations/$WCID/run" --expect 200 --save F32.slow-receiver/run-after-finished
  ```
  With the fast stand-in, `POST .../run` right after `finished` answers 200
  (the conversation is finished, so that run ends without a model call).
  It answers 200 with the slow stand-in too, while that receiver has not
  answered yet: the full-buffer POST runs in a background task, so the run
  does not wait for it before it clears itself. See Gotchas.
- **Webhooks from the environment (`F32.env-config`).** Put the failing sink
  with a 1 s timer in the config file and override only `base_url` and
  `headers` of `webhooks[0]` through the environment.

  Requires: `F32.retry`
  ```sh
  control-agent-server restart --config-json "{\"webhooks\": [{\"base_url\": \"$FAIL\", \"flush_delay\": 1}]}" --env "OH_WEBHOOKS_0_BASE_URL=$WH/qa-f32-env" --env 'OH_WEBHOOKS_0_HEADERS={"X-QA-F32-Env": "qa-f32-env"}'
  EID=$(control-agent-server conversation start --placeholder-agent --no-run --prompt QA_F32_ENV --no-autotitle --print-id)
  control-agent-server sink read --path "/qa-f32-env/events/${EID//-/}" --contains QA_F32_ENV --expect-min 1 --wait 15 --save F32.env-config/events
  control-agent-server sink read --path "/qa-f32-env/events/${EID//-/}" --contains '"X-QA-F32-Env": "qa-f32-env"' --expect-min 1
  control-agent-server sink read --path /qa-f32-env/conversations --contains "\"id\": \"$EID\"" --expect-min 1
  control-agent-server sink read --name qa-f32-fail --path "/events/${EID//-/}" --expect-max 0
  control-agent-server sink read --name qa-f32-fail --path /conversations --contains "\"id\": \"$EID\"" --expect-max 0
  control-agent-server api DELETE "/api/conversations/$EID" --expect 200
  ```
  Events and the conversation post went to the environment's URL with its
  header, after the file's 1 s timer (the file's other fields still apply),
  and nothing for this conversation reached the failing sink named in the
  file.
- **Telemetry is off by default (`F32.telemetry-off-by-default`).**
  `restart --reset-config` drops the launch webhook and every earlier
  override. First an endpoint and consent without an exporter, then the
  `http` exporter with consent cleared (an empty value is no consent).
  ```sh
  TS=$(control-agent-server fixture http-sink --name qa-f32-telemetry --print-path)
  control-agent-server restart --reset-config --env "OH_TELEMETRY_HTTP_ENDPOINT=$TS/v1/events" --env OH_TELEMETRY_FLUSH_DELAY=1 --env OH_TELEMETRY_CONSENT=granted
  control-agent-server conversation start --placeholder-agent --no-run --prompt QA_F32_OFF --body-json '{"user_id": "qa-f32-off"}' --no-autotitle
  control-agent-server restart --env OH_TELEMETRY_EXPORTER=http --env OH_TELEMETRY_CONSENT=
  control-agent-server logs --grep 'enabled=False \(default\)' --expect-min 1
  control-agent-server conversation start --placeholder-agent --no-run --prompt QA_F32_OFF --body-json '{"user_id": "qa-f32-off"}' --no-autotitle
  control-agent-server restart
  control-agent-server sink read --name qa-f32-telemetry --expect-max 0 --save F32.telemetry-off-by-default/nothing
  ```
  Two server lifetimes and two conversations later the endpoint has received
  nothing; the log says the exporter was built but `enabled=False (default)`.
  The next bullet is the positive control on the same endpoint.
- **Server lifecycle events (`F32.telemetry-lifecycle`).** Seed consent from
  the environment and add a token.

  Requires: `F32.telemetry-off-by-default`
  ```sh
  control-agent-server restart --env OH_TELEMETRY_CONSENT=granted --env OH_TELEMETRY_HTTP_TOKEN=qa-f32-token
  control-agent-server logs --grep 'enabled=True \(env_seed\)' --expect-min 1
  control-agent-server sink read --name qa-f32-telemetry --contains '{"schema_version": 1, "events": [{"event": "agent_server.server_started", "distinct_id": "anon:' --expect-min 1 --expect-max 1 --wait 15 --save F32.telemetry-lifecycle/started
  control-agent-server sink read --name qa-f32-telemetry --contains '"Authorization": "Bearer qa-f32-token"' --expect-min 1
  control-agent-server restart
  control-agent-server sink read --name qa-f32-telemetry --contains agent_server.server_stopped --expect-min 1 --expect-max 1 --save F32.telemetry-lifecycle/stopped
  control-agent-server sink read --name qa-f32-telemetry --contains agent_server.server_started --expect-min 2 --expect-max 2 --wait 15
  ```
  `server_started` arrived with `schema_version` 1, an anonymous
  `distinct_id` and the Bearer token; the graceful stop delivered
  `server_stopped` before the restart returned, and the new process sent its
  own `server_started`.
- **Conversation telemetry is sanitized (`F32.telemetry-conversation`).** A
  real run with a `user_id`, an automation tag and a marker in the prompt.

  Requires: `F32.telemetry-lifecycle`
  ```sh
  UCID=$(control-agent-server conversation start --tools none --no-autotitle --prompt 'Reply with exactly: ok QA_F32_PRIVATE' --body-json '{"user_id": "qa-f32-user"}' --tag automationid=qa-f32 --wait --print-id)
  control-agent-server sink read --name qa-f32-telemetry --contains '"event": "agent_server.conversation_finished", "distinct_id": "qa-f32-user"' --expect-min 1 --expect-max 1 --wait 15 --save F32.telemetry-conversation/finished
  control-agent-server sink read --name qa-f32-telemetry --contains '"event": "agent_server.conversation_created", "distinct_id": "qa-f32-user"' --expect-min 1 --expect-max 1 --save F32.telemetry-conversation/created
  REF=$(python3 -c 'import json, sys; print(next(e["properties"]["conversation_ref"] for line in sys.stdin for e in json.loads(line)["body"]["events"] if e["distinct_id"] == "qa-f32-user"))' < "$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f32-telemetry.jsonl")
  test "${#REF}" -eq 32
  control-agent-server sink read --name qa-f32-telemetry --contains "\"conversation_ref\": \"$REF\", \"llm_model_family\": \"deepseek\", \"agent_kind\"" --expect-min 1 --expect-max 1
  control-agent-server sink read --name qa-f32-telemetry --contains "\"conversation_ref\": \"$REF\", \"terminal_status\": \"finished\"" --expect-min 1 --expect-max 1
  control-agent-server sink read --name qa-f32-telemetry --contains '"llm_model_family": "deepseek"}' --expect-min 1
  control-agent-server sink read --name qa-f32-telemetry --contains '"is_automation": true' --expect-min 1
  control-agent-server sink read --name qa-f32-telemetry --contains QA_F32_PRIVATE --expect-max 0
  control-agent-server sink read --name qa-f32-telemetry --contains "$UCID" --expect-max 0
  control-agent-server sink read --name qa-f32-telemetry --contains "${UCID//-/}" --expect-max 0
  ```
  Both events use `qa-f32-user` as `distinct_id` and carry the same 32-hex
  `conversation_ref` instead of the conversation id: `conversation_created`
  with the model family (and the automation flag), `conversation_finished`
  with `terminal_status` `finished` and the family as its last property.
  Neither the prompt nor the id (dashed or not) appears anywhere in what the
  endpoint received. The checks match each event's own property order, so
  they hold whether the two events arrive in one batch or two.
- **Unhandled errors (`F32.telemetry-request-failed`).** A conversation
  with the default summarizing condenser on an unreachable model makes
  `POST .../condense` raise an unhandled `NoCondensationAvailableException`
  (500, `Unable to compute forgotten events`; the same case as
  `F10.condense-llm-failure`, used here only as a reliable unhandled
  exception). The header plays the browser's analytics
  identity.
  ```sh
  RFC=$(control-agent-server conversation start --body-json '{"agent_settings": {"agent_kind": "openhands", "llm": {"model": "openai/qa-placeholder", "api_key": "qa-placeholder", "base_url": "http://127.0.0.1:9/v1", "num_retries": 0}, "tools": []}}' --no-autotitle --no-run --prompt QA_F32_RF --print-id)
  ERR=$(control-agent-server api POST "/api/conversations/$RFC/condense" --header 'X-OpenHands-Telemetry-Distinct-Id: qa-f32-browser' --expect 500 --timeout 120 --field error_id)
  test -n "$ERR"
  control-agent-server sink read --name qa-f32-telemetry --contains "\"error_id\": \"$ERR\"" --expect-min 1 --expect-max 1 --wait 15 --save F32.telemetry-request-failed/event
  control-agent-server sink read --name qa-f32-telemetry --contains '"event": "agent_server.request_failed", "distinct_id": "qa-f32-browser"' --expect-min 1 --expect-max 1
  control-agent-server sink read --name qa-f32-telemetry --contains '"route_template": "/api/conversations/{conversation_id}/condense", "method": "POST", "status_code": 500, "error_class": "openhands.sdk.context.condenser.base.NoCondensationAvailableException"' --expect-min 1
  control-agent-server sink read --name qa-f32-telemetry --contains "$RFC" --expect-max 0
  control-agent-server logs --grep 'NoCondensationAvailableException' --expect-min 1
  control-agent-server sink read --name qa-f32-telemetry --contains 'forgotten events' --expect-max 0
  ```
  One `request_failed` event carries the same `error_id` as the 500 body,
  the header's identity, the route template, method, status and
  `NoCondensationAvailableException`; neither the conversation id nor the exception text (which
  the server log shows) reached the endpoint. If the condense route stops answering 500, find another
  unhandled exception: a deliberate 5xx domain error is not reported.
- **Token and cost buckets from real usage (`F32.telemetry-usage-buckets`).**
  The run above used tokens; its outcome event should say so.

  Requires: `F32.telemetry-conversation`
  ```sh
  control-agent-server api GET "/api/conversations/$UCID" --check stats.usage_to_metrics.default.accumulated_token_usage.prompt_tokens gt 0
  control-agent-server sink read --name qa-f32-telemetry --contains '"total_tokens_bucket": "' --expect-min 1
  control-agent-server sink read --name qa-f32-telemetry --contains '"total_tokens_bucket": "unknown"' --expect-max 0 --save F32.telemetry-usage-buckets/outcome
  ```
  The outcome carries a token bucket such as `1000-10000` and a
  `cost_bucket` other than `unknown`, from the conversation's stats.
- **Failed runs (`F32.telemetry-conversation-failed`).** The same
  unreachable model, this time with a run, so the conversation ends in
  `error` without a model call. The stored `ConversationErrorEvent` is the
  second view: its `code` must arrive and its `detail` must not.
  ```sh
  FAILID=$(control-agent-server conversation start --body-json '{"user_id": "qa-f32-failed", "agent_settings": {"agent_kind": "openhands", "llm": {"model": "openai/qa-placeholder", "api_key": "qa-placeholder", "base_url": "http://127.0.0.1:9/v1", "num_retries": 0}, "tools": [], "condenser": {"enabled": false}}}' --no-autotitle --prompt QA_F32_FAILED_RUN --wait --until error --timeout 120 --print-id)
  CODE=$(control-agent-server api GET "/api/conversations/$FAILID/events/search" --query kind=openhands.sdk.event.conversation_error.ConversationErrorEvent --field items.0.code)
  DETAIL=$(control-agent-server api GET "/api/conversations/$FAILID/events/search" --query kind=openhands.sdk.event.conversation_error.ConversationErrorEvent --field items.0.detail)
  test -n "$CODE"
  test -n "$DETAIL"
  control-agent-server sink read --name qa-f32-telemetry --contains '"event": "agent_server.conversation_failed", "distinct_id": "qa-f32-failed"' --expect-min 1 --expect-max 1 --wait 15 --save F32.telemetry-conversation-failed/failed
  control-agent-server sink read --name qa-f32-telemetry --contains '"terminal_status": "error"' --expect-min 1 --expect-max 1
  control-agent-server sink read --name qa-f32-telemetry --contains '"event": "agent_server.conversation_error", "distinct_id": "qa-f32-failed"' --expect-min 1 --expect-max 1 --wait 15 --save F32.telemetry-conversation-failed/error
  control-agent-server sink read --name qa-f32-telemetry --contains "\"error_class\": \"$CODE\"" --expect-min 1
  control-agent-server sink read --name qa-f32-telemetry --contains "$DETAIL" --expect-max 0
  control-agent-server sink read --name qa-f32-telemetry --contains QA_F32_FAILED_RUN --expect-max 0
  control-agent-server sink read --name qa-f32-telemetry --contains "${FAILID//-/}" --expect-max 0
  ```
  `conversation_failed` reports `terminal_status` `error`, and a
  `conversation_error` carries the stored event's `code` (a class name such
  as `LLMServiceUnavailableError`) as `error_class`; the stored `detail`
  (the provider's error text), the prompt and the conversation id never
  reach the endpoint.
- **Consent from settings (`F32.telemetry-consent-settings`).** Clear the
  environment's consent, then switch it with `PATCH /api/settings` as Agent
  Canvas does. The re-grant conversation is the positive control for the
  denied one: the sink's queue is first in, first out.
  ```sh
  control-agent-server restart --env OH_TELEMETRY_CONSENT=
  control-agent-server api PATCH /api/settings --json '{"misc_settings_diff": {"telemetry": {"consent": "granted"}}}' --expect 200 --check misc_settings.telemetry.consent eq granted --save F32.telemetry-consent-settings/grant
  control-agent-server api GET /api/settings --check misc_settings.telemetry.consent eq granted
  control-agent-server conversation start --placeholder-agent --no-run --prompt QA_F32_GRANT --body-json '{"user_id": "qa-f32-granted"}' --no-autotitle
  control-agent-server sink read --name qa-f32-telemetry --contains '"distinct_id": "qa-f32-granted"' --expect-min 1 --wait 15
  control-agent-server api PATCH /api/settings --json '{"misc_settings_diff": {"telemetry": {"consent": "denied"}}}' --expect 200 --check misc_settings.telemetry.consent eq denied
  control-agent-server logs --grep 'Telemetry disabled \(settings\)' --expect-min 1
  control-agent-server conversation start --placeholder-agent --no-run --prompt QA_F32_DENY --body-json '{"user_id": "qa-f32-denied"}' --no-autotitle
  control-agent-server api PATCH /api/settings --json '{"misc_settings_diff": {"telemetry": {"consent": "granted"}}}' --expect 200
  control-agent-server conversation start --placeholder-agent --no-run --prompt QA_F32_REGRANT --body-json '{"user_id": "qa-f32-regranted"}' --no-autotitle
  control-agent-server sink read --name qa-f32-telemetry --contains '"distinct_id": "qa-f32-regranted"' --expect-min 1 --wait 15
  control-agent-server sink read --name qa-f32-telemetry --contains '"distinct_id": "qa-f32-denied"' --expect-max 0 --save F32.telemetry-consent-settings/denied
  control-agent-server restart
  control-agent-server logs --grep 'enabled=True \(settings\)' --expect-min 1
  control-agent-server sink read --name qa-f32-telemetry --contains agent_server.server_started --expect-min 3 --expect-max 3 --wait 15
  ```
  Granting took effect for the next conversation without a restart, denying
  stopped delivery at once (the denied conversation never arrived although
  a later one did), and after a restart the persisted `granted` alone
  enabled telemetry (`enabled=True (settings)`) and a third `server_started`.
  Consent granted at runtime does not emit `server_started` for the running
  process.
- **Environment override beats settings (`F32.telemetry-env-override`).**
  Settings still say `granted`.
  ```sh
  control-agent-server restart --env OH_TELEMETRY_CONSENT=denied --env OH_TELEMETRY_CONSENT_MODE=override
  control-agent-server logs --grep 'enabled=False \(env_override\)' --expect-min 1
  control-agent-server api GET /api/settings --check misc_settings.telemetry.consent eq granted
  control-agent-server conversation start --placeholder-agent --no-run --prompt QA_F32_OVERRIDE --body-json '{"user_id": "qa-f32-override"}' --no-autotitle
  control-agent-server restart --env OH_TELEMETRY_CONSENT_MODE=seed
  control-agent-server conversation start --placeholder-agent --no-run --prompt QA_F32_SEED --body-json '{"user_id": "qa-f32-seed"}' --no-autotitle
  control-agent-server sink read --name qa-f32-telemetry --contains '"distinct_id": "qa-f32-seed"' --expect-min 1 --wait 15
  control-agent-server sink read --name qa-f32-telemetry --contains '"distinct_id": "qa-f32-override"' --expect-max 0 --save F32.telemetry-env-override/nothing
  ```
  With `override`, `denied` won over the stored `granted` for a whole server
  lifetime (its shutdown flush included); as a mere `seed` the same value
  lost to the setting and the next conversation was delivered.
- **Kill switch (`F32.telemetry-kill-switch`).** `DO_NOT_TRACK` against an
  environment override that grants.
  ```sh
  control-agent-server restart --env DO_NOT_TRACK=1 --env OH_TELEMETRY_CONSENT=granted --env OH_TELEMETRY_CONSENT_MODE=override
  control-agent-server logs --grep 'enabled=False \(kill_switch\)' --expect-min 1
  control-agent-server conversation start --placeholder-agent --no-run --prompt QA_F32_DNT --body-json '{"user_id": "qa-f32-dnt"}' --no-autotitle
  control-agent-server restart --env DO_NOT_TRACK=
  control-agent-server logs --grep 'enabled=True \(env_override\)' --expect-min 1
  control-agent-server conversation start --placeholder-agent --no-run --prompt QA_F32_AFTER_DNT --body-json '{"user_id": "qa-f32-after-dnt"}' --no-autotitle
  control-agent-server sink read --name qa-f32-telemetry --contains '"distinct_id": "qa-f32-after-dnt"' --expect-min 1 --wait 15
  control-agent-server sink read --name qa-f32-telemetry --contains '"distinct_id": "qa-f32-dnt"' --expect-max 0 --save F32.telemetry-kill-switch/nothing
  control-agent-server api PATCH /api/settings --json '{"misc_settings_diff": {"telemetry": {"consent": null}}}' --expect 200 --check misc_settings.telemetry.consent missing
  ```
  `DO_NOT_TRACK=1` won over `granted` + `override` (`kill_switch`); with it
  emptied the same override delivered the next conversation. The last call
  removes the stored consent again.
- **Pseudonym key and deployment kind (`F32.telemetry-salt-and-kind`).**
  The failed conversation of `F32.telemetry-conversation-failed` (the
  unreachable model: a run errors at once, without a model call) is run
  again in three server lifetimes; each run emits a `conversation_error`
  with its `conversation_ref`. The refs are recomputed here from the
  conversation id the way the server documents pseudonyms (`blake2s` of the
  id's 16 bytes, 16-byte digest, keyed by the salt, or by a 32-byte
  `blake2s` of a key longer than 32 bytes). The run's secret key is read
  from its private file inside the one-liner and never printed.

  Requires: `F32.telemetry-conversation-failed`
  ```sh
  FREF=$(python3 -c 'import hashlib, os, sys, uuid; k = open(os.environ["AGENT_SERVER_VERIFY_RUN"] + "/private/secret_key").read().strip().encode(); k = k if len(k) <= 32 else hashlib.blake2s(k, digest_size=32).digest(); print(hashlib.blake2s(uuid.UUID(sys.argv[1]).bytes, key=k, digest_size=16).hexdigest())' "$FAILID")
  SREF=$(python3 -c 'import hashlib, sys, uuid; print(hashlib.blake2s(uuid.UUID(sys.argv[1]).bytes, key=b"qa-f32-salt", digest_size=16).hexdigest())' "$FAILID")
  test "${#FREF}" -eq 32
  test "$FREF" != "$SREF"
  control-agent-server sink read --name qa-f32-telemetry --contains "\"conversation_ref\": \"$FREF\", \"terminal_status\": \"error\"" --expect-min 1 --expect-max 1
  control-agent-server api POST "/api/conversations/$FAILID/run" --expect 200 --quiet
  control-agent-server sink read --name qa-f32-telemetry --contains "\"deployment_kind\": \"local\", \"source\": \"openhands-agent-server\", \"conversation_ref\": \"$FREF\", \"error_class\"" --expect-min 2 --expect-max 2 --wait 30 --save F32.telemetry-salt-and-kind/secret-key-ref
  control-agent-server restart --env OH_TELEMETRY_SALT=qa-f32-salt --env OH_TELEMETRY_DEPLOYMENT_KIND=remote
  NL=$(control-agent-server sink read --name qa-f32-telemetry --contains '"deployment_kind": "local"' | python3 -c 'import json, sys; print(json.load(sys.stdin)["requests"])')
  test "$NL" -ge 1
  control-agent-server sink read --name qa-f32-telemetry --contains '"deployment_kind": "remote", "source": "openhands-agent-server"}}' --expect-min 1 --expect-max 1 --wait 15 --save F32.telemetry-salt-and-kind/started-remote
  control-agent-server api POST "/api/conversations/$FAILID/run" --expect 200 --quiet
  control-agent-server sink read --name qa-f32-telemetry --contains "\"deployment_kind\": \"remote\", \"source\": \"openhands-agent-server\", \"conversation_ref\": \"$SREF\", \"error_class\"" --expect-min 1 --expect-max 1 --wait 30 --save F32.telemetry-salt-and-kind/salted-ref
  control-agent-server restart
  control-agent-server api POST "/api/conversations/$FAILID/run" --expect 200 --quiet
  control-agent-server sink read --name qa-f32-telemetry --contains "\"deployment_kind\": \"remote\", \"source\": \"openhands-agent-server\", \"conversation_ref\": \"$SREF\", \"error_class\"" --expect-min 2 --expect-max 2 --wait 30 --save F32.telemetry-salt-and-kind/salted-ref-after-restart
  control-agent-server sink read --name qa-f32-telemetry --contains '"deployment_kind": "remote", "source": "openhands-agent-server"}}' --expect-min 3 --expect-max 3 --wait 15
  control-agent-server sink read --name qa-f32-telemetry --contains '"deployment_kind": "local"' --expect-max "$NL"
  control-agent-server sink read --name qa-f32-telemetry --contains "\"conversation_ref\": \"$FREF\", \"error_class\"" --expect-max 2
  ```
  Without a salt, the ref of the earlier failed run is the one keyed by the
  run's `OH_SECRET_KEY`, and a run several restarts later reports the same
  ref, tagged `deployment_kind` `local`. With `OH_TELEMETRY_SALT` the same
  conversation gets the ref keyed by the salt, before and after a further
  restart; the secret-key ref never appears again. From the salted restart
  on, every event is `remote` (both `server_started` events and the
  `server_stopped` between them, and the conversation errors) and no new
  `local` one arrived. The variables stay set for the rest of the run.
- **Salt description (`F32.telemetry-salt-docs`).** The
  `TelemetrySpec` schema (the type of `POST /api/init`'s `telemetry`)
  describes the fallback the previous bullet proved: without a salt
  the server keys pseudonyms with its secret key.
  ```sh
  control-agent-server api GET /openapi.json --auth none --quiet --check 'components.schemas.InitRequest.properties.telemetry.anyOf.0.$ref' eq '#/components/schemas/TelemetrySpec' --check components.schemas.TelemetrySpec.properties.salt.description exists
  control-agent-server api GET /openapi.json --auth none --quiet --check components.schemas.TelemetrySpec.properties.salt.description matches '(?i)secret'
  ```
  The description names the secret-key fallback (`OH_SECRET_KEY`, which
  defaults to the first session API key) and says the refs are then
  linkable across restarts; a random per-process key is only the last
  resort, when there is no secret key either. If the code ever changes to
  the random fallback, the secret-key ref check of
  `F32.telemetry-salt-and-kind` fails and both bullets need updating.
- **Gateway attribution headers (`F32.gateway-attribution`).** Two
  `llm-stub` gateways record the headers of each model call. A second server
  is launched with `OH_LLM_GATEWAY_ATTRIBUTION` allowlisting the first stub
  for the tag keys `ticket` and `team`; it runs one conversation on each stub,
  created with the tags `ticket`, `team` and `private`. Then this run's own
  server (no variable) runs one conversation on the allowlisted stub.
  ```sh
  GWS=$(control-agent-server fixture llm-stub --name qa-f32-gateway --step 'tool:finish:{"message":"QA_F32_GATEWAY"}' --print-path)
  NGS=$(control-agent-server fixture llm-stub --name qa-f32-nogateway --step 'tool:finish:{"message":"QA_F32_NOGATEWAY"}' --print-path)
  GW_AGENT="{\"llm\": {\"model\": \"openai/qa-stub\", \"api_key\": \"qa-stub-key\", \"base_url\": \"$GWS/v1\", \"num_retries\": 0}, \"tools\": []}"
  NG_AGENT="{\"llm\": {\"model\": \"openai/qa-stub\", \"api_key\": \"qa-stub-key\", \"base_url\": \"$NGS/v1\", \"num_retries\": 0}, \"tools\": []}"
  GW=$(control-agent-server launch --new --name f32-gateway --env "OH_LLM_GATEWAY_ATTRIBUTION={\"$GWS/v1\": [\"ticket\", \"team\"]}" --print-run)
  trap 'control-agent-server stop --run "$GW" >/dev/null' EXIT
  GCID=$(control-agent-server conversation start --run "$GW" --body-json "{\"agent\": $GW_AGENT}" --tag ticket=QA-F32-7 --tag team=qa --tag private=excluded --no-autotitle --prompt 'Finish now.' --wait --print-id)
  control-agent-server api GET "/api/conversations/$GCID" --run "$GW" --check execution_status eq finished --check tags.ticket eq QA-F32-7
  control-agent-server sink read --name qa-f32-gateway --contains "\"x-openhands-root-session-id\": \"$GCID\"" --expect-min 1 --save F32.gateway-attribution/allowlisted
  control-agent-server sink read --name qa-f32-gateway --contains "\"x-litellm-session-id\": \"$GCID\"" --expect-min 1
  control-agent-server sink read --name qa-f32-gateway --contains '"x-openhands-tag-ticket": "QA-F32-7"' --expect-min 1
  control-agent-server sink read --name qa-f32-gateway --contains '"x-openhands-tag-team": "qa"' --expect-min 1
  control-agent-server sink read --name qa-f32-gateway --contains x-openhands-tag-private --expect-max 0
  NCID=$(control-agent-server conversation start --run "$GW" --body-json "{\"agent\": $NG_AGENT}" --tag ticket=QA-F32-7 --no-autotitle --prompt 'Finish now.' --wait --print-id)
  control-agent-server sink read --name qa-f32-nogateway --contains "\"x-litellm-session-id\": \"$NCID\"" --expect-min 1 --save F32.gateway-attribution/not-listed
  control-agent-server sink read --name qa-f32-nogateway --contains x-openhands-root-session-id --expect-max 0
  control-agent-server sink read --name qa-f32-nogateway --contains x-openhands-tag- --expect-max 0
  control-agent-server stop --run "$GW"
  MCID=$(control-agent-server conversation start --body-json "{\"agent\": $GW_AGENT}" --tag ticket=QA-F32-7 --no-autotitle --prompt 'Finish now.' --wait --print-id)
  control-agent-server sink read --name qa-f32-gateway --contains "\"x-litellm-session-id\": \"$MCID\"" --expect-min 1 --save F32.gateway-attribution/no-variable
  control-agent-server sink read --name qa-f32-gateway --contains x-openhands-root-session-id --expect-min 1 --expect-max 1
  control-agent-server sink read --name qa-f32-gateway --contains x-openhands-tag-ticket --expect-min 1 --expect-max 1
  control-agent-server api DELETE "/api/conversations/$MCID" --expect 200
  ```
  On the allowlisted stub the call carries the conversation id as both
  `x-litellm-session-id` and `x-openhands-root-session-id`, plus
  `x-openhands-tag-ticket: QA-F32-7` and `x-openhands-tag-team: qa`;
  `private` is not allowlisted and is not sent. The same server sends no
  `x-openhands-*` header to the stub it does not list, and this run's server,
  without the variable, sends none to the allowlisted stub (the only
  attribution headers that stub ever saw are the first conversation's), while
  every call keeps its session header. Sub-agents sending the root's id and
  tags is proven in-process by the SDK twin.
- **Deferred pod gets telemetry and webhooks from `/api/init` (`F32.deferred-init`).**
  A second, dormant server boots with telemetry already configured (to
  `/boot` on a sink of this run) and receives a different endpoint
  (`/init`) and a webhook in its init body.
  ```sh
  DTS=$(control-agent-server fixture http-sink --name qa-f32-deferred --print-path)
  DEFERRED=$(control-agent-server launch --new --deferred-init --name f32-deferred --env OH_TELEMETRY_EXPORTER=http --env "OH_TELEMETRY_HTTP_ENDPOINT=$DTS/boot" --env OH_TELEMETRY_CONSENT=granted --env OH_TELEMETRY_FLUSH_DELAY=1 --print-run)
  trap 'control-agent-server stop --run "$DEFERRED" >/dev/null' EXIT
  control-agent-server api GET /api/init --run "$DEFERRED" --auth none --check state eq dormant
  control-agent-server api POST /api/init --run "$DEFERRED" --auth init --json "{\"telemetry\": {\"exporter\": \"http\", \"http_endpoint\": \"$DTS/init\", \"flush_delay\": 1}, \"webhooks\": [{\"base_url\": \"$WH/qa-f32-dinit\", \"flush_delay\": 1}]}" --expect 200 --check state eq ready --save F32.deferred-init/init
  control-agent-server sink read --name qa-f32-deferred --path /init --contains agent_server.server_started --expect-min 1 --expect-max 1 --wait 15 --save F32.deferred-init/started
  control-agent-server sink read --name qa-f32-deferred --path /boot --expect-max 0
  XCID=$(control-agent-server conversation start --run "$DEFERRED" --placeholder-agent --no-run --prompt QA_F32_DEFERRED --body-json '{"user_id": "qa-f32-deferred"}' --no-autotitle --print-id)
  control-agent-server sink read --path "/qa-f32-dinit/events/${XCID//-/}" --contains QA_F32_DEFERRED --expect-min 1 --wait 15 --save F32.deferred-init/webhook
  control-agent-server sink read --path /qa-f32-dinit/conversations --contains "\"id\": \"$XCID\"" --expect-min 1
  control-agent-server sink read --name qa-f32-deferred --path /init --contains '"distinct_id": "qa-f32-deferred"' --expect-min 1 --wait 15
  control-agent-server stop --run "$DEFERRED"
  ```
  The dormant pod sent nothing to its boot endpoint (not even at init, when
  the boot sink was drained and replaced); after `POST /api/init` it sent
  exactly one `server_started` and the conversation's telemetry to the
  delivered endpoint, and its conversation's events and info to the
  delivered webhook. The second server is stopped (the `trap` also stops it
  if a command fails).
- **Deferred pods are labelled as such (`F32.deferred-init-flag`).**
  The events the initialized pod sent above should say it booted deferred.
  Requires: `F32.deferred-init`
  ```sh
  control-agent-server sink read --name qa-f32-deferred --path /init --contains agent_server.server_started --expect-min 1
  control-agent-server sink read --name qa-f32-deferred --path /init --contains '"deferred_init": ' --expect-min 1
  control-agent-server sink read --name qa-f32-deferred --path /init --contains '"deferred_init": true' --expect-min 1 --save F32.deferred-init-flag/events
  ```
  The runtime properties say `deferred_init: true`: `/api/init` builds the
  telemetry sink with that flag set, although the merged config it boots the
  services from clears `deferred_init` (the pod is no longer dormant).

## Gotchas

- **Field descriptions (`F32.webhook-spec-docs`).** Event batches go to
  `{base_url}/events/{conversation_id.hex}` (no dashes) and conversation
  info to `{base_url}/conversations`, and the flush timer starts at the
  first queued event: `_start_flush_timer` only starts a timer when none is
  running (`test_flush_delay_not_reset_on_new_event` asserts that). The
  `WebhookSpec` field descriptions in the OpenAPI document say the same;
  `F32.events-post` and `F32.flush-delay` prove the code. The TypeScript
  client's generated schema follows its pinned release, so it keeps the old
  text until its next agent-server bump.
- The server forwards its own first session key to every webhook as
  `X-Session-API-Key` (event batches and conversation posts alike), so a
  receiver can call the server back. Point webhooks only at trusted
  receivers. `sink read` output and saved evidence redact it; the raw
  recording `<run>/fixtures/<sink>.jsonl` keeps it (`stop --purge-private`
  removes fixtures).
- Bodies are full `model_dump(mode="json")` events, null fields included,
  plus a transient `full_state` snapshot on every attach: at creation, at
  the end of each run, and whenever an idle or restarted conversation is
  loaded again (the events search loads it; `GET /api/conversations/{id}`
  answers from the catalog and does not). Snapshots include the agent's
  config with secrets masked (`**********`). Receivers should de-duplicate
  by event id and must not rely on delivery order: in every batch recorded
  while mapping this family, a `last_user_message_id` update was posted
  before the `MessageEvent` it names, although the event store (and
  `timestamp`) has the message first.
- **Unload and trajectory upload (`F32.unload`, `F32.trajectory-upload`).**
  Unload closes running conversations too, as a shutdown does; each one
  loads again on the next request that needs it (the events search or
  count, a message, `/run`), while `GET /api/conversations/{id}` answers
  from the catalog without loading it. `timeout_seconds` bounds only the
  trajectory uploads: closing every conversation (and its webhook flush)
  always finishes first, so a slow webhook receiver can make unload take
  longer than the timeout. Without `OPENHANDS_TRAJECTORY_CLOUD_URL` and
  `OPENHANDS_TRAJECTORY_SPOOL` there is no uploader and
  `trajectories_pending` is always 0. A fixed-reply `http-sink` cannot
  acknowledge rows (it replies with one fixed body), so the
  `F32.trajectory-upload` recipe proves delivery and the pending count; the
  receiver-acknowledged path (`trajectories_pending: 0`, journal deleted
  after `capture_end` is acknowledged) shows with `http-sink --trajectory`
  in `F32.trajectory-refused-rows` and `F32.trajectory-journal-lost`. The
  uploader backs off on any answer that is not a valid acknowledgement: a
  `GET` answered with anything but 200 `{"acked_through": N}`, and a `POST`
  answered 200 with an `acked_through` other than its last row or 409 with
  the row before its first. A fixed `409` sink therefore receives only
  `GET`s and nothing is uploaded; the fixed `200 {"acked_through": 0}`
  reply gets each journal's rows `POST`ed (then a backoff) and leaves it
  pending.
- **Refused rows, lost and held journals (`F32.trajectory-refused-rows`,
  `F32.trajectory-journal-lost`, `F32.trajectory-cloud-ahead`).**
  `http-sink --trajectory` acknowledges rows the way Cloud does (per
  capture path, a batch is stored only when `first` is the stored head + 1,
  otherwise 409 with the head), so with it unload reaches
  `trajectories_pending: 0` and deletes delivered journals. 403, 413 and
  422 to a `POST` count as refused content; 401, 429, 5xx and a 403 to a
  `GET` stay transient (backoff). If even the one-row gap is refused, the
  uploader backs off (1 h after 413 or 422). Isolating one row takes about
  log2(batch) extra requests, one scan (1 s) apart, and batches double back
  to 1000 rows after each success. A payload first carried by a refused row
  is missing in Cloud for later rows that reference it. A journal set aside
  while its writer holds it keeps its rows in `*.sqlite3-wal.held` (SQLite
  does not checkpoint a moved file). Deleting every file of a journal,
  `*.lock` included, between two loads is not reported; deleting the whole
  conversation folder is (`spool_lost`).
- **Events during an in-flight POST (`F32.buffer-stranded`).** When the
  buffer fills, the batch is posted by a background task while `_post_lock` is held; an
  event published during that POST only starts the flush timer and returns.
  `_post_events` re-checks the buffer after it has drained what was queued
  when it started, and keeps posting while it is full again, so those events
  go out right after the in-flight POST instead of after `flush_delay`. The
  timer still covers a buffer that is not full, and is cancelled when the
  queue drains. A POST that fails arms the timer again for its requeued
  events, since a timer that fired during it found an empty queue and
  exited. It shows on every conversation's first message: the
  `SystemPromptEvent` fills a
  buffer of 2 and the message and its `last_user_message_id` update are
  published during that POST.
- **Slow receiver (`F32.slow-receiver`).** With a full buffer the POST
  runs in a background task (`WebhookSubscriber._post_task`), not inside
  the event's publish. The run's `finally` waits up to 30 s for pending
  publishes (`wait_for_pending(30.0)` in `event_service.py`) before
  clearing its task; were the POST part of the publish, a slow receiver
  (httpx timeout 30 s per attempt, plus `num_retries` × `retry_delay`)
  would keep `POST .../run` answering 409 `Conversation already running`
  while `GET` already reports `finished`, and a message sent with
  `run: true` in that window would only be re-armed. For the same reason
  the attach-time snapshot is no longer cut off by the 0.5 s initial-push
  timeout (`INITIAL_STATE_PUSH_TIMEOUT_SECONDS`) when the receiver is slow.
  `close()` waits for the in-flight POST before posting what is left.
- Conversation posts are fire-and-forget tasks (unordered, never awaited,
  no retained reference), so recipes poll for them. They are sent on
  create (a new id only), pause, interrupt, `PATCH` and `DELETE` (status
  forced to `deleting`); a run's completion is not posted there, only as
  `execution_status` events. The creation post reports the status at the
  time `POST /api/conversations` returns (`idle` even when an
  `initial_message` started a run).
- Limits: `max_batch_bytes` is a flush trigger as well as a cap. A queue
  whose serialized size reaches it is posted at once, like a full buffer,
  so `max_batch_bytes` 1 posts every event on arrival (subject to the
  stranding above). `max_queue_size` and `max_queue_bytes` drop the oldest
  events first, the new event included: an event larger than
  `max_queue_bytes` on its own is dropped as soon as it is queued and never
  delivered. The warning is logged once per webhook and conversation and
  then every 100 drops. Sizes measured while mapping, compact JSON: a
  placeholder conversation's `full_state` about 3 KB, its
  `SystemPromptEvent` about 18 KB, a short `MessageEvent` about 0.5 KB, a
  `last_user_message_id` update about 0.3 KB.
- Retries: `num_retries + 1` attempts, `retry_delay` seconds apart. A failed
  event batch is requeued (past `max_queue_size` or `max_queue_bytes` the
  oldest events are dropped with a warning) and re-sent on every timer
  flush, forever, while the conversation lives; a failed conversation post
  is logged and dropped. Telemetry does the opposite and drops failed
  batches. Delivery is at least once (a batch whose POST failed after the
  receiver read it is sent again), and the flush at delete or shutdown is a
  single cycle: if it fails, the queued events are gone.
- `OH_WEBHOOKS_0_*` variables merge field by field into the file's
  `webhooks[0]`; `restart --env` keeps them for later restarts until
  `--reset-config`, which also drops the launch's `--webhook-sink` entry.
- Telemetry is separate from LLM completion logs and from Laminar/OTel
  tracing. Defaults: exporter `none`, `event_buffer_size` 20, `flush_delay`
  30 s (the recipes set `OH_TELEMETRY_FLUSH_DELAY=1`). Consent precedence:
  `DO_NOT_TRACK` → `OH_TELEMETRY_CONSENT` with mode `override` →
  `misc_settings.telemetry.consent` → the legacy
  `misc_settings.app_preferences.user_consents_to_analytics` →
  `OH_TELEMETRY_CONSENT` as a seed → unset (off). The log line `Telemetry
  initialised: exporter=... enabled=... (<reason>)` is wrapped by the log
  formatter, so grep the `enabled=... (<reason>)` part.
- **Pseudonym key (`F32.telemetry-salt-and-kind`, `F32.telemetry-salt-docs`).**
  `conversation_ref` is `blake2s(conversation_id.bytes, key, digest_size=16)`
  where the key is `telemetry.salt` (`OH_TELEMETRY_SALT`), else
  `OH_SECRET_KEY` (a key over 32 bytes is first reduced with a 32-byte
  `blake2s`), else a random per-process value. A server with a session key
  and no explicit secret key uses the first session key as its secret key,
  so the random fallback only happens with neither. The refs are therefore
  stable across restarts and change with `restart --rotate-secret-key`. The
  `salt` description (also in the OpenAPI schema) says so; set a salt to
  re-key them.
- A conversation reports one terminal outcome per subscriber: after a
  restart, a conversation whose stored status is already terminal is
  seeded as reported, so rerunning it emits `conversation_error` events but
  no second `conversation_failed` or `conversation_finished`.
- `server_started` is emitted once per process, at boot (or after a
  successful `/api/init`), and only if telemetry is enabled then; consent
  granted later does not emit it, and `server_stopped` only follows an
  emitted start. The anonymous `distinct_id` (`anon:<hex>`) is per process;
  a request's `user_id` passes through verbatim.
- **Usage buckets (`F32.telemetry-usage-buckets`).** The subscriber emits
  the outcome on the first terminal status it sees, which in a live run is
  the bare-string `execution_status` update, published before the final
  `full_state` snapshot. Usage therefore comes from the `stats` updates
  `EventService` publishes after each LLM call (and from any `full_state`
  snapshot); the outcome buckets the latest totals.
- **`deferred_init` label (`F32.deferred-init-flag`).** The telemetry
  property means "this pod booted deferred". A dormant pod emits nothing in
  practice (its boot sink exists but `server_started` is withheld and its
  `/api/*` routes answer 503), so the label shows on the events it sends
  after `/api/init`, which rebuilds the sink with `deferred_init=True` even
  though `_build_initialized_config` clears the config's `deferred_init`.
- `request_failed` is emitted only for unhandled exceptions; a route that
  raises `OperationFailed` (500) (for example the workspaces registry on an
  unreadable file) is not reported. `F32.telemetry-request-failed` borrows
  the condense route's unhandled `NoCondensationAvailableException` (the
  summarizer failing against an unreachable model).
- Not driven here: the `posthog` exporter (needs the `[posthog]` extra and a
  project key; without them it degrades to no-op with a log line).
- `launch` adds loopback hosts to `NO_PROXY`; httpx honors `HTTP(S)_PROXY`,
  so a server started another way may never reach a loopback sink.
- `sink read --contains` matches the JSON text of the whole recorded request
  (method, path, headers, body), with `", "` and `": "` separators, so
  two-field matches rely on key order (`"key": "execution_status", "value":
  "finished"`). The exact counts in this family assume a fresh run replayed
  in order; earlier deliveries on the same sink path change them. `--wait`
  only waits for `--expect-min`.
