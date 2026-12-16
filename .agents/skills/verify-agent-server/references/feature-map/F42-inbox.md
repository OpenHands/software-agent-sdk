# Inbox: every conversation by what it needs from the user

The inbox groups every conversation on the server by what it needs from the
user: `needs_you` (waiting for confirmation, paused, error, stuck, or its last
turn asked the user something), `working` (running), `idle` (finished or never
run, not resolved) and `resolved`. Each conversation's `attention` is derived
from its `execution_status` and four tags the server keeps: `turn`
(`asking` or `finished`), `ask` (the question, in one line), `resolved`
(`user` or `auto`) and `resolvenote` (why the server resolved it). The tags
are written by the same outcome subscriber Projects uses for its board: when a
run finishes, the resolution judge (the `resolution_judge` LLM profile, made
from the conversation's own LLM on first use) reads the agent's last reply and
says whether it waits on the user (`turn=asking`) or leaves nothing for them
(`resolved=auto`, note such as `1.00 nothing`). A new user message removes the
tags. `GET /api/inbox` counts every group and lists one group's page from the
conversation catalog: it reads no event log and loads no conversation state.

The inbox is an experimental feature, `inbox`, off by default. While it is
off, every `/api/inbox` route answers 404, nothing follows a conversation that
is not a project's member, and `turn`, `ask`, `resolved` and `resolvenote` are
ordinary client tags. Turned on, the server follows the conversations that are
live at once and every other one when it next goes live; the four tags become
the server's on every conversation: a client `PATCH` keeps their values, and a
start or fork that names one is 422. A project's member is followed with
Projects on whatever this switch says (F36).

Source: `openhands-agent-server/openhands/agent_server/inbox_router.py`, `openhands-agent-server/openhands/agent_server/attention_service.py`, `openhands-agent-server/openhands/agent_server/conversation_attention.py`, `openhands-agent-server/openhands/agent_server/conversation_outcome.py`, `openhands-agent-server/openhands/agent_server/conversation_turns.py`, `openhands-agent-server/openhands/agent_server/resolution_judge.py`, `openhands-agent-server/openhands/agent_server/experimental_features_router.py`, `clients/typescript/src/client/inbox-client.ts`

Needs: `llm`

Routes: `GET /api/inbox`, `POST /api/inbox/{conversation_id}/resolve`,
`POST /api/inbox/{conversation_id}/reopen`

The inbox also changes routes other families own: the server-owned tags on a
start (F04) and a tag `PATCH` (F04), and following live conversations when
the switch is turned on (`PATCH /api/settings/experimental/inbox`, F18).

## Sub-features

- `F42.flag`: with `inbox` off, `GET /api/inbox` is 404 with a detail naming the `inbox` feature; `PATCH /api/settings/experimental/inbox` `{"enabled": true}` turns it on and the inbox answers 200 with `counts` for all four groups and no `items`.
- `F42.asking`: a plain conversation (no project) whose agent ends its turn on a question for the user is listed under `group=needs_you` with `attention: asking` and the question in `ask`, once the judge has read the reply.
- `F42.resolved`: a plain conversation whose agent answers and leaves nothing for the user is listed under `group=resolved` with `resolved: auto` and a `resolve_note`.
- `F42.reopened`: a user message in a resolved or asking conversation removes its attention tags; after the run the judge decides again.
- `F42.user-resolve`: `POST /api/inbox/{id}/resolve` resolves any conversation for the user (`resolved: user`, the judge's note dropped), `POST .../reopen` removes both, both answer 204 and are idempotent; an unknown id is 404.
- `F42.paging`: `limit` and `next_page_id` page one group newest-updated first, while `counts` always cover every page.
- `F42.client-tags`: with the inbox on, a tag `PATCH` keeps the server's `turn`/`ask`/`resolved`/`resolvenote` and changes the client's other tags; a start that names `resolved` is 422.
- `F42.live-on`: a conversation that is live when the inbox is turned on is followed from then on: its next finished turn gets a `turn` tag.
- `F42.ts-client`: the TypeScript `InboxClient` reads the counts and a group's page, and resolves and reopens a conversation, on the built package.

## How to get to it (agent POV)

- REST: `GET /api/inbox` with `group` (`needs_you`, `working`, `idle`,
  `resolved`; leave it out for the counts alone), `page_id` and `limit`
  (1 to 100, default 20) returns `{counts, group, items, next_page_id}`.
  Items carry `conversation_id`, `title`, `execution_status`, `attention`
  (`asking` sits in `needs_you`), `ask`, `resolved`, `resolve_note`,
  `project_id`, `parent_conversation_id`, `tags`, `created_at`, `updated_at`.
- REST: `POST /api/inbox/{conversation_id}/resolve` and `.../reopen` (204).
- REST: `GET /api/settings/experimental` and
  `PATCH /api/settings/experimental/inbox` (owned by F18) switch the inbox.
- The routes are experimental and left out of the OpenAPI document.
- TypeScript client: `InboxClient.getInbox({group, pageId, limit})`,
  `resolveConversation(id)`, `reopenConversation(id)`, with
  `ConversationAttention`, `InboxGroup` and `INBOX_GROUPS`.

## Driving it with control-agent-server

Preconditions:

- A baseline run is live and exported, and `doctor` is ok. The block below
  activates the DeepSeek profile (`$DEEPSEEK_API_KEY`); the judge runs on it.

  ```sh
  control-agent-server llm preset deepseek
  ```

- **The switch (`F42.flag`).**
  ```sh
  control-agent-server api GET /api/inbox --expect 404 --check detail contains inbox --save F42.flag/off
  LIVE=$(control-agent-server conversation start --no-autotitle --tools none --print-id)
  control-agent-server api PATCH /api/settings/experimental/inbox --json '{"enabled": true}' \
    --expect 200 --check enabled eq true
  control-agent-server api GET /api/inbox --expect 200 --check counts.idle ge 1 \
    --check counts.needs_you eq 0 --check items len-eq 0 --save F42.flag/on
  ```
  `LIVE` was started before the switch, without a run.
- **A question needs the user (`F42.asking`).**
  Requires: `F42.flag`
  ```sh
  ASK=$(control-agent-server conversation start --no-autotitle --tools none --wait --print-id \
    --prompt 'I want a logo. Before you do anything, ask me one question: should it be red or blue? Then stop and wait for my answer.')
  control-agent-server api GET /api/inbox --query group=needs_you --until-ok 120 \
    --check items.0.conversation_id eq "${ASK//-/}" --check items.0.attention eq asking \
    --check items.0.ask contains blue --save F42.asking/needs-you
  ```
  The judge runs after the run finishes, so the tags can lag the status by a
  few seconds: `turn=finished` first, then `turn=asking`.
- **An answer with nothing left resolves (`F42.resolved`).**
  Requires: `F42.flag`
  ```sh
  DONE=$(control-agent-server conversation start --no-autotitle --tools none --wait --print-id \
    --prompt 'What is 2 + 2? Answer with just the number.')
  control-agent-server api GET /api/inbox --query group=resolved --until-ok 120 \
    --check items.0.conversation_id eq "${DONE//-/}" --check items.0.resolved eq auto \
    --check items.0.resolve_note exists --save F42.resolved/resolved
  ```
- **A user message reopens (`F42.reopened`).**
  Requires: `F42.asking`
  ```sh
  control-agent-server conversation send "$ASK" --text 'Blue.' --wait
  control-agent-server api GET "/api/conversations/$ASK" --until-ok 120 --check tags.turn exists \
    --check tags.ask missing --save F42.reopened/after-answer
  ```
  The answer cleared `turn=asking` and its question; the new turn's tags come
  from the judge again (`finished`, often with `resolved=auto`).
- **The user resolves and reopens (`F42.user-resolve`).**
  Requires: `F42.flag`
  ```sh
  control-agent-server api POST "/api/inbox/$LIVE/resolve" --expect 204
  control-agent-server api POST "/api/inbox/$LIVE/resolve" --expect 204
  control-agent-server api GET "/api/conversations/$LIVE" --check tags.resolved eq user --save F42.user-resolve/resolved
  control-agent-server api POST "/api/inbox/$LIVE/reopen" --expect 204
  control-agent-server api GET "/api/conversations/$LIVE" --check tags.resolved missing
  control-agent-server api POST /api/inbox/00000000000000000000000000000000/resolve --expect 404
  ```
- **Paging (`F42.paging`).**
  Requires: `F42.flag`
  ```sh
  OLDER=$(control-agent-server conversation start --no-autotitle --tools none --print-id)
  NEWER=$(control-agent-server conversation start --no-autotitle --tools none --print-id)
  NEXT=$(control-agent-server api GET /api/inbox --query group=idle --query limit=1 --check items len-eq 1 \
    --check items.0.conversation_id eq "${NEWER//-/}" --check next_page_id exists --field next_page_id)
  control-agent-server api GET /api/inbox --query group=idle --query limit=1 --query page_id="$NEXT" \
    --check items len-eq 1 --check items.0.conversation_id eq "${OLDER//-/}" --check counts.idle ge 2 --save F42.paging/second
  ```
- **The server's tags (`F42.client-tags`).**
  Requires: `F42.resolved`
  ```sh
  control-agent-server api PATCH "/api/conversations/$DONE" --json '{"tags": {"team": "web"}}' --expect 200
  control-agent-server api GET "/api/conversations/$DONE" --check tags.team eq web --check tags.resolved exists \
    --save F42.client-tags/kept
  if control-agent-server conversation start --no-autotitle --tools none --tag resolved=user --print-id \
    > "$AGENT_SERVER_VERIFY_RUN/f42-start.json" 2>&1; then false; fi
  grep -q "leave out 'resolved'" "$AGENT_SERVER_VERIFY_RUN/f42-start.json"
  ```
- **Live conversations are followed once it is on (`F42.live-on`).**
  Requires: `F42.flag`
  ```sh
  control-agent-server conversation send "$LIVE" --text 'Say hello in one word.' --wait
  control-agent-server api GET "/api/conversations/$LIVE" --until-ok 120 --check tags.turn exists \
    --save F42.live-on/tagged
  ```
- **TypeScript client (`F42.ts-client`).**
  Needs: `node`
  Requires: `F42.resolved`
  ```sh
  test -f clients/typescript/dist/clients.js || (cd clients/typescript && npm ci && npm run build)
  cat > "$AGENT_SERVER_VERIFY_RUN/qa-f42-ts.mjs" <<'JS'
  import assert from 'node:assert/strict';
  import { resolve } from 'node:path';
  import { pathToFileURL } from 'node:url';

  const dist = (file) => pathToFileURL(resolve('clients/typescript/dist', file)).href;
  const { InboxClient } = await import(dist('clients.js'));
  const inbox = new InboxClient({ host: process.env.AGENT_SERVER_URL, apiKey: process.env.SESSION_API_KEY });
  const done = process.env.QA_F42_DONE.replaceAll('-', '');

  const counts = (await inbox.getInbox()).counts;
  assert.ok(counts.resolved >= 1);
  const resolved = await inbox.getInbox({ group: 'resolved', limit: 100 });
  assert.ok(resolved.items.some((item) => item.conversation_id === done));
  await inbox.reopenConversation(done);
  const idle = await inbox.getInbox({ group: 'idle', limit: 100 });
  assert.ok(idle.items.some((item) => item.conversation_id === done));
  await inbox.resolveConversation(done);
  const again = await inbox.getInbox({ group: 'resolved', limit: 100 });
  assert.equal(again.items.find((item) => item.conversation_id === done)?.resolved, 'user');
  console.log(JSON.stringify({ ok: true, counts }));
  JS
  control-agent-server exec --env QA_F42_DONE="$DONE" --save F42.ts-client/program -- \
    node "$AGENT_SERVER_VERIFY_RUN/qa-f42-ts.mjs"
  ```

## Gotchas

- The judge is an extra model call after every finished turn of every
  conversation, on the `resolution_judge` profile. With no LLM it cannot run:
  the turn is recorded as `finished` and nothing resolves.
- A project coordinator's turns are recorded but never judged or resolved.
- Old conversations have no attention tags until their next turn: they are
  `idle` (or `needs_you`/`working` by status). Nothing reads their logs.
- Turning the inbox off stops following at the next check; tags already
  written stay and become ordinary client tags again.
