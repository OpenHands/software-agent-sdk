# Conversation mentions

A mention is a markdown link to another conversation,
`[Title](conversation:<id hex>)`: the text is the conversation's title when it
was written, so the message still reads well anywhere, and a UI shows the link
as a way to open that conversation. Mentions are ordinary message text: there
is no new event and no new route.

The agent works with mentions through two read-only tools, picked like any
other tool (an agent profile's `tools`, or `--tools` here): neither is in the
standard set, so an agent has them only when the user picks them.
`find_conversations` lists the user's conversations on this server whose title
holds every query word, newest activity first, each as a mention with its
status and last activity; the conversation itself is left out. Given a
`pull_request` (a URL, `owner/repo#number` or a bare number) it lists only the
conversations whose `prs` tag holds that pull request, an exact match, case
aside for owner and repo; a bare number matches it in any repository. The
server records `prs` on project members (F36); on any other conversation it is
an ordinary client tag.
`read_conversation` gives the latest messages and `finish` texts of a
conversation named by a mention or an id, oldest first, without tool calls; an
agent message edited with `edit_message` (F39) reads as its latest edit,
marked `edited`. Both carry the same system-prompt guidance: when the agent
refers to another conversation it writes its mention. The tools read this
server's own REST API (`GET /api/conversations/search`,
`GET /api/conversations/{id}`, `GET /api/conversations/{id}/events/search`)
and never send or run anything. They load no Projects code; Projects give
`read_conversation` to their coordinator and workers on their own (F36).

Source: `openhands-sdk/openhands/sdk/conversation/types.py` (`conversation_mention`), `openhands-tools/openhands/tools/conversation_mentions/`, `openhands-agent-server/openhands/agent_server/tool_router.py`

Needs: `llm`

