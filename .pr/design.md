# OpenAI subscription broker for per-conversation Docker runtimes

## Problem

A per-conversation Docker container has its own `/var/openhands/.openhands`
persistence directory and never sees the host's `auth/openai_oauth.json`.
Loading a subscription LLM profile inside the container therefore calls
`create_subscription_llm_from_config`, finds no login, and conversation start
returns HTTP 422.

## Design

```
host agent-server                           conversation container
------------------                          ----------------------
OpenAI OAuth store (host only)             LLM (auth_type=subscription)
        |                                           |
        | refresh under lock + atomic save          | broker token (scoped)
        v                                           v
DockerSubscriptionBroker  <---- HTTP ----  OH_SUBSCRIPTION_BROKER_URL
  POST /conversations/{id}/responses       OH_SUBSCRIPTION_BROKER_TOKEN
        |
        | host Authorization + chatgpt-account-id
        v
chatgpt.com/backend-api/codex/responses
```

- The broker is owned by `DockerConversationRegistry`, starts lazily with the
  Docker runtime, and binds only to the Docker bridge gateway (or an explicitly
  configured non-wildcard IP). It never binds a wildcard address.
- Each conversation grant is a random 256-bit token; only its SHA-256 digest is
  stored in memory, keyed to the conversation UUID and the normalized models
  taken from the launch's subscription LLM routes. Tokens are replaced when a
  container is rebuilt and revoked when its runtime stops or fails to start.
- Requests must present `Authorization: Bearer <token>` on the conversation's
  own path. The broker overwrites upstream `Authorization` and
  `chatgpt-account-id`, strips client cookies/spoofed headers, does not follow
  redirects, bounds body size, and maps upstream 401/403 to a sanitized
  `subscription_login_required` error. Logs contain only conversation ids.
- The host remains the only owner of OAuth credentials. Token refresh is
  serialized across threads/processes with a per-directory thread lock plus
  file lock and atomic credential writes, so rotating refresh tokens are not
  redeemed concurrently. Revoked refreshes delete the unusable credential and
  fail closed.
- In the container, `create_subscription_llm_from_config` detects the
  host-injected broker URL/token and builds a subscription LLM whose private
  broker token is used as the LiteLLM API key. No OAuth access/refresh token,
  host credential file, or host persistence directory is mounted or serialized;
  broker URLs and tokens are absent from start requests, model dumps, events,
  and logs. Local (in-process) subscription, API-key, and ACP paths keep their
  existing behavior.
- `OpenHandsAgentSettings.llm` now preserves `RouterLLM` through serialization/
  validation and `create_subscription_llm_from_config` hydrates every
  subscription route, so routed profiles work in the container too.
- Before a conversation is provisioned, the host verifies that the source uses
  subscription models and that a usable host login exists (or refreshes it).
  Missing/revoked login returns `422` with code `subscription_login_required`
  before any runtime manifest or conversation directory is written.
- `RuntimeIdentity` records `subscription_enabled` and `subscription_models` so
  resumed containers receive a broker grant scoped to the same models.

## Compatibility / rollout

- Additive config fields: `subscription_broker_enabled` (default true),
  `subscription_broker_bind` (default auto-discover Docker bridge gateway).
- Additive `RuntimeIdentity` fields default to disabled/empty for old manifests.
- No changed REST response shapes, events, or persisted LLM profile shapes.

## Trust boundary and container env contract

- The broker token is a conversation-scoped capability, not an OAuth credential.
  It is injected as `OH_SUBSCRIPTION_BROKER_TOKEN` alongside the broker URL and
  therefore appears in the container's environment and in Docker container
  metadata (`docker inspect`) while the container exists (`--rm` removes it on
  stop). It is stripped from agent terminal-command subprocess environments by
  `sanitized_env`.
- Host principals with Docker daemon/socket access or root access already sit
  outside the sandbox trust boundary; the broker does not defend against a
  compromised Docker host. The capability limits a sandbox to the broker proxy
  for its own conversation path and launched subscription model set, and it is
  revoked when the container stops or fails to start. It does not expose host
  OAuth tokens, refresh tokens, or the host credential file.
- The broker listener is never bound to a wildcard address. Runtime builds that
  need subscription access require a live broker listener and a freshly issued
  grant; a dead listener invalidates grants and is restarted before a new build.
- All OAuth credential mutations (login save, logout, refresh rotation, and
  revocation cleanup) share the same per-credential-directory thread + file lock;
  revocation cleanup only deletes the exact credential snapshot that failed.