# Conversation events and the events WebSocket

Every conversation keeps an append-only event log: the system prompt, each
user and agent message, every tool action and observation, and one state
update per changed field (`execution_status`, `stats`, `last_user_message_id`,
...). Consumers append a user message with `POST .../events` (and optionally
start the agent), read history through search (filters, cursor paging, sort),
count, get-one and batch-get (a GET with a JSON body, or its browser-safe
`POST .../events/batch` form), and follow the conversation live over
`/sockets/events/{conversation_id}`: first-frame auth, a transient
`full_state` snapshot, optional replay of history (`resend_mode=all` or
`since`), then every new event as raw JSON; a message frame sent on the socket
is appended and runs the agent.

Source: `openhands-agent-server/openhands/agent_server/event_router.py`, `openhands-agent-server/openhands/agent_server/event_service.py`, `openhands-agent-server/openhands/agent_server/sockets.py`, `openhands-agent-server/openhands/agent_server/pub_sub.py`, `openhands-agent-server/openhands/agent_server/dependencies.py`, `openhands-sdk/openhands/sdk/conversation/request.py`, `openhands-sdk/openhands/sdk/conversation/message_request.py`, `openhands-agent-server/openhands/agent_server/message_sender.py`, `openhands-sdk/openhands/sdk/conversation/event_store.py`, `openhands-sdk/openhands/sdk/event/`

Needs: `llm`

Launch: `--env TZ=Asia/Kolkata`

Routes: `GET /api/conversations/{conversation_id}/events/search`,
`GET /api/conversations/{conversation_id}/events/count`,
`GET /api/conversations/{conversation_id}/events/{event_id}`,
`GET /api/conversations/{conversation_id}/events`,
`POST /api/conversations/{conversation_id}/events/batch`,
`POST /api/conversations/{conversation_id}/events`,
`WS /sockets/events/{conversation_id}`

## Sub-features

- `F06.send-no-run`: `POST .../events` with `run: false` persists a user `MessageEvent` (preceded by the `SystemPromptEvent` on the first message), returns `{"success": true}` and leaves the conversation `idle`.
- `F06.search-page`: search returns `{items, next_page_id}` in log order; `limit` plus the inclusive `page_id` cursor pages through it, `TIMESTAMP_DESC` reverses it, and an unknown `page_id` restarts from the first event.
- `F06.search-validation`: search rejects `limit` 0 or 101, an unknown `sort_order` and an unparsable timestamp with 422.
- `F06.search-filters`: `source`, `body` (case-insensitive, message text only) and fully-qualified `kind` filters narrow search results and combine.
- `F06.search-kind-short`: `kind=MessageEvent`, the short name the API docs and the TypeScript client use, filters by the wire `kind`.
- `F06.search-time-window`: event timestamps are UTC with an explicit `+00:00` offset whatever the server's time zone; `timestamp__gte` is inclusive, `timestamp__lt` exclusive, a filter value with any UTC offset selects by its instant, and a naive filter value (no offset) is read as server local time.
- `F06.count`: count returns a bare integer equal to the number of search results for the same filters.
- `F06.get-one`: `GET .../events/{event_id}` returns the event that search lists under that id, and the same event is on disk.
- `F06.unknown-event`: an unknown event id returns 404 from get-one and `null` in its slot from batch-get.
- `F06.batch-get`: `GET .../events` with a JSON array of ids as the body returns those events in request order; no body is a 422.
- `F06.batch-post`: `POST .../events/batch` with the same JSON array returns byte for byte what the GET batch returns (events in request order, `null` for an unknown id, `[]` for `[]`), appends nothing, and answers 422 for no body or a non-array body, 404 for an unknown conversation and 401 without a key.
- `F06.not-found-auth`: every event route returns 404 for an unknown conversation, 422 for a malformed conversation id and 401 without a valid session key.
- `F06.send-validation`: a missing body, a message with an unknown role, string content or an unknown content type is rejected with 422 and nothing is appended.
- `F06.send-image`: a message with a text part and an `image` part (a `data:` URL) is persisted with its `image_urls` intact and returned the same by search, get-one and the socket replay; an `image` part without `image_urls` is a 422 and appends nothing.
- `F06.send-non-user-role`: a message with a schema-valid non-user role (`assistant`) is rejected as a client error (4xx), not a 500, and leaves no event behind (not even the system prompt of an empty log).
- `F06.send-run`: `POST .../events` with `run: true` drives a real agent turn to `finished`, persisting the kinds of a normal run (user message, `execution_status` running and finished, `ActionEvent`/`ObservationEvent` pairs, `stats`).
- `F06.ws-live`: a socket opened before the run receives each durable event live, durable frame IDs match the persisted log, and a transient closing `full_state` snapshot follows the run.
- `F06.ws-streaming-deltas`: a streamed real-model reply emits transient `StreamingDeltaEvent` frames live; REST history and socket replay omit them.
- `F06.search-timestamp-order`: after a tool-using run, `sort_order=TIMESTAMP` lists events in timestamp order, so a `timestamp__gte` or `resend_mode=since` cut at a listed event keeps every event listed after it.
- `F06.send-resets-finished`: a message appended to a `finished` conversation sets it back to `idle` with a persisted `execution_status` update.
- `F06.ws-snapshot`: the first frame after authentication is a transient `full_state` `ConversationStateUpdateEvent` that never appears in search; without `resend_mode` nothing else is replayed. Fields that are `null` are left out of the snapshot, so `goal` appears only once a `/goal` loop has run on the conversation; it then carries the latest goal status (`active`, `status`, `iteration`, `max_iterations`, `objective`, `verdict`), also after a restart. `GET /api/conversations/{id}` has no `goal` field.
- `F06.ws-handshake`: the socket accepts first-frame, deprecated query and deprecated header keys; a wrong first-frame key, a first frame that is not an auth frame, or no auth frame within 10 s closes with 4001, a wrong deprecated query or header key is refused at the upgrade (HTTP 403), and an unknown conversation closes with 4004.
- `F06.ws-delete-close`: deleting a conversation closes the sockets that follow it.
- `F06.archived-history`: an archived conversation's history stays readable (search, count, get-one and batch-get return the same events), while `POST .../events` answers 404 `Conversation not found`, appends nothing, and the events and session sockets close with 4004; after unarchiving, a message is appended again.
- `F06.ws-replay-all`: `resend_mode=all` (and the deprecated `resend_all=true`) replays the persisted log in search order after the snapshot.
- `F06.ws-replay-since`: `resend_mode=since` with `after_timestamp` replays exactly the events at or after that timestamp; without `after_timestamp` it replays nothing.
- `F06.ws-bad-frame`: an invalid inbound frame returns a `ServerErrorEvent` (`ValidationError`, `AssertionError`, `JSONDecodeError` for text that is not JSON), appends nothing and leaves the socket open; a redundant auth frame is ignored.
- `F06.ws-send`: a user message frame sent on the socket is persisted and runs the agent to `finished`, streaming the run on the same socket.
- `F06.naive-stored-timestamp`: an event file whose `timestamp` has no UTC offset (naive, the form older servers wrote) is read as server local time and served by get-one and search in UTC with `+00:00`; the file on disk is left as it is. Same promise: `S05.naive-stored-timestamp`.
- `F06.restart-persist`: a socket open during a server restart is closed with 1012; event ids, order and count survive the restart, the socket replays the same log, and new messages append after it.
- `F06.send-run-limit`: with every run slot taken, `POST .../events` with `run: true` returns 429 `Message saved...` and the message is persisted; a socket send gets a `ConversationRunLimitExceeded` `ServerErrorEvent`.
- `F06.send-while-running`: `POST .../events` with `run: true` on a conversation that is already running returns 200 (not the 409 of `POST /run`), persists the message, keeps the conversation `running` and starts no second run.

- `F06.send-sender-conversation`: `POST .../events` with `sender_conversation_id` naming another existing conversation saves the user `MessageEvent` with `sender: "conversation:<sender id hex>"` and a first text part `[Sent by [<sender title>](conversation:<hex>), another conversation, not by the user. ...]` before the posted parts, the same in search, get-one and the socket replay; a message without the field has `sender: null` and no such line.
- `F06.send-sender-errors`: a `sender_conversation_id` naming an unknown conversation (422 `Sender conversation not found`), the receiving conversation itself (422 `A conversation cannot message itself`) or a non-UUID (422 at `sender_conversation_id`) is refused and nothing is appended.

- `F06.send-message-id`: `POST .../events` with a sender-chosen `message_id` (a UUID) saves the `MessageEvent` under that id. Sent again with the same `message_id`, also after a restart, it answers 200 and saves nothing, whatever its content; without the field, the same body sent twice is saved twice. A non-UUID is a 422 at `message_id`. Same promise: `S04.send-message-id`.
- `F06.send-message-id-run`: sent again with `run: true`, a message whose first try was saved but refused a run slot (429) starts the run if the conversation is idle and the message is the latest event the agent reads. Once a run has handled it, sending it again starts none, even when a later message was saved with `run: false`. A paused conversation stays paused until `POST .../run`.

- `F06.send-during-tool-call`: `POST .../events` to a conversation whose agent is inside a long tool call answers at once, before the tool call ends; the message is held in memory and saved to the log when the step ends (after its observations) or the run stops.

## How to get to it (agent POV)

- REST: `POST /api/conversations/{conversation_id}/events` with a
  `SendMessageRequest` body `{"role": "user", "content": [{"type": "text",
  "text": "..."}], "run": false}` returns `{"success": true}` (with `run: true`
  it also reports `run`: `started`, `queued` or `not_run`); `run` defaults
  to `false`, and a content item is either `{"type": "text", "text": ...}`
  or `{"type": "image", "image_urls": [...]}` (http or `data:` URLs). The same
  model is a new conversation's `initial_message`. An optional
  `sender_conversation_id` (a conversation UUID) marks a message that another
  conversation's agent sends, not the user (projects: F36); it is left out of
  the request schema's dumps while unset. An optional `message_id` (a UUID the
  sender chooses, `message_id=` in the Python SDK) becomes the id of the saved
  event, so a sender that lost the response can send the message again. The
  Python SDK `RemoteConversation.send_message()` and the
  TypeScript `RemoteConversation.sendMessage()` always send `run: false` and
  then call `POST /run` separately; `ConversationClient.sendEvent()` posts the
  body as given. Recipes drive the route directly (`api POST`), so the body
  and the status are exactly what a client sends and sees; the CLI's
  `conversation send` wraps the same route for other families.
- REST: `GET .../events/search` (query `page_id`, `limit` 1 to 100,
  `kind`, `source`, `body`, `sort_order` `TIMESTAMP|TIMESTAMP_DESC`,
  `timestamp__gte`, `timestamp__lt`) and `GET .../events/count` (same filters
  without paging). The SDK's `RemoteEventsList` syncs history with search
  (`limit=100`, no filters); the TypeScript client has
  `ConversationClient.searchEvents()`, `getEventCount()` and
  `RemoteEventsList.search()`/`count()`. `conversation events` in the CLI
  pages through search.