Routes: none of its own (the catalog is F27's; the tools read routes mapped in F04 and F06)

## Sub-features

- `F38.catalog`: `GET /api/tools/catalog` lists `find_conversations` and `read_conversation` as `user_selectable`, with a description, and not `in_default_set`.
- `F38.picked`: no conversation gets either tool unasked (the standard set leaves them out, `F38.catalog`, and no switch adds them); one started naming them has both. `GET /api/settings/experimental` lists no `conversation_mentions` switch.
- `F38.find`: an agent asked which conversation is about a topic calls `find_conversations` and its answer holds that conversation's mention, `(conversation:<hex>)`.
- `F38.find-pr`: an agent asked which conversation opened a pull request,
  given its URL, calls `find_conversations` with `pull_request`, and its answer
  holds the mention of the conversation whose `prs` tag holds it, not one that
  opened another pull request with the same number.
- `F38.read`: an agent given a mention in the user's message and asked what that conversation concluded calls `read_conversation`, whose result holds the other conversation's message text.
- `F38.read-only`: reading a conversation adds no event to it and leaves its status as it was.

## How to get to it (agent POV)

- Agent tools (registered by the agent-server, not in the standard set):
  `find_conversations` `{"query"?, "pull_request"?, "limit"?}` and
  `read_conversation` `{"conversation", "limit"?}` from
  `openhands.tools.conversation_mentions`. A client picks them by name in the
  agent's `tools`; ACP agents run their own tools.
- REST: `GET /api/tools/catalog` (owned by F27) offers them.

## Driving it with control-agent-server

Preconditions:

- A baseline run is live and exported, and `doctor` is ok. The block below
  activates the DeepSeek profile (`$DEEPSEEK_API_KEY`) for the model-backed
  bullets and makes the conversation they look for.

  ```sh
  control-agent-server llm preset deepseek
  TARGET=$(control-agent-server conversation start --no-autotitle --tools none --title 'QA_F38 Fix the Safari export button' --print-id)
  control-agent-server api POST "/api/conversations/$TARGET/events" \
    --json '{"role":"user","content":[{"type":"text","text":"QA_F38_NOTE The fix was to debounce the click handler."}],"run":false}' --expect 200
  TARGET_HEX=$(printf %s "$TARGET" | tr -d -)
  ```

- **Picked, not given (`F38.catalog`, `F38.picked`).**
  ```sh
  control-agent-server api GET /api/tools/catalog --save F38.catalog/catalog --field . \
    | jq -e '[.tools[] | select(.name == "find_conversations" or .name == "read_conversation")
             | select(.user_selectable and (.in_default_set | not) and (.description | length > 0))] | length == 2'
  OFF=$(control-agent-server conversation start --no-autotitle --tools none --print-id)
  control-agent-server api GET "/api/conversations/$OFF" --check agent.tools len-eq 0 --save F38.picked/none
  ON=$(control-agent-server conversation start --no-autotitle --tools find_conversations,read_conversation --print-id)
  control-agent-server api GET "/api/conversations/$ON" --check agent.tools len-eq 2 \
    --check agent.tools.0.name eq find_conversations --check agent.tools.1.name eq read_conversation --save F38.picked/tools
  control-agent-server api GET /api/settings/experimental --check . not-contains conversation_mentions
  ```
  The standard set leaves both tools out, a conversation with no tools gets
  none added, naming them gives both, and the experimental list has no
  switch for them.
- **Model-backed: the agent finds and links a conversation (`F38.find`).**
  Needs: `llm`
  Requires: `F38.picked`
  ```sh
  FC=$(control-agent-server conversation start --no-autotitle --tools find_conversations,read_conversation --print-id)
  control-agent-server conversation send "$FC" --wait --timeout 300 --text 'Which of my conversations is about the QA_F38 Safari export button? Link it in your answer.'
  control-agent-server conversation events "$FC" --kinds ActionEvent --contains find_conversations --expect-min 1
  control-agent-server conversation events "$FC" --kinds ObservationEvent --contains "conversation:$TARGET_HEX" --expect-min 1 \
    --save F38.find/observation
  control-agent-server conversation events "$FC" --kinds MessageEvent,ActionEvent --contains "(conversation:$TARGET_HEX)" --expect-min 1 \
    --save F38.find/answer
  ```
  The tool's result lists the target as a mention, and the agent's answer
  (a plain message or its `finish`) repeats it as a link.
- **Model-backed: the agent finds a conversation by its pull request (`F38.find-pr`).**
  Needs: `llm`
  Requires: `F38.picked`
  ```sh
  control-agent-server api PATCH "/api/conversations/$TARGET" \
    --json '{"tags":{"prs":"qa-f38/qa-repo#40,qa-f38/qa-repo#41"}}' --expect 200
  DECOY=$(control-agent-server conversation start --no-autotitle --tools none --title 'QA_F38 Decoy' --print-id)
  control-agent-server api PATCH "/api/conversations/$DECOY" \
    --json '{"tags":{"prs":"qa-f38/other-repo#41"}}' --expect 200
  FP=$(control-agent-server conversation start --no-autotitle --tools find_conversations --print-id)
  control-agent-server conversation send "$FP" --wait --timeout 300 \
    --text 'Which of my conversations opened https://github.com/qa-f38/qa-repo/pull/41 ? Link it in your answer.'
  control-agent-server conversation events "$FP" --kinds ActionEvent --contains pull_request --expect-min 1 \
    --save F38.find-pr/call
  control-agent-server conversation events "$FP" --kinds ObservationEvent \
    --contains "conversation:$TARGET_HEX" --expect-min 1 --save F38.find-pr/observation
  control-agent-server conversation events "$FP" --kinds ObservationEvent \
    --contains "$(printf %s "$DECOY" | tr -d -)" --expect-count 0
  control-agent-server conversation events "$FP" --kinds MessageEvent,ActionEvent \
    --contains "(conversation:$TARGET_HEX)" --expect-min 1 --save F38.find-pr/answer
  ```
  The target's tag is set by hand here, as any client may on a conversation
  outside a project; F36's `F36.pull-requests` shows the server recording it
  for a project member. The decoy opened #41 in another repository, so the
  tool leaves it out.
- **Model-backed: the agent reads a mentioned conversation (`F38.read`, `F38.read-only`).**
  Needs: `llm`
  Requires: `F38.picked`
  ```sh
  BEFORE=$(control-agent-server api GET "/api/conversations/$TARGET/events/count" --field .)
  RC=$(control-agent-server conversation start --no-autotitle --tools read_conversation --print-id)
  control-agent-server conversation send "$RC" --wait --timeout 300 \
    --text "What did [the export fix](conversation:$TARGET_HEX) conclude? Answer in one sentence."
  control-agent-server conversation events "$RC" --kinds ObservationEvent --contains QA_F38_NOTE --expect-min 1 \
    --save F38.read/observation
  control-agent-server api GET "/api/conversations/$TARGET/events/count" --check . eq "$BEFORE"
  control-agent-server api GET "/api/conversations/$TARGET" --check execution_status eq idle --save F38.read-only/status
  ```
  The agent read the other conversation's note, and that conversation has
  the same number of events and is still idle: reading sends and runs nothing.

## Gotchas

- `find_conversations` matches words in titles, and pull requests only
  through the `prs` tag: a conversation outside a project that opened a pull
  request has no such tag unless a client set it, so the tool cannot find it
  by that pull request.
- A `query` matches words in titles only. A conversation started
  with `--no-autotitle` and no `--title` has no title, so it lists as
  `untitled conversation` and never matches a query.
- The tools reach their server through `OH_INTERNAL_SERVER_URL`, which the
  server sets to its own address when it starts (the seam
  `start_child_conversation` uses). A tool call that cannot reach the server
  points at that variable.
- A conversation has the tools saved with its agent, so one saved with
  both tools keeps them after a restart. A `conversation_mentions` key in
  `settings.json` `experimental_features` is ignored: it adds no tool and is
  not listed.
- Agent Canvas renders mentions as links and offers a `#` picker in the composer (OpenHands/OpenHands#19921); an agent can read a picked mention only if it has `read_conversation`. Canvas shows the links and the picker only while a `conversation_mentions` experimental switch is on, and this server lists no such switch, so on this server Canvas shows mentions as plain text and the picker never opens (outside Projects). The Canvas follow-up is OpenHands/OpenHands#20697 (PR OpenHands/OpenHands#20698).
