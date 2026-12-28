# MCP client and tools

A Python program gives an agent Model Context Protocol servers with `Agent(mcp_config={"name": MCPServer(...)})`: a local server started as a subprocess (`command`, `args`, `env`, `cwd`; stdio transport), or a remote one reached over streamable HTTP or SSE (`url`, `transport`, `headers`, `auth`). When the conversation initializes the agent, the SDK opens one FastMCP client for all enabled servers on a background event loop, lists their tools, and turns each MCP tool into an `MCPToolDefinition` whose JSON schema becomes the model-facing tool (with `summary` and, when a security analyzer is set, `security_risk` added). Tool names are the MCP names, prefixed with `<server>_` when there are several servers. A call validates the model's arguments against the schema, expands `$VAR` secret references from the conversation, sends `tools/call` over the same client connection, and returns an `MCPToolObservation` with text and images (secrets masked, errors as `is_error`). The connection is kept between calls, is reconnected once if it drops, and follows `notifications/tools/list_changed`. The client negotiates the protocol with each server when it connects: the sessionless `server/discover` protocol with a server that answers it, the `initialize` handshake and one MCP session with any other server and over SSE. Remote servers can authenticate with a bearer token, API key, basic auth, custom header or OAuth 2 (dynamic client registration and token refresh against the discovered token endpoint). A server that fails to start is logged and skipped; the conversation continues without its tools.

Source: `openhands-sdk/openhands/sdk/mcp/`, `openhands-sdk/openhands/sdk/agent/base.py`, `openhands-sdk/openhands/sdk/conversation/impl/local_conversation.py`, `openhands-sdk/openhands/sdk/skills/utils.py` (MCP variable expansion)