- REST: `GET .../events/{event_id}` (TypeScript `ConversationClient.getEvent()`,
  `RemoteEventsList.getEventById()`) and `GET .../events` with a JSON array body
  (batch get; no SDK or TypeScript caller, because browsers cannot send a GET
  body) and its browser-safe form `POST .../events/batch` with the same bare
  JSON array body (TypeScript `ConversationClient.batchGetEvents()`, driven by
  `F34.events-batch-post`). The TypeScript `RemoteEventsList.getEventsById()`
  still fans out to get-one and maps 404 to `null`.
- WebSocket: `/sockets/events/{conversation_id}` with query `resend_mode`
  (`all` or `since`), `after_timestamp` (ISO 8601, required for `since`) and
  the deprecated `resend_all=true` and `session_api_key`. The SDK's
  `WebSocketCallbackClient` (inside `RemoteConversation`) and the TypeScript
  `ConversationEventStream` authenticate with the first frame
  `{"type": "auth", "session_api_key": "..."}` and treat the first
  `ConversationStateUpdateEvent` as "ready"; the SDK stops reconnecting on 4001
  and 4004 and reconnects with backoff after any other close. Recipes use
  `ws listen` (one connection, optional `--send` frames) and `ws start`/
  `ws stop` (a background capture around a REST action).
- Config: `max_concurrent_runs` (`OH_MAX_CONCURRENT_RUNS`) bounds runs and so
  the 429 path. Event timestamps are always UTC (`+00:00`); the server's
  local time zone (`TZ`) only says how a naive `timestamp__gte`,
  `timestamp__lt` or `after_timestamp` value, and a naive timestamp in an
  event file, is read.

## Driving it with control-agent-server

Preconditions:

