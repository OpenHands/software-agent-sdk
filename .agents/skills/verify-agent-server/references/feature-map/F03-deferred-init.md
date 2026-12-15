# Deferred init (warm-pool dormant mode)

A warm-pool agent server can boot *dormant*: with `OH_DEFERRED_INIT` set, the
lifespan starts the stateless services (VS Code, tool preload, telemetry on the
base config) and marks `/ready` ready, but never enters the conversation, event
or bash services. Until `POST /api/init` delivers the per-user runtime config,
the dormant gate closes every ingress that reaches user state: every `/api/*`
route except `/api/init` (the workspace static-file routes included), the
OpenAI-compatible `/v1` routes and `/app-backends` answer 503 with the gate's
reason, and every WebSocket (`/sockets/events`, `/sockets/session`,
`/sockets/bash-events`) is refused at the handshake. The gate runs before
authentication, so a dormant pod answers 503 even to a request without a key.
Only `/api/init`, `GET /`, `/static`, the docs and OpenAPI routes and the
status routes stay open: `/alive`, `/health`, `/ready` and `/server_info`
stay 200 so an orchestrator can place the pod. `GET
/api/init` reports the dormant/initializing/ready state without a key; `POST
/api/init` is gated by `X-Init-API-Key` (the dormant `secret_key`, or a key
whose SHA-256 matches a boot `session_api_key_hashes` entry; open only when
the pod has no secret key, key hashes or public keys) and, in one shot, applies env, rebuilds telemetry, enters a
conversation/registry/bash service built from the merged config, swaps them
onto `app.state`, recomputes the root path and the VS Code token, and emits
`server_started`. A failed init rolls back to dormant and records the error so
the orchestrator can retry; a second init is a 400; on a
non-deferred server both routes 404. Of the delivered fields,
`conversations_path`, `bash_events_dir`, `conversation_worktree_root`,
`max_concurrent_runs`, `webhooks`, `session_api_keys`,
`session_api_key_hashes` (which require an explicit `secret_key`),
`auth_public_keys`, `web_url` and `env` take effect, while `allow_cors_origins` never reaches the CORS middleware built
at boot; this family reproduces it.

Source: `openhands-agent-server/openhands/agent_server/init_router.py`, `openhands-agent-server/openhands/agent_server/api.py`, `openhands-agent-server/openhands/agent_server/config.py`, `openhands-agent-server/openhands/agent_server/sockets.py`, `openhands-agent-server/openhands/agent_server/dependencies.py`, `openhands-agent-server/openhands/agent_server/middleware.py`, `openhands-agent-server/openhands/agent_server/persistence/store.py`

Needs: `git`, `llm`

Launch: `--no-auth --deferred-init`

Routes: `GET /api/init`, `POST /api/init`

## Sub-features

- `F03.dormant-boot`: a deferred server boots healthy, answers `/alive`, `/ready`, `/server_info`, `GET /` and the OpenAPI document with 200, and reports `{"state":"dormant","error":null}` on `GET /api/init`.
- `F03.dormant-gates-api`: every `/api/*` route except `/api/init` returns 503 while dormant (reads, mutations and the separately mounted workspace file routes), and the body carries the gate's own reason (`exception` = `503: server is in deferred-init state 'dormant'; call POST /api/init first`; `detail` is rewritten to `Internal Server Error` by the 5xx handler).
- `F03.dormant-gates-sockets`: while dormant the bash-events, conversation events and session WebSockets refuse the handshake (the gate closes with 1013 before accept, which the client sees as HTTP 403), so no auth frame is ever read.
- `F03.dormant-gates-v1`: while dormant the OpenAI-compatible `GET /v1/models` and `POST /v1/chat/completions` answer 503 with the gate's reason, as does the Canvas app-backend bridge (`/app-backends/...`).
- `F03.init-key-auth`: on a pod booted with a secret key (and no key hashes), `POST /api/init` requires `X-Init-API-Key` equal to the dormant `secret_key`; a missing or wrong key is 401, checked before the body is validated, and leaves the state dormant.
- `F03.init-validation`: an unknown field, an out-of-range value or an empty delivered session key is a 422 and the state stays dormant.
- `F03.init-key-hashes-require-secret`: an init body with `session_api_key_hashes` and a missing or blank `secret_key` is 422 `secret_key is required when session_api_key_hashes is provided`, a malformed or empty hash entry is 422, and the pod stays dormant.
- `F03.init-redacts-secret-input`: a 422 whose echoed input carries a secret-bearing key (`Authorization` header) redacts it to `<redacted>` and the raw value appears nowhere in the response.
- `F03.init-failure-rollback`: an init that fails mid-build returns 500, rolls the state back to `dormant` with the gate still closed, and records the error on `GET /api/init` so it can be retried.
- `F03.init-success`: a valid `POST /api/init` flips the server to `ready`, and new conversations are stored under the delivered `conversations_path`.
- `F03.init-delivered-webhooks`: `webhooks` delivered at init (on a pod that booted with none) receive the new conversation's `ConversationInfo` at `{base_url}/conversations`, with the delivered headers and the delivered session key.
- `F03.init-enforces-session-keys`: after init, `/api/*` rejects a missing or wrong key with 401 and accepts the delivered session key with 200, on a pod that booted without keys.
- `F03.init-applies-env`: `env` entries delivered at init reach `os.environ` and therefore the bash subprocesses, and the delivered `bash_events_dir` receives the events.
- `F03.init-failure-restores-env`: `env` entries sent only in a failed init are taken back with it: after the successful retry bash subprocesses do not see them, while the retry's own entries are there.
- `F03.init-keys-gate-bash-socket`: after init, `/sockets/bash-events` closes with 4001 for a client without the delivered key and runs commands for one with it.
- `F03.init-opens-events-socket-and-v1`: after init, the conversation events socket that was refused while dormant opens and replays the conversation's state with the delivered key (4001 without it), and `GET /v1/models` answers 401 without a key and 200 with the delivered key as a Bearer token.
- `F03.init-web-url-root-path`: a delivered `web_url` with a path becomes the root path: prefixed URLs serve and the OpenAPI document advertises the prefix.
- `F03.init-delivered-worktree-root`: a `worktree: true` conversation on a git workspace created after init gets its worktree under the delivered `conversation_worktree_root`, not the boot root.
- `F03.init-delivered-max-runs`: a delivered `max_concurrent_runs` of 1 replaces the boot default (10): a second conversation's `/run` is 429 while another run holds the slot, and is accepted once the slot is free.
- `F03.init-delivered-cors-origins`: an origin delivered in `allow_cors_origins` must pass a CORS preflight after init, as the field promises (reproduces a real bug; see Gotchas).
- `F03.init-second-call-400`: a second `POST /api/init` after `ready` is rejected with 400 and the state is unchanged; the init key is now the delivered `secret_key`, so the dormant bootstrap key is 401.
- `F03.init-child-launcher`: after a keyless boot and key delivery at init, a real-model parent uses the authenticated internal launcher to start a child.
- `F03.init-open-without-secret`: a pod booted with neither a secret key nor session keys accepts `POST /api/init` without `X-Init-API-Key`; afterwards the first delivered session key is the init key (a keyless retry is 401, a retry with it is 400).
- `F03.init-public-keys-validation`: on a pod booted with a public key, an init body whose `auth_public_keys` repeat a `kid` or carry a private key, or that delivers `auth_public_keys: []` without session keys, is a 422 and the pod stays dormant.
- `F03.init-delivered-public-keys`: delivered `auth_public_keys` replace the boot keys: after init a JWT signed by a delivered key (its own issuer and audience) reads `/api/*`, while a token from the boot key and no credential get 401.
- `F03.init-keeps-boot-public-keys`: an init that delivers none of `auth_public_keys`, `session_api_keys` and `session_api_key_hashes` keeps the boot keys: their `api` token reads `/api/*` after init.
- `F03.init-session-keys-drop-boot-public-keys`: an init that delivers only `session_api_keys` drops the boot public keys: the delivered key reads `/api/*` and the boot key's token gets 401.
- `F03.init-delivered-key-hashes`: an init delivering `session_api_key_hashes` with a `secret_key` replaces the boot session key: afterwards the key whose hash was delivered reads `/api/*`, while the boot key, the hash string itself and no key get 401, and the delivered `secret_key` (not the boot one) is the init key.
- `F03.init-key-hash-bootstrap`: a dormant pod booted with `OH_SESSION_API_KEY_HASHES_0` and no secret key is not open: `POST /api/init` is 401 without a key, with a wrong key or with the hash string, and accepts the key whose hash is configured in `X-Init-API-Key`; the boot hash keeps authenticating `/api/*` after an init that delivers no credentials.
- `F03.init-state-not-persisted`: the init state lives in memory only, so after a restart a deferred pod is dormant again (the previously delivered key gets the dormant 503 too) and must be re-initialized.
- `F03.auth-before-gate`: retired by #5700. It asserted that a dormant pod with boot session keys answered 401 to a missing key before the 503 gate; readiness is now checked first, see `F03.gate-before-auth`.
- `F03.gate-before-auth`: when the dormant config already has session keys, readiness is checked before authentication: a missing, wrong or valid key all get the 503 dormant gate (never 401), on HTTP and on WebSockets.
- `F03.not-deferred-404`: on a non-deferred server both `/api/init` routes return 404, and `POST` still authenticates the init key before the 404.

## How to get to it (agent POV)