Needs: `llm` (examples), `uvx` and `node` (example 07's `fetch` and `repomix` servers), `network` (example 07 reads GitHub, example 08 reaches Notion)

Examples: `examples/01_standalone_sdk/07_mcp_integration.py`, `examples/01_standalone_sdk/08_mcp_with_oauth.py`

## Sub-features

- `S09.config-model`: `MCPServer` forbids unknown fields, requires `command` for stdio and `url` for remote transports, refuses `auth` together with an explicit `Authorization` header, and `coerce_mcp_config` also accepts the external `{"mcpServers": {...}}` shape while `create_mcp_tools` rejects it. Unit: `tests/sdk/mcp/test_create_mcp_tool.py` (`test_create_mcp_tools_rejects_external_config_shapes`). Example: none. Real-LLM: none.
- `S09.config-secrets`: `env`, `headers` and credential values are `SecretStr`, redacted in dumps unless a cipher is in context, round-trip through encrypted JSON, and never appear in persisted conversation state or state-update events. Unit: `tests/sdk/mcp/test_mcp_config_secrets.py`, `tests/sdk/conversation/test_mcp_secrets_serialization_leak.py`. Example: none. Real-LLM: none.
- `S09.stdio-server`: a `command`/`args` server is started as a subprocess and its tools are listed with their input schemas. Unit: `tests/sdk/mcp/test_create_mcp_tool.py::test_create_mcp_tools_stdio_server` (spawns `tests/sdk/mcp/stdio_test_server.py`). Example: `examples/01_standalone_sdk/07_mcp_integration.py`. Real-LLM: none.
- `S09.http-sse-server`: `url` servers connect over streamable HTTP or SSE (transport inferred from a `/sse` URL when omitted), tools from several servers carry `<server>_` prefixes, and calls return the server's result. Unit: `tests/sdk/mcp/test_create_mcp_tool.py` (`test_create_mcp_tools_http_server`, `test_create_mcp_tools_sse_server`, `test_create_mcp_tools_mixed_servers`, `test_create_mcp_tools_transport_inferred_from_url`, `test_execute_http_tool`, `test_execute_sse_tool`). Example: none. Real-LLM: none.
- `S09.static-auth`: `auth` strategies `none`, `bearer`, `api_key` (custom `header_name`), `basic` and `header` turn into the right HTTP headers. Unit: `tests/sdk/mcp/test_create_mcp_tool.py::test_mcp_auth_credentials_to_http_headers`. Example: none. Real-LLM: none.
- `S09.oauth`: `auth=MCPOAuthAuthCredential(strategy="oauth2", authentication=MCPOAuthAuthentication(...))` builds a FastMCP OAuth client with the given scopes, client id/secret or metadata URL and an optional token store or factory; an expired token is refreshed against the token endpoint discovered from server metadata, falling back to `<origin>/token`, and a valid token is sent without discovery. Unit: `tests/sdk/mcp/test_oauth.py`, `tests/sdk/mcp/test_create_mcp_tool.py` (`test_prepare_mcp_config_*oauth*`). Example: `examples/01_standalone_sdk/08_mcp_with_oauth.py`. Real-LLM: none.
- `S09.enabled-flag`: `MCPServer(enabled=False)` keeps a server configured but never connects to it; if every server is disabled `create_mcp_tools` raises and the conversation skips MCP entirely. Unit: `tests/sdk/mcp/test_create_mcp_tool.py` (`test_create_mcp_tools_skips_disabled_servers`, `test_create_mcp_tools_all_servers_disabled`), `tests/sdk/conversation/test_local_conversation_mcp.py::test_disabling_every_server_skips_the_mcp_connection`. Example: none. Real-LLM: none.
- `S09.listing-timeout`: tool listing that exceeds `timeout` (30 s in a conversation) raises `MCPTimeoutError` naming the servers and closes the client; an unreachable server raises. Unit: `tests/sdk/mcp/test_create_mcp_tool.py` (`test_create_mcp_tools_timeout_error_message`, `test_create_mcp_tools_connection_to_nonexistent_server`). Example: none. Real-LLM: none.
- `S09.startup-failure-tolerated`: when MCP startup fails inside a `LocalConversation`, a warning is logged and the conversation runs with its other tools; a single server that advertises a built-in tool's name (`terminal`) gets that tool as `<server>_terminal` while the built-in and the server's other tools stay (known failure #6992: initialization raises `ValueError: Duplicate tool names found: {'terminal'}`). Unit: `tests/sdk/conversation/test_local_conversation_mcp.py::test_mcp_startup_failure_does_not_abort_conversation`. Example: none. Real-LLM: none.
- `S09.schema-conversion`: an MCP `inputSchema` becomes the tool's OpenAI and Responses parameters with nested objects, arrays, required lists and descriptions preserved, plus `summary` (left out with `add_summary=False`, which `Agent(include_action_summary=False)` passes) and (with a security analyzer) `security_risk`; MCP annotations are kept. Unit: `tests/sdk/mcp/test_mcp_nested_schema.py`, `tests/sdk/mcp/test_mcp_security_risk.py`, `tests/sdk/mcp/test_mcp_tool.py`. Example: none. Real-LLM: none.
- `S09.argument-validation`: `action_from_arguments` validates the model's arguments against the schema, drops `None` values and the OpenHands `kind` discriminator before the call, keeps a schema property literally named `kind`, and raises on invalid input; `security_risk` and `summary` are removed by the agent before it calls `action_from_arguments`, which rejects them as extra inputs when given directly. Unit: `tests/sdk/mcp/test_mcp_tool_validation.py`, `tests/sdk/mcp/test_mcp_tool_kind_field.py`, `tests/sdk/mcp/test_mcp_action_serialization.py`. Example: none. Real-LLM: none.
- `S09.observation`: a `CallToolResult` becomes an `MCPToolObservation` with text and image content, `isError` mapped to `is_error`, structured JSON rendered as text, and the text of an `EmbeddedResource` block and a result that has only `structuredContent` kept (known failure #6993: both are dropped, leaving only `[Tool '<name>' executed.]`); an exception or timeout (300 s per call) becomes an error observation. Unit: `tests/sdk/mcp/test_mcp_tool.py`, `tests/sdk/mcp/test_mcp_observation.py`. Example: none. Real-LLM: none.
- `S09.secret-refs-in-calls`: `$VAR`, `${VAR}` and `${VAR:-default}` in a call's arguments are expanded from the conversation's secret registry (never from the host environment), and secret values in the result text are masked. Unit: `tests/sdk/mcp/test_mcp_secret_expansion.py`. Example: none. Real-LLM: none.
- `S09.session-reuse`: all calls go through one client connection (one subprocess for a stdio server), so what the server keeps per process persists across calls and tools, and closing the client releases the connection. What the server keeps per MCP session (counters, auth tokens keyed by session id) persists only on a handshake connection (`S09.protocol-negotiation`), where every call carries the same session id; on a `server/discover` connection there is no session and the server sees a different session id on every call. Unit: `tests/sdk/mcp/test_mcp_session_persistence.py`, `tests/sdk/mcp/test_stateful_mcp.py`. Example: none. Real-LLM: none.
- `S09.protocol-negotiation`: `MCPClient` connects with FastMCP `mode="auto"`: it probes `server/discover` and uses the sessionless protocol when the server answers it (stdio and streamable HTTP to a current FastMCP server; `client.initialize_result` is `None`), and falls back to the `initialize` handshake when the server does not (`client.initialize_result` is set); SSE always uses the handshake. Unit: `tests/sdk/mcp/test_create_mcp_tool.py::test_create_mcp_tools_http_server` (`mode == "auto"`, `initialize_result is None`), `tests/sdk/mcp/test_stateful_mcp.py` (SSE keeps a session). Example: none. Real-LLM: none.
- `S09.session-recovery`: after a stateful HTTP restart or stdio exit, a later call reconnects and refreshes the tools. A request already sent may have executed and must not be replayed. A tool-level error preserves a healthy session. A closed client returns an error observation. A `server/discover` connection (`S09.protocol-negotiation`) has no session to lose, so calls after a server restart succeed without a failed call. Unit: `tests/sdk/mcp/test_mcp_tool.py` (`test_call_tool_reconnects_when_session_lost`, `test_call_tool_fails_when_client_closed`, `test_call_tool_fails_when_reconnect_fails`), `tests/sdk/mcp/test_create_mcp_tool.py::test_mcp_tool_reconnects_after_http_error`. Example: none. Real-LLM: none.
- `S09.tools-list-changed`: on `notifications/tools/list_changed` the client re-lists tools, reports only new ones to `on_tools_changed`, sends the full snapshot (additions, updates, removals) to `on_tools_reconciled`, and the agent registers them on its current instance; a custom `MCPToolProvider` without `on_tools_reconciled` still works. A notification the server sends while it answers a request arrives on every connection; one it sends outside a request arrives only on a handshake connection (`S09.protocol-negotiation`), which keeps a notification stream open, and on a `server/discover` connection it is not delivered and the tool list stays as it was. Unit: `tests/sdk/mcp/test_mcp_tool_list_changed.py`, `tests/sdk/conversation/test_local_conversation_mcp.py` (`test_reconciliation_targets_replaced_agent`, `test_legacy_provider_without_on_tools_reconciled_still_works`). Example: none. Real-LLM: none.
- `S09.filter-tools-regex`: `Agent(filter_tools_regex=...)` filters MCP and static tools by name while built-in tools stay. Unit: `tests/sdk/agent/test_filter_tools_regex.py`. Example: `examples/01_standalone_sdk/07_mcp_integration.py` (keeps only `repomix` `pack_codebase`). Real-LLM: none.
- `S09.config-var-expansion`: `${VAR}` and `${VAR:-default}` placeholders in `Agent.mcp_config` (and Claude Code plugin `.mcp.json`) are expanded from conversation secrets before servers start. Unit: `tests/sdk/skills/test_mcp_config_expansion.py`, `tests/sdk/conversation/test_local_conversation_plugins.py::TestPluginMcpSecretsExpansion`. Example: none. Real-LLM: none.
- `S09.tool-serialization`: `MCPToolDefinition` is frozen, serializes polymorphically with `kind`, is written in the MCP wire spelling (`inputSchema`) and loads either spelling, so conversations persisted under older `mcp` majors resume. Unit: `tests/sdk/mcp/test_mcp_tool_serialization.py`, `tests/sdk/mcp/test_mcp_tool_immutability.py`, `tests/sdk/mcp/test_mcp_wire_compat.py`. Example: none. Real-LLM: none.

- `S09.runtime-add-servers`: `LocalConversation.add_mcp_servers({name: MCPServer})` on an initialized agent connects each enabled server before it returns and registers its tools as `<server>_<tool>` (whatever the server count), adds the servers to `agent.mcp_config` and the persisted state, and the next LLM call offers them; before the first message it only records them and they connect with the agent like configured servers (bare names for a single server). A duplicate name and `transport="sse"` raise `ValueError`, a server that cannot start raises `MCPServerStartError` (an `MCPError` from `openhands.sdk.mcp`, with `server_name` and the client's connection `MCPError` as `__cause__`; message `Could not start MCP server <name>: <reason>`) after closing the servers it already started, nothing refused is added, and a disabled server is recorded without connecting. Unit: `tests/sdk/conversation/test_local_conversation_mcp.py` (`test_add_mcp_servers_registers_modern_runtime_tools`, `test_add_mcp_servers_rejects_sse_transport`, `test_add_mcp_servers_accepts_running_conversation`). Example: none. Real-LLM: none.
- `S09.runtime-add-retry-failed`: a configured server whose startup failed is not a duplicate: `add_mcp_servers` with its name starts it with the config given there (the same broken config raises `MCPServerStartError` again and adds nothing), registers its tools as `<server>_<tool>`, replaces its entry in `agent.mcp_config` and records it in `ConversationState.runtime_mcp_servers`, so a reopened conversation keeps those names; once running (or starting) it is refused like any duplicate. Server: `F19.conversation-mcp-add-retry-failed`. Unit: `tests/sdk/conversation/test_local_conversation_mcp.py::test_mcp_server_that_failed_to_start_can_be_added_again`. Example: none. Real-LLM: none.
- `S09.runtime-add-resume`: a conversation reopened from its persistence directory reconnects the servers added at runtime and the agent can call their tools by the names it was given: `ConversationState.runtime_mcp_servers` records the servers added after the conversation started, which keep `<server>_<tool>` on every (re)start, while the other servers follow the one-or-many prefix rule counted without them. Unit: `tests/sdk/conversation/test_local_conversation_mcp.py` (`test_runtime_added_mcp_tools_keep_their_names_after_reopen`, `test_mcp_server_added_before_a_reopened_agent_starts_keeps_old_names`, `test_reopened_single_configured_mcp_server_stays_unprefixed`). Example: none. Real-LLM: none.
- `S09.startup-budget`: `LocalConversation(mcp_startup_budget=seconds)` lets agent initialization (the first `send_message`) return after the budget while slower servers keep starting; their tools join the agent when ready, the first step of `run()` waits for them (up to 30 s each), and one that fails late is logged and skipped. Without a budget (the default; the agent server passes 1.0) initialization waits for every server. Unit: `tests/sdk/conversation/test_local_conversation_mcp.py` (`test_startup_budget_starts_the_agent_before_a_slow_mcp_server`, `test_late_mcp_tools_are_closed_when_the_conversation_closed_first`, `test_first_step_waits_for_mcp_servers_that_missed_the_budget`). Example: none. Real-LLM: none.

## How to get to it (agent POV)

- `Agent(llm=..., tools=[...], mcp_config={"fetch": MCPServer(command="uvx", args=[...]), "remote": MCPServer(url="https://.../mcp", transport="http", headers={...}, auth=...)}, filter_tools_regex=...)`. `MCPServer`, `MCPOAuthAuthCredential`, `MCPOAuthAuthentication` import from `openhands.sdk.mcp`; the static credential classes (`MCPBearerAuthCredential`, `MCPApiKeyAuthCredential`, `MCPBasicAuthCredential`, `MCPHeaderAuthCredential`, `MCPNoneAuthCredential`) from `openhands.sdk.mcp.config`. Covers every sub-feature through a conversation.
- `LocalConversation(agent=..., mcp_tool_provider=MyProvider())` (not accepted by the `Conversation` factory) replaces how MCP clients are created; `DefaultMCPToolProvider` is the default. `S09.tools-list-changed`.
- Direct use without an agent: `with create_mcp_tools(mcp_config, timeout=30.0, on_tools_changed=..., on_tools_reconciled=..., mcp_oauth_token_storage=..., mcp_oauth_factory=...) as client: for tool in client.tools: ...`; `tool(action)` or `tool.action_from_arguments({...})`. `client.mode` and `client.initialize_result` show what was negotiated. Covers `S09.stdio-server`, `S09.http-sse-server`, `S09.listing-timeout`, `S09.argument-validation`, `S09.protocol-negotiation`.
- `LocalConversation(agent=..., mcp_startup_budget=1.0)` (not accepted by the `Conversation` factory) bounds how long agent initialization waits for MCP servers. `S09.startup-budget`.
- `conversation.add_mcp_servers({"name": MCPServer(...)})` on a `LocalConversation` adds servers to a running conversation (the agent server's `POST /api/conversations/{conversation_id}/mcp`, F19); not on `RemoteConversation`. `S09.runtime-add-servers`, `S09.runtime-add-retry-failed`, `S09.runtime-add-resume`.
- `conversation.update_secrets({...})` / `Conversation(secrets=...)` feed `S09.secret-refs-in-calls` and `S09.config-var-expansion`.
- Plugins add servers through `.mcp.json` or `mcp.json` (S08); sub-agents can carry their own `mcp_config` (S11).
- Env vars: none of its own; examples read `LLM_API_KEY`, `LLM_MODEL`, `LLM_BASE_URL`.

### Checking recovery through Agent Canvas

Use a checkout of [OpenHands/OpenHands](https://github.com/OpenHands/OpenHands) with its `control-openhands` driver on PATH. Pass the SDK checkout being verified to the launcher. Each run has its own settings, workspace, and MCP fixture.

```sh
export OH_VERIFY_RUN=$(control-openhands launch --new --sdk-path "$SDK_CHECKOUT" --print-run)
control-openhands doctor
control-openhands fixture mcp-server --name recovery-echo
```

In **MCP Servers → Custom → STDIO**, enable the command and arguments printed by the fixture. Complete onboarding and select a working model. The [Canvas MCP verification guide](https://github.com/OpenHands/OpenHands/blob/main/.agents/skills/verify-openhands/references/feature-map/F17-mcp-servers.md) covers setup. Keep the conversation ID so observations before and after the interruption come from the same conversation.

```sh
CID=$(control-openhands conversation start --prompt 'Use qa_echo to echo before.' | jq -er '.id')
control-openhands conversation wait "$CID" --timeout 90
control-openhands conversation events "$CID" --kinds ActionEvent,ObservationEvent --grep qa_echo --full
```

Check for the tool's `QA_ECHO: before` observation. Stop only the Node process whose argument is the absolute fixture path printed by this run. Keep Canvas and its Agent Server running. Request two further echoes, then examine the individual tool observations. An agent can choose to make several tool calls for a single message.

```sh
control-openhands conversation send "$CID" --prompt 'Use qa_echo to echo first.' --wait
control-openhands conversation send "$CID" --prompt 'Use qa_echo to echo second.' --wait
control-openhands conversation events "$CID" --kinds ActionEvent,ObservationEvent --grep qa_echo --full
control-openhands stop
```

The second tool invocation after the exit should return an echo from the replacement server. Use the S09 SDK recipes above for HTTP status, session identity, callback delivery, and the number of requests the server actually received. Canvas events expose the agent's tool calls and observations.

## Driving it

Preconditions:
- `uv sync --dev` has run (provides `fastmcp` and `uvicorn`); `control-sdk` is on `PATH` (`export PATH="$PWD/.agents/skills/verify-sdk/scripts:$PATH"`). `sdk-map run` does both.
- Live bullets: `DEEPSEEK_API_KEY`; example 07 also needs `uvx`, `npx` and network.

Every server here is `programs/S09/mcp_server.py`, a small FastMCP server the programs start over stdio, streamable HTTP or SSE on a free local port (tools: `echo`, `add`, `getenv`, `reverse`, `counter`, `session`, `nested`, `kind_echo`, `fail`, `picture`, `structured`, `slow`, `headers`, `die`, `register_extra`, `remove_extra`, `register_late`; with `--payload-tools` also `resource` and `structured_only`, with `--shadow-terminal` `terminal` and `sibling_check`; options for OAuth endpoints, a slow or failing start, a transient 503, and an HTTP server without `server/discover`). Conversation programs record each scripted LLM call's tool schemas (`recorder.py`).

- **An MCP server inside a conversation (`S09.stdio-server`, `S09.schema-conversion`, `S09.argument-validation`, `S09.observation`, `S09.secret-refs-in-calls`, `S09.session-reuse`, `S09.tools-list-changed`, `S09.config-var-expansion`, `S09.config-secrets`).** `Agent(mcp_config={"verify": MCPServer(command=python, args=[mcp_server.py, "stdio"], env={"TOKEN": "${MY_TOKEN}", "OTHER": "${UNSET_VAR:-dflt-other}"})})`, conversation secrets `API_KEY` and `MY_TOKEN`, and `HOST_ONLY` set only in the program's environment. The scripted agent calls each tool, passes `summary`/`security_risk` on one call, references secrets as `$API_KEY`, `${API_KEY}` and `${MISSING:-dflt}`, and registers, calls and removes a tool at runtime.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S09/conversation --arg main \
    --check error missing --check status eq finished \
    --check first_tools contains echo --check first_tools contains nested --check first_tools not-contains verify_echo \
    --check nested_schema.required eq '["config"]' --check nested_schema.config_type eq object \
    --check nested_schema.config_props eq '["limits", "tags", "title"]' --check nested_schema.tags_type eq array \
    --check nested_schema.max_type eq integer --check nested_schema.has_summary eq true \
    --check nested_schema.description eq "Accept a nested object." \
    --check kind_schema_props contains kind \
    --check texts.0 contains "echo: hello" --check texts.1 contains "echo: with extras" \
    --check texts.2 contains count=1 --check texts.3 contains count=2 \
    --check texts.4 contains "title=t tags=a,b max=3 note=None" --check texts.5 contains kind=special \
    --check texts.6 contains "tool failed: on purpose" --check results.7.content eq '["ImageContent", "TextContent"]' \
    --check texts.8 contains '{"answer":42' \
    --check texts.9 contains 321-terkes --check texts.10 contains 321-terkes \
    --check texts.11 contains 'echo: dflt $HOST_ONLY' --check texts.12 contains "echo: <secret-hidden>" \
    --check texts.13 contains 654-kot --check texts.14 contains dflt-other \
    --check texts.17 contains 42 --check errors eq '["fail"]' \
    --check calls_with_extra len-ge 1 --check calls_with_extra.0 gt 0 --check last_tools_have_extra eq false \
    --check secret_values_persisted len-eq 0
  ```
  The two `counter` calls share one server process (connection reuse); `fail` comes back as an error observation; the secret reaches the server (reversed back as `321-terkes`) while an echoed value is masked; `$HOST_ONLY` stays literal because only secrets expand; the env placeholders resolved from the conversation secret (`654-kot` is `tok-456` reversed) and the default; `extra` is offered to the model after `register_extra` and gone after `remove_extra`; no secret value is in the persisted state or events.
- **Filtering tools (`S09.filter-tools-regex`).**
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S09/conversation --arg filter --check error missing --check tools eq '["counter", "echo", "finish"]'
  ```
- **A server that fails to start (`S09.startup-failure-tolerated`).** A working server next to one that exits at startup; then the failing server alone.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S09/conversation --arg startup \
    --check error missing --check status eq finished --check tools contains good_echo \
    --check texts.0 contains "echo: still here" \
    --check only_broken_error missing --check only_broken_status eq finished \
    --check only_broken_tools eq '["finish"]'
  ```
- **A single server that shadows a built-in tool (`S09.startup-failure-tolerated`).** `programs/S09/conversation.py shadow`: `Agent(tools=[Tool(name="terminal")], mcp_config={"ext": ...})` where `ext` (`--shadow-terminal`) advertises `terminal` and `sibling_check`; the scripted agent runs the built-in terminal, then `sibling_check`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S09/conversation --arg shadow \
    --check error missing --check status eq finished \
    --check tools contains terminal --check tools contains ext_terminal --check tools contains sibling_check \
    --check texts.0 contains builtin-terminal --check texts.1 contains "sibling ok"
  ```
  Expected: the colliding MCP tool is registered as `ext_terminal`, the built-in `terminal` and the bare `sibling_check` stay, and both calls return their output. Known failure (reproduced 2026-11-19, [#6992](https://github.com/OpenHands/software-agent-sdk/issues/6992)): `send_message` raises `ValueError: Duplicate tool names found: {'terminal'}` (single-server tools are never prefixed, so `add_runtime_tools` refuses the second `terminal`); the conversation stays `idle` with only `terminal` and `finish`, and no tool call runs (`error` is set, `texts` is empty).
- **Disabled servers (`S09.enabled-flag`).** A conversation whose only server is disabled (its command would write a marker file), and `create_mcp_tools` with everything disabled or a disabled server beside an enabled one.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S09/conversation --arg disabled \
    --check error missing --check status eq finished --check tools eq '["finish"]' --check marker_written eq false
  control-sdk program S09/client --arg timeout \
    --check all_disabled_error contains "All configured MCP servers are disabled: off" \
    --check mixed_enabled_names_sample len-eq 3
  ```
- **Listing timeout and unreachable servers (`S09.listing-timeout`).** A stdio server that sleeps 20 s before serving, listed with `timeout=2`, and a URL nothing listens on.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S09/client --arg timeout \
    --check slow_error contains "MCP tool listing timed out after 2 seconds" \
    --check slow_error contains "MCP servers configured: sleepy" --check slow_seconds lt 15 \
    --check unreachable_error eq "MCPError: MCP Connection Failure"
  ```
- **stdio, streamable HTTP and SSE together (`S09.stdio-server`, `S09.http-sse-server`).** One config with a stdio server, an HTTP server (`transport="http"`) and an SSE server given only a `/sse` URL.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S09/client --arg transports \
    --check has_prefixed eq '["local_echo", "web_echo", "stream_echo"]' --check unprefixed_echo eq false \
    --check echo.local contains "echo: local" --check echo.web contains "echo: web" \
    --check echo.stream contains "echo: stream" --check single_server_names_unprefixed eq true
  ```
- **Protocol negotiation, and what it changes (`S09.protocol-negotiation`, `S09.session-reuse`, `S09.tools-list-changed`).** Four servers, one client each: stdio, streamable HTTP, streamable HTTP that answers `server/discover` with "Method not found" (`--handshake-only`), and SSE. On each: three `session` calls (the server reports the call's session id and that session's call count), two `counter` calls, `register_extra` and `remove_extra` (notify while answering), then `register_late` (notifies 0.3 s after answering).
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S09/client --arg negotiation \
    --check stdio.mode eq auto --check stdio.has_initialize_result eq false \
    --check stdio.session_ids eq 3 --check stdio.calls_in_session eq '[1, 1, 1]' \
    --check stdio.process_counter eq '["count=1", "count=2"]' --check stdio.same_process eq true \
    --check stdio.in_request_notification_adds_tool eq true --check stdio.in_request_notification_removes_tool eq true \
    --check stdio.late_notification_adds_tool eq false --check stdio.reported_new_tools eq '["extra"]' \
    --check http.mode eq auto --check http.has_initialize_result eq false \
    --check http.session_ids eq 3 --check http.calls_in_session eq '[1, 1, 1]' \
    --check http.process_counter eq '["count=1", "count=2"]' \
    --check http.in_request_notification_adds_tool eq true --check http.in_request_notification_removes_tool eq true \
    --check http.late_notification_adds_tool eq false \
    --check http_handshake_only.mode eq auto --check http_handshake_only.has_initialize_result eq true \
    --check http_handshake_only.session_ids eq 1 --check http_handshake_only.calls_in_session eq '[1, 2, 3]' \
    --check http_handshake_only.in_request_notification_adds_tool eq true \
    --check http_handshake_only.late_notification_adds_tool eq true \
    --check http_handshake_only.reported_new_tools eq '["extra", "late"]' \
    --check sse.mode eq auto --check sse.has_initialize_result eq true \
    --check sse.session_ids eq 1 --check sse.calls_in_session eq '[1, 2, 3]' \
    --check sse.process_counter eq '["count=1", "count=2"]' \
    --check sse.in_request_notification_adds_tool eq true --check sse.in_request_notification_removes_tool eq true \
    --check sse.late_notification_adds_tool eq true --check sse.reported_new_tools eq '["extra", "late"]'
  ```
  The process counter advances on every connection; the per-session count advances only where the handshake made a session, and only there does the late notification reach the client.
- **Static auth headers (`S09.static-auth`).** One HTTP server, five configs with `none`, `bearer`, `api_key` (`header_name="X-Api-Key"`), `basic` and `header` credentials; the server's `headers` tool reports what arrived.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S09/client --arg auth \
    --check none len-eq 0 --check bearer.authorization eq "Bearer bear-tok" \
    --check apikey.x-api-key eq key-1 --check basic.authorization eq "Basic YW5uOnB3" \
    --check custom.x-team eq blue
  ```
- **OAuth tokens and refresh (`S09.oauth`).** `MCPOAuthAuthCredential(strategy="oauth2", authentication=MCPOAuthAuthentication(type="oauth", client_id=...))` with a token store holding what a finished login leaves: a valid token; an expired token with the server advertising `/oauth/token` in `/.well-known/oauth-authorization-server`; an expired token with no metadata.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S09/client --arg oauth \
    --check valid.authorization eq "Bearer stored-access-token" --check valid.server_log len-eq 0 \
    --check expired.authorization eq "Bearer fresh-access-token" \
    --check expired.server_log eq '["metadata", "/oauth/token grant=refresh_token refresh=stored-refresh-token"]' \
    --check expired_no_metadata.authorization eq "Bearer fresh-access-token" \
    --check expired_no_metadata.server_log eq '["/token grant=refresh_token refresh=stored-refresh-token"]'
  ```
- **Interactive OAuth login (`S09.oauth`), blocked.** The first login (dynamic client registration and the browser consent screen, as in `examples/01_standalone_sdk/08_mcp_with_oauth.py` against Notion) needs a browser and a Notion workspace.
- **A transient server error, and a closed client (`S09.session-recovery`).** The HTTP server answers the first `tools/call` with 503.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S09/client --arg recovery \
    --check transient_first.1 eq true --check transient_first.0 contains "Server returned an error response" \
    --check transient_second.1 eq false --check transient_second.0 contains count=1 \
    --check transient_third.0 contains count=2 \
    --check closed_client.1 eq true --check closed_client.0 contains "has been closed and cannot be reconnected"
  ```
  Expected: the first call fails, the next one reaches the server (count=1), the third reaches the same server (count=2), and a closed client refuses calls. The first error does not name the status: `mcp.client.streamable_http` turns any non-JSON-RPC non-2xx answer into "Server returned an error response".
- **A server restart or exit (`S09.session-recovery`).** A streamable-HTTP server is killed and restarted on the same port, once as a server that answers `server/discover` and once with `--handshake-only`; the stdio server exits after answering `die`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S09/client --arg restart \
    --check http_before.0 contains count=1 \
    --check http_after_restart.1 eq false --check http_after_restart.0 contains count=1 \
    --check http_after_restart_again.1 eq false --check http_after_restart_again.0 contains count=2 \
    --check handshake_before.0 contains count=1 \
    --check handshake_after_restart_again.1 eq false --check handshake_after_restart_again.0 matches 'count=[12]' \
    --check stdio_after_exit_again.1 eq false --check stdio_after_exit_again.0 matches 'count=[12]'
  ```
  Expected: a `server/discover` connection has no session to lose, so both calls after the restart succeed and count from 1 in the new process. On the handshake session and on stdio at most one call fails, then the client reconnects (a new session or process, so the counter starts again). Before #6647, those two did not recover: `MCPToolExecutor.call_tool` reconnected only when `client.is_connected()` was false, which stays true in both cases, so every later call returned `Session not found` (handshake) or `Connection closed` (stdio). The executor now drops a lost session after the failed call (without retrying it, since it may have run), and the next call connects again.
- **Concurrent calls and a tool rename after restart (`S09.session-recovery`).** A handshake-only HTTP server first returns a JSON-RPC application error (`-32602`) about a tool's own session. The restarted server reports stale MCP sessions with a localized HTTP 404 (`-32001`, `Session inconnue`) and renames `echo` to `echo_v2`. The healthy server receives one request per read-only tool in an ordinary concurrent batch. When the same tools are called concurrently after restart, each may observe its old session's failure. The server counts requests before dispatch so a repeated send is visible even if the request itself fails.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S09/client --arg concurrent \
    --check application_error.1 eq true --check application_error.0 contains 'Invalid session id: abc' \
    --check application_session_preserved eq true --check localized_error eq true \
    --check healthy_sent eq '["add", "reverse"]' --check healthy_reads_succeeded eq true \
    --check at_most_once eq true --check recovered eq true --check old_name_removed eq true \
    --check announced eq '["echo_v2"]' --check renamed_call.0 contains 'echo: ready' --check renamed_call.1 eq false
  ```
- **A read-only tool asks for input (`S09.session-recovery`).** A modern HTTP tool returns `InputRequiredResult`. The default client reports that it cannot elicit input. A client with an elicitation handler sends one initial request and one continuation for the same `MCPToolDefinition` invocation. The server records each round. The deterministic regressions `test_transport_error_after_dispatch_does_not_resend` and `test_late_session_cleanup_preserves_replacement` in `tests/sdk/mcp/test_mcp_tool.py` exercise ambiguous send errors and late cleanup separately.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S09/rounds \
    --check both_discover eq true --check default_error eq true --check default_text contains 'Elicitation not supported' --check default_rounds eq '["initial"]' \
    --check configured_error eq false --check configured_text contains 'preview ready' \
    --check configured_rounds eq '["initial", "continuation"]' --check prompts eq '["Preview in plain text?"]'
  ```
- **Config model, secrets, schemas, arguments and serialization without an agent (`S09.config-model`, `S09.config-secrets`, `S09.schema-conversion`, `S09.argument-validation`, `S09.observation`, `S09.tool-serialization`).**
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S09/client --arg config \
    --check unknown_field_error eq true --check stdio_without_command_error eq true \
    --check http_without_url_error eq true --check auth_and_header_error eq true \
    --check coerce_external eq '["x"]' --check create_rejects_external contains "create_mcp_tools expects native MCP servers" \
    --check secret_in_plain_dump eq false --check secret_in_cipher_dump eq false --check cipher_roundtrip eq env-secret \
    --check openai_props eq '["config", "note", "summary"]' --check openai_required eq '["config"]' \
    --check security_risk_added eq true --check responses_name eq nested --check responses_nested_type eq object \
    --check openai_props_no_summary eq '["config", "note"]' --check responses_props_no_summary eq '["config", "note"]' \
    --check mcp_arguments eq '{"config": {"title": "t", "tags": ["x"], "limits": {"max": 1}}}' \
    --check extras_direct_error eq true --check kind_arguments eq '{"kind": "keep-me"}' \
    --check kind_call contains kind=keep-me --check invalid_error eq true --check missing_error eq true \
    --check fail.is_error eq true --check picture_content contains ImageContent \
    --check structured_text contains '"answer":42' \
    --check wire_spelling eq true --check restored_type eq MCPToolDefinition --check restored_same_schema eq true \
    --check legacy_key_rewritten eq true --check legacy_spelling_loads eq true --check frozen eq true \
    --check kind_in_dump eq MCPToolDefinition
  ```
- **Embedded resources and structured-only results (`S09.observation`).** `programs/S09/conversation.py payload`: one server with `--payload-tools`; the scripted agent calls `resource` (a single `EmbeddedResource` whose text resource holds `{"payload": "VERIFY_RESOURCE_TEXT"}`) and `structured_only` (no content blocks, `structuredContent` `{"payload": "VERIFY_STRUCTURED"}`).
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S09/conversation --arg payload \
    --check error missing --check status eq finished \
    --check resource_text contains VERIFY_RESOURCE_TEXT --check structured_only_text contains VERIFY_STRUCTURED
  ```
  Expected: each `ObservationEvent` carries the tool's payload, the resource's text and the structured content, so the model sees it. Known failure (reproduced 2026-11-19, [#6993](https://github.com/OpenHands/software-agent-sdk/issues/6993)): both observations are only `[Tool 'resource' executed.]` and `[Tool 'structured_only' executed.]`; `MCPToolObservation.from_call_tool_result` keeps only text and image blocks (logging `Unsupported MCP content block type ... Ignoring.`) and never reads `structured_content`. The run itself finishes.
- **A real model calls MCP tools (`S09.stdio-server`, `S09.schema-conversion`, `S09.secret-refs-in-calls`, `S09.observation`).** Live, against the local stdio server.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --llm deepseek-flash --field run)
  control-sdk program S09/live_mcp --check status eq finished --check add_result_42 eq true \
    --check reverse_expanded eq true --check tools_called contains add
  ```
- **Example 07 (`S09.stdio-server`, `S09.filter-tools-regex`, `S09.observation`).** Live; `uvx mcp-server-fetch` and `npx repomix` need network on the first run.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --llm deepseek-flash --field run)
  control-sdk exec --model-env --expect-output "EXAMPLE_COST" -- python examples/01_standalone_sdk/07_mcp_integration.py
  ```

- **Adding servers to a conversation (`S09.runtime-add-servers`).** `programs/S09/runtime.py add`: a conversation initialized by `send_message` gets `verify` added and calls `verify_echo`; the refusals run on the same conversation; a second conversation gets `solo` added before its first message and calls `echo`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S09/runtime --arg add \
    --check ready_tools_before eq '[]' --check ready_tools_after_add contains verify_echo \
    --check ready_mcp_config eq '["verify"]' --check ready_state_mcp_config eq '["verify"]' \
    --check duplicate_error eq "ValueError: MCP server already exists: ['verify']" \
    --check sse_error eq "ValueError: Runtime MCP additions do not support SSE transport: remote" \
    --check start_failure_error eq "MCPServerStartError: Could not start MCP server broken: Connection closed" \
    --check start_failure_is_mcp_error eq true --check start_failure_server_name eq broken --check start_failure_cause eq MCPError \
    --check disabled_error eq null \
    --check mcp_config_after_refusals eq '["off", "verify"]' \
    --check ready_status eq finished --check ready_first_call_tools contains verify_echo --check ready_texts.0 contains "echo: added" \
    --check early_mcp_config eq '["solo"]' --check early_status eq finished \
    --check early_first_call_tools contains echo --check early_first_call_tools not-contains solo_echo --check early_texts.0 contains "echo: early"
  ```
  The add on a ready agent connects at once (tools listed right after the call, prefixed although `verify` is the only server); the duplicate and the SSE server raise `ValueError`, a server that exits at startup raises `MCPServerStartError` naming it (the agent server turns both into its 400, F19), and all three leave `mcp_config` with only `verify` and the disabled `off`; the server added before the first message is connected with the agent under bare names.
- **Retrying a server that failed to start (`S09.runtime-add-retry-failed`).** `programs/S09/runtime.py retry`: the agent's only configured server `broken` is a command that does not exist, so `send_message` initializes the agent without it; `add_mcp_servers({"broken": ...})` is called with the same missing command, then with the stdio test server, then again once it runs; the scripted model calls `broken_echo`; the conversation is closed and reopened from its persistence directory with the corrected config and calls `broken_echo` again.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S09/runtime --arg retry \
    --check tools_after_failed_start eq '[]' \
    --check same_config_error eq MCPServerStartError --check same_config_server_name eq broken --check tools_after_same_config eq '[]' \
    --check retry_error eq null --check tools_after_retry contains broken_echo --check retry_command_is_python eq true \
    --check runtime_mcp_servers eq '["broken"]' \
    --check running_duplicate_error eq "ValueError: MCP server already exists: ['broken']" \
    --check retry_status eq finished --check retry_texts.0 contains "echo: retried" \
    --check reopened_first_call_tools contains broken_echo --check reopened_has_bare_echo eq false \
    --check reopened_texts.2 contains "echo: reopened" --check reopened_errors eq '[]'
  ```
  Expected: the retry with the working config connects at once and the tools are prefixed although `broken` is the only server, and they keep that name after the reopen (a configured single server would be bare). The agent-server twin is `F19.conversation-mcp-add-retry-failed` (`POST /api/conversations/{id}/mcp`).
- **Reopening a conversation with added servers (`S09.runtime-add-resume`).** `programs/S09/runtime.py resume`: `verify` is added to a running conversation (the only server) and its `verify_echo` called; the conversation is closed and reopened from its persistence directory with the same agent configuration, and the model calls `verify_echo` again. Expected: the reopened conversation offers the tools as `verify_echo`, ... and the second call returns `echo: two`.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S09/runtime --arg resume \
    --check first_texts.0 contains "echo: one" --check persisted_mcp_config eq '["verify"]' \
    --check resumed_first_call_tools contains verify_echo --check resumed_second_call_ok eq true
  ```
- **Startup budget (`S09.startup-budget`).** `programs/S09/runtime.py budget`: a server whose handshake is 4 s late (`--slow-start 4`) next to a command that exits after 3 s, with `mcp_startup_budget=1.0`; then the slow server alone without a budget.
  ```sh
  export SDK_VERIFY_RUN=$(control-sdk new --field run)
  control-sdk program S09/runtime --arg budget \
    --check budget_send_seconds lt 2.5 --check budget_tools_after_send eq '[]' \
    --check budget_run_seconds ge 2 --check budget_status eq finished \
    --check budget_first_call_tools contains slow_echo --check budget_texts.0 contains "echo: late" \
    --check default_send_seconds ge 4 --check default_tools_after_send contains echo
  ```
  With the budget, `send_message` returns after about a second with no MCP tools yet; `run()` holds the first LLM call until the slow server is ready (and the failing one has given up), which then already offers `slow_echo`. Without a budget `send_message` takes the whole 4 s and the tools are there when it returns.

## Gotchas

- `examples/01_standalone_sdk/08_mcp_with_oauth.py` is in `_EXCLUDED_EXAMPLES` of `tests/examples/test_examples.py`; the OAuth flow has only the mocked tests in `tests/sdk/mcp/test_oauth.py`.
- Example 07 pins `mcp-server-fetch==2026.7.10` through `uvx` and `repomix@1.4.2` through `npx`; the first run downloads both, which can exceed the 30 s listing timeout on a cold cache. The conversation then logs `MCP server startup failed ... continuing without its tools` and the agent has no `fetch` tool instead of failing.
- MCP startup failures inside a conversation are warnings, not errors; check the log or `conversation.agent.tools_map` to confirm the MCP tools exist before judging the model.
- With two or more servers, tool names are prefixed `<server>_<tool>`; with one server they are not. A `filter_tools_regex` written for one case drops tools in the other.
- Remote `http://` URLs are accepted for `Agent.mcp_config`; only Agent Plugins packages (S08) require `https` for non-loopback hosts.
- A bare `MCPOAuthAuthCredential(strategy="oauth2")` without a token store leaves the flow to FastMCP's interactive browser login; in a sandbox without a browser, pass `mcp_oauth_token_storage` or a pre-registered client through `MCPOAuthAuthentication`.
- A server that cannot start (or exits during startup) does not cost the other servers their tools: with one good and one failing stdio server, the conversation still offers the good server's tools, prefixed.
- By default the model sees `summary` (and `security_risk`) on every MCP tool, but `tool.action_from_arguments({...})` called directly rejects those keys; strip them first when driving tools without an agent.
- Every MCP observation text starts with `[Tool '<name>' executed.]`; parse the tool's own output after it.
- MCP clients run on a background event loop thread; `on_tools_changed` and `on_tools_reconciled` callbacks run on that thread and must be thread-safe.
- Whether an MCP server keeps per-session state for the agent depends on what the client negotiated, not on the `transport` field: a streamable-HTTP or stdio server that answers `server/discover` gets a sessionless connection (a new session id per call, no standing notification stream), so a server that stores login or progress under the session id loses it between calls. Check `client.initialize_result is None` on the client `create_mcp_tools` returns.
- With `mcp_startup_budget`, the `SystemPromptEvent` is written at initialization with only the tools of servers ready by then and is not updated when late servers join; `conversation.agent.tools_map` and the LLM call's `tools` are the current list. Tools added with `add_mcp_servers` are likewise not in it.
- `add_mcp_servers` connects synchronously (up to the 30 s runtime timeout per server) when the agent is initialized; it checks only an explicit `transport="sse"`, so a `/sse` URL without `transport` is tried as streamable HTTP.