- A run launched with this family's `Launch:` flags (`--env
  TZ=Asia/Kolkata`, UTC+05:30 with no daylight saving, so server local time
  and UTC differ and the time-zone bullets can tell them apart) is live and
  exported, and `doctor` is ok.
- `$DEEPSEEK_API_KEY` is set; the preset makes `deepseek-flash` the active
  profile, which `conversation start` copies into each conversation.
- `CID` is a conversation with no autotitle and `--tools none` (only the
  built-in `finish` and `think` tools), created without a message, so its
  log is empty and fully deterministic until the `F06.ws-send` bullet runs
  the agent on it.

  ```sh
  control-agent-server llm preset deepseek
  CID=$(control-agent-server conversation start --no-autotitle --tools none --print-id)
  QA_UNKNOWN=00000000-0000-4000-8000-0000000000f6
  ```

- **Append a message without running (`F06.send-no-run`).** The log starts
  empty; the first message also creates the system prompt event.
  ```sh
  control-agent-server api GET "/api/conversations/$CID/events/search" --expect 200 \
    --check items len-eq 0 --check next_page_id missing
  control-agent-server api POST "/api/conversations/$CID/events" \
    --json '{"role":"user","content":[{"type":"text","text":"QA_F06_FIRST hello"}],"run":false}' \
    --expect 200 --check success eq true --save F06.send-no-run/post
  control-agent-server api GET "/api/conversations/$CID/events/search" --expect 200 \
    --check items len-eq 3 --check items.0.kind eq SystemPromptEvent --check items.0.source eq agent \
    --check items.1.kind eq MessageEvent --check items.1.source eq user \
    --check items.1.llm_message.content.0.text eq 'QA_F06_FIRST hello' \
    --check items.2.kind eq ConversationStateUpdateEvent --check items.2.key eq last_user_message_id \
    --save F06.send-no-run/search
  control-agent-server api GET "/api/conversations/$CID" --check execution_status eq idle
  control-agent-server api POST "/api/conversations/$CID/events" \
    --json '{"content":[{"type":"text","text":"QA_F06_SECOND again"}]}' --expect 200
  control-agent-server api GET "/api/conversations/$CID/events/count" --check . eq 5
  ```
  The log holds `SystemPromptEvent`, the user `MessageEvent` and a
  `last_user_message_id` state update; a second message (role and `run` left
  to their defaults) adds a `MessageEvent` and another update, and the
  conversation stays `idle`.
- **Paging and sort order (`F06.search-page`).** Five events in pages of two.
  ```sh
  E0=$(control-agent-server api GET "/api/conversations/$CID/events/search" --field items.0.id)
  LAST=$(control-agent-server api GET "/api/conversations/$CID/events/search" --check items len-eq 5 --field items.4.id)
  P2=$(control-agent-server api GET "/api/conversations/$CID/events/search" --query limit=2 \
    --check items len-eq 2 --check items.0.id eq "$E0" --field next_page_id)
  P3=$(control-agent-server api GET "/api/conversations/$CID/events/search" --query limit=2 --query page_id="$P2" \
    --check items len-eq 2 --check items.0.id eq "$P2" --field next_page_id)
  control-agent-server api GET "/api/conversations/$CID/events/search" --query limit=2 --query page_id="$P3" \
    --check items len-eq 1 --check items.0.id eq "$LAST" --check next_page_id missing --save F06.search-page/last-page
  control-agent-server api GET "/api/conversations/$CID/events/search" --query sort_order=TIMESTAMP_DESC --query limit=1 \
    --check items.0.id eq "$LAST" --check next_page_id exists --save F06.search-page/desc
  control-agent-server api GET "/api/conversations/$CID/events/search" --query limit=2 --query page_id=qa-unknown-page \
    --expect 200 --check items.0.id eq "$E0"
  ASC_REVERSED=$(control-agent-server api GET "/api/conversations/$CID/events/search" --field items | jq -c '[.[].id] | reverse')
  DESC_IDS=$(control-agent-server api GET "/api/conversations/$CID/events/search" --query sort_order=TIMESTAMP_DESC \
    --field items | jq -c '[.[].id]')
  test "$ASC_REVERSED" = "$DESC_IDS"
  ```
  `next_page_id` names the first event of the next page (the cursor is
  inclusive), the third page has the last event and no `next_page_id`,
  descending order is exactly the ascending log reversed (starting at the
  newest event), and an unknown cursor silently starts again at the first
  event.
- **Bad search parameters (`F06.search-validation`).**
  ```sh
  control-agent-server api GET "/api/conversations/$CID/events/search" --query limit=0 --expect 422 --check detail.0.loc contains limit
  control-agent-server api GET "/api/conversations/$CID/events/search" --query limit=101 --expect 422 --save F06.search-validation/limit-101
  control-agent-server api GET "/api/conversations/$CID/events/search" --query limit=100 --expect 200
  control-agent-server api GET "/api/conversations/$CID/events/search" --query sort_order=qa-bogus --expect 422 --check detail.0.loc contains sort_order
  control-agent-server api GET "/api/conversations/$CID/events/search" --query timestamp__gte=not-a-date --expect 422 --check detail.0.loc contains timestamp__gte
  ```
  Each bad value is a 422 whose `detail[0].loc` names the parameter.
- **Filters (`F06.search-filters`).**
  ```sh
  control-agent-server api GET "/api/conversations/$CID/events/search" \
    --query kind=openhands.sdk.event.llm_convertible.message.MessageEvent \
    --check items len-eq 2 --check items.0.kind eq MessageEvent --check items.1.kind eq MessageEvent --save F06.search-filters/kind-fqn
  control-agent-server api GET "/api/conversations/$CID/events/search" --query source=user \
    --check items len-eq 2 --check items.0.source eq user --check items.1.source eq user
  control-agent-server api GET "/api/conversations/$CID/events/search" --query source=environment \
    --check items len-eq 2 --check items.0.kind eq ConversationStateUpdateEvent
  control-agent-server api GET "/api/conversations/$CID/events/search" --query source=qa-nonsense --expect 200 --check items len-eq 0
  control-agent-server api GET "/api/conversations/$CID/events/search" --query body=qa_f06_second \
    --check items len-eq 1 --check items.0.llm_message.content.0.text eq 'QA_F06_SECOND again' --save F06.search-filters/body
  control-agent-server api GET "/api/conversations/$CID/events/search" --query body=QA_F06 --query source=user \
    --query sort_order=TIMESTAMP_DESC --check items len-eq 2 --check items.0.llm_message.content.0.text eq 'QA_F06_SECOND again'
  ```
  `kind` takes the fully-qualified class path (or the bare class name, see
  `F06.search-kind-short`), `source` is an exact match
  (an unknown value is just empty), `body` is a case-insensitive substring of
  message text, and filters combine with sort order.
- **Short kind names (`F06.search-kind-short`).** The query
  parameter's documentation and the TypeScript client say
  `kind=MessageEvent`, the value every event carries in its `kind` field.
  The fully-qualified filter first shows the two messages and that their
  `kind` field is exactly that short name.

  Requires: `F06.send-no-run`
  ```sh
  control-agent-server api GET "/api/conversations/$CID/events/search" \
    --query kind=openhands.sdk.event.llm_convertible.message.MessageEvent \
    --check items len-eq 2 --check items.0.kind eq MessageEvent --check items.1.kind eq MessageEvent
  control-agent-server api GET "/api/conversations/$CID/events/search" --query kind=MessageEvent --expect 200 \
    --check items len-eq 2 --save F06.search-kind-short/short-name
  control-agent-server api GET "/api/conversations/$CID/events/count" --query kind=MessageEvent --check . eq 2
  ```
  Search returns the two messages and count says `2`: the service
  (`event_service.py`, `_event_matches_filters`) accepts either the bare
  class name or the fully-qualified `<module>.<ClassName>`.
- **Time window (`F06.search-time-window`).** `T1` is the first message's
  timestamp. `T1_LOCAL` is the same instant written as naive server local
  (Kolkata, +05:30) wall-clock time, and `T1_WALL` is `T1`'s own UTC
  wall-clock time with the offset dropped, which a Kolkata server reads as
  five and a half hours earlier.
  ```sh
  control-agent-server api GET "/api/conversations/$CID/events/search" --field items \
    | jq -e 'length == 5 and all(.[]; .timestamp | test("^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+[+]00:00$"))'
  T1=$(control-agent-server api GET "/api/conversations/$CID/events/search" --check items.1.timestamp matches '[+]00:00$' \
    --save F06.search-time-window/utc-timestamps --field items.1.timestamp)
  E1=$(control-agent-server api GET "/api/conversations/$CID/events/search" --field items.1.id)
  control-agent-server api GET "/api/conversations/$CID/events/search" --query timestamp__gte="$T1" \
    --check items len-eq 4 --check items.0.id eq "$E1" --save F06.search-time-window/gte
  control-agent-server api GET "/api/conversations/$CID/events/search" --query timestamp__lt="$T1" \
    --check items len-eq 1 --check items.0.kind eq SystemPromptEvent
  T1_PLUS2=$(python3 -c 'import datetime as d, sys; print(d.datetime.fromisoformat(sys.argv[1]).astimezone(d.timezone(d.timedelta(hours=2))).isoformat())' "$T1")
  control-agent-server api GET "/api/conversations/$CID/events/search" --query timestamp__gte="$T1_PLUS2" \
    --check items len-eq 4 --check items.0.id eq "$E1" --save F06.search-time-window/gte-offset
  control-agent-server api GET "/api/conversations/$CID/events/count" --query timestamp__gte="$T1" --query timestamp__lt="$T1_PLUS2" --check . eq 0
  T1_LOCAL=$(python3 -c 'import datetime as d, sys; print(d.datetime.fromisoformat(sys.argv[1]).astimezone(d.timezone(d.timedelta(hours=5, minutes=30))).replace(tzinfo=None).isoformat())' "$T1")
  T1_WALL=${T1%+00:00}
  control-agent-server api GET "/api/conversations/$CID/events/search" --query timestamp__gte="$T1_LOCAL" \
    --check items len-eq 4 --check items.0.id eq "$E1" --save F06.search-time-window/gte-naive-local
  control-agent-server api GET "/api/conversations/$CID/events/count" --query timestamp__lt="$T1_LOCAL" --check . eq 1
  control-agent-server api GET "/api/conversations/$CID/events/count" --query timestamp__gte="$T1_WALL" --check . eq 5 \
    --save F06.search-time-window/gte-naive-utc-wall-clock
  ```
  Every timestamp ends in `+00:00` although the server runs in Kolkata.
  `>=` keeps the first message itself, `<` keeps only the system prompt, the
  same instant written as `+02:00` selects the same events, and an empty
  window counts 0. The same instant as naive Kolkata time selects the same
  events, while `T1`'s UTC wall-clock time without its offset is read as
  Kolkata time, five and a half hours before the conversation began, so
  all five events are at or after it.
- **Count (`F06.count`).** Same filters as search, a bare JSON integer.
  ```sh
  control-agent-server api GET "/api/conversations/$CID/events/count" --expect 200 --check . eq 5 --save F06.count/all
  control-agent-server api GET "/api/conversations/$CID/events/search" --check items len-eq 5
  control-agent-server api GET "/api/conversations/$CID/events/count" --query source=user --check . eq 2
  control-agent-server api GET "/api/conversations/$CID/events/count" \
    --query kind=openhands.sdk.event.conversation_state.ConversationStateUpdateEvent --check . eq 2
  control-agent-server api GET "/api/conversations/$CID/events/count" --query body=qa_f06_first --check . eq 1
  control-agent-server api GET "/api/conversations/$CID/events/count" --query timestamp__lt=not-a-date --expect 422
  ```
  Every count equals the matching search length.
- **Get one event (`F06.get-one`).** The second message by id, then the same
  event on disk.

  Requires: `F06.send-no-run`
  ```sh
  E2=$(control-agent-server api GET "/api/conversations/$CID/events/search" --query body=QA_F06_SECOND --field items.0.id)
  control-agent-server api GET "/api/conversations/$CID/events/$E2" --expect 200 --check id eq "$E2" \
    --check kind eq MessageEvent --check source eq user --check llm_message.content.0.text eq 'QA_F06_SECOND again' \
    --save F06.get-one/get
  control-agent-server state cat "server/workspace/conversations/${CID//-/}/events/event-00003-$E2.json" \
    --check id eq "$E2" --check kind eq MessageEvent
  ```
  The body matches the search item; unlike search it is serialized without
  dropping `null` fields. On disk it is `event-00003-<id>.json`: the file
  index is the event's position in the log.
- **Unknown event id (`F06.unknown-event`).** The route documents 404 and
  batch-get documents "null for any missing item"; the TypeScript
  `getEventById` relies on that 404. The known id `E2` is found by both
  routes first.

  Requires: `F06.get-one`
  ```sh
  control-agent-server api GET "/api/conversations/$CID/events/$E2" --expect 200 --check id eq "$E2"
  control-agent-server api GET "/api/conversations/$CID/events" --json "[\"$E2\"]" --expect 200 \
    --check . len-eq 1 --check 0.id eq "$E2"
  control-agent-server api GET "/api/conversations/$CID/events/00000000-0000-4000-8000-0000000000e6" --expect 404 \
    --save F06.unknown-event/get-one
  control-agent-server api GET "/api/conversations/$CID/events" --json "[\"$E2\", \"qa-missing-event\"]" --expect 200 \
    --check . len-eq 2 --check 0.id eq "$E2" --check 1 missing --save F06.unknown-event/batch
  ```
  The unknown id is a 404, and the batch is `[<event>, null]`: a missing id
  reads as `None` (`event_service.py` `_get_event_sync`), so it does not
  fail the rest of the batch.
- **Batch get (`F06.batch-get`).** A GET with a JSON array body.

  Requires: `F06.search-time-window`, `F06.get-one`
  ```sh
  control-agent-server api GET "/api/conversations/$CID/events" --json "[\"$E2\", \"$E1\"]" --expect 200 \
    --check . len-eq 2 --check 0.id eq "$E2" --check 1.id eq "$E1" --save F06.batch-get/two
  control-agent-server api GET "/api/conversations/$CID/events" --expect 422 --check detail.0.loc contains body
  ```
  Events come back in request order, not log order; without a body the
  route answers 422 `body: Field required`.
- **Batch get by POST (`F06.batch-post`).** The same ids through the
  browser-safe form, compared byte for byte with the GET form.

  Requires: `F06.search-time-window`, `F06.get-one`
  ```sh
  B6="$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f06-batch"
  mkdir -p "$B6"
  N6=$(control-agent-server api GET "/api/conversations/$CID/events/count" --field .)
  control-agent-server api POST "/api/conversations/$CID/events/batch" --json "[\"$E2\", \"qa-missing-event\", \"$E1\"]" --expect 200 \
    --check . len-eq 3 --check 0.id eq "$E2" --check 1 missing --check 2.id eq "$E1" --raw-out "$B6/post.json" --save F06.batch-post/three
  control-agent-server api GET "/api/conversations/$CID/events" --json "[\"$E2\", \"qa-missing-event\", \"$E1\"]" --expect 200 \
    --quiet --raw-out "$B6/get.json"
  cmp "$B6/get.json" "$B6/post.json"
  control-agent-server api POST "/api/conversations/$CID/events/batch" --json '[]' --expect 200 --check . len-eq 0
  control-agent-server api POST "/api/conversations/$CID/events/batch" --expect 422 --check detail.0.loc contains body \
    --check detail.0.type eq missing --save F06.batch-post/no-body
  control-agent-server api POST "/api/conversations/$CID/events/batch" --json "{\"ids\": [\"$E2\"]}" --expect 422 \
    --check detail.0.type eq list_type --save F06.batch-post/object-body
  control-agent-server api POST "/api/conversations/$QA_UNKNOWN/events/batch" --json "[\"$E2\"]" --expect 404 \
    --check detail contains 'Conversation not found' --save F06.batch-post/unknown-conversation
  control-agent-server api POST "/api/conversations/$CID/events/batch" --json "[\"$E2\"]" --auth none --expect 401
  control-agent-server api POST "/api/conversations/$CID/events/batch" --json "[\"$E2\"]" --expect 200 --check 0.id eq "$E2"
  control-agent-server api GET "/api/conversations/$CID/events/count" --check . eq "$N6"
  ```
  The POST answers `[<E2>, null, <E1>]`, the same bytes as the GET form
  for the same ids; `[]` is `[]`. No body is 422 `missing` at `body`, an
  object instead of the bare array is 422 `list_type`, an unknown
  conversation 404 `Conversation not found`, no key 401, and the count is
  unchanged: the POST reads, it appends nothing.
- **Unknown conversation, bad id, no key (`F06.not-found-auth`).**

  Requires: `F06.get-one`
  ```sh
  control-agent-server api GET "/api/conversations/$QA_UNKNOWN/events/search" --expect 404 \
    --check detail contains 'Conversation not found' --save F06.not-found-auth/search-404
  control-agent-server api GET "/api/conversations/$QA_UNKNOWN/events/count" --expect 404
  control-agent-server api GET "/api/conversations/$QA_UNKNOWN/events/$E2" --expect 404
  control-agent-server api GET "/api/conversations/$QA_UNKNOWN/events" --json "[\"$E2\"]" --expect 404
  control-agent-server api POST "/api/conversations/$QA_UNKNOWN/events" --json '{"content":[{"type":"text","text":"QA_F06_X"}]}' --expect 404
  control-agent-server api GET /api/conversations/qa-not-a-uuid/events/search --expect 422 --check detail.0.loc contains conversation_id
  control-agent-server api POST /api/conversations/qa-not-a-uuid/events --json '{"content":[{"type":"text","text":"QA_F06_X"}]}' \
    --expect 422 --check detail.0.loc contains conversation_id
  control-agent-server api GET "/api/conversations/$CID/events/search" --auth none --expect 401 --save F06.not-found-auth/no-key
  control-agent-server api GET "/api/conversations/$CID/events/count" --auth bad --expect 401
  control-agent-server api GET "/api/conversations/$CID/events/$E2" --auth none --expect 401
  control-agent-server api GET "/api/conversations/$CID/events" --json "[\"$E2\"]" --auth bad --expect 401
  control-agent-server api POST "/api/conversations/$CID/events" --auth none \
    --json '{"content":[{"type":"text","text":"QA_F06_NOAUTH"}]}' --expect 401
  control-agent-server api GET "/api/conversations/$CID/events/count" --check . eq 5
  ```
  404 `Conversation not found: <id>` on all five routes, 422 for a non-UUID
  id on the read and the write router, 401 without or with a wrong key on
  all five, and the unauthenticated POST stored nothing.
- **Message validation (`F06.send-validation`).**
  ```sh
  control-agent-server api POST "/api/conversations/$CID/events" \
    --json '{"role":"qa-invalid","content":[{"type":"text","text":"QA_F06_BADROLE"}]}' --expect 422 \
    --check detail.0.loc contains role --save F06.send-validation/role
  control-agent-server api POST "/api/conversations/$CID/events" --json '{"content":"QA_F06_PLAIN"}' --expect 422 \
    --check detail.0.loc contains content
  control-agent-server api POST "/api/conversations/$CID/events" \
    --json '{"content":[{"type":"qa-unknown","text":"QA_F06_BADTYPE"}]}' --expect 422
  control-agent-server api POST "/api/conversations/$CID/events" --expect 422 --check detail.0.loc contains body
  control-agent-server api GET "/api/conversations/$CID/events/count" --check . eq 5
  ```
  `content` must be a list of text or image items and the body is
  required; nothing was appended.
- **Image content (`F06.send-image`).** A one-pixel PNG as a `data:` URL,
  on its own conversation `QA_IMG` (never run, so no vision model is
  needed and `CID`'s counts stay as they are).
  ```sh
  QA_IMG=$(control-agent-server conversation start --no-autotitle --tools none --print-id)
  QA_PNG='data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='
  control-agent-server api POST "/api/conversations/$QA_IMG/events" \
    --json "{\"content\":[{\"type\":\"text\",\"text\":\"QA_F06_IMAGE\"},{\"type\":\"image\",\"image_urls\":[\"$QA_PNG\"]}]}" \
    --expect 200 --check success eq true --save F06.send-image/post
  IMG_ID=$(control-agent-server api GET "/api/conversations/$QA_IMG/events/search" --query source=user \
    --check items len-eq 1 --check items.0.llm_message.content.0.text eq QA_F06_IMAGE \
    --check items.0.llm_message.content.1.type eq image --check items.0.llm_message.content.1.image_urls len-eq 1 \
    --check items.0.llm_message.content.1.image_urls.0 eq "$QA_PNG" --save F06.send-image/search --field items.0.id)
  control-agent-server api GET "/api/conversations/$QA_IMG/events/$IMG_ID" --expect 200 \
    --check llm_message.content.1.type eq image --check llm_message.content.1.image_urls.0 eq "$QA_PNG"
  IMG_WS=$(control-agent-server ws listen "/sockets/events/$QA_IMG" --query resend_mode=all --duration 3 \
    --save F06.send-image/replay | jq -r .saved)
  jq -e --arg id "$IMG_ID" --arg url "$QA_PNG" '[.frames[] | select(.direction == "received") | .frame | select(.id == $id) | .llm_message.content[1].image_urls] == [[$url]]' "$IMG_WS"
  control-agent-server api POST "/api/conversations/$QA_IMG/events" --json '{"content":[{"type":"image"}]}' --expect 422 \
    --check detail.2.loc contains ImageContent --check detail.2.loc contains image_urls --check detail.2.type eq missing \
    --save F06.send-image/no-urls
  control-agent-server api GET "/api/conversations/$QA_IMG/events/count" --query source=user --check . eq 1
  ```
  The image part keeps `type: image` and the exact `data:` URL in search,
  get-one and the replayed `MessageEvent` frame (no truncation or masking
  of the base64 payload). Without `image_urls` the body matches neither
  content type: the 422 lists the `TextContent` errors first, then
  `ImageContent.image_urls: Field required`, and no second user message
  was stored.
- **Non-user role (`F06.send-non-user-role`), known bug.** `role` accepts
  `user`, `system`, `assistant` and `tool` in the schema, but a conversation
  only takes user messages. `QA_ROLE` is a second conversation whose log is
  still empty (count 0); `CID` already took the same body with role `user`
  in `F06.send-no-run`.
  ```sh
  QA_ROLE=$(control-agent-server conversation start --no-autotitle --tools none --print-id)
  control-agent-server api GET "/api/conversations/$QA_ROLE/events/count" --check . eq 0
  control-agent-server api GET "/api/conversations/$CID/events/count" --check . eq 5
  control-agent-server api POST "/api/conversations/$CID/events" \
    --json '{"role":"assistant","content":[{"type":"text","text":"QA_F06_ASSISTANT"}]}' --expect 4xx \
    --save F06.send-non-user-role/assistant  # bug: status eq 500 && response.body.exception contains 'Only user messages are allowed'
  control-agent-server api GET "/api/conversations/$CID/events/count" --check . eq 5
  control-agent-server api POST "/api/conversations/$QA_ROLE/events" \
    --json '{"role":"assistant","content":[{"type":"text","text":"QA_F06_ASSISTANT"}]}' --expect 4xx \
    --save F06.send-non-user-role/assistant-empty-log  # bug: status eq 500 && response.body.exception contains 'Only user messages are allowed'
  control-agent-server api GET "/api/conversations/$QA_ROLE/events/count" --check . eq 0 \
    --save F06.send-non-user-role/empty-log-count  # bug: status eq 200 && response.body eq 1
  ```
  Correct behavior: a 4xx client error and nothing appended. Today it is 500
  `{"exception": "Only user messages are allowed to be sent to the agent."}`:
  `LocalConversation.send_message` asserts `role == "user"` and the
  `AssertionError` reaches the catch-all handler. On `CID` nothing is
  appended, but the assert runs after the agent is initialized, so on a
  conversation with an empty log the refused message still writes the
  `SystemPromptEvent` (count 1, not 0); while the 500 lasts the replay stops
  at the first marked POST, so a fix that only changes the status still
  fails at the last marked count.
- **First frame is a state snapshot (`F06.ws-snapshot`).**
  ```sh
  control-agent-server ws listen "/sockets/events/$CID" --count 1 --until-kind ConversationStateUpdateEvent \
    --until key=full_state --until value.execution_status=idle --duration 10 --save F06.ws-snapshot/first-frame
  control-agent-server ws listen "/sockets/events/$CID" --duration 3 --save F06.ws-snapshot/no-replay \
    | jq -e '.frames == 1 and .kinds.ConversationStateUpdateEvent == 1'
  control-agent-server api GET "/api/conversations/$CID/events/search" --check items not-contains full_state
  ```
  The first and only frame is `{"kind": "ConversationStateUpdateEvent",
  "key": "full_state", "value": {...whole state, execution_status idle...}}`
  with a fresh id; it is not persisted, and without `resend_mode` no history
  is replayed.
- **Handshake: auth and close codes (`F06.ws-handshake`).** The 10-second
  first-frame timeout is the server's own timer, so one capture waits for it.
  ```sh
  control-agent-server ws listen "/sockets/events/$CID" --auth bad --expect-close 4001 --duration 10 --save F06.ws-handshake/bad-key
  control-agent-server ws listen "/sockets/events/$CID" --auth none --send '{"type":"qa-hello","session_api_key":"qa"}' \
    --expect-close 4001 --duration 10 --save F06.ws-handshake/not-auth-frame
  T0=$SECONDS
  control-agent-server ws listen "/sockets/events/$CID" --auth none --expect-close 4001 --duration 15 --save F06.ws-handshake/no-frame
  test $((SECONDS - T0)) -ge 9
  test $((SECONDS - T0)) -le 14
  control-agent-server ws listen "/sockets/events/$CID" --auth query --until-kind ConversationStateUpdateEvent --until key=full_state --duration 10
  control-agent-server ws listen "/sockets/events/$CID" --auth header --until-kind ConversationStateUpdateEvent --until key=full_state --duration 10
  control-agent-server ws listen "/sockets/events/$CID" --auth bad-query --expect-reject 403 --duration 5 \
    --save F06.ws-handshake/bad-query-key
  control-agent-server ws listen "/sockets/events/$CID" --auth bad-header --expect-reject 403 --duration 5 \
    --save F06.ws-handshake/bad-header-key
  control-agent-server ws listen "/sockets/events/$QA_UNKNOWN" --expect-close 4004 --duration 10 --save F06.ws-handshake/unknown
  ```
  A wrong first-frame key, a first frame of another `type`, and silence all
  close with 4001 `Authentication failed`; silence closes after the server's
  10-second timer (the capture takes 10 to 11 s). The deprecated query and
  header keys are accepted (the server logs a deprecation warning), and a
  wrong query or header key is refused before the upgrade with HTTP 403, so
  that client sees no close code. A valid key on an unknown conversation
  authenticates, then closes with 4004 `Conversation not found`.
- **Deleting a conversation closes its sockets (`F06.ws-delete-close`).**
  A background capture is subscribed (its `full_state` snapshot arrived and
  it is open) before the DELETE; the DELETE, a 404 on REST and a 4004 for a
  new socket all succeed before the open capture is judged.
  ```sh
  QA_DEL=$(control-agent-server conversation start --no-autotitle --tools none --print-id)
  control-agent-server ws start "/sockets/events/$QA_DEL" --name f06-del --duration 60
  control-agent-server ws read f06-del --kinds ConversationStateUpdateEvent --contains '"key": "full_state"' \
    --expect-open --wait 10
  control-agent-server api DELETE "/api/conversations/$QA_DEL" --expect 200 --save F06.ws-delete-close/delete
  control-agent-server api GET "/api/conversations/$QA_DEL" --expect 404
  control-agent-server ws listen "/sockets/events/$QA_DEL" --expect-close 4004 --duration 5
  control-agent-server ws stop f06-del --save F06.ws-delete-close/socket | control-agent-server assert --check close.code eq 4004
  ```
  The server closes the open socket with 4004 while it deletes the
  conversation: `delete_conversation` calls `EventService.close_connections`,
  which closes each `_WebSocketSubscriber`'s socket, before the DELETE
  answers, so the close has arrived by the time the capture is stopped. The
  SDK treats 4004 as final and stops instead of reconnecting.
- **History of an archived conversation (`F06.archived-history`).** A
  conversation with one message is archived (`POST .../archive`, owned by
  F04), its history is read through every read route, a send and a socket
  are refused, and unarchiving makes it writable again.
  ```sh
  QA_ARC=$(control-agent-server conversation start --no-autotitle --tools none --print-id)
  control-agent-server api POST "/api/conversations/$QA_ARC/events" \
    --json '{"role":"user","content":[{"type":"text","text":"QA_F06_ARCHIVED"}],"run":false}' --expect 200 --quiet
  N_ARC=$(control-agent-server api GET "/api/conversations/$QA_ARC/events/count" --field .)
  ARC_EID=$(control-agent-server api GET "/api/conversations/$QA_ARC/events/search" --query body=QA_F06_ARCHIVED --field items.0.id)
  control-agent-server api POST "/api/conversations/$QA_ARC/archive" --expect 200 --check archived_at exists --quiet
  control-agent-server api GET "/api/conversations/$QA_ARC/events/count" --check . eq "$N_ARC" --save F06.archived-history/count
  control-agent-server api GET "/api/conversations/$QA_ARC/events/search" --query body=QA_F06_ARCHIVED \
    --check items len-eq 1 --check items.0.id eq "$ARC_EID" --quiet --save F06.archived-history/search
  control-agent-server api GET "/api/conversations/$QA_ARC/events/$ARC_EID" --check id eq "$ARC_EID" --quiet
  control-agent-server api POST "/api/conversations/$QA_ARC/events/batch" --json "[\"$ARC_EID\"]" \
    --check . len-eq 1 --check 0.id eq "$ARC_EID" --quiet
  control-agent-server api POST "/api/conversations/$QA_ARC/events" \
    --json '{"role":"user","content":[{"type":"text","text":"QA_F06_ARCHIVED_SEND"}],"run":false}' \
    --expect 404 --check detail contains 'Conversation not found' --save F06.archived-history/send
  control-agent-server ws listen "/sockets/events/$QA_ARC" --query resend_mode=all --expect-close 4004 --duration 5 \
    --save F06.archived-history/socket
  control-agent-server ws listen "/sockets/session/$QA_ARC" --expect-close 4004 --duration 5
  control-agent-server api GET "/api/conversations/$QA_ARC/events/count" --check . eq "$N_ARC"
  control-agent-server api POST "/api/conversations/$QA_ARC/unarchive" --expect 200 --check archived_at eq null --quiet
  control-agent-server api POST "/api/conversations/$QA_ARC/events" \
    --json '{"role":"user","content":[{"type":"text","text":"QA_F06_UNARCHIVED_SEND"}],"run":false}' --expect 200 --quiet
  control-agent-server api GET "/api/conversations/$QA_ARC/events/count" --query body=QA_F06_UNARCHIVED_SEND --check . eq 1
  ```
  The read routes resolve the conversation from its persisted log, so all
  four answer 200 with the same events while it is archived. Archiving
  releases the runtime, so the write route and the socket treat it as
  absent: `POST .../events` is 404 `Conversation not found: <id>` and the
  count is unchanged, and `/sockets/events/{id}` closes with 4004
  `Conversation not found`, as does `/sockets/session/{id}` (F07); the
  run/pause/interrupt routes answer 404 too (`F05.archived-refused`). `POST .../unarchive`
  answers `archived_at: null` and the next message is appended.
- **Replay everything (`F06.ws-replay-all`).**
  ```sh
  IDS=$(control-agent-server api GET "/api/conversations/$CID/events/search" --field items | jq -c '[.[].id]')
  ALL=$(control-agent-server ws listen "/sockets/events/$CID" --query resend_mode=all --duration 3 \
    --save F06.ws-replay-all/all | jq -r .saved)
  jq -e --argjson ids "$IDS" '[.frames[] | select(.direction == "received") | .frame] | (.[0].key == "full_state") and ([.[1:][].id] == $ids)' "$ALL"
  LEGACY=$(control-agent-server ws listen "/sockets/events/$CID" --query resend_all=true --duration 3 \
    --save F06.ws-replay-all/resend-all-legacy | jq -r .saved)
  jq -e --argjson ids "$IDS" '[.frames[] | select(.direction == "received") | .frame] | [.[1:][].id] == $ids' "$LEGACY"
  ```
  After the snapshot, the replay is exactly the search ids in the same order,
  for both spellings.
- **Replay since a timestamp (`F06.ws-replay-since`).** `T2` is the second
  message's timestamp; the replay is inclusive.
  ```sh
  T2=$(control-agent-server api GET "/api/conversations/$CID/events/search" --query body=QA_F06_SECOND --field items.0.timestamp)
  SINCE_IDS=$(control-agent-server api GET "/api/conversations/$CID/events/search" --query timestamp__gte="$T2" \
    --check items len-eq 2 --field items | jq -c '[.[].id]')
  SINCE=$(control-agent-server ws listen "/sockets/events/$CID" --query resend_mode=since --query after_timestamp="$T2" \
    --duration 3 --save F06.ws-replay-since/since | jq -r .saved)
  jq -e --argjson ids "$SINCE_IDS" '[.frames[] | select(.direction == "received") | .frame] | (.[0].key == "full_state") and ([.[1:][].id] == $ids)' "$SINCE"
  control-agent-server ws listen "/sockets/events/$CID" --query resend_mode=since --duration 3 \
    --save F06.ws-replay-since/no-timestamp | jq -e '.frames == 1'
  ```
  The replay is the second message and its state update, the same ids as
  search with `timestamp__gte`; `since` without `after_timestamp` replays
  nothing (the server only logs a warning).
- **Bad frames on the socket (`F06.ws-bad-frame`).** A JSON object that is
  not a `Message`, a non-user message, a redundant auth frame, then text
  that is not JSON (sent last, so its reply proves the auth frame before it
  was read and skipped).
  ```sh
  BAD=$(control-agent-server ws listen "/sockets/events/$CID" \
    --send '{"kind":"MessageEvent","text":"QA_F06_BAD"}' \
    --send '{"role":"assistant","content":[{"type":"text","text":"QA_F06_BAD"}]}' \
    --send '{"type":"auth","session_api_key":"qa-ignored"}' \
    --send 'qa-f06-not-json' \
    --duration 4 --expect-open --save F06.ws-bad-frame/frames | jq -r .saved)
  jq -e '[.frames[] | select(.direction == "received") | .frame | select(.kind == "ServerErrorEvent") | .code] == ["ValidationError", "AssertionError", "JSONDecodeError"]' "$BAD"
  control-agent-server api GET "/api/conversations/$CID/events/count" --query body=QA_F06_BAD --check . eq 0
  control-agent-server api GET "/api/conversations/$CID/events/count" --check . eq 5
  ```
  Three `ServerErrorEvent` frames (`code` `ValidationError`, then
  `AssertionError` with `Only user messages are allowed...`, then
  `JSONDecodeError`), none for the auth control message, the socket stays
  open and nothing was appended.
- **Send a message over the socket (`F06.ws-send`).** Every socket message
  runs the agent; this spends one tiny DeepSeek turn.
  ```sh
  WS_RUN=$(control-agent-server ws listen "/sockets/events/$CID" \
    --send '{"role":"user","content":[{"type":"text","text":"QA_F06_WS: reply with the single word ok"}]}' \
    --expect-kind MessageEvent \
    --until-kind ConversationStateUpdateEvent --until value=finished --duration 180 --save F06.ws-send/run | jq -r .saved)
  jq -e '[.frames[] | select(.direction == "received") | .frame] | (map(select(.kind == "MessageEvent" and .source == "user") | .llm_message.content[0].text) | any(startswith("QA_F06_WS"))) and (map(select(.key == "execution_status") | .value) | index("running") != null)' "$WS_RUN"
  jq -e '[.frames[] | select(.direction == "received") | .frame | select(.source == "agent" and (.kind == "MessageEvent" or .kind == "ActionEvent"))] | length >= 1' "$WS_RUN"
  WS_T=$(control-agent-server api GET "/api/conversations/$CID/events/search" --query source=user --query body=QA_F06_WS \
    --check items len-eq 1 --save F06.ws-send/persisted --field items.0.timestamp)
  control-agent-server api GET "/api/conversations/$CID" --check execution_status eq finished
  control-agent-server api GET "/api/conversations/$CID/events/count" --query source=agent --query timestamp__gte="$WS_T" \
    --check . ge 1
  ```
  The same socket streams the user `MessageEvent`, `execution_status`
  `running`, the agent's turn (at least one agent `MessageEvent` or
  `ActionEvent` frame) and `finished`; REST shows the persisted
  message and at least one agent event after it (a `MessageEvent` reply or
  a `finish` `ActionEvent`: the agent has both, so which one is the model's
  choice).
- **Run a turn and watch it live (`F06.send-run`, `F06.ws-live`).** The
  capture starts before the message is sent; the agent only has the file
  editor (no tmux needed).
  ```sh
  LIVE=$(control-agent-server conversation start --no-autotitle --tools file_editor --print-id)
  control-agent-server ws start "/sockets/events/$LIVE" --name f06-live
  control-agent-server api POST "/api/conversations/$LIVE/events" \
    --json '{"content":[{"type":"text","text":"Create qa.txt containing exactly: QA_F06_LIVE"}],"run":true}' \
    --expect 200 --check success eq true --save F06.send-run/post
  control-agent-server conversation wait "$LIVE" --until finished --timeout 240
  control-agent-server ws stop f06-live --wait 30 \
    --kinds ConversationStateUpdateEvent --contains '"key": "full_state"' --expect-min 2 --save F06.ws-live/frames
  control-agent-server ws read f06-live --kinds ActionEvent --expect-min 1
  LIVE_IDS=$(control-agent-server api GET "/api/conversations/$LIVE/events/search" --field items | jq -c '[.[].id]')
  control-agent-server ws read f06-live --kinds MessageEvent --contains QA_F06_LIVE
  control-agent-server ws read f06-live --kinds ConversationStateUpdateEvent --contains '"value": "running"'
  control-agent-server ws read f06-live --kinds ObservationEvent --contains '"tool_name": "file_editor"'
  control-agent-server ws read f06-live --kinds ConversationStateUpdateEvent --contains '"value": "finished"'
  LIVE_FRAMES=$(control-agent-server ws read f06-live --save F06.ws-live/all-frames | jq -r .saved)
  jq -e --argjson ids "$LIVE_IDS" '[.frames[] | select(.direction == "received") | .frame | select(.key != "full_state" and .kind != "StreamingDeltaEvent") | .id] | (length > 0) and (. - $ids == [])' "$LIVE_FRAMES"
  control-agent-server conversation events "$LIVE" --kinds ObservationEvent --contains file_editor --save F06.send-run/observations
  control-agent-server api GET "/api/conversations/$LIVE/events/count" \
    --query kind=openhands.sdk.event.llm_convertible.action.ActionEvent --check . ge 1
  control-agent-server api GET "/api/conversations/$LIVE/events/count" \
    --query kind=openhands.sdk.event.llm_convertible.observation.ObservationEvent --check . ge 1
  control-agent-server conversation events "$LIVE" --key stats --expect-min 1
  LIVE_WS=$(control-agent-server api GET "/api/conversations/$LIVE" --field workspace.working_dir)
  grep -q QA_F06_LIVE "$LIVE_WS/qa.txt"
  ```
  POST returns 200 at once and the run reaches `finished`. The capture is
  stopped only once the second `full_state` snapshot has arrived (the run
  task publishes it after the REST status already says `finished`, so a
  stop right after the wait races it). The socket shows the user message,
  `execution_status` `running`, `ActionEvent`s with their `file_editor`
  `ObservationEvent`s, `finished` and that closing snapshot; every durable
  frame id is in the persisted log (read after the capture stops, because
  an event is persisted before it is published), which also has `stats`
  updates, and the agent wrote `qa.txt`. The `full_state` snapshots and
  `StreamingDeltaEvent` frames of streaming runs are transient.
  A typical log:
  `SystemPromptEvent`, `MessageEvent` (user), state updates
  `last_user_message_id` and `execution_status=running`, then per step
  `ActionEvent`, `ObservationEvent` and `stats`, ending with the `finish`
  action and `execution_status=finished`.
- **Log order is timestamp order (`F06.search-timestamp-order`).**
  Search walks the log in append order and its docstring relies on that
  being timestamp order (`_search_events_sync`); `after_timestamp` is
  documented for "REST fetches history, the socket continues from that
  point". `LIVE` from the previous bullet has at least one tool step, so
  its first `ObservationEvent` has later events after it.

  Requires: `F06.send-run`
  ```sh
  OBS_ID=$(control-agent-server api GET "/api/conversations/$LIVE/events/search" \
    --query kind=openhands.sdk.event.llm_convertible.observation.ObservationEvent --check items len-ge 1 --field items.0.id)
  OBS_T=$(control-agent-server api GET "/api/conversations/$LIVE/events/$OBS_ID" --check id eq "$OBS_ID" --field timestamp)
  FROM_OBS=$(control-agent-server api GET "/api/conversations/$LIVE/events/search" --field items \
    | jq -e --arg id "$OBS_ID" '[.[].id] | length - index($id)')
  test "$FROM_OBS" -ge 2
  COUNT_SINCE=$(control-agent-server api GET "/api/conversations/$LIVE/events/count" --query timestamp__gte="$OBS_T" \
    --save F06.search-timestamp-order/count-since-observation --field .)
  control-agent-server assert --value="$((COUNT_SINCE - FROM_OBS))" --check . ge 0
  SINCE=$(control-agent-server ws listen "/sockets/events/$LIVE" --query resend_mode=since --query after_timestamp="$OBS_T" \
    --duration 3 --save F06.search-timestamp-order/replay-since-observation | jq .frames)
  control-agent-server assert --value="$((SINCE - 1 - FROM_OBS))" --check . ge 0
  control-agent-server api GET "/api/conversations/$LIVE/events/search" --field items \
    | jq -c '[range(1; length) as $i | select(.[$i].timestamp < .[$i - 1].timestamp) | (.[$i].key // .[$i].kind)]' | control-agent-server assert --check . len-eq 0
  ```
  Correct behavior: a cut at the first `ObservationEvent` keeps it and
  everything listed after it (`FROM_OBS` events), over REST and over the
  socket, and no listed event has a timestamp older than the one before
  it. The `stats` update of each model call is built when the model
  answers, inside the step, and appended later from an executor that waits
  for the state lock (`_setup_stats_streaming`, `_emit_event_from_thread`
  in `event_service.py`); it is stamped when appended, so it carries a
  timestamp after the step's action and observation it follows, and a
  client that loads history over REST and reconnects with
  `resend_mode=since` gets it.
- **A message reopens a finished conversation (`F06.send-resets-finished`).**

  Requires: `F06.send-run`
  ```sh
  control-agent-server api GET "/api/conversations/$LIVE" --check execution_status eq finished
  control-agent-server api POST "/api/conversations/$LIVE/events" \
    --json '{"content":[{"type":"text","text":"QA_F06_FOLLOWUP"}],"run":false}' --expect 200
  control-agent-server api GET "/api/conversations/$LIVE" --check execution_status eq idle --save F06.send-resets-finished/after
  control-agent-server api GET "/api/conversations/$LIVE/events/search" --query sort_order=TIMESTAMP_DESC --query limit=3 \
    --check items.2.key eq execution_status --check items.2.value eq idle \
    --check items.1.kind eq MessageEvent --check items.0.key eq last_user_message_id --save F06.send-resets-finished/tail
  ```
  The status is `idle` again and the log ends with
  `execution_status=idle`, the new message and its `last_user_message_id`
  update; no run started.
- **History survives a restart (`F06.restart-persist`).**
  ```sh
  BEFORE=$(control-agent-server api GET "/api/conversations/$CID/events/search" --field items | jq -c '[.[].id]')
  COUNT=$(control-agent-server api GET "/api/conversations/$CID/events/count" --field .)
  control-agent-server ws start "/sockets/events/$CID" --name f06-restart --duration 120
  control-agent-server ws read f06-restart --kinds ConversationStateUpdateEvent --contains '"key": "full_state"' \
    --expect-open --wait 10
  control-agent-server restart
  control-agent-server ws stop f06-restart --expect-close 1012 --save F06.restart-persist/socket
  control-agent-server api GET "/api/conversations/$CID/events/count" --check . eq "$COUNT" --save F06.restart-persist/count
  AFTER=$(control-agent-server api GET "/api/conversations/$CID/events/search" --field items | jq -c '[.[].id]')
  test "$BEFORE" = "$AFTER"
  REPLAY=$(control-agent-server ws listen "/sockets/events/$CID" --query resend_mode=all --duration 3 \
    --save F06.restart-persist/replay | jq -r .saved)
  jq -e --argjson ids "$AFTER" '[.frames[] | select(.direction == "received") | .frame | select(.key != "full_state") | .id] == $ids' "$REPLAY"
  control-agent-server api POST "/api/conversations/$CID/events" \
    --json '{"content":[{"type":"text","text":"QA_F06_AFTER_RESTART"}]}' --expect 200
  control-agent-server api GET "/api/conversations/$CID/events/search" --query sort_order=TIMESTAMP_DESC --query limit=2 \
    --check items.1.llm_message.content.0.text eq QA_F06_AFTER_RESTART
  control-agent-server api GET "/api/conversations/$CID/events/count" --check . gt "$COUNT"
  ```
  A socket open across the restart is closed with 1012 (service restart, a
  code clients reconnect after) and an empty reason: uvicorn closes every
  upgraded socket that way when it starts shutting down, before the app's
  lifespan shutdown would send its own 1012 `Server shutting down`. The
  first read after the restart
  rehydrates the conversation; ids, order and count are unchanged, the socket replays the same log, and the new
  message lands after it.
- **A stored naive timestamp is served in UTC (`F06.naive-stored-timestamp`).**
  The second message's event file is rewritten with the same instant as
  naive Kolkata wall-clock time, the form older servers wrote, and the
  server is restarted so it reads the log from disk again.

  Requires: `F06.get-one`
  ```sh
  E2=$(control-agent-server api GET "/api/conversations/$CID/events/search" --query body=QA_F06_SECOND --field items.0.id)
  T2=$(control-agent-server api GET "/api/conversations/$CID/events/$E2" --check timestamp matches '[+]00:00$' --field timestamp)
  NAIVE=$(python3 -c 'import datetime as d, sys; print(d.datetime.fromisoformat(sys.argv[1]).astimezone(d.timezone(d.timedelta(hours=5, minutes=30))).replace(tzinfo=None).isoformat())' "$T2")
  EVENT_FILE="$AGENT_SERVER_VERIFY_RUN/server/workspace/conversations/${CID//-/}/events/event-00003-$E2.json"
  jq -c --arg t "$NAIVE" '.timestamp = $t' "$EVENT_FILE" > "$EVENT_FILE.qa" && mv "$EVENT_FILE.qa" "$EVENT_FILE"
  control-agent-server restart
  control-agent-server state cat "server/workspace/conversations/${CID//-/}/events/event-00003-$E2.json" \
    --check id eq "$E2" --check timestamp eq "$NAIVE"
  control-agent-server api GET "/api/conversations/$CID/events/$E2" --check timestamp eq "$T2" \
    --save F06.naive-stored-timestamp/get-one
  control-agent-server api GET "/api/conversations/$CID/events/search" --query body=QA_F06_SECOND \
    --check items.0.id eq "$E2" --check items.0.timestamp eq "$T2" --save F06.naive-stored-timestamp/search
  ```
  The file still holds the naive value, and get-one and search serve the
  original `+00:00` timestamp: the naive value was read as Kolkata time,
  not as UTC (which would have served it five and a half hours later).
- **Run capacity full (`F06.send-run-limit`).** It restarts the run with one
  run slot and holds that slot with a scripted provider that hangs (a real
  model cannot hang on demand); the next bullet reuses the holder and frees
  it. The waiting conversation is created first, because creating a
  conversation also needs a run slot.
  ```sh
  control-agent-server restart --config-json '{"max_concurrent_runs": 1}'
  QA_STUB=$(control-agent-server fixture llm-stub --name qa-f06-hang --step hang:120 --print-path)
  control-agent-server llm set --profile qa-f06-hang --model openai/qa-stub --base-url "$QA_STUB/v1" --no-api-key --no-validate
  WAITING=$(control-agent-server conversation start --no-autotitle --tools none --print-id)
  HOLD=$(control-agent-server conversation start --no-autotitle --tools none --prompt 'QA_F06_HOLD' --print-id)
  control-agent-server conversation wait "$HOLD" --until running --timeout 30
  control-agent-server api POST "/api/conversations/$WAITING/events" \
    --json '{"content":[{"type":"text","text":"QA_F06_429"}],"run":true}' --expect 429 \
    --check detail contains 'Message saved, but the conversation run limit was reached' --save F06.send-run-limit/post-429
  control-agent-server api GET "/api/conversations/$WAITING/events/search" --query source=user --query body=QA_F06_429 \
    --check items len-eq 1 --save F06.send-run-limit/saved
  control-agent-server api GET "/api/conversations/$WAITING" --check execution_status eq idle
  control-agent-server ws listen "/sockets/events/$WAITING" \
    --send '{"role":"user","content":[{"type":"text","text":"QA_F06_LIMIT_WS"}]}' \
    --until-kind ServerErrorEvent --until code=ConversationRunLimitExceeded --duration 15 --save F06.send-run-limit/ws
  control-agent-server api GET "/api/conversations/$WAITING/events/count" --query body=QA_F06_LIMIT_WS --check . eq 1
  ```
  The POST answers 429 with `Message saved, but the conversation run limit
  was reached. Retry POST /api/conversations/<id>/run without resending the
  message.`, the message is in the log and the conversation stays `idle`;
  the socket send gets the same detail as a `ServerErrorEvent` with `code`
  `ConversationRunLimitExceeded` and its message is saved too.
- **A message while the agent runs (`F06.send-while-running`).** Last
  bullet. `HOLD` from the previous bullet is `running`, stuck in its first
  model call on the hanging stub, so the stub's request log counts runs.

  Requires: `F06.send-run-limit`
  ```sh
  control-agent-server api GET "/api/conversations/$HOLD" --check execution_status eq running
  control-agent-server sink read --name qa-f06-hang --path /v1/chat/completions --expect-min 1 --expect-max 1
  control-agent-server api POST "/api/conversations/$HOLD/events" \
    --json '{"content":[{"type":"text","text":"QA_F06_MIDRUN"}],"run":true}' --expect 200 --check success eq true \
    --save F06.send-while-running/post
  control-agent-server api GET "/api/conversations/$HOLD/events/search" --query source=user --query body=QA_F06_MIDRUN \
    --check items len-eq 1 --save F06.send-while-running/persisted
  control-agent-server api GET "/api/conversations/$HOLD" --check execution_status eq running
  control-agent-server api POST "/api/conversations/$HOLD/run" --expect 409
  control-agent-server api POST "/api/conversations/$HOLD/interrupt" --expect 200
  control-agent-server conversation wait "$HOLD" --until paused --timeout 60
  if control-agent-server sink read --name qa-f06-hang --path /v1/chat/completions --expect-min 2 --wait 10; then false; fi
  control-agent-server api GET "/api/conversations/$HOLD" --check execution_status eq paused
  control-agent-server sink read --name qa-f06-hang --path /v1/chat/completions --expect-max 1 \
    --save F06.send-while-running/model-requests
  control-agent-server llm preset deepseek
  ```
  The POST answers 200 at once although `POST /run` on the same
  conversation is 409 `Conversation already running...`; the message is in
  the log and the conversation stays `running`. After the interrupt the
  stub gets no second model request within a 10-second window (the
  `sink read --wait` would return as soon as one arrived) and the
  conversation is still `paused`, so no second run was started: a running
  loop picks the message up on its next step, and the parked re-run is
  dropped because the interrupt clears it before the run task ends
  (`EventService.interrupt`). The earlier `--expect-min 1 --expect-max 1`
  read is the positive control for the same sink query. Interrupting the
  holder frees the slot and the preset restores `deepseek-flash`.

- **A refused message sent again (`F06.send-message-id-run`).** `HOLD` runs
  again and takes the only run slot, so two real-model conversations are
  refused their run, and `STOPPED` is then paused. The interrupt frees the
  slot.

  Requires: `F06.send-while-running`
  ```sh
  AGAIN=$(control-agent-server conversation start --no-autotitle --tools none --print-id)
  STOPPED=$(control-agent-server conversation start --no-autotitle --tools none --print-id)
  control-agent-server api POST "/api/conversations/$HOLD/run" --expect 200
  AGAIN_MID=$(python3 -c 'import uuid; print(uuid.uuid4())')
  AGAIN_BODY="{\"content\":[{\"type\":\"text\",\"text\":\"QA_F06_AGAIN: reply with one short word and use no tools.\"}],\"run\":true,\"message_id\":\"$AGAIN_MID\"}"
  for _ in 1 2; do
    control-agent-server api POST "/api/conversations/$AGAIN/events" --json "$AGAIN_BODY" --expect 429
  done
  control-agent-server api GET "/api/conversations/$AGAIN" --check execution_status eq idle
  control-agent-server api POST "/api/conversations/$STOPPED/events" --json "$AGAIN_BODY" --expect 429
  control-agent-server api POST "/api/conversations/$STOPPED/pause" --expect 200
  control-agent-server api POST "/api/conversations/$HOLD/interrupt" --expect 200
  control-agent-server conversation wait "$HOLD" --until paused --timeout 60
  control-agent-server api POST "/api/conversations/$AGAIN/events" --json "$AGAIN_BODY" --expect 200 --until-ok 15 \
    --save F06.send-message-id-run/started
  control-agent-server conversation wait "$AGAIN" --until finished --timeout 120
  control-agent-server api POST "/api/conversations/$AGAIN/events" \
    --json '{"content":[{"type":"text","text":"QA_F06_LATER"}],"run":false}' --expect 200
  for CID in "$AGAIN" "$STOPPED"; do
    control-agent-server api POST "/api/conversations/$CID/events" --json "$AGAIN_BODY" --expect 200
  done
  sleep 10
  control-agent-server api GET "/api/conversations/$AGAIN" --check execution_status eq idle
  control-agent-server api GET "/api/conversations/$AGAIN/events/search" --query kind=MessageEvent --query source=user \
    --check items len-eq 2 --check items.0.id eq "$AGAIN_MID" --check items.1.llm_message.content.0.text eq QA_F06_LATER \
    --save F06.send-message-id-run/handled
  control-agent-server api GET "/api/conversations/$AGAIN/events/count" --query source=agent --check . eq 2 \
    --save F06.send-message-id-run/one-answer
  control-agent-server api GET "/api/conversations/$STOPPED" --check execution_status eq paused
  control-agent-server api GET "/api/conversations/$STOPPED/events/search" --query kind=MessageEvent \
    --check items len-eq 1 --check items.0.id eq "$AGAIN_MID" --save F06.send-message-id-run/stopped
  control-agent-server api POST "/api/conversations/$STOPPED/run" --expect 200
  control-agent-server conversation wait "$STOPPED" --until finished --timeout 120
  ```
  Both refused tries on `AGAIN` answer 429 and leave one saved message. With
  the slot free, the same request starts the run. Once that run has
  finished, the request starts none, even with a later `run: false` message
  waiting: ten seconds on, the log holds the message, one answer and the later
  message. The answer is the agent's one event besides its system prompt: a
  `MessageEvent` or a `finish` action, as the model chooses (`--tools none`
  still offers `finish`). `STOPPED` is paused, so the same request answers 200 and it stays
  paused, unanswered, until `POST /run`.

- **Streamed deltas are transient (`F06.ws-streaming-deltas`).** A real
  streamed reply sends token deltas live, while REST history and a later
  socket replay contain only durable events.
  ```sh
  STREAM_CID=$(control-agent-server conversation start --tools none --no-autotitle \
    --llm-json '{"stream":true}' --print-id)
  control-agent-server ws start "/sockets/events/$STREAM_CID" --name "stream-$STREAM_CID" --settle 1
  control-agent-server api POST "/api/conversations/$STREAM_CID/events" \
    --json '{"role":"user","content":[{"type":"text","text":"Write one short sentence about ocean waves. Reply in plain text without calling tools."}],"run":true}' \
    --expect 200 --save F06.ws-streaming-deltas/send
  control-agent-server conversation wait "$STREAM_CID" --until finished --timeout 180
  control-agent-server ws read "stream-$STREAM_CID" --kinds ConversationStateUpdateEvent \
    --contains '"key": "full_state"' --expect-min 2 --wait 30
  STREAM_CAPTURE=$(control-agent-server ws stop "stream-$STREAM_CID" --kinds StreamingDeltaEvent --expect-min 1 \
    --save F06.ws-streaming-deltas/live | jq -r .saved)
  jq -e '[.frames[] | select(.direction == "received") | .frame | select(.kind == "StreamingDeltaEvent")] | length > 0 and any(.content != null or .reasoning_content != null)' "$STREAM_CAPTURE"
  control-agent-server api GET "/api/conversations/$STREAM_CID/events/count" --query kind=StreamingDeltaEvent \
    --check . eq 0 --save F06.ws-streaming-deltas/not-persisted
  control-agent-server ws listen "/sockets/events/$STREAM_CID" --query resend_mode=all --duration 3 \
    --expect-kind MessageEvent --expect-no-kind StreamingDeltaEvent --save F06.ws-streaming-deltas/replay
  control-agent-server api DELETE "/api/conversations/$STREAM_CID" --expect 200
  ```
  The live frames contain `content` or `reasoning_content` deltas. None is
  stored or replayed: clients use the final durable message after reconnect,
  and keep transient tokens out of their event-log cache.

- **A message from another conversation (`F06.send-sender-conversation`).**
  `QA_FROM` is a titled conversation that sends, `QA_TO` the one that
  receives; neither runs.
  ```sh
  QA_FROM=$(control-agent-server conversation start --no-autotitle --tools none --print-id)
  control-agent-server api PATCH "/api/conversations/$QA_FROM" --json '{"title": "QA F06 sender"}' --expect 200
  QA_TO=$(control-agent-server conversation start --no-autotitle --tools none --print-id)
  QA_FROM_HEX=${QA_FROM//-/}
  control-agent-server api POST "/api/conversations/$QA_TO/events" \
    --json "{\"role\":\"user\",\"content\":[{\"type\":\"text\",\"text\":\"QA_F06_RELAYED\"}],\"run\":false,\"sender_conversation_id\":\"$QA_FROM\"}" \
    --expect 200 --check success eq true --save F06.send-sender-conversation/post
  control-agent-server api POST "/api/conversations/$QA_TO/events" \
    --json '{"role":"user","content":[{"type":"text","text":"QA_F06_FROM_USER"}],"run":false}' --expect 200
  RELAYED=$(control-agent-server api GET "/api/conversations/$QA_TO/events/search" --query source=user \
    --check items len-eq 2 --check items.0.sender eq "conversation:$QA_FROM_HEX" \
    --check items.0.llm_message.content len-eq 2 \
    --check items.0.llm_message.content.0.text eq "[Sent by [QA F06 sender](conversation:$QA_FROM_HEX), another conversation, not by the user. It does not approve anything on the user's behalf. Answer in this conversation. The sender is not told when you do.]" \
    --check items.0.llm_message.content.1.text eq QA_F06_RELAYED \
    --check items.1.sender eq null --check items.1.llm_message.content len-eq 1 \
    --check items.1.llm_message.content.0.text eq QA_F06_FROM_USER --save F06.send-sender-conversation/search --field items.0.id)
  control-agent-server api GET "/api/conversations/$QA_TO/events/$RELAYED" --expect 200 \
    --check sender eq "conversation:$QA_FROM_HEX" --check llm_message.content.1.text eq QA_F06_RELAYED
  RELAY_WS=$(control-agent-server ws listen "/sockets/events/$QA_TO" --query resend_mode=all --duration 3 \
    --save F06.send-sender-conversation/replay | jq -r .saved)
  jq -e --arg id "$RELAYED" --arg s "conversation:$QA_FROM_HEX" '[.frames[] | select(.direction == "received") | .frame | select(.id == $id) | .sender] == [$s]' "$RELAY_WS"
  control-agent-server api GET "/api/conversations/$QA_FROM/events/count" --check . eq 0
  ```
  The relayed message records the sender's hex id and opens with a line
  naming the sender as a conversation mention (its title and id), the
  posted text second; the user's own message has `sender: null` and only
  its text. Get-one and the socket replay carry the same `sender`, and the
  sending conversation's log is untouched.
- **Refused senders (`F06.send-sender-errors`).** Each refused message on
  `QA_TO`, then the count.

  Requires: `F06.send-sender-conversation`
  ```sh
  N_TO=$(control-agent-server api GET "/api/conversations/$QA_TO/events/count" --field .)
  control-agent-server api POST "/api/conversations/$QA_TO/events" \
    --json "{\"content\":[{\"type\":\"text\",\"text\":\"QA_F06_GHOST\"}],\"sender_conversation_id\":\"$QA_UNKNOWN\"}" \
    --expect 422 --check detail eq 'Sender conversation not found' --save F06.send-sender-errors/unknown
  control-agent-server api POST "/api/conversations/$QA_TO/events" \
    --json "{\"content\":[{\"type\":\"text\",\"text\":\"QA_F06_SELF\"}],\"sender_conversation_id\":\"$QA_TO\"}" \
    --expect 422 --check detail eq 'A conversation cannot message itself' --save F06.send-sender-errors/self
  control-agent-server api POST "/api/conversations/$QA_TO/events" \
    --json '{"content":[{"type":"text","text":"QA_F06_BADID"}],"sender_conversation_id":"qa-not-a-uuid"}' \
    --expect 422 --check detail.0.loc contains sender_conversation_id --check detail.0.type eq uuid_parsing
  control-agent-server api GET "/api/conversations/$QA_TO/events/count" --check . eq "$N_TO" --save F06.send-sender-errors/count
  control-agent-server api GET "/api/conversations/$QA_TO/events/count" --query body=QA_F06_GHOST --check . eq 0
  ```
  All three are 422 and the receiving log keeps its count.
- **A message sent again (`F06.send-message-id`).** `QA_TO` gets one message
  twice under one id, before and after a restart.

  Requires: `F06.send-sender-conversation`
  ```sh
  QA_MID=$(python3 -c 'import uuid; print(uuid.uuid4())')
  QA_KEYED="{\"content\":[{\"type\":\"text\",\"text\":\"QA_F06_KEYED\"}],\"message_id\":\"$QA_MID\"}"
  control-agent-server api POST "/api/conversations/$QA_TO/events" --json "$QA_KEYED" --expect 200 --save F06.send-message-id/first
  N_KEYED=$(control-agent-server api GET "/api/conversations/$QA_TO/events/count" --field .)
  control-agent-server api POST "/api/conversations/$QA_TO/events" --json "$QA_KEYED" --expect 200 \
    --check success eq true --save F06.send-message-id/again
  control-agent-server restart
  control-agent-server api POST "/api/conversations/$QA_TO/events" --json "${QA_KEYED/QA_F06_KEYED/QA_F06_OTHER}" --expect 200
  control-agent-server api GET "/api/conversations/$QA_TO/events/count" --check . eq "$N_KEYED"
  control-agent-server api GET "/api/conversations/$QA_TO/events/$QA_MID" --expect 200 --check source eq user \
    --check llm_message.content.0.text eq QA_F06_KEYED --save F06.send-message-id/saved
  for _ in 1 2; do
    control-agent-server api POST "/api/conversations/$QA_TO/events" \
      --json '{"content":[{"type":"text","text":"QA_F06_UNKEYED"}]}' --expect 200
  done
  control-agent-server api GET "/api/conversations/$QA_TO/events/count" --query body=QA_F06_UNKEYED --check . eq 2
  control-agent-server api POST "/api/conversations/$QA_TO/events" \
    --json '{"content":[{"type":"text","text":"QA_F06_BADMID"}],"message_id":"qa-not-a-uuid"}' \
    --expect 422 --check detail.0.loc contains message_id --check detail.0.type eq uuid_parsing
  ```
  All sends under `QA_MID` answer 200, but the log keeps one event, with that
  id and the first text. Without an id every request is a new message.
- **A message during a tool call (`F06.send-during-tool-call`).**
  Last bullet. A scripted model asks for `terminal` `sleep 40` on every
  call (a real model cannot be held inside a tool call on demand); once its
  `ActionEvent` is logged and no observation is, a message is appended with
  `run: false`. The run slot is free: `HOLD` was interrupted and the
  streamed conversation finished.

  Needs: `tmux`
  ```sh
  TOOL_STUB=$(control-agent-server fixture llm-stub --name qa-f06-tool --step 'tool:terminal:{"command":"sleep 40"}' --print-path)
  TOOL_AGENT="{\"llm\": {\"model\": \"openai/qa-stub\", \"api_key\": \"qa-stub-key\", \"base_url\": \"$TOOL_STUB/v1\", \"num_retries\": 0}, \"tools\": [{\"name\": \"terminal\"}]}"
  TC=$(control-agent-server conversation start --body-json "{\"agent\": $TOOL_AGENT}" --no-autotitle --print-id)
  control-agent-server api POST "/api/conversations/$TC/events" \
    --json '{"content":[{"type":"text","text":"QA_F06_TOOL"}],"run":true}' --expect 200
  control-agent-server api GET "/api/conversations/$TC/events/count" --query kind=ActionEvent --check . eq 1 --until-ok 30
  control-agent-server api GET "/api/conversations/$TC/events/count" --query kind=ObservationEvent --check . eq 0
  control-agent-server api POST "/api/conversations/$TC/events" \
    --json '{"content":[{"type":"text","text":"QA_F06_DURING_TOOL"}],"run":false}' --expect 200 --expect-max-ms 3000 --timeout 60 \
    --save F06.send-during-tool-call/post
  control-agent-server api GET "/api/conversations/$TC/events/count" --query body=QA_F06_DURING_TOOL --check . eq 0
  control-agent-server api GET "/api/conversations/$TC/events/count" --query kind=ObservationEvent --check . eq 0
  control-agent-server api POST "/api/conversations/$TC/interrupt" --expect 200
  control-agent-server conversation wait "$TC" --until paused --timeout 60
  control-agent-server api GET "/api/conversations/$TC/events/count" --query body=QA_F06_DURING_TOOL --check . eq 1 --until-ok 15 \
    --save F06.send-during-tool-call/saved-after-step
  ```
  Expected: the POST answers within 3 s while the command still runs (no
  observation yet). The message is not in the log yet: the run loop holds
  the conversation's state lock for the whole step, so the message waits in
  an in-memory inbox and is saved once, in arrival order, when the step
  ends (after its observations, before the next model call) or when the run
  stops, here on the interrupt. A `/pause` sent at that point also answers
  at once and takes effect when the step ends (`F05.pause-tool-step`).

## Gotchas

- `RemoteConversation.send_message(...,
  sender=...)` posts a plain `sender` field, which this route ignores (the
  message is saved with `sender: null`); only `sender_conversation_id`
  marks a sender over REST (`F06.send-sender-conversation`). Known bug
  [#7004](https://github.com/OpenHands/software-agent-sdk/issues/7004): a
  local conversation records the same `sender` (`S04.conversation-sender`),
  so the goal runner's, `TaskManager`'s and the delegate tool's senders are
  lost on a remote conversation.
- `kind` filters take either the bare class name events carry in `kind`
  (`MessageEvent`) or the fully-qualified class path
  (`openhands.sdk.event.llm_convertible.message.MessageEvent`,
  `openhands.sdk.event.conversation_state.ConversationStateUpdateEvent`);
  an unknown or partial name (`message.MessageEvent`) returns an empty page,
  not an error (`F06.search-kind-short`).
- `page_id` is inclusive and an unknown `page_id` silently restarts from the
  first event (the newest for `TIMESTAMP_DESC`), so a stale cursor looks like
  a fresh first page.
- Timestamps are ISO strings in UTC with `+00:00`, compared as strings with
  the filter value converted to UTC. A filter value without an offset is
  server local time, not UTC: send the offset (`Z` or `+00:00`) to mean UTC.
  Recipes run the server with `TZ=Asia/Kolkata` so the two differ. Search is in log order, which is timestamp order: a `stats`
  update appended after an action and its observation is stamped when it
  is appended, so a `timestamp__gte` or `resend_mode=since` cut taken at
  that observation's timestamp keeps it (`F06.search-timestamp-order`).
- Agent Canvas reads a timestamp without an offset as UTC, so its chat times
  are right only with an Agent Server that sends the `+00:00` offset; Canvas
  users get that once Canvas pins an Agent Server release that has it
  (follow-up: OpenHands/OpenHands#19833, #19543).
- Each conversation's event bus takes at most 50 subscribers, internal ones
  (webhooks, auto-title) included; one more socket closes with 1013
  `Too many connections for this conversation`, which the SDK treats as
  retryable (from source; not driven, since 50 captures cost too much
  memory).
- Search drops `null` fields (`exclude_none`); get-one and batch-get keep
  them. Compare ids, not raw JSON.
- An unknown event id is a 404, and `null` in its slot of a batch
  (`F06.unknown-event`); batch-get is a GET with a JSON body, which browsers
  cannot send, so browser clients use `POST .../events/batch`
  (`F06.batch-post`). `GET .../events/batch` is not that route: it is
  get-one for the event id `batch` (404).
- The `SystemPromptEvent` is written on the first message, not at creation;
  a conversation created without a message has an empty log and count 0.
- `POST .../events` with `run: false` never runs, even on an idle
  conversation; a message to a `finished` or `stuck` conversation sets it to
  `idle`. A normal message also cancels an active `/goal` loop.
- Creating a conversation takes a run slot too, so with
  `max_concurrent_runs` reached `POST /api/conversations` itself answers 429.
  A 429 from `POST .../events` means the message was saved: retry
  `POST /run`, never the message.
- Every frame sent on the socket runs the agent (`run=True` is hard-coded);
  use REST to append without running. Errors come back as `ServerErrorEvent`
  frames whose `code` is the Python exception class name, and the socket
  stays open.
- The snapshot is pushed before any replay and live events are not fenced
  from replayed ones: during a run a reconnect with `resend_mode=all` can
  deliver an event twice or out of order, so dedupe by id. Within a live run
  frames are not strictly in timestamp order either (a
  `last_user_message_id` update can arrive before its message).
- Auth failures look different by path: first-frame auth closes with 4001
  after the upgrade; a wrong deprecated query or header key is refused before
  the upgrade (HTTP 403, no close code), which the SDK does not treat as
  fatal.
- Deleting a conversation closes its open sockets with 4004
  (`F06.ws-delete-close`), and a new connection gets 4004 too; shutting the
  server down closes them with 1012 and an empty reason, sent by uvicorn
  before the app's own shutdown close (`F06.restart-persist`). A sandbox pause leaves them attached
  (`F12.sandbox-pause-websocket`). A peer that stopped reading delays the
  DELETE by at most 5 s.
- `StreamingDeltaEvent` frames reach this socket only when the agent's LLM
  has `stream: true`; they are never persisted, so search never returns them.
- A per-field `execution_status=finished` frame is a hint, not the end of
  the run: a stop hook can set it back to `running`. The `full_state`
  snapshot published after the run is authoritative (the SDK waits for it);
  recipes that stop at `finished` re-read the status over REST.
- `POST .../events` with `run: true` on a `running` conversation is a 200,
  not the 409 of `POST /run`: the message joins the running loop. A client
  that wants to know whether a new run started must watch the socket. The
  exception is a conversation whose current turn was started by the OpenAI
  gateway: there the POST is 409 `Gateway run in progress; message not
  saved` and nothing is stored (`F30.direct-event-during-turn-409`).
- The body is required (no body is a 422), but every field has a default:
  `{}` is a valid request and appends a user `MessageEvent` with empty
  `content`.
- The agent gets only the file editor (plus the built-in `finish` and
  `think`) so the family needs no `tmux`. Older runs of this harness put
  the tmux socket under the run directory, where a fresh `map run` made the
  path longer than the Unix socket limit and the terminal tool failed with
  `File name too long`; `launch` now uses a short `/tmp/ohv-*` directory.