- Config / launch: `OH_DEFERRED_INIT=1` (`Config.deferred_init`) puts the server
  in dormant mode; `control-agent-server launch --new --deferred-init` sets it.
  A warm-pool pod normally also boots without session keys (they arrive in the
  init body), which `--no-auth` models; `--no-secret-key` additionally drops
  `OH_SECRET_KEY` (the open-init case).
- REST: `GET /api/init` (unauthenticated status poll for orchestrators) and
  `POST /api/init` (authenticated with the `X-Init-API-Key` header, whose value
  is the dormant `secret_key` = `OH_SECRET_KEY`, else the first boot session
  key; a key whose hash is in `OH_SESSION_API_KEY_HASHES_N` also passes; with
  none of these and no public keys the route is open; a JWT with the `init` scope in
  `Authorization: Bearer` also works when the pod has public keys, F02's
  `F02.jwt-init-scope`). The init body overrides a narrow
  set of `Config` fields: `session_api_keys`, `session_api_key_hashes`
  (`sha256:<64 hex>` digests; a server that predates the field answers 422
  `extra_forbidden`, the capability signal), `auth_public_keys`, `secret_key`,
  `conversations_path`, `bash_events_dir`, `conversation_worktree_root`,
  `webhooks`, `web_url`, `allow_cors_origins`, `max_concurrent_runs`, `env`,
  `telemetry`. The recipes deliver every field but `telemetry` (F32's) and
  read each one back through the behavior it controls.
- REST (gated): every other `/api/*` route answers 503 while dormant; the recipe
  probes `/api/settings`, `/api/conversations/search`,
  `/api/bash/bash_events/search`, `POST /api/bash/execute_bash_command` and the
  workspace file route `/api/conversations/{id}/workspace` (mounted on its own
  router, which carries the same `require_initialized` gate). The `/v1`
  OpenAI-compatible router and the `/app-backends` bridge carry it too; the
  recipe probes `GET /v1/models`, `POST /v1/chat/completions` and
  `GET /app-backends/{name}/{path}`.
- WebSocket: the sockets router (`/sockets/events/{id}`, `/sockets/session/{id}`,
  `/sockets/bash-events`) carries the gate as a router dependency, so a dormant
  socket is refused before `accept()`; after init the recipes drive the bash
  and events sockets to show they open and that the delivered keys gate them.
- Open while dormant: `GET /api/init`, `POST /api/init`, the status routes,
  `GET /` (the `server_info` alias), `/static` (static-files mode only), and
  `/openapi.json`, `/docs`, `/redoc`.
- REST (after init, as observers of delivered fields; the routes belong to
  their own families): `POST /api/conversations` with `worktree: true`
  (worktree root), `POST /api/conversations/{id}/run` and `/interrupt` (run
  capacity), and a CORS preflight `OPTIONS /api/settings` with an `Origin`
  (CORS allowlist); the delivered webhook's deliveries are read from an HTTP
  sink.
- TypeScript client: `InitClient.getStatus()` (`GET /api/init`) and
  `InitClient.initialize(request, {initApiKey})` (`POST /api/init`, sending
  `initApiKey` as `X-Init-API-Key`), also reachable as
  `AgentServerClient.init` and `ConversationManager.init`; driven against a
  dormant server by `F34.init-client`. The Python SDK has no method for
  `/api/init`. The usual caller is a warm-pool orchestrator.

## Driving it with control-agent-server

Preconditions:

- A fresh warm-pool run, launched dormant and without boot session keys, is
  live and exported: `control-agent-server launch --new --no-auth
  --deferred-init`. `doctor` is ok (a deferred run's `doctor` uses `/alive`,
  since `/ready` is 200 even while dormant). `$DEEPSEEK_API_KEY` is needed
  only for the child-launcher bullet; capacity checks use an `llm-stub` that
  hangs (the one way to hold a run slot on demand). `git` is needed for the
  worktree fixture.
- The following `sh` block runs first: it reads the run's dormant
  `secret_key` (the bootstrap `X-Init-API-Key`, never printed) into `$SK`,
  creates the user workspace dirs the success bullet delivers, a git
  repository for the worktree bullet (`$F03_REPO`), a stub provider whose
  every call hangs for 300 s (`$F03_HANG`) and a recording HTTP sink for the
  delivered webhook (`$F03_HOOKS`). (`api --auth init` would send the
  same header, but it sends nothing on a `--no-auth` run; see Gotchas.)
  For the public-key bullets it also writes `jwt.py` (run with the
  checkout's Python and its `joserfc`; the CLI has no verb that mints a
  JWT) under `$F03_JWT`, generates two EC P-384 keys there (`pool`, the
  key a warm pool boots with, and `srv`, the key init delivers), and writes
  three init bodies: `deliver.json` (the `srv` public key as `qa-srv`,
  audience `qa-f03-server-42`), `dup-kid.json` (two keys sharing `qa-srv`)
  and `private-key.json` (the `srv` private JWK as the public key).
  ```sh
  SK="$(cat "$AGENT_SERVER_VERIFY_RUN/private/secret_key")"
  test -n "$SK"
  mkdir -p "$AGENT_SERVER_VERIFY_RUN/fixtures/conv" "$AGENT_SERVER_VERIFY_RUN/fixtures/bash" "$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f03-workspace" "$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f03-worktrees"
  F03_REPO=$(control-agent-server fixture git-repo --name qa-f03-repo --print-path)
  test -d "$F03_REPO/.git"
  F03_HANG=$(control-agent-server fixture llm-stub --name qa-f03-hang --step hang:300 --print-path)
  F03_HOOKS=$(control-agent-server fixture http-sink --name qa-f03-hooks --print-path)
  F03_JWT="$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f03-jwt"
  mkdir -p "$F03_JWT"
  cat > "$F03_JWT/jwt.py" <<'EOF'
  # jwt.py keygen DIR NAME... | jwt.py token DIR NAME KID AUDIENCE SCOPE
  import json, sys, time
  from pathlib import Path
  from joserfc import jwk, jwt
  cmd, d = sys.argv[1], Path(sys.argv[2])
  if cmd == "keygen":
      for name in sys.argv[3:]:
          key = jwk.ECKey.generate_key("P-384")
          (d / f"{name}.private.json").write_text(json.dumps(key.as_dict(private=True)))
          (d / f"{name}.public.pem").write_bytes(key.as_pem(private=False))
      sys.exit(0)
  name, kid, aud, scope = sys.argv[3:7]
  now = int(time.time())
  claims = {"iss": "https://qa-f03-issuer.example", "aud": aud, "sub": "qa-f03", "scope": scope, "nbf": now - 5, "exp": now + 300}
  key = jwk.import_key(json.loads((d / f"{name}.private.json").read_text()))
  print(jwt.encode({"alg": "ES384", "kid": kid}, claims, key, algorithms=["ES384"]))
  EOF
  QA_F03_PYTHON="$(jq -r .checkout "$AGENT_SERVER_VERIFY_RUN/run.json")/.venv/bin/python"
  "$QA_F03_PYTHON" -I -W ignore "$F03_JWT/jwt.py" keygen "$F03_JWT" pool srv
  python3 - "$F03_JWT" <<'EOF'
  import json, sys
  d = sys.argv[1]
  def key(kid, f): return {"kid": kid, "public_key": open(f"{d}/{f}").read(), "issuer": "https://qa-f03-issuer.example", "audience": "qa-f03-server-42"}
  for name, keys in (("deliver", [key("qa-srv", "srv.public.pem")]),
                     ("dup-kid", [key("qa-srv", "srv.public.pem"), key("qa-srv", "pool.public.pem")]),
                     ("private-key", [key("qa-srv", "srv.private.json")])):
      open(f"{d}/{name}.json", "w").write(json.dumps({"auth_public_keys": keys}))
  EOF
  ```
- Bullets run top to bottom on this one run. The dormant-state bullets come
  first; `F03.init-success` is the one-way transition to `ready` and delivers
  every field the later bullets read back; the open-init bullet uses its own
  second server, as does each public-key bullet; the last three bullets each
  `restart` the run (resetting it to dormant, then adding a boot key, then
  turning deferred mode off) and say so.

- **Dormant boot (`F03.dormant-boot`).** A deferred pod is up, ready to place, and reports dormant.
  ```sh
  control-agent-server api GET /alive --auth none --expect 200 --check status eq ok
  control-agent-server api GET /ready --auth none --expect 200 --check status eq ready
  control-agent-server api GET /api/init --auth none --expect 200 \
    --check state eq dormant --check error missing --save F03.dormant-boot/status
  control-agent-server logs --grep 'Server started in deferred-init mode' --expect-min 1
  control-agent-server api GET /openapi.json --auth none --max-chars 200 --check servers missing
  control-agent-server api GET /server_info --auth none --expect 200 --check version exists
  control-agent-server api GET / --auth none --expect 200 --check version exists
  ```
  `/ready` is 200 although the conversation service is not entered, `GET
  /api/init` is `{"state":"dormant","error":null}`, `/server_info` and its
  `GET /` alias answer outside the gate, and the log carries
  `Server started in deferred-init mode; awaiting POST /api/init` (wrapped
  over two lines by the log formatter, hence the shorter pattern). The OpenAPI
  document has no `servers` yet (the before view for
  `F03.init-web-url-root-path`).
- **Dormant gate (`F03.dormant-gates-api`).** Every `/api/*` route but `/api/init` is 503 while dormant.
  ```sh
  control-agent-server api GET /api/settings --auth none --expect 503 \
    --check detail eq 'Internal Server Error' \
    --check exception contains "deferred-init state 'dormant'" --save F03.dormant-gates-api/settings
  control-agent-server api GET /api/conversations/search --auth none --expect 503 --check detail eq 'Internal Server Error'
  control-agent-server api GET /api/bash/bash_events/search --auth none --expect 503 --check exception contains 'call POST /api/init first'
  control-agent-server api POST /api/bash/execute_bash_command --auth none --json '{"command":"true"}' --expect 503 \
    --check exception contains 'call POST /api/init first'
  control-agent-server api GET /api/conversations/00000000-0000-0000-0000-0000000000f3/workspace --auth none --expect 503 \
    --check exception eq "503: server is in deferred-init state 'dormant'; call POST /api/init first" \
    --save F03.dormant-gates-api/workspace
  ```
  All five answer 503 with the gate's reason. The real 503 detail is
  rewritten by the 5xx handler, so assert on the status and on `exception`,
  which carries `server is in deferred-init state 'dormant'; call POST
  /api/init first`. The workspace file route is mounted on its own `/api`
  router (cookie auth), which carries the same gate, so it never reaches
  the missing conversation service.
- **Dormant sockets (`F03.dormant-gates-sockets`).** Every WebSocket is refused at the handshake while dormant.
  ```sh
  F03_ZERO=00000000-0000-0000-0000-0000000000f3
  control-agent-server ws listen /sockets/bash-events --auth none --duration 5 --expect-reject 403 \
    --save F03.dormant-gates-sockets/bash-events
  control-agent-server ws listen "/sockets/events/$F03_ZERO" --auth none --duration 5 --expect-reject 403 \
    --save F03.dormant-gates-sockets/events
  control-agent-server ws listen "/sockets/session/$F03_ZERO" --auth none --duration 5 --expect-reject 403
  control-agent-server api GET /api/init --auth none --check state eq dormant
  ```
  `require_initialized` raises `WebSocketException(1013)` from the sockets
  router's dependency, before `accept()`, so the ASGI server answers the
  upgrade with HTTP 403 and the socket never opens (`opened: false`); on this
  keyless pod an open socket would have taken the first frame. A 403 also
  answers an unknown socket path, so the positive control is the same events
  and bash sockets opening after init (`F03.init-keys-gate-bash-socket`,
  `F03.init-opens-events-socket-and-v1`).
- **Dormant /v1 and app backends (`F03.dormant-gates-v1`).** The OpenAI-compatible gateway and the app-backend bridge are gated too.
  ```sh
  control-agent-server api GET /v1/models --auth none --expect 503 \
    --check exception contains "deferred-init state 'dormant'" --save F03.dormant-gates-v1/models
  control-agent-server api POST /v1/chat/completions --auth none \
    --json '{"model":"qa-f03","messages":[{"role":"user","content":"hi"}]}' --expect 503 \
    --check exception contains 'call POST /api/init first'
  control-agent-server api GET /app-backends/qa-f03-app/index.html --auth none --expect 503 \
    --check exception contains 'call POST /api/init first' --save F03.dormant-gates-v1/app-backends
  ```
  All three answer 503 with the gate's reason before any key, body or
  extension lookup; on this keyless pod `/v1/models` would otherwise be an
  open 200 (the after-init view is `F03.init-opens-events-socket-and-v1`).
- **Init key auth (`F03.init-key-auth`).** The bootstrap key is required, before the body is looked at; a bad one is 401 and the state is unchanged.
  ```sh
  control-agent-server api POST /api/init --auth none --json '{}' --expect 401 --save F03.init-key-auth/no-header
  control-agent-server api POST /api/init --auth none --header 'X-Init-API-Key: qa-wrong-key' --json '{}' --expect 401
  control-agent-server api POST /api/init --auth none --header 'X-Init-API-Key: qa-wrong-key' --json '{"bogus":1}' --expect 401
  control-agent-server api GET /api/init --auth none --check state eq dormant
  ```
  All three posts are 401; the third carries a body that the right key turns
  into a 422 (next bullet), so the key is checked first. `GET /api/init` is
  still dormant. The right key's 200 is `F03.init-success`.
- **Init validation (`F03.init-validation`).** Unknown fields, out-of-range
  values and empty delivered session keys are 422; the state stays dormant.
  ```sh
  control-agent-server api POST /api/init --auth none --header "X-Init-API-Key: $SK" \
    --json '{"bogus":1}' --expect 422 --check 'detail.0.type' eq extra_forbidden --save F03.init-validation/unknown-field
  control-agent-server api POST /api/init --auth none --header "X-Init-API-Key: $SK" \
    --json '{"max_concurrent_runs":0}' --expect 422 --check 'detail.0.type' eq greater_than_equal
  control-agent-server api POST /api/init --auth none --header "X-Init-API-Key: $SK" \
    --json '{"session_api_keys":[""]}' --expect 422 \
    --check detail eq 'session_api_keys cannot contain empty keys' --save F03.init-validation/empty-session-key
  control-agent-server api GET /api/init --auth none --check state eq dormant
  ```
  `InitRequest` is `extra="forbid"`, so `bogus` is `extra_forbidden`;
  `max_concurrent_runs` has `ge=1`, so `0` fails the bound. Empty delivered
  keys are rejected before initialization (PR #5659). None changes the state.
- **Hashes need an explicit secret key (`F03.init-key-hashes-require-secret`).** Bodies that deliver a key hash without a usable `secret_key`, or a malformed hash, are refused while dormant.
  ```sh
  F03_HASH="sha256:$(printf %s qa-f03-hashed-key | sha256sum | cut -d' ' -f1)"
  control-agent-server api POST /api/init --auth none --header "X-Init-API-Key: $SK" \
    --json '{"session_api_key_hashes":["'"$F03_HASH"'"]}' --expect 422 \
    --check detail eq 'secret_key is required when session_api_key_hashes is provided' --save F03.init-key-hashes-require-secret/no-secret
  control-agent-server api POST /api/init --auth none --header "X-Init-API-Key: $SK" \
    --json '{"session_api_key_hashes":["'"$F03_HASH"'"],"secret_key":"   "}' --expect 422 \
    --check detail eq 'secret_key is required when session_api_key_hashes is provided' --save F03.init-key-hashes-require-secret/blank-secret
  control-agent-server api POST /api/init --auth none --header "X-Init-API-Key: $SK" \
    --json '{"session_api_key_hashes":["sha256:abc"],"secret_key":"qa-f03-hash-secret"}' --expect 422 \
    --check 'detail.0.loc.1' eq session_api_key_hashes --check 'detail.0.msg' contains "must look like 'sha256:<64 hex characters>'" \
    --save F03.init-key-hashes-require-secret/malformed
  control-agent-server api POST /api/init --auth none --header "X-Init-API-Key: $SK" \
    --json '{"session_api_key_hashes":[""],"secret_key":"qa-f03-hash-secret"}' --expect 422 --check 'detail.0.loc.1' eq session_api_key_hashes
  control-agent-server api GET /api/init --auth none --check state eq dormant --check error missing
  control-agent-server api GET /api/settings --auth none --expect 503
  ```
  Without `secret_key`, and with a whitespace-only one, the hash body is 422
  `secret_key is required when session_api_key_hashes is provided`, although
  the pod booted with a `secret_key` of its own: a digest never stands in
  for an encryption key, and the boot key is not kept. `sha256:abc` and an
  empty entry fail the field's validator (`session API key hashes must look
  like 'sha256:<64 hex characters>'`). The pod is still dormant with no
  recorded error, so the orchestrator can retry; the accepted form is
  `F03.init-delivered-key-hashes`.
- **Input redaction (`F03.init-redacts-secret-input`).** A 422 echo redacts secret-bearing keys.
  ```sh
  RAW_REDACTED="$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f03-422-redacted.json"
  control-agent-server api POST /api/init --auth none --header "X-Init-API-Key: $SK" \
    --json '{"webhooks":[{"headers":{"Authorization":"Bearer QA-SENTINEL-7788"}}]}' \
    --expect 422 --check 'detail.0.loc.3' eq base_url --check 'detail.0.input.headers.Authorization' eq '<redacted>' \
    --raw-out "$RAW_REDACTED" --save F03.init-redacts-secret-input/redacted
  test -s "$RAW_REDACTED"
  if grep -q 'QA-SENTINEL-7788' "$RAW_REDACTED"; then false; fi
  control-agent-server api GET /api/init --auth none --check state eq dormant
  ```
  The webhook is missing its required `base_url`, so the 422 echoes the webhook
  object as `input`; the validation handler runs it through `sanitize_dict`, so
  the `Authorization` value comes back `<redacted>` and the sentinel is nowhere
  in the raw response bytes.
- **Failure rollback (`F03.init-failure-rollback`).** A failing init returns 500 and returns to dormant with the error recorded.
  ```sh
  control-agent-server api POST /api/init --auth none --header "X-Init-API-Key: $SK" \
    --json '{"conversations_path":"/proc/oh-cannot-create-f03","env":{"QA_F03_FAILED_ONLY":"qa-failed-attempt"}}' --expect 500 \
    --check exception contains oh-cannot-create-f03 --save F03.init-failure-rollback/failure
  control-agent-server api GET /api/init --auth none --check state eq dormant --check error contains oh-cannot-create-f03
  control-agent-server api GET /api/settings --auth none --expect 503
  ```
  The unwritable path makes the conversation service fail to enter; the handler
  rolls the state back to `dormant`, keeps the gate closed, and stores
  `<ExceptionType>: <message>` under `error` (on Linux
  `FileNotFoundError: [Errno 2] ... '/proc/oh-cannot-create-f03'`), so an
  orchestrator can retry. The body also carries an `env` entry that no later
  init sends (`F03.init-failure-restores-env` reads it back). The successful
  retry is the next bullet.
- **Successful init (`F03.init-success`).** A valid body flips the pod to `ready`; conversations land in the delivered directory. The body delivers every field the later bullets read back.
  ```sh
  BODY="$(python3 -c "import json,os,sys;r=os.environ['AGENT_SERVER_VERIFY_RUN']+'/fixtures/';print(json.dumps({'session_api_keys':['qa-user-key'],'secret_key':'qa-f03-delivered-secret','conversations_path':r+'conv','bash_events_dir':r+'bash','conversation_worktree_root':r+'qa-f03-worktrees','webhooks':[{'base_url':sys.argv[1],'headers':{'X-QA-F03':'delivered-hook'},'flush_delay':1}],'web_url':'http://qa-f03.invalid/rt/qa-f03','allow_cors_origins':['https://qa-f03.example'],'max_concurrent_runs':1,'env':{'PROBE_VAR':'qa-hello'}}))" "$F03_HOOKS")"
  control-agent-server api POST /api/init --auth none --header "X-Init-API-Key: $SK" \
    --json "$BODY" --expect 200 --check state eq ready --check error missing --save F03.init-success/post
  control-agent-server api GET /api/init --auth none --check state eq ready --check error missing --save F03.init-success/ready
  CONV_BODY="$(python3 -c "import json,os;print(json.dumps({'agent_settings':{'agent_kind':'openhands','llm':{'model':'openai/qa-placeholder','api_key':'qa-placeholder','base_url':'http://127.0.0.1:9/v1','num_retries':0},'tools':[]},'workspace':{'kind':'LocalWorkspace','working_dir':os.environ['AGENT_SERVER_VERIFY_RUN']+'/fixtures/qa-f03-workspace'},'autotitle':False}))")"
  F03_CID=$(control-agent-server api POST /api/conversations --auth none --header 'X-Session-API-Key: qa-user-key' --json "$CONV_BODY" --expect 2xx --field id)
  control-agent-server api GET "/api/conversations/$F03_CID" --auth none --header 'X-Session-API-Key: qa-user-key' --expect 200 --check id eq "$F03_CID"
  test -d "$AGENT_SERVER_VERIFY_RUN/fixtures/conv/$(echo "$F03_CID" | tr -d -)"
  test ! -e "$AGENT_SERVER_VERIFY_RUN/server/workspace/conversations/$(echo "$F03_CID" | tr -d -)"
  ```
  The post returns `{"state":"ready","error":null}` and the status poll
  agrees. A conversation created with the delivered key (a placeholder model
  that is never called) is stored under the delivered `conversations_path`, as
  `<id without dashes>/`, and not under the boot path
  (`server/workspace/conversations`).
- **Delivered webhooks (`F03.init-delivered-webhooks`).** The init body carried one webhook, `$F03_HOOKS` with header `X-QA-F03: delivered-hook`; the boot config has none.

  Requires: `F03.init-success`
  ```sh
  if grep -q webhooks "$AGENT_SERVER_VERIFY_RUN/private/config.json"; then false; fi
  control-agent-server sink read --name qa-f03-hooks --path /conversations --contains "\"id\": \"$F03_CID\"" --expect-min 1 --wait 15 \
    --save F03.init-delivered-webhooks/conversation-created
  control-agent-server sink read --name qa-f03-hooks --path /conversations --contains '"X-QA-F03": "delivered-hook"' --expect-min 1
  control-agent-server sink read --name qa-f03-hooks --path /conversations --contains '"X-Session-API-Key": "qa-user-key"' --expect-min 1
  ```
  Creating `$F03_CID` in the previous bullet posted its `ConversationInfo` to
  the delivered `{base_url}/conversations`, carrying the delivered header and
  the delivered session key (`X-Session-API-Key: qa-user-key`): the new
  conversation service was built from the merged config.
- **Delivered keys are enforced (`F03.init-enforces-session-keys`).** The pod booted without keys; init added them.
  ```sh
  control-agent-server api GET /api/settings --auth none --expect 401 --save F03.init-enforces-session-keys/no-key
  control-agent-server api GET /api/settings --auth none --header 'X-Session-API-Key: qa-wrong-key' --expect 401
  control-agent-server api GET /api/settings --auth none --header 'X-Session-API-Key: qa-user-key' --expect 200
  ```
  `/api/settings` without a key or with a wrong one is now 401 (it was 503
  while dormant and would have been open on this no-auth pod before init); the
  delivered `qa-user-key` is accepted.
- **Init env reaches bash (`F03.init-applies-env`).** `env` entries are set before the services boot, so subprocesses see them, and the delivered `bash_events_dir` is used.
  ```sh
  control-agent-server api POST /api/bash/execute_bash_command --auth none --header 'X-Session-API-Key: qa-user-key' \
    --json '{"command":"echo PROBE=$PROBE_VAR"}' --expect 200 --check stdout contains 'PROBE=qa-hello' --save F03.init-applies-env/env
  test -n "$(ls -A "$AGENT_SERVER_VERIFY_RUN/fixtures/bash")"
  ```
  The command prints `PROBE=qa-hello` (the init-delivered env), and the
  delivered bash-events directory now holds the command and output events.
- **A failed init takes its env back (`F03.init-failure-restores-env`).** The failed attempt carried `QA_F03_FAILED_ONLY`; the successful one carried only `PROBE_VAR`.

  Requires: `F03.init-failure-rollback`, `F03.init-success`
  ```sh
  control-agent-server api POST /api/bash/execute_bash_command --auth none --header 'X-Session-API-Key: qa-user-key' \
    --json '{"command":"echo \"PROBE=$PROBE_VAR FAILED_ONLY=[${QA_F03_FAILED_ONLY-unset}]\""}' --expect 200 \
    --check stdout contains 'PROBE=qa-hello' --check stdout contains 'FAILED_ONLY=[unset]' --save F03.init-failure-restores-env/env
  ```
  One command prints both: `PROBE=qa-hello`, the entry of the successful
  init (the positive control), and `FAILED_ONLY=[unset]`, because the failed
  attempt's entry was removed from the server's environment when that attempt
  was rolled back.
- **Delivered keys gate the bash socket (`F03.init-keys-gate-bash-socket`).** After init the socket authenticates with the delivered keys.
  ```sh
  SOCK_PROBE="$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f03-ws-after-init.txt"
  rm -f "$SOCK_PROBE"
  control-agent-server ws listen /sockets/bash-events --auth none \
    --send "{\"command\": \"echo no-key > $SOCK_PROBE\"}" --duration 5 --expect-close 4001 --save F03.init-keys-gate-bash-socket/no-key
  test ! -f "$SOCK_PROBE"
  control-agent-server ws listen /sockets/bash-events --auth key --key qa-user-key \
    --send "{\"command\": \"echo with-key > $SOCK_PROBE\"}" --until-kind BashOutput --until exit_code=0 --duration 20 \
    --expect-kind BashCommand --save F03.init-keys-gate-bash-socket/with-key
  grep -qx with-key "$SOCK_PROBE"
  ```
  Without a key the command frame is taken as a failed first-frame auth and
  the socket closes with 4001 before anything runs; with `qa-user-key` the
  same kind of frame produces `BashCommand` and `BashOutput` (`exit_code` 0)
  and writes the file. The same socket was refused at the handshake while
  dormant (`F03.dormant-gates-sockets`).
- **Events socket and /v1 open after init (`F03.init-opens-events-socket-and-v1`).** The positive control for the dormant socket and `/v1` gates.
  Requires: `F03.init-success`
  ```sh
  control-agent-server ws listen "/sockets/events/$F03_CID" --auth key --key qa-user-key --query resend_mode=all \
    --until-kind ConversationStateUpdateEvent --duration 15 --expect-kind ConversationStateUpdateEvent \
    --save F03.init-opens-events-socket-and-v1/events-socket
  control-agent-server ws listen "/sockets/events/$F03_CID" --auth none \
    --send '{"role":"user","content":[{"type":"text","text":"hi"}],"run":false}' --duration 5 --expect-close 4001
  control-agent-server api GET /v1/models --auth none --expect 401
  control-agent-server api GET /v1/models --auth none --header 'Authorization: Bearer qa-user-key' --expect 200 \
    --check object eq list --save F03.init-opens-events-socket-and-v1/models
  ```
  With the delivered key the events socket for `$F03_CID` opens and replays
  its `ConversationStateUpdateEvent`; without a key the first frame is taken
  as a failed auth and the socket closes with 4001 (no longer a handshake
  403). `/v1/models` is now behind the delivered keys: 401 without one, and
  `{"object": "list", ...}` for the delivered key sent the OpenAI way.
- **Delivered web URL sets the root path (`F03.init-web-url-root-path`).** The init body carried `web_url` `http://qa-f03.invalid/rt/qa-f03`.
  ```sh
  PREFIX=/rt/qa-f03
  control-agent-server api GET "$PREFIX/alive" --auth none --expect 200 --check status eq ok --save F03.init-web-url-root-path/prefixed-alive
  control-agent-server api GET "$PREFIX/api/settings" --auth none --header 'X-Session-API-Key: qa-user-key' --expect 200
  OTHER_PREFIX=/rt/qa-other
  control-agent-server api GET "$OTHER_PREFIX/alive" --auth none --expect 404
  control-agent-server api GET /openapi.json --auth none --max-chars 200 --check servers.0.url eq /rt/qa-f03
  control-agent-server api GET /alive --auth none --expect 200
  ```
  Only the URL's path matters (the host is never contacted): `/rt/qa-f03/...`
  serves the app, another prefix is 404, unprefixed paths keep working, and
  the OpenAPI document now lists `servers: [{"url": "/rt/qa-f03"}]` (it had no
  `servers` while dormant). The prefixed paths go through `$PREFIX` because
  `map check` validates literal paths against the unprefixed route table.
- **Delivered worktree root (`F03.init-delivered-worktree-root`).** The init body carried `conversation_worktree_root` `<run>/fixtures/qa-f03-worktrees`; the boot config points at `<run>/worktrees`.
  ```sh
  grep -qF "\"conversation_worktree_root\": \"$AGENT_SERVER_VERIFY_RUN/worktrees\"" "$AGENT_SERVER_VERIFY_RUN/private/config.json"
  WT_BODY="$(python3 -c "import json,sys;print(json.dumps({'agent_settings':{'agent_kind':'openhands','llm':{'model':'openai/qa-placeholder','api_key':'qa-placeholder','base_url':'http://127.0.0.1:9/v1','num_retries':0},'tools':[]},'workspace':{'kind':'LocalWorkspace','working_dir':sys.argv[1]},'worktree':True,'autotitle':False}))" "$F03_REPO")"
  WT_CID=$(control-agent-server api POST /api/conversations --auth none --header 'X-Session-API-Key: qa-user-key' --json "$WT_BODY" --expect 2xx --field id)
  WT_DIR="$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f03-worktrees/$WT_CID/qa-f03-repo"
  control-agent-server api GET "/api/conversations/$WT_CID" --auth none --header 'X-Session-API-Key: qa-user-key' --expect 200 \
    --check workspace.working_dir eq "$WT_DIR" --save F03.init-delivered-worktree-root/get
  test "$(git -C "$WT_DIR" rev-parse --abbrev-ref HEAD)" = "openhands/$WT_CID"
  git -C "$F03_REPO" worktree list | grep -qF "$WT_DIR"
  test -z "$(ls -A "$AGENT_SERVER_VERIFY_RUN/worktrees" 2>/dev/null)"
  ```
  The conversation's workspace is
  `<delivered root>/<conversation id>/qa-f03-repo`, a real worktree of the
  fixture repository on branch `openhands/<conversation id>`, and the boot
  root stays empty. No model is called.
- **Delivered run capacity (`F03.init-delivered-max-runs`).** The init body carried `max_concurrent_runs` 1; the boot config does not set it, so it would be the default 10. `$F03_HOLD` holds the one slot on a model call that hangs while `$F03_WAITER` asks to run.
  ```sh
  if grep -q max_concurrent_runs "$AGENT_SERVER_VERIFY_RUN/private/config.json"; then false; fi
  HANG_BODY="$(python3 -c "import json,os,sys;print(json.dumps({'agent_settings':{'agent_kind':'openhands','llm':{'model':'openai/qa-stub','api_key':'qa-stub-key','base_url':sys.argv[1]+'/v1','num_retries':0},'tools':[]},'workspace':{'kind':'LocalWorkspace','working_dir':os.environ['AGENT_SERVER_VERIFY_RUN']+'/fixtures/qa-f03-workspace'},'autotitle':False}))" "$F03_HANG")"
  F03_HOLD=$(control-agent-server api POST /api/conversations --auth none --header 'X-Session-API-Key: qa-user-key' --json "$HANG_BODY" --expect 2xx --field id)
  F03_WAITER=$(control-agent-server api POST /api/conversations --auth none --header 'X-Session-API-Key: qa-user-key' --json "$HANG_BODY" --expect 2xx --field id)
  control-agent-server api POST "/api/conversations/$F03_HOLD/events" --auth none --header 'X-Session-API-Key: qa-user-key' \
    --json '{"role":"user","content":[{"type":"text","text":"hi"}],"run":false}' --expect 200
  control-agent-server api POST "/api/conversations/$F03_WAITER/events" --auth none --header 'X-Session-API-Key: qa-user-key' \
    --json '{"role":"user","content":[{"type":"text","text":"hi"}],"run":false}' --expect 200
  control-agent-server api POST "/api/conversations/$F03_HOLD/run" --auth none --header 'X-Session-API-Key: qa-user-key' --expect 200 --check success eq true
  control-agent-server api GET "/api/conversations/$F03_HOLD" --auth none --header 'X-Session-API-Key: qa-user-key' --check execution_status eq running --until-ok 30
  control-agent-server api POST "/api/conversations/$F03_WAITER/run" --auth none --header 'X-Session-API-Key: qa-user-key' --expect 429 \
    --check detail eq 'Conversation run limit reached. Retry the request later.' --save F03.init-delivered-max-runs/run-429
  control-agent-server api GET "/api/conversations/$F03_WAITER" --auth none --header 'X-Session-API-Key: qa-user-key' --check execution_status eq idle
  control-agent-server api GET /api/conversations/count --auth none --header 'X-Session-API-Key: qa-user-key' --query status=running --check . eq 1
  control-agent-server api POST "/api/conversations/$F03_HOLD/interrupt" --auth none --header 'X-Session-API-Key: qa-user-key' --expect 200 --check success eq true
  control-agent-server api POST "/api/conversations/$F03_WAITER/run" --auth none --header 'X-Session-API-Key: qa-user-key' --expect 200 \
    --check success eq true --until-ok 30 --save F03.init-delivered-max-runs/run-after-release
  control-agent-server api GET "/api/conversations/$F03_WAITER" --auth none --header 'X-Session-API-Key: qa-user-key' --check execution_status eq running --until-ok 30
  control-agent-server api POST "/api/conversations/$F03_WAITER/interrupt" --auth none --header 'X-Session-API-Key: qa-user-key' --expect 200 --check success eq true
  control-agent-server api GET /api/conversations/count --auth none --header 'X-Session-API-Key: qa-user-key' --query status=running --check . eq 0 --until-ok 30
  ```
  With one conversation running, the second `/run` is 429 `Conversation run
  limit reached...` and leaves it `idle`; the default limit of 10 would have
  accepted it. Once the holder is interrupted the same `/run` is accepted
  (the positive control), and the bullet interrupts it again so no run is
  left. Both conversations are created before either runs, because a create
  also reserves a slot while it initializes.
- **Delivered CORS origins (`F03.init-delivered-cors-origins`), known bug.** The init body carried `allow_cors_origins` `["https://qa-f03.example"]`, documented as "CORS origins to add to the existing localhost allowlist". Today the preflight from that origin is refused, so this is an expected failure.
  ```sh
  control-agent-server api OPTIONS /api/settings --auth none --header 'Origin: http://localhost:3000' --header 'Access-Control-Request-Method: GET' \
    --expect 200 --check-header access-control-allow-origin eq http://localhost:3000
  control-agent-server api OPTIONS /api/settings --auth none --header 'Origin: https://qa-f03-other.example' --header 'Access-Control-Request-Method: GET' \
    --expect 400 --check-header access-control-allow-origin missing
  control-agent-server api OPTIONS /api/settings --auth none --header 'Origin: https://qa-f03.example' --header 'Access-Control-Request-Method: GET' --expect 200 --check-header access-control-allow-origin eq https://qa-f03.example --save F03.init-delivered-cors-origins/preflight  # bug: status eq 400 && response.body contains 'Disallowed CORS origin'
  ```
  The localhost preflight is allowed (the always-on allowlist, positive
  control) and an origin nobody delivered is refused with 400 (the
  middleware discriminates). The delivered origin should be echoed in
  `access-control-allow-origin` with 200; today it gets the same 400
  `Disallowed CORS origin` as the undelivered one, because `CORSDispatcher`
  copied the boot config's `allow_cors_origins` when the app was built.
- **Second init is 400 (`F03.init-second-call-400`).** Init is one-shot, and the delivered `secret_key` is now the init key.
  ```sh
  control-agent-server api POST /api/init --auth none --header "X-Init-API-Key: $SK" --json '{}' --expect 401 --save F03.init-second-call-400/old-key
  control-agent-server api POST /api/init --auth none --header 'X-Init-API-Key: qa-f03-delivered-secret' \
    --json '{}' --expect 400 --check detail contains 'already in state: ready' --save F03.init-second-call-400/already-ready
  control-agent-server api GET /api/init --auth none --check state eq ready
  ```
  `check_init_api_key` reads the merged config, so the dormant bootstrap key
  `$SK` is now 401, and the delivered `qa-f03-delivered-secret` reaches the
  one-shot 400 `server already in state: ready`; the state is unchanged.
- **Open init without a secret (`F03.init-open-without-secret`).** A second, keyless and secretless dormant server, stopped at the end of the bullet.
  ```sh
  OPEN=$(control-agent-server launch --new --no-auth --no-secret-key --deferred-init --name f03-open --print-run)
  trap 'control-agent-server stop --run "$OPEN" >/dev/null' EXIT
  control-agent-server api GET /api/init --run "$OPEN" --auth none --expect 200 --check state eq dormant
  control-agent-server api POST /api/init --run "$OPEN" --auth none --json '{"session_api_keys":["qa-open-key"],"secret_key":""}' \
    --expect 200 --check state eq ready --save F03.init-open-without-secret/open
  control-agent-server api GET /api/settings --run "$OPEN" --auth none --expect 401
  control-agent-server api GET /api/settings --run "$OPEN" --auth none --header 'X-Session-API-Key: qa-open-key' --expect 200
  control-agent-server api POST /api/init --run "$OPEN" --auth none --json '{}' --expect 401
  control-agent-server api POST /api/init --run "$OPEN" --auth none --header 'X-Init-API-Key: qa-open-key' --json '{}' \
    --expect 400 --check detail contains 'already in state: ready' --save F03.init-open-without-secret/retry
  control-agent-server stop --run "$OPEN"
  ```
  With no `secret_key` (`check_init_api_key`: "No key configured → endpoint is
  open. Acceptable for dev."), the first post needs no header and applies the
  delivered key. The explicitly empty `secret_key` is normalized, so the
  merged config's `secret_key` falls back to `qa-open-key`, so a keyless retry is now 401 and a
  retry with `qa-open-key` reaches the one-shot 400.
- **Delivered public keys are validated (`F03.init-public-keys-validation`).** A second dormant pod booted with the pool key (`kid` `qa-pool`, audience `qa-f03-pool`, scopes `api` and `init`), initialized with an `init`-scope pool token as an orchestrator would; stopped at the end of the bullet.
  ```sh
  POOL=$(control-agent-server launch --new --no-auth --deferred-init --name f03-pool-check --env OH_AUTH_PUBLIC_KEYS_0_KID=qa-pool \
    --env "OH_AUTH_PUBLIC_KEYS_0_PUBLIC_KEY=$(cat "$F03_JWT/pool.public.pem")" --env OH_AUTH_PUBLIC_KEYS_0_ISSUER=https://qa-f03-issuer.example \
    --env OH_AUTH_PUBLIC_KEYS_0_AUDIENCE=qa-f03-pool --env OH_AUTH_PUBLIC_KEYS_0_SCOPES_0=api --env OH_AUTH_PUBLIC_KEYS_0_SCOPES_1=init --print-run)
  trap 'control-agent-server stop --run "$POOL" >/dev/null' EXIT
  INIT_TOK=$("$QA_F03_PYTHON" -I -W ignore "$F03_JWT/jwt.py" token "$F03_JWT" pool qa-pool qa-f03-pool init)
  control-agent-server api POST /api/init --run "$POOL" --auth none --header "Authorization: Bearer $INIT_TOK" --json-file "$F03_JWT/dup-kid.json" \
    --expect 422 --check detail.0.msg contains 'unique kid values' --save F03.init-public-keys-validation/duplicate-kid
  control-agent-server api POST /api/init --run "$POOL" --auth none --header "Authorization: Bearer $INIT_TOK" --json-file "$F03_JWT/private-key.json" \
    --expect 422 --check detail.0.msg contains 'must not contain private key material' --save F03.init-public-keys-validation/private-key
  control-agent-server api POST /api/init --run "$POOL" --auth none --header "Authorization: Bearer $INIT_TOK" --json '{"auth_public_keys":[]}' \
    --expect 422 --check detail contains 'without any credential' --save F03.init-public-keys-validation/empty-keys
  control-agent-server api GET /api/init --run "$POOL" --auth none --check state eq dormant --check error missing
  control-agent-server api GET /api/conversations/count --run "$POOL" --auth none --expect 503
  control-agent-server stop --run "$POOL"
  unset INIT_TOK
  ```
  Each body is refused with 422 before anything is built: a repeated `kid`
  (`auth_public_keys must have unique kid values`), a private JWK in
  `public_key` (`auth public key must not contain private key material`),
  and an empty list with no session keys, which would leave the pod with no
  credential (`init would drop the dormant server's public keys and leave it
  without any credential`). The pod is still dormant with no recorded error,
  and the gate still answers 503.
- **Delivered public keys replace the boot keys (`F03.init-delivered-public-keys`).** Another pool pod, initialized with `deliver.json`; stopped at the end of the bullet.
  ```sh
  POOL=$(control-agent-server launch --new --no-auth --deferred-init --name f03-pool-deliver --env OH_AUTH_PUBLIC_KEYS_0_KID=qa-pool \
    --env "OH_AUTH_PUBLIC_KEYS_0_PUBLIC_KEY=$(cat "$F03_JWT/pool.public.pem")" --env OH_AUTH_PUBLIC_KEYS_0_ISSUER=https://qa-f03-issuer.example \
    --env OH_AUTH_PUBLIC_KEYS_0_AUDIENCE=qa-f03-pool --env OH_AUTH_PUBLIC_KEYS_0_SCOPES_0=api --env OH_AUTH_PUBLIC_KEYS_0_SCOPES_1=init --print-run)
  trap 'control-agent-server stop --run "$POOL" >/dev/null' EXIT
  INIT_TOK=$("$QA_F03_PYTHON" -I -W ignore "$F03_JWT/jwt.py" token "$F03_JWT" pool qa-pool qa-f03-pool init)
  POOL_TOK=$("$QA_F03_PYTHON" -I -W ignore "$F03_JWT/jwt.py" token "$F03_JWT" pool qa-pool qa-f03-pool api)
  SRV_TOK=$("$QA_F03_PYTHON" -I -W ignore "$F03_JWT/jwt.py" token "$F03_JWT" srv qa-srv qa-f03-server-42 api)
  control-agent-server api POST /api/init --run "$POOL" --auth none --header "Authorization: Bearer $INIT_TOK" --json-file "$F03_JWT/deliver.json" \
    --expect 200 --check state eq ready --save F03.init-delivered-public-keys/init
  control-agent-server api GET /api/conversations/count --run "$POOL" --auth none --header "Authorization: Bearer $SRV_TOK" --expect 200 \
    --save F03.init-delivered-public-keys/delivered-token
  control-agent-server api GET /api/conversations/count --run "$POOL" --auth none --header "Authorization: Bearer $POOL_TOK" --expect 401 \
    --save F03.init-delivered-public-keys/boot-token
  control-agent-server api GET /api/conversations/count --run "$POOL" --auth none --expect 401
  control-agent-server stop --run "$POOL"
  unset INIT_TOK POOL_TOK SRV_TOK
  ```
  The init succeeds, a token signed by the delivered `qa-srv` key for its
  own audience `qa-f03-server-42` reads the API, and an `api` token from the
  boot key, which the pool could use on any of its pods, is now 401, as is
  no credential.
- **No delivered keys keeps the boot keys (`F03.init-keeps-boot-public-keys`).** A third pool pod, initialized with an empty body; stopped at the end of the bullet.
  ```sh
  POOL=$(control-agent-server launch --new --no-auth --deferred-init --name f03-pool-keep --env OH_AUTH_PUBLIC_KEYS_0_KID=qa-pool \
    --env "OH_AUTH_PUBLIC_KEYS_0_PUBLIC_KEY=$(cat "$F03_JWT/pool.public.pem")" --env OH_AUTH_PUBLIC_KEYS_0_ISSUER=https://qa-f03-issuer.example \
    --env OH_AUTH_PUBLIC_KEYS_0_AUDIENCE=qa-f03-pool --env OH_AUTH_PUBLIC_KEYS_0_SCOPES_0=api --env OH_AUTH_PUBLIC_KEYS_0_SCOPES_1=init --print-run)
  trap 'control-agent-server stop --run "$POOL" >/dev/null' EXIT
  INIT_TOK=$("$QA_F03_PYTHON" -I -W ignore "$F03_JWT/jwt.py" token "$F03_JWT" pool qa-pool qa-f03-pool init)
  POOL_TOK=$("$QA_F03_PYTHON" -I -W ignore "$F03_JWT/jwt.py" token "$F03_JWT" pool qa-pool qa-f03-pool api)
  SRV_TOK=$("$QA_F03_PYTHON" -I -W ignore "$F03_JWT/jwt.py" token "$F03_JWT" srv qa-srv qa-f03-server-42 api)
  control-agent-server api POST /api/init --run "$POOL" --auth none --header "Authorization: Bearer $INIT_TOK" --json '{}' --expect 200 --check state eq ready
  control-agent-server api GET /api/conversations/count --run "$POOL" --auth none --header "Authorization: Bearer $POOL_TOK" --expect 200 \
    --save F03.init-keeps-boot-public-keys/boot-token
  control-agent-server api GET /api/conversations/count --run "$POOL" --auth none --header "Authorization: Bearer $SRV_TOK" --expect 401
  control-agent-server api GET /api/conversations/count --run "$POOL" --auth none --expect 401
  control-agent-server stop --run "$POOL"
  unset INIT_TOK POOL_TOK SRV_TOK
  ```
  With neither `auth_public_keys` nor `session_api_keys` in the body, the
  boot key still verifies `api` tokens after init; a key the pod was never
  given (`qa-srv`) does not, and no credential is 401.
- **Delivered session keys drop the boot keys (`F03.init-session-keys-drop-boot-public-keys`).** A fourth pool pod, initialized with only a session key; stopped at the end of the bullet.
  ```sh
  POOL=$(control-agent-server launch --new --no-auth --deferred-init --name f03-pool-session --env OH_AUTH_PUBLIC_KEYS_0_KID=qa-pool \
    --env "OH_AUTH_PUBLIC_KEYS_0_PUBLIC_KEY=$(cat "$F03_JWT/pool.public.pem")" --env OH_AUTH_PUBLIC_KEYS_0_ISSUER=https://qa-f03-issuer.example \
    --env OH_AUTH_PUBLIC_KEYS_0_AUDIENCE=qa-f03-pool --env OH_AUTH_PUBLIC_KEYS_0_SCOPES_0=api --env OH_AUTH_PUBLIC_KEYS_0_SCOPES_1=init --print-run)
  trap 'control-agent-server stop --run "$POOL" >/dev/null' EXIT
  INIT_TOK=$("$QA_F03_PYTHON" -I -W ignore "$F03_JWT/jwt.py" token "$F03_JWT" pool qa-pool qa-f03-pool init)
  POOL_TOK=$("$QA_F03_PYTHON" -I -W ignore "$F03_JWT/jwt.py" token "$F03_JWT" pool qa-pool qa-f03-pool api)
  control-agent-server api POST /api/init --run "$POOL" --auth none --header "Authorization: Bearer $INIT_TOK" \
    --json '{"session_api_keys":["qa-f03-pool-session-key"]}' --expect 200 --check state eq ready
  control-agent-server api GET /api/conversations/count --run "$POOL" --auth none --header 'X-Session-API-Key: qa-f03-pool-session-key' --expect 200
  control-agent-server api GET /api/conversations/count --run "$POOL" --auth none --header "Authorization: Bearer $POOL_TOK" --expect 401 \
    --save F03.init-session-keys-drop-boot-public-keys/boot-token
  control-agent-server stop --run "$POOL"
  unset INIT_TOK POOL_TOK
  ```
  The delivered session key reads the API and the boot key's `api` token is
  401: delivering session keys alone also drops the pool's public keys.
- **Child launcher after init (`F03.init-child-launcher`).** A separate pod
  boots without session keys, receives one at init, and uses it internally
  when a real model calls the explicitly attached child-launch tool.
  ```sh
  CHILD_RUN=$(control-agent-server launch --new --no-auth --no-secret-key --deferred-init --name f03-child --print-run)
  trap 'control-agent-server stop --run "$CHILD_RUN" >/dev/null' EXIT
  control-agent-server doctor --run "$CHILD_RUN"
  control-agent-server api POST /api/init --run "$CHILD_RUN" --auth none \
    --json '{"session_api_keys":["qa-f03-child-key"],"max_concurrent_runs":2}' \
    --expect 200 --check state eq ready --save F03.init-child-launcher/init
  control-agent-server api GET /api/settings --run "$CHILD_RUN" --auth none --expect 401
  CHILD_BODY=$(python3 - "$CHILD_RUN" <<'PY'
  import json, os, sys
  print(json.dumps({
      "agent": {"llm": {"model": "deepseek/deepseek-flash", "api_key": os.environ["DEEPSEEK_API_KEY"]},
                "tools": [{"name": "start_child_conversation"}]},
      "workspace": {"working_dir": sys.argv[1] + "/fixtures/child-workspace"},
      "autotitle": False, "max_iterations": 5,
      "initial_message": {"role": "user", "content": [{"type": "text", "text":
          'Call start_child_conversation exactly once with these arguments: {"title": "QA_F03_CHILD", "isolation": "shared", "task": "Reply with the single word ok. Do not use tools or create any child conversations."}. After the call returns, finish without any more tool calls.'}]},
  }))
  PY
  )
  mkdir -p "$CHILD_RUN/fixtures/child-workspace"
  DPARENT=$(control-agent-server api POST /api/conversations --run "$CHILD_RUN" --auth none \
    --header 'X-Session-API-Key: qa-f03-child-key' --json "$CHILD_BODY" --expect 201 --field id)
  for attempt in $(seq 1 120); do
    DSTATUS=$(control-agent-server api GET "/api/conversations/$DPARENT" --run "$CHILD_RUN" --auth none \
      --header 'X-Session-API-Key: qa-f03-child-key' --field execution_status)
    [ "$DSTATUS" = finished ] && break
    [ "$DSTATUS" != error ]
    sleep 2
  done
  test "$DSTATUS" = finished
  DOBS=$(control-agent-server api GET "/api/conversations/$DPARENT/events/search" --run "$CHILD_RUN" --auth none \
    --header 'X-Session-API-Key: qa-f03-child-key' --query kind=ObservationEvent \
    --check items contains StartChildConversationObservation --save F03.init-child-launcher/observation --field items)
  DCHILD=$(jq -er --arg parent "$DPARENT" '[.[] | select(.tool_name == "start_child_conversation")] |
    select(length == 1) | .[0].observation |
    select(.is_error == false and .parent_conversation_id == $parent and .isolation == "shared") |
    .conversation_id' <<< "$DOBS")
  for attempt in $(seq 1 120); do
    DSTATUS=$(control-agent-server api GET "/api/conversations/$DCHILD" --run "$CHILD_RUN" --auth none \
      --header 'X-Session-API-Key: qa-f03-child-key' --field execution_status)
    [ "$DSTATUS" = finished ] && break
    [ "$DSTATUS" != error ]
    sleep 2
  done
  control-agent-server api GET "/api/conversations/$DCHILD" --run "$CHILD_RUN" --auth none \
    --header 'X-Session-API-Key: qa-f03-child-key' --check execution_status eq finished \
    --check parent_conversation_id eq "$DPARENT" --check title eq QA_F03_CHILD \
    --save F03.init-child-launcher/child
  control-agent-server api GET "/api/conversations/$DPARENT" --run "$CHILD_RUN" --auth none \
    --header 'X-Session-API-Key: qa-f03-child-key' --check sub_conversation_ids contains "$DCHILD"
  control-agent-server stop --run "$CHILD_RUN"
  ```
  The child tool's observation and catalog link prove that the internal
  launcher received the init-delivered session key. A server that exported
  only its empty boot credential would reject that internal request with 401.
- **Delivered key hashes (`F03.init-delivered-key-hashes`).** A second dormant pod booted the usual way, with a plaintext session key and a secret key, initialized with only the hash of `qa-f03-hashed-key` and a new `secret_key`; stopped at the end of the bullet.
  ```sh
  HPOD=$(control-agent-server launch --new --deferred-init --name f03-hash-deliver --print-run)
  trap 'control-agent-server stop --run "$HPOD" >/dev/null' EXIT
  HPOD_SK="$(cat "$HPOD/private/secret_key")"
  HHASH="sha256:$(printf %s qa-f03-hashed-key | sha256sum | cut -d' ' -f1)"
  control-agent-server api POST /api/init --run "$HPOD" --auth none --header "X-Init-API-Key: $HPOD_SK" \
    --json '{"session_api_key_hashes":["'"$HHASH"'"],"secret_key":"qa-f03-hash-secret"}' --expect 200 --check state eq ready \
    --save F03.init-delivered-key-hashes/init
  control-agent-server api GET /api/settings --run "$HPOD" --auth none --header 'X-Session-API-Key: qa-f03-hashed-key' --expect 200 \
    --check llm_api_key_is_set exists --save F03.init-delivered-key-hashes/hashed-key
  control-agent-server api GET /api/settings --run "$HPOD" --expect 401 --check detail eq Unauthorized --save F03.init-delivered-key-hashes/boot-key
  control-agent-server api GET /api/settings --run "$HPOD" --auth none --header "X-Session-API-Key: $HHASH" --expect 401
  control-agent-server api GET /api/settings --run "$HPOD" --auth none --expect 401
  control-agent-server api POST /api/init --run "$HPOD" --auth none --header "X-Init-API-Key: $HPOD_SK" --json '{}' --expect 401 \
    --save F03.init-delivered-key-hashes/boot-secret
  control-agent-server api POST /api/init --run "$HPOD" --auth none --header 'X-Init-API-Key: qa-f03-hash-secret' --json '{}' --expect 400 \
    --check detail contains 'already in state: ready' --save F03.init-delivered-key-hashes/delivered-secret
  control-agent-server stop --run "$HPOD"
  unset HPOD_SK HHASH
  ```
  The init is 200 and only `qa-f03-hashed-key` reads `/api/settings`: the
  pod's boot session key (the run's own key, sent by the default `--auth`)
  is 401 because delivering a hash list replaced both boot lists, and the
  hash string and no key are 401 too. The boot `secret_key` no longer opens
  `/api/init` (401) while the delivered `qa-f03-hash-secret` reaches the
  one-shot 400, so the delivered key replaced the boot one.
- **A boot hash guards init (`F03.init-key-hash-bootstrap`).** A third dormant pod booted with no session key and no secret key, only `OH_SESSION_API_KEY_HASHES_0`; stopped at the end of the bullet.
  ```sh
  HHASH="sha256:$(printf %s qa-f03-boot-hashed-key | sha256sum | cut -d' ' -f1)"
  HBOOT=$(control-agent-server launch --new --no-auth --no-secret-key --deferred-init --name f03-hash-boot \
    --env "OH_SESSION_API_KEY_HASHES_0=$HHASH" --print-run)
  trap 'control-agent-server stop --run "$HBOOT" >/dev/null' EXIT
  control-agent-server api GET /api/init --run "$HBOOT" --auth none --check state eq dormant
  control-agent-server api POST /api/init --run "$HBOOT" --auth none --json '{}' --expect 401 --save F03.init-key-hash-bootstrap/no-key
  control-agent-server api POST /api/init --run "$HBOOT" --auth none --header 'X-Init-API-Key: qa-f03-wrong-key' --json '{}' --expect 401
  control-agent-server api POST /api/init --run "$HBOOT" --auth none --header "X-Init-API-Key: $HHASH" --json '{}' --expect 401 \
    --save F03.init-key-hash-bootstrap/hash-as-key
  control-agent-server api GET /api/init --run "$HBOOT" --auth none --check state eq dormant
  control-agent-server api POST /api/init --run "$HBOOT" --auth none --header 'X-Init-API-Key: qa-f03-boot-hashed-key' --json '{}' \
    --expect 200 --check state eq ready --save F03.init-key-hash-bootstrap/hashed-key
  control-agent-server api GET /api/settings --run "$HBOOT" --auth none --header 'X-Session-API-Key: qa-f03-boot-hashed-key' --expect 200
  control-agent-server api GET /api/settings --run "$HBOOT" --auth none --expect 401
  control-agent-server stop --run "$HBOOT"
  unset HHASH
  ```
  Without a secret key or a hash the pod would be open
  (`F03.init-open-without-secret`); the configured hash closes it: no key,
  a wrong key and the hash string are all 401, and the state stays dormant.
  The key whose hash is configured initializes it, and because the body
  delivers no credentials the boot hash still guards `/api/*` (200 with the
  key, 401 without).
- **Init state is not persisted (`F03.init-state-not-persisted`).** This bullet restarts the run; a deferred pod comes back dormant.
  ```sh
  control-agent-server restart
  control-agent-server api GET /api/init --auth none --check state eq dormant --check error missing --save F03.init-state-not-persisted/after-restart
  control-agent-server api GET /api/settings --auth none --expect 503
  control-agent-server api GET /api/settings --auth none --header 'X-Session-API-Key: qa-user-key' --expect 503 \
    --check exception contains "deferred-init state 'dormant'"
  ```
  The transition lives only in memory, so a re-launched warm pod is dormant
  again and must be re-initialized; even the previously delivered
  `qa-user-key` meets the dormant 503.
- **Readiness precedes auth (`F03.gate-before-auth`).** This bullet restarts the run with a boot session key, still deferred. It replaces the retired `F03.auth-before-gate` (401 before the gate), whose order #5700 reversed.
  ```sh
  control-agent-server restart --env OH_SESSION_API_KEYS_0=qa-boot-key
  control-agent-server api GET /api/init --auth none --expect 200 --check state eq dormant
  control-agent-server api GET /api/settings --auth none --expect 503 \
    --check exception contains 'call POST /api/init first' --save F03.gate-before-auth/no-key
  control-agent-server api GET /api/settings --auth none --header 'X-Session-API-Key: qa-wrong-key' --expect 503 \
    --check exception contains 'call POST /api/init first' --save F03.gate-before-auth/wrong-key
  control-agent-server api GET /api/settings --auth none --header 'X-Session-API-Key: qa-boot-key' --expect 503
  control-agent-server api GET /v1/models --auth none --header 'Authorization: Bearer qa-wrong-key' --expect 503
  control-agent-server ws listen /sockets/bash-events --auth bad --duration 5 --expect-reject 403 \
    --save F03.gate-before-auth/socket-bad-key
  ```
  `require_initialized` is listed before `check_session_api_key` on the `/api`
  router, and the `/v1` and sockets routers gate before their own auth, so
  while dormant a missing, wrong or valid boot key all get the same 503 (and a
  bad-key socket the handshake 403, not the 4001 close of a ready server): a
  dormant pod reveals nothing about which keys it holds. After init the keys
  are enforced as usual (`F03.init-enforces-session-keys`).
- **Not deferred is 404 (`F03.not-deferred-404`).** This bullet restarts the run with deferred mode off (the boot key from the previous bullet stays).
  ```sh
  control-agent-server restart --config-json '{"deferred_init": false}'
  control-agent-server api GET /api/init --auth none --expect 404 --check detail contains 'deferred_init=True' --save F03.not-deferred-404/get
  control-agent-server api POST /api/init --auth none --json '{}' --expect 401
  control-agent-server api POST /api/init --auth none --header "X-Init-API-Key: $SK" --json '{}' --expect 404
  control-agent-server api GET /api/settings --auth none --header 'X-Session-API-Key: qa-boot-key' --expect 200
  ```
  With no `InitService` on `app.state`, `GET /api/init` is 404; `POST` still
  checks the init key first (401 without it, 404 with it), and the rest of the
  API serves normally.

## Gotchas

- `/ready` is 200 while dormant (the pod is placeable), so a readiness probe is
  not an init check — poll `GET /api/init` for the real state. `doctor` on a
  deferred run uses `/alive` for the same reason.
- The dormant 503's `detail` is rewritten to `Internal Server Error` by the 5xx
  exception handler; the reason survives only in `exception`. Key on the status
  code, not the `detail` text. The same handler puts the init failure's
  exception string (paths included) in the 500 body.
- A dormant WebSocket is closed with 1013 before `accept()`, which reaches the
  client as an HTTP 403 handshake rejection (`ws listen --expect-reject 403`),
  not as a 1013 close frame. An unknown socket path is also a 403, so pair
  the dormant check with the same socket opening after init.
- The gate precedes every auth check (`F03.gate-before-auth`) and covers the
  workspace static-file routes, the sockets, `/v1` and `/app-backends`, so
  while dormant a 503 says nothing about the key; prove a key only after init.
- The bootstrap `X-Init-API-Key` is the dormant `secret_key`, which defaults to
  the first session key when `OH_SECRET_KEY` is unset and is **open to anyone**
  when neither is set (`F03.init-open-without-secret`), unless the pod boots
  with key hashes or public keys: then it is 401 without a matching key or
  token (`F03.init-key-hash-bootstrap`). `control-agent-server
  launch` sets `OH_SECRET_KEY` unless `--no-secret-key` is given, so the main
  run's `POST /api/init` is key-protected.
- Harness: `api --auth init` reads `<run>/private/secret_key`, but on a
  `--no-auth` run it sends no header at all (the auth helper returns early when
  the run has no session key), so these recipes pass `--header
  "X-Init-API-Key: $SK"` explicitly. `doctor` reads the init `state`: while
  dormant it checks the 503 HTTP and 403 socket gates; after init it checks
  ordinary authentication using the run's configured credentials.
- Init is one-shot and in-memory: it does not persist across a restart
  (`F03.init-state-not-persisted`), and a second call is 400 (`already in
  state: ready`; a call that lands while another is still building gets
  `already in state: initializing`, which init is too fast to show on demand). If
  the init body sets `secret_key`, or if the dormant config had none and
  session keys are delivered, the bootstrap key changes and a retry with the old
  key is 401 instead of 400.
- A failed init is all-or-nothing: the state returns to `dormant`, the
  services it started are stopped, and the `env` entries it applied are put
  back to their previous values (`F03.init-failure-restores-env`). Nothing
  of a failed attempt carries over, so resend the full env on retry.
- Boot-time `auth_public_keys` only bootstrap the init call when the body
  delivers `auth_public_keys`, `session_api_keys` or `session_api_key_hashes`:
  any of them replaces them
  (`F03.init-delivered-public-keys`,
  `F03.init-session-keys-drop-boot-public-keys`), and only a body with
  none keeps them (`F03.init-keeps-boot-public-keys`). Delivering either
  session list likewise replaces both boot lists (plaintext keys and
  hashes), so a hash-only init leaves no boot plaintext key valid
  (`F03.init-delivered-key-hashes`). An empty list replaces them with
  nothing, so a pod without public keys is open after such an init
  (observed live for `[]` of either list; not asserted here).
- A digest is never an encryption key, so an init with
  `session_api_key_hashes` must carry its own non-blank `secret_key`
  (`F03.init-key-hashes-require-secret`); there is no fallback to the boot
  `secret_key` or to a session key, unlike a plaintext `session_api_keys`
  init. Give each pod's
  delivered key its own audience so it refuses tokens meant for other pods.
- `OH_DEFERRED_INIT` must be `1`/`true` (case-insensitive); `yes` parses as
  False.
- An init-delivered `allow_cors_origins` is a no-op
  (`F03.init-delivered-cors-origins`): `create_app` adds `CORSDispatcher`
  with the boot config's list, which it copies, and nothing rebuilds it at
  init. The same origin in the boot config (`restart --config-json
  '{"deferred_init": false, "allow_cors_origins": ["https://qa-f03.example"]}'`)
  passes the same preflight with 200 (observed live; not asserted here).
- With a delivered `max_concurrent_runs` of 1, a `POST /api/conversations`
  also takes the slot while it initializes, so create every conversation
  before starting a run (`F03.init-delivered-max-runs`).
- Harness: the `conversation` verbs authenticate with the run's own session
  key and take no `--header`, so on this `--no-auth` run the post-init bullets
  create and drive conversations with `api ... --header 'X-Session-API-Key:
  qa-user-key'`.
- Known caveats this family does not assert: `web_url` is applied
  unconditionally despite its "only when not already set" description; event
  deliveries (`/events/{id}`) of the delivered webhook are not asserted here
  (F32 owns delivery semantics); and init-delivered `telemetry` and the
  deferred `server_started` event belong to the telemetry family (F32).
