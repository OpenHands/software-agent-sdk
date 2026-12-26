# Conversation lifecycle and catalog

How an agent or its host creates conversations and finds them again: start a
conversation from the saved settings, a stored Agent Profile or an inline
agent (optionally with a client-chosen id, a parent, a git worktree,
start-time secrets and observability headers), read one, several or a page of
them, count them by status, rename and retag them, read the agent's final
answer, archive and unarchive them (history kept, hidden from the default
listing, runtime released), and delete them while keeping the workspace. The catalog survives a
server restart. Running, pausing and run capacity (429) live in the run family;
the events socket and event search live in the events family.

Source: `openhands-agent-server/openhands/agent_server/conversation_router.py`, `openhands-agent-server/openhands/agent_server/conversation_service.py`, `openhands-agent-server/openhands/agent_server/models.py`, `openhands-agent-server/openhands/agent_server/launch.py`, `openhands-sdk/openhands/sdk/conversation/request.py`, `openhands-sdk/openhands/sdk/conversation/response_utils.py`, `openhands-sdk/openhands/sdk/conversation/types.py`, `openhands-agent-server/openhands/agent_server/title_executor.py`

Needs: `llm`, `git`

Routes: `GET /api/conversations/search`, `GET /api/conversations/count`,
`GET /api/conversations/{conversation_id}`,
`GET /api/conversations/{conversation_id}/agent_final_response`,
`POST /api/conversations/{conversation_id}/children`,
`GET /api/conversations`, `POST /api/conversations`,
`DELETE /api/conversations/{conversation_id}`,
`PATCH /api/conversations/{conversation_id}`,
`POST /api/conversations/{conversation_id}/archive`,
`POST /api/conversations/{conversation_id}/unarchive`

## Sub-features

- `F04.create-settings`: a create from the saved settings (`agent_settings` plus `secrets_encrypted`, the Agent Canvas path) returns 201 `idle`, adds one to the count, and persists the agent only in `base_state.json`, never in `meta.json`.
- `F04.create-inline-agent`: an inline `agent` without `kind` is accepted as `Agent`; the API key is never echoed back and the response trims inline skills.
- `F04.create-agent-profile`: `agent_profile_id` resolves a stored Agent Profile and its LLM profile and records `launched_agent_profile`.
- `F04.create-validation`: a missing agent source, two agent sources, a missing workspace, a bad tag key, `max_iterations` 0 and invalid `agent_settings` are 422; an unknown `agent_profile_id` is 404; a profile with a dangling LLM reference is 422 `unresolved_profile_references`; no key is 401; nothing is created.
- `F04.create-validation-redaction`: a 422 caused by a wrongly typed field next to the LLM key (in an inline `agent.llm` and in `agent_settings.llm`) never contains the posted key; where the error echoes the enclosing object, the key reads `<redacted>`.
- `F04.create-idempotent`: re-posting an existing client `conversation_id` returns 200 with the same conversation, creates nothing and does not resend the initial message.
- `F04.create-initial-message-run-false`: an `initial_message` with `"run": false` is recorded without starting a run (the same body with `"run": true` runs).
- `F04.create-initial-sender`: an `initial_message` with `sender_conversation_id` naming another conversation saves the first user message with `sender: "conversation:<sender id hex>"` and a first text part naming the sender (`[Sent by [<title>](conversation:<hex>), another conversation, not by the user. ...]`); an unknown sender or the new conversation's own id is 422 and creates nothing.
- `F04.create-initial-message-id`: an `initial_message` with a sender-chosen `message_id` (a UUID) saves the first user `MessageEvent` under that id, so `GET .../events/{message_id}` returns it; a non-UUID `message_id` is 422 at `initial_message.message_id` and creates nothing.
- `F04.create-parent`: `parent_conversation_id` links a child that the parent lists in `sub_conversation_ids`; an unknown parent, a different workspace and a self-parent are 422.
- `F04.create-worktree`: `worktree: true` inside a git repository moves the conversation into its own worktree on branch `openhands/<id>`.
- `F04.create-observability`: the `X-OpenHands-Observability-*` headers are validated (422 for non-object metadata) and stored in `meta.json`.
- `F04.create-observability-precedence`: body `observability_span_name`, `observability_tags` and `observability_parent_span_context` win over their headers, header metadata merges under the body's (body keys win), the parent-span header applies when the body has none, and an over-long or malformed span-name header, non-scalar header metadata and an empty body tag are 422.
- `F04.create-secrets`: start-time `StaticSecret` values appear masked in the create response and are encrypted at rest.
- `F04.create-secrets-get`: a start-time secret is listed by `GET /api/conversations/{id}` right after the create.
- `F04.create-secrets-plain`: a plain-string secret value in the create body is rejected with 422, never a 500.
- `F04.run-real`: an initial message runs on DeepSeek flash to `finished`; the events socket replays the run, the final response is non-empty and autotitle names the conversation.
- `F04.final-response`: `agent_final_response` is empty before the agent answers, carries the exact `finish` message afterwards, and is 404 for an unknown id.
- `F04.title-llm-profile`: with `title_llm_profile` naming a saved LLM profile, autotitle calls that profile and not the agent's LLM; an unknown profile name falls back to the agent's LLM and never fails the create.
- `F04.title-nonblocking`: create answers promptly while the title model hangs; the title lands when the model answers, and a manual title set meanwhile is kept.
- `F04.title-prompt`: a create-time `prompt` replaces the default title request: `{max_length}` and `{conversation_content}` in the template expand to the length limit (50) and the first user message, and the message is placed exactly as written. Same promise: `S04.title-prompt`.
- `F04.title-usage`: an autotitle call made on the agent's own LLM (no `title_llm_profile`) leaves the agent usage entry's context fields alone: the last `stats` state update after the first turn still carries the turn's `per_turn_token`.
- `F04.get`: `GET /api/conversations/{id}` returns `runtime_info`, trims skills unless `include_skills=true`, accepts the 32-hex id form, and answers 404, 422 and 401.
- `F04.get-run-active`: `GET /api/conversations/{id}` and the batch get carry `run_active`: `false` for an idle conversation and for one whose run finished, `true` while a run is in flight (a model call that hangs); search leaves it `null`.
- `F04.batch-get`: `GET /api/conversations?ids=..` returns a list aligned with the ids, `null` for unknown ones, and 422 without or with malformed ids.
- `F04.batch-get-limit`: 100 ids in one batch are refused with a client error, not a 500.
- `F04.search-page`: `limit` and `next_page_id` page newest first by default; `sort_order=CREATED_AT` reverses it; skills are trimmed unless `include_skills=true`; every page carries a `broken_items` list, empty on a healthy store; bad limits and sort orders are 422.
- `F04.search-filter`: `status` filters search and count consistently; an unknown status is 422.
- `F04.count`: `GET /api/conversations/count` equals the number of conversations search lists (`items` plus `broken_items`).
- `F04.search-at-scale`: with 2,000 conversations, search pages through every one exactly once in both orders, count is 2,000, the last page answers within 4× the first page's p95 (first page under 2 s), 50 listings grow the server's RSS by under 300 MB, and all 2,000 are listed again after a restart.
- `F04.patch-title`: PATCH `title` is stripped, stored in `meta.json`, bumps `updated_at` and moves the conversation to the top of `UPDATED_AT_DESC`.
- `F04.patch-tags`: PATCH `tags` replaces the whole map in `meta.json` and `base_state.json` and pushes a `tags` state update on the events socket.
- `F04.patch-tags-while-running`: while a run holds the conversation's state for a tool step, a tags PATCH waits for it, but GET, the batch get and search already show the new tags (from `meta.json`) although `base_state.json` still has the old ones; once the step ends the PATCH answers 200 and both files agree.
- `F04.patch-errors`: an empty or 201-character title, a bad tag key and a malformed id are 422; no key is 401; the stored values are untouched.
- `F04.patch-whitespace-title`: a whitespace-only title is rejected instead of erasing the stored title.
- `F04.patch-unknown-id`: PATCH on an unknown id answers the 404 the OpenAPI document declares, not 200 `{"success": false}`.
- `F04.delete`: DELETE closes the conversation's open sockets with 4004, stops a running conversation, removes its state, keeps the workspace, removes a worktree conversation's worktree but keeps its branch, orphans children, and later reads are 404 (socket close 4004); a malformed id is 422 and no key is 401.
- `F04.delete-unknown-id`: DELETE on an unknown or already deleted id answers the 404 the OpenAPI document declares, not 400.
- `F04.restart-persist`: after a restart the catalog, statuses, titles, tags, final responses and event replay are unchanged, and deleted conversations stay deleted.
- `F04.read-no-hydrate`: after a restart, GET, the batch get, search and count read a cold conversation without loading it (no `owner_lease.json`), while `agent_final_response` loads it and claims the lease.
- `F04.archive`: `POST .../archive` answers 200 with the `ConversationInfo` and a set `archived_at`, stored in `meta.json`; the conversation leaves the default search and count and is listed by `archived=true` (also combined with `status`), GET and the batch get still return it, a repeated archive keeps the first `archived_at`; an unknown id is 404, a malformed id and a non-boolean `archived` 422, no key 401.
- `F04.archive-running`: archiving a running conversation pauses and interrupts it (an open events socket receives `PauseEvent` and `InterruptEvent`), leaves it `paused` and releases its `owner_lease.json`.
- `F04.archived-access`: an archived conversation's history stays readable (event search and count), while its runtime is refused: sending a message, `/run`, `/pause`, PATCH and `agent_final_response` are 404, a new events socket closes with 4004, and a create reusing its id is 409 `Conversation is archived; unarchive it before using its runtime`; DELETE still removes it for good.
- `F04.unarchive`: `POST .../unarchive` answers 200 with `archived_at` `null`, returns the conversation to the default search and count without starting anything (status and events unchanged), a repeat is 200 again and an unknown id 404; afterwards messages and runs work again.
- `F04.archive-restart`: `archived_at` survives a restart unchanged: the conversation stays out of the default listing, is listed and counted by `archived=true`, and a create reusing its id is still 409.
- `F04.archive-docker`: in Docker runtime mode, archive stops the conversation's container (runtime `missing`, history readable) and refuses proxied routes, reprovision and a create reusing the id with 409 until unarchived; unarchive provisions nothing (runtime stays `missing`) and a later reprovision brings the runtime back.

- `F04.child-start`: `POST .../children` starts a real-model task with fresh history, inherited configuration and a parent link, using a shared directory, an isolated git worktree, or the shared fallback for a non-git workspace.
- `F04.child-unborn`: the default child launch succeeds in a fresh workspace whose automatically initialized git repository has no commit.
- `F04.child-errors`: missing or invalid child-launch fields are 422, an unknown parent is 404 and no key is 401; rejected launches create no child.
- `F04.child-capacity`: a full run-capacity limit rejects a child launch with 429 before creating a conversation or worktree.
- `F04.child-task-sender`: the task a child receives is its only user message, with the task text unchanged and `sender: "conversation:<parent id hex>"`, so it reads as sent by the parent, not typed by the user.

## How to get to it (agent POV)

