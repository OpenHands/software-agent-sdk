# OpenHands Agent Server TypeScript Client

The OpenHands Software Agent SDK provides Python, TypeScript, and REST APIs for **building agents that work with code**. This package is the browser-compatible TypeScript client for the Agent Server API, shipped and versioned as part of the Software Agent SDK. It mirrors the structure and functionality of the Python [OpenHands Software Agent SDK](https://github.com/OpenHands/software-agent-sdk), and controls remote Agent Server conversations: it connects to an Agent Server running the agent runtime and does not bundle a local agent implementation.

## ✨ Browser Compatible

This client is **fully browser-compatible** and works without Node.js dependencies. File operations use browser-native APIs like `Blob`, `File`, and `FormData` instead of file system operations. Perfect for web applications, React apps, and other browser-based projects.

It also runs on Node.js servers, which have the same Web APIs (`fetch`, `AbortSignal`, `Blob`, `FormData`). A server that runs agents for its own users can pass its own `fetch` and cancel each call (see [Embedding in a host application](#embedding-in-a-host-application)). The one Node-only path is `BashClient.batchGetEvents`, a GET request with a body, which browsers cannot send.

## Installation

This package is published to npm and GitHub Packages from the `clients/typescript` directory of the OpenHands Software Agent SDK repository.

### Option 1: Configure .npmrc

Add this to your `.npmrc` file:

```
@openhands:registry=https://npm.pkg.github.com
```

Then install normally:

```bash
npm install @openhands/typescript-client
```

### Option 2: Direct install with registry flag

```bash
npm install @openhands/typescript-client --registry=https://npm.pkg.github.com
```

## Agent Server API contract

Selected handwritten clients are statically checked against generated types in
`src/generated/agent-server-schema.ts`. The source is the exact Agent Server
release configured by `package.json` → `config.agentServerImage`.

```bash
npm run generate:agent-server-api
npm run check:agent-server-api
npm run test:agent-server-api-tooling
```

The generator downloads the matching SDK release's `openapi.json`. For older
releases that predate that artifact, it starts the exact pinned image in a
temporary Docker container with no host mounts, exports `/openapi.json`, and
removes the container. CI regenerates the file and fails if it differs. During
SDK development, `AGENT_SERVER_OPENAPI_PATH=/path/to/openapi.json` can supply a
local candidate contract while retaining the pinned image metadata in the
generated file.

Pinned PR CI is reproducible and required. A separate weekly
`agent-server-sdk-main-audit` workflow exports the contract from one exact SDK
`main` commit, records that SHA, and opens or updates an informational drift
issue. Ordinary client PRs never generate from the moving SDK branch.


## Repository boundaries

The `clients/typescript` package in this repository owns the browser-compatible typed client for the OpenHands Agent Server API. The Python packages and Agent Server in this repository own the canonical API implementation and agent behavior; [`OpenHands/OpenHands`](https://github.com/OpenHands/OpenHands) consumes this client for Agent Canvas UI; and [`OpenHands/extensions`](https://github.com/OpenHands/extensions) owns reusable skills, plugins, automations, and integrations; [`OpenHands/automation`](https://github.com/OpenHands/automation) owns scheduling, webhooks, run history, and dispatching.

The normal flow is SDK/Agent Server → OpenAPI contract → this client → Agent Canvas. Add typed endpoint access under `clients/typescript`, backend behavior in the Python SDK or Agent Server packages, UI in Canvas, and automation lifecycle behavior in `automation`.

## Quick Start

### Start an AgentServer

You'll need an AgentServer running somewhere for the client to connect to. You can run one in docker:

```bash
docker run -p 127.0.0.1:8000:8000 -p 127.0.0.1:8001:8001 \
  -e SESSION_API_KEY="$SESSION_API_KEY" \
  -e OH_ALLOW_CORS_ORIGINS='["*"]' \
  ghcr.io/openhands/agent-server:71b070d-python
```

### Creating a Conversation

```typescript
import { Conversation, Agent, Workspace } from '@openhands/typescript-client';

const agent = new Agent({
  llm: {
    model: 'gpt-4',
    api_key: 'your-openai-api-key',
  },
});

// Create a remote workspace
const workspace = new Workspace({
  host: 'http://localhost:3000',
  workingDir: '/tmp',
  apiKey: 'your-session-api-key',
});

const conversation = new Conversation(agent, workspace, {
  callback: (event) => {
    console.log('Received event:', event);
  },
});

// Start the conversation with an initial message
await conversation.start({
  initialMessage: 'Hello, can you help me write some code?',
});

// Start WebSocket for real-time events
await conversation.startWebSocketClient();

// Send a message and run the agent
await conversation.sendMessage('Create a simple Python script that prints "Hello World"');
await conversation.run();
```

### Short-lived tokens (refreshable credentials)

Instead of a static `apiKey`, pass `apiKeyProvider`: a function (sync or async)
returning the current credential. It is called for every HTTP request and every
WebSocket (re)connect, so a refreshed JWT is always used. `authScheme` selects how
it is sent: `'session-api-key'` (default, `X-Session-API-Key`) or `'bearer'`
(`Authorization: Bearer`; first-frame `token` on WebSockets).

```typescript
const workspace = new RemoteWorkspace({
  host: 'http://localhost:8000',
  workingDir: '/workspace',
  apiKeyProvider: () => tokenSource.current(),
  authScheme: 'bearer',
});
```

`apiKeyProvider` takes precedence over `apiKey` on `HttpClient`, `AgentServerClient`,
`ConversationManager`, `RemoteWorkspace`, the per-endpoint clients,
`WebSocketCallbackClient`, `BashWebSocketClient` and `ConversationEventStream`.
A provider that throws or returns an empty value rejects the request with
`CredentialRefreshError`; a WebSocket reports it through its error callback and
retries with backoff. Static `apiKey` usage is unchanged.

`CloudClient` keeps its static `apiKey` (a Cloud API bearer key).

### Embedding in a host application

A host that runs agents for its own users (an orchestrator, a job runner, a chat
bridge) usually needs to own the network path and the lifetime of every request.

**Custom `fetch`.** Pass `fetch` to `ConversationManager`, `AgentServerClient`,
`RemoteWorkspace` or any per-endpoint client, and every HTTP request goes through it,
for example a guarded transport that checks egress or adds tracing. It must honor
`init.signal`. WebSocket connections do not use it. The one GET request that carries a
body (`BashClient.batchGetEvents`) cannot go through a `fetch` and is refused when a
custom `fetch` is set.

```typescript
const conversations = new ConversationClient({ host, apiKey, fetch: guardedFetch });
```

**Per-call cancel and timeout.** Every public method that calls the server takes a last
`CallOptions` argument, `{ signal?, timeout? }`. A cancelled call rejects with the abort
error, not a timeout error. `timeout` (milliseconds) overrides the client's timeout and a
method's own default.

```typescript
await conversations.getConversation(id, { signal: run.signal, timeout: 10_000 });
await conversation.run({ signal: run.signal });
```

**A saved message whose run did not start.** When the server's run capacity is full, a
message sent with `run: true` (or an `ask_user` answer) is still saved, and the server
answers 429. The client rejects with `RunNotStartedError`. Do not send the message
again, or the agent gets it twice: start the run with `runConversation` later.
`retryAfterMs` gives the server's `Retry-After`, when it sends one.

```typescript
try {
  await conversations.sendEvent(id, message, { run: true });
} catch (error) {
  if (!isRunNotStartedError(error)) throw error;
  await sleep(error.retryAfterMs ?? 5_000);
  await conversations.runConversation(id);
}
```

**When a run is over.** `isTerminalStatus(status)` is true for `finished`, `error` and
`stuck`, as in the Python SDK. `idle` is not terminal: it is also the status before a run
starts.

**New events and the final answer.** `ConversationEventTail` polls a conversation for
the events added since the last poll, each once and in order. It continues from the last
event it returned, so a poll reads only new events however long the conversation is.
Save `lastEvent` to resume after a restart with `{ after }`. `getAgentFinalResponse`
returns the agent's final answer: the text of its last `finish` call or its last
message.

```typescript
const tail = new ConversationEventTail(conversations, id);
await tail.poll(); // starts after the newest event
await conversations.sendEvent(id, message, { run: true });
while (!isTerminalStatus((await conversations.getConversation(id)).execution_status)) {
  for (const event of await tail.poll({ signal })) report(event);
  await sleep(1_000);
}
const { response } = await conversations.getAgentFinalResponse(id);
```

### Loading an Existing Conversation

```typescript
// Create a remote workspace for the existing conversation
const workspace = new Workspace({
  host: 'http://localhost:3000',
  workingDir: '/tmp',
  apiKey: 'your-session-api-key',
});

const conversation = new Conversation(agent, workspace, {
  conversationId: 'conversation-id-here',
});

// Connect to the existing conversation
await conversation.start();
```

### Using the Workspace

```typescript
// Execute commands
const result = await conversation.workspace.executeCommand('ls -la');
console.log('Command output:', result.stdout);
console.log('Exit code:', result.exit_code);

// Access lower-level bash APIs from the workspace
const bashCommand = await conversation.workspace.bash.startCommand('ls -la');
const bashEvents = await conversation.workspace.bash.searchEvents({
  command_id__eq: bashCommand.id,
  limit: 20,
});

// Upload a file
const uploadResult = await conversation.workspace.fileUpload(
  './local-file.txt',
  '/remote/path/file.txt'
);

// Download the raw bytes: content is a Blob and file_size is its byte length
const downloadResult = await conversation.workspace.fileDownload('/remote/path/file.txt');

// Read UTF-8 text explicitly
const text = await conversation.workspace.downloadAsText('/remote/path/file.txt');
```

### Server-wide Operations

```typescript
import { ConversationManager } from '@openhands/typescript-client';

const manager = new ConversationManager({
  host: 'http://localhost:3000',
  apiKey: 'your-session-api-key',
});

const serverInfo = await manager.server.getServerInfo();
const providers = await manager.llm.getProviders();
const tools = await manager.tools.listTools();
const acpCount = await manager.acp.countConversations();
```

### Updating MCP settings

Persisted MCP servers use their settings-map key as stable identity. Create,
update, or delete one server without fetching and resending the whole catalog:

```typescript
const settings = manager.settings;

await settings.createMcpServer('github', {
  transport: 'http',
  url: 'https://example.test/mcp',
});

await settings.patchMcpServer('github', {
  url: 'https://example.test/mcp/v2',
});

await settings.deleteMcpServer('old-server');
```

An omitted patch field preserves its stored value, including credentials.
Supplying a value replaces it, and `null` explicitly clears a supported
optional field or deletes a map entry. Each helper sends one
request to the corresponding Agent Server MCP settings operation.

If you need the lower-level endpoint-specific clients directly, import them from the secondary entrypoint:

```typescript
import { ServerClient, BashClient } from '@openhands/typescript-client/clients';
```

### Aggregate Agent Server and Cloud Clients

The `/clients` entrypoint also exposes aggregate clients. `AgentServerClient` bundles every agent-server endpoint client behind namespaces, and `CloudClient` covers the OpenHands Cloud app API (bearer auth, org scoping, and an optional proxy for runtime-sandbox calls):

```typescript
import { AgentServerClient, CloudClient } from '@openhands/typescript-client/clients';

const agentServer = new AgentServerClient({
  host: 'http://localhost:3000',
  apiKey: 'your-session-api-key',
});
const health = await agentServer.server.getHealth();
const conversations = await agentServer.conversations.searchConversations();

const cloud = new CloudClient({
  host: 'https://app.all-hands.dev',
  apiKey: 'your-cloud-api-key',
  orgId: 'optional-org-id', // sent as X-Org-Id on every request
  // Optional: requests with `hostOverride` (runtime-sandbox calls) are
  // routed through this agent-server's /api/cloud-proxy endpoint instead
  // of being sent to the host directly.
  proxy: { host: 'http://localhost:3000', apiKey: 'your-session-api-key' },
});
const orgs = await cloud.getOrganizations();
const created = await cloud.createConversation({ initial_message: 'Fix the bug' });
```

To obtain a Cloud API key interactively, use the device-flow helpers:

```typescript
import { startDeviceFlow, pollForToken } from '@openhands/typescript-client/clients';

const requestMetadata = {
  headers: { 'X-My-Client': 'my-client-name' },
};
const auth = await startDeviceFlow('https://app.all-hands.dev', requestMetadata);
console.log(`Approve this device at ${auth.verification_uri_complete}`);
const token = await pollForToken('https://app.all-hands.dev', auth.device_code, {
  interval: auth.interval,
  ...requestMetadata,
});
const cloud = new CloudClient({
  host: 'https://app.all-hands.dev',
  apiKey: token.access_token,
});
```

### Working with Events

```typescript
// Access the events list
const events = await conversation.state.events.getEvents();
console.log(`Total events: ${events.length}`);

// Iterate through events
for await (const event of conversation.state.events) {
  console.log(`Event: ${event.kind} at ${event.timestamp}`);
}
```

### Managing Conversation State

```typescript
// Get conversation status
const status = await conversation.state.getAgentStatus();
console.log('Agent status:', status);

// Get conversation stats
const stats = await conversation.conversationStats();
console.log('Total events:', stats.total_events);

// Set confirmation policy
await conversation.setConfirmationPolicy({ type: 'always' });

// Update secrets
await conversation.updateSecrets({
  API_KEY: 'secret-value',
  DATABASE_URL: () => process.env.DATABASE_URL || 'default-url',
});
```

### Displaying a Conversation Budget

Set `maxBudgetPerRun` when creating a remote conversation, using an Agent Server
that supports `max_budget_per_run`. Omit it or pass `null` for no limit.

```typescript
const conversation = await manager.createConversation(agent, { maxBudgetPerRun: 5 });
const info = await manager.getConversation(conversation.id);
const spent = Object.values(info.stats?.usage_to_metrics ?? {}).reduce(
  (total, metrics) => total + (metrics.accumulated_cost ?? 0),
  0
);
console.log({ spent, limit: info.max_budget_per_run });
```

Both amounts are in USD. Despite its legacy name, the limit applies to the
conversation's accumulated cost, including earlier runs. The server checks the
limit after each completed agent step, so a step may overshoot it. The same
`stats.usage_to_metrics` costs arrive in WebSocket state updates while running;
use those updates to refresh a live display. The configured limit remains
available from the conversation's REST response after reconnecting.

To change the limit later, send `max_budget_per_run` in a conversation update.
Omit it to keep the current limit, or pass `null` to remove it:

```typescript
await manager.updateConversation(conversation.id, { max_budget_per_run: 10 });
```

### Editing Conversation Tags

`ConversationClient` and `CloudClient` share one tag edit operation. A string
sets a key, `null` deletes it, and other tags are kept:

```typescript
import type { ConversationTagPatch } from '@openhands/typescript-client/clients';

const patch: ConversationTagPatch = { team: 'core', stale: null };
// `client` is a ConversationClient or a CloudClient.
const updated = await client.updateConversationTags(conversationId, patch);
```

`CloudClient` sends only the edited keys, scoped to the client's org. The
Agent Server `PATCH` replaces all tags, so `ConversationClient` reads the
tags, merges the edit, writes the result and reads it back; another client's
edit made in between can be lost. A refused save rejects with `HttpError`. A
save whose result does not show every edit, such as a server-owned Projects
tag, rejects with `ConversationTagsNotAppliedError`; the patch's other edits
may already be saved. A value other than a string or `null` throws a
`TypeError` before any request.

## API Reference

### Standalone prompt enhancement

Use `PromptEnhancementClient` to improve a draft before creating a conversation.
The server resolves the saved profile's credentials and does not run an agent or
tools. Call `checkAvailability` before presenting the feature; it verifies the
server capability and whether the selected profile resolves, but does not test
provider availability.

```typescript
import { PromptEnhancementClient } from '@openhands/typescript-client/clients';

const prompts = new PromptEnhancementClient({
  host: 'http://localhost:3000',
  apiKey: 'your-session-api-key',
});
const availability = await prompts.checkAvailability('default');

if (availability.available) {
  const controller = new AbortController();
  const result = await prompts.enhancePrompt(
    { profile_name: 'default', text: 'Find the cause of this error.' },
    { signal: controller.signal }
  );
  console.log(result.enhanced_text);
}
```

Aborting rejects the client request promptly. A disconnected client may not
cancel the provider request; the Agent Server enforces its own timeout.
Prompt enhancement is unavailable while LLM tracing or payload logging is enabled.
Profiles with custom provider body options or subscription authentication are also
unavailable: they cannot guarantee the no-tools, no-storage and output-token
boundaries. Generation uses at most 8,192 output tokens, retaining a smaller
profile limit when configured.
Context-only OpenTelemetry instrumentation can still record private text in
provider exceptions, so it is also rejected.

### Conversation

Factory function that creates conversations with OpenHands agents.

#### Constructor

- `new Conversation(agent, workspace, options?)` - Create a new conversation instance

#### Instance Methods

- `start(options?)` - Start the conversation (creates new or connects to existing)

- `sendMessage(message)` - Send a message to the agent
- `run()` - Start agent execution
- `pause()` - Pause agent execution
- `setConfirmationPolicy(policy)` - Set confirmation policy
- `sendConfirmationResponse(accept, reason?)` - Respond to confirmation requests
- `updateSecrets(secrets)` - Update conversation secrets
- `startWebSocketClient()` - Start real-time event streaming
- `stopWebSocketClient()` - Stop real-time event streaming
- `conversationStats()` - Get conversation statistics
- `close()` - Clean up resources

#### Properties

- `id` - Conversation ID
- `state` - RemoteState instance for accessing conversation state
- `workspace` - RemoteWorkspace instance for command execution and file operations

### RemoteWorkspace

Handles remote command execution and file operations.

#### Methods

- `executeCommand(command, cwd?, timeout?)` - Execute a bash command
- `fileUpload(sourcePath, destinationPath)` - Upload a file
- `fileDownload(sourcePath)` - Download raw bytes in `result.content` as a `Blob`
- `downloadAsBlob(sourcePath)` - Download raw bytes as a `Blob`
- `downloadAsText(sourcePath)` - Download and decode UTF-8 text
- `gitChanges(path)` - Get git changes for a path
- `gitDiff(path)` - Get git diff for a path
- `close()` - Clean up resources

#### Download compatibility

Successful `RemoteWorkspace.fileDownload()` calls return a `Blob` in `content`
for every file, including text files. `file_size` is the number of downloaded
bytes. This preserves binary data that earlier versions could corrupt by
decoding it as UTF-8.

If you previously treated `result.content` as a string, use `downloadAsText()`
or decode the returned Blob explicitly. The declared result type still allows
`string | Blob`, so narrow it before calling Blob methods:

```typescript
const result = await workspace.fileDownload('/remote/path/file.txt');
if (result.content instanceof Blob) {
  const text = await result.content.text();
  console.log(text);
}
```

`fileDownload()` takes only the remote source path and returns the content; it
does not write a local file. To trigger a browser download, use
`workspace.downloadAndSave(sourcePath, saveAsFileName)`.

### RemoteState

Manages conversation state and provides access to events.

#### Properties

- `id` - Conversation ID
- `events` - RemoteEventsList instance

#### Methods

- `getAgentStatus()` - Get current agent execution status
- `getConfirmationPolicy()` - Get current confirmation policy
- `getActivatedKnowledgeSkills()` - Get activated knowledge skills
- `getAgent()` - Get agent configuration
- `getWorkspace()` - Get workspace configuration
- `getPersistenceDir()` - Get persistence directory
- `modelDump()` - Get state as plain object
- `modelDumpJson()` - Get state as JSON string

### RemoteEventsList

Manages conversation events with caching and synchronization.

#### Methods

- `addEvent(event)` - Add an event to the cache
- `length()` - Get number of cached events
- `getEvent(index)` - Get event by index
- `getEvents(start?, end?)` - Get events slice
- `createDefaultCallback()` - Create a default event callback

### WebSocketCallbackClient

Handles real-time event streaming via WebSocket. It and `BashWebSocketClient`
use the runtime's global `WebSocket` (browsers, Node 22+), looked up when a
socket opens; on an older Node, assign a constructor such as the `ws` package to
`globalThis.WebSocket` first.

#### Methods

- `start()` - Start WebSocket connection
- `stop()` - Stop WebSocket connection

## Types

The library includes comprehensive TypeScript type definitions:

- `ConversationID` - Conversation identifier type
- `Event` - Base event interface
- `Message` - Message interface with content
- `AgentBase` - Agent configuration interface
- `CommandResult` - Command execution result
- `FileOperationResult` - File operation result
- `ConversationStats` - Conversation statistics
- `AgentExecutionStatus` - Agent status enum
- And many more...

## Error Handling

When the server answers with an error status, the client throws an `HttpError`:

```typescript
import { isHttpError } from '@openhands/typescript-client';

try {
  await conversation.sendMessage('Hello');
} catch (error) {
  if (isHttpError(error)) {
    console.error(`HTTP Error ${error.status}: ${error.statusText}`);
    // The server's own message, e.g. "Profile 'missing' not found".
    console.error('Detail:', error.detail ?? 'none');
    console.error('Response:', error.response);
  } else {
    console.error('Unexpected error:', error);
  }
}
```

- `status`, `statusText`: the HTTP status.
- `response`: the error body: parsed JSON when the server sent JSON, otherwise the text, or
  `null` when the body could not be read.
- `message`: transport text for logs, `HTTP request failed (<status> <text>): <body>`.
- `detail`: the server's readable message, or `undefined` when the body has none:
  - `{"detail": "..."}` gives the string.
  - A validation error body (`{"detail": [{"loc", "msg", "type"}, ...]}`, usually a 422)
    gives the `msg` of a single entry. Several entries are joined with `"; "`, each
    prefixed with its field name (the last string in `loc`), e.g.
    `name: Field required; model: Field required`.
  - `{"detail": {"message": "...", ...}}` gives the `message`.
  - Any other body, such as a proxy's HTML error page, gives `undefined`.
- `validationErrors`: the `{ loc, msg, type }` entries of a validation error body, or
  `undefined`. Use it to point each message at its form field.

`isHttpError(error)` also recognizes an `HttpError` thrown by another copy of this package
(for example when an app and a library each bundle their own), where
`error instanceof HttpError` is false, as long as that copy is a version that
includes `isHttpError` (older copies do not brand their errors). `instanceof` still
works within one copy.

`retryAfterMs` is the server's `Retry-After` in milliseconds (from delay seconds or an
HTTP date), or `undefined` without one. `RunNotStartedError`, a subclass of `HttpError`,
marks a 429 for input that was saved while the run could not start (see
[Embedding in a host application](#embedding-in-a-host-application)).

## Development

### Building

```bash
npm run build
```

### Development Mode

```bash
npm run dev
```

### Linting

```bash
npm run lint
```

### Formatting

```bash
npm run format
```

## Testing

### Unit Tests

Run unit tests (no external dependencies required):

```bash
npm test
```

### Integration Tests

Integration tests require a running agent-server in Docker with a mounted workspace. These tests verify the full functionality against a real server.

#### Prerequisites

1. Docker installed and running
2. LLM API key (e.g., Anthropic or OpenAI)

#### Running Integration Tests Locally

1. Create a workspace directory:

   ```bash
   mkdir -p /tmp/agent-workspace
   chmod 777 /tmp/agent-workspace
   ```

2. Start the agent-server container (software-agent-sdk v1.44.0):

   ```bash
   docker run -d \
     --name agent-server \
     -p 127.0.0.1:8010:8000 \
     -v /tmp/agent-workspace:/workspace \
     -e OH_AUTH_DISABLED=true \
     ghcr.io/openhands/agent-server:1.44.0-python --host 0.0.0.0
   ```

3. Wait for the server to be ready:

   ```bash
   # Check server health
   curl http://localhost:8010/health
   ```

4. Run integration tests:

   ```bash
   export LLM_API_KEY="your-api-key"
   export LLM_MODEL="anthropic/claude-sonnet-5-5"
   npm run test:integration
   ```

5. Cleanup:
   ```bash
   docker stop agent-server && docker rm agent-server
   ```

#### Environment Variables

| Variable              | Required | Default                 | Description                                                   |
| --------------------- | -------- | ----------------------- | ------------------------------------------------------------- |
| `LLM_API_KEY`         | Yes      | -                       | API key for the LLM provider                                  |
| `LLM_MODEL`           | Yes      | -                       | LLM model name (e.g., `anthropic/claude-sonnet-5-5`) |
| `LLM_BASE_URL`        | No       | -                       | Custom base URL for LLM API                                   |
| `AGENT_SERVER_URL`    | No       | `http://localhost:8010` | URL of the agent server                                       |
| `HOST_WORKSPACE_DIR`  | No       | `/tmp/agent-workspace`  | Path to workspace on host                                     |
| `AGENT_WORKSPACE_DIR` | No       | `/workspace`            | Path to workspace inside container                            |
| `TEST_TIMEOUT`        | No       | `120000`                | Test timeout in milliseconds                                  |

#### Integration Test Coverage

The integration tests cover:

- **Workspace Operations**: Command execution, file upload/download, round-trip operations
- **Conversation Lifecycle**: Creation, message sending, running agents, pausing
- **Event Streaming**: WebSocket connections, event callbacks, different event types
- **HTTP Client**: Health checks, GET/POST requests, error handling
- **End-to-End Tasks**: File creation/modification/deletion via agent, multi-step tasks

#### CI/CD

Integration tests run automatically in GitHub Actions when:

- Pushing to `main` or `develop` branches
- Opening pull requests to these branches
- Manually triggering the workflow

The workflow requires the following secrets:

- `LLM_API_KEY`: API key for the LLM provider
- `LLM_MODEL` (optional): Override the default model

### Running All Tests

```bash
npm run test:all
```

## License

MIT

## Contributing

Contributions are welcome! Please feel free to submit a Pull Request.

### Browser conversation event streams

`ConversationEventStream` from `@openhands/typescript-client/clients` owns the
Agent Server event socket transport. Use it when an application already manages
conversation state and needs raw event frames and connection lifecycle callbacks.
It authenticates with the first frame, preserves replay parameters, reconnects
with exponential backoff and jitter when enabled, and aborts stalled handshakes
after 10 seconds. It does not retain message history.

```typescript
import {
  ConversationEventStream,
  buildConversationEventStreamUrl,
} from '@openhands/typescript-client/clients';

const stream = new ConversationEventStream({
  url: buildConversationEventStreamUrl(agentServerUrl, conversationId),
  sessionApiKey,
  queryParams: { resend_mode: 'all' },
  reconnect: { enabled: true },
  onMessage: (frame) => handleEvent(JSON.parse(frame.data)),
  onStateChange: (state) => renderConnectionState(state),
});
stream.start();
// When the stream is open:
stream.send(JSON.stringify({ role: 'user', content: [{ type: 'text', text: 'Hello' }], run: true }));
// When the owner is disposed:
stream.stop();
```

`updateOptions` refreshes callbacks and credentials without reconnecting; new
credentials take effect on the next handshake. `reconnect()` replaces the active
socket and resets the retry budget. `send()` throws while disconnected, allowing
the application to use `ConversationClient.sendEvent` as a REST fallback.
The client requires a Web-standard global `WebSocket` only when started and has
no Node-specific imports. Pass credentials through `sessionApiKey`; credentials
in the socket URL or query parameters are rejected.
