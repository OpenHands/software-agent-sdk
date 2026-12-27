# Authentication and workspace sessions

How a consumer proves who it is. A server configured with session API keys
(in plaintext, or only as their SHA-256 hashes so it never holds the keys)
accepts the `X-Session-API-Key` header on its `/api/*` routes and answers
401 to everything else; a server configured with public keys also accepts a
short-lived JWT signed by the matching private key as
`Authorization: Bearer` there, on the `/v1` gateway and the workspace file
routes (and, with the `init` scope, on `POST /api/init`). Its
WebSockets authenticate with a first frame `{"type": "auth",
"session_api_key": ...}` or `{"type": "auth", "token": <JWT>}` (the query
parameter and header forms are deprecated but still work). Several keys can be valid at once, so keys can be rotated
without downtime, and a server with no keys is open. Browsers cannot attach a
header to `<iframe src>` or `<img src>`, so `POST /api/auth/workspace-session`
exchanges the header (or an `api`-scope bearer JWT) for an HttpOnly cookie
holding a random session token (no expiry for a session key, the JWT's expiry for a JWT), which only the workspace file routes
honor, and `DELETE` clears it. CORS decides which browser origins may
call the API with credentials.

Two roles, and no owners. A token with the `api:read` scope is a reader (a
read member's token, which a trusted issuer key may sign unless it lists its
scopes without `api:read`): it reaches every endpoint marked `@reads` and gets
403 on everything else. Session keys, the internal credential and `api` tokens
write. Once issuer keys are trusted, each write that passes is appended to
`auth_log.jsonl` in the state folder, with the token's subject and `name`.

Source: `openhands-agent-server/openhands/agent_server/auth_router.py`, `openhands-agent-server/openhands/agent_server/dependencies.py`, `openhands-agent-server/openhands/agent_server/middleware.py`, `openhands-agent-server/openhands/agent_server/sockets.py`, `openhands-agent-server/openhands/agent_server/config.py`, `openhands-agent-server/openhands/agent_server/env_parser.py`, `openhands-agent-server/openhands/agent_server/__main__.py`, `openhands-sdk/openhands/sdk/utils/command.py`, `openhands-agent-server/openhands/agent_server/auth.py`, `openhands-agent-server/openhands/agent_server/jwt_auth.py`, `openhands-sdk/openhands/sdk/utils/internal_credential.py`, `openhands-agent-server/openhands/agent_server/session_key_hash.py`, `openhands-agent-server/openhands/agent_server/access.py`

Routes: `POST /api/auth/workspace-session`, `DELETE /api/auth/workspace-session`

## Sub-features

- `F02.http-key-required`: with keys configured, `/api/*` routes answer 401 `{"detail": "Unauthorized"}` to a missing or wrong `X-Session-API-Key` and serve requests that carry the run's key.
- `F02.http-header-only`: regular `/api/*` routes accept the key only in the header: the workspace cookie, the `session_api_key` query parameter and the key as `Authorization: Bearer` all get 401.
- `F02.ws-first-frame`: a first frame `{"type": "auth", "session_api_key": K}` authenticates `/sockets/events/{id}`, `/sockets/session/{id}` and `/sockets/bash-events`.
- `F02.ws-first-frame-reject`: a wrong key, a wrong `type`, a missing key or a non-object first frame closes the socket with 4001 `Authentication failed`, before the conversation is looked up.
- `F02.ws-auth-timeout`: a socket that sends no first frame is closed with 4001 after about 10 seconds.
- `F02.ws-legacy-key`: the deprecated `session_api_key` query parameter and `X-Session-API-Key` header still open a socket, and a redundant auth frame (session key or `token`) sent after them is ignored.
- `F02.ws-legacy-reject`: a wrong legacy key rejects the handshake itself (HTTP 403, no close frame), even when a correct first frame would follow.
- `F02.workspace-session-mint`: `POST /api/auth/workspace-session` answers 204 with an HttpOnly `oh_workspace_session_key` cookie on `Path=/api/conversations`, `SameSite=none; Secure; Partitioned` on a loopback host, and 401 with no cookie without a valid header (the cookie itself cannot mint another).
- `F02.workspace-session-plain-http`: over plain HTTP to a non-loopback host (no `X-Forwarded-Proto: https`) the workspace cookie is minted `SameSite=lax` without `Secure` or `Partitioned`, so browsers store it; the same host over HTTPS gets `SameSite=none; Secure; Partitioned`.
- `F02.workspace-cookie-access`: the minted cookie alone (a cookie jar, no header) loads workspace files until the server restarts, after which it is 401 until a new one is minted; a bogus cookie or no credential gets 401. A cookie holding the session key itself (as older servers minted it) also still loads them.
- `F02.workspace-session-delete`: `DELETE /api/auth/workspace-session` answers 204 with a `Max-Age=0` cookie on the same path, which drops the cookie from the jar so workspace files are 401 again; 401 without a header.
- `F02.multiple-keys`: every configured key (`OH_SESSION_API_KEYS_0`, `_1`, ...) authenticates HTTP and WebSocket clients; an unlisted key does not.
- `F02.rotate-key`: after a restart with a rotated key, the old key gets 401 on HTTP and 4001 on WebSockets and its workspace cookie stops working, while the new key works and conversations persist.
- `F02.keys-hidden-from-commands`: commands the server runs do not see `OH_SESSION_API_KEYS_*`, `SESSION_API_KEY` or `OH_SECRET_KEY` in their environment.
- `F02.cors-default-origins`: CORS preflights from `localhost` and `127.0.0.1` origins (any port) are allowed with credentials; other origins and `Origin: null` get 400 `Disallowed CORS origin`, and simple responses carry no `Access-Control-Allow-Origin` for them.
- `F02.cors-configured-origins`: `OH_ALLOW_CORS_ORIGINS_*`, `OH_ALLOW_CORS_ORIGIN_REGEX` and `DOCKER_HOST_ADDR` extend the allowed origins after a restart.
- `F02.cors-workspace-routes`: the workspace-session and workspace file routes allow any http(s) origin with credentials but refuse `Origin: null`, and that wildcard does not reach other routes.
- `F02.no-auth-mode`: a server with no keys serves `/api/*` without a header (ignoring any header), accepts sockets without an auth frame, and mints an empty workspace cookie.
- `F02.legacy-env-key`: the legacy `SESSION_API_KEY` variable alone turns authentication on with that key.
- `F02.default-bind`: a server started without `--host` listens on `127.0.0.1` when no session key is configured and on `0.0.0.0` when one is; `--host 0.0.0.0` without a key refuses to start unless `OH_AUTH_DISABLED=true`, which binds and logs a warning.
- `F02.workspace-cookie-root-path`: behind a path prefix (`OH_WEB_URL` with a path), a cookie minted through the prefixed URL is sent back by the browser to the prefixed workspace file URLs.
- `F02.workspace-session-ipv6-loopback`: a mint reached through the IPv6 loopback (`Host: [::1]:PORT`) gets `Secure; Partitioned`, like `localhost` and `127.0.0.1`.
- `F02.jwt-bearer`: with public keys configured (`OH_AUTH_PUBLIC_KEYS_N_KID`, `_PUBLIC_KEY`, `_ISSUER`, `_AUDIENCE`), `/api/*` routes accept `Authorization: Bearer <JWT>` signed by one of them (ES384 with a P-384 PEM key, EdDSA with an Ed25519 JWK) with matching `iss`/`aud`, `exp`/`nbf` and `scope: api`, alongside the session key; a server with only public keys requires a credential.
- `F02.jwt-reject`: an expired or not-yet-valid token, a wrong `iss` or `aud`, an unknown `kid`, a signature from another key, `alg: none`, HS256 forged with the public key, a missing `exp` or `scope`, a scope the route or key does not allow, and a lifetime over `auth_token_max_lifetime_seconds` all get 401.
- `F02.jwt-http-only`: retired by #7414. It asserted that a JWT opened only the header-authenticated `/api/*` routes; the WebSockets, the workspace routes and the `/v1` gateway now accept it, see `F02.jwt-websockets`, `F02.jwt-workspace-session` and `F02.jwt-v1-gateway`.
- `F02.jwt-websockets`: an `api`-scope JWT opens the events, session and bash-events sockets as a first frame `{"type": "auth", "token": <JWT>}` or as `Authorization: Bearer` on the upgrade; an expired or `init`-scope token in the first frame closes with 4001, a JWT sent as `session_api_key` (first frame or query parameter) is not read as a JWT, and a bad bearer header fails the handshake (HTTP 403).
- `F02.jwt-workspace-session`: an `api`-scope JWT reads workspace files as `Authorization: Bearer` and mints a workspace cookie whose `Max-Age` is the token's remaining lifetime; the cookie alone then loads workspace files (and nothing else under `/api`), while an expired token mints nothing (401, no `Set-Cookie`).
- `F02.jwt-v1-gateway`: the OpenAI-compatible `/v1` gateway accepts an `api`-scope JWT as its Bearer value, beside the session key; an expired or `init`-scope token is 401.
- `F02.jwt-init-scope`: on a dormant `--deferred-init` server whose key allows `init`, `POST /api/init` accepts a JWT with `scope: init` and initializes the server; an `api`-scoped token gets 401.
- `F02.hashed-keys`: a server configured only with `OH_SESSION_API_KEY_HASHES_0=sha256:<hex>` accepts the key whose SHA-256 matches on `/api/*` (`X-Session-API-Key`), as a WebSocket first frame, to mint a workspace cookie and as the `/v1` gateway's Bearer value, and rejects no key, a wrong key and the hash string itself; a plaintext key added beside it works too.
- `F02.role-read-routes`: an `api:read` token reads every endpoint marked `@reads` (most `GET`s): listings, secret names (`GET /api/settings/secrets`), a `POST` that only queries (`POST .../events/batch`), workspace files with the bearer, a workspace cookie it mints (the cookie keeps the reader's role), and Git data (`git/changes`, `diff`, `commits`, `commits/{sha}/changes`) and folder listings (`file/search_subdirs`) for paths inside the server's `workspace_root`; outside the root, or under the server's protected state, those are 403 `This file is outside the workspace folder, so it can't be read here` (or the private-path detail) for a reader but not for a writer. Listing agent profiles as a reader changes nothing: no `default` profile is seeded and the active pointer is returned as stored. A reader never gets an LLM's `extra_headers` (they can carry account ids such as `chatgpt-account-id`): `GET /api/settings` and `GET /api/profiles/{name}` leave them out, a conversation's `GET`, search and batch return every LLM with `extra_headers: null`, and state updates (event reads, `/sockets/events/{id}`, `/sockets/session/{id}`) have none; a writer gets them.
- `F02.role-write-refused`: an `api:read` token gets 403 `{"detail": "This needs write access"}` on every write, before the handler runs, including the `GET`s that return a secret value, a whole file or host folder names (`file/download`, `file/archive`, `file/home`) or act with a stored token, and any request with `X-Expose-Secrets`; the `/v1/*` gateway does not take read tokens at all (401). The role comes from the endpoint FastAPI serves, not from its path: an unmarked endpoint writes, whatever its method.
- `F02.role-sockets`: an `api:read` token opens `/sockets/events/{id}`, `/sockets/session/{id}` and `/sockets/bash-events` and receives, but each frame it sends is answered with an error frame (`ServerErrorEvent`, `error`, `BashError`) with code `Forbidden`, the socket stays open, and no message is sent and no command runs. A token's socket is closed with 4001 `Token expired` when the token lapses, idle or not, so a removed or demoted member must reconnect with a fresh token.
- `F02.role-idle`: a reader never wakes a conversation that is not running. Its event reads come from the saved history, and workspace pages (`/api/conversations/{id}/workspace/...`) are served from the saved record; `agent_final_response`, `model_router`, the runtime routes and a project transcript get 409 `This conversation is not running. Its history can still be read.`, and `/sockets/events/{id}` and `/sockets/session/{id}` close with 1013 `conversation_not_running`. Once a writer wakes the conversation, the reader's next socket attaches.
- `F02.write-log`: once issuer keys are trusted (`OH_AUTH_PUBLIC_KEYS_*`), each write that passes the role check (HTTP, including `/v1/chat/completions` and `/v1/responses`, or a socket frame as method `WS`) appends one line to `auth_log.jsonl` in the state folder (`OH_PERSISTENCE_DIR`): time, credential kind, token subject, the token's `name` claim (`null` without one), method, route template and path parameters, never bodies, queries or secret values; reads add nothing. When the line cannot be saved the write is refused with 503. There is no setting for its location, and a server without issuer keys keeps no such log.
- `F02.hashed-keys-config`: a hash-only server counts as authenticated (without `--host` it binds `0.0.0.0`, and `--host 0.0.0.0` starts without `OH_AUTH_DISABLED`), while a malformed `OH_SESSION_API_KEY_HASHES_N` entry is a configuration error that stops startup.

## How to get to it (agent POV)

- REST: every `/api/*` route takes `X-Session-API-Key` when keys are
  configured, and `Authorization: Bearer <JWT>` when public keys are. The probes and `/server_info` (F01) and `GET /api/init` need no
  key; the OpenAI-compatible `/v1/*` gateway takes either credential as
  `Authorization: Bearer` (its own family). An unknown `/api` path is 404 even
  without a key.
- REST: `POST /api/auth/workspace-session` and
  `DELETE /api/auth/workspace-session` (both need the header, no body, 204).
  The cookie is honored only by `GET /api/conversations/{conversation_id}/workspace`
  and `GET /api/conversations/{conversation_id}/workspace/{file_path:path}`
  (the workspace file routes, owned by another family; used here as the
  second view).
- WebSocket: `/sockets/events/{conversation_id}`,
  `/sockets/session/{conversation_id}` and `/sockets/bash-events` share one
  auth helper (`_accept_authenticated_websocket` in `sockets.py`): first frame
  (`session_api_key` or a JWT `token`), or the deprecated
  `?session_api_key=` / `X-Session-API-Key` / `Authorization: Bearer <JWT>`
  upgrade headers.
- SDK: `RemoteWorkspace(host=..., api_key=...)` sends the header on every
  request (`openhands-sdk/openhands/sdk/workspace/remote/remote_workspace_mixin.py`);
  `RemoteConversation`'s event socket sends the first auth frame
  (`remote_conversation.py`, `_client_loop`).
- TypeScript client: `HttpClient` sends `X-Session-API-Key` from `apiKey`;
  `RemoteWorkspace.startWorkspaceSession(conversationId)` and
  `deleteWorkspaceSession()` call the two routes with
  `credentials: 'include'` and return the workspace base URL;
  `ConversationEventStream` authenticates with the first frame, while
  `BashWebSocketClient` still uses the deprecated query parameter.
- Configuration: `OH_SESSION_API_KEYS_0..N` (or `session_api_keys` in the
  config file), legacy `SESSION_API_KEY`; `OH_SESSION_API_KEY_HASHES_0..N`
  (`session_api_key_hashes`, each `sha256:<64 hex>`, upper-case hex accepted
  and lower-cased) for keys the server verifies without holding; JWT public keys:
  `OH_AUTH_PUBLIC_KEYS_N_KID`, `_PUBLIC_KEY` (PEM or one JWK as JSON; EC
  P-384 or Ed25519/Ed448, private keys refused), `_ISSUER`, `_AUDIENCE`,
  `_SCOPES_M` (default `api`; `init` for `POST /api/init`), plus
  `OH_AUTH_TOKEN_MAX_LIFETIME_SECONDS` (3600) and
  `OH_AUTH_TOKEN_LEEWAY_SECONDS` (30) (`auth_public_keys` and friends in
  the config file); CORS: `OH_ALLOW_CORS_ORIGINS_0..N`,
  `OH_ALLOW_CORS_ORIGIN_REGEX`, `DOCKER_HOST_ADDR`; `OH_WEB_URL` with a path
  sets the app's root path.
- Command line: `python -m openhands.agent_server [--host H] [--port 8000]`
  (`__main__.py`). Without `--host` the bind address follows the auth
  posture: loopback without keys, all interfaces with keys.
- Agent Canvas mints the cookie before embedding workspace HTML, images and
  PDFs in iframes from another origin (context only).
- Recipes: `api --auth none|bad|previous` and `--header` drive the HTTP
  cases; `ws listen --auth first-frame|query|header|none|bad` the socket
  cases; a small cookie-jar helper (`curl` through `control-agent-server exec`,
  written in `Preconditions:`) plays the browser for cookies and CORS
  preflights; `restart --env`, `restart --rotate-key` and second servers
  (`launch --new --no-auth`) reach the other modes; `bind.sh` (also in
  `Preconditions:`) starts the server without the launcher to see its default
  bind address.

## Driving it with control-agent-server

Preconditions:

- A baseline run is live and exported (`launch --new`), `doctor` is ok. No
  LLM profile is needed. `curl` and `jq` are on `PATH`. `tmux` is needed only
  by the recipes that run a command (bash-events frames, `execute_bash_command`);
  each declares `Needs: tmux`, so a machine without it still drives the HTTP,
  cookie and CORS recipes.
- The block below creates a workspace with one HTML file, a conversation on
  it that never runs (`CID`), and `jar.sh`: one browser-like `curl` request
  that keeps cookies in `<run>/fixtures/qa-f02-cookies.txt`, sends the run's
  key only when told `key`, prints headers, body and status, and fails unless
  the status matches and every `has:TEXT` / `lacks:TEXT` (case-insensitive)
  holds. Run it through `control-agent-server exec`, which injects
  `AGENT_SERVER_URL` and `SESSION_API_KEY` for the chosen run.
- It also writes `bind.sh` for `F02.default-bind`: started inside a private
  network namespace (`unshare -rn`, so nothing outside it can connect, and
  port 8000 is free in every replay), it runs this checkout's server the way
  an operator would (`python -m openhands.agent_server`, no `--host` unless
  given, default port 8000) with its own `HOME` and config and
  `LITELLM_LOCAL_MODEL_COST_MAP=True` (the namespace has no network, and a
  failed cost-map fetch at `import litellm` can crash startup, #6749), waits until
  `/proc/net/tcp` shows the listening socket, stops the server, prints its
  log and `listening on ADDRESS:8000`, and fails if nothing listened.
  Needs `unshare` (util-linux) with unprivileged user namespaces, or root.
- Several bullets restart this run (`restart --env`, `--rotate-key`); the
  environment they add stays for later bullets. Bullets that need another
  server mode launch a second run and stop it when the bullet ends.

  ```sh
  F02="$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f02"
  mkdir -p "$F02/workspace"
  printf '<p>qa-f02-workspace-file</p>\n' > "$F02/workspace/qa-f02.html"
  cat > "$F02/jar.sh" <<'EOF'
  # jar.sh METHOD PATH key|nokey STATUS [has:TEXT|lacks:TEXT]... [-- CURL_ARGS...]
  method=$1 path=$2 auth=$3 want=$4
  shift 4
  checks=()
  while [ $# -gt 0 ] && [ "$1" != "--" ]; do checks+=("$1"); shift; done
  [ "${1:-}" = "--" ] && shift
  if [ "$auth" = key ]; then set -- "$@" -H "X-Session-API-Key: $SESSION_API_KEY"; fi
  jar="$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f02-cookies.txt"
  out=$(curl -sS --noproxy '*' -D - -b "$jar" -c "$jar" -X "$method" -w '\nstatus=%{http_code}\n' "$@" "$AGENT_SERVER_URL$path")
  printf '%s\n' "$out"
  printf '%s\n' "$out" | grep -qx "status=$want" || { echo "FAIL: status is not $want" >&2; exit 1; }
  for c in "${checks[@]}"; do
    case $c in
      has:*) printf '%s\n' "$out" | grep -qiF -- "${c#has:}" || { echo "FAIL: missing ${c#has:}" >&2; exit 1; } ;;
      lacks:*) if printf '%s\n' "$out" | grep -qiF -- "${c#lacks:}"; then echo "FAIL: unexpected ${c#lacks:}" >&2; exit 1; fi ;;
    esac
  done
  EOF
  cat > "$F02/bind.sh" <<'EOF'
  # bind.sh DIR [SERVER_ARGS...], inside `unshare -rn env -i PATH=... QA_F02_PYTHON=...`
  dir=$1; shift
  mkdir -p "$dir/home"
  cd "$dir" || exit 1
  printf '{"preload_tools": false, "enable_vscode": false}\n' > config.json
  HOME="$dir/home" OH_PERSISTENCE_DIR="$dir/home/.openhands" OPENHANDS_AGENT_SERVER_CONFIG_PATH="$dir/config.json" \
    LITELLM_LOCAL_MODEL_COST_MAP=True COLUMNS=400 PYTHONUNBUFFERED=1 "$QA_F02_PYTHON" -m openhands.agent_server "$@" > server.log 2>&1 &
  pid=$!
  addr=
  for _ in $(seq 240); do
    addr=$(awk '$4 == "0A" && $2 ~ /:1F40$/ {print $2}' /proc/net/tcp)
    [ -n "$addr" ] && break
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.5
  done
  kill "$pid" 2>/dev/null
  wait "$pid"
  cat server.log
  case $addr in
    00000000:1F40) echo 'listening on 0.0.0.0:8000' ;;
    0100007F:1F40) echo 'listening on 127.0.0.1:8000' ;;
    *) echo "FAIL: no listening socket on port 8000 (${addr:-none})" >&2; exit 1 ;;
  esac
  EOF
  CID=$(control-agent-server conversation start --no-run --tools none --no-autotitle --workspace "$F02/workspace" --print-id)
  control-agent-server api GET "/api/conversations/$CID/workspace/qa-f02.html" --expect 200
  ```

- **Key required on HTTP (`F02.http-key-required`).** Call a route without a
  key, with a wrong key, and with the run's key.
  ```sh
  control-agent-server api GET /api/conversations/count --auth none --expect 401 --check detail eq Unauthorized --save F02.http-key-required/no-key
  control-agent-server api GET /api/conversations/count --auth bad --expect 401 --check detail eq Unauthorized --save F02.http-key-required/wrong-key
  control-agent-server api GET "/api/conversations/$CID" --auth none --expect 401
  control-agent-server api GET /api/conversations/count --expect 200 --check . ge 1 --save F02.http-key-required/run-key
  ```
  Both bad calls are 401 `{"detail": "Unauthorized"}`; with the key the count
  is at least 1 (the conversation from `Preconditions:`).
- **Header only (`F02.http-header-only`).** Offer the right key everywhere
  except the header.
  ```sh
  KEY=$(cat "$AGENT_SERVER_VERIFY_RUN/private/session_api_key")
  control-agent-server api GET "/api/conversations/$CID" --auth none --cookie "oh_workspace_session_key=$KEY" --expect 401 --save F02.http-header-only/cookie
  control-agent-server api GET /api/conversations/count --auth none --query "session_api_key=$KEY" --expect 401 --save F02.http-header-only/query
  control-agent-server api GET /api/conversations/count --jwt "$KEY" --expect 401 --save F02.http-header-only/bearer
  control-agent-server api GET "/api/conversations/$CID" --expect 200 --check id eq "$CID"
  unset KEY
  ```
  All three are 401. The cookie case matters because the browser sends the
  cookie to every path under `/api/conversations`, including this one.
- **First-frame auth on every socket (`F02.ws-first-frame`).** The CLI's
  default `--auth first-frame` sends `{"type": "auth", "session_api_key": K}`
  first; there is no acknowledgement, so each socket proves it by what it
  sends next.

  Needs: `tmux`
  ```sh
  control-agent-server ws listen "/sockets/events/$CID" --until-kind ConversationStateUpdateEvent --duration 15 --save F02.ws-first-frame/events
  control-agent-server ws listen "/sockets/session/$CID" --query after_seq=-1 --until-kind sync --duration 15 --save F02.ws-first-frame/session
  control-agent-server ws listen /sockets/bash-events --send '{"command":"echo qa-f02-first-frame"}' --until-kind BashOutput --duration 20 --save F02.ws-first-frame/bash
  ```
  The events socket sends a full-state `ConversationStateUpdateEvent`, the
  session socket a `sync` frame, and the bash socket runs the command
  (`BashCommand`, then `BashOutput`).
- **Rejected first frames (`F02.ws-first-frame-reject`).** Wrong key, wrong
  type, missing key, not an object, and a wrong key for a conversation that
  does not exist.
  ```sh
  control-agent-server ws listen "/sockets/events/$CID" --auth bad --expect-close 4001 --duration 10 --save F02.ws-first-frame-reject/events-wrong-key \
    | jq -e '.close.reason == "Authentication failed"'
  control-agent-server ws listen "/sockets/session/$CID" --auth bad --expect-close 4001 --duration 10
  control-agent-server ws listen /sockets/bash-events --auth bad --send '{"command":"echo qa-f02-refused"}' --expect-close 4001 --expect-no-kind BashOutput --duration 10 --save F02.ws-first-frame-reject/bash-wrong-key
  control-agent-server ws listen /sockets/bash-events --auth none --send '{"type":"hello","session_api_key":"x"}' --expect-close 4001 --duration 10 --save F02.ws-first-frame-reject/wrong-type
  control-agent-server ws listen /sockets/bash-events --auth none --send '{"type":"auth"}' --expect-close 4001 --duration 10
  control-agent-server ws listen /sockets/bash-events --auth none --send '[1]' --expect-close 4001 --duration 10
  control-agent-server ws listen /sockets/events/00000000-0000-4000-8000-000000000000 --auth bad --expect-close 4001 --duration 10 --save F02.ws-first-frame-reject/unknown-unauthenticated
  control-agent-server ws listen /sockets/events/00000000-0000-4000-8000-000000000000 --expect-close 4004 --duration 10
  ```
  Every rejection is a close frame with code 4001 and reason
  `Authentication failed`, and a command sent right after a wrong key never
  runs (no `BashOutput`). An unauthenticated socket to an unknown
  conversation also gets 4001; only an authenticated one learns 4004
  `Conversation not found`.
- **Auth timeout (`F02.ws-auth-timeout`).** Connect and say nothing. The
  server's own 10-second timer is under test, so the bullet measures it.
  ```sh
  T0=$SECONDS
  control-agent-server ws listen /sockets/bash-events --auth none --expect-close 4001 --duration 25 --save F02.ws-auth-timeout/silent
  test $((SECONDS - T0)) -ge 9
  test $((SECONDS - T0)) -le 16
  ```
  The close arrives with 4001 after about 10 seconds, not at once and not
  at the end of the 25-second capture.
- **Deprecated query and header keys (`F02.ws-legacy-key`).** Authenticate
  with `?session_api_key=` or the header and send a command as the very
  first frame, then send a redundant auth frame with a wrong key before a
  command.

  Needs: `tmux`
  ```sh
  control-agent-server ws listen /sockets/bash-events --auth query --send '{"command":"echo qa-f02-query"}' --until-kind BashOutput --duration 20 --save F02.ws-legacy-key/query
  control-agent-server ws listen /sockets/bash-events --auth header --send '{"command":"echo qa-f02-header"}' --until-kind BashOutput --duration 20 --save F02.ws-legacy-key/header
  control-agent-server ws listen /sockets/bash-events --auth query --send '{"type":"auth","session_api_key":"qa-f02-ignored"}' --send '{"command":"echo qa-f02-legacy"}' --until-kind BashOutput --duration 20 --save F02.ws-legacy-key/redundant-frame
  control-agent-server ws listen "/sockets/events/$CID" --auth header --until-kind ConversationStateUpdateEvent --duration 15
  ```
  Both legacy forms authenticate at the handshake: a command sent as the
  first frame runs (were the legacy key ignored, that frame would be read as
  a failed auth frame and closed with 4001). The redundant auth frame is
  skipped (its key is never checked) and the command still runs. The server
  logs `Credentials passed on the WebSocket upgrade request (query param or
  headers) are deprecated` (wrapped over several log lines). A socket that merely stays open for a
  few seconds proves nothing: an unauthenticated one waits up to 10 seconds
  for its auth frame.
- **Wrong legacy key fails the handshake (`F02.ws-legacy-reject`).** A wrong
  query key, and a wrong query key followed by a correct first frame.
  ```sh
  control-agent-server ws listen /sockets/bash-events --auth none --query session_api_key=qa-f02-wrong --expect-reject 403 --duration 5 --save F02.ws-legacy-reject/wrong-query
  control-agent-server ws listen /sockets/bash-events --auth bad-header --expect-reject 403 --duration 5 --save F02.ws-legacy-reject/wrong-header
  control-agent-server ws listen /sockets/bash-events --query session_api_key=qa-f02-stale --send '{"command":"echo qa-f02-stale"}' \
    --expect-reject 403 --expect-frames 0 --duration 5 --save F02.ws-legacy-reject/stale-query-good-frame
  ```
  The handshake is refused with HTTP 403 (the server closes with 4001 before
  accepting, which the client sees as a rejected upgrade), so there is no
  4001 close frame, and a present legacy key is never overridden by a
  correct first frame.
- **Mint the workspace cookie (`F02.workspace-session-mint`).** Mint with
  the key, without it, with a wrong one, with only the cookie, and with an
  ignored body.
  ```sh
  control-agent-server api POST /api/auth/workspace-session --expect 204 --save F02.workspace-session-mint/loopback \
    | jq -e '.response.headers["set-cookie"] | startswith("oh_workspace_session_key=") and contains("HttpOnly") and contains("Max-Age=315360000") and contains("Path=/api/conversations") and contains("SameSite=none") and contains("Secure") and contains("Partitioned")'
  control-agent-server api POST /api/auth/workspace-session --auth none --expect 401 --check detail eq Unauthorized --save F02.workspace-session-mint/no-key \
    | jq -e '.response.headers["set-cookie"] == null'
  control-agent-server api POST /api/auth/workspace-session --auth bad --expect 401 --check detail eq Unauthorized | jq -e '.response.headers["set-cookie"] == null'
  KEY=$(cat "$AGENT_SERVER_VERIFY_RUN/private/session_api_key")
  control-agent-server api POST /api/auth/workspace-session --auth none --cookie "oh_workspace_session_key=$KEY" --expect 401 --save F02.workspace-session-mint/cookie-only
  unset KEY
  control-agent-server api POST /api/auth/workspace-session --json '{"ignored": true}' --expect 204
  ```
  The cookie value is a random session token, not the session key (the CLI
  prints it redacted); the 401 responses set no cookie. The route sits in the header-only group,
  so a cross-site request that carries only the cookie cannot mint or renew
  it.
- **The cookie alone opens workspace files (`F02.workspace-cookie-access`).**
  The browser flow: mint into the jar, then load the file with no header.
  A restart drops the in-memory sessions, so the old cookie is 401 until the
  client mints again.
  ```sh
  control-agent-server exec --save F02.workspace-cookie-access/mint -- bash "$F02/jar.sh" POST /api/auth/workspace-session key 204 'has:set-cookie: oh_workspace_session_key='
  grep -q oh_workspace_session_key "$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f02-cookies.txt"
  control-agent-server exec --save F02.workspace-cookie-access/file-with-cookie -- bash "$F02/jar.sh" GET "/api/conversations/$CID/workspace/qa-f02.html" nokey 200 'has:qa-f02-workspace-file'
  control-agent-server restart
  control-agent-server exec --save F02.workspace-cookie-access/after-restart -- bash "$F02/jar.sh" GET "/api/conversations/$CID/workspace/qa-f02.html" nokey 401
  control-agent-server exec --save F02.workspace-cookie-access/remint -- bash "$F02/jar.sh" POST /api/auth/workspace-session key 204 'has:set-cookie: oh_workspace_session_key='
  control-agent-server exec --save F02.workspace-cookie-access/after-remint -- bash "$F02/jar.sh" GET "/api/conversations/$CID/workspace/qa-f02.html" nokey 200 'has:qa-f02-workspace-file'
  control-agent-server api GET "/api/conversations/$CID/workspace/qa-f02.html" --auth none --cookie oh_workspace_session_key=qa-f02-bogus --expect 401 --save F02.workspace-cookie-access/bogus-cookie
  KEY=$(cat "$AGENT_SERVER_VERIFY_RUN/private/session_api_key")
  control-agent-server api GET "/api/conversations/$CID/workspace/qa-f02.html" --auth none --cookie "oh_workspace_session_key=$KEY" --expect 200 --save F02.workspace-cookie-access/legacy-key-cookie
  unset KEY
  control-agent-server api GET "/api/conversations/$CID/workspace/qa-f02.html" --auth none --expect 401
  control-agent-server api GET "/api/conversations/$CID/workspace/qa-f02.html" --expect 200
  ```
  The file loads with only the cookie; after the restart the old cookie is 401
  (sessions are in memory) and a re-minted one works. A bogus cookie or none
  is 401; the header alone also works, and so does a cookie holding the
  session key itself (what older servers minted).
- **Delete the workspace cookie (`F02.workspace-session-delete`).** Clear it
  through the API, then through the jar.
  ```sh
  control-agent-server api DELETE /api/auth/workspace-session --expect 204 --save F02.workspace-session-delete/delete \
    | jq -e '.response.headers["set-cookie"] | startswith("oh_workspace_session_key=\"\"") and contains("Max-Age=0") and contains("Path=/api/conversations") and contains("HttpOnly")'
  control-agent-server api DELETE /api/auth/workspace-session --auth none --expect 401 --check detail eq Unauthorized
  control-agent-server exec --save F02.workspace-session-delete/jar-delete -- bash "$F02/jar.sh" DELETE /api/auth/workspace-session key 204 'has:max-age=0'
  if grep oh_workspace_session_key "$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f02-cookies.txt"; then false; fi
  control-agent-server exec --save F02.workspace-session-delete/file-after-delete -- bash "$F02/jar.sh" GET "/api/conversations/$CID/workspace/qa-f02.html" nokey 401
  ```
  The clearing cookie has an empty value, `Max-Age=0` and the same path, so
  the jar drops it and the next file request is 401. Deleting still needs
  the header.
- **A second key (`F02.multiple-keys`).** Add `OH_SESSION_API_KEYS_1` and an
  empty third entry with a restart. Both real keys work; the empty entry
  cannot authenticate.

  Needs: `tmux`
  ```sh
  control-agent-server restart --env OH_SESSION_API_KEYS_1=qa-f02-second-key --env OH_SESSION_API_KEYS_2=
  control-agent-server api GET /api/conversations/count --auth none --header 'X-Session-API-Key: qa-f02-second-key' --expect 200 --save F02.multiple-keys/second-key
  control-agent-server api GET /api/conversations/count --expect 200
  control-agent-server api GET /api/conversations/count --auth none --header 'X-Session-API-Key: qa-f02-third-key' --expect 401
  control-agent-server api GET /api/conversations/count --auth none --header 'X-Session-API-Key:' --expect 401 --save F02.multiple-keys/empty-key
  control-agent-server ws listen /sockets/bash-events --auth none --send '{"type":"auth","session_api_key":""}' --expect-close 4001 --duration 10 --save F02.multiple-keys/ws-empty-key
  control-agent-server ws listen /sockets/bash-events --auth none --send '{"type":"auth","session_api_key":"qa-f02-second-key"}' --send '{"command":"echo qa-f02-second"}' --until-kind BashOutput --duration 20 --save F02.multiple-keys/ws-second-key
  control-agent-server doctor
  ```
  Both keys work on HTTP and on the socket; an unlisted or empty key is
  rejected. Empty configured entries are dropped, as fixed in PR #5659.
- **Rotate the key (`F02.rotate-key`).** Mint a cookie with the current key,
  restart with a new one, and try the old key everywhere.

  Needs: `tmux`
  ```sh
  control-agent-server exec -- bash "$F02/jar.sh" POST /api/auth/workspace-session key 204
  control-agent-server exec -- bash "$F02/jar.sh" GET "/api/conversations/$CID/workspace/qa-f02.html" nokey 200 'has:qa-f02-workspace-file'
  control-agent-server restart --rotate-key
  OLD_KEY=$(cat "$AGENT_SERVER_VERIFY_RUN/private/previous_session_api_key")
  control-agent-server api GET /api/conversations/count --auth previous --expect 401 --save F02.rotate-key/old-key
  control-agent-server ws listen /sockets/bash-events --auth none --send '{"type":"auth","session_api_key":"'"$OLD_KEY"'"}' --expect-close 4001 --duration 10 --save F02.rotate-key/ws-old-key
  unset OLD_KEY
  control-agent-server exec --save F02.rotate-key/old-cookie -- bash "$F02/jar.sh" GET "/api/conversations/$CID/workspace/qa-f02.html" nokey 401
  control-agent-server api GET "/api/conversations/$CID" --expect 200 --check id eq "$CID" --save F02.rotate-key/new-key
  control-agent-server ws listen /sockets/bash-events --send '{"command":"echo qa-f02-rotated"}' --until-kind BashOutput --duration 20
  control-agent-server doctor
  ```
  The old key is 401 on HTTP and 4001 on the socket, the cookie minted with
  it (which opened the file just before the restart) no longer opens files,
  and the new key reads the same conversation.
  `doctor` confirms the rotated-out key is rejected.
- **Keys stay out of commands (`F02.keys-hidden-from-commands`).** Run `env`
  through the server (the global bash route) with two indexed keys and a
  secret key configured.

  Needs: `tmux`
  ```sh
  # Leading dashes are stripped so argparse never reads a value as a flag.
  KEY_TAIL=$(sed 's/^-*//' "$AGENT_SERVER_VERIFY_RUN/private/session_api_key")
  SECRET_TAIL=$(sed 's/^-*//' "$AGENT_SERVER_VERIFY_RUN/private/secret_key")
  control-agent-server api POST /api/bash/execute_bash_command --json '{"command":"env"}' --expect 200 \
    --check exit_code eq 0 --check stdout contains PATH= \
    --check stdout not-contains OH_SESSION_API_KEYS --check stdout not-contains SESSION_API_KEY \
    --check stdout not-contains OH_SECRET_KEY --check stdout not-contains qa-f02-second-key \
    --check stdout not-contains "$KEY_TAIL" --check stdout not-contains "$SECRET_TAIL" --save F02.keys-hidden-from-commands/env
  unset KEY_TAIL SECRET_TAIL
  ```
  The command's environment has none of the key variables or values (the
  run's current key, the second key from `F02.multiple-keys` and the secret
  key are all set on the server process at this point).
- **Default CORS origins (`F02.cors-default-origins`).** Preflights from
  local origins, a foreign origin and `null`, then a simple request from the
  foreign origin.
  ```sh
  control-agent-server exec --save F02.cors-default-origins/localhost -- bash "$F02/jar.sh" OPTIONS /api/conversations/count nokey 200 \
    'has:access-control-allow-origin: http://localhost:3001' 'has:access-control-allow-credentials: true' -- \
    -H 'Origin: http://localhost:3001' -H 'Access-Control-Request-Method: GET' -H 'Access-Control-Request-Headers: x-session-api-key'
  control-agent-server exec -- bash "$F02/jar.sh" OPTIONS /api/settings nokey 200 'has:access-control-allow-origin: http://127.0.0.1:5173' -- \
    -H 'Origin: http://127.0.0.1:5173' -H 'Access-Control-Request-Method: PATCH'
  control-agent-server exec --save F02.cors-default-origins/foreign -- bash "$F02/jar.sh" OPTIONS /api/conversations/count nokey 400 \
    'has:Disallowed CORS origin' 'lacks:access-control-allow-origin' -- -H 'Origin: https://qa-evil.example' -H 'Access-Control-Request-Method: GET'
  control-agent-server exec -- bash "$F02/jar.sh" OPTIONS /api/conversations/count nokey 400 'has:Disallowed CORS origin' -- \
    -H 'Origin: null' -H 'Access-Control-Request-Method: GET'
  control-agent-server exec --save F02.cors-default-origins/simple-foreign -- bash "$F02/jar.sh" GET /api/conversations/count key 200 \
    'lacks:access-control-allow-origin' -- -H 'Origin: https://qa-evil.example'
  ```
  Local origins are echoed with `access-control-allow-credentials: true`; a
  foreign origin and `null` get 400 `Disallowed CORS origin`, and the simple
  GET from the foreign origin succeeds for a non-browser client but carries
  no `access-control-allow-origin`, so a browser would hide it.
- **Configured CORS origins (`F02.cors-configured-origins`).** Restart with
  one exact origin, one regex and a Docker host address.
  ```sh
  control-agent-server restart --env OH_ALLOW_CORS_ORIGINS_0=https://qa-canvas.example \
    --env 'OH_ALLOW_CORS_ORIGIN_REGEX=https://[a-z0-9-]+\.qa-regex\.example' --env DOCKER_HOST_ADDR=10.254.0.7
  control-agent-server exec --save F02.cors-configured-origins/exact -- bash "$F02/jar.sh" OPTIONS /api/conversations/count nokey 200 \
    'has:access-control-allow-origin: https://qa-canvas.example' -- -H 'Origin: https://qa-canvas.example' -H 'Access-Control-Request-Method: GET'
  control-agent-server exec --save F02.cors-configured-origins/regex -- bash "$F02/jar.sh" OPTIONS /api/conversations/count nokey 200 \
    'has:access-control-allow-origin: https://app-1.qa-regex.example' -- -H 'Origin: https://app-1.qa-regex.example' -H 'Access-Control-Request-Method: GET'
  control-agent-server exec --save F02.cors-configured-origins/docker-host -- bash "$F02/jar.sh" OPTIONS /api/conversations/count nokey 200 \
    'has:access-control-allow-origin: http://10.254.0.7:3000' -- -H 'Origin: http://10.254.0.7:3000' -H 'Access-Control-Request-Method: GET'
  control-agent-server exec -- bash "$F02/jar.sh" OPTIONS /api/conversations/count nokey 400 'has:Disallowed CORS origin' -- \
    -H 'Origin: https://qa-other.example' -H 'Access-Control-Request-Method: GET'
  ```
  The three configured origins are echoed; an unrelated origin is still 400.
- **Workspace routes accept any origin (`F02.cors-workspace-routes`).** The
  cookie routes echo any http(s) origin, but not `null`, and only on those
  paths.
  ```sh
  control-agent-server exec --save F02.cors-workspace-routes/session -- bash "$F02/jar.sh" OPTIONS /api/auth/workspace-session nokey 200 \
    'has:access-control-allow-origin: https://qa-anywhere.example' 'has:access-control-allow-credentials: true' -- \
    -H 'Origin: https://qa-anywhere.example' -H 'Access-Control-Request-Method: POST' -H 'Access-Control-Request-Headers: x-session-api-key'
  control-agent-server exec --save F02.cors-workspace-routes/file -- bash "$F02/jar.sh" OPTIONS "/api/conversations/$CID/workspace/qa-f02.html" nokey 200 \
    'has:access-control-allow-origin: https://qa-anywhere.example' -- -H 'Origin: https://qa-anywhere.example' -H 'Access-Control-Request-Method: GET'
  control-agent-server exec --save F02.cors-workspace-routes/null-origin -- bash "$F02/jar.sh" OPTIONS /api/auth/workspace-session nokey 400 'has:Disallowed CORS origin' -- \
    -H 'Origin: null' -H 'Access-Control-Request-Method: POST'
  control-agent-server exec --save F02.cors-workspace-routes/not-elsewhere -- bash "$F02/jar.sh" OPTIONS "/api/conversations/$CID" nokey 400 'has:Disallowed CORS origin' -- \
    -H 'Origin: https://qa-anywhere.example' -H 'Access-Control-Request-Method: GET'
  ```
  Both cookie routes echo the origin with credentials; `null` is refused,
  and the same origin is refused on the conversation itself.
- **Unauthenticated mode (`F02.no-auth-mode`).** A second server launched
  with `--no-auth`.

  Needs: `tmux`
  ```sh
  NOAUTH=$(control-agent-server launch --new --no-auth --name f02-noauth --print-run)
  trap 'control-agent-server stop --run "$NOAUTH" >/dev/null' EXIT
  control-agent-server api GET /api/conversations/count --run "$NOAUTH" --auth none --expect 200 --save F02.no-auth-mode/no-key
  control-agent-server api GET /api/conversations/count --run "$NOAUTH" --auth none --header 'X-Session-API-Key: qa-f02-anything' --expect 200
  control-agent-server ws listen /sockets/bash-events --run "$NOAUTH" --auth none --send '{"command":"echo qa-f02-open"}' --until-kind BashOutput --duration 20 --save F02.no-auth-mode/ws
  control-agent-server api POST /api/auth/workspace-session --run "$NOAUTH" --auth none --expect 204 --save F02.no-auth-mode/mint \
    | jq -e '.response.headers["set-cookie"] | startswith("oh_workspace_session_key=") and (contains("oh_workspace_session_key=\"\"") | not)'
  control-agent-server api DELETE /api/auth/workspace-session --run "$NOAUTH" --auth none --expect 204
  control-agent-server stop --run "$NOAUTH"
  ```
  Everything answers without a key, any header is ignored, the socket runs
  a command sent as its very first frame, and the minted cookie is empty.
  The second run's evidence lands under its own run directory.
- **Legacy `SESSION_API_KEY` (`F02.legacy-env-key`).** A second server whose
  only key is the legacy variable.

  Needs: `tmux`
  ```sh
  LEGACY=$(control-agent-server launch --new --no-auth --name f02-legacy --env SESSION_API_KEY=qa-f02-legacy-key --print-run)
  trap 'control-agent-server stop --run "$LEGACY" >/dev/null' EXIT
  control-agent-server api GET /api/conversations/count --run "$LEGACY" --auth none --expect 401 --save F02.legacy-env-key/no-key
  control-agent-server api GET /api/conversations/count --run "$LEGACY" --auth none --header 'X-Session-API-Key: qa-f02-legacy-key' --expect 200 --save F02.legacy-env-key/legacy-key
  control-agent-server ws listen /sockets/bash-events --run "$LEGACY" --auth none --send '{"type":"auth","session_api_key":"qa-f02-legacy-key"}' --send '{"command":"echo qa-f02-legacy-ws"}' --until-kind BashOutput --duration 20
  control-agent-server api POST /api/bash/execute_bash_command --run "$LEGACY" --auth none --header 'X-Session-API-Key: qa-f02-legacy-key' \
    --json '{"command":"env"}' --expect 200 --check exit_code eq 0 --check stdout contains PATH= \
    --check stdout not-contains qa-f02-legacy-key --check stdout not-contains SESSION_API_KEY --save F02.legacy-env-key/env
  control-agent-server stop --run "$LEGACY"
  ```
  The legacy key turns authentication on (401 without it, 200 with it, and
  the socket accepts it); `env` runs (exit 0, `PATH=` in its output) and
  shows neither the variable nor its value.
- **Default bind address (`F02.default-bind`).** Start this checkout's
  server four times without the launcher, as an operator would, each in its
  own private network namespace: no key and no `--host`, a key and no
  `--host`, no key with an explicit `--host 0.0.0.0`, and the same with
  `OH_AUTH_DISABLED=true`.
  ```sh
  QA_F02_PYTHON="$(jq -r .checkout "$AGENT_SERVER_VERIFY_RUN/run.json")/.venv/bin/python"
  control-agent-server exec --save F02.default-bind/no-key --expect-output 'Starting OpenHands Agent Server on 127.0.0.1:8000' \
    --expect-output 'listening on 127.0.0.1:8000' --reject-output 'Binding to all interfaces' -- \
    unshare -rn env -i PATH="$PATH" QA_F02_PYTHON="$QA_F02_PYTHON" bash "$F02/bind.sh" "$F02/bind-no-key"
  control-agent-server exec --save F02.default-bind/with-key --expect-output 'Starting OpenHands Agent Server on 0.0.0.0:8000' \
    --expect-output 'listening on 0.0.0.0:8000' --reject-output 'Binding to all interfaces' -- \
    unshare -rn env -i PATH="$PATH" QA_F02_PYTHON="$QA_F02_PYTHON" OH_SESSION_API_KEYS_0=qa-f02-bind-key bash "$F02/bind.sh" "$F02/bind-key"
  control-agent-server exec --save F02.default-bind/wildcard-no-key \
    --expect-output 'Refusing to start on 0.0.0.0 without a credential' --expect-output 'bind.sh exit 1' --reject-output 'listening on' -- \
    unshare -rn env -i PATH="$PATH" QA_F02_PYTHON="$QA_F02_PYTHON" bash -c 'bash "$1/bind.sh" "$1/bind-wildcard" --host 0.0.0.0 2>&1; echo "bind.sh exit $?"' _ "$F02"
  control-agent-server exec --save F02.default-bind/wildcard-auth-disabled --expect-output 'listening on 0.0.0.0:8000' \
    --expect-output 'OH_AUTH_DISABLED is set and no credential is configured' -- \
    unshare -rn env -i PATH="$PATH" QA_F02_PYTHON="$QA_F02_PYTHON" OH_AUTH_DISABLED=true bash "$F02/bind.sh" "$F02/bind-auth-disabled" --host 0.0.0.0
  ```
  Without keys the server listens on `127.0.0.1:8000` only; with
  `OH_SESSION_API_KEYS_0` it listens on every interface (`0.0.0.0`), and
  neither logs a warning. An explicit `--host 0.0.0.0` without a key exits
  before binding with `Refusing to start on 0.0.0.0 without a credential`
  (no listening socket). With `OH_AUTH_DISABLED=true` it starts, listens on
  `0.0.0.0` and logs `OH_AUTH_DISABLED is set and no credential is
  configured`. The address comes from the kernel's
  socket table (`/proc/net/tcp`), not only from the startup line. The
  namespace keeps the unauthenticated wildcard server unreachable from
  outside, and `env -i` keeps this shell's `OH_*` variables away from it.
- **Cookie path follows the prefix (`F02.workspace-cookie-root-path`).**
  A second server with `OH_WEB_URL=http://127.0.0.1/qa-f02-prefix`, used
  through its prefixed URLs like a browser behind a path-prefix proxy.
  ```sh
  PREFIXED=$(control-agent-server launch --new --name f02-prefix --env OH_WEB_URL=http://127.0.0.1/qa-f02-prefix --print-run)
  trap 'control-agent-server stop --run "$PREFIXED" >/dev/null' EXIT
  cp -R "$F02/workspace" "$PREFIXED/fixtures/qa-f02-ws"  # inside that run's workspace root
  PCID=$(control-agent-server conversation start --run "$PREFIXED" --no-run --tools none --no-autotitle --workspace "$PREFIXED/fixtures/qa-f02-ws" --print-id)
  control-agent-server api GET /openapi.json --run "$PREFIXED" --auth none --max-chars 200 --check servers.0.url eq /qa-f02-prefix
  control-agent-server exec --run "$PREFIXED" -- bash "$F02/jar.sh" GET "/qa-f02-prefix/api/conversations/$PCID/workspace/qa-f02.html" key 200 'has:qa-f02-workspace-file'
  control-agent-server exec --run "$PREFIXED" --save F02.workspace-cookie-root-path/mint -- bash "$F02/jar.sh" POST /qa-f02-prefix/api/auth/workspace-session key 204
  grep -q oh_workspace_session_key "$PREFIXED/fixtures/qa-f02-cookies.txt"
  control-agent-server exec --run "$PREFIXED" --save F02.workspace-cookie-root-path/file-with-cookie -- bash "$F02/jar.sh" GET "/qa-f02-prefix/api/conversations/$PCID/workspace/qa-f02.html" nokey 200 'has:qa-f02-workspace-file'
  grep -qE '[[:space:]]/qa-f02-prefix/api/conversations[[:space:]].*[[:space:]]oh_workspace_session_key[[:space:]]' "$PREFIXED/fixtures/qa-f02-cookies.txt"
  control-agent-server stop --run "$PREFIXED"
  ```
  The server advertises `servers: [{"url": "/qa-f02-prefix"}]` and serves
  the file under the prefix. The minted cookie lands in the second run's jar
  scoped to `Path=/qa-f02-prefix/api/conversations` (the root path plus
  `/api/conversations`), so the jar sends it back on the prefixed file URL,
  the one a browser behind a path-prefix proxy actually uses, and the file
  loads without the key header. The TypeScript client's
  `startWorkspaceSession()` returns `${host}/api/conversations/{id}/workspace/`,
  which carries the prefix whenever `host` does.
- **IPv6 loopback is a secure context (`F02.workspace-session-ipv6-loopback`).**
  Mint as browsers at the IPv4 loopback names would, then as a browser at
  `http://[::1]:PORT` would.
  ```sh
  control-agent-server api POST /api/auth/workspace-session --header 'Host: 127.0.0.1:8000' --expect 204 \
    --check-header set-cookie contains SameSite=none --check-header set-cookie contains Secure --check-header set-cookie contains Partitioned
  control-agent-server api POST /api/auth/workspace-session --header 'Host: localhost:8000' --expect 204 \
    --check-header set-cookie contains Secure --check-header set-cookie contains Partitioned
  control-agent-server api POST /api/auth/workspace-session --header 'Host: [::1]:8000' --expect 204 --save F02.workspace-session-ipv6-loopback/ipv6-host \
    --check-header set-cookie contains SameSite=none --check-header set-cookie contains Secure --check-header set-cookie contains Partitioned
  ```
  `127.0.0.1`, `localhost` and the `Host: [::1]:8000` mint all get
  `SameSite=none; Secure; Partitioned`, since `::1` is in the server's
  loopback list, so workspace embeds work for a client at
  `http://[::1]:PORT`. `request.url.hostname` returns the IPv6 address
  unbracketed (`::1`), so `_request_is_secure_context` strips a `:port`
  suffix only from a bracketed host or a host with a single colon.
- **Plain HTTP to a non-loopback host (`F02.workspace-session-plain-http`).**
  Mint as a browser at a LAN address over plain HTTP would (Canvas served by
  a VM, a container or another machine), then as the same host behind a
  TLS-terminating proxy.
  ```sh
  control-agent-server api POST /api/auth/workspace-session --header 'Host: 10.244.8.163:8000' --expect 204 --save F02.workspace-session-plain-http/lan-http \
    --check-header set-cookie contains 'SameSite=lax' --check-header set-cookie contains HttpOnly \
    --check-header set-cookie not-contains Secure --check-header set-cookie not-contains Partitioned
  control-agent-server api POST /api/auth/workspace-session --header 'Host: 10.244.8.163:8000' --header 'X-Forwarded-Proto: https' --expect 204 \
    --save F02.workspace-session-plain-http/lan-https --check-header set-cookie contains 'SameSite=none' \
    --check-header set-cookie contains Secure --check-header set-cookie contains Partitioned
  ```
  Over plain HTTP to a non-loopback host the cookie is `SameSite=lax`,
  without `Secure` or `Partitioned`: browsers refuse to store a
  `SameSite=none` cookie that is not `Secure`, while a `Lax` cookie is stored
  and sent on the same-site requests Canvas makes when it shares the
  server's origin, so its file previews load. Cross-site embedding on plain
  HTTP stays unsupported. The same host behind HTTPS (`X-Forwarded-Proto:
  https`) gets `SameSite=none; Secure; Partitioned`, like loopback.

- **Signed bearer tokens (`F02.jwt-bearer`).** An issuer holds the private
  keys; the server gets only the public ones. `jwt key` generates an EC
  P-384 key (`qa-ec`), an Ed25519 key (`qa-ed`) and an unrelated P-384 key
  (`qa-other`), all with issuer `https://qa-issuer.example` and audience
  `qa-agent-server`, and `jwt token` mints a token per check: by default
  ES384 (EdDSA for `qa-ed`) with the key's `kid`, `scope: api`, `nbf` now
  and `exp` in five minutes; each rejection token changes exactly one thing.
  The run restarts trusting both public keys (`--jwt-key`: the EC one as
  PEM, the Ed25519 one as a JWK) and keeps its session key; a second server
  trusts only the EC key.
  ```sh
  control-agent-server jwt key qa-ec
  control-agent-server jwt key qa-ed --alg EdDSA
  control-agent-server jwt key qa-other
  control-agent-server restart --jwt-key qa-ec --jwt-key qa-ed
  TOK=$(control-agent-server jwt token qa-ec --print)
  control-agent-server api GET "/api/conversations/$CID" --jwt "$TOK" --expect 200 --check id eq "$CID" --save F02.jwt-bearer/es384
  control-agent-server api GET /api/conversations/search --jwt "$TOK" --expect 200 --check items len-ge 1
  TOK=$(control-agent-server jwt token qa-ed --print)
  control-agent-server api GET /api/conversations/count --jwt "$TOK" --expect 200 --check . ge 1 --save F02.jwt-bearer/eddsa
  control-agent-server api GET /api/conversations/count --auth none --expect 401
  control-agent-server api GET /api/conversations/count --expect 200
  control-agent-server api GET /openapi.json --auth none --max-chars 200 --check components.securitySchemes.HTTPBearer.scheme eq bearer \
    --check components.securitySchemes.APIKeyHeader.name eq X-Session-API-Key
  JWTONLY=$(control-agent-server launch --new --no-auth --name f02-jwt-only --jwt-key qa-ec --print-run)
  trap 'control-agent-server stop --run "$JWTONLY" >/dev/null' EXIT
  control-agent-server api GET /api/conversations/count --run "$JWTONLY" --auth none --expect 401 --check detail eq Unauthorized --save F02.jwt-bearer/jwt-only-no-credential
  TOK=$(control-agent-server jwt token qa-ec --print)
  control-agent-server api GET /api/conversations/count --run "$JWTONLY" --jwt "$TOK" --expect 200 --save F02.jwt-bearer/jwt-only-token
  control-agent-server api GET /api/settings --run "$JWTONLY" --jwt "$TOK" --expect 200
  control-agent-server stop --run "$JWTONLY"
  unset TOK
  ```
  Both tokens read the conversation list (ES384 and EdDSA, each selected by
  its `kid`), and the session key keeps working beside them; no credential
  is still 401. The OpenAPI document declares both schemes (`APIKeyHeader`
  for `X-Session-API-Key`, `HTTPBearer`). The second server has no session key at all, yet it is not
  open: without a credential it answers 401 `{"detail": "Unauthorized"}`,
  and the same token gets 200 there too.
- **Tokens that fail verification (`F02.jwt-reject`).** One change per
  token against the `ok` token's claims, after a positive control.

  Requires: `F02.jwt-bearer`
  ```sh
  control-agent-server api GET /api/conversations/count --jwt "$(control-agent-server jwt token qa-ec --print)" --expect 200 --check-header set-cookie missing
  control-agent-server api GET /api/conversations/count --jwt "$(control-agent-server jwt token qa-ec --expired --print)" --expect 401 --check-header set-cookie missing --check detail eq Unauthorized --save F02.jwt-reject/expired
  control-agent-server api GET /api/conversations/count --jwt "$(control-agent-server jwt token qa-ec --not-yet --print)" --expect 401 --check-header set-cookie missing
  control-agent-server api GET /api/conversations/count --jwt "$(control-agent-server jwt token qa-ec --issuer https://qa-other-issuer.example --print)" --expect 401 --check-header set-cookie missing --save F02.jwt-reject/wrong-iss
  control-agent-server api GET /api/conversations/count --jwt "$(control-agent-server jwt token qa-ec --audience qa-other-audience --print)" --expect 401 --check-header set-cookie missing --save F02.jwt-reject/wrong-aud
  control-agent-server api GET /api/conversations/count --jwt "$(control-agent-server jwt token qa-ec --kid qa-unknown --print)" --expect 401 --check-header set-cookie missing --save F02.jwt-reject/unknown-kid
  control-agent-server api GET /api/conversations/count --jwt "$(control-agent-server jwt token qa-ec --sign-with qa-other --print)" --expect 401 --check-header set-cookie missing --save F02.jwt-reject/wrong-signing-key
  control-agent-server api GET /api/conversations/count --jwt "$(control-agent-server jwt token qa-ec --forge none --print)" --expect 401 --check-header set-cookie missing --save F02.jwt-reject/alg-none
  control-agent-server api GET /api/conversations/count --jwt "$(control-agent-server jwt token qa-ec --forge hs256-public-key --print)" --expect 401 --check-header set-cookie missing --save F02.jwt-reject/hs256-public-key
  control-agent-server api GET /api/conversations/count --jwt "$(control-agent-server jwt token qa-ec --no-scope --print)" --expect 401 --check-header set-cookie missing --save F02.jwt-reject/no-scope
  control-agent-server api GET /api/conversations/count --jwt "$(control-agent-server jwt token qa-ec --scope init --print)" --expect 401 --check-header set-cookie missing --save F02.jwt-reject/init-scope
  control-agent-server api GET /api/conversations/count --jwt "$(control-agent-server jwt token qa-ec --scope api --scope init --print)" --expect 401 --check-header set-cookie missing --save F02.jwt-reject/scope-not-allowed-by-key
  control-agent-server api GET /api/conversations/count --jwt "$(control-agent-server jwt token qa-ec --ttl 7200 --print)" --expect 401 --check-header set-cookie missing --save F02.jwt-reject/lifetime-over-max
  control-agent-server api GET /api/conversations/count --jwt "$(control-agent-server jwt token qa-ec --no-exp --print)" --expect 401 --check-header set-cookie missing
  control-agent-server api GET /api/conversations/count --auth none --header 'Authorization: Bearer qa-f02-not-a-jwt' --expect 401
  control-agent-server logs --grep 'Bearer token rejected' --expect-min 5
  ```
  Only the `ok` token gets 200; every other variant is 401
  `{"detail": "Unauthorized"}`: expired, not yet valid, wrong issuer or
  audience, a `kid` no key has, a valid ES384 signature from a key the server
  does not have, the unsigned `alg: none`, an HS256 token whose HMAC secret is
  the server's own public PEM, no `scope`, `scope: init` (the `/api/*` routes
  need `api`), `scope: api init` (this key allows only the default `api`, and
  a token claiming any scope outside the key's list is refused), a two-hour
  lifetime (the default maximum is 3600 seconds) and no `exp`. The server
  logs `Bearer token rejected: ...` with the reason at INFO; the response
  never says which check failed.
- **JWTs on the WebSockets (`F02.jwt-websockets`).** The `ok` token opens
  each socket, as a first frame and as an upgrade header; the refusals come
  after those positive controls. This bullet and the next two replace the
  retired `F02.jwt-http-only`.

  Requires: `F02.jwt-bearer`
  Needs: `tmux`
  ```sh
  TOK=$(control-agent-server jwt token qa-ec --print)
  EXP=$(control-agent-server jwt token qa-ec --expired --print)
  INIT=$(control-agent-server jwt token qa-ec --scope init --print)
  control-agent-server ws listen "/sockets/events/$CID" --jwt "$TOK" \
    --until-kind ConversationStateUpdateEvent --duration 15 --expect-kind ConversationStateUpdateEvent --save F02.jwt-websockets/events-first-frame
  control-agent-server ws listen "/sockets/session/$CID" --jwt "$TOK" \
    --count 1 --expect-kind sync --expect-open --save F02.jwt-websockets/session-first-frame
  control-agent-server ws listen /sockets/bash-events --jwt "$TOK" \
    --send '{"command":"echo qa-f02-jwt-bash"}' --until-kind BashOutput --duration 20 --expect-kind BashCommand --save F02.jwt-websockets/bash-first-frame
  control-agent-server ws listen "/sockets/events/$CID" --jwt "$TOK" --auth header \
    --until-kind ConversationStateUpdateEvent --duration 15 --expect-kind ConversationStateUpdateEvent --save F02.jwt-websockets/events-bearer-header
  control-agent-server ws listen "/sockets/session/$CID" --jwt "$EXP" --duration 10 \
    --expect-close 4001 --expect-frames 0 --save F02.jwt-websockets/expired-first-frame
  control-agent-server ws listen "/sockets/events/$CID" --jwt "$INIT" --duration 10 --expect-close 4001
  control-agent-server ws listen "/sockets/events/$CID" --auth none --send '{"type":"auth","session_api_key":"'"$TOK"'"}' --duration 10 \
    --expect-close 4001 --save F02.jwt-websockets/token-as-session-key
  control-agent-server ws listen "/sockets/events/$CID" --jwt "$EXP" --auth header --duration 5 --expect-reject 403
  control-agent-server ws listen "/sockets/events/$CID" --auth none --query "session_api_key=$TOK" --duration 5 --expect-reject 403 \
    --save F02.jwt-websockets/token-in-query
  unset TOK EXP INIT
  ```
  `{"type": "auth", "token": <JWT>}` authenticates all three sockets: the
  events socket replays its `ConversationStateUpdateEvent`, the session
  socket sends `sync`, and the bash socket runs the command that follows
  (`BashCommand`, `BashOutput`). `Authorization: Bearer <JWT>` on the upgrade
  works too (deprecated like the other upgrade credentials). An expired or
  `init`-scope token in the first frame closes with 4001 (the expired one
  before any frame);
  the same token sent as `session_api_key` is compared with the session keys
  only, so it fails the same way (4001 in a first frame, a handshake 403 in
  the query parameter), as does an expired bearer header (403).
- **JWTs mint and use the workspace cookie (`F02.jwt-workspace-session`).**
  A browser jar (`--jar qa-f02-jwt`) that starts empty.

  Requires: `F02.jwt-bearer`
  ```sh
  TOK=$(control-agent-server jwt token qa-ec --print)
  EXP=$(control-agent-server jwt token qa-ec --expired --print)
  control-agent-server api GET "/api/conversations/$CID/workspace/qa-f02.html" --jwt "$TOK" --expect 200 \
    --save F02.jwt-workspace-session/file-bearer
  control-agent-server api POST /api/auth/workspace-session --jwt "$EXP" --expect 401 \
    --check-header set-cookie missing --save F02.jwt-workspace-session/expired-mint
  control-agent-server api GET "/api/conversations/$CID/workspace/qa-f02.html" --auth none --jar qa-f02-jwt --expect 401
  control-agent-server api POST /api/auth/workspace-session --jwt "$TOK" --jar qa-f02-jwt --expect 204 \
    --check-header set-cookie contains oh_workspace_session_key= --check-header set-cookie matches 'Max-Age=([1-9][0-9]|[12][0-9][0-9]|300);' \
    --save F02.jwt-workspace-session/mint
  control-agent-server api GET "/api/conversations/$CID/workspace/qa-f02.html" --auth none --jar qa-f02-jwt --expect 200 \
    --save F02.jwt-workspace-session/file-cookie
  control-agent-server api GET /api/conversations/count --auth none --jar qa-f02-jwt --expect 401
  unset TOK EXP
  ```
  The token reads the workspace file directly. An expired token mints
  nothing (401, no `Set-Cookie`), and the empty jar is refused. The `ok`
  token mints a cookie whose `Max-Age` is what is left of its five-minute
  lifetime, not the ten years a session-key cookie gets; the cookie alone
  then loads the file and still opens no other `/api` route.
- **JWTs on the `/v1` gateway (`F02.jwt-v1-gateway`).**

  Requires: `F02.jwt-bearer`
  ```sh
  TOK=$(control-agent-server jwt token qa-ec --print)
  control-agent-server api GET /v1/models --jwt "$TOK" --expect 200 --check object eq list \
    --save F02.jwt-v1-gateway/models
  control-agent-server api GET /v1/models --auth bearer --expect 200
  control-agent-server api GET /v1/models --jwt "$(control-agent-server jwt token qa-ec --expired --print)" \
    --expect 401 --save F02.jwt-v1-gateway/expired
  control-agent-server api GET /v1/models --jwt "$(control-agent-server jwt token qa-ec --scope init --print)" --expect 401
  control-agent-server api GET /v1/models --auth none --expect 401
  unset TOK
  ```
  The gateway's Bearer value is checked as a session key or an `api`-scope
  JWT: the `ok` token and the session key both list the models, while an
  expired token, an `init`-scope token and no credential are 401.
- **The `init` scope opens `POST /api/init` (`F02.jwt-init-scope`).** A
  second, dormant server trusting `qa-ec-init`, an EC key allowed both
  scopes.

  Requires: `F02.jwt-bearer`
  ```sh
  control-agent-server jwt key qa-ec-init --scope api --scope init
  DORMANT=$(control-agent-server launch --new --no-auth --deferred-init --name f02-jwt-init --jwt-key qa-ec-init --print-run)
  trap 'control-agent-server stop --run "$DORMANT" >/dev/null' EXIT
  API_TOK=$(control-agent-server jwt token qa-ec-init --scope api --print)
  INIT_TOK=$(control-agent-server jwt token qa-ec-init --scope init --print)
  control-agent-server api GET /api/init --run "$DORMANT" --auth none --check state eq dormant
  control-agent-server api POST /api/init --run "$DORMANT" --auth none --json '{}' --expect 401
  control-agent-server api POST /api/init --run "$DORMANT" --jwt "$API_TOK" --json '{}' --expect 401 --save F02.jwt-init-scope/api-scope
  control-agent-server api POST /api/init --run "$DORMANT" --jwt "$INIT_TOK" --json '{"bogus":1}' --expect 422 --check 'detail.0.type' eq extra_forbidden
  control-agent-server api GET /api/init --run "$DORMANT" --auth none --check state eq dormant
  control-agent-server api POST /api/init --run "$DORMANT" --jwt "$INIT_TOK" --json '{}' --expect 200 --save F02.jwt-init-scope/init-scope
  control-agent-server api GET /api/init --run "$DORMANT" --auth none --check state eq ready --until-ok 60
  control-agent-server api GET /api/conversations/count --run "$DORMANT" --jwt "$API_TOK" --expect 200
  control-agent-server api GET /api/conversations/count --run "$DORMANT" --jwt "$INIT_TOK" --expect 401
  control-agent-server api GET /api/conversations/count --run "$DORMANT" --auth none --expect 401
  control-agent-server stop --run "$DORMANT"
  unset API_TOK INIT_TOK
  ```
  With no credential and with an `api`-scoped token the init call is 401.
  The `init`-scoped token passes authentication (a bad body is then 422 and
  the state stays dormant) and a valid one initializes the server
  (`ready`). After init the `api` token reads `/api/*` and the `init` token
  does not, and no credential is 401: the public keys from the boot
  environment still apply after init.

- **Hashed session keys (`F02.hashed-keys`).** A second server whose only
  credential is the hash of `qa-f02-hashed-key`
  (`OH_SESSION_API_KEY_HASHES_0`, no plaintext key), restarted later with a
  plaintext key beside it; stopped at the end of the bullet.

  Needs: `tmux`
  ```sh
  HKEY=qa-f02-hashed-key
  HHASH="sha256:$(printf %s "$HKEY" | sha256sum | cut -d' ' -f1)"
  HASHED=$(control-agent-server launch --new --no-auth --name f02-hashed --env "OH_SESSION_API_KEY_HASHES_0=$HHASH" --print-run)
  trap 'control-agent-server stop --run "$HASHED" >/dev/null' EXIT
  control-agent-server api GET /api/conversations/count --run "$HASHED" --auth none --header "X-Session-API-Key: $HKEY" --expect 200 --check . ge 0 \
    --save F02.hashed-keys/key
  control-agent-server api GET /api/conversations/count --run "$HASHED" --auth none --expect 401 --check detail eq Unauthorized --save F02.hashed-keys/no-key
  control-agent-server api GET /api/conversations/count --run "$HASHED" --auth none --header 'X-Session-API-Key: qa-f02-not-hashed' --expect 401
  control-agent-server api GET /api/conversations/count --run "$HASHED" --auth none --header "X-Session-API-Key: $HHASH" --expect 401 \
    --check detail eq Unauthorized --save F02.hashed-keys/hash-as-key
  control-agent-server ws listen /sockets/bash-events --run "$HASHED" --auth none --send '{"type":"auth","session_api_key":"'"$HKEY"'"}' \
    --send '{"command":"echo qa-f02-hashed-ws"}' --until-kind BashOutput --duration 20 --expect-kind BashCommand --save F02.hashed-keys/ws-key
  control-agent-server ws listen /sockets/bash-events --run "$HASHED" --auth none --send '{"type":"auth","session_api_key":"'"$HHASH"'"}' \
    --send '{"command":"echo qa-f02-hash-refused"}' --expect-close 4001 --expect-no-kind BashOutput --duration 10 --save F02.hashed-keys/ws-hash-as-key
  control-agent-server api POST /api/auth/workspace-session --run "$HASHED" --auth none --header "X-Session-API-Key: $HKEY" --expect 204 \
    --check-header set-cookie contains oh_workspace_session_key= --check-header set-cookie not-contains "$HKEY" --save F02.hashed-keys/mint
  control-agent-server api POST /api/auth/workspace-session --run "$HASHED" --auth none --header "X-Session-API-Key: $HHASH" --expect 401 \
    --check-header set-cookie missing
  control-agent-server api GET /v1/models --run "$HASHED" --auth none --header "Authorization: Bearer $HKEY" --expect 200 --check object eq list \
    --save F02.hashed-keys/v1-key
  control-agent-server api GET /v1/models --run "$HASHED" --auth none --header "Authorization: Bearer $HHASH" --expect 401
  control-agent-server restart --run "$HASHED" --env OH_SESSION_API_KEYS_0=qa-f02-plain-beside-hash
  control-agent-server api GET /api/conversations/count --run "$HASHED" --auth none --header 'X-Session-API-Key: qa-f02-plain-beside-hash' --expect 200 \
    --save F02.hashed-keys/mixed-plain
  control-agent-server api GET /api/conversations/count --run "$HASHED" --auth none --header "X-Session-API-Key: $HKEY" --expect 200 --save F02.hashed-keys/mixed-hashed
  control-agent-server api GET /api/conversations/count --run "$HASHED" --auth none --expect 401
  control-agent-server stop --run "$HASHED"
  unset HKEY HHASH
  ```
  The server holds only `sha256:<hex>`, yet `qa-f02-hashed-key` reads
  `/api/*`, authenticates the bash socket's first frame (the command after
  it runs), mints a workspace cookie (a random token, not the key) and lists
  the `/v1` models as a Bearer value. No key and a wrong key are 401, and
  the configured hash string presented as a key is refused everywhere it is
  tried (401 on HTTP with no cookie minted, 4001 on the socket with the
  following command never run): the server hashes what it receives and
  compares digests. After the restart adds a plaintext key, both the
  plaintext and the hashed key work, and no key is still 401.
- **Hashed keys at startup (`F02.hashed-keys-config`).** Three operator
  starts through `bind.sh` (from `Preconditions:`), each in its own private
  network namespace: a hash and no `--host`, a hash with `--host 0.0.0.0`,
  and a malformed hash.
  ```sh
  QA_F02_PYTHON="$(jq -r .checkout "$AGENT_SERVER_VERIFY_RUN/run.json")/.venv/bin/python"
  HHASH="sha256:$(printf %s qa-f02-hashed-key | sha256sum | cut -d' ' -f1)"
  control-agent-server exec --save F02.hashed-keys-config/default-host --expect-output 'Starting OpenHands Agent Server on 0.0.0.0:8000' \
    --expect-output 'listening on 0.0.0.0:8000' --reject-output 'Binding to all interfaces' -- \
    unshare -rn env -i PATH="$PATH" QA_F02_PYTHON="$QA_F02_PYTHON" OH_SESSION_API_KEY_HASHES_0="$HHASH" bash "$F02/bind.sh" "$F02/bind-hash"
  control-agent-server exec --save F02.hashed-keys-config/wildcard-host --expect-output 'listening on 0.0.0.0:8000' \
    --reject-output 'Refusing to start' --reject-output 'OH_AUTH_DISABLED is set' -- \
    unshare -rn env -i PATH="$PATH" QA_F02_PYTHON="$QA_F02_PYTHON" OH_SESSION_API_KEY_HASHES_0="$HHASH" bash "$F02/bind.sh" "$F02/bind-hash-wildcard" --host 0.0.0.0
  control-agent-server exec --save F02.hashed-keys-config/malformed \
    --expect-output "session API key hashes must look like 'sha256:<64 hex characters>'" --expect-output 'bind.sh exit 1' --reject-output 'listening on' -- \
    unshare -rn env -i PATH="$PATH" QA_F02_PYTHON="$QA_F02_PYTHON" bash -c 'OH_SESSION_API_KEY_HASHES_0=sha256:abc bash "$1/bind.sh" "$1/bind-hash-malformed" 2>&1; echo "bind.sh exit $?"' _ "$F02"
  unset HHASH
  ```
  A hash is a configured credential: with no `--host` the server binds every
  interface, as it does for a plaintext key (`F02.default-bind`), and an
  explicit `--host 0.0.0.0` starts without the `Refusing to start ...
  without a credential` exit or the `OH_AUTH_DISABLED` warning. `sha256:abc`
  fails `Config` validation (`session API key hashes must look like
  'sha256:<64 hex characters>'`) and nothing listens.

- **Read and write roles (`F02.role-read-routes`, `F02.role-write-refused`, `F02.role-sockets`, `F02.role-idle`, `F02.write-log`).**
  A second server keeps its session key (the CLI uses it to start
  conversations) and trusts an issuer key (`qa-roles`) that may sign `api`
  and `api:read` tokens, as a member deployment does. `W` is a writer token
  with a display name, `R` a reader token. Needs: tmux.
  ```sh
  control-agent-server jwt key qa-roles --scope api --scope api:read
  ROLES=$(control-agent-server launch --new --name f02-roles --jwt-key qa-roles --print-run)
  trap 'control-agent-server stop --run "$ROLES" >/dev/null' EXIT
  LOG="$ROLES/home/.openhands/auth_log.jsonl"
  W=$(control-agent-server jwt token qa-roles --run "$ROLES" --scope api --subject qa-writer --claim 'name="QA Writer"' --print)
  R=$(control-agent-server jwt token qa-roles --run "$ROLES" --scope api:read --subject qa-reader --print)
  cp -R "$F02/workspace" "$ROLES/fixtures/qa-f02-ws"  # inside that run's workspace root
  RCID=$(control-agent-server conversation start --run "$ROLES" --no-run --tools none --no-autotitle --workspace "$ROLES/fixtures/qa-f02-ws" --print-id)
  control-agent-server api GET /api/conversations/count --run "$ROLES" --jwt "$R" --expect 200 --save F02.role-read-routes/get
  control-agent-server api PUT /api/settings/secrets --run "$ROLES" --jwt "$W" --json '{"name":"QA_F02_ROLE","value":"qa-f02-role-value"}' --expect 2xx
  control-agent-server api GET /api/settings/secrets --run "$ROLES" --jwt "$R" --expect 200 --save F02.role-read-routes/secret-names
  control-agent-server api POST "/api/conversations/$RCID/events/batch" --run "$ROLES" --jwt "$R" --json '[]' --expect 200 --save F02.role-read-routes/post-that-reads
  control-agent-server api GET "/api/conversations/$RCID/workspace/qa-f02.html" --run "$ROLES" --jwt "$R" --expect 200 --save F02.role-read-routes/workspace-bearer
  control-agent-server api GET /api/agent-profiles --run "$ROLES" --jwt "$R" --expect 200 --save F02.role-read-routes/agent-profiles-no-seed
  control-agent-server api GET /api/git/changes --run "$ROLES" --jwt "$R" --query path="$ROLES/fixtures/qa-f02-ws" --expect 200 \
    --check . contains qa-f02.html --save F02.role-read-routes/git-inside-root
  control-agent-server api GET /api/file/search_subdirs --run "$ROLES" --jwt "$R" --query path="$ROLES/fixtures" --expect 200 \
    --check items contains qa-f02-ws --save F02.role-read-routes/subdirs-inside-root
  for route in "/api/git/changes?path=/etc" "/api/git/diff?path=/etc/hostname" "/api/file/search_subdirs?path=/"; do
    control-agent-server api GET "$route" --run "$ROLES" --jwt "$R" --expect 403 \
      --check detail eq "This file is outside the workspace folder, so it can't be read here" \
      --save "F02.role-read-routes/outside-root-$(echo "$route" | tr -c 'a-z0-9' '-' | cut -c1-30)"
  done
  control-agent-server api GET /api/file/search_subdirs --run "$ROLES" --jwt "$W" --query path=/ --expect 200 --save F02.role-read-routes/subdirs-writer-anywhere
  for route in "GET /api/settings/secrets/QA_F02_ROLE" "POST /api/conversations" "PATCH /api/settings" \
    "GET /api/file/download?path=/etc/hostname" "GET /api/file/home" \
    "POST /api/conversations/$RCID/events" "DELETE /api/settings/secrets/QA_F02_ROLE"; do
    set -- $route
    control-agent-server api "$1" "$2" --run "$ROLES" --jwt "$R" --json '{}' --expect 403 --check detail eq 'This needs write access' \
      --save "F02.role-write-refused/$1-$(echo "$2" | tr -c 'a-z0-9' '-' | cut -c1-40)"
  done
  control-agent-server api GET /api/settings --run "$ROLES" --jwt "$R" --header 'X-Expose-Secrets: plaintext' --expect 403 --save F02.role-write-refused/expose-secrets
  control-agent-server api GET /v1/models --run "$ROLES" --jwt "$R" --expect 401 --save F02.role-write-refused/openai-gateway
  control-agent-server api POST /api/profiles/qa-hdr --run "$ROLES" --jwt "$W" --json '{"llm":{"model":"openai/gpt-4o","api_key":"sk-qa","extra_headers":{"chatgpt-account-id":"qa-f02-account"}}}' --expect 201
  control-agent-server api POST /api/profiles/qa-hdr/activate --run "$ROLES" --jwt "$W" --expect 200
  control-agent-server api GET /api/profiles/qa-hdr --run "$ROLES" --jwt "$W" --expect 200 | jq -e '.response.body.config.extra_headers["chatgpt-account-id"] == "qa-f02-account"'
  control-agent-server api GET /api/profiles/qa-hdr --run "$ROLES" --jwt "$R" --expect 200 --save F02.role-read-routes/llm-headers-profile \
    | jq -e '.response.body.config | has("extra_headers") | not'
  control-agent-server api GET /api/settings --run "$ROLES" --jwt "$R" --expect 200 --save F02.role-read-routes/llm-headers-settings \
    | jq -e '.response.body.agent_settings.llm | has("extra_headers") | not'
  HCID=$(control-agent-server conversation start --run "$ROLES" --no-run --tools none --no-autotitle --print-id)
  control-agent-server api GET "/api/conversations/$HCID" --run "$ROLES" --jwt "$R" --expect 200 --check agent.llm.extra_headers eq null --save F02.role-read-routes/llm-headers-conversation
  control-agent-server ws listen "/sockets/events/$HCID" --run "$ROLES" --jwt "$R" --until-kind ConversationStateUpdateEvent --duration 15 \
    --save F02.role-read-routes/llm-headers-socket > "$ROLES/fixtures/f02-socket.json"
  if grep -q qa-f02-account "$ROLES/fixtures/f02-socket.json"; then false; fi
  control-agent-server ws listen "/sockets/events/$RCID" --run "$ROLES" --jwt "$R" --send '{"role":"user","content":[{"type":"text","text":"qa-f02-read-refused"}]}' \
    --until code=Forbidden --expect-kind ServerErrorEvent --expect-open --duration 10 --save F02.role-sockets/events-send
  control-agent-server ws listen "/sockets/session/$RCID" --run "$ROLES" --jwt "$R" --query after_seq=-1 --send '{"role":"user","content":[{"type":"text","text":"qa-f02-read-refused"}]}' \
    --until code=Forbidden --expect-kind error --expect-open --duration 10 --save F02.role-sockets/session-send
  control-agent-server ws listen /sockets/bash-events --run "$ROLES" --jwt "$R" --send '{"command":"echo qa-f02-read-refused"}' \
    --until code=Forbidden --expect-kind BashError --expect-no-kind BashOutput --duration 10 --save F02.role-sockets/bash-send
  control-agent-server ws listen /sockets/bash-events --run "$ROLES" --jwt "$(control-agent-server jwt token qa-roles --run "$ROLES" --scope api:read --ttl 5 --print)" \
    --expect-close 4001 --duration 30 --save F02.role-sockets/expiry
  control-agent-server api GET "/api/conversations/$RCID/events/search" --run "$ROLES" --jwt "$R" --expect 200 > "$ROLES/fixtures/f02-search.json"
  if grep -q qa-f02-read-refused "$ROLES/fixtures/f02-search.json"; then false; fi
  jq -c . "$LOG" | tee "$ROLES/evidence/F02.write-log.txt"
  grep '"qa-writer"' "$LOG" | tail -n 1 | jq -e '.name == "QA Writer" and .subject == "qa-writer" and .route == "/api/profiles/{name}/activate"'
  if grep -q 'qa-f02-role-value\|qa-f02-account' "$LOG"; then false; fi
  control-agent-server api POST /v1/responses --run "$ROLES" --jwt "$W" --json '{}' --expect 422 --save F02.write-log/openai-gateway
  grep -q '"route":"/v1/responses"' "$LOG"
  control-agent-server api POST "/api/conversations/$RCID/events" --run "$ROLES" --jwt "$W" --json '{"role":"user","content":[{"type":"text","text":"qa-f02-idle-history"}],"run":false}' --expect 2xx
  control-agent-server restart --run "$ROLES"
  W=$(control-agent-server jwt token qa-roles --run "$ROLES" --scope api --print)
  R=$(control-agent-server jwt token qa-roles --run "$ROLES" --scope api:read --print)
  control-agent-server api GET "/api/conversations/$RCID/events/search?limit=50" --run "$ROLES" --jwt "$R" --expect 200 --save F02.role-idle/history \
    | jq -e 'any(.response.body.items[]; .kind == "MessageEvent")'
  control-agent-server api GET "/api/conversations/$RCID/workspace/qa-f02.html" --run "$ROLES" --jwt "$R" --expect 200 --save F02.role-idle/workspace
  control-agent-server api GET "/api/conversations/$RCID/agent_final_response" --run "$ROLES" --jwt "$R" --expect 409 \
    --check detail eq 'This conversation is not running. Its history can still be read.' --save F02.role-idle/runtime
  control-agent-server ws listen "/sockets/session/$RCID" --run "$ROLES" --jwt "$R" --query after_seq=-1 --expect-close 1013 --duration 10 --save F02.role-idle/session-socket
  control-agent-server ws listen "/sockets/events/$RCID" --run "$ROLES" --jwt "$R" --expect-close 1013 --duration 10 --save F02.role-idle/events-socket
  control-agent-server api GET "/api/conversations/$RCID/agent_final_response" --run "$ROLES" --jwt "$W" --expect 200
  control-agent-server ws listen "/sockets/session/$RCID" --run "$ROLES" --jwt "$R" --query after_seq=-1 --until-kind durable:MessageEvent --duration 10 --save F02.role-idle/attach-after-wake
  control-agent-server stop --run "$ROLES"
  unset W R RCID HCID LOG
  ```
  The reader lists, reads secret names, runs the read-only batch `POST`,
  reads a workspace file and lists agent profiles; every write, and every
  `GET` that reaches a secret value, a host path or a stored credential, is
  403 with `This needs write access`. The profile, the settings, the
  conversation and its state update carry the account header for the writer
  and not for the reader. On every socket the reader's sent frame comes back
  as a `Forbidden` error frame and nothing is sent or run, and a 5-second
  token's socket closes with 4001. The writer's last line in the log is its
  `activate` with `"name": "QA Writer"`; the CLI's own session-key writes
  (starting a conversation reads `/api/settings` with `X-Expose-Secrets`)
  are there too, with `"credential": "session_api_key"`. No secret value
  appears in the log.
  A writer's `/v1/responses` call is logged too, even when its body is
  refused. After the restart the conversation is idle: the reader still
  reads its history and its workspace file, but its runtime read is 409 and its sockets close with 1013,
  until the writer's read loads it and the reader's socket attaches.

## Gotchas

- The cookie value is a random token from an in-memory session store
  (HttpOnly, ten-year `Max-Age`). A session-key cookie has no server-side
  expiry; a JWT cookie ends with the JWT. `DELETE` only tells the browser to
  drop it (the cookie's path excludes the auth routes, so the server never
  sees it there); a copied cookie keeps working, and a server restart
  invalidates every cookie at once.
- `Path=/api/conversations` (prefixed with the root path, if any) makes
  browsers send the cookie to every conversation route, not just workspace
  files; the server ignores it there (`F02.http-header-only`). Keep it that way: honoring it would open those
  routes to CSRF.
- A wrong legacy key (query or header) is rejected before the WebSocket is
  accepted, so the client sees an HTTP 403 handshake failure, not a 4001
  close. `ws listen` records it as `close.http_status`; assert it with
  `--expect-reject 403` (`--expect-close 4001` fails on it).
- First-frame auth has no acknowledgement frame and a 10-second deadline: a
  client that connects and then waits for something else is closed with 4001.
  Prove a socket is authenticated by a frame it sends afterwards.
- The bash socket treats any later `{"type": "auth", ...}` frame as a no-op,
  whatever its key; other frames must be `ExecuteBashRequest` JSON.
- CORS preflights are answered by middleware before routing and auth, so an
  `OPTIONS` request never gets 401. Without `Origin` and
  `Access-Control-Request-Method` it reaches routing and gets 405.
  The `curl` helper plays an independent browser for these and for cookies
  (path matching, `Max-Age=0` removal); `api OPTIONS`, `--check-header` and
  `--jar` reach the same cases inside the CLI.
- Stripping the key variables from command environments is defense in depth:
  commands run as the server's user and can read `/proc/<server pid>/environ`.
- A hash-only run (`F02.hashed-keys`) holds no plaintext key, so the CLI
  cannot authenticate for it: `doctor` fails its `auth-accepts-key` check
  (401), and every call passes the key with `--auth none --header`. A hash is `sha256:` plus the hex SHA-256 of the key's UTF-8
  bytes (`printf %s KEY | sha256sum`); it is never accepted as a key itself
  and never used as an encryption key.
- `restart --env` values persist for later restarts of the same run; this
  family leaves `OH_SESSION_API_KEYS_1` and the CORS variables on its run.
- `bind.sh` sets `LITELLM_LOCAL_MODEL_COST_MAP=True` because the private
  namespace has no network: without it LiteLLM's remote cost-map fetch fails
  at import and startup crashes most of the time with an `ImportError`
  (`LoggerContext` from a partially initialized
  `litellm.rust_bridge.catalog`) or a `_DeadlockError` (#6749, also hit by
  `F24.offline-safe`), so `F02.default-bind` would fail for a reason
  unrelated to the bind address.
- With keys configured and no `--host`, the server binds `0.0.0.0`; without
  keys, `127.0.0.1` (`F02.default-bind`). The launcher always passes
  `--host 127.0.0.1`, so only `F02.default-bind` sees the default.
- Agent Canvas bundles Agent Server 1.62.0 by default, which mints the cookie `SameSite=none` on plain HTTP too, so Canvas file previews on a plain-HTTP non-loopback origin get 401 until Canvas pins a release that has `F02.workspace-session-plain-http` ([OpenHands/OpenHands#15567](https://github.com/OpenHands/OpenHands/issues/15567), [#15519](https://github.com/OpenHands/OpenHands/issues/15519)).