- REST: `POST /api/conversations` (body `StartConversationRequest`: `workspace`,
  exactly one of `agent_settings`, `agent_profile_id` or `agent`, and optional
  `conversation_id`, `parent_conversation_id`, `initial_message`, `worktree`,
  `secrets`, `secrets_encrypted`, `tags`, `max_iterations`, `autotitle`,
  `title_llm_profile`, `prompt` (the title request template),
  `confirmation_policy`, `plugins`, `client_tools`,
  `observability_span_name`, `observability_tags`, `observability_metadata`,
  `observability_parent_span_context`, ...; `initial_message` takes the
  message fields plus an optional `sender_conversation_id` and `message_id`
  (a UUID that becomes the saved first message's event id); query
  `include_skills`; headers
  `X-OpenHands-Observability-Span-Name`, `-Tags`, `-Metadata`,
  `-Parent-Span-Context`, which fill in the body fields the request leaves
  unset, while header metadata merges under the body's). 201 for a new
  conversation, 200 for an existing `conversation_id`. `title_llm_profile`
  names an LLM profile saved through `POST /api/profiles/{name}` (the LLM
  profiles family; `llm set` here).
- REST reads: `GET /api/conversations/{conversation_id}`,
  `GET /api/conversations?ids=..&ids=..` (fewer than 100),
  `GET /api/conversations/search` (`page_id`, `limit` 1..100, `status`,
  `sort_order`, `include_skills`; a `ConversationPage` of `items`,
  `next_page_id` and `broken_items`), `GET /api/conversations/count` (`status`),
  `GET /api/conversations/{conversation_id}/agent_final_response`. The
  single and batch reads carry `run_active` (`true` while a run is being
  started or is still active, `false` when none is, `null` when unknown);
  the SDK's blocking `run()` reads it to tell a settled confirmation wait
  from one a run is still producing (F33).
- REST writes: `PATCH /api/conversations/{conversation_id}` (`title`, `tags`),
  `DELETE /api/conversations/{conversation_id}`.
- REST archive: `POST /api/conversations/{conversation_id}/archive` and
  `/unarchive` (no body; both answer the `ConversationInfo` with
  `runtime_info` and `archived_at`), and the `archived` query flag (boolean,
  default `false`) on `GET /api/conversations/search` and `/count`, which
  select disjoint partitions: a client that needs every conversation lists
  both. `ConversationInfo.archived_at` is `null` unless archived.
- WebSocket (owned by the events family, used here as a second view):
  `/sockets/events/{conversation_id}` replays the initial message and run,
  pushes `ConversationStateUpdateEvent` key `tags` on PATCH, closes an open
  socket with 4004 when its conversation is deleted, and closes with 4004 for
  a deleted id.
- SDK: `RemoteConversation(agent=..., workspace=RemoteWorkspace(...))` posts
  the create (and re-attaches with `conversation_id`), reads state with
  `GET /api/conversations/{id}`, `set_title()` sends the PATCH, and `close()`
  with `delete_on_close=True` sends the DELETE
  (`openhands-sdk/openhands/sdk/conversation/impl/remote_conversation.py`).
  The SDK has no archive call or `archived` filter.
- TypeScript client (`clients/typescript/src/client/conversation-client.ts`):
  `createConversation` (retries once with the same `conversation_id` when the
  server advertises `idempotent_conversation_create_v1`),
  `searchConversations`, `countConversations`, `getConversations`,
  `getConversation`, `getAgentFinalResponse`, `updateConversation`,
  `deleteConversation`, `archiveConversation`, `unarchiveConversation`
  (`countConversations` and `searchConversations` take `archived`;
  `F34.conversation-archive`); `ConversationManager` wraps them
  (`getAllConversations` pages through search). The page type carries
  `broken_items?: BrokenConversationInfo[]`
  (`clients/typescript/src/models/conversation.ts`).
- Agent Canvas (context only): the new-conversation flow reads
  `GET /api/settings` with `X-Expose-Secrets: encrypted` and posts
  `agent_settings` with `secrets_encrypted: true` (what
  `conversation start` does); the sidebar uses search, count, title and tags;
  rename and delete use PATCH and DELETE.
- Recipes below use REST through `api`, the CLI's `conversation start` (the
  Agent Canvas create path), and the events socket through `ws`. Batch gets
  repeat the key (`api --query ids=A --query ids=B`); the 99- and 100-id
  batches go through a small `urllib` helper run by `exec`, so the recipe does
  not spell out 100 flags.

- REST: `POST /api/conversations/{conversation_id}/children` takes a `task`,
  optional `title` and `isolation` (`worktree` by default, or `shared`), and
  returns 201 with `conversation_id`, `parent_conversation_id`, status,
  title, workspace and actual isolation. The child inherits the parent's
  configuration and receives only the new task, not the parent's history.
  A worktree starts from the repository's default branch; a non-git workspace
  falls back to sharing. This route is also the default launcher for the
  `start_child_conversation` tool (F27), introduced by PR #5126.

## Driving it with control-agent-server

Preconditions:

- A baseline run is live and exported (`launch --new`), `doctor` is ok, and
  `$DEEPSEEK_API_KEY` (or the proxy's `$LLM_BASE_URL` and `$LLM_API_KEY`) is
  set; the block below saves the DeepSeek profiles and keeps the active
  model in `$MODEL`, which differs through the proxy.
- `git` is installed (worktree fixture). No `tmux` or browser is needed: every
  agent here has `tools: []` (`--tools none`), which keeps only the built-in
  `finish` and `think` tools.
- The block below creates, in order: the workspace `$W`, an unknown id
  `$NOPE`, an offline inline agent `$OFFLINE_AGENT` (unreachable `base_url`,
  never contacted because those conversations never run, with one inline
  skill), an `llm-stub` that always calls `finish` with `QA_F04_DONE`
  (`$STUB_AGENT`), an `llm-stub` that hangs (`$HANG_AGENT`, for deleting a
  running conversation), two text-reply stubs for autotitle (`qa-f04-title`,
  saved as the LLM profile `qa-f04-title` without activating it, and
  `qa-f04-reply`, the agent `$REPLY_AGENT`), the directory `$RAW` for raw 422
  bodies, a git repository `$REPO`, and the batch helper
  `$F/qa-f04-batch.py` (repeated `ids` query keys; prints `QA_BATCH_OK` when
  the status and the aligned ids match). The stubs stand in for providers
  only where the recipe needs an exact reply or must see which provider was
  called; the real-model run is `F04.run-real`.

```sh
MODEL=$(control-agent-server llm preset deepseek --print-model)
F="$AGENT_SERVER_VERIFY_RUN/fixtures"
W="$F/qa-f04-ws"
mkdir -p "$W"
NOPE=$(python3 -c 'import uuid; print(uuid.uuid4())')
OFFLINE_AGENT='{"llm": {"model": "openai/qa-offline", "api_key": "qa-offline-key", "base_url": "http://127.0.0.1:9/v1", "num_retries": 0}, "tools": [], "agent_context": {"skills": [{"name": "qa-f04-skill", "content": "Answer briefly."}]}}'
STUB=$(control-agent-server fixture llm-stub --name qa-f04-stub --step 'tool:finish:{"message":"QA_F04_DONE"}' --print-path)
STUB_AGENT="{\"llm\": {\"model\": \"openai/qa-stub\", \"api_key\": \"qa-stub-key\", \"base_url\": \"$STUB/v1\", \"num_retries\": 0}, \"tools\": []}"
HANG=$(control-agent-server fixture llm-stub --name qa-f04-hang --step hang:300 --print-path)
HANG_AGENT="{\"llm\": {\"model\": \"openai/qa-stub\", \"api_key\": \"qa-stub-key\", \"base_url\": \"$HANG/v1\", \"num_retries\": 0}, \"tools\": []}"
TSTUB=$(control-agent-server fixture llm-stub --name qa-f04-title --step 'reply:QA F04 profile title' --print-path)
control-agent-server llm set --profile qa-f04-title --model openai/qa-title --base-url "$TSTUB/v1" --no-api-key --num-retries 0 --no-activate --no-validate
control-agent-server api GET /api/profiles --check active_profile eq deepseek-flash --quiet
RSTUB=$(control-agent-server fixture llm-stub --name qa-f04-reply --step 'reply:QA F04 agent title' --print-path)
REPLY_AGENT="{\"llm\": {\"model\": \"openai/qa-stub\", \"api_key\": \"qa-stub-key\", \"base_url\": \"$RSTUB/v1\", \"num_retries\": 0}, \"tools\": []}"
RAW="$F/qa-f04-422"
mkdir -p "$RAW"
REPO=$(control-agent-server fixture git-repo --name qa-f04-repo --print-path)
cat > "$F/qa-f04-batch.py" <<'EOF'
"""GET /api/conversations with repeated ids; prints QA_BATCH_OK on a match."""
import json, os, sys, urllib.error, urllib.parse, urllib.request

ids, statuses = sys.argv[1].split(","), {int(s) for s in sys.argv[2].split(",")}
want = sys.argv[3].split(",") if len(sys.argv) > 3 else None
query = urllib.parse.urlencode([("ids", i) for i in ids])
request = urllib.request.Request(
    f"{os.environ['AGENT_SERVER_URL']}/api/conversations?{query}",
    headers={"X-Session-API-Key": os.environ["SESSION_API_KEY"]},
)
try:
    with urllib.request.urlopen(request, timeout=60) as response:
        status, body = response.status, json.loads(response.read())
except urllib.error.HTTPError as error:
    status, body = error.code, json.loads(error.read() or b"null")
got = [item and item["id"] for item in body] if isinstance(body, list) else body
print(json.dumps({"sent": len(ids), "status": status, "body": got})[:1500])
ok = status in statuses and (want is None or got == [None if w == "null" else w for w in want])
print("QA_BATCH_OK" if ok else "QA_BATCH_MISMATCH")
sys.exit(0 if ok else 1)
EOF
```

- **Create from the saved settings (`F04.create-settings`).** The Agent Canvas
  path: `agent_settings` from `GET /api/settings` (encrypted) and no prompt.
  ```sh
  N1=$(control-agent-server api GET /api/conversations/count --field .)
  START=$(control-agent-server conversation start --tools none --no-autotitle --tag qa=f04 --workspace "$W" --save F04.create-settings/start)
  CID=$(python3 -c 'import json, sys; d = json.loads(sys.argv[1]); assert d["status"] == 201 and d["execution_status"] == "idle", d; print(d["id"])' "$START")
  control-agent-server api GET "/api/conversations/$CID" --expect 200 --check execution_status eq idle \
    --check agent.kind eq Agent --check agent.llm.model eq "$MODEL" --check agent.tools len-eq 0 \
    --check agent.llm.api_key ne "$DEEPSEEK_API_KEY" --check tags.qa eq f04 --check title missing \
    --check workspace.working_dir eq "$W" --save F04.create-settings/get
  control-agent-server api GET /api/conversations/count --check . eq $((N1 + 1))
  control-agent-server state cat "server/workspace/conversations/${CID//-/}/meta.json" --max-chars 200 \
    --check agent missing --check secrets_encrypted eq true --check autotitle eq false --check tags.qa eq f04
  control-agent-server state cat "server/workspace/conversations/${CID//-/}/base_state.json" --max-chars 200 \
    --check agent.llm.model eq "$MODEL" --check execution_status eq idle
  ```
  The create is 201 and `idle`, the count grows by one, `meta.json` has no
  `agent` and `base_state.json` holds it.
- **Inline agent (`F04.create-inline-agent`).** An `agent` payload without
  `kind`.
  ```sh
  IID=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT, \"autotitle\": false}" \
    --expect 201 --check agent.kind eq Agent --check agent.llm.model eq openai/qa-offline \
    --check agent.llm.api_key ne qa-offline-key --check execution_status eq idle \
    --check agent.agent_context.skills len-eq 0 \
    --check launched_agent_profile missing --save F04.create-inline-agent/start --field id)
  control-agent-server api GET "/api/conversations/$IID" --expect 200 --check agent.kind eq Agent \
    --check agent.llm.base_url eq http://127.0.0.1:9/v1 --check agent.llm.api_key ne qa-offline-key
  ```
  Both views say `kind` `Agent`; the API key comes back as `null`, and the
  create response trims the inline skill like every read (`F04.get` shows it
  is stored).
- **Stored Agent Profile (`F04.create-agent-profile`).** An Agent Profile that
  references the saved `deepseek-flash` LLM profile.
  ```sh
  control-agent-server api POST /api/agent-profiles/qa-f04-agent --json '{"llm_profile_ref": "deepseek-flash", "tools": []}' --expect 201
  PID=$(control-agent-server api GET /api/agent-profiles/qa-f04-agent --field profile.id)
  AID=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent_profile_id\": \"$PID\", \"autotitle\": false}" \
    --expect 201 --check launched_agent_profile.agent_profile_id eq "$PID" \
    --check agent.llm.model eq "$MODEL" --check agent.tools len-eq 0 \
    --save F04.create-agent-profile/start --field id)
  control-agent-server api GET "/api/conversations/$AID" --check launched_agent_profile.agent_profile_id eq "$PID" \
    --check launched_agent_profile.revision exists --check agent.llm.model eq "$MODEL"
  ```
  The conversation records the profile id and runs the profile's model.
- **Create validation (`F04.create-validation`).** Every bad request is
  refused and nothing is created.

  Requires: `F04.create-agent-profile`
  ```sh
  N2=$(control-agent-server api GET /api/conversations/count --field .)
  control-agent-server api POST /api/conversations --json "{\"workspace\": {\"working_dir\": \"$W\"}}" \
    --expect 422 --check detail.0.msg contains 'must be provided' --save F04.create-validation/no-agent-source
  control-agent-server api POST /api/conversations --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent_profile_id\": \"$PID\", \"agent_settings\": {}}" \
    --expect 422 --check detail.0.msg contains 'mutually exclusive'
  control-agent-server api POST /api/conversations --json "{\"agent\": $OFFLINE_AGENT}" --expect 422 --check detail.0.loc contains workspace
  control-agent-server api POST /api/conversations --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT, \"tags\": {\"Bad-Key\": \"x\"}}" \
    --expect 422 --check detail.0.msg contains 'lowercase alphanumeric'
  control-agent-server api POST /api/conversations --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT, \"max_iterations\": 0}" --expect 422
  control-agent-server api POST /api/conversations --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent_settings\": {\"agent_kind\": \"nope\"}}" --expect 422
  control-agent-server api POST /api/conversations --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent_profile_id\": \"$NOPE\"}" \
    --expect 404 --check detail contains 'not found'
  control-agent-server api POST /api/agent-profiles/qa-f04-dangling --json '{"llm_profile_ref": "qa-f04-missing", "tools": []}' --expect 201
  DANGLING=$(control-agent-server api GET /api/agent-profiles/qa-f04-dangling --field profile.id)
  control-agent-server api POST /api/conversations --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent_profile_id\": \"$DANGLING\"}" \
    --expect 422 --check detail.code eq unresolved_profile_references \
    --check detail.dangling_llm_profile_ref eq qa-f04-missing --save F04.create-validation/dangling-profile
  control-agent-server api DELETE /api/agent-profiles/qa-f04-dangling --expect 200
  control-agent-server api POST /api/conversations --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT}" --auth none --expect 401
  control-agent-server api GET /api/conversations/count --check . eq "$N2"
  ```
  All statuses match and the count is unchanged.
- **422 bodies keep the LLM key out (`F04.create-validation-redaction`).** A
  wrongly typed `num_retries` next to a sentinel key, once in an inline
  `agent.llm` and once in `agent_settings.llm`.

  Requires: `F04.create-validation`
  ```sh
  control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": {\"llm\": {\"model\": \"openai/qa\", \"api_key\": \"QA-F04-KEY-SIBLING\", \"num_retries\": \"many\"}, \"tools\": []}}" \
    --expect 422 --check detail.0.loc contains num_retries --raw-out "$RAW/agent-sibling.json" --save F04.create-validation-redaction/agent-sibling
  control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent_settings\": {\"llm\": {\"model\": \"openai/qa\", \"api_key\": \"QA-F04-KEY-SETTINGS\", \"num_retries\": \"many\"}}}" \
    --expect 422 --check detail.0.msg contains num_retries --check detail.0.input.agent_settings.llm.api_key eq '<redacted>' \
    --raw-out "$RAW/settings-sibling.json" --save F04.create-validation-redaction/settings-sibling
  test -s "$RAW/agent-sibling.json"
  test -s "$RAW/settings-sibling.json"
  if grep -l 'QA-F04-KEY' "$RAW/agent-sibling.json" "$RAW/settings-sibling.json"; then false; fi
  control-agent-server api GET /api/conversations/count --check . eq "$N2"
  ```
  Both are 422 naming `num_retries`; the inline-agent error carries only the
  bad value, and the `agent_settings` error echoes the whole body with
  `api_key` replaced by `<redacted>`. Neither raw body contains a sentinel.
- **Idempotent create with a client id (`F04.create-idempotent`).** The same
  body twice, with an initial message that the stub answers with `finish`.
  ```sh
  QID=$(python3 -c 'import uuid; print(uuid.uuid4())')
  QBODY="{\"conversation_id\": \"$QID\", \"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $STUB_AGENT, \"autotitle\": false, \"initial_message\": {\"role\": \"user\", \"content\": [{\"type\": \"text\", \"text\": \"Finish now.\"}]}}"
  N3=$(control-agent-server api GET /api/conversations/count --field .)
  control-agent-server api POST /api/conversations --json "$QBODY" --expect 201 --check id eq "$QID" --save F04.create-idempotent/first
  control-agent-server conversation wait "$QID" --until finished --timeout 60
  control-agent-server api POST /api/conversations --json "$QBODY" --expect 200 --check id eq "$QID" \
    --check execution_status eq finished --save F04.create-idempotent/second
  control-agent-server api GET /api/conversations/count --check . eq $((N3 + 1))
  control-agent-server api GET "/api/conversations/$QID/events/count" --query source=user --check . eq 1
  ```
  The second POST is 200 with the finished conversation, the count grew once,
  and there is still exactly one user event.
- **`initial_message.run: false` (`F04.create-initial-message-run-false`), known bug.**
  The same stub body twice, first with `"run": true` (the control: the stub
  finishes well inside the window), then with `"run": false`.
  ```sh
  YR=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $STUB_AGENT, \"autotitle\": false, \"initial_message\": {\"role\": \"user\", \"content\": [{\"type\": \"text\", \"text\": \"QA F04 run true.\"}], \"run\": true}}" \
    --expect 201 --field id)
  control-agent-server conversation wait "$YR" --until finished --timeout 15
  NR=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $STUB_AGENT, \"autotitle\": false, \"initial_message\": {\"role\": \"user\", \"content\": [{\"type\": \"text\", \"text\": \"QA F04 run false.\"}], \"run\": false}}" \
    --expect 201 --save F04.create-initial-message-run-false/start --field id)
  control-agent-server conversation events "$NR" --kinds MessageEvent --contains 'QA F04 run false.' --expect-count 1
  sleep 15; control-agent-server api GET "/api/conversations/$NR" --check execution_status eq idle --save F04.create-initial-message-run-false/get  # bug: response.body.execution_status matches '^(running|finished)$'
  control-agent-server conversation events "$NR" --kinds ActionEvent --expect-count 0
  ```
  Expected: the message is recorded and the conversation stays `idle` until
  a `run` (no agent action). Today it is `finished` within a second:
  `start_conversation` sends the initial message with `run=False` and then
  always calls `event_service.run()`, never reading `initial_message.run`
  (whose default is `false`). The fix may instead remove the field from the
  create schema; then rewrite this bullet.
- **Parent and child (`F04.create-parent`).** Links within one workspace.

  Requires: `F04.create-inline-agent`
  ```sh
  CHILD=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT, \"autotitle\": false, \"parent_conversation_id\": \"$IID\"}" \
    --expect 201 --check parent_conversation_id eq "$IID" --field id)
  control-agent-server api GET "/api/conversations/$IID" --check sub_conversation_ids contains "$CHILD" --save F04.create-parent/parent
  control-agent-server api POST /api/conversations --json "{\"workspace\": {\"working_dir\": \"$W/other\"}, \"agent\": $OFFLINE_AGENT, \"parent_conversation_id\": \"$IID\"}" \
    --expect 422 --check detail contains 'different workspace'
  control-agent-server api POST /api/conversations --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT, \"parent_conversation_id\": \"$NOPE\"}" \
    --expect 422 --check detail contains 'not found'
  control-agent-server api POST /api/conversations --json "{\"conversation_id\": \"$NOPE\", \"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT, \"parent_conversation_id\": \"$NOPE\"}" \
    --expect 422 --check detail contains 'own parent'
  ```
  The parent lists the child; the three invalid links are 422 with a reason.
- **Git worktree (`F04.create-worktree`).** `worktree: true` on a repository.
  ```sh
  WT=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$REPO\"}, \"agent\": $OFFLINE_AGENT, \"autotitle\": false, \"worktree\": true}" \
    --expect 201 --check workspace.working_dir ne "$REPO" --field id)
  control-agent-server api GET "/api/conversations/$WT" \
    --check workspace.working_dir eq "$AGENT_SERVER_VERIFY_RUN/worktrees/$WT/qa-f04-repo" --save F04.create-worktree/get
  test -n "$(git -C "$REPO" branch --list "openhands/$WT")"
  git -C "$REPO" worktree list | grep -q "$AGENT_SERVER_VERIFY_RUN/worktrees/$WT/qa-f04-repo"
  test "$(git -C "$AGENT_SERVER_VERIFY_RUN/worktrees/$WT/qa-f04-repo" rev-parse HEAD)" = "$(git -C "$REPO" rev-parse HEAD)"
  ```
  The conversation works in `<worktree root>/<id>/qa-f04-repo` on branch
  `openhands/<id>`, checked out at the repository's HEAD.
- **Observability headers (`F04.create-observability`).** Header metadata must
  be a JSON object.
  ```sh
  control-agent-server api POST /api/conversations --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT}" \
    --header 'X-OpenHands-Observability-Metadata: nope' --expect 422 --check detail contains 'must be a JSON object'
  OID=$(control-agent-server api POST /api/conversations --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT, \"autotitle\": false}" \
    --header 'X-OpenHands-Observability-Metadata: {"team": "qa"}' --header 'X-OpenHands-Observability-Tags: qa-f04, nightly' \
    --header 'X-OpenHands-Observability-Span-Name: qa-f04-span' --expect 201 --field id)
  control-agent-server state cat "server/workspace/conversations/${OID//-/}/meta.json" --max-chars 200 \
    --check observability_metadata.team eq qa --check observability_tags len-eq 2 \
    --check observability_tags contains qa-f04 --check observability_span_name eq qa-f04-span
  ```
  Non-JSON metadata is 422; valid headers land in `meta.json` (they are not
  part of `ConversationInfo`).
- **Body versus headers (`F04.create-observability-precedence`).** Every
  observability field set in both the body and a header, then the
  parent-span header alone, then invalid header and body values.
  ```sh
  N6=$(control-agent-server api GET /api/conversations/count --field .)
  OB=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT, \"autotitle\": false, \"observability_span_name\": \"qa-f04-body-span\", \"observability_tags\": [\"qa-body\"], \"observability_metadata\": {\"team\": \"body\", \"only_body\": \"b\"}, \"observability_parent_span_context\": \"qa-body-parent\"}" \
    --header 'X-OpenHands-Observability-Span-Name: qa-f04-header-span' --header 'X-OpenHands-Observability-Tags: qa-header' \
    --header 'X-OpenHands-Observability-Metadata: {"team": "header", "only_header": "h"}' \
    --header 'X-OpenHands-Observability-Parent-Span-Context: qa-header-parent' --expect 201 --field id)
  control-agent-server state cat "server/workspace/conversations/${OB//-/}/meta.json" --max-chars 200 \
    --check observability_span_name eq qa-f04-body-span --check observability_tags len-eq 1 --check observability_tags contains qa-body \
    --check observability_metadata.team eq body --check observability_metadata.only_body eq b --check observability_metadata.only_header eq h \
    --check observability_parent_span_context eq qa-body-parent
  OH=$(control-agent-server api POST /api/conversations --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT, \"autotitle\": false}" \
    --header 'X-OpenHands-Observability-Parent-Span-Context: qa-header-parent' --expect 201 --field id)
  control-agent-server state cat "server/workspace/conversations/${OH//-/}/meta.json" --max-chars 200 \
    --check observability_parent_span_context eq qa-header-parent --check observability_span_name eq conversation --check observability_tags len-eq 0
  LONGSPAN=$(python3 -c 'print("s" * 129)')
  control-agent-server api POST /api/conversations --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT}" \
    --header "X-OpenHands-Observability-Span-Name: $LONGSPAN" --expect 422 --check detail.0.msg contains 'maximum length of 128' --save F04.create-observability-precedence/long-span
  control-agent-server api POST /api/conversations --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT}" \
    --header 'X-OpenHands-Observability-Span-Name: qa f04!' --expect 422 --check detail.0.msg contains 'may only contain'
  control-agent-server api POST /api/conversations --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT}" \
    --header 'X-OpenHands-Observability-Metadata: {"nested": {"a": 1}}' --expect 422 --check detail.0.msg contains 'must be a scalar'
  control-agent-server api POST /api/conversations --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT, \"observability_tags\": [\"\"]}" \
    --expect 422 --check detail.0.msg contains 'non-empty strings'
  control-agent-server api GET /api/conversations/count --check . eq $((N6 + 2))
  ```
  With both set, `meta.json` keeps the body's span name, tags and parent span
  context, and the metadata holds `only_header` while `team` stays `body`. A
  parent-span header alone is stored (the span name defaults to
  `conversation`). The four invalid values are 422 and create nothing.
- **Start-time secrets (`F04.create-secrets`).** A `StaticSecret` in the
  create body.
  ```sh
  SECID=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT, \"autotitle\": false, \"secrets\": {\"QA_F04_TOKEN\": {\"kind\": \"StaticSecret\", \"value\": \"qa-f04-secret-value\"}}}" \
    --expect 201 --check secret_registry.secret_sources.QA_F04_TOKEN.kind eq StaticSecret \
    --check secret_registry.secret_sources.QA_F04_TOKEN.value ne qa-f04-secret-value --save F04.create-secrets/start --field id)
  control-agent-server state cat "server/workspace/conversations/${SECID//-/}/meta.json" --max-chars 200 \
    --check secrets.QA_F04_TOKEN.kind eq StaticSecret --not-contains qa-f04-secret-value
  control-agent-server state cat "server/workspace/conversations/${SECID//-/}/base_state.json" --max-chars 200 --not-contains qa-f04-secret-value
  ```
  The response lists the secret with its value masked; on disk it is
  encrypted.
- **Start-time secret visible to GET (`F04.create-secrets-get`), known bug.**
  Read the conversation created in the previous bullet.

  Requires: `F04.create-secrets`
  ```sh
  control-agent-server api GET "/api/conversations/$SECID" --expect 200 \
    --check secret_registry.secret_sources.QA_F04_TOKEN.kind eq StaticSecret --save F04.create-secrets-get/get  # bug: status eq 200 && response.body.secret_registry.secret_sources exists && checks.0.actual eq null
  ```
  Expected: the GET lists `QA_F04_TOKEN` like the create response did. Today
  it returns `{"secret_sources": {}}`: start-time secrets are applied to the
  live state in place without an autosave, and GET reads the
  `base_state.json` snapshot. The secret appears after the next state save (a
  tags PATCH, a message), so the runtime itself still has it.
- **Plain-string secret value (`F04.create-secrets-plain`).**
  `POST .../secrets` accepts `{"NAME": "value"}`, but the create body takes
  only secret objects, so a plain string there is refused with 422.
  ```sh
  control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT, \"autotitle\": false, \"secrets\": {\"QA_F04_PLAIN\": \"qa-f04-plain-value\"}}" \
    --expect 422 --check detail.0.type eq model_attributes_type --check detail.0.loc.2 eq QA_F04_PLAIN \
    --save F04.create-secrets-plain/start
  ```
  The answer is a standard 422 validation error on
  `secrets.QA_F04_PLAIN` (`model_attributes_type`), never a 500.
- **A real run (`F04.run-real`).** DeepSeek flash answers a one-line prompt;
  autotitle is on.
  ```sh
  RID=$(control-agent-server conversation start --tools none --workspace "$W/qa-real" \
    --prompt 'Reply with the single word: pong' --wait --until finished --timeout 300 --save F04.run-real/start --print-id)
  control-agent-server api GET "/api/conversations/$RID" --check execution_status eq finished \
    --check agent.llm.model eq "$MODEL" --check stats.usage_to_metrics.default.model_name exists --save F04.run-real/get
  control-agent-server ws listen "/sockets/events/$RID" --query resend_mode=all --until-kind ConversationStateUpdateEvent \
    --until key=execution_status --until value=finished --duration 20 --save F04.run-real/replay
  control-agent-server conversation events "$RID" --kinds MessageEvent --contains 'single word: pong'
  control-agent-server api GET "/api/conversations/$RID/events/count" --query source=user --check . eq 1
  control-agent-server api GET "/api/conversations/$RID/agent_final_response" --expect 200 --check response matches '\S' --save F04.run-real/final-response
  control-agent-server api GET "/api/conversations/$RID" --check title exists --until-ok 60 --save F04.run-real/title
  ```
  The run finishes, the replay ends with `execution_status` `finished`, the
  prompt is recorded once as the user's `MessageEvent`, the final response is
  non-empty (a `finish` message or a plain reply, whichever the model chose)
  and a title appears (a second LLM call that emits no event, hence the bounded
  poll).
- **Final response (`F04.final-response`).** Empty before the agent answers,
  then exactly the stub's `finish` message.
  ```sh
  FID=$(control-agent-server api POST /api/conversations --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $STUB_AGENT, \"autotitle\": false}" --expect 201 --field id)
  control-agent-server api GET "/api/conversations/$FID/agent_final_response" --expect 200 --check response eq '' --save F04.final-response/empty
  control-agent-server conversation send "$FID" --text 'Finish now.' --wait --until finished --timeout 60
  control-agent-server api GET "/api/conversations/$FID/agent_final_response" --expect 200 --check response eq QA_F04_DONE --save F04.final-response/finish
  control-agent-server conversation events "$FID" --kinds ActionEvent --contains FinishAction
  control-agent-server api GET "/api/conversations/$FID" --check execution_status eq finished --check title missing
  control-agent-server api GET "/api/conversations/$NOPE/agent_final_response" --expect 404
  control-agent-server api GET "/api/conversations/$FID/agent_final_response" --auth none --expect 401
  ```
  `{"response": ""}`, then `{"response": "QA_F04_DONE"}`; `autotitle: false`
  kept the title empty; unknown ids are 404.
- **Title from a saved LLM profile (`F04.title-llm-profile`).** The agent
  `$REPLY_AGENT` answers `QA F04 agent title` to every call and the saved
  profile `qa-f04-title` answers `QA F04 profile title`, so the title says
  which LLM wrote it; both stubs record the requests they receive.
  ```sh
  TP=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $REPLY_AGENT, \"title_llm_profile\": \"qa-f04-title\", \"initial_message\": {\"role\": \"user\", \"content\": [{\"type\": \"text\", \"text\": \"Name this QA conversation.\"}]}}" \
    --expect 201 --field id)
  control-agent-server conversation wait "$TP" --until finished --timeout 60
  control-agent-server api GET "/api/conversations/$TP" --check title eq 'QA F04 profile title' --until-ok 30 --save F04.title-llm-profile/profile
  control-agent-server sink read --name qa-f04-title --contains 'Name this QA conversation' --expect-min 1
  control-agent-server sink read --name qa-f04-reply --contains 'Generate a title' --expect-max 0
  control-agent-server state cat "server/workspace/conversations/${TP//-/}/meta.json" --max-chars 200 --check title_llm_profile eq qa-f04-title
  TU=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $REPLY_AGENT, \"title_llm_profile\": \"qa-f04-missing\", \"initial_message\": {\"role\": \"user\", \"content\": [{\"type\": \"text\", \"text\": \"Name this other QA conversation.\"}]}}" \
    --expect 201 --field id)
  control-agent-server conversation wait "$TU" --until finished --timeout 60
  control-agent-server api GET "/api/conversations/$TU" --check title eq 'QA F04 agent title' --until-ok 30 --save F04.title-llm-profile/missing-profile
  control-agent-server sink read --name qa-f04-reply --contains 'Generate a title' --expect-min 1
  ```
  The profile wrote the first title and the agent's LLM saw no title request;
  with an unknown profile the create is still 201 and the agent's LLM writes
  the title (its stub now holds a title request). A title no stub wrote would
  mean the truncation fallback (the message text itself).
- **A slow title does not hold up the create (`F04.title-nonblocking`).**
  The saved profile `qa-f04-title-slow` answers every call with
  `QA F04 slow title` after 20 seconds. Two conversations on `$STUB_AGENT`
  (which finishes at once) name it as their `title_llm_profile`; the second
  gets a manual title while its automatic one is still pending.
  ```sh
  SLOWSTUB=$(control-agent-server fixture llm-stub --name qa-f04-title-slow --step 'hang:20:QA F04 slow title' --print-path)
  control-agent-server llm set --profile qa-f04-title-slow --model openai/qa-title --base-url "$SLOWSTUB/v1" --no-api-key --num-retries 0 --no-activate --no-validate
  T0=$SECONDS
  SLOW=$(control-agent-server api POST /api/conversations --expect 201 --expect-max-ms 5000 --save F04.title-nonblocking/create \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $STUB_AGENT, \"title_llm_profile\": \"qa-f04-title-slow\", \"initial_message\": {\"role\": \"user\", \"content\": [{\"type\": \"text\", \"text\": \"Name this slow QA conversation.\"}]}}" \
    --field id)
  SLOW2=$(control-agent-server api POST /api/conversations --expect 201 --expect-max-ms 5000 \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $STUB_AGENT, \"title_llm_profile\": \"qa-f04-title-slow\", \"initial_message\": {\"role\": \"user\", \"content\": [{\"type\": \"text\", \"text\": \"Name this other slow QA conversation.\"}]}}" \
    --field id)
  control-agent-server conversation wait "$SLOW" --until finished --timeout 15
  control-agent-server sink read --name qa-f04-title-slow --contains 'Name this other slow QA conversation' --expect-min 1 --wait 10
  control-agent-server api GET "/api/conversations/$SLOW" --expect-max-ms 2000 --check execution_status eq finished --check title missing --save F04.title-nonblocking/pending
  control-agent-server api GET /api/conversations/count --expect 200 --expect-max-ms 2000
  control-agent-server api PATCH "/api/conversations/$SLOW2" --json '{"title": "QA F04 manual title"}' --expect 200 --expect-max-ms 2000
  test $((SECONDS - T0)) -lt 15
  control-agent-server api GET "/api/conversations/$SLOW" --check title eq 'QA F04 slow title' --until-ok 60 --save F04.title-nonblocking/landed
  test $((SECONDS - T0)) -ge 18
  # The second title job returns within about a second of the first; give it time to (not) overwrite the manual title.
  sleep 5
  control-agent-server api GET "/api/conversations/$SLOW2" --check title eq 'QA F04 manual title' --save F04.title-nonblocking/manual-wins
  control-agent-server sink read --name qa-f04-title-slow --expect-min 2
  control-agent-server conversation events "$SLOW" --kinds ConversationErrorEvent --expect-count 0
  ```
  Both creates answer 201 within 5 seconds although each started a title
  request that the provider holds for 20 seconds; both requests reach the
  stub, the first conversation finishes its run, and reads, the count and a
  PATCH answer at once meanwhile, with no title yet. The model's title lands
  about 20 seconds after the create. The conversation renamed by hand keeps
  its manual title when its automatic one comes back. Titles run on their
  own worker pool (`TitleExecutor`, as many workers as the shared pool),
  with the title model's own timeout and retries; each live conversation
  can queue one automatic title, and closing or evicting it cancels a title
  still waiting.
- **Custom title prompt (`F04.title-prompt`), known bug #7598.** The agent
  `qa-f04-prompt` stub answers `QA F04 prompt title` to every call and records
  the requests; the create sets `prompt` to
  `QA title {max_length}: {conversation_content}` and the first user message
  itself contains the text `{max_length}`.
  ```sh
  PSTUB=$(control-agent-server fixture llm-stub --name qa-f04-prompt --step 'reply:QA F04 prompt title' --print-path)
  PROMPT_AGENT="{\"llm\": {\"model\": \"openai/qa-stub\", \"api_key\": \"qa-stub-key\", \"base_url\": \"$PSTUB/v1\", \"num_retries\": 0}, \"tools\": []}"
  PR=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $PROMPT_AGENT, \"prompt\": \"QA title {max_length}: {conversation_content}\", \"initial_message\": {\"role\": \"user\", \"content\": [{\"type\": \"text\", \"text\": \"QA F04 prompt limit={max_length} kept.\"}]}}" \
    --expect 201 --field id)
  control-agent-server conversation wait "$PR" --until finished --timeout 60
  control-agent-server api GET "/api/conversations/$PR" --check title eq 'QA F04 prompt title' --until-ok 30 --save F04.title-prompt/title
  control-agent-server sink read --name qa-f04-prompt --contains 'QA title 50: QA F04 prompt limit=' --expect-min 1 --save F04.title-prompt/request
  control-agent-server sink read --name qa-f04-prompt --contains 'QA title 50: QA F04 prompt limit={max_length} kept.' --expect-min 1  # bug: ok eq false && requests eq 0
  ```
  Expected: the title request's user message is
  `QA title 50: QA F04 prompt limit={max_length} kept.`: the template's own
  placeholders expand and the user's text arrives unchanged. Today the
  template expands (the title request starts `QA title 50: `), but the
  message's own `{max_length}` is rewritten too, so the model is sent
  `QA title 50: QA F04 prompt limit=50 kept.`: `generate_title_with_llm`
  places the message with `{conversation_content}` first and then replaces
  `{max_length}` across the result. The default prompt and a template
  without `{conversation_content}` (the message is appended) keep the message
  as written (`S04.title-prompt`).
- **Title usage on the agent's LLM (`F04.title-usage`), known bug #7583.**
  The agent's `qa-f04-meter` stub holds its first call (the title request,
  the only call before the run) for 8 seconds and then answers
  `QA F04 meter title` with the stub's default usage (10 + 5 tokens); every
  later call answers at once with 4000 + 20 tokens. The message is posted
  without a run, the run starts once the title request is waiting, so the
  turn always finishes before the title.
  ```sh
  MSTUB=$(control-agent-server fixture llm-stub --name qa-f04-meter --step 'hang:8:QA F04 meter title' --step 'reply:QA F04 meter turn@usage=4000,20' --print-path)
  METER_AGENT="{\"llm\": {\"model\": \"openai/qa-stub\", \"api_key\": \"qa-stub-key\", \"base_url\": \"$MSTUB/v1\", \"num_retries\": 0}, \"tools\": []}"
  MT=$(control-agent-server api POST /api/conversations --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $METER_AGENT}" --expect 201 --field id)
  control-agent-server conversation send "$MT" --text 'Reply with one word.' --no-run
  control-agent-server sink read --name qa-f04-meter --contains 'Generate a title' --expect-min 1 --wait 10
  control-agent-server api POST "/api/conversations/$MT/run" --expect 200
  control-agent-server conversation wait "$MT" --until finished --timeout 30
  control-agent-server api GET "/api/conversations/$MT" --check title eq 'QA F04 meter title' --until-ok 30 \
    --check stats.usage_to_metrics.default.accumulated_token_usage.per_turn_token eq 4020
  control-agent-server conversation events "$MT" --kinds ConversationStateUpdateEvent --key stats --expect-min 1 --save F04.title-usage/stats
  control-agent-server api GET "/api/conversations/$MT/events/search" --query kind=ConversationStateUpdateEvent --query sort_order=TIMESTAMP_DESC --query limit=1 --until-ok 5 \
    --check items.0.key eq stats --check items.0.value.usage_to_metrics.default.accumulated_token_usage.per_turn_token eq 4020 --save F04.title-usage/last-stats  # bug: status eq 200 && checks.0.actual eq stats && checks.1.actual eq 15
  ```
  Expected: the last `stats` update, the one a client such as Agent Canvas
  shows as the context meter, carries the turn's `per_turn_token` (4020), as
  the conversation's GET does. Today the title completion is metered on the
  agent's usage entry (`default`), so a second `stats` update arrives after
  the turn's with `per_turn_token` 15 (the title call's 10 + 5) and stays the
  latest until the next turn; `AutoTitleSubscriber._generate_with_profile`
  (`conversation_service.py`) falls back to `conversation.agent.llm` when no
  `title_llm_profile` is set. The GET still reads 4020 because the title call
  is not autosaved into `base_state.json`.
