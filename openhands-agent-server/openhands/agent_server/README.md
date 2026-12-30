# OpenHands Agent Server

The OpenHands Agent Server is a minimal REST API and WebSocket server that provides a programmatic interface for interacting with OpenHands AI agents. It uses the local filesystem to store conversations, events, and workspace files, making it ideal for development, testing, and lightweight deployments.

## Features

- **REST API**: Full CRUD operations for conversations and events
- **WebSocket Support**: Real-time communication with agents
- **Local Storage**: File-based storage for conversations and workspace data
- **CORS Support**: Configurable cross-origin resource sharing
- **Authentication**: Optional session-based API key authentication
- **Webhooks**: Configurable webhook notifications for events
- **Auto-reload**: Development mode with automatic code reloading


## Conversation lifecycle

Conversation metadata separates retained history from runtime availability:

- `runtime_status` reports whether execution infrastructure is available; it does not imply archive state.
- `POST /api/conversations/{id}/archive` sets `archived_at`, hides the conversation from the default search, and stops only runtime infrastructure owned by this server. It does not delete history or workspace files; separately configured runtime retention still applies.
- `POST /api/conversations/{id}/unarchive` clears `archived_at` without provisioning infrastructure or starting agent execution.
- `GET /api/conversations/search?archived=true` returns archived conversations; the default `archived=false` returns active conversations. `GET /api/conversations/count` accepts the same `archived` filter and default.
- `DELETE /api/conversations/{id}` permanently removes the conversation rather than retaining it as archived.

Runtime retention is **expiration**, not conversation archive. When
`conversation_storage_retention_days` is configured, an inactive Docker runtime
can expire: its server-owned home and workspace are deleted, while conversation
history and its encryption identity remain readable. Caller-owned workspaces are
not deleted. Expiration does not change `archived_at` or search membership.
The runtime reports `runtime_status: "missing"`, `can_resume: false`, and
`runtime_error.code: "runtime_expired"`; unarchive cannot restore expired storage,
and resume/reprovision returns HTTP 410. The legacy `.archived.json` runtime marker
is retained on disk for rollback compatibility; it is not the conversation's
`meta.json.archived_at` field. Retention is disabled by default.

`can_resume` describes runtime recovery capability, not permission to execute now:
an explicitly archived conversation must first be unarchived even when
`can_resume` is true. Unarchive only restores catalog visibility; it does not
start compute or guarantee that runtime storage is still available.

Search and count select disjoint archive partitions. A UI's "Show archived", a
backup inventory, or a bulk-cleanup client that needs **all** conversations must
query both `archived=false` and `archived=true` and paginate each independently.
Do not infer archive intent from a missing runtime or substitute a provider's
destructive sandbox-delete operation for a history-preserving archive.

## Quick Start

### Prerequisites

Before starting the server, make sure to build the project and install dependencies:

```bash
make build
```

### Starting the Server

The server can be started using Python's module execution:

```bash
# Start with default settings (host: 127.0.0.1, or 0.0.0.0 when SESSION_API_KEY is set; port: 8000)
uv run python -m openhands.agent_server

# Start with custom host and port
uv run python -m openhands.agent_server --host localhost --port 3000

# Start with auto-reload (for dev)
uv run python -m openhands.agent_server --reload
```

### Command Line Options

- `--host`: Host to bind to (default: `127.0.0.1`, or `0.0.0.0` when a session API key is configured). Without a credential the server refuses to bind a non-loopback host unless `OH_AUTH_DISABLED=true`
- `--port`: Port to bind to (default: `8000`)
- `--reload`: Enable auto-reload

## Configuration

The server can be configured using environment variables or a JSON configuration file.

### Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `OPENHANDS_AGENT_SERVER_CONFIG_PATH` | Path to JSON configuration file | `workspace/openhands_agent_server_config.json` |
| `SESSION_API_KEY` | API key for authentication (optional) | None |
| `OH_AUTH_DISABLED` | Allow starting on a non-loopback host with no credential configured | `false` |
| `OH_SECRET_KEY` | Secret key for encrypting sensitive data (LLM API keys, secrets) in stored conversations. **Required for persistence across restarts.** Falls back to the first session API key. | None |
| `OH_PREVIOUS_SECRET_KEYS` | Earlier secret keys, used only to decrypt, as a JSON list (or `OH_PREVIOUS_SECRET_KEYS_0`, `_1`, ...). See [Rotating the key](#rotating-the-key). | None |
| `OH_CONVERSATION_RUNTIME` | Conversation runtime execution mode: `local` (in-process) or `docker` (isolated per-conversation containers). | `local` |
| `OH_CONVERSATION_IDLE_TTL_SECONDS` | Seconds an idle terminal conversation runtime stays active before suspension (Docker) or in-memory eviction (local). Set to empty/null to disable. | `1200.0` |
| `OH_ALLOW_CORS_ORIGIN_REGEX` | Regular expression for additional allowed CORS origins. Use `https?://.+` to allow any HTTP(S) origin while echoing the concrete origin. | None |
| `OH_TELEMETRY_EXPORTER` | Where events go: `none`, `posthog`, or `http`. See [Telemetry](#telemetry). | `none` |
| `OH_TELEMETRY_POSTHOG_API_KEY` | PostHog project API key. Required by the `posthog` exporter. | None |
| `OH_TELEMETRY_POSTHOG_HOST` | PostHog ingestion host. | `https://us.i.posthog.com` |
| `OH_TELEMETRY_HTTP_ENDPOINT` | Endpoint the `http` exporter POSTs sanitized batches to. | None |
| `OH_TELEMETRY_HTTP_TOKEN` | Bearer token for the `http` exporter, if required. | None |
| `OH_TELEMETRY_CONSENT` | `granted` or `denied`. Seeds or overrides the persisted consent value. | Unset |
| `OH_TELEMETRY_CONSENT_MODE` | `seed` (applies only while consent is `unset`) or `override` (wins over settings). | `seed` |
| `OH_TELEMETRY_SALT` | Key used to pseudonymize conversation ids. Falls back to `OH_SECRET_KEY`, then to a per-process random salt. | None |
| `DO_NOT_TRACK` | Set to `1` to force telemetry off, overriding consent and env. | Unset |

### Configuration File

Create a JSON configuration file (default: `workspace/openhands_agent_server_config.json`):

```json
{
  "session_api_key": "your-secret-api-key",
  "allow_cors_origins": ["https://your-frontend.com"],
  "allow_cors_origin_regex": null,
  "conversations_path": "workspace/conversations",
  "webhooks": [
    {
      "webhook_url": "https://your-webhook-endpoint.com/events",
      "method": "POST",
      "event_buffer_size": 10,
      "num_retries": 3,
      "retry_delay": 5,
      "headers": {
        "Authorization": "Bearer your-webhook-token"
      }
    }
  ]
}
```

### Configuration Options

- **`session_api_key`**: Optional API key for securing the server. If set, all requests must include this key in the `Authorization` header as `Bearer <key>`
- **`allow_cors_origins`**: List of allowed CORS origins (localhost is always allowed)
- **`allow_cors_origin_regex`**: Regular expression for additional allowed CORS origins. Use `https?://.+` to allow any HTTP(S) origin while keeping credential-compatible origin echoing.
- **`webhooks`**: Array of webhook configurations for event notifications

**Note**: Directory configuration (`working_dir`) will be handled at the conversation level rather than globally. These directories are specified when starting a conversation through the API.

### Authentication

A server accepts a **session API key** (`session_api_keys`), its SHA-256 digest
(`session_api_key_hashes`), and/or signed **JWTs** verified against configured
public keys (`auth_public_keys`). A JWT must carry the
`api` scope to reach the surfaces below; an `init`-scope token only reaches
`POST /api/init`. Which credential each surface accepts:

| Surface | Session API key | `api`-scope JWT |
|---|---|---|
| `/api/*` REST routes | `X-Session-API-Key` header | `Authorization: Bearer <jwt>` |
| OpenAI gateway (`/v1/*`) | `X-Session-API-Key` header or `Authorization: Bearer <key>` | `Authorization: Bearer <jwt>` |
| WebSockets (`/sockets/*`) | First frame `{"type":"auth","session_api_key":"..."}`. Deprecated: `X-Session-API-Key` header or `session_api_key` query parameter | First frame `{"type":"auth","token":"<jwt>"}`. Deprecated: `Authorization: Bearer <jwt>` header |
| Workspace files (`/api/conversations/{id}/workspace/*`) | Header, or the workspace cookie | Bearer header, or the workspace cookie |
| Canvas App backend sessions (`/app-backends/{name}/session`) | `X-Session-API-Key` header | `Authorization: Bearer <jwt>` |
| VSCode | `GET /api/vscode/url` takes either credential and returns a URL carrying code-server's own random token; the session key is never the editor's credential | same |

The workspace cookie (`oh_workspace_session_key`) exists because browsers cannot
attach headers to `<iframe src>` or `<img src>` requests. A caller holding either
credential calls `POST /api/auth/workspace-session` and receives an HttpOnly cookie
whose value is a random token. A session-key caller's token does not expire, like
the key itself; a JWT caller's token expires with the JWT. It is not a credential:
only the workspace routes accept it, and it is kept in memory, so a server restart
(or the JWT's expiry) makes the workspace routes answer `401` until the client
mints a new one. A cookie holding the session key itself, as older servers minted
it, is still accepted by the workspace routes (and only by them).

Credentials sent on the WebSocket upgrade request (query parameter or headers) are
deprecated in favor of first-frame auth, because browsers cannot set headers on a
WebSocket and a URL ends up in access logs. A socket authenticated with a JWT is
not closed when the JWT expires; it stays open until the client disconnects.

#### Hashed session keys

`session_api_key_hashes` lets a server verify a session key without holding it.
Each entry is `sha256:` followed by the 64 hex characters of the key's SHA-256
digest (environment: `OH_SESSION_API_KEY_HASHES_0`, `_1`, ...):

```bash
echo "sha256:$(printf %s "$SESSION_API_KEY" | sha256sum | cut -d' ' -f1)"
```

A request carrying a key that hashes to a configured digest is authenticated
everywhere a plaintext session key is. Presenting the digest itself does not
authenticate. A malformed entry is a configuration error, and a server configured
only with hashes counts as authenticated, so it may bind a non-loopback address.
Plaintext keys and hashes can be mixed.

A hash-only server has no plaintext key to send, so its outbound requests (event
and conversation webhooks, the MCP OAuth write-back) carry no `X-Session-API-Key`
header. Put the credential the receiving service expects in the `headers` of each
webhook (see [Webhook Configuration](#webhook-configuration)). A digest is never
used as an encryption key; see [Secret Encryption](#secret-encryption).

#### Short-lived tokens in clients

JWTs expire, so a long session cannot hand the SDK a fixed `api_key`. Pass a
callable that returns the current token instead; it is called for every HTTP
request and every WebSocket (re)connect:

```python
workspace = RemoteWorkspace(
    host="https://agent.example.com",
    working_dir="/workspace",
    api_key_provider=lambda: token_source.current(),  # e.g. a cached, auto-refreshing JWT
    auth_scheme="bearer",  # or "session_api_key" (the default)
)
```

`api_key_provider` takes precedence over `api_key` and is accepted by
`RemoteWorkspace`, `AsyncRemoteWorkspace`, `Workspace(host=...)`, and the
Docker, Apptainer, remote API and Cloud workspaces, which pass it to
`RemoteConversation`. A provider that raises or returns an empty value fails the
request with `CredentialProviderError`; the WebSocket client logs the error and
retries with backoff. The TypeScript client exposes the same options as
`apiKeyProvider` and `authScheme` (`'session-api-key' | 'bearer'`) on its HTTP
and WebSocket clients, and throws `CredentialRefreshError`.

`RemoteWorkspace.get_secrets()` copies the credential header in use at that moment
into each persisted `LookupSecret`. With short-lived tokens that copy expires, so
the orchestrator must replace those secrets (for example on resume) with
`POST /api/conversations/{id}/secrets`. `LookupSecret` header semantics are
unchanged.

#### Warm pools: bootstrap key, then a key bound to one server

Dormant (`deferred_init`) servers of a pool can share one configuration: a single
public key whose `audience` is pool-wide (for example `dormant`) and whose
`scopes` are `["init"]`. The runtime API signs an `init`-scope JWT for that
audience and sends it to `POST /api/init`. The body delivers the credentials of
the initialized server, which replace the pool's key:

```json
{
  "auth_public_keys": [
    {"kid": "orchestrator-1", "public_key": "<PEM or JWK>",
     "issuer": "https://runtime-api.example", "audience": "server-42"}
  ]
}
```

Each delivered key has its own `issuer` and `audience`, so giving the server a
unique audience (such as its ID) makes it reject tokens intended for any other
server or for the pool.

A pool can also deliver hashed keys, so the initialized server never holds a
plaintext session key:

```json
{
  "session_api_key_hashes": ["sha256:<64 hex characters>"],
  "secret_key": "<encryption key for persisted secrets>",
  "auth_public_keys": [
    {"kid": "orchestrator-1", "public_key": "<PEM or JWK>",
     "issuer": "https://runtime-api.example", "audience": "server-42"}
  ],
  "webhooks": [
    {"base_url": "https://app.example/api/v1/webhooks",
     "headers": {"X-Callback-Key": "<credential the receiver checks>"}}
  ]
}
```

What an init does to the credentials the pod booted with:

- Delivering `session_api_keys` or `session_api_key_hashes` replaces both
  session-key lists and the boot public keys. Delivering `auth_public_keys`
  replaces the boot public keys. An init that delivers none of the three keeps
  the boot credentials. An init that would leave a server with public keys
  without any credential is rejected with `422`.
- `secret_key` replaces the boot `secret_key`, which is also the bootstrap
  `X-Init-API-Key`. With `session_api_key_hashes`, `secret_key` is required: a
  missing or blank value is rejected with `422`, so the boot value never remains
  as the encryption key. With plaintext `session_api_keys`, an omitted
  `secret_key` still falls back to the first key when the pod booted without
  one.
- A second init is rejected with `400` and changes nothing. A failed init rolls
  back to dormant and can be retried.
- A server that predates `session_api_key_hashes` rejects the whole request with
  `422` (unknown field). Use that to detect old images and fall back to
  `session_api_keys`.

While dormant, a server answers only `POST`/`GET /api/init`, the probes
(`/alive`, `/health`, `/ready`), `/server_info`, `/`, `/static` and the OpenAPI
and docs routes. Every other HTTP route returns `503` and every WebSocket is
refused before the handshake completes (close code `1013`), before any
credential is checked.

An init token is accepted until its `exp` plus `auth_token_leeway_seconds`
(30 s by default). A token whose `exp` is more than `auth_token_max_lifetime_seconds`
(3600 s by default) after its `nbf` is rejected, but the server applies no separate
cap for `init` tokens, so the issuer chooses a short `exp` (about 30 s). A pool token stays valid
for every dormant server that shares the key until it expires.

### Telemetry

The agent server can emit a small set of **product-analytics** events to PostHog.
It is **disabled by default** and does nothing unless a deployment opts in.

#### This is not the same as the other two observability features

| Feature | What it collects | Where it goes |
|---|---|---|
| **Telemetry** (this section) | Allowlisted lifecycle/failure events. Never prompts, messages, file contents, paths, secrets, request/response bodies, or tracebacks. | PostHog, when configured |
| **LLM completion logging** (`LLM.log_completions_to_file`) | Full prompts, responses, and raw provider payloads for debugging. | The configured folder or completion-log callback. Agent-server can stream these records through completion-log events. |
| **Laminar / OpenTelemetry tracing** | Model/tool spans, timing, usage and SDK LLM message content when tracing is configured. | Your configured OTel/Laminar backend |

Nothing from completion logging or tracing is ever forwarded to telemetry.

The completion-logging option belongs to the SDK and also works in standalone
SDK programs. Its default is `false`. Tracing is enabled separately through
observability configuration, such as an OTLP endpoint or Laminar initialization.
Completion logging remains useful for debugging with a folder or callback.

The old `LLM.log_completions` and `Telemetry.log_enabled` keys were removed in
v1.68.0. Payloads that still carry them load: the value maps onto
`log_completions_to_file` / `Telemetry.completion_logging_enabled` unless the new
key is also present.

#### Consent

There is no deployment "mode" and nothing in the agent-server special-cases a
hosted deployment. It resolves one thing — **effective consent** — and delivery
additionally requires that an exporter is configured.

Consent lives at `misc_settings.telemetry.consent` (`granted` | `denied` |
`unset`), with an optional `misc_settings.telemetry.managed = true` marking the
choice as administrator-managed so a UI can render it read-only. Canvas writes
it through `PATCH /api/settings` like any other frontend preference:

```
PATCH /api/settings
{"misc_settings_diff": {"telemetry": {"consent": "granted"}}}
```

`misc_settings` is otherwise opaque to the agent-server. **This one namespace is
the documented exception**: the frontend still owns the value, the server only
reads it. Nothing else in the container is interpreted.

Because it is ordinary `misc_settings`, consent persists across restarts for
free and needs no settings schema change.

Precedence, highest first:

1. `DO_NOT_TRACK=1` — operator kill switch, overrides everything.
2. `OH_TELEMETRY_CONSENT` when `OH_TELEMETRY_CONSENT_MODE=override`.
3. `misc_settings.telemetry.consent`.
4. The legacy `misc_settings.app_preferences.user_consents_to_analytics` key,
   read only as a fallback so existing users are not reset. Never written.
5. `OH_TELEMETRY_CONSENT` as a seed (the default mode) — applies only while the
   persisted value is `unset`, so an operator default never silently overrules
   an explicit choice.
6. Otherwise `unset`, which is **not** consent.

Revoking takes effect before the settings request returns: delivery stops and
anything already queued is **discarded**, not flushed.

#### Exporters

`OH_TELEMETRY_EXPORTER` selects the transport:

- **`none`** (default) — nothing is delivered. This is what library and headless
  consumers get, and it requires no vendor dependency.
- **`posthog`** — requires `OH_TELEMETRY_POSTHOG_API_KEY` and the optional
  `[posthog]` extra. Without either, telemetry logs one line and stays inactive.
- **`http`** — POSTs sanitized batches to `OH_TELEMETRY_HTTP_ENDPOINT`. Intended
  to front a backend that revalidates auth and consent before forwarding onward,
  so no vendor credentials need to live in the sandbox. Payload shape:

```
POST <endpoint>
Content-Type: application/json
Authorization: Bearer <OH_TELEMETRY_HTTP_TOKEN>   # only when configured

{
  "schema_version": 1,
  "events": [
    {
      "event": "agent_server.conversation_finished",
      "distinct_id": "<user id, or anon:...>",
      "occurred_at": "2026-07-21T10:00:00+00:00",
      "properties": { ... allowlisted properties ... }
    }
  ]
}
```

All three share the same bounded queue, drop-on-failure and capped-shutdown
behaviour.

#### Hosted deployments

A hosted deployment enforces its policy by **seeding** the sandbox's misc
settings before any conversation starts (`consent = granted`, `managed = true`),
not by the agent-server knowing about it. That seeding lives outside this
repository.

#### What is sent

Events: `conversation_created`, `conversation_finished`, `conversation_failed`,
`conversation_error`, `request_failed`, `server_started`, `server_stopped` — all
prefixed `agent_server.`.

Properties are limited to:

- **Envelope** — `schema_version`, `source`.
- **Release / runtime** — `server_version`, `sdk_version`, `tools_version`,
  `build_git_sha`, `build_git_ref`, `python_version`, `platform`,
  `deferred_init` (`true` when the pod booted dormant and was initialized
  through `POST /api/init`).
- **Conversation shape** — `conversation_ref`, `llm_model_family`, `agent_kind`,
  `tool_count`, `is_fork`, `has_agent_profile`, `workspace_kind`,
  `confirmation_policy`.
- **Outcome (bucketed)** — `terminal_status`, `duration_bucket`,
  `event_count_bucket`, `total_tokens_bucket`, `cost_bucket`.
- **Failure** — `error_class`, `error_category`, `error_fingerprint`,
  `error_origin_module`, `error_origin_lineno`, `is_first_party`,
  `is_terminal`, `tool_name`, `error_id`.
- **Request failure** — `route_template` (the parametrised route, never the
  concrete path), `method`, `status_code`.

Magnitudes are bucketed rather than exact, because a raw count joined with a
timestamp is a re-identification vector. `conversation_ref` is a keyed digest,
never the raw conversation UUID. Exception *messages* and tracebacks are never
read at all — failures are grouped by a fingerprint computed from the exception
type and first-party module/line pairs.

#### Identity

Events use the deployment-supplied `user_id` verbatim as the PostHog
`distinct_id`, so they attach to the person your product already identified.
The exporter only ever calls `capture()` — never `identify()`, `alias()`, or
`group_identify()` — so it cannot create a duplicate identity or irreversibly
merge two. Without a `user_id`, an in-memory `anon:<hex>` id is used that resets
on restart and is flagged so PostHog creates no person profile.

Request-scoped activity that has no conversation `user_id` — a failed request,
and future events such as LLM-profile creation — can still be attributed by
sending the frontend's PostHog id in the `X-OpenHands-Telemetry-Distinct-Id`
header (`headers["X-OpenHands-Telemetry-Distinct-Id"] = posthog.get_distinct_id()`).
When absent, those events fall back to the anonymous id. The header is trusted
the same way as `user_id`: the frontend is responsible for setting it correctly.

#### Installation

The PostHog client is an optional extra:

```bash
pip install 'openhands-agent-server[posthog]'
```

Without it, telemetry logs one warning and stays inactive; the server starts
normally.

### Secret Encryption

The server encrypts sensitive data (such as LLM API keys and conversation secrets) when storing conversations to disk. To enable this encryption and ensure secrets persist across server restarts, you **must** set the `OH_SECRET_KEY` environment variable.

#### Setting OH_SECRET_KEY

```bash
# Generate a secure random key (recommended)
export OH_SECRET_KEY=$(openssl rand -hex 32)

# Or set a custom key
export OH_SECRET_KEY="your-secret-key-here"
```


**Important Security Notes:**
- Use a strong, randomly generated key with at least 256 bits of entropy
- Store this key securely (e.g., in a secrets manager or environment variable)
- **If you change this key without listing the old one in `OH_PREVIOUS_SECRET_KEYS`, previously encrypted secrets cannot be decrypted** (see below)
- Without `OH_SECRET_KEY`, secrets will be redacted (not encrypted) and will be lost on restart

#### Rotating the key

To rotate, set the new key as `OH_SECRET_KEY` and the old one in `OH_PREVIOUS_SECRET_KEYS`, then restart:

```bash
export OH_PREVIOUS_SECRET_KEYS="[\"$OLD_KEY\"]"   # or OH_PREVIOUS_SECRET_KEYS_0="$OLD_KEY"
export OH_SECRET_KEY=$(openssl rand -hex 32)
```

The server encrypts only with `OH_SECRET_KEY` and decrypts with it first, then with each previous key in order. Values saved under a previous key are re-encrypted under the new key the next time they are saved; the settings and secrets stores are re-encrypted at startup. Other encrypted files (conversations, LLM profiles, provider connections) move to the new key when next saved, so keep the old key listed for as long as they matter.

Without `OH_SECRET_KEY` the encryption key is the first session API key, so rotating the session key rotates the encryption key too: put the old session key in `OH_PREVIOUS_SECRET_KEYS`. Setting `OH_SECRET_KEY` explicitly keeps the two independent and is recommended. A session key hash is never an encryption key: a server configured only with hashes has no encryption key unless `OH_SECRET_KEY` is set, and a warm-pool init that delivers hashes must also deliver `secret_key`.

If a stored value cannot be decrypted with any configured key, reads return it as unset, and writes to the settings and secrets stores are refused (409 for `PATCH /api/settings`) instead of overwriting it, until the key it was saved under is restored or listed.

#### What Gets Encrypted

The following fields are encrypted when `OH_SECRET_KEY` is set:
- LLM API keys (`agent.llm.api_key`)
- AWS credentials (`agent.llm.aws_access_key_id`, `agent.llm.aws_secret_access_key`)
- Conversation secrets (from the `secrets` field in conversation requests)

#### Behavior Without OH_SECRET_KEY

If `OH_SECRET_KEY` is not set:
- The server will log a warning: `⚠️ OH_SECRET_KEY was not defined. Secrets will not be persisted between restarts.`
- Secrets will be redacted (masked) in stored conversations
- When the server restarts, encrypted secrets cannot be decrypted and will be `None`
- Conversations will need to be recreated with fresh API keys

### Webhook Configuration

Each webhook can be configured with:
- **`base_url`**: The URL that receives notifications: events at `{base_url}/events/{conversation_id}` and conversation info at `{base_url}/conversations`
- **`event_buffer_size`**: Number of events to buffer before sending (default: 10)
- **`num_retries`**: Number of retry attempts on failure (default: 3)
- **`retry_delay`**: Delay between retries in seconds (default: 5)
- **`headers`**: Custom headers to include in webhook requests. The server adds `X-Session-API-Key` after these when it holds a plaintext session key, and overrides a header of that name. A hash-only server has no plaintext key, so put the credential the receiver checks here

### Optional Canvas App backends

A schema-1 `canvas-extension.json` may add a versioned `backend` block. Apps
without this block remain browser-only and require no lifecycle calls.

```json
{
  "schema_version": 1,
  "name": "managed-vscode",
  "display_name": "Managed VS Code",
  "version": "1.0.0",
  "entrypoint": "dist/index.js",
  "backend": {
    "schema_version": 1,
    "artifacts": {
      "linux-amd64": {
        "path": "backend/linux-amd64.tar.gz",
        "sha256": "<64 lowercase hex characters>"
      },
      "linux-arm64": {
        "path": "backend/linux-arm64.tar.gz",
        "sha256": "<64 lowercase hex characters>"
      }
    },
    "argv": [
      "{artifact_dir}/bin/server",
      "--host=127.0.0.1",
      "--port={port}",
      "--data-dir={data_dir}"
    ],
    "health": {
      "path": "/health",
      "timeout_seconds": 30,
      "interval_seconds": 0.1
    },
    "inherit_environment": ["LANG", "PATH", "TZ"]
  }
}
```

The executable must be inside `{artifact_dir}`. The generic `{port}`,
`{data_dir}`, and `{artifact_dir}` placeholders let launchers use the prepared
artifact while the process working directory remains the installed package.
Preparation verifies the selected platform archive's SHA-256, safely extracts
regular files and directories into a content-addressed read-only location,
materializes contained file links as regular copies, and
records approval for the exact installed revision. Updating or replacing the
App invalidates that approval.

Installation, enablement, and bundle mounting never execute backend code. A
client must call `prepare` and then `start`, each with the revision returned by
`GET .../backend`. The lifecycle endpoints are:

- `GET /api/canvas-extensions/installed/{name}/backend`
- `POST .../backend/prepare` with `{"revision": "..."}`
- `POST .../backend/start` with `{"revision": "..."}`
- `POST .../backend/stop`
- `GET .../backend/logs?limit_bytes=65536`
- `DELETE .../backend/data`

Status is one of `missing`, `stopped`, `starting`, `ready`, `unhealthy`, or
`unsupported`. Supported targets are Linux amd64/arm64, macOS amd64/arm64,
and native Windows amd64. Keep Linux entries in `artifacts`; add
`darwin-amd64`, `darwin-arm64`, or `windows-amd64` entries in the optional
`additional_artifacts` map, using the same artifact shape. Canonical entries
win overlaps and unknown platform keys are ignored. Schema 1 still requires
at least one Linux entry; this preserves the published response contract.
A missing artifact for the current platform reports `unsupported` and never
falls back to an artifact for another OS.

The server owns one process tree per installed App, drains bounded logs, and
stops the tree on disable, uninstall, failed startup, or server shutdown.
Navigating away from an App does not stop its backend. Disable and uninstall
preserve mutable data; only the separate data endpoint deletes it.

Windows artifacts must contain a native `.exe` entrypoint, with all required
runtime files bundled beside it. The shared `argv` is expanded without a shell;
`.bat` and `.cmd` launchers are not supported. Archives cannot contain Windows
reserved names, alternate data streams, or case-colliding paths.

On Linux/macOS, ownership uses POSIX process groups. On Windows, an unnamed,
non-inheritable Job Object owns the launcher and its descendants. The launcher
waits for a pipe handshake before executing backend code: the server first
assigns the job and records ownership, then grants launch. If assignment fails,
startup fails without running backend code. If the server dies before the
handshake, pipe EOF releases the waiting launcher; after assignment,
`KILL_ON_JOB_CLOSE` terminates the entire tree. Recovery drops stale Windows
records without signaling PIDs from disk. Hosts that prohibit nested Job Objects
fail startup rather than silently weakening process ownership.

The same launch path is included in the packaged Windows Agent Server. Native
Windows CI covers lifecycle, crash cleanup, failure paths and the packaged
launcher; Mac CI runs the full suite on Mac runners. These platform capabilities
do not supply Windows binaries for extensions whose upstream releases lack them:
code-server currently publishes only Linux/macOS standalone artifacts.

Backends receive no ambient agent-server environment. A manifest may inherit
only the supported non-credential variables (`LANG`, `LC_ALL`, `LC_CTYPE`,
`PATH`, `TMPDIR`, and `TZ`). Windows additionally receives non-secret host
variables (`SYSTEMROOT`, `WINDIR`, `SYSTEMDRIVE`, `COMSPEC`, `PATHEXT`), while
`USERPROFILE`, `TEMP` and `TMP` point into the App's data directory.
Backend subprocesses are owned and constrained by these launch rules, but they are not OS-isolated; use a sandboxed Agent Server
when operating untrusted code. Authenticated HTTP/WebSocket routing to a ready
backend is intentionally outside this lifecycle contract.

## API Documentation

Once the server is running, you can access the interactive OpenAPI documentation at:

```
http://localhost:8000/docs
```

This provides a complete reference for all available endpoints, request/response schemas, and allows you to test the API directly from your browser.

### Key API Endpoints

- **`GET /conversations/search`**: Search and list conversations
- **`POST /conversations`**: Create a new conversation
- **`GET /conversations/{conversation_id}`**: Get conversation details
- **`DELETE /conversations/{conversation_id}`**: Delete a conversation
- **`GET /conversations/{conversation_id}/events`**: Get events for a conversation
- **`POST /conversations/{conversation_id}/events`**: Send a message to the agent
- **`WebSocket /conversations/{conversation_id}/events/socket`**: Real-time event streaming

### Event schema compatibility

The event endpoints use extensible discriminated unions in their OpenAPI
response schemas. New event, action, observation, or tool variants may be added
over time as the platform grows.

If you build a generated or hand-written client, treat discriminator values
such as `kind` as open-ended: **skip or ignore unknown variants instead of
assuming the current set is exhaustive**. This keeps clients
forward-compatible when the server starts returning newer event types.


## WebSocket Communication

The server supports WebSocket connections for real-time communication with agents:

```javascript
const ws = new WebSocket('ws://localhost:8000/conversations/{conversation_id}/events/socket');

ws.onmessage = function(event) {
    const data = JSON.parse(event.data);
    console.log('Received event:', data);
};

// Send a message to the agent
ws.send(JSON.stringify({
    type: 'message',
    content: 'Hello, agent!'
}));
```

## Shared tasks across a conversation tree

Use the task board when a lead and its child conversations divide work. The
server derives the root from parent links. No browser, active model, or socket
is required. Each conversation still has its own local task tracker.

Read `GET /api/conversations/{member_id}/task-board` to discover `root_id` and
`tasks`. To apply a change, send one of the following JSON bodies to
`POST /api/conversations/{member_id}/task-board?root_id={root_id}`. Supply the
latest version of **that task** for every operation after creation.

```json
{"op":"create","id":"parser","title":"Parse events"}
```

```json
{"op":"claim","id":"parser","version":1,"role":"backend"}
```

```json
{"op":"complete","id":"parser","version":2,"commit":"8b73d42"}
```

Check `applied` before starting work. When two workers claim version 1, only
one receives `applied: true`. The other sees the current task, its owner and a
conflict reason. After a timeout, read again before deciding whether to retry.

- A new task starts in `todo`. Optional `depends_on` IDs must already exist
  and be complete before claim. `parallel_group` is a label for display.
- A claim records the calling conversation ID and its role. The owner can
  `block` work with `"blocked":{"reason":"needs fixtures","by":"qa"}`,
  `resume` blocked work, or `complete` work in progress. The commit is a
  reference supplied by the caller. The server does not execute Git.
- The owner or the lead can `release` unfinished work back to `todo`.
  Completed work is final. Deleting the root removes the board with its
  conversation directory. Orphaned members cannot access it.

Opt in on the agent server with `Tool(name="task_board")`. The tool binds
the member ID to the conversation. Read with `{}`, then pass `root_id` and
one of the operations above in `change`. Trusted REST clients select the
member via the path under the existing server credentials. A root ID is
only a scope check. The TypeScript `ConversationClient` exposes the same
operations via `getTaskBoard(memberId)` and
`changeTaskBoard(memberId, rootId, change)`.

## Directory Structure

The server creates and manages the following directory structure:

```
workspace/
├── openhands_agent_server_config.json    # Configuration file
├── conversations/               # Conversation storage
│   ├── {conversation_id}/
│   │   ├── metadata.json       # Conversation metadata
│   │   └── events.jsonl        # Event log
└── project/                    # Agent workspace
    └── (agent files and outputs)
```

## Docker Conversation Runtime Lifecycle

When the agent server is configured with `OH_CONVERSATION_RUNTIME=docker`, each conversation executes in an isolated Docker container running an internal agent-server instance. This architecture ensures complete execution isolation, private workspace mounts, and dedicated credential boundaries.

### Container Lifecycle & Automatic Suspension

1. **On-Demand Provisioning**: Containers are not pre-warmed for every conversation in storage. Instead, `DockerConversationRegistry.get_or_create()` starts a container on-demand when the conversation is first created or accessed by an incoming request.
2. **Active Lease Tracking**: When an HTTP request is received (such as sending a message, updating settings, or proxying workspace files) or a WebSocket subscriber connects, an active lease is acquired on the runtime. As long as any request is actively streaming or any socket is connected, the container is never suspended.
3. **Idle Detection**: A background task periodically checks running containers against `OH_CONVERSATION_IDLE_TTL_SECONDS`. It stops a container only when the persisted execution status is terminal (`finished`, `error`, or `stuck`), the idle TTL has elapsed, and no request lease or attached WebSocket session is held. Conversations that are `running`, `idle`, `paused`, or `waiting_for_confirmation` keep their containers.
4. **Stop coordination**: Before `docker stop`, the registry re-checks the lease, the attached session, the idle deadline, and the lease generation under its lock. A request that arrives while the status is being read keeps the container. If `docker stop` fails, the container stays tracked and the next access reuses it.
5. **Transparent Resume**: When an interaction occurs on a suspended conversation, `get_or_create()` recreates the container, mounts the existing workspace and persistence data, and resumes seamlessly.

### Runtime Suspension vs. Conversation Deletion

It is essential to distinguish between **suspending a runtime** and **deleting a conversation**:

| Operation | Trigger | What Happens to Docker Container | Persisted Conversation Data & Workspace | Resumable? |
|---|---|---|---|---|
| **Runtime Suspension** | Automatic after idle timeout (`OH_CONVERSATION_IDLE_TTL_SECONDS`) or manual runtime release | Stopped and released to reclaim CPU, RAM, and writable layers | **Preserved intact** on the host filesystem (bind-mounted events, metadata, workspace files, credentials) | **Yes** — automatically recreated on next request with same conversation ID and full history |
| **Conversation Deletion** | `DELETE /api/conversations/{id}` | Stopped and destroyed immediately | **Permanently removed** from the host filesystem (conversation directory, metadata, and outer-owned state) | **No** — conversation is deleted from the catalog |

## Development

For development, the server runs with auto-reload enabled by default. Any changes to the source code will automatically restart the server.

### Running Tests

```bash
# Run all agent server tests
uv run pytest tests/agent_server/

# Run with coverage
uv run pytest tests/agent_server/ --cov=openhands.agent_server
```

## Security Considerations

- **Authentication**: Use `session_api_key` in production environments
- **Secret Encryption**: Always set `OH_SECRET_KEY` in production to encrypt sensitive data
- **CORS**: Configure `allow_cors_origins` appropriately for your use case
- **Network**: The server binds to `0.0.0.0` by default - restrict access as needed
- **File System**: The server has full access to the configured workspace directory

## Troubleshooting

### Common Issues

1. **Port already in use**: Change the port using `--port` option
2. **Permission denied**: Ensure the user has write access to the workspace directory
3. **Configuration not found**: Check the `OPENHANDS_AGENT_SERVER_CONFIG_PATH` environment variable
4. **CORS errors**: Add your frontend domain to `allow_cors_origins`
5. **LLM API keys are None after restart**: This happens when `OH_SECRET_KEY` is not set or has changed. Set `OH_SECRET_KEY` before starting the server to encrypt and persist secrets. Note: If you change the key, previously encrypted secrets cannot be decrypted.

### Logs

The server logs important events to stdout. For debugging, check:
- Server startup messages
- Configuration loading
- API request/response logs
- WebSocket connection events