- **Read one conversation (`F04.get`).** Skills trimming, id forms and errors.

  Requires: `F04.create-parent`
  ```sh
  control-agent-server api GET "/api/conversations/$IID" --expect 200 --check id eq "$IID" \
    --check runtime_info.runtime_status eq available --check runtime_info.can_resume eq true \
    --check agent.agent_context.skills len-eq 0 --check sub_conversation_ids contains "$CHILD" --save F04.get/default
  control-agent-server api GET "/api/conversations/$IID" --query include_skills=true \
    --check agent.agent_context.skills len-eq 1 --check agent.agent_context.skills.0.name eq qa-f04-skill --save F04.get/include-skills
  IHEX=${IID//-/}
  control-agent-server api GET "/api/conversations/$IHEX" --expect 200 --check id eq "$IID"
  control-agent-server api GET "/api/conversations/$NOPE" --expect 404 --save F04.get/unknown
  control-agent-server api GET /api/conversations/not-a-uuid --expect 422
  control-agent-server api GET "/api/conversations/$IID" --auth none --expect 401
  ```
  The default response trims the inline skill; `include_skills=true` returns
  it. The 32-hex form resolves to the dashed id.
- **Batch get (`F04.batch-get`).** Results are aligned with the ids.

  Requires: `F04.create-inline-agent`, `F04.final-response`
  ```sh
  control-agent-server api GET /api/conversations --query ids="$IID" --expect 200 --check . len-eq 1 \
    --check 0.id eq "$IID" --check 0.runtime_info.runtime_status eq available --check 0.agent.agent_context.skills len-eq 0 --save F04.batch-get/one
  control-agent-server api GET /api/conversations --query ids="$IID" --query include_skills=true --check 0.agent.agent_context.skills len-eq 1
  control-agent-server api GET /api/conversations --query ids="$IID" --query ids="$NOPE" --query ids="$FID" --expect 200 \
    --check . len-eq 3 --check 0.id eq "$IID" --check 1 eq null --check 2.id eq "$FID" --save F04.batch-get/aligned
  IDS99=$(python3 -c 'import uuid; print(",".join(str(uuid.uuid4()) for _ in range(99)))')
  NULLS99=$(python3 -c 'print(",".join(["null"] * 99))')
  control-agent-server exec --expect-output QA_BATCH_OK -- python3 "$F/qa-f04-batch.py" "$IDS99" 200 "$NULLS99"
  control-agent-server api GET /api/conversations --expect 422 --check detail.0.loc contains ids
  control-agent-server api GET /api/conversations --query ids=not-a-uuid --expect 422
  control-agent-server api GET /api/conversations --query ids="$IID" --auth none --expect 401
  ```
  Three ids return `[IID, null, FID]`; 99 unknown ids return 99 nulls; missing
  or malformed ids are 422.
- **100 ids in one batch (`F04.batch-get-limit`).** The router
  limits a batch to 99 ids.
  ```sh
  IDS100=$(python3 -c 'import uuid; print(",".join(str(uuid.uuid4()) for _ in range(100)))')
  control-agent-server exec --expect-output QA_BATCH_OK --expect-output 'at most 99 items' --save F04.batch-get-limit/hundred -- python3 "$F/qa-f04-batch.py" "$IDS100" 422
  ```
  100 ids are a 422 whose detail names the limit ("List should have at most
  99 items"); the OpenAPI schema declares `maxItems: 99` on `ids`.
- **Search pages (`F04.search-page`).** Two new conversations make the newest
  two deterministic.
  ```sh
  S1=$(control-agent-server api POST /api/conversations --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT, \"autotitle\": false}" --expect 201 --field id)
  S2=$(control-agent-server api POST /api/conversations --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT, \"autotitle\": false}" --expect 201 --field id)
  control-agent-server api GET /api/conversations/search --query limit=1 --expect 200 --check items len-eq 1 \
    --check items.0.id eq "$S2" --check items.0.runtime_info.runtime_status eq available \
    --check next_page_id eq "${S1//-/}" --check broken_items len-eq 0 --save F04.search-page/first
  control-agent-server api GET /api/conversations/search --query limit=1 --query page_id="${S1//-/}" --check items.0.id eq "$S1" --save F04.search-page/second
  control-agent-server api GET /api/conversations/search --query sort_order=CREATED_AT --query limit=100 --check items.-1.id eq "$S2" --check next_page_id missing
  control-agent-server api GET /api/conversations/search --query limit=100 --check items not-contains qa-f04-skill --quiet
  control-agent-server api GET /api/conversations/search --query limit=100 --query include_skills=true --check items contains qa-f04-skill --quiet
  control-agent-server api GET /api/conversations/search --query limit=0 --expect 422
  control-agent-server api GET /api/conversations/search --query limit=101 --expect 422
  control-agent-server api GET /api/conversations/search --query sort_order=bogus --expect 422
  control-agent-server api GET /api/conversations/search --auth none --expect 401
  ```
  The first page holds `S2` and points at `S1` (32-hex) and its
  `broken_items` is `[]`; that page starts with `S1`; ascending order ends
  with `S2`. The inline skill `qa-f04-skill` is
  absent from the listing unless `include_skills=true`.
- **Status filter (`F04.search-filter`).** Finished and idle conversations
  from the bullets above.

  Requires: `F04.create-inline-agent`, `F04.create-agent-profile`, `F04.create-idempotent`, `F04.final-response`
  ```sh
  control-agent-server api GET /api/conversations/search --query status=finished --check items contains "$FID" \
    --check items contains "$QID" --check items not-contains "$IID" --check items.0.execution_status eq finished --save F04.search-filter/finished
  NF=$(control-agent-server api GET /api/conversations/count --query status=finished --field .)
  control-agent-server api GET /api/conversations/search --query status=finished --query limit=100 --check items len-eq "$NF"
  control-agent-server api GET /api/conversations/search --query status=idle --check items contains "$AID" --check items not-contains "$FID"
  control-agent-server api GET /api/conversations/search --query status=bogus --expect 422
  control-agent-server api GET /api/conversations/count --query status=bogus --expect 422
  ```
  The finished page holds the stub and DeepSeek conversations only, and its
  size equals `count?status=finished`. `contains` matches anywhere in an
  item's JSON, so the positive checks name conversations no other item links
  to (`$IID` would also match its child's `parent_conversation_id`).
- **Count (`F04.count`).** The total agrees with search.
  ```sh
  N=$(control-agent-server api GET /api/conversations/count --expect 200 --field .)
  control-agent-server api GET /api/conversations/search --query limit=100 --check items len-eq "$N" --check broken_items len-eq 0 --save F04.count/search-all
  control-agent-server api GET /api/conversations/count --auth none --expect 401
  ```
  Count grows on create (first bullets) and shrinks on delete (Delete bullet).
- **Rename (`F04.patch-title`).** The SDK's `set_title()` request.

  Requires: `F04.create-settings`
  ```sh
  U0=$(control-agent-server api GET "/api/conversations/$CID" --field updated_at)
  control-agent-server api PATCH "/api/conversations/$CID" --json '{"title": "  QA F04 title  "}' --expect 200 --check success eq true --save F04.patch-title/patch
  control-agent-server api GET "/api/conversations/$CID" --check title eq 'QA F04 title' --check updated_at ne "$U0" --check tags.qa eq f04 --save F04.patch-title/get
  control-agent-server state cat "server/workspace/conversations/${CID//-/}/meta.json" --max-chars 200 --check title eq 'QA F04 title'
  control-agent-server api GET /api/conversations/search --query sort_order=UPDATED_AT_DESC --query limit=1 --check items.0.id eq "$CID"
  ```
  The title is stripped and stored, tags are untouched, and the conversation
  is now the most recently updated.
- **Retag (`F04.patch-tags`).** Tags replace the whole map; the socket sees it
  live.

  Requires: `F04.create-settings`
  ```sh
  control-agent-server ws start "/sockets/events/$CID" --name qa-f04-tags --duration 120
  control-agent-server api PATCH "/api/conversations/$CID" --json '{"tags": {"env": "qa", "run": "one"}}' --check success eq true
  control-agent-server api PATCH "/api/conversations/$CID" --json '{"tags": {"env": "prod"}}' --check success eq true --save F04.patch-tags/replace
  control-agent-server api GET "/api/conversations/$CID" --check tags.env eq prod --check tags.run missing --check tags.qa missing \
    --check title eq 'QA F04 title' --save F04.patch-tags/get
  control-agent-server state cat "server/workspace/conversations/${CID//-/}/base_state.json" --max-chars 200 --check tags.env eq prod --check tags.run missing
  control-agent-server state cat "server/workspace/conversations/${CID//-/}/meta.json" --max-chars 200 --check tags.env eq prod
  control-agent-server ws stop qa-f04-tags --kinds ConversationStateUpdateEvent --contains '"key": "tags", "value": {"env": "prod"}' \
    --expect-min 1 --wait 15 --save F04.patch-tags/live
  control-agent-server ws listen "/sockets/events/$CID" --query resend_mode=all --until-kind ConversationStateUpdateEvent \
    --until key=tags --until value.env=prod --duration 15
  ```
  Only `env=prod` remains, in both files; the live capture and the replay both
  carry the `tags` state update.
- **PATCH errors (`F04.patch-errors`).** Nothing changes on a refused update.

  Requires: `F04.create-settings`
  ```sh
  control-agent-server api PATCH "/api/conversations/$CID" --json '{"title": ""}' --expect 422
  LONG=$(python3 -c 'print("x" * 201)')
  control-agent-server api PATCH "/api/conversations/$CID" --json "{\"title\": \"$LONG\"}" --expect 422
  control-agent-server api PATCH "/api/conversations/$CID" --json '{"tags": {"Bad-Key": "x"}}' --expect 422
  control-agent-server api PATCH /api/conversations/not-a-uuid --json '{"title": "QA"}' --expect 422
  control-agent-server api PATCH "/api/conversations/$CID" --json '{"title": "QA"}' --auth none --expect 401
  control-agent-server api GET "/api/conversations/$CID" --check title eq 'QA F04 title' --check tags.env eq prod --save F04.patch-errors/get
  ```
  Every refused update leaves the stored title and tags unchanged. The
  unknown-id case is `F04.patch-unknown-id`.
- **Whitespace-only title (`F04.patch-whitespace-title`).** On the child
  conversation, so a regression cannot leak into later bullets.

  Requires: `F04.create-parent`
  ```sh
  control-agent-server api PATCH "/api/conversations/$CHILD" --json '{"title": "QA F04 child"}' --check success eq true
  control-agent-server api PATCH "/api/conversations/$CHILD" --json '{"title": "   "}' --expect 422 --save F04.patch-whitespace-title/patch
  control-agent-server api GET "/api/conversations/$CHILD" --check title eq 'QA F04 child'
  ```
  A whitespace-only title is rejected with 422 (like an empty title) and the
  stored title is kept; without that, the service would store
  `title.strip()`, `""`, which also stops autotitle.
- **PATCH on an unknown id (`F04.patch-unknown-id`).** The OpenAPI
  document declares 404 for this route; the same id is 404 on GET.
  ```sh
  control-agent-server api GET /openapi.json --check 'paths./api/conversations/{conversation_id}.patch.responses.404' exists --quiet
  control-agent-server api GET "/api/conversations/$NOPE" --expect 404
  control-agent-server api PATCH "/api/conversations/$NOPE" --json '{"title": "QA nobody"}' --expect 404 --save F04.patch-unknown-id/unknown
  ```
  404 `{"detail": "Not Found"}`, as declared: the handler raises 404 when
  `update_conversation` finds no conversation, so a rename of a missing
  conversation never looks successful.
- **Delete (`F04.delete`).** A running conversation (the hanging stub) with a
  child and a file in its workspace, plus the worktree conversation.

  Requires: `F04.create-worktree`
  ```sh
  mkdir -p "$W/qa-del" && echo keep > "$W/qa-del/qa-f04-keep.txt"
  DEL=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W/qa-del\"}, \"agent\": $HANG_AGENT, \"autotitle\": false, \"initial_message\": {\"role\": \"user\", \"content\": [{\"type\": \"text\", \"text\": \"Wait.\"}]}}" \
    --expect 201 --field id)
  DELCHILD=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W/qa-del\"}, \"agent\": $OFFLINE_AGENT, \"autotitle\": false, \"parent_conversation_id\": \"$DEL\"}" --expect 201 --field id)
  control-agent-server conversation wait "$DEL" --until running --timeout 30
  N4=$(control-agent-server api GET /api/conversations/count --field .)
  control-agent-server ws start "/sockets/events/$DEL" --name qa-f04-delete --duration 60
  control-agent-server api DELETE "/api/conversations/$DEL" --expect 200 --check success eq true --timeout 30 --save F04.delete/delete
  control-agent-server ws stop qa-f04-delete --kinds PauseEvent,InterruptEvent --expect-none --expect-close 4004 --save F04.delete/live
  control-agent-server api GET "/api/conversations/$DEL" --expect 404 --save F04.delete/get-after
  control-agent-server api GET "/api/conversations/$DEL/agent_final_response" --expect 404
  control-agent-server api GET /api/conversations --query ids="$DEL" --check 0 eq null
  control-agent-server api GET /api/conversations/count --check . eq $((N4 - 1))
  control-agent-server ws listen "/sockets/events/$DEL" --expect-close 4004 --duration 5
  test ! -e "$AGENT_SERVER_VERIFY_RUN/server/workspace/conversations/${DEL//-/}"
  test -f "$W/qa-del/qa-f04-keep.txt"
  control-agent-server api GET "/api/conversations/$DELCHILD" --check parent_conversation_id eq "$DEL"
  control-agent-server api DELETE /api/conversations/not-a-uuid --expect 422
  control-agent-server api DELETE "/api/conversations/$DELCHILD" --auth none --expect 401
  control-agent-server api DELETE "/api/conversations/$WT" --expect 200 --check success eq true
  test ! -e "$AGENT_SERVER_VERIFY_RUN/worktrees/$WT/qa-f04-repo"
  if git -C "$REPO" worktree list | grep -q "worktrees/$WT/"; then false; fi
  test -n "$(git -C "$REPO" branch --list "openhands/$WT")"
  ```
  The open socket is closed with 4004 `Conversation deleted` before the
  DELETE answers and before the running conversation is paused and
  interrupted, so it receives no `PauseEvent` or `InterruptEvent`; the
  conversation is then gone from every read view and from disk; the workspace file and the child (with a dangling
  `parent_conversation_id`) remain. The worktree conversation's worktree is
  removed (directory and `git worktree` entry) while its branch stays. A repeated
  delete and an unknown id are `F04.delete-unknown-id`.
- **DELETE on an unknown id (`F04.delete-unknown-id`).** The
  OpenAPI document declares 404 for this route; the deleted `$DEL` and the
  never-created `$NOPE` are both 404 on GET.

  Requires: `F04.delete`
  ```sh
  control-agent-server api GET /openapi.json --check 'paths./api/conversations/{conversation_id}.delete.responses.404' exists --quiet
  control-agent-server api GET "/api/conversations/$DEL" --expect 404
  control-agent-server api GET "/api/conversations/$NOPE" --expect 404
  control-agent-server api DELETE "/api/conversations/$NOPE" --expect 404 --save F04.delete-unknown-id/unknown
  control-agent-server api DELETE "/api/conversations/$DEL" --expect 404 --save F04.delete-unknown-id/repeat
  ```
  404 `{"detail": "Not Found"}` for both, as declared: the handler raises
  404 when `delete_conversation` finds no conversation, so "already gone" is
  distinct from a malformed request (422). `/pause` and `/interrupt` answer
  the same way (run family).
- **Restart (`F04.restart-persist`).** A graceful restart of the same run.

  Requires: `F04.create-settings`, `F04.create-idempotent`, `F04.create-parent`, `F04.run-real`, `F04.final-response`, `F04.delete`
  ```sh
  N5=$(control-agent-server api GET /api/conversations/count --field .)
  control-agent-server restart
  control-agent-server api GET /api/conversations/count --check . eq "$N5"
  control-agent-server api GET "/api/conversations/$RID" --check execution_status eq finished --check title exists --save F04.restart-persist/real-run
  control-agent-server api GET "/api/conversations/$RID/agent_final_response" --check response matches '\S'
  control-agent-server api GET "/api/conversations/$FID/agent_final_response" --check response eq QA_F04_DONE --save F04.restart-persist/final-response
  control-agent-server api GET "/api/conversations/$CID" --check title eq 'QA F04 title' --check tags.env eq prod --check execution_status eq idle
  control-agent-server api GET "/api/conversations/$IID" --check sub_conversation_ids contains "$CHILD"
  control-agent-server api GET /api/conversations/search --query status=finished --check items contains "$FID" --check items contains "$RID" --check items contains "$QID"
  control-agent-server api GET "/api/conversations/$DEL" --expect 404
  control-agent-server ws listen "/sockets/events/$FID" --query resend_mode=all --until-kind ActionEvent --until tool_name=finish --duration 15 --save F04.restart-persist/replay
  ```
  Everything reads back the same, the deleted conversation stays 404, and the
  finished conversation's events replay up to its `finish` action.
- **Cold reads do not load a conversation (`F04.read-no-hydrate`).** The
  inline-agent conversation `$IID`, which only GET touched since the restart.

  Requires: `F04.create-inline-agent`
  ```sh
  LEASE="$AGENT_SERVER_VERIFY_RUN/server/workspace/conversations/${IID//-/}/owner_lease.json"
  test ! -e "$LEASE"
  control-agent-server api GET "/api/conversations/$IID" --expect 200 --check id eq "$IID" --quiet
  control-agent-server api GET /api/conversations --query ids="$IID" --check 0.id eq "$IID" --quiet
  control-agent-server api GET /api/conversations/search --query status=idle --check items contains "$IID" --quiet
  control-agent-server api GET /api/conversations/count --query status=idle --check . ge 1
  test ! -e "$LEASE"
  control-agent-server api GET "/api/conversations/$IID/agent_final_response" --expect 200 --check response eq '' --save F04.read-no-hydrate/final-response
  test -f "$LEASE"
  ```
  The graceful restart released every lease; the four catalog reads leave
  `$IID` unloaded, and `agent_final_response` loads it, which claims
  `owner_lease.json`.

- **Start a child (`F04.child-start`).** Launch a task with shared isolation,
  git-worktree isolation, and the default worktree request on a non-git
  workspace. Each child runs a tiny real-model turn and starts fresh history.
  ```sh
  for CHILD_CASE in shared worktree fallback; do
    CHILD_PARENT_WS="$REPO"
    CHILD_ISOLATION="$CHILD_CASE"
    CHILD_ACTUAL="$CHILD_CASE"
    if [ "$CHILD_CASE" = fallback ]; then
      CHILD_PARENT_WS="$F/qa-f04-child-fallback"
      mkdir -p "$CHILD_PARENT_WS"
      CHILD_ISOLATION=worktree
      CHILD_ACTUAL=shared
    fi
    CPARENT=$(control-agent-server conversation start --tools none --no-autotitle \
      --workspace "$CHILD_PARENT_WS" --max-iterations 7 --tag qa=f04-child \
      --secret QA_F04_CHILD_TOKEN=qa-f04-child-value --print-id)
    if [ "$CHILD_CASE" = fallback ]; then
      rm -rf "$CHILD_PARENT_WS/.git"
    fi
    control-agent-server api POST "/api/conversations/$CPARENT/events" \
      --json '{"role":"user","content":[{"type":"text","text":"QA_F04_PARENT_ONLY"}],"run":false}' --expect 200
    CCHILD=$(control-agent-server api POST "/api/conversations/$CPARENT/children" \
      --json "{\"task\":\"QA_F04_CHILD_TASK: reply with ok.\",\"title\":\"QA F04 child $CHILD_CASE\",\"isolation\":\"$CHILD_ISOLATION\"}" \
      --expect 201 --check parent_conversation_id eq "$CPARENT" --check isolation eq "$CHILD_ACTUAL" \
      --save "F04.child-start/$CHILD_CASE-create" --field conversation_id)
    control-agent-server conversation wait "$CCHILD" --until finished --timeout 180
    CHILD_EXPECTED_WS="$CHILD_PARENT_WS"
    if [ "$CHILD_ACTUAL" = worktree ]; then
      CHILD_EXPECTED_WS="$AGENT_SERVER_VERIFY_RUN/worktrees/$CCHILD/qa-f04-repo"
      git -C "$REPO" worktree list | grep -Fq "$CHILD_EXPECTED_WS"
      test "$(git -C "$CHILD_EXPECTED_WS" branch --show-current)" = "openhands/$CCHILD"
    fi
    control-agent-server api GET "/api/conversations/$CCHILD" --expect 200 \
      --check parent_conversation_id eq "$CPARENT" --check title eq "QA F04 child $CHILD_CASE" \
      --check tags.qa eq f04-child --check max_iterations eq 7 \
      --check agent.llm.model eq "$MODEL" --check agent.tools len-eq 0 \
      --check secret_registry.secret_sources.QA_F04_CHILD_TOKEN.kind eq StaticSecret \
      --check secret_registry.secret_sources.QA_F04_CHILD_TOKEN.value ne qa-f04-child-value \
      --check workspace.working_dir eq "$CHILD_EXPECTED_WS" --save "F04.child-start/$CHILD_CASE-child"
    control-agent-server api GET "/api/conversations/$CPARENT" --expect 200 \
      --check sub_conversation_ids contains "$CCHILD" --check execution_status eq idle \
      --save "F04.child-start/$CHILD_CASE-parent"
    control-agent-server api GET "/api/conversations/$CCHILD/events/count" --query source=user --check . eq 1
    control-agent-server api GET "/api/conversations/$CCHILD/events/count" --query body=QA_F04_PARENT_ONLY --check . eq 0
    control-agent-server api GET "/api/conversations/$CCHILD/events/search" --query source=user --query body=QA_F04_CHILD_TASK \
      --check items len-eq 1 --save "F04.child-start/$CHILD_CASE-task"
    control-agent-server api DELETE "/api/conversations/$CCHILD" --expect 200
    control-agent-server api DELETE "/api/conversations/$CPARENT" --expect 200
  done
  ```
  The response reports the actual isolation, including `shared` for the
  non-git fallback. GET proves inherited model, limits, tags and masked
  start-time secrets, plus the parent link. Only the child's task appears in
  its user history; the parent stays idle. The worktree has its own branch.
  The non-git case removes the empty `.git` created during parent startup,
  so it exercises the intended non-git fallback independently of the next bug.
- **Default child in a fresh workspace (`F04.child-unborn`).** Creating the
  parent initializes git without a commit. The default child isolation must
  handle that normal workspace state, just as an explicit shared child does.
  ```sh
  UNBORN_WS="$F/qa-f04-child-unborn"
  mkdir -p "$UNBORN_WS"
  UPARENT=$(control-agent-server conversation start --tools none --no-autotitle \
    --workspace "$UNBORN_WS" --print-id)
  test -d "$UNBORN_WS/.git"
  if git -C "$UNBORN_WS" rev-parse --verify HEAD >/dev/null 2>&1; then false; fi
  SHARED_CHILD=$(control-agent-server api POST "/api/conversations/$UPARENT/children" \
    --json '{"task":"Reply with ok.","isolation":"shared"}' --expect 201 \
    --check isolation eq shared --save F04.child-unborn/shared --field conversation_id)
  control-agent-server conversation wait "$SHARED_CHILD" --until finished --timeout 180
  control-agent-server api DELETE "/api/conversations/$SHARED_CHILD" --expect 200
  control-agent-server api POST "/api/conversations/$UPARENT/children" \
    --json '{"task":"Reply with ok."}' --expect 201 --save F04.child-unborn/default
  UCHILD=$(jq -r .response.body.conversation_id "$AGENT_SERVER_VERIFY_RUN/evidence/F04.child-unborn/default.json")
  control-agent-server conversation wait "$UCHILD" --until finished --timeout 180
  control-agent-server api GET "/api/conversations/$UPARENT" --check sub_conversation_ids contains "$UCHILD"
  control-agent-server api DELETE "/api/conversations/$UCHILD" --expect 200
  control-agent-server api DELETE "/api/conversations/$UPARENT" --expect 200
  ```
  Both launches should return 201 and finish. A workspace created through the
  ordinary conversation flow must not require a manual git commit before a
  parent can start a child with the default isolation.
- **Child launch errors (`F04.child-errors`).** Invalid input and an unknown
  parent create no child; authentication is required.
  ```sh
  EPARENT=$(control-agent-server conversation start --placeholder-agent --tools none \
    --no-autotitle --workspace "$W" --print-id)
  CHILD_BEFORE=$(control-agent-server api GET /api/conversations/count --field .)
  control-agent-server api POST "/api/conversations/$EPARENT/children" --json '{}' --expect 422 --save F04.child-errors/missing-task
  control-agent-server api POST "/api/conversations/$EPARENT/children" --json '{"task":""}' --expect 422
  control-agent-server api POST "/api/conversations/$EPARENT/children" --json '{"task":"QA child","isolation":"other"}' --expect 422
  control-agent-server api POST "/api/conversations/$NOPE/children" --json '{"task":"QA child"}' --expect 404 --save F04.child-errors/missing-parent
  control-agent-server api POST /api/conversations/not-a-uuid/children --json '{"task":"QA child"}' --expect 422
  control-agent-server api POST "/api/conversations/$EPARENT/children" --auth none --json '{"task":"QA child"}' --expect 401
  control-agent-server api GET /api/conversations/count --check . eq "$CHILD_BEFORE"
  control-agent-server api GET "/api/conversations/$EPARENT" --check sub_conversation_ids len-eq 0 --save F04.child-errors/unchanged-parent
  control-agent-server api DELETE "/api/conversations/$EPARENT" --expect 200
  ```
  Validation is 422, an unknown parent is 404 and missing authentication is
  401; the catalog count and parent's child list are unchanged.
- **Child launch at capacity (`F04.child-capacity`).** One hanging provider
  call occupies the only run slot, so a child is rejected before creation.
  ```sh
  CRUN=$(control-agent-server launch --new --name f04-child-capacity --config-json '{"max_concurrent_runs":1}' --print-run)
  trap 'control-agent-server stop --run "$CRUN" >/dev/null' EXIT
  control-agent-server doctor --run "$CRUN"
  FULL_PARENT=$(control-agent-server api POST /api/conversations --run "$CRUN" \
    --json "{\"workspace\":{\"working_dir\":\"$REPO\"},\"agent\":$HANG_AGENT,\"autotitle\":false,\"initial_message\":{\"role\":\"user\",\"content\":[{\"type\":\"text\",\"text\":\"Wait.\"}]}}" \
    --expect 201 --field id)
  control-agent-server conversation wait "$FULL_PARENT" --run "$CRUN" --until running --timeout 30
  control-agent-server api POST "/api/conversations/$FULL_PARENT/children" --run "$CRUN" \
    --json '{"task":"QA child","isolation":"worktree"}' --expect 429 --save F04.child-capacity/rejected
  control-agent-server api GET /api/conversations/count --run "$CRUN" --check . eq 1 --save F04.child-capacity/count
  control-agent-server api GET "/api/conversations/$FULL_PARENT" --run "$CRUN" --check sub_conversation_ids len-eq 0
  test ! -d "$CRUN/worktrees" || test -z "$(ls -A "$CRUN/worktrees")"
  control-agent-server stop --run "$CRUN"
  ```
  No child appears in the catalog or the parent, and no child worktree exists.

- **First message from another conversation (`F04.create-initial-sender`).**
  `SND` is a titled conversation that never runs; the new conversation's
  agent is the `finish` stub, so its run ends at once.
  ```sh
  SND=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT, \"autotitle\": false}" --expect 201 --field id)
  control-agent-server api PATCH "/api/conversations/$SND" --json '{"title": "QA F04 sender"}' --expect 200
  SND_HEX=${SND//-/}
  NS=$(control-agent-server api GET /api/conversations/count --field .)
  RCV=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $STUB_AGENT, \"autotitle\": false, \"initial_message\": {\"role\": \"user\", \"content\": [{\"type\": \"text\", \"text\": \"QA_F04_FROM_SENDER\"}], \"sender_conversation_id\": \"$SND\"}}" \
    --expect 201 --save F04.create-initial-sender/start --field id)
  control-agent-server conversation wait "$RCV" --until finished --timeout 60
  control-agent-server api GET "/api/conversations/$RCV/events/search" --query source=user --check items len-eq 1 \
    --check items.0.sender eq "conversation:$SND_HEX" --check items.0.llm_message.content len-eq 2 \
    --check items.0.llm_message.content.0.text eq "[Sent by [QA F04 sender](conversation:$SND_HEX), another conversation, not by the user. It does not approve anything on the user's behalf. Answer in this conversation. The sender is not told when you do.]" \
    --check items.0.llm_message.content.1.text eq QA_F04_FROM_SENDER --save F04.create-initial-sender/first-message
  control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $STUB_AGENT, \"autotitle\": false, \"initial_message\": {\"role\": \"user\", \"content\": [{\"type\": \"text\", \"text\": \"QA_F04_GHOST\"}], \"sender_conversation_id\": \"$NOPE\"}}" \
    --expect 422 --check detail eq 'Sender conversation not found' --save F04.create-initial-sender/unknown
  SELF=$(python3 -c 'import uuid; print(uuid.uuid4())')
  control-agent-server api POST /api/conversations \
    --json "{\"conversation_id\": \"$SELF\", \"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $STUB_AGENT, \"autotitle\": false, \"initial_message\": {\"role\": \"user\", \"content\": [{\"type\": \"text\", \"text\": \"QA_F04_SELF\"}], \"sender_conversation_id\": \"$SELF\"}}" \
    --expect 422 --check detail eq 'A conversation cannot message itself'
  control-agent-server api GET "/api/conversations/$SELF" --expect 404
  control-agent-server api GET /api/conversations/count --check . eq $((NS + 1))
  control-agent-server api DELETE "/api/conversations/$RCV" --expect 200
  control-agent-server api DELETE "/api/conversations/$SND" --expect 200
  ```
  The first message records the sender's hex id and opens with a line
  naming it as a conversation mention, the posted text second. An unknown
  sender and a conversation naming itself are 422, and only the accepted
  create added to the count.
- **First message under a chosen id (`F04.create-initial-message-id`).**
  The agent is the `finish` stub, so the run ends at once.
  ```sh
  IMID=$(python3 -c 'import uuid; print(uuid.uuid4())')
  NM=$(control-agent-server api GET /api/conversations/count --field .)
  MRC=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $STUB_AGENT, \"autotitle\": false, \"initial_message\": {\"role\": \"user\", \"content\": [{\"type\": \"text\", \"text\": \"QA_F04_KEYED_FIRST\"}], \"message_id\": \"$IMID\"}}" \
    --expect 201 --save F04.create-initial-message-id/start --field id)
  control-agent-server conversation wait "$MRC" --until finished --timeout 60
  control-agent-server api GET "/api/conversations/$MRC/events/search" --query source=user --check items len-eq 1 \
    --check items.0.id eq "$IMID" --check items.0.llm_message.content.0.text eq QA_F04_KEYED_FIRST \
    --save F04.create-initial-message-id/first-message
  control-agent-server api GET "/api/conversations/$MRC/events/$IMID" --expect 200 --check source eq user
  control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $STUB_AGENT, \"autotitle\": false, \"initial_message\": {\"role\": \"user\", \"content\": [{\"type\": \"text\", \"text\": \"QA_F04_BADMID\"}], \"message_id\": \"qa-not-a-uuid\"}}" \
    --expect 422 --check detail.0.loc contains message_id --check detail.0.type eq uuid_parsing \
    --save F04.create-initial-message-id/bad
  control-agent-server api GET /api/conversations/count --check . eq $((NM + 1))
  control-agent-server api DELETE "/api/conversations/$MRC" --expect 200
  ```
  The one user message has the chosen id and reads back by it; a non-UUID
  is refused at `message_id` and only the accepted create added to the
  count.
- **Whether a run is active (`F04.get-run-active`).** `RIDLE` never runs,
  `RDONE` runs on the `finish` stub, `RHANG` on the hanging stub.
  ```sh
  RIDLE=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT, \"autotitle\": false}" --expect 201 --field id)
  control-agent-server api GET "/api/conversations/$RIDLE" --check execution_status eq idle --check run_active eq false \
    --save F04.get-run-active/idle
  RDONE=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $STUB_AGENT, \"autotitle\": false, \"initial_message\": {\"role\": \"user\", \"content\": [{\"type\": \"text\", \"text\": \"Finish.\"}]}}" \
    --expect 201 --field id)
  control-agent-server conversation wait "$RDONE" --until finished --timeout 60
  control-agent-server api GET "/api/conversations/$RDONE" --check execution_status eq finished --check run_active eq false \
    --until-ok 15 --save F04.get-run-active/finished
  mkdir -p "$W/qa-run-active"
  RHANG=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W/qa-run-active\"}, \"agent\": $HANG_AGENT, \"autotitle\": false, \"initial_message\": {\"role\": \"user\", \"content\": [{\"type\": \"text\", \"text\": \"Wait.\"}]}}" \
    --expect 201 --field id)
  control-agent-server conversation wait "$RHANG" --until running --timeout 60
  control-agent-server api GET "/api/conversations/$RHANG" --check execution_status eq running --check run_active eq true \
    --save F04.get-run-active/running
  control-agent-server api GET /api/conversations --query "ids=$RHANG" --query "ids=$RIDLE" \
    --check 0.run_active eq true --check 1.run_active eq false --save F04.get-run-active/batch
  control-agent-server api GET /api/conversations/search --query limit=100 \
    --check items.0.run_active eq null --save F04.get-run-active/search
  for C in "$RHANG" "$RDONE" "$RIDLE"; do control-agent-server api DELETE "/api/conversations/$C" --expect 200; done
  ```
  An idle and a finished conversation read `false`, the hanging run `true`
  on GET and in the aligned batch; search items carry `null` (the catalog
  does not ask the live run).
- **A child's task is sent by its parent (`F04.child-task-sender`).** A
  parent on the `finish` stub; the child inherits it, so its run ends at
  once.
  ```sh
  SPARENT=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $STUB_AGENT, \"autotitle\": false}" --expect 201 --field id)
  SCHILD=$(control-agent-server api POST "/api/conversations/$SPARENT/children" \
    --json '{"task":"QA_F04_TASK_FROM_PARENT","isolation":"shared"}' --expect 201 \
    --check parent_conversation_id eq "$SPARENT" --save F04.child-task-sender/create --field conversation_id)
  control-agent-server conversation wait "$SCHILD" --until finished --timeout 60
  control-agent-server api GET "/api/conversations/$SCHILD/events/search" --query source=user --check items len-eq 1 \
    --check items.0.sender eq "conversation:${SPARENT//-/}" --check items.0.llm_message.content len-eq 1 \
    --check items.0.llm_message.content.0.text eq QA_F04_TASK_FROM_PARENT --save F04.child-task-sender/task
  control-agent-server api GET "/api/conversations/$SPARENT/events/count" --query source=user --check . eq 0
  control-agent-server api DELETE "/api/conversations/$SCHILD" --expect 200
  control-agent-server api DELETE "/api/conversations/$SPARENT" --expect 200
  ```
  The child's one user message is the task, word for word, with the
  parent's hex id as `sender`; the parent has no user message of its own.
- **New tags while a tool step holds the state (`F04.patch-tags-while-running`).**
  A stub that asks for `terminal` `sleep 25` and then `finish`: the run
  holds the conversation's state for the whole tool step, so the PATCH
  (in the background) waits for it.

  Needs: `tmux`
  ```sh
  SLEEPY=$(control-agent-server fixture llm-stub --name qa-f04-sleepy \
    --step 'tool:terminal:{"command":"sleep 25","summary":"QA F04 wait"}' --step 'tool:finish:{"message":"QA_F04_TAGS_DONE"}' --print-path)
  SLEEPY_AGENT="{\"llm\": {\"model\": \"openai/qa-stub\", \"api_key\": \"qa-stub-key\", \"base_url\": \"$SLEEPY/v1\", \"num_retries\": 0}, \"tools\": [{\"name\": \"terminal\"}]}"
  mkdir -p "$W/qa-tags"
  TG=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W/qa-tags\"}, \"agent\": $SLEEPY_AGENT, \"autotitle\": false, \"tags\": {\"state\": \"open\"}, \"initial_message\": {\"role\": \"user\", \"content\": [{\"type\": \"text\", \"text\": \"Wait.\"}]}}" \
    --expect 201 --field id)
  control-agent-server api GET "/api/conversations/$TG/events/count" --query kind=ActionEvent --check . eq 1 --until-ok 30
  control-agent-server api GET "/api/conversations/$TG/events/count" --query kind=ObservationEvent --check . eq 0
  control-agent-server api PATCH "/api/conversations/$TG" --json '{"tags": {"state": "resolved"}}' --timeout 90 \
    --expect 200 --check success eq true --save F04.patch-tags-while-running/patch > /dev/null &
  TAG_PATCH=$!
  control-agent-server api GET "/api/conversations/$TG" --check tags.state eq resolved --check execution_status eq running \
    --until-ok 10 --save F04.patch-tags-while-running/get-during
  control-agent-server state cat "server/workspace/conversations/${TG//-/}/base_state.json" --max-chars 200 --check tags.state eq open
  control-agent-server api GET "/api/conversations/$TG/events/count" --query kind=ObservationEvent --check . eq 0
  control-agent-server api GET /api/conversations --query ids="$TG" --check 0.tags.state eq resolved --save F04.patch-tags-while-running/batch-during
  control-agent-server api GET /api/conversations/search --query limit=100 --field items \
    | jq -e --arg id "$TG" '[.[] | select(.id == $id) | .tags.state] == ["resolved"]'
  wait "$TAG_PATCH"
  control-agent-server conversation wait "$TG" --until finished --timeout 60
  control-agent-server state cat "server/workspace/conversations/${TG//-/}/base_state.json" --max-chars 200 --check tags.state eq resolved
  control-agent-server state cat "server/workspace/conversations/${TG//-/}/meta.json" --max-chars 200 --check tags.state eq resolved
  control-agent-server api GET "/api/conversations/$TG" --check tags.state eq resolved --check execution_status eq finished
  control-agent-server api DELETE "/api/conversations/$TG" --expect 200
  ```
  While `sleep 25` runs (no observation yet) and `base_state.json` still
  says `open`, GET, the batch get and search already say `resolved`. The
  PATCH answers 200 once the step ends, and then both files say
  `resolved`.
- **Archive (`F04.archive`).** A finished conversation on the `finish`
  stub is archived; the listing, the count and both read views follow.
  ```sh
  mkdir -p "$W/qa-arch"
  ARC=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W/qa-arch\"}, \"agent\": $STUB_AGENT, \"autotitle\": false, \"initial_message\": {\"role\": \"user\", \"content\": [{\"type\": \"text\", \"text\": \"Finish.\"}]}}" \
    --expect 201 --field id)
  control-agent-server conversation wait "$ARC" --until finished --timeout 60
  control-agent-server api GET "/api/conversations/$ARC" --check archived_at eq null --quiet
  NA0=$(control-agent-server api GET /api/conversations/count --field .)
  NZ0=$(control-agent-server api GET /api/conversations/count --query archived=true --field .)
  ARC_AT=$(control-agent-server api POST "/api/conversations/$ARC/archive" --expect 200 --check id eq "$ARC" --check archived_at ne null \
    --check execution_status eq finished --check runtime_info.runtime_status eq available --save F04.archive/archive --field archived_at)
  control-agent-server state cat "server/workspace/conversations/${ARC//-/}/meta.json" --max-chars 200 --check archived_at eq "$ARC_AT"
  control-agent-server api GET "/api/conversations/$ARC" --expect 200 --check archived_at eq "$ARC_AT" --quiet --save F04.archive/get
  control-agent-server api GET /api/conversations --query ids="$ARC" --check 0.archived_at eq "$ARC_AT" --quiet
  control-agent-server api GET /api/conversations/count --check . eq $((NA0 - 1)) --save F04.archive/count-default
  control-agent-server api GET /api/conversations/count --query archived=true --check . eq $((NZ0 + 1)) --save F04.archive/count-archived
  control-agent-server api GET /api/conversations/search --query limit=100 --check items not-contains "$ARC" --quiet --save F04.archive/search-default
  control-agent-server api GET /api/conversations/search --query archived=true --query limit=100 --check items contains "$ARC" \
    --check items.0.archived_at ne null --quiet --save F04.archive/search-archived
  control-agent-server api GET /api/conversations/search --query archived=true --query status=finished --check items contains "$ARC" --quiet
  control-agent-server api GET /api/conversations/search --query archived=true --query status=idle --check items not-contains "$ARC" --quiet
  control-agent-server api GET /api/conversations/count --query archived=true --query status=finished --check . ge 1
  control-agent-server api POST "/api/conversations/$ARC/archive" --expect 200 --check archived_at eq "$ARC_AT" --quiet --save F04.archive/repeat
  control-agent-server api POST "/api/conversations/$NOPE/archive" --expect 404 --check detail eq 'Conversation not found' --save F04.archive/unknown
  control-agent-server api POST /api/conversations/not-a-uuid/archive --expect 422
  control-agent-server api POST "/api/conversations/$ARC/archive" --auth none --expect 401
  control-agent-server api GET /api/conversations/search --query archived=maybe --expect 422
  control-agent-server api GET /api/conversations/count --query archived=maybe --expect 422
  ```
  The archive answers the `ConversationInfo` (still `finished`, runtime
  `available` on the local runtime) with `archived_at` set, and `meta.json`
  holds the same timestamp. The default search and count drop the
  conversation; `archived=true` lists and counts it, also with a matching
  `status`, while GET and the batch get still return it. A repeated archive
  answers 200 with the first `archived_at` (it only bumps `updated_at`).
- **Archiving a running conversation (`F04.archive-running`).** The hanging
  stub keeps the run in flight while it is archived.
  ```sh
  mkdir -p "$W/qa-arch-run"
  ARUN=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W/qa-arch-run\"}, \"agent\": $HANG_AGENT, \"autotitle\": false, \"initial_message\": {\"role\": \"user\", \"content\": [{\"type\": \"text\", \"text\": \"Wait.\"}]}}" \
    --expect 201 --field id)
  control-agent-server conversation wait "$ARUN" --until running --timeout 30
  test -f "$AGENT_SERVER_VERIFY_RUN/server/workspace/conversations/${ARUN//-/}/owner_lease.json"
  control-agent-server ws start "/sockets/events/$ARUN" --name qa-f04-archive-run --duration 60
  control-agent-server api POST "/api/conversations/$ARUN/archive" --expect 200 --timeout 30 --check archived_at ne null \
    --check execution_status eq paused --quiet --save F04.archive-running/archive
  control-agent-server ws stop qa-f04-archive-run --kinds PauseEvent,InterruptEvent --expect-min 2 --wait 15 --save F04.archive-running/live
  control-agent-server api GET "/api/conversations/$ARUN" --check execution_status eq paused --check archived_at ne null --quiet
  test ! -e "$AGENT_SERVER_VERIFY_RUN/server/workspace/conversations/${ARUN//-/}/owner_lease.json"
  ```
  The archive answers once the run is stopped: the open socket receives a
  `PauseEvent` and an `InterruptEvent`, the conversation reads `paused`, and
  the server closed it, releasing `owner_lease.json`.
- **What an archived conversation allows (`F04.archived-access`).** The
  archived `$ARC` and `$ARUN` from the two bullets above.

  Requires: `F04.archive`, `F04.archive-running`
  ```sh
  control-agent-server api GET "/api/conversations/$ARC/events/search" --query limit=100 --expect 200 --check items contains QA_F04_DONE \
    --quiet --save F04.archived-access/history
  NEV=$(control-agent-server api GET "/api/conversations/$ARC/events/count" --expect 200 --field .)
  test "$NEV" -ge 3
  control-agent-server api POST "/api/conversations/$ARC/events" --json '{"role": "user", "content": [{"type": "text", "text": "QA archived"}], "run": false}' \
    --expect 404 --save F04.archived-access/send
  control-agent-server api POST "/api/conversations/$ARC/run" --expect 404
  control-agent-server api POST "/api/conversations/$ARC/pause" --expect 404
  control-agent-server api PATCH "/api/conversations/$ARC" --json '{"title": "QA archived"}' --expect 404 --save F04.archived-access/patch
  control-agent-server api GET "/api/conversations/$ARC/agent_final_response" --expect 404
  control-agent-server ws listen "/sockets/events/$ARC" --expect-close 4004 --duration 5
  control-agent-server api POST /api/conversations \
    --json "{\"conversation_id\": \"$ARC\", \"workspace\": {\"working_dir\": \"$W/qa-arch\"}, \"agent\": $STUB_AGENT, \"autotitle\": false}" \
    --expect 409 --check detail eq 'Conversation is archived; unarchive it before using its runtime' --save F04.archived-access/create
  control-agent-server api GET "/api/conversations/$ARC/events/count" --check . eq "$NEV"
  control-agent-server api GET "/api/conversations/$ARC" --check title ne 'QA archived' --check archived_at ne null --quiet
  control-agent-server api DELETE "/api/conversations/$ARUN" --expect 200 --check success eq true --save F04.archived-access/delete
  control-agent-server api GET "/api/conversations/$ARUN" --expect 404
  control-agent-server api GET /api/conversations/search --query archived=true --check items not-contains "$ARUN" --quiet
  test ! -e "$AGENT_SERVER_VERIFY_RUN/server/workspace/conversations/${ARUN//-/}"
  test -d "$W/qa-arch-run"
  ```
  Event search and count still read the stored history (the `finish`
  action with `QA_F04_DONE`). Everything that needs the runtime answers
  404 (`Conversation not found: <id>` for a message, `Not Found` for the
  others), a new events socket closes with 4004, and a create with the
  archived id is 409; none of them adds an event or changes the title.
  DELETE removes an archived conversation like any other, keeping its
  workspace.
- **Unarchive (`F04.unarchive`).** `$ARC` comes back without being started.

  Requires: `F04.archived-access`
  ```sh
  NA1=$(control-agent-server api GET /api/conversations/count --field .)
  NZ1=$(control-agent-server api GET /api/conversations/count --query archived=true --field .)
  test ! -e "$AGENT_SERVER_VERIFY_RUN/server/workspace/conversations/${ARC//-/}/owner_lease.json"
  control-agent-server api POST "/api/conversations/$ARC/unarchive" --expect 200 --check id eq "$ARC" --check archived_at eq null \
    --check execution_status eq finished --quiet --save F04.unarchive/unarchive
  control-agent-server state cat "server/workspace/conversations/${ARC//-/}/meta.json" --max-chars 200 --check archived_at eq null
  test ! -e "$AGENT_SERVER_VERIFY_RUN/server/workspace/conversations/${ARC//-/}/owner_lease.json"
  control-agent-server api GET /api/conversations/count --check . eq $((NA1 + 1))
  control-agent-server api GET /api/conversations/count --query archived=true --check . eq $((NZ1 - 1))
  control-agent-server api GET /api/conversations/search --query limit=100 --check items contains "$ARC" --quiet --save F04.unarchive/search-default
  control-agent-server api GET "/api/conversations/$ARC/events/count" --check . eq "$NEV"
  control-agent-server api POST "/api/conversations/$ARC/unarchive" --expect 200 --check archived_at eq null --quiet
  control-agent-server api POST "/api/conversations/$NOPE/unarchive" --expect 404 --check detail eq 'Conversation not found'
  control-agent-server api GET "/api/conversations/$ARC/events/count" --query kind=ActionEvent --check . eq 1
  control-agent-server api POST "/api/conversations/$ARC/events" --json '{"role": "user", "content": [{"type": "text", "text": "QA after unarchive"}], "run": true}' \
    --expect 200 --save F04.unarchive/send
  control-agent-server api GET "/api/conversations/$ARC/events/count" --query kind=ActionEvent --check . eq 2 --until-ok 60
  control-agent-server conversation wait "$ARC" --until finished --timeout 60
  control-agent-server api GET "/api/conversations/$ARC/agent_final_response" --check response eq QA_F04_DONE --save F04.unarchive/final-response
  ```
  Unarchive answers `archived_at: null`, writes it to `meta.json`, and the
  conversation is back in the default search and count with the same status
  and events; unarchive does not load it (no `owner_lease.json`; the event
  count that follows does). A repeat is
  200 again. A message with `run: true` is then accepted and the stub
  finishes a second time.
- **Archive survives a restart (`F04.archive-restart`).** A conversation
  that never ran, archived, then a graceful restart of the run.
  ```sh
  AKEEP=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT, \"autotitle\": false}" --expect 201 --field id)
  AKEEP_AT=$(control-agent-server api POST "/api/conversations/$AKEEP/archive" --expect 200 --check archived_at ne null --field archived_at)
  NZ2=$(control-agent-server api GET /api/conversations/count --query archived=true --field .)
  control-agent-server restart
  control-agent-server api GET "/api/conversations/$AKEEP" --expect 200 --check archived_at eq "$AKEEP_AT" --quiet --save F04.archive-restart/get
  control-agent-server api GET /api/conversations/count --query archived=true --check . eq "$NZ2"
  control-agent-server api GET /api/conversations/search --query archived=true --query limit=100 --check items contains "$AKEEP" --quiet \
    --save F04.archive-restart/search-archived
  control-agent-server api GET /api/conversations/search --query limit=100 --check items not-contains "$AKEEP" --quiet
  control-agent-server api POST /api/conversations \
    --json "{\"conversation_id\": \"$AKEEP\", \"workspace\": {\"working_dir\": \"$W\"}, \"agent\": $OFFLINE_AGENT, \"autotitle\": false}" \
    --expect 409 --check detail eq 'Conversation is archived; unarchive it before using its runtime' --save F04.archive-restart/create
  control-agent-server api POST "/api/conversations/$AKEEP/unarchive" --expect 200 --check archived_at eq null --quiet
  control-agent-server api DELETE "/api/conversations/$AKEEP" --expect 200
  ```
  After the restart the same `archived_at` is read back, the archived
  partition still lists and counts it, the default one does not, and a
  create reusing its id is still 409.
- **Archive in Docker runtime mode (`F04.archive-docker`).**
  Needs: `docker`

  A Docker-mode server like `F12.docker-runtime` (same image and
  `AGENT_SERVER_VERIFY_DOCKER_IMAGE` override); no LLM is called. Without
  a daemon the Docker-mode routes still answer 404 for an unknown id
  (`F12.docker-runtime-contract`).
  ```sh
  IMAGE=${AGENT_SERVER_VERIFY_DOCKER_IMAGE:-ghcr.io/openhands/agent-server:1.55.1-python-minimal}
  docker image inspect "$IMAGE" >/dev/null
  ADK=$(control-agent-server launch --new --name f04-archive-docker --print-run \
    --config-json "$(jq -nc --arg image "$IMAGE" '{conversation_runtime:"docker",conversation_image:$image,enable_browser:false,conversation_container_memory:"1g"}')")
  trap 'control-agent-server stop --run "$ADK" >/dev/null 2>&1 || true' EXIT
  control-agent-server doctor --run "$ADK"
  DCID=$(control-agent-server api POST /api/conversations --run "$ADK" \
    --json '{"agent":{"llm":{"model":"openai/qa-no-call","api_key":"qa-placeholder"},"tools":[]},"autotitle":false}' \
    --expect 201 --timeout 180 --field id --save F04.archive-docker/create)
  control-agent-server api POST "/api/conversations/$DCID/events" --run "$ADK" --expect 200 \
    --json '{"role":"user","content":[{"type":"text","text":"QA_F04_DOCKER_ARCHIVED"}],"run":false}'
  control-agent-server api POST "/api/conversations/$DCID/bash/execute_bash_command" --run "$ADK" \
    --json '{"command":"printf qa-f04-docker > /workspace/qa-f04-docker.txt"}' --expect 200 --check exit_code eq 0
  control-agent-server api POST "/api/conversations/$DCID/archive" --run "$ADK" --expect 200 --timeout 120 \
    --check archived_at ne null --check runtime_info.runtime_status eq missing --quiet --save F04.archive-docker/archive
  control-agent-server api GET "/api/conversations/$DCID/runtime" --run "$ADK" --expect 200 --check runtime_status eq missing
  control-agent-server api GET "/api/conversations/$DCID/events/search" --run "$ADK" --expect 200 \
    --check items contains QA_F04_DOCKER_ARCHIVED --quiet --save F04.archive-docker/history
  ARCHIVED_409='Conversation is archived; unarchive it before using its runtime'
  control-agent-server api POST "/api/conversations/$DCID/run" --run "$ADK" --expect 409 --check detail eq "$ARCHIVED_409" --save F04.archive-docker/run
  control-agent-server api GET "/api/conversations/$DCID/file/download" --run "$ADK" --query path=/workspace/qa-f04-docker.txt \
    --expect 409 --check detail eq "$ARCHIVED_409"
  control-agent-server api POST "/api/conversations/$DCID/runtime/reprovision" --run "$ADK" --expect 409 --check detail eq "$ARCHIVED_409" \
    --save F04.archive-docker/reprovision-refused
  control-agent-server api POST /api/conversations --run "$ADK" \
    --json "{\"conversation_id\":\"$DCID\",\"agent\":{\"llm\":{\"model\":\"openai/qa-no-call\",\"api_key\":\"qa-placeholder\"},\"tools\":[]}}" \
    --expect 409 --check detail eq "$ARCHIVED_409"
  control-agent-server api POST "/api/conversations/$DCID/unarchive" --run "$ADK" --expect 200 --check archived_at eq null \
    --check runtime_info.runtime_status eq missing --quiet --save F04.archive-docker/unarchive
  control-agent-server api GET "/api/conversations/$DCID/runtime" --run "$ADK" --expect 200 --check runtime_status eq missing
  control-agent-server api POST "/api/conversations/$DCID/runtime/reprovision" --run "$ADK" --expect 200 --timeout 180 \
    --check runtime_status eq available --save F04.archive-docker/reprovision
  control-agent-server api GET "/api/conversations/$DCID/file/download" --run "$ADK" --query path=/workspace/qa-f04-docker.txt --expect 200
  control-agent-server api DELETE "/api/conversations/$DCID" --run "$ADK" --expect 200
  control-agent-server stop --run "$ADK"
  ```
  Archive stops the container (runtime `missing`) and keeps the history and
  the workspace; while archived, proxied routes, `/run`, reprovision and a
  create with the same id are 409. Unarchive starts nothing (still
  `missing`); a reprovision then brings the runtime and the file back.
- **Search at scale (`F04.search-at-scale`).** Its own run, so the 2,000
  conversations stay out of the main catalog. A helper seeds them over
  `POST /api/conversations` (eight at a time, offline agent, no first
  message), walks every page in both orders, checks the count, times the
  first and the last page, and samples the server's RSS from `/proc` over 50
  listings. It prints `QA_SCALE_OK` when every check holds and the first
  failure otherwise. About 35 s to seed and check, and 12 s to restart.
  ```sh
  cat > "$F/qa-f04-scale.py" <<'EOF'
  """Seed N conversations over REST, then check search, count and their cost.

  Prints QA_SCALE_OK when every check holds, else the first failure.
  """
  import json, os, statistics, sys, time, urllib.parse, urllib.request
  from concurrent.futures import ThreadPoolExecutor

  n, workspace, server_pid = int(sys.argv[1]), sys.argv[2], int(sys.argv[3])
  first_page_budget_s = float(os.environ.get("QA_FIRST_PAGE_P95_S", "2.0"))
  PAGE, DEEP_FACTOR, RSS_BUDGET_MB = 50, 4.0, 300.0
  URL, KEY = os.environ["AGENT_SERVER_URL"], os.environ["SESSION_API_KEY"]
  AGENT = {
      "llm": {"model": "openai/qa-offline", "api_key": "qa-offline-key",
              "base_url": "http://127.0.0.1:9/v1", "num_retries": 0},
      "tools": [],
  }


  def call(method, path, body=None, **query):
      url = f"{URL}{path}" + (f"?{urllib.parse.urlencode(query)}" if query else "")
      data = None if body is None else json.dumps(body).encode()
      request = urllib.request.Request(url, data=data, method=method, headers={
          "X-Session-API-Key": KEY, "Content-Type": "application/json"})
      with urllib.request.urlopen(request, timeout=120) as response:
          return json.loads(response.read())


  def check(ok, message):
      if not ok:
          print(f"QA_SCALE_FAIL {message}")
          sys.exit(1)


  def create(_):
      body = {"workspace": {"working_dir": workspace}, "agent": AGENT, "autotitle": False}
      return call("POST", "/api/conversations", body)["id"]


  def walk(sort_order):
      seen, page_id = [], None
      for _ in range(n // PAGE + 10):
          query = {"limit": PAGE, "sort_order": sort_order}
          if page_id:
              query["page_id"] = page_id
          body = call("GET", "/api/conversations/search", **query)
          seen += [(item["id"], item["created_at"]) for item in body["items"]]
          page_id = body.get("next_page_id")
          if not page_id:
              return seen
      check(False, f"{sort_order}: next_page_id never ended")


  def last_page_id():
      page_id, previous = None, None
      while True:
          query = {"limit": PAGE, "sort_order": "CREATED_AT_DESC"}
          if page_id:
              query["page_id"] = page_id
          previous, page_id = page_id, call("GET", "/api/conversations/search", **query).get("next_page_id")
          if not page_id:
              return previous


  def p95_search(**extra):
      samples = []
      for _ in range(10):
          start = time.monotonic()
          call("GET", "/api/conversations/search", limit=PAGE, sort_order="CREATED_AT_DESC", **extra)
          samples.append(time.monotonic() - start)
      return statistics.quantiles(samples, n=20)[-1]


  def rss_mb():
      with open(f"/proc/{server_pid}/status") as status:
          line = next(line for line in status if line.startswith("VmRSS:"))
      return int(line.split()[1]) / 1024


  start = time.monotonic()
  with ThreadPoolExecutor(8) as pool:
      seeded = set(pool.map(create, range(n)))
  print(f"seeded {len(seeded)} conversations in {time.monotonic() - start:.1f} s")
  check(len(seeded) == n, f"seeded {len(seeded)} distinct ids, wanted {n}")

  for order, descending in (("CREATED_AT_DESC", True), ("CREATED_AT", False)):
      listed = walk(order)
      ids = [i for i, _ in listed]
      check(len(ids) == n and set(ids) == seeded, f"{order}: listed {len(ids)} ({len(set(ids))} distinct), seeded {n}")
      stamps = [t for _, t in listed]
      pairs = list(zip(stamps, stamps[1:]))
      bad = next((p for p in pairs if (p[0] < p[1] if descending else p[0] > p[1])), None)
      check(bad is None, f"{order}: out of order at {bad}")
  check(call("GET", "/api/conversations/count") == n, "count differs from the seeded number")

  first = p95_search()
  deep = p95_search(page_id=last_page_id())
  print(f"first page p95 {first * 1000:.0f} ms, last page p95 {deep * 1000:.0f} ms")
  check(first < first_page_budget_s, f"first page p95 {first:.3f} s over {first_page_budget_s} s")
  check(deep < first * DEEP_FACTOR, f"last page p95 {deep:.3f} s over {DEEP_FACTOR}x the first page")

  before, peak = rss_mb(), 0.0
  for _ in range(50):
      call("GET", "/api/conversations/search", limit=PAGE, sort_order="CREATED_AT_DESC")
      peak = max(peak, rss_mb())
  print(f"server RSS {before:.0f} MB before 50 listings, peak {peak:.0f} MB")
  check(peak - before < RSS_BUDGET_MB, f"RSS grew {peak - before:.0f} MB over 50 listings")
  print("QA_SCALE_OK")
  EOF
  SRUN=$(control-agent-server launch --new --name f04-search-scale --print-run)
  trap 'control-agent-server stop --run "$SRUN" >/dev/null' EXIT
  control-agent-server doctor --run "$SRUN"
  SW="$SRUN/fixtures/qa-f04-scale-ws"
  mkdir -p "$SW"
  control-agent-server exec --run "$SRUN" --timeout 900 --expect-output QA_SCALE_OK --save F04.search-at-scale/probe \
    -- python3 "$F/qa-f04-scale.py" 2000 "$SW" "$(jq -r .pid "$SRUN/run.json")"
  control-agent-server restart --run "$SRUN"
  control-agent-server api GET /api/conversations/count --run "$SRUN" --check . eq 2000 --save F04.search-at-scale/count-after-restart
  control-agent-server api GET /api/conversations/search --run "$SRUN" --query limit=50 --check items len-eq 50 --check next_page_id exists
  control-agent-server stop --run "$SRUN"
  ```
  The helper's output names the seeding time, both p95 latencies and the RSS
  before and at peak. `QA_FIRST_PAGE_P95_S` raises the first-page budget on a
  slow machine; the last-page ratio and the RSS budget hold everywhere. A
  listing that went O(N) per page, a cursor that rescans from the start, a
  duplicate or missing page, an ignored `sort_order` or a listing that
  materializes the whole store per call fails here.

## Gotchas

- A create with `initial_message` always starts a run (`initial_message.run`
  is ignored, `F04.create-initial-message-run-false`), and the create response
  is composed right after the run is scheduled, so it may still say `idle`. Wait with `conversation wait`. To
  create without running, omit `initial_message` and post the message to
  `.../events` with `"run": false`; `conversation start --prompt ... --no-run`
  does exactly that.
- `GET`, `search` and the batch get read the autosaved `base_state.json`
  snapshot (plus `meta.json`), not live memory. Changes applied in place
  without an autosave (start-time secrets, `POST .../secrets`) stay invisible
  until the next state save: see `F04.create-secrets-get`.
- Secrets never come back: `agent.llm.api_key` is `null` in REST responses
  (the masked value is re-parsed as "no secret") and `**********` in the
  socket's `full_state` frame. Assert with `ne`, never by printing a key.
- `next_page_id` is the 32-hex form of the next item's id, while items carry
  dashed ids. An unknown `page_id` silently restarts at the first page instead
  of failing.
- Search never drops an unreadable record: a conversation whose `meta.json`
  does not parse (`reason: "metadata"`) or whose `base_state.json` is missing
  or invalid (`reason: "state"`) is listed in the page's `broken_items` (id,
  title, timestamps, tags, reason) instead of `items`, and takes a slot of
  `limit` (a `limit=1` page can hold no `items` and one broken item).
  `count` includes them, so on a damaged store `count` equals `items` plus
  `broken_items` of an unfiltered listing. With a `status` filter, search
  and count both keep a `reason: "state"` record under the status the
  catalog holds for it (`idle` when `base_state.json` is missing or its
  `execution_status` cannot be read) and both leave out a
  `reason: "metadata"` record, which has no status, so `count?status=`
  equals `items` plus `broken_items` of the filtered listing
  (`F04.search-filter`). DELETE removes such a record's directory (see
  `F31.search-unreadable-record`).
- `agent.agent_context.skills` is trimmed to `[]` on every route unless
  `include_skills=true`; the stored agent keeps them.
- Unknown ids: GET, PATCH, DELETE and `agent_final_response` are 404, as
  the OpenAPI document lists; a repeated DELETE is 404 too.
- `GET /api/conversations` takes at most 99 ids; more are a 422 (see
  `F04.batch-get-limit`). Repeat `--query ids=...` once per id.
- PATCH `tags` replaces the whole map; PATCH `title` alone leaves tags alone.
  A set title stops autotitle. PATCH, DELETE and `agent_final_response` load
  (hydrate) a cold conversation, which claims its `owner_lease.json`; GET,
  search, count and the batch get do not (`F04.read-no-hydrate`).
- Autotitle is a separate background LLM call after the first user message; it
  emits no event, so poll `title` (bounded) after the run. It uses
  `title_llm_profile` when that profile loads, else the agent's LLM, else the
  truncated message; an unknown profile is only a log warning. The profile is
  loaded by name when the first user message arrives, not at create time.
- With no `title_llm_profile`, the title call runs on the agent's own LLM
  and is metered on its usage entry, so the `stats` update it emits replaces
  the turn's `per_turn_token` whenever the title finishes after the turn
  ([#7583](https://github.com/OpenHands/software-agent-sdk/issues/7583),
  `F04.title-usage`). On DeepSeek flash with a one-line prompt, the title
  finished last in 5 of 7 first turns on 2026-12-16 (`per_turn_token` 195 to
  225 after 3910 to 10243); `F04.title-usage` forces that order with a held
  stub. The conversation's GET keeps the turn's value.
- Observability headers fill in body fields the request leaves unset: a body
  `observability_span_name`, `observability_tags` or
  `observability_parent_span_context` silently wins over its header, and
  header metadata is merged under the body's keys. None of them appear in
  `ConversationInfo`; read `meta.json`.
- The 422 sanitizer redacts by key name inside `detail[].input`. Never post a
  real key in a negative test.
- `parent_conversation_id` needs the same `working_dir` as the parent. DELETE
  does not cascade: children keep a dangling `parent_conversation_id`, and a
  worktree and its `openhands/<id>` branch stay behind.
- An events socket that was already open during a DELETE gets a 4004 close
  before the DELETE answers, and before the run is paused, so it sees no
  pause or interrupt frames (`F04.delete`); new connections get 4004 too
  (`F06.ws-delete-close`).
- Saved LLM profiles cannot be named in `agent_settings`; start from one with
  `agent_profile_id` (an Agent Profile whose `llm_profile_ref` names it), as
  in `F04.create-agent-profile`.
- Default tools (`tools: null`) need `tmux` for the terminal and Chromium for
  the browser; `"tools": []` (`--tools none`) keeps `finish` and `think` only.
  Give stub and offline agents `"num_retries": 0`, or an LLM error retries for
  minutes.
- A relative `working_dir` is resolved against the server's working directory
  (the run's `server/`), not the caller's.
- The start request has no title field; `conversation start --title` sends a
  PATCH right after the create.
- Harness traps: `ws listen --until FIELD=VALUE` asserts only together with
  `--until-kind`; without it a listen that never sees the frame still passes.
  `ws stop --contains` fails when nothing matches, but add `--wait` so a frame
  still in flight is not missed. `api --check items contains X` matches X
  anywhere in an item's JSON, including another conversation's link fields.
- Archive is not delete and not runtime expiration: it keeps history and
  workspace, hides the conversation from the default search and count, and
  releases the runtime (a running conversation is paused and interrupted).
  Search and count with `archived=true` return only archived conversations,
  so a client that needs all of them queries both partitions. While
  archived, only catalog reads (GET, the batch get, search, count), event
  reads (search, count, get), archive, unarchive and DELETE work; PATCH
  (title and tags) is 404 too, so unarchive before renaming.
- A create that reuses an archived conversation's id is 409, not the 200
  of `F04.create-idempotent`; unarchive first. Unarchive starts nothing:
  the next message or `/run` loads the conversation.
- A create reserves one `max_concurrent_runs` slot while it initializes, so a
  full server answers 429 even for a create without a prompt (driven in the
  run family).
- Agent Canvas does not call the archive routes or the `archived` filter: it
  keeps its own archive state (conversation tags and local storage) and hides
  conversations whose runtime is missing. Moving Canvas onto `archived_at`
  is OpenHands/OpenHands#17374.
