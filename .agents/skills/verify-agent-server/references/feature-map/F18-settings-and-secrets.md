# Server settings, settings schemas and the secrets store

The server keeps one settings document and one named-secrets store per
persistence directory, and every consumer reads them before it builds an agent.
`GET /api/settings` returns the agent settings (LLM, MCP, condenser, tools),
the conversation settings (`max_iterations`, confirmation, security analyzer),
the active LLM, agent and meta-profile pointers and the opaque
frontend-owned `misc_settings`, with secrets redacted unless the caller asks
for them with `X-Expose-Secrets: plaintext` or `encrypted`. `PATCH
/api/settings` takes sparse diffs. Two schema routes describe the agent and
conversation settings forms. The secrets store is a flat name-to-value map:
the list never shows values, `GET /api/settings/secrets/{name}` returns the
raw value as `text/plain` (the target of the SDK's `LookupSecret` URLs), and
`PUT` upserts. Both files are Fernet-encrypted at rest with the server's
cipher (`OH_SECRET_KEY`, falling back to the session key) and survive
restarts. Settings changes emit no WebSocket events.

Source: `openhands-agent-server/openhands/agent_server/settings_router.py`, `openhands-agent-server/openhands/agent_server/experimental_features_router.py`, `openhands-agent-server/openhands/agent_server/_secrets_exposure.py`, `openhands-agent-server/openhands/agent_server/persistence/models.py`, `openhands-agent-server/openhands/agent_server/persistence/store.py`, `openhands-sdk/openhands/sdk/settings/api_models.py`, `openhands-sdk/openhands/sdk/settings/model.py`, `openhands-sdk/openhands/sdk/utils/pydantic_secrets.py`, `openhands-sdk/openhands/sdk/utils/cipher.py`, `openhands-sdk/openhands/sdk/workspace/remote/base.py`, `openhands-sdk/openhands/sdk/workspace/repo.py`, `clients/typescript/src/client/settings-client.ts`

Needs: `git`, `node`

Routes: `GET /api/settings/agent-schema`, `GET /api/settings/conversation-schema`,
`GET /api/settings`, `PATCH /api/settings`, `GET /api/settings/secrets`,
`GET /api/settings/secrets/{name}`, `PUT /api/settings/secrets`,
`DELETE /api/settings/secrets/{name}`, `GET /api/settings/experimental`,
`PATCH /api/settings/experimental/{key}`

## Sub-features

- `F18.get-defaults`: on a fresh persistence directory `GET /api/settings` returns OpenHands defaults (no API key, `llm_api_key_is_set: false`, every pointer null, empty `misc_settings`) without creating `settings.json`.
- `F18.agent-schema`: `GET /api/settings/agent-schema` returns the `AgentSettings` form schema with shared, `openhands` and `acp` sections, secret fields flagged, and every OpenHands field key present in `agent_settings`.
- `F18.conversation-schema`: `GET /api/settings/conversation-schema` returns the `ConversationSettings` schema whose eleven field keys and defaults match `conversation_settings` on a fresh server; its `general` section lists `max_iterations` and `max_budget_per_run`.
- `F18.auth-required`: with a session key configured, every settings and secrets route answers 401 to a missing or wrong `X-Session-API-Key`, whatever `X-Expose-Secrets` says.
- `F18.patch-llm`: a PATCH of `agent_settings_diff.llm` stores the model and key, flips `llm_api_key_is_set`, creates `settings.json`, and answers redacted even when `X-Expose-Secrets: plaintext` is sent.
- `F18.expose-modes`: GET redacts secrets as `**********` by default, returns the raw value with `plaintext`, a Fernet token with `encrypted` (and the legacy `true`), and 400 for any other value.
- `F18.roundtrip`: posting back the encrypted token keeps the real key; posting back the redacted placeholder clears it.
- `F18.agent-diff-merge`: an `agent_settings_diff` merges sparsely (siblings such as the key survive) and a `null` unsets a field (RFC 7386).
- `F18.conversation-diff`: a `conversation_settings_diff` updates only the named fields; a top-level `null` or an out-of-range value is 422 and changes nothing.
- `F18.conversation-budget`: `conversation_settings.max_budget_per_run` (a default cost limit in USD for new conversations, `null` by default) stores a positive number in `settings.json`, `0`, a negative value or a string is 422 `Settings validation failed` and changes nothing, and `null` clears it. Same promise: `S19.conversation-budget`.
- `F18.misc-settings-merge`: `misc_settings_diff` deep-merges nested objects, replaces lists, removes a nested key on `null`, and stores a top-level `null` as `null`.
- `F18.patch-validation`: an empty or unknown-keys-only PATCH is 400, an invalid value is 422 `Settings validation failed` without echoing the posted secret, malformed pointers are 422, and nothing is stored.
- `F18.active-profile-pointer`: PATCH `active_profile` applies that LLM profile to `agent_settings.llm`, an unknown profile is 404, an explicit `llm` diff wins over the profile, and `null` clears only the pointer.
- `F18.agent-kind-switch`: switching `agent_kind` to `acp` rebuilds from a fresh ACP base (no `llm`, no key); switching back gives fresh OpenHands defaults. The server-wide `mcp_config`, `agent_context.load_memory` and `verification.critic_api_key` survive both switches.
- `F18.secret-put-list-get`: `PUT /api/settings/secrets` answers `{name, description}`, the list shows names and descriptions but never values, GET by name returns the raw value as `text/plain`, and a second PUT overwrites value and description.
- `F18.secret-delete`: DELETE answers `{"deleted": true}`; afterwards GET and a second DELETE are 404 `Secret not found` and the list omits the name.
- `F18.secret-name-validation`: names that do not match `^[a-zA-Z][a-zA-Z0-9_]{0,63}$` are 422 on GET, PUT and DELETE (64 characters are accepted, 65 are not); a PUT without `value` is 422; an unknown valid name is 404.
- `F18.encrypted-at-rest`: `settings.json` and `secrets.json` hold Fernet tokens, never the raw values, with mode `0600`.
- `F18.secret-scope-agent-profile`: `?agent_profile_id=` limits the list to that agent profile's `secret_refs` (`[]` lists nothing, no `secret_refs` lists everything); an unknown id is 404 `Agent profile not found`.
- `F18.sdk-remote-workspace`: the SDK's `RemoteWorkspace.get_secrets()` returns `LookupSecret`s whose URLs resolve to the stored values, and `get_llm()` returns the stored model and key.
- `F18.sdk-clone-repos`: with the server secret `GITHUB_TOKEN` stored, the SDK's `RemoteWorkspace.clone_repos()` reads it from `GET /api/settings/secrets/GITHUB_TOKEN` and clones with it (a local git remote reachable only through the token-bearing URL), a provider whose token secret is missing (`GITLAB_TOKEN`) clones anonymously, and `get_repos_context()` names both clones.
- `F18.ts-client`: the TypeScript `SettingsClient` reads both schemas, reads settings redacted, `plaintext` and `encrypted`, applies a sparse `updateSettings` that a second read shows, upserts, lists (also with `agentProfileId`), reads as text and deletes a secret, lists the seven experimental features in order (`factory_dashboards` among them) and switches one (`factories` on, then off again), and rejects an unknown secret (404), a bad name (422), an unknown feature (404) and a wrong key (401) with an `HttpError`.
- `F18.persist-restart`: settings (plaintext key, model, conversation settings) and secrets read back unchanged after a restart with the same cipher key.
- `F18.experimental-features`: `GET /api/settings/experimental` lists the experimental features the user can switch (`ask_user`, `message_edits`, `factories`, `factory_dashboards`, `projects`, `marketplace` and `message_queue`, all off) without writing `settings.json`, and `PATCH /api/settings/experimental/{key}` answers 404 for a key the server does not know and stores nothing (`experimental_features` keeps only switches made through the route).
- `F18.experimental-switch`: `PATCH /api/settings/experimental/{key}` `{"enabled": true}` turns each of the seven features on (the response and the list agree), `settings.json` `experimental_features` holds all seven, they stay on after a restart, and `{"enabled": false}` stores each one off; with only `factories` and `factory_dashboards` on, a new conversation gets no tools from them.
- `F18.experimental-file-changes`: a route that follows a switch at once (`GET /api/projects`) follows an edit of `settings.json` by another process on the next request, in both directions; an unparsable `settings.json` counts as every feature off (404) at once, and restoring the file turns it back on.
- `F18.upgrade-from-release`: settings, an LLM key and a secret saved by the latest released server read back identical after the same state is restarted on this checkout (`restart --checkout`), the upgrade does not rewrite either file, and the experimental routes answer.
- `F18.corrupted-files`: with an unparsable `settings.json`, GET and PATCH of the settings, and PATCH of an experimental feature, are 409 `Settings file is corrupted or encrypted with a different key` without touching the file, while the experimental list reads every feature off; with an unparsable `secrets.json` the list is empty, GET by name 404, PUT and DELETE 500; restoring the files restores the values.
- `F18.settings-unreadable-vs-missing`: a `settings.json` that is empty or is JSON of the wrong shape is refused like a broken one (GET 409), while a missing `settings.json` reads as defaults (200) and the next write creates it.
- `F18.no-cipher`: without any cipher key, `X-Expose-Secrets: encrypted` is 503, `plaintext` still works, both files store plaintext, and the secrets routes are open without a key.
- `F18.secret-key-any-value`: any `OH_SECRET_KEY` string works as the cipher key, including one whose SHA-256 in standard base64 contains `+` or `/` (64 `a`s): the LLM key and a secret are stored as Fernet tokens, read back `encrypted` and `plaintext`, decrypt with the SDK's `Cipher` under that key, and read back unchanged after a restart with the same key. The SDK twin is `S04.cipher-any-key`.
- `F18.secret-empty-value`: a PUT whose value is empty, blank or the redaction placeholder is refused with a validation 422 on `value` and neither wipes an existing value nor leaves a listed but unreadable secret.
- `F18.dangling-pointers`: PATCH refuses an `active_agent_profile_id` or `active_meta_profile` that names nothing with 404, as the dedicated activate routes do, and stores nothing (fixed by #5847).
- `F18.secret-scope-profile-errors`: `GET /api/settings/secrets?agent_profile_id=` naming an agent profile whose file no longer validates, or arriving while the agent-profile store's lock is held elsewhere, must answer as the agent-profile routes do (400 and 503), not with an unhandled 500.
- `F18.secret-name-contract`: the published OpenAPI description of the secret routes names the status an invalid secret name actually gets, 422 (fixed by #5846).
- `F18.secret-key-rotation`: after a restart with a new cipher key and the old one lost (not in `OH_PREVIOUS_SECRET_KEYS`), reads degrade, writes are refused instead of destroying values stored under the old key, and rotating back recovers them.
- `F18.secret-key-previous-keys`: a restart with a new cipher key and the old one in `OH_PREVIOUS_SECRET_KEYS` (a supported rotation) keeps every value readable and writable and re-encrypts both files under the new key, so a later restart without the old key still reads them.

## How to get to it (agent POV)

- REST: `GET /api/settings` (optional `X-Expose-Secrets: plaintext | encrypted`;
  `true` is a legacy alias of `encrypted`), `PATCH /api/settings` with any of
  `agent_settings_diff`, `conversation_settings_diff`, `misc_settings_diff`,
  `active_profile`, `active_agent_profile_id`, `active_meta_profile`;
  `GET /api/settings/agent-schema` and `GET /api/settings/conversation-schema`.
- REST: `GET /api/settings/secrets` (optional `agent_profile_id`),
  `PUT /api/settings/secrets` `{"name", "value", "description"?}`,
  `GET /api/settings/secrets/{name}` (raw `text/plain`),
  `DELETE /api/settings/secrets/{name}`.
- REST: `GET /api/settings/experimental` (a list of
  `{key, label, description, enabled}`) and
  `PATCH /api/settings/experimental/{key}` `{"enabled": bool}` (404 for an
  unknown key, 409 when `settings.json` cannot be read); the switches are
  stored in `settings.json` `experimental_features` (what each one does is
  mapped by its own family: `ask_user` in
  F40, `message_edits` in F39, `projects` in
  F36; `factories`, `factory_dashboards`, `marketplace` and
  `message_queue` are read by
  clients only and give the agent no tools or routes). A route that follows a switch at once (`/api/projects`, the
  `ask_user` answer route) reads it through a cache keyed on
  the file's modification time and size, so a save by this server or an
  edit by another process shows on the next request.
- Neighbours used as arrange steps and second views, owned by other families:
  `POST/DELETE /api/profiles/{name}` and `GET /api/profiles` (LLM profiles),
  `POST/GET/DELETE /api/agent-profiles/{name}` and
  `POST /api/agent-profiles/{id}/activate` (agent profiles),
  `POST /api/meta-profiles/{name}/activate` (meta-profiles) and
  `GET /openapi.json` (server status). The MCP
  sub-routes `/api/settings/mcp/{settings_key}` belong to the MCP settings
  family; `/api/settings` while dormant is in the deferred-init family (F03).
- SDK: `RemoteWorkspace.get_llm()` and `get_mcp_config()` read
  `GET /api/settings` with `X-Expose-Secrets: plaintext`;
  `RemoteWorkspace.get_secrets(names=None, agent_profile_id=None)` lists names
  and returns `LookupSecret(url=<host>/api/settings/secrets/<name>)`, which the
  server or the client resolves later; `clone_repos(repos, target_dir)` reads
  `GITHUB_TOKEN`, `GITLAB_TOKEN` or `BITBUCKET_TOKEN` (falling back to the
  lowercase name) through
  `_get_secret_value` (`GET /api/settings/secrets/{name}`, `None` on a 404)
  and runs `git clone` on the client's machine, and `get_repos_context()`
  describes the clones (`openhands-sdk/openhands/sdk/workspace/remote/base.py`,
  `openhands-sdk/openhands/sdk/workspace/repo.py`). Recipes
  `F18.sdk-remote-workspace` and `F18.sdk-clone-repos` exercise this lane
  through `control-agent-server exec`.
- TypeScript client: `SettingsClient.getAgentSchema()`,
  `getConversationSchema()`, `getSettings({exposeSecrets})`,
  `updateSettings(request)`, `listSecrets({agentProfileId})`,
  `upsertSecret(request)`, `getSecret(name)` (`responseType: 'text'`),
  `deleteSecret(name)`, `listExperimentalFeatures()` and
  `updateExperimentalFeature(key, enabled)`
  (`clients/typescript/src/client/settings-client.ts`);
  refusals reject with `HttpError` (`isHttpError`, `status`, `detail`).
  Recipe `F18.ts-client` runs them with `node` on the built package
  (`clients/typescript/dist`). The same class's `createMcpServer`,
  `patchMcpServer` and `deleteMcpServer` call the MCP settings family's
  routes (F19), and its LLM-profile methods the LLM profiles family's (F20).
- Configuration: `OH_PERSISTENCE_DIR` holds `settings.json` and `secrets.json`
  (else `~/.openhands`; launched runs use `<run>/home/.openhands`);
  `OH_SECRET_KEY` is the cipher, else the first session key; with neither,
  secrets are stored in plaintext (`launch --no-auth --no-secret-key`).
  `OH_SESSION_API_KEYS_*` gates every route.
- Agent Canvas: the settings pages render forms from the two schemas and PATCH
  diffs; the secrets page lists, upserts and deletes (context only).

## Driving it with control-agent-server

**Critic-check precondition.**

If an authorized OpenHands (`openhands/…`) or compatible OpenHands LLM-proxy
profile is available, use it for a critic check, regardless of the profile
used for the rest of the pass. With the critic enabled and
`verification.critic_api_key` unset, `OpenHandsAgentSettings.build_critic()`
reuses the selected LLM profile's key; no separate critic key is required.
The default critic endpoint is `https://llm-proxy.app.all-hands.dev/vllm`.
A profile for a different proxy deployment must use that deployment's
compatible critic endpoint rather than assume its credential works on the
default endpoint. Restore the previous profile and verification settings
afterwards. Availability is not a scored result: report the actual service
response, and record `blocked` only when the authorized prerequisites are
unavailable. Do not send an unrelated provider's key to the critic service.

Preconditions:

- A fresh run (`launch --new`, default flags) whose persistence directory has
  no `settings.json` yet: do not run `llm preset` first, `F18.get-defaults`
  checks the untouched defaults. No model is needed. `jq`, `git`, `flock` and
  `node` are on `PATH`; the TypeScript client is built
  (`clients/typescript/dist`; `F18.ts-client` builds it with `npm ci && npm
  run build` when it is missing, which needs the npm registry).
- The block below creates the fixture directory, the fake values the bullets
  store (`QA_F18_LLM_KEY` for the LLM key, `QA_F18_SECRET` for a named
  secret; both exported so `state grep --env-value` can search for them) and
  three small consumer programs: `sdk_probe.py` drives `RemoteWorkspace`
  secrets and LLM (`F18.sdk-remote-workspace`), `sdk_clone.py` drives
  `RemoteWorkspace.clone_repos` (`F18.sdk-clone-repos`), and
  `ts_settings.mjs` drives the TypeScript `SettingsClient` (`F18.ts-client`).
- Bullets mutate settings in order and restore what they change. The known
  bugs come last and are self-contained: each puts back what it changed in
  an `EXIT` trap, because the bullet stops at its `# bug` assertion.
  `F18.persist-restart` and `F18.secret-key-rotation` restart the run;
  `F18.no-cipher` launches a second run of its own (`*-f18-nocipher`) and
  stops it, so its `--save` evidence lands in that run's `evidence/`
  directory.

  ```sh
  F18="$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f18"
  mkdir -p "$F18"
  export QA_F18_LLM_KEY=qa-f18-llm-key-5b1e7d
  export QA_F18_SECRET=qa-f18-secret-value-3d9a
  cat > "$F18/sdk_probe.py" <<'EOF'
  import os

  from openhands.sdk.workspace import RemoteWorkspace

  ws = RemoteWorkspace(
      host=os.environ["AGENT_SERVER_URL"],
      api_key=os.environ["SESSION_API_KEY"],
      working_dir=os.environ["AGENT_SERVER_VERIFY_RUN"],
  )
  secrets = ws.get_secrets()
  token = secrets["QA_F18_TOKEN"]
  assert token.url == f"{ws.host}/api/settings/secrets/QA_F18_TOKEN", token.url
  assert token.description == "qa f18 token", token.description
  assert token.get_value() == os.environ["QA_F18_SECRET"], "LookupSecret value differs"
  assert set(ws.get_secrets(names=["QA_F18_TOKEN"])) == {"QA_F18_TOKEN"}
  llm = ws.get_llm()
  assert llm.model == "openai/qa-f18-model", llm.model
  assert llm.api_key is not None
  assert llm.api_key.get_secret_value() == os.environ["QA_F18_LLM_KEY"], "LLM key differs"
  print("QA_F18_SDK_OK", sorted(secrets))
  EOF
  cat > "$F18/sdk_clone.py" <<'EOF'
  import os
  from pathlib import Path

  from openhands.sdk.workspace import RemoteWorkspace

  target = Path(os.environ["QA_F18_CLONES"])
  ws = RemoteWorkspace(
      host=os.environ["AGENT_SERVER_URL"],
      api_key=os.environ["SESSION_API_KEY"],
      working_dir=str(target),
  )
  assert ws._get_secret_value("GITHUB_TOKEN") == "qa-f18-gh-token"
  assert ws._get_secret_value("GITLAB_TOKEN") is None
  result = ws.clone_repos(
      [
          "https://github.com/qa-owner/qa-gh-repo",
          {"url": "qa-owner/qa-gl-repo", "provider": "gitlab"},
      ],
      target_dir=target,
  )
  assert result.failed_repos == [], result.failed_repos
  assert result.success_count == 2, result.success_count
  for name in ("qa-gh-repo", "qa-gl-repo"):
      readme = target / name / "README.md"
      assert readme.read_text() == "qa f18 clone fixture\n", readme
  context = ws.get_repos_context(result.repo_mappings)
  assert "qa-gh-repo" in context and "qa-gl-repo" in context, context
  print("QA_F18_CLONE_OK", sorted(m.dir_name for m in result.repo_mappings.values()))
  EOF
  cat > "$F18/ts_settings.mjs" <<'JS'
  import assert from 'node:assert/strict';
  import { resolve } from 'node:path';
  import { pathToFileURL } from 'node:url';

  const dist = (file) => pathToFileURL(resolve('clients/typescript/dist', file)).href;
  const { SettingsClient } = await import(dist('clients.js'));
  const { isHttpError } = await import(dist('index.js'));
  const host = process.env.AGENT_SERVER_URL;
  const client = new SettingsClient({ host, apiKey: process.env.SESSION_API_KEY });

  assert.equal((await client.getAgentSchema()).model_name, 'AgentSettings');
  const convSchema = await client.getConversationSchema();
  assert.equal(convSchema.model_name, 'ConversationSettings');
  assert.deepEqual(convSchema.sections.flatMap((s) => s.fields.map((f) => f.key)).sort(),
    ['confirmation_mode', 'container_browser', 'container_cpus', 'container_memory', 'default_runtime',
      'max_budget_per_run', 'max_iterations', 'security_analyzer', 'worktree_base', 'worktree_base_ref', 'worktree_branch_prefix']);

  assert.equal((await client.getSettings()).agent_settings.llm.api_key, '**********');
  const plain = await client.getSettings({ exposeSecrets: 'plaintext' });
  assert.equal(plain.agent_settings.llm.api_key, process.env.QA_F18_LLM_KEY);
  assert.equal(plain.agent_settings.llm.model, 'openai/qa-f18-model');
  assert.match((await client.getSettings({ exposeSecrets: 'encrypted' })).agent_settings.llm.api_key, /^gAAAAA/);

  const patched = await client.updateSettings({ agent_settings_diff: { llm: { temperature: 0.4 } } });
  assert.equal(patched.agent_settings.llm.temperature, 0.4);
  assert.equal(patched.agent_settings.llm.api_key, '**********');
  const reread = await client.getSettings({ exposeSecrets: 'plaintext' });
  assert.equal(reread.agent_settings.llm.temperature, 0.4);
  assert.equal(reread.agent_settings.llm.api_key, process.env.QA_F18_LLM_KEY);
  const unset = await client.updateSettings({ agent_settings_diff: { llm: { temperature: null } } });
  assert.equal(unset.agent_settings.llm.temperature ?? null, null);

  assert.deepEqual(await client.upsertSecret({ name: 'QA_F18_TS', value: 'qa-f18-ts-value', description: 'qa f18 ts' }),
    { name: 'QA_F18_TS', description: 'qa f18 ts', scope: null, scope_description: null });
  const listed = await client.listSecrets();
  assert.deepEqual(listed.secrets.find((s) => s.name === 'QA_F18_TS'),
    { name: 'QA_F18_TS', description: 'qa f18 ts', scope: null, scope_description: null });
  assert.ok(!JSON.stringify(listed).includes('qa-f18-ts-value'));
  assert.equal(await client.getSecret('QA_F18_TS'), 'qa-f18-ts-value');
  const scoped = await client.listSecrets({ agentProfileId: process.env.QA_F18_TS_PROFILE });
  assert.deepEqual(scoped.secrets.map((s) => s.name), ['QA_F18_TS']);
  assert.deepEqual(await client.deleteSecret('QA_F18_TS'), { deleted: true });
  await assert.rejects(client.getSecret('QA_F18_TS'),
    (err) => isHttpError(err) && err.status === 404 && err.detail === 'Secret not found');
  await assert.rejects(client.getSecret('1bad'), (err) => isHttpError(err) && err.status === 422);

  const flags = await client.listExperimentalFeatures();
  assert.equal(flags.find((f) => f.key === 'factories')?.enabled, false);
  assert.deepEqual(flags.map((f) => f.key), ['ask_user', 'message_edits', 'factories', 'factory_dashboards', 'projects', 'marketplace', 'message_queue']);
  assert.equal((await client.updateExperimentalFeature('factories', true)).enabled, true);
  assert.equal((await client.listExperimentalFeatures()).find((f) => f.key === 'factories')?.enabled, true);
  assert.equal((await client.updateExperimentalFeature('factories', false)).enabled, false);
  await assert.rejects(client.updateExperimentalFeature('qa_f18_unknown', true),
    (err) => isHttpError(err) && err.status === 404);

  const stranger = new SettingsClient({ host, apiKey: 'qa-f18-wrong-key' });
  await assert.rejects(stranger.getSettings(),
    (err) => isHttpError(err) && err.status === 401 && err.detail === 'Unauthorized');
  stranger.close();
  client.close();
  console.log('QA_F18_TS_OK');
  JS
  ```

- **Fresh defaults (`F18.get-defaults`).** Read settings before anything
  wrote them.
  ```sh
  control-agent-server api GET /api/settings --expect 200 --raw-out "$F18/settings-defaults.json" \
    --check agent_settings.agent_kind eq openhands --check agent_settings.llm.api_key missing \
    --check llm_api_key_is_set eq false --check active_profile missing --check active_agent_profile_id missing \
    --check active_meta_profile missing --check misc_settings len-eq 0 \
    --check conversation_settings.max_iterations eq 500 --save F18.get-defaults/get
  DEFAULT_MODEL=$(control-agent-server api GET /api/settings --field agent_settings.llm.model)
  test ! -e "$AGENT_SERVER_VERIFY_RUN/home/.openhands/settings.json"
  ```
  Every check passes, `DEFAULT_MODEL` is the SDK's default model, and the
  read did not create `settings.json`.
- **Agent settings schema (`F18.agent-schema`).** Read the form schema and
  compare its field keys with the settings document.
  ```sh
  control-agent-server api GET /api/settings/agent-schema --expect 200 --raw-out "$F18/agent-schema.json" \
    --check model_name eq AgentSettings --check sections len-ge 5 --max-chars 300 --save F18.agent-schema/schema
  jq -e '[.sections[].variant] | (index("openhands") != null) and (index("acp") != null) and (index(null) != null)' "$F18/agent-schema.json"
  jq -e '[.sections[].fields[] | select(.secret == true) | .key] | (index("llm.api_key") != null) and (index("verification.critic_api_key") != null) and (index("llm.model") == null)' "$F18/agent-schema.json"
  jq -e --slurpfile s "$F18/settings-defaults.json" 'def haspath(p): if (p|length) == 1 then has(p[0]) else (.[p[0]] // {}) | haspath(p[1:]) end; [.sections[] | select(.variant != "acp") | .fields[].key | split(".") as $p | ($s[0].agent_settings | haspath($p))] | all' "$F18/agent-schema.json"
  ```
  Sections carry `variant` `null` (shared `general`), `openhands` (`llm`,
  `condenser`, `verification`, ...) and `acp`; `llm.api_key` and the other
  credentials are flagged `secret`, `llm.model` is not; every non-ACP field
  key (`llm.model`, `condenser.max_size`, ...) exists in the default
  `agent_settings`.
- **Conversation settings schema (`F18.conversation-schema`).** Compare the
  schema with the defaults read in `F18.get-defaults`.
  ```sh
  control-agent-server api GET /api/settings/conversation-schema --expect 200 --raw-out "$F18/conversation-schema.json" \
    --check model_name eq ConversationSettings --save F18.conversation-schema/schema
  jq -e --slurpfile s "$F18/settings-defaults.json" '[.sections[].fields[] | .key as $k | .default == $s[0].conversation_settings[$k]] | (all and length == 11)' "$F18/conversation-schema.json"
  jq -e '[.sections[].fields[].key] | sort == ["confirmation_mode", "container_browser", "container_cpus", "container_memory", "default_runtime", "max_budget_per_run", "max_iterations", "security_analyzer", "worktree_base", "worktree_base_ref", "worktree_branch_prefix"]' "$F18/conversation-schema.json"
  jq -e '.sections[] | select(.key == "general") | [.fields[] | [.key, .value_type, .default]] == [["max_iterations", "integer", 500], ["max_budget_per_run", "number", null]]' "$F18/conversation-schema.json"
  ```
  The schema has exactly eleven fields: `max_iterations` (an integer,
  default `500`) and `max_budget_per_run` (a number in USD, default `null`,
  labelled `Default budget per conversation (USD)`) in `general`,
  `confirmation_mode` and `security_analyzer` (`verification`), and the seven
  `runtime` fields `default_runtime`, `worktree_base`, `worktree_base_ref`,
  `worktree_branch_prefix`, `container_memory`, `container_cpus` and
  `container_browser`; each default equals the value in
  `conversation_settings`.
- **Key required (`F18.auth-required`).** Every route without a key, with a
  wrong key, and with `X-Expose-Secrets: plaintext` but no key.
  ```sh
  control-agent-server api GET /api/settings --auth none --expect 401 --check detail eq Unauthorized --save F18.auth-required/settings-no-key
  control-agent-server api GET /api/settings --auth bad --header 'X-Expose-Secrets: plaintext' --expect 401 --save F18.auth-required/plaintext-wrong-key
  control-agent-server api GET /api/settings/agent-schema --auth none --expect 401
  control-agent-server api GET /api/settings/conversation-schema --auth none --expect 401
  control-agent-server api PATCH /api/settings --auth none --json '{"misc_settings_diff": {"qa_f18_noauth": 1}}' --expect 401
  control-agent-server api GET /api/settings/secrets --auth none --expect 401
  control-agent-server api GET /api/settings/secrets/QA_F18_TOKEN --auth bad --expect 401 --save F18.auth-required/secret-wrong-key
  control-agent-server api PUT /api/settings/secrets --auth none --json '{"name": "QA_F18_NOAUTH", "value": "qa-f18-noauth"}' --expect 401
  control-agent-server api DELETE /api/settings/secrets/QA_F18_TOKEN --auth none --expect 401
  control-agent-server api GET /api/settings --check misc_settings len-eq 0
  control-agent-server api GET /api/settings/secrets --check secrets len-eq 0
  ```
  All nine calls are 401 `{"detail": "Unauthorized"}`; the rejected PATCH and
  PUT stored nothing.
- **Set the LLM (`F18.patch-llm`).** PATCH a model and key, asking for
  plaintext in the response, then read it back.
  ```sh
  control-agent-server api PATCH /api/settings --header 'X-Expose-Secrets: plaintext' \
    --json "{\"agent_settings_diff\": {\"llm\": {\"model\": \"openai/qa-f18-model\", \"api_key\": \"$QA_F18_LLM_KEY\"}}}" \
    --expect 200 --check agent_settings.llm.api_key eq '**********' --check agent_settings.llm.model eq openai/qa-f18-model \
    --check llm_api_key_is_set eq true --check . not-contains "$QA_F18_LLM_KEY" --save F18.patch-llm/patch
  control-agent-server api GET /api/settings --expect 200 --check agent_settings.llm.model eq openai/qa-f18-model \
    --check agent_settings.llm.api_key eq '**********' --check llm_api_key_is_set eq true --save F18.patch-llm/get
  test -f "$AGENT_SERVER_VERIFY_RUN/home/.openhands/settings.json"
  ```
  The PATCH response is redacted although plaintext was requested; the GET
  shows the model and `llm_api_key_is_set: true`, and `settings.json` now
  exists.
- **Exposure modes (`F18.expose-modes`).** Read the key four ways.
  ```sh
  control-agent-server api GET /api/settings --check agent_settings.llm.api_key eq '**********' --save F18.expose-modes/redacted
  control-agent-server api GET /api/settings --header 'X-Expose-Secrets: plaintext' --check agent_settings.llm.api_key eq "$QA_F18_LLM_KEY" --save F18.expose-modes/plaintext
  control-agent-server api GET /api/settings --header 'X-Expose-Secrets: encrypted' --check agent_settings.llm.api_key matches '^gAAAAA' \
    --check . not-contains "$QA_F18_LLM_KEY" --save F18.expose-modes/encrypted
  control-agent-server api GET /api/settings --header 'X-Expose-Secrets: true' --check agent_settings.llm.api_key matches '^gAAAAA' --save F18.expose-modes/legacy-true
  control-agent-server api GET /api/settings --header 'X-Expose-Secrets: qa-bogus' --expect 400 \
    --check detail contains 'Invalid X-Expose-Secrets header value' --save F18.expose-modes/bogus
  ```
  No header gives `**********`, `plaintext` the stored value, `encrypted` and
  `true` a `gAAAAA...` Fernet token (the CLI prints it as
  `<redacted:encrypted>`), any other value 400.
- **Post back what GET returned (`F18.roundtrip`).** The encrypted token, then
  the redacted placeholder.
  ```sh
  TOKEN=$(control-agent-server api GET /api/settings --header 'X-Expose-Secrets: encrypted' --field agent_settings.llm.api_key --unsafe-unredacted)
  control-agent-server api PATCH /api/settings --json "{\"agent_settings_diff\": {\"llm\": {\"api_key\": \"$TOKEN\"}}}" \
    --expect 200 --check llm_api_key_is_set eq true --save F18.roundtrip/encrypted-back
  control-agent-server api GET /api/settings --header 'X-Expose-Secrets: plaintext' --check agent_settings.llm.api_key eq "$QA_F18_LLM_KEY"
  control-agent-server api PATCH /api/settings --json '{"agent_settings_diff": {"llm": {"api_key": "**********"}}}' \
    --expect 200 --check llm_api_key_is_set eq false --save F18.roundtrip/redacted-back
  control-agent-server api GET /api/settings --header 'X-Expose-Secrets: plaintext' --check agent_settings.llm.api_key missing \
    --check agent_settings.llm.model eq openai/qa-f18-model --save F18.roundtrip/after-redacted
  control-agent-server api PATCH /api/settings --json "{\"agent_settings_diff\": {\"llm\": {\"api_key\": \"$QA_F18_LLM_KEY\"}}}" \
    --expect 200 --check llm_api_key_is_set eq true
  ```
  The server decrypts the posted token, so the plaintext read still returns
  the original key. Posting `**********` clears the key (`api_key` null,
  `llm_api_key_is_set: false`) while the model stays; the last PATCH restores
  the key.
- **Sparse agent diff and unset (`F18.agent-diff-merge`).** Add two LLM fields,
  then remove them with `null`.
  ```sh
  control-agent-server api PATCH /api/settings --json '{"agent_settings_diff": {"llm": {"temperature": 0.3, "base_url": "http://127.0.0.1:9/v1"}}}' \
    --expect 200 --check agent_settings.llm.temperature eq 0.3 --check agent_settings.llm.base_url eq http://127.0.0.1:9/v1 \
    --check agent_settings.llm.model eq openai/qa-f18-model --check llm_api_key_is_set eq true --save F18.agent-diff-merge/sparse
  control-agent-server api GET /api/settings --header 'X-Expose-Secrets: plaintext' --check agent_settings.llm.temperature eq 0.3 \
    --check agent_settings.llm.base_url eq http://127.0.0.1:9/v1 --check agent_settings.llm.api_key eq "$QA_F18_LLM_KEY"
  control-agent-server api PATCH /api/settings --json '{"agent_settings_diff": {"llm": {"base_url": null, "temperature": null}}}' \
    --expect 200 --check agent_settings.llm.base_url missing --check agent_settings.llm.temperature missing \
    --check llm_api_key_is_set eq true --save F18.agent-diff-merge/unset
  control-agent-server api GET /api/settings --header 'X-Expose-Secrets: plaintext' --check agent_settings.llm.api_key eq "$QA_F18_LLM_KEY" \
    --check agent_settings.llm.model eq openai/qa-f18-model --check agent_settings.llm.base_url missing
  ```
  The sparse diff keeps `model` and the key; `null` resets `base_url` and
  `temperature` to their defaults (`null`).
- **Conversation settings (`F18.conversation-diff`).** Change two fields, then
  try a top-level `null` and an invalid value.
  ```sh
  control-agent-server api PATCH /api/settings --json '{"conversation_settings_diff": {"max_iterations": 77, "confirmation_mode": true}}' \
    --expect 200 --check conversation_settings.max_iterations eq 77 --check conversation_settings.confirmation_mode eq true \
    --check conversation_settings.security_analyzer eq llm --save F18.conversation-diff/patch
  control-agent-server api PATCH /api/settings --json '{"conversation_settings_diff": {"confirmation_mode": null}}' \
    --expect 422 --check detail eq 'Settings validation failed' --save F18.conversation-diff/top-level-null
  control-agent-server api PATCH /api/settings --json '{"conversation_settings_diff": {"max_iterations": 0}}' --expect 422
  control-agent-server api GET /api/settings --check conversation_settings.max_iterations eq 77 \
    --check conversation_settings.confirmation_mode eq true --save F18.conversation-diff/get
  ```
  The untouched `security_analyzer` keeps `llm`; both rejected PATCHes are 422
  and the GET still shows `77` and `true` (restored in `F18.persist-restart`).
- **Default budget per conversation (`F18.conversation-budget`).** Set a
  budget, try values the model refuses, then clear it.
  ```sh
  S="$AGENT_SERVER_VERIFY_RUN/home/.openhands/settings.json"
  MI=$(control-agent-server api GET /api/settings --check conversation_settings.max_budget_per_run eq null --field conversation_settings.max_iterations)
  control-agent-server api PATCH /api/settings --json '{"conversation_settings_diff": {"max_budget_per_run": 2.5}}' \
    --expect 200 --check conversation_settings.max_budget_per_run eq 2.5 --check conversation_settings.max_iterations eq "$MI" \
    --save F18.conversation-budget/set
  jq -e '.conversation_settings.max_budget_per_run == 2.5' "$S"
  for V in 0 -1 '"cheap"'; do
    control-agent-server api PATCH /api/settings --json "{\"conversation_settings_diff\": {\"max_budget_per_run\": $V}}" \
      --expect 422 --check detail eq 'Settings validation failed' --quiet
  done
  control-agent-server api GET /api/settings --check conversation_settings.max_budget_per_run eq 2.5 --save F18.conversation-budget/after-refusals
  control-agent-server api PATCH /api/settings --json '{"conversation_settings_diff": {"max_budget_per_run": null}}' \
    --expect 200 --check conversation_settings.max_budget_per_run eq null
  control-agent-server api GET /api/settings --check conversation_settings.max_budget_per_run eq null \
    --check conversation_settings.max_iterations eq "$MI" --save F18.conversation-budget/cleared
  jq -e '.conversation_settings.max_budget_per_run == null' "$S"
  ```
  The budget is stored in `settings.json` next to the other conversation
  settings (the untouched `max_iterations` keeps its value), `0`, `-1` and a string are each 422 and leave `2.5` in place,
  and `null` removes the limit. Only conversations created from the saved
  settings get it (the OpenAI gateway's, `F30.chat-settings-budget`);
  a conversation started with its own `StartConversationRequest` keeps the
  request's `max_budget_per_run`.
- **Opaque misc settings (`F18.misc-settings-merge`).** Merge twice, then null
  the whole key.
  ```sh
  control-agent-server api PATCH /api/settings --json '{"misc_settings_diff": {"qa_f18": {"theme": "dark", "keep": 1, "tags": ["a", "b"]}}}' \
    --expect 200 --check misc_settings.qa_f18.theme eq dark --check misc_settings.qa_f18.keep eq 1
  control-agent-server api PATCH /api/settings --json '{"misc_settings_diff": {"qa_f18": {"theme": "light", "tags": ["c"], "keep": null}}}' \
    --expect 200 --save F18.misc-settings-merge/merge
  control-agent-server api GET /api/settings --check misc_settings.qa_f18 eq '{"theme": "light", "tags": ["c"]}' --save F18.misc-settings-merge/get
  control-agent-server api PATCH /api/settings --json '{"misc_settings_diff": {"qa_f18": null}}' --expect 200 \
    --check misc_settings eq '{"qa_f18": null}' --save F18.misc-settings-merge/top-level-null
  control-agent-server api GET /api/settings --check misc_settings eq '{"qa_f18": null}'
  ```
  The nested `theme` is replaced, the list `["a", "b"]` becomes `["c"]`, the
  nested `null` removes `keep`. A top-level `null` is stored as `null`: a
  client cannot delete a top-level `misc_settings` key.
- **Rejected PATCH bodies (`F18.patch-validation`).** Empty, typo-only, a bad
  type next to a secret, and malformed pointers.
  ```sh
  control-agent-server api PATCH /api/settings --json '{}' --expect 400 --check detail contains 'At least one of' --save F18.patch-validation/empty
  control-agent-server api PATCH /api/settings --json '{"qa_typo": 1}' --expect 400 --save F18.patch-validation/unknown-key
  control-agent-server api PATCH /api/settings --json '{"agent_settings_diff": {"llm": {"temperature": "hot", "api_key": "qa-f18-leak-probe"}}}' \
    --expect 422 --check detail eq 'Settings validation failed' --check . not-contains qa-f18-leak-probe --save F18.patch-validation/bad-type
  control-agent-server api PATCH /api/settings --json '{"agent_settings_diff": "qa-not-an-object"}' --expect 422
  control-agent-server api PATCH /api/settings --json '{"active_profile": "bad name!"}' --expect 422 --save F18.patch-validation/bad-profile-name
  control-agent-server api PATCH /api/settings --json '{"active_agent_profile_id": "not-a-uuid"}' --expect 422
  control-agent-server api PATCH /api/settings --json '{"active_meta_profile": "bad/name"}' --expect 422
  control-agent-server api GET /api/settings --header 'X-Expose-Secrets: plaintext' --check agent_settings.llm.api_key eq "$QA_F18_LLM_KEY" \
    --check agent_settings.llm.temperature missing --check active_profile missing --check active_agent_profile_id missing --check active_meta_profile missing
  ```
  `{}` and a body of unknown keys are 400 `At least one of ...`; the bad
  type is 422 with the generic detail and no trace of the posted key; the
  pointer patterns are enforced (422). The final GET shows nothing changed.
- **Active LLM profile pointer (`F18.active-profile-pointer`).** Save an LLM
  profile (arrange), point settings at it, then at a missing one, then clear.
  ```sh
  control-agent-server api POST /api/profiles/qa-f18-llm --json '{"llm": {"model": "openai/qa-f18-profile-model", "api_key": "qa-f18-profile-key-91c2"}}' --expect 201
  control-agent-server api PATCH /api/settings --json '{"active_profile": "qa-f18-llm"}' --expect 200 --check active_profile eq qa-f18-llm \
    --check agent_settings.llm.model eq openai/qa-f18-profile-model --check llm_api_key_is_set eq true --save F18.active-profile-pointer/activate
  control-agent-server api GET /api/settings --header 'X-Expose-Secrets: plaintext' --check agent_settings.llm.api_key eq qa-f18-profile-key-91c2
  control-agent-server api GET /api/profiles --check active_profile eq qa-f18-llm --save F18.active-profile-pointer/profiles
  control-agent-server api PATCH /api/settings --json '{"active_profile": "qa-f18-nope"}' --expect 404 \
    --check detail eq "Profile 'qa-f18-nope' not found" --save F18.active-profile-pointer/unknown
  control-agent-server api GET /api/settings --check active_profile eq qa-f18-llm
  control-agent-server api PATCH /api/settings --json '{"active_profile": "qa-f18-llm", "agent_settings_diff": {"llm": {"model": "openai/qa-f18-explicit"}}}' \
    --expect 200 --check agent_settings.llm.model eq openai/qa-f18-explicit
  control-agent-server api PATCH /api/settings --json '{"active_profile": null}' --expect 200 --check active_profile missing \
    --check agent_settings.llm.model eq openai/qa-f18-explicit --save F18.active-profile-pointer/clear
  control-agent-server api GET /api/settings --check active_profile missing --check agent_settings.llm.model eq openai/qa-f18-explicit
  control-agent-server api GET /api/profiles --check active_profile missing --check profiles len-eq 1
  control-agent-server api PATCH /api/settings --json "{\"agent_settings_diff\": {\"llm\": {\"model\": \"openai/qa-f18-model\", \"api_key\": \"$QA_F18_LLM_KEY\"}}}" --expect 200
  control-agent-server api DELETE /api/profiles/qa-f18-llm --expect 200
  control-agent-server api GET /api/profiles --check active_profile missing --check profiles len-eq 0
  ```
  The pointer copies the profile's model and key into `agent_settings.llm`
  and `GET /api/profiles` agrees; the unknown name is 404 and leaves the
  pointer; an explicit `llm` diff in the same PATCH wins; `null` clears the
  pointer (both GETs agree, the profile itself stays) and keeps the LLM. The
  LLM and profile list are restored.
- **Agent kind switch (`F18.agent-kind-switch`).** To ACP and back.

  Requires: `F18.get-defaults`
  ```sh
  control-agent-server api POST /api/settings/mcp/qa-f18-switch --expect 201 \
    --json '{"transport": "http", "url": "https://example.invalid/mcp"}'
  control-agent-server api PATCH /api/settings --expect 200 \
    --json '{"agent_settings_diff": {"agent_context": {"load_memory": true}, "verification": {"critic_api_key": "qa-f18-critic"}}}'
  control-agent-server api PATCH /api/settings --json '{"agent_settings_diff": {"agent_kind": "acp", "acp_server": "claude-code"}}' \
    --expect 200 --check agent_settings.agent_kind eq acp --check agent_settings.acp_server eq claude-code \
    --check agent_settings.llm missing --check llm_api_key_is_set eq false \
    --check agent_settings.mcp_config.qa-f18-switch.url eq https://example.invalid/mcp \
    --check agent_settings.agent_context.load_memory eq true --check agent_settings.verification.critic_api_key exists \
    --save F18.agent-kind-switch/to-acp
  control-agent-server api GET /api/settings --check agent_settings.agent_kind eq acp --check conversation_settings.max_iterations eq 77
  control-agent-server api PATCH /api/settings --json '{"agent_settings_diff": {"agent_kind": "openhands"}}' --expect 200 \
    --check agent_settings.agent_kind eq openhands --check agent_settings.llm.model eq "$DEFAULT_MODEL" \
    --check llm_api_key_is_set eq false \
    --check agent_settings.mcp_config.qa-f18-switch.url eq https://example.invalid/mcp \
    --check agent_settings.agent_context.load_memory eq true --check agent_settings.verification.critic_api_key exists \
    --save F18.agent-kind-switch/back
  control-agent-server api GET /api/settings --header 'X-Expose-Secrets: plaintext' --check agent_settings.llm.api_key missing
  control-agent-server api PATCH /api/settings --json "{\"agent_settings_diff\": {\"llm\": {\"model\": \"openai/qa-f18-model\", \"api_key\": \"$QA_F18_LLM_KEY\"}}}" \
    --expect 200 --check llm_api_key_is_set eq true
  control-agent-server api DELETE /api/settings/mcp/qa-f18-switch --expect 200
  control-agent-server api PATCH /api/settings --expect 200 \
    --json '{"agent_settings_diff": {"agent_context": {"load_memory": false}, "verification": {"critic_api_key": null}}}'
  ```
  ACP settings have no `llm`, so the key is gone; switching back starts from
  fresh OpenHands defaults (the default model, no key), not from the old LLM.
  The MCP catalog, the memory flag and the critic key are not variant state
  and survive both switches.
  Conversation settings are untouched. The last PATCH restores the LLM.
- **Upsert, list and read a secret (`F18.secret-put-list-get`).** Create,
  list, read, overwrite, restore.
  ```sh
  control-agent-server api GET /api/settings/secrets --expect 200 --check secrets len-eq 0
  control-agent-server api PUT /api/settings/secrets --json "{\"name\": \"QA_F18_TOKEN\", \"value\": \"$QA_F18_SECRET\", \"description\": \"qa f18 token\"}" \
    --expect 200 --check name eq QA_F18_TOKEN --check description eq 'qa f18 token' --check value missing --save F18.secret-put-list-get/put
  control-agent-server api GET /api/settings/secrets --expect 200 --check secrets len-eq 1 --check secrets.0.name eq QA_F18_TOKEN \
    --check secrets.0.description eq 'qa f18 token' --check . not-contains "$QA_F18_SECRET" --save F18.secret-put-list-get/list
  control-agent-server api GET /api/settings/secrets/QA_F18_TOKEN --expect 200 --check . eq "$QA_F18_SECRET" \
    --check-header content-type contains text/plain --save F18.secret-put-list-get/get
  control-agent-server api PUT /api/settings/secrets --json '{"name": "QA_F18_TOKEN", "value": "qa-f18-secret-v2"}' --expect 200 --check description missing
  control-agent-server api GET /api/settings/secrets/QA_F18_TOKEN --expect 200 --check . eq qa-f18-secret-v2 --save F18.secret-put-list-get/get-overwritten
  control-agent-server api GET /api/settings/secrets --check secrets len-eq 1 --check secrets.0.description missing
  control-agent-server api PUT /api/settings/secrets --json "{\"name\": \"QA_F18_TOKEN\", \"value\": \"$QA_F18_SECRET\", \"description\": \"qa f18 token\"}" --expect 200
  ```
  PUT answers 200 with `{name, description}` and no value; the list has the
  name and description only; GET by name answers `text/plain` with the raw
  value. The second PUT replaces the value and, since it has no description,
  clears it. The last PUT restores both for later bullets.
- **Delete a secret (`F18.secret-delete`).** Create a throwaway secret, delete
  it twice.
  ```sh
  control-agent-server api PUT /api/settings/secrets --json '{"name": "QA_F18_DOOMED", "value": "qa-f18-doomed-value"}' --expect 200
  control-agent-server api DELETE /api/settings/secrets/QA_F18_DOOMED --expect 200 --check deleted eq true --save F18.secret-delete/delete
  control-agent-server api GET /api/settings/secrets/QA_F18_DOOMED --expect 404 --check detail eq 'Secret not found' --save F18.secret-delete/get-after
  control-agent-server api DELETE /api/settings/secrets/QA_F18_DOOMED --expect 404 --check detail eq 'Secret not found' --save F18.secret-delete/delete-again
  control-agent-server api GET /api/settings/secrets --check secrets len-eq 1 --check secrets not-contains QA_F18_DOOMED
  ```
  `{"deleted": true}`, then 404 `Secret not found` for both the read and the
  repeated delete; only `QA_F18_TOKEN` is listed.
- **Secret names (`F18.secret-name-validation`).** Invalid names on every
  route, a missing value, an unknown valid name.
  ```sh
  control-agent-server api GET /api/settings/secrets/1bad --expect 422 --check detail contains 'Invalid secret name format' --save F18.secret-name-validation/get
  control-agent-server api GET /api/settings/secrets/bad-name --expect 422
  control-agent-server api DELETE /api/settings/secrets/bad-name --expect 422 --save F18.secret-name-validation/delete
  control-agent-server api PUT /api/settings/secrets --json '{"name": "1bad", "value": "qa-f18-x"}' --expect 422 --save F18.secret-name-validation/put
  control-agent-server api PUT /api/settings/secrets --json "{\"name\": \"A$(printf 'a%.0s' $(seq 64))\", \"value\": \"qa-f18-x\"}" --expect 422
  LONG64="A$(printf 'a%.0s' $(seq 63))"
  control-agent-server api PUT /api/settings/secrets --json "{\"name\": \"$LONG64\", \"value\": \"qa-f18-x\"}" --expect 200 --check name eq "$LONG64"
  control-agent-server api GET "/api/settings/secrets/$LONG64" --expect 200 --check . eq qa-f18-x
  control-agent-server api DELETE "/api/settings/secrets/$LONG64" --expect 200 --check deleted eq true
  control-agent-server api PUT /api/settings/secrets --json '{"name": "QA_F18_NOVALUE"}' --expect 422 --save F18.secret-name-validation/no-value
  control-agent-server api GET /api/settings/secrets/QA_F18_UNKNOWN --expect 404 --check detail eq 'Secret not found'
  control-agent-server api GET /api/settings/secrets --check secrets len-eq 1
  ```
  Names starting with a digit, containing `-` or longer than 64 characters are
  422 `Invalid secret name format ...` (the docstrings say 400; the code says
  422), while a 64-character name is stored, read and deleted; a body without
  `value` is a request-validation 422; an unknown valid name is 404. Only
  `QA_F18_TOKEN` remains.
- **Encrypted at rest (`F18.encrypted-at-rest`).** Inspect both files.
  ```sh
  control-agent-server state cat home/.openhands/settings.json --check agent_settings.llm.api_key matches '^gAAAAA' \
    --check schema_version exists --not-contains "$QA_F18_LLM_KEY" --mode 600
  control-agent-server state cat home/.openhands/secrets.json --check custom_secrets.QA_F18_TOKEN.secret matches '^gAAAAA' \
    --check custom_secrets.QA_F18_TOKEN.description eq 'qa f18 token' --not-contains "$QA_F18_SECRET" --mode 600
  control-agent-server state grep openai/qa-f18-model --glob 'home/**/*'
  control-agent-server state grep QA_F18_TOKEN --glob 'home/**/*'
  control-agent-server state grep --env-value QA_F18_LLM_KEY --glob 'home/**/*' --expect-none
  control-agent-server state grep --env-value QA_F18_SECRET --glob 'home/**/*' --expect-none
  ```
  Both secret fields are `gAAAAA...` tokens and both files are `0600`. The
  glob does reach both files (the model and the secret's name are stored in
  clear and found), yet neither raw value appears anywhere under the run's
  `HOME`.
- **Secrets scoped by an agent profile (`F18.secret-scope-agent-profile`).**
  Add a second secret and two agent profiles (arrange) with different
  `secret_refs`.
  ```sh
  control-agent-server api PUT /api/settings/secrets --json '{"name": "QA_F18_OTHER", "value": "qa-f18-other-value"}' --expect 200
  control-agent-server api POST /api/agent-profiles/qa-f18-scoped --json '{"llm_profile_ref": "qa-f18-llm", "secret_refs": ["QA_F18_TOKEN"]}' --expect 201
  control-agent-server api POST /api/agent-profiles/qa-f18-none --json '{"llm_profile_ref": "qa-f18-llm", "secret_refs": []}' --expect 201
  control-agent-server api POST /api/agent-profiles/qa-f18-all --json '{"llm_profile_ref": "qa-f18-llm"}' --expect 201
  SCOPED=$(control-agent-server api GET /api/agent-profiles/qa-f18-scoped --field profile.id)
  NONE=$(control-agent-server api GET /api/agent-profiles/qa-f18-none --field profile.id)
  ALL=$(control-agent-server api GET /api/agent-profiles/qa-f18-all --check profile.secret_refs missing --field profile.id)
  control-agent-server api GET /api/settings/secrets --query "agent_profile_id=$SCOPED" --expect 200 --check secrets len-eq 1 \
    --check secrets.0.name eq QA_F18_TOKEN --save F18.secret-scope-agent-profile/scoped
  control-agent-server api GET /api/settings/secrets --query "agent_profile_id=$NONE" --expect 200 --check secrets len-eq 0 --save F18.secret-scope-agent-profile/none
  control-agent-server api GET /api/settings/secrets --query "agent_profile_id=$ALL" --expect 200 --check secrets len-eq 2 --save F18.secret-scope-agent-profile/all
  control-agent-server api GET /api/settings/secrets --expect 200 --check secrets len-eq 2
  control-agent-server api GET /api/settings/secrets --query agent_profile_id=00000000-0000-4000-8000-0000000000f1 --expect 404 \
    --check detail eq 'Agent profile not found' --save F18.secret-scope-agent-profile/unknown
  control-agent-server api DELETE /api/agent-profiles/qa-f18-scoped --expect 200
  control-agent-server api DELETE /api/agent-profiles/qa-f18-none --expect 200
  control-agent-server api DELETE /api/agent-profiles/qa-f18-all --expect 200
  control-agent-server api DELETE /api/settings/secrets/QA_F18_OTHER --expect 200
  control-agent-server api GET /api/settings --check active_agent_profile_id missing
  ```
  `secret_refs: ["QA_F18_TOKEN"]` lists only that secret, `[]` lists none,
  a profile without `secret_refs` (null, "all") and no filter both list two;
  an unknown id is 404. The profiles and the second secret are removed and no
  agent profile became active.
- **SDK consumer (`F18.sdk-remote-workspace`).** `RemoteWorkspace` lists the
  secrets as `LookupSecret`s, resolves one, and builds the LLM from settings.
  ```sh
  control-agent-server exec --env QA_F18_SECRET="$QA_F18_SECRET" --env QA_F18_LLM_KEY="$QA_F18_LLM_KEY" --env OPENHANDS_SUPPRESS_BANNER=1 \
    --expect-output QA_F18_SDK_OK --save F18.sdk-remote-workspace/probe -- .venv/bin/python "$F18/sdk_probe.py"
  ```
  The program prints `QA_F18_SDK_OK ['QA_F18_TOKEN']`: the `LookupSecret` URL
  is `<server>/api/settings/secrets/QA_F18_TOKEN`, it resolves over HTTP to
  the stored value, and `get_llm()` returns `openai/qa-f18-model` with the
  stored key (read with `X-Expose-Secrets: plaintext`).
- **SDK clones with the stored token (`F18.sdk-clone-repos`).** Translated:
  "GitHub" and "GitLab" here are two local bare repositories. A private git
  config (`GIT_CONFIG_GLOBAL`, passed to the program only) rewrites
  `https://qa-f18-gh-token@github.com/` and the anonymous
  `https://gitlab.com/` to them, so the GitHub clone succeeds only if the URL
  carries the token the server stored, and the GitLab clone only if it
  carries none. Store `GITHUB_TOKEN` (arrange), run the program, delete it.
  ```sh
  G="$F18/git"
  rm -rf "$G" "$F18/clones"
  mkdir -p "$G/src"
  git -C "$G/src" init -q -b main
  printf 'qa f18 clone fixture\n' > "$G/src/README.md"
  git -C "$G/src" add README.md
  git -C "$G/src" -c user.name=qa-f18 -c user.email=qa-f18@example.invalid commit -q -m 'qa f18 clone fixture'
  git clone -q --bare "$G/src" "$G/gh/qa-owner/qa-gh-repo"
  git clone -q --bare "$G/src" "$G/gl/qa-owner/qa-gl-repo.git"
  printf '[url "file://%s/gh/"]\n\tinsteadOf = https://qa-f18-gh-token@github.com/\n[url "file://%s/gl/"]\n\tinsteadOf = https://gitlab.com/\n' "$G" "$G" > "$F18/gitconfig"
  control-agent-server api GET /api/settings/secrets --check secrets not-contains GITHUB_TOKEN --check secrets not-contains GITLAB_TOKEN
  control-agent-server api PUT /api/settings/secrets --json '{"name": "GITHUB_TOKEN", "value": "qa-f18-gh-token"}' --expect 200
  control-agent-server exec --env GIT_CONFIG_GLOBAL="$F18/gitconfig" --env GIT_CONFIG_NOSYSTEM=1 --env GIT_TERMINAL_PROMPT=0 \
    --env QA_F18_CLONES="$F18/clones" --env OPENHANDS_SUPPRESS_BANNER=1 --timeout 120 \
    --expect-output QA_F18_CLONE_OK --save F18.sdk-clone-repos/program -- .venv/bin/python "$F18/sdk_clone.py"
  test "$(git -C "$F18/clones/qa-gl-repo" log -1 --format=%s)" = 'qa f18 clone fixture'
  control-agent-server api DELETE /api/settings/secrets/GITHUB_TOKEN --expect 200
  control-agent-server api GET /api/settings/secrets --check secrets len-eq 1 --check secrets.0.name eq QA_F18_TOKEN
  ```
  The program prints `QA_F18_CLONE_OK ['qa-gh-repo', 'qa-gl-repo']`:
  `_get_secret_value` returns the stored `GITHUB_TOKEN` and `None` for the
  missing `GITLAB_TOKEN`, both clones succeed into directories named after
  the repositories (the short `owner/repo` form with `provider: gitlab` gets
  `.git` appended), and `get_repos_context()` names both. The secret is gone
  again afterwards.
- **TypeScript client (`F18.ts-client`).** Save an agent profile that scopes
  `QA_F18_TS` (arrange), run the `SettingsClient` program, then read the
  server's own view.
  ```sh
  test -f clients/typescript/dist/clients.js || (cd clients/typescript && npm ci && npm run build)
  control-agent-server api POST /api/agent-profiles/qa-f18-ts --json '{"llm_profile_ref": "qa-f18-llm", "secret_refs": ["QA_F18_TS"]}' --expect 201
  TSPROF=$(control-agent-server api GET /api/agent-profiles/qa-f18-ts --field profile.id)
  control-agent-server exec --env QA_F18_LLM_KEY="$QA_F18_LLM_KEY" --env QA_F18_TS_PROFILE="$TSPROF" --timeout 120 \
    --expect-output QA_F18_TS_OK --save F18.ts-client/program -- node "$F18/ts_settings.mjs"
  control-agent-server api GET /api/settings/secrets --check secrets len-eq 1 --check secrets.0.name eq QA_F18_TOKEN --save F18.ts-client/secrets-after
  control-agent-server api GET /api/settings --header 'X-Expose-Secrets: plaintext' --check agent_settings.llm.temperature missing \
    --check agent_settings.llm.api_key eq "$QA_F18_LLM_KEY" --save F18.ts-client/settings-after
  control-agent-server api DELETE /api/agent-profiles/qa-f18-ts --expect 200
  control-agent-server api GET /api/settings --check active_agent_profile_id missing
  ```
  The program prints `QA_F18_TS_OK`: both schemas load; `getSettings()`
  returns `**********`, `plaintext` the stored key and `encrypted` a
  `gAAAAA...` token; `updateSettings` answers redacted with the new
  `temperature`, a plaintext read shows it next to the untouched key, and a
  `null` unsets it; the secret round-trips through `upsertSecret`,
  `listSecrets` (names and descriptions only, and only `QA_F18_TS` with
  `agentProfileId`), `getSecret` (the raw text) and `deleteSecret`; then
  `getSecret` rejects with `HttpError` 404 `Secret not found`, a bad name
  with 422, and a client holding a wrong key with 401 `Unauthorized`.
  Afterwards the server lists only `QA_F18_TOKEN`, `temperature` is unset
  and the key unchanged.
- **Persistence across a restart (`F18.persist-restart`).** Restart with the
  same cipher key, read everything back, then restore the conversation
  settings.
  ```sh
  control-agent-server restart
  control-agent-server api GET /api/settings --header 'X-Expose-Secrets: plaintext' --expect 200 \
    --check agent_settings.llm.model eq openai/qa-f18-model --check agent_settings.llm.api_key eq "$QA_F18_LLM_KEY" \
    --check conversation_settings.max_iterations eq 77 --check conversation_settings.confirmation_mode eq true \
    --check misc_settings eq '{"qa_f18": null}' --save F18.persist-restart/settings
  control-agent-server api GET /api/settings/secrets/QA_F18_TOKEN --expect 200 --check . eq "$QA_F18_SECRET" --save F18.persist-restart/secret
  control-agent-server api GET /api/settings/secrets --check secrets len-eq 1 --check secrets.0.description eq 'qa f18 token'
  control-agent-server api PATCH /api/settings --json '{"conversation_settings_diff": {"max_iterations": 500, "confirmation_mode": false}}' \
    --expect 200 --check conversation_settings.max_iterations eq 500 --check conversation_settings.confirmation_mode eq false
  ```
  Every value written before the restart reads back unchanged.
- **Experimental features (`F18.experimental-features`).** List them and try
  to switch one the server does not know.
  ```sh
  S="$AGENT_SERVER_VERIFY_RUN/home/.openhands/settings.json"
  SUM=$({ cat "$S" 2>/dev/null || true; } | sha256sum)
  control-agent-server api GET /api/settings/experimental --expect 200 --check . len-eq 7 --check 0.key eq ask_user \
    --check 0.label eq 'Decision cards' --check 0.description exists --check 0.enabled eq false \
    --check 1.key eq message_edits --check 1.enabled eq false \
    --check 2.key eq factories --check 2.label eq 'Factories' --check 2.enabled eq false \
    --check 3.key eq factory_dashboards --check 3.label eq 'Factory dashboards' --check 3.description contains 'Needs Factories' \
    --check 3.enabled eq false --check 4.key eq projects --check 4.enabled eq false \
    --check 5.key eq marketplace --check 5.label eq Marketplace --check 5.enabled eq false \
    --check 6.key eq message_queue --check 6.label eq 'Queue messages' --check 6.enabled eq false --save F18.experimental-features/list
  control-agent-server api PATCH /api/settings/experimental/qa_f18_unknown --json '{"enabled": true}' --expect 404 \
    --check detail eq 'Unknown experimental feature: qa_f18_unknown' --save F18.experimental-features/unknown
  control-agent-server api PATCH /api/settings/experimental/qa_f18_unknown --json '{}' --expect 422
  control-agent-server api GET /api/settings/experimental --auth none --expect 401
  control-agent-server api PATCH /api/settings/experimental/ask_user --auth none --json '{"enabled": true}' --expect 401
  test "$SUM" = "$({ cat "$S" 2>/dev/null || true; } | sha256sum)"
  if test -e "$S"; then jq -e '.experimental_features | . == {} or . == {"factories": false}' "$S"; fi
  ```
  The list holds `ask_user` (F40 switches it), `message_edits` (F39 switches
  it), `factories`, `factory_dashboards` (a factory's Overview cards; its
  description says it needs Factories on, but the server does not enforce
  that), `projects` (F36), `marketplace` and `message_queue` (both
  client-only: no tools or routes), in that order (`factory_dashboards` right
  after `factories`), all off, as
  `{key, label, description, enabled}`. A key the server does not know is a
  404, and neither the reads nor the refused switches create or change
  `settings.json`; once other bullets saved it, its `experimental_features`
  holds only the switches made earlier (`{}`, or `{"factories": false}` after
  `F18.ts-client` turned `factories` on and off again).
- **Switch every feature (`F18.experimental-switch`).** Turn each one on,
  restart, and turn each one off again.
  Requires: `F18.experimental-features`
  ```sh
  S="$AGENT_SERVER_VERIFY_RUN/home/.openhands/settings.json"
  QA_FLAGS='ask_user message_edits factories factory_dashboards projects marketplace message_queue'
  control-agent-server api PATCH /api/settings/experimental/factories --json '{"enabled": true}' --expect 200 \
    --check key eq factories --check label eq Factories --check enabled eq true --save F18.experimental-switch/factories
  control-agent-server api PATCH /api/settings/experimental/factory_dashboards --json '{"enabled": true}' --expect 200 \
    --check key eq factory_dashboards --check label eq 'Factory dashboards' --check enabled eq true \
    --save F18.experimental-switch/factory-dashboards
  FC=$(control-agent-server conversation start --no-run --placeholder-agent --tools none --no-autotitle --print-id)
  control-agent-server api GET "/api/conversations/$FC" --check agent.tools len-eq 0
  for K in $QA_FLAGS; do
    control-agent-server api PATCH "/api/settings/experimental/$K" --json '{"enabled": true}' --expect 200 \
      --check key eq "$K" --check enabled eq true --quiet
  done
  control-agent-server api GET /api/settings/experimental --expect 200 --check . len-eq 7 --check . not-contains '"enabled": false' \
    --save F18.experimental-switch/all-on
  jq -e '.experimental_features == {"ask_user": true, "message_edits": true, "factories": true, "factory_dashboards": true, "projects": true, "marketplace": true, "message_queue": true}' "$S"
  control-agent-server restart
  control-agent-server api GET /api/settings/experimental --expect 200 --check . not-contains '"enabled": false' \
    --save F18.experimental-switch/after-restart
  control-agent-server api GET /api/projects --expect 200
  for K in $QA_FLAGS; do
    control-agent-server api PATCH "/api/settings/experimental/$K" --json '{"enabled": false}' --expect 200 \
      --check key eq "$K" --check enabled eq false --quiet
  done
  control-agent-server api GET /api/settings/experimental --expect 200 --check . not-contains '"enabled": true' \
    --save F18.experimental-switch/all-off
  jq -e '.experimental_features | length == 7 and all(.[]; . == false)' "$S"
  control-agent-server api GET /api/projects --expect 404
  ```
  `factories` and `factory_dashboards` add no tool to a new conversation. Each switch is
  saved under its key, survives a restart, and is stored as `false` once
  turned off (the key stays in the file). `/api/projects` (F36) follows the
  `projects` switch on the same requests.
- **Edits on disk (`F18.experimental-file-changes`).** Another process
  rewrites `settings.json` while the server runs.
  Requires: `F18.experimental-switch`
  ```sh
  S="$AGENT_SERVER_VERIFY_RUN/home/.openhands/settings.json"
  control-agent-server api PATCH /api/settings/experimental/projects --json '{"enabled": true}' --expect 200
  control-agent-server api GET /api/projects --expect 200
  jq '.experimental_features.projects = false' "$S" > "$F18/qa-flags.json"
  cat "$F18/qa-flags.json" > "$S"
  control-agent-server api GET /api/projects --expect 404 --check detail eq 'Projects are turned off' --save F18.experimental-file-changes/edited-off
  control-agent-server api GET /api/settings/experimental --check 4.key eq projects --check 4.enabled eq false
  jq '.experimental_features.projects = true' "$S" > "$F18/qa-flags.json"
  cat "$F18/qa-flags.json" > "$S"
  control-agent-server api GET /api/projects --expect 200 --save F18.experimental-file-changes/edited-on
  cp "$S" "$F18/qa-flags.bak"
  printf '{"qa-f18-flags' > "$S"
  control-agent-server api GET /api/projects --expect 404 --check detail eq 'Projects are turned off' --save F18.experimental-file-changes/corrupted
  cp "$F18/qa-flags.bak" "$S"
  control-agent-server api GET /api/projects --expect 200 --save F18.experimental-file-changes/restored
  control-agent-server api PATCH /api/settings/experimental/projects --json '{"enabled": false}' --expect 200
  control-agent-server api GET /api/projects --expect 404
  ```
  No stale switch is served: each edit (one byte shorter or longer, a new
  modification time) shows on the next request, an unreadable file reads as
  off, and the restored file as on. `projects` ends off.
- **Upgrade from the latest release (`F18.upgrade-from-release`).** A second
  run starts on the newest release tag, saves settings as a user of that
  release would, and is restarted on this checkout over the same state.
  ```sh
  HERE="${AGENT_SERVER_VERIFY_CHECKOUT:-$PWD}"
  TAG=$(git -C "$HERE" describe --tags --abbrev=0 --match 'v*' 2>/dev/null) ||
    TAG=$(git -C "$HERE" ls-remote --tags --refs --sort=-v:refname origin 'v*' | sed -n '1s|.*refs/tags/||p')
  test -n "$TAG"
  REL="$F18/release-$TAG"
  git -C "$HERE" worktree add --detach "$REL" "$TAG" >/dev/null 2>&1 ||
    git clone -q --depth 1 --branch "$TAG" "$(git -C "$HERE" remote get-url origin)" "$REL"
  UP=$(control-agent-server launch --new --name f18-upgrade --checkout "$REL" --timeout 900 --print-run)
  trap 'control-agent-server stop --run "$UP" >/dev/null; git -C "$HERE" worktree remove --force "$REL" 2>/dev/null || rm -rf "$REL"' EXIT
  control-agent-server api PATCH /api/settings --run "$UP" --json '{"agent_settings_diff": {"llm": {"model": "openai/qa-f18-upgrade", "api_key": "qa-f18-upgrade-key"}}, "conversation_settings_diff": {"max_iterations": 77}, "misc_settings_diff": {"qa_f18": "from-release"}}' --expect 200
  control-agent-server api PUT /api/settings/secrets --run "$UP" --json '{"name": "QA_F18_UPGRADE", "value": "qa-f18-upgrade-secret"}' --expect 200
  BEFORE=$(sha256sum "$UP/home/.openhands/settings.json" "$UP/home/.openhands/secrets.json")
  control-agent-server restart --run "$UP" --checkout "$HERE"
  control-agent-server api GET /api/settings --run "$UP" --header 'X-Expose-Secrets: plaintext' --expect 200 \
    --check agent_settings.llm.model eq openai/qa-f18-upgrade --check agent_settings.llm.api_key eq qa-f18-upgrade-key \
    --check conversation_settings.max_iterations eq 77 --check misc_settings.qa_f18 eq from-release --save F18.upgrade-from-release/settings
  control-agent-server api GET /api/settings/secrets/QA_F18_UPGRADE --run "$UP" --expect 200 --check . eq qa-f18-upgrade-secret
  control-agent-server api GET /api/settings/experimental --run "$UP" --expect 200 --check 0.key eq ask_user \
    --check 0.enabled eq false --save F18.upgrade-from-release/experimental
  test "$BEFORE" = "$(sha256sum "$UP/home/.openhands/settings.json" "$UP/home/.openhands/secrets.json")"
  ```
  Everything the release saved reads back unchanged on this checkout, and
  reading it does not rewrite `settings.json` or `secrets.json` (same
  checksums). The first launch of a release worktree builds its environment
  with `uv`, which needs the package index and can take minutes. A shallow
  clone without tags (a CI or cloud checkout) has no tag to describe or to
  add as a worktree: the recipe then takes the newest `v*` tag from the
  remote and clones it into the run (`network`).
- **Corrupted files (`F18.corrupted-files`).** Back up both files, overwrite
  them with broken JSON, drive every route, restore (an `EXIT` trap also
  restores them if a step fails).

  Requires: `F18.get-defaults`, `F18.patch-llm`, `F18.secret-put-list-get`
  ```sh
  P="$AGENT_SERVER_VERIFY_RUN/home/.openhands"
  cp "$P/settings.json" "$F18/settings.json.bak"
  cp "$P/secrets.json" "$F18/secrets.json.bak"
  trap 'cp "$F18/settings.json.bak" "$P/settings.json"; cp "$F18/secrets.json.bak" "$P/secrets.json"' EXIT
  cat > "$P/settings.json" <<'EOF'
  {"qa-f18-corrupt":
  EOF
  cat > "$P/secrets.json" <<'EOF'
  {"custom_secrets": [qa-f18-corrupt
  EOF
  control-agent-server api GET /api/settings --expect 409 \
    --check detail eq 'Settings file is corrupted or encrypted with a different key' --save F18.corrupted-files/get-settings
  control-agent-server api GET /api/settings --header 'X-Expose-Secrets: plaintext' --expect 409 \
    --check detail eq 'Settings file is corrupted or encrypted with a different key'
  control-agent-server api PATCH /api/settings --json '{"misc_settings_diff": {"qa_f18_probe": 1}}' --expect 409 \
    --check detail contains 'Settings file is corrupted or encrypted with a different key' --save F18.corrupted-files/patch
  control-agent-server api GET /api/settings/experimental --expect 200 --check 0.enabled eq false
  control-agent-server api PATCH /api/settings/experimental/ask_user --json '{"enabled": true}' --expect 409 \
    --check detail eq 'Settings file is corrupted or encrypted with a different key' --save F18.corrupted-files/patch-experimental
  control-agent-server state cat home/.openhands/settings.json --contains qa-f18-corrupt
  control-agent-server api GET /api/settings/secrets --expect 200 --check secrets len-eq 0 --save F18.corrupted-files/list-secrets
  control-agent-server api GET /api/settings/secrets/QA_F18_TOKEN --expect 404
  control-agent-server api PUT /api/settings/secrets --json '{"name": "QA_F18_PROBE", "value": "qa-f18-probe"}' --expect 500 \
    --check exception contains 'Secrets file is corrupted or encrypted with a different key' --save F18.corrupted-files/put-secret
  control-agent-server api DELETE /api/settings/secrets/QA_F18_TOKEN --expect 500 --save F18.corrupted-files/delete-secret
  control-agent-server state cat home/.openhands/secrets.json --contains qa-f18-corrupt
  cp "$F18/settings.json.bak" "$P/settings.json"
  cp "$F18/secrets.json.bak" "$P/secrets.json"
  control-agent-server api GET /api/settings --header 'X-Expose-Secrets: plaintext' --check agent_settings.llm.api_key eq "$QA_F18_LLM_KEY"
  control-agent-server api GET /api/settings/secrets/QA_F18_TOKEN --expect 200 --check . eq "$QA_F18_SECRET" --save F18.corrupted-files/restored
  ```
  A broken `settings.json` is refused rather than read as defaults: GET
  (with or without `X-Expose-Secrets`) and both PATCH routes answer 409
  `Settings file is corrupted or encrypted with a different key`, and
  nothing overwrites it. The experimental list still answers 200 with
  every feature off. A broken `secrets.json` lists
  nothing and hides every value (404); PUT and DELETE refuse with 500 (the
  reason is in `exception`). Neither file was touched, and restoring them
  restores the values without a restart.
- **Unreadable is not missing (`F18.settings-unreadable-vs-missing`).**
  Replace `settings.json` with an empty file, then with valid JSON of the
  wrong shape, then remove it, and put the original back at the end.

  Requires: `F18.get-defaults`, `F18.patch-llm`
  ```sh
  P="$AGENT_SERVER_VERIFY_RUN/home/.openhands"
  cp -p "$P/settings.json" "$F18/settings.json.shape-bak"
  trap 'cp -p "$F18/settings.json.shape-bak" "$P/settings.json"' EXIT
  : > "$P/settings.json"
  control-agent-server api GET /api/settings --expect 409 \
    --check detail eq 'Settings file is corrupted or encrypted with a different key' --save F18.settings-unreadable-vs-missing/empty
  printf '{"agent_settings": 5}' > "$P/settings.json"
  control-agent-server api GET /api/settings --expect 409 \
    --check detail eq 'Settings file is corrupted or encrypted with a different key' --save F18.settings-unreadable-vs-missing/wrong-shape
  test "$(cat "$P/settings.json")" = '{"agent_settings": 5}'
  rm "$P/settings.json"
  control-agent-server api GET /api/settings --expect 200 --check llm_api_key_is_set eq false \
    --check agent_settings.llm.model eq "$DEFAULT_MODEL" --save F18.settings-unreadable-vs-missing/missing
  control-agent-server api PATCH /api/settings --json '{"misc_settings_diff": {"qa_f18_missing": 1}}' --expect 200
  control-agent-server state cat home/.openhands/settings.json --check misc_settings.qa_f18_missing eq 1
  cp -p "$F18/settings.json.shape-bak" "$P/settings.json"
  control-agent-server api GET /api/settings --header 'X-Expose-Secrets: plaintext' --check agent_settings.llm.api_key eq "$QA_F18_LLM_KEY"
  ```
  An empty file and `{"agent_settings": 5}` (parses, fails validation)
  are both 409 and stay on disk as written. With no file at all, GET is
  200 with the defaults (no key, the default model), and a PATCH creates
  the file. Putting the original back restores the stored key without a
  restart.
- **No cipher (`F18.no-cipher`).** A second run with no `OH_SECRET_KEY` and
  no session key (`launch --no-auth --no-secret-key`), stopped when the
  bullet ends.
  ```sh
  NOCIPHER=$(control-agent-server launch --new --no-auth --no-secret-key --name f18-nocipher --print-run)
  trap 'control-agent-server stop --run "$NOCIPHER" >/dev/null' EXIT
  control-agent-server api PATCH /api/settings --run "$NOCIPHER" --json '{"agent_settings_diff": {"llm": {"api_key": "qa-f18-nocipher-key"}}}' \
    --expect 200 --check llm_api_key_is_set eq true
  control-agent-server api PUT /api/settings/secrets --run "$NOCIPHER" --json '{"name": "QA_F18_NOCIPHER", "value": "qa-f18-nocipher-secret"}' --expect 200
  control-agent-server api GET /api/settings --run "$NOCIPHER" --header 'X-Expose-Secrets: encrypted' --expect 503 \
    --check exception contains 'OH_SECRET_KEY is not configured' --save F18.no-cipher/encrypted
  control-agent-server api GET /api/settings --run "$NOCIPHER" --header 'X-Expose-Secrets: plaintext' --expect 200 \
    --check agent_settings.llm.api_key eq qa-f18-nocipher-key --save F18.no-cipher/plaintext
  control-agent-server api GET /api/settings/secrets/QA_F18_NOCIPHER --run "$NOCIPHER" --auth none --expect 200 \
    --check . eq qa-f18-nocipher-secret --save F18.no-cipher/secret-without-key
  control-agent-server state cat home/.openhands/settings.json --run "$NOCIPHER" --check agent_settings.llm.api_key eq qa-f18-nocipher-key --mode 600
  control-agent-server state cat home/.openhands/secrets.json --run "$NOCIPHER" \
    --check custom_secrets.QA_F18_NOCIPHER.secret eq qa-f18-nocipher-secret --mode 600
  ```
  `encrypted` is 503 (`detail` rewritten to `Internal Server Error`, the
  reason in `exception`), `plaintext` still works, both files hold the raw
  values (still `0600`; the server logs `Saving ... in PLAINTEXT (no cipher
  configured)`), and without session keys anyone can read a secret's value.
- **Any secret key string (`F18.secret-key-any-value`).** A second run
  whose `OH_SECRET_KEY` is 64 `a` characters (its SHA-256 in standard base64,
  `/+BU/nrgy23G...`, holds both `/` and `+`), stopped when the bullet ends.
  ```sh
  AKEY=$(printf 'a%.0s' $(seq 64))
  ANYKEY=$(control-agent-server launch --new --name f18-anykey --env "OH_SECRET_KEY=$AKEY" --print-run)
  trap 'control-agent-server stop --run "$ANYKEY" >/dev/null' EXIT
  control-agent-server api PATCH /api/settings --run "$ANYKEY" --json '{"agent_settings_diff": {"llm": {"model": "openai/qa-f18-anykey", "api_key": "qa-f18-anykey-llm"}}}' \
    --expect 200 --check llm_api_key_is_set eq true --save F18.secret-key-any-value/patch
  control-agent-server api PUT /api/settings/secrets --run "$ANYKEY" --json '{"name": "QA_F18_ANYKEY", "value": "qa-f18-anykey-secret"}' --expect 200
  control-agent-server state cat home/.openhands/settings.json --run "$ANYKEY" --check agent_settings.llm.api_key matches '^gAAAAA' --mode 600
  control-agent-server state cat home/.openhands/secrets.json --run "$ANYKEY" --check custom_secrets.QA_F18_ANYKEY.secret matches '^gAAAAA' --mode 600
  control-agent-server api GET /api/settings --run "$ANYKEY" --header 'X-Expose-Secrets: encrypted' --expect 200 \
    --check agent_settings.llm.api_key matches '^gAAAAA' --save F18.secret-key-any-value/encrypted
  control-agent-server exec --run "$ANYKEY" --env QA_F18_STORE="$ANYKEY/home/.openhands" --env QA_F18_AKEY="$AKEY" --env OPENHANDS_SUPPRESS_BANNER=1 \
    --expect-output 'QA_F18_DECRYPTED qa-f18-anykey-llm qa-f18-anykey-secret' --save F18.secret-key-any-value/decrypt -- .venv/bin/python -c \
    'import json, os; from openhands.sdk.utils.cipher import Cipher; c = Cipher(os.environ["QA_F18_AKEY"]); d = os.environ["QA_F18_STORE"]; s = json.load(open(d + "/settings.json")); t = json.load(open(d + "/secrets.json")); print("QA_F18_DECRYPTED", c.decrypt(s["agent_settings"]["llm"]["api_key"]).get_secret_value(), c.decrypt(t["custom_secrets"]["QA_F18_ANYKEY"]["secret"]).get_secret_value())'
  control-agent-server api GET /api/settings --run "$ANYKEY" --header 'X-Expose-Secrets: plaintext' --expect 200 \
    --check agent_settings.llm.api_key eq qa-f18-anykey-llm --save F18.secret-key-any-value/plaintext
  control-agent-server api GET /api/settings/secrets/QA_F18_ANYKEY --run "$ANYKEY" --expect 200 --check . eq qa-f18-anykey-secret
  control-agent-server restart --run "$ANYKEY"
  control-agent-server api GET /api/settings --run "$ANYKEY" --header 'X-Expose-Secrets: plaintext' --expect 200 \
    --check agent_settings.llm.api_key eq qa-f18-anykey-llm --check agent_settings.llm.model eq openai/qa-f18-anykey --save F18.secret-key-any-value/after-restart
  control-agent-server api GET /api/settings/secrets/QA_F18_ANYKEY --run "$ANYKEY" --expect 200 --check . eq qa-f18-anykey-secret --save F18.secret-key-any-value/secret-after-restart
  control-agent-server stop --run "$ANYKEY"
  ```
  Both writes succeed and both files hold Fernet tokens (`0600`) that the
  SDK's `Cipher` built from the same 64-character key decrypts to the stored
  values; the `encrypted` read is a Fernet token, `plaintext` and the
  raw secret route return the values, and after a restart (the `--env` key
  sticks to it) both read back unchanged.
- **Placeholder secret value (`F18.secret-empty-value`).** PUT the
  redaction placeholder over an existing secret, which is what a form that
  only edits the description sends back.
  Requires: `F18.secret-put-list-get`
  ```sh
  restore_token() {
    control-agent-server api PUT /api/settings/secrets --json "{\"name\": \"QA_F18_TOKEN\", \"value\": \"$QA_F18_SECRET\", \"description\": \"qa f18 token\"}" --expect 200 >/dev/null
  }
  trap 'restore_token || true' EXIT
  control-agent-server api GET /api/settings/secrets/QA_F18_TOKEN --expect 200 --check . eq "$QA_F18_SECRET"
  control-agent-server api PUT /api/settings/secrets --json '{"name": "QA_F18_TOKEN", "value": "**********", "description": "qa f18 edited"}' \
    --expect 422 --check detail len-eq 1 --check detail.0.loc eq '["body", "value"]' --check detail.0.type eq value_error \
    --check detail.0.msg eq 'Value error, The secret must be a real value, not blank or redacted' --save F18.secret-empty-value/put-placeholder
  control-agent-server api GET /api/settings/secrets/QA_F18_TOKEN --expect 200 --check . eq "$QA_F18_SECRET" --save F18.secret-empty-value/get-after-placeholder
  control-agent-server api GET /api/settings/secrets --check secrets contains QA_F18_TOKEN --check . not-contains 'qa f18 edited'
  ```
  The value reads back before the PUT (the control). The placeholder PUT is
  refused with a standard validation 422: `detail` is a one-entry list with
  `loc` `["body", "value"]`, `type` `value_error` and `msg`
  `Value error, The secret must be a real value, not blank or redacted`; the stored value and description are untouched.
  Accepting it would wipe the value (`CustomSecret`'s validator turns
  `**********` and `""` into `null`), leaving a listed secret whose read is
  404. The trap puts the secret back in case the PUT ever succeeds.
- **Empty secret value (`F18.secret-empty-value`).** PUT a new secret whose
  value is the empty string, then one that is only whitespace.
  Requires: `F18.secret-put-list-get`
  ```sh
  trap 'control-agent-server api DELETE /api/settings/secrets/QA_F18_EMPTY --expect 200,404 >/dev/null || true' EXIT
  control-agent-server api GET /api/settings/secrets --check secrets contains QA_F18_TOKEN --check secrets not-contains QA_F18_EMPTY
  control-agent-server api GET /api/settings/secrets/QA_F18_TOKEN --expect 200 --check . eq "$QA_F18_SECRET"
  control-agent-server api PUT /api/settings/secrets --json '{"name": "QA_F18_EMPTY", "value": ""}' \
    --expect 422 --check detail.0.loc eq '["body", "value"]' --check detail.0.msg eq 'Value error, The secret must be a real value, not blank or redacted' --save F18.secret-empty-value/put-empty
  control-agent-server api PUT /api/settings/secrets --json '{"name": "QA_F18_EMPTY", "value": "   "}' --expect 422 --check detail.0.msg eq 'Value error, The secret must be a real value, not blank or redacted'
  control-agent-server api GET /api/settings/secrets --check secrets not-contains QA_F18_EMPTY --save F18.secret-empty-value/list-empty
  control-agent-server api GET /api/settings/secrets/QA_F18_EMPTY --expect 404
  ```
  A listed secret is readable (the control: `QA_F18_TOKEN`). An empty or
  blank value is refused with 422 and leaves nothing behind: the name is not
  listed and a read is 404; the 422 body is the same validation entry as for
  the placeholder. The trap deletes it in case a PUT succeeds.
- **Dangling agent-profile pointer (`F18.dangling-pointers`).** The
  activate route, and PATCH itself for an LLM profile name, refuse targets
  that do not exist; PATCH an `active_agent_profile_id` that names nothing.
  ```sh
  clear_pointers() {
    control-agent-server api PATCH /api/settings --json '{"active_agent_profile_id": null, "active_meta_profile": null}' --expect 200 >/dev/null
  }
  trap 'clear_pointers || true' EXIT
  control-agent-server api POST /api/agent-profiles/00000000-0000-4000-8000-0000000000f1/activate --expect 404 \
    --check detail contains 'not found' --save F18.dangling-pointers/activate-agent-profile
  control-agent-server api PATCH /api/settings --json '{"active_profile": "qa-f18-nope"}' --expect 404 --check detail eq "Profile 'qa-f18-nope' not found"
  control-agent-server api PATCH /api/settings --json '{"active_agent_profile_id": "00000000-0000-4000-8000-0000000000f1"}' \
    --expect 404 --check detail eq "Agent profile with id '00000000-0000-4000-8000-0000000000f1' not found" --save F18.dangling-pointers/agent-profile-id
  ```
  `POST /api/agent-profiles/{id}/activate` answers 404 `Agent profile with id
  ... not found`, and PATCH refuses an unknown `active_profile` with 404.
  PATCH refuses the unknown agent profile id the same way (404, same detail
  as the activate route) and stores nothing; before #5847 it answered 200 and
  stored the pointer, which also suppressed the lazy default-profile seed.
  The trap clears the pointer in case a PATCH succeeds.
- **Dangling meta-profile pointer (`F18.dangling-pointers`).** The
  same for `active_meta_profile`.
  ```sh
  clear_pointers() {
    control-agent-server api PATCH /api/settings --json '{"active_agent_profile_id": null, "active_meta_profile": null}' --expect 200 >/dev/null
  }
  trap 'clear_pointers || true' EXIT
  control-agent-server api POST /api/meta-profiles/qa-f18-no-router/activate --expect 404 \
    --check detail eq "Meta-profile 'qa-f18-no-router' not found" --save F18.dangling-pointers/activate-meta-profile
  control-agent-server api GET /api/settings --check active_meta_profile missing --check agent_settings.enable_classify_and_switch_llm_tool eq false
  control-agent-server api PATCH /api/settings --json '{"active_meta_profile": "qa-f18-no-router"}' --expect 404 \
    --check detail eq "Meta-profile 'qa-f18-no-router' not found" --save F18.dangling-pointers/meta-profile
  control-agent-server api GET /api/settings --check active_meta_profile missing --check agent_settings.enable_classify_and_switch_llm_tool eq false
  ```
  The activate route and PATCH both answer 404, and the switch tool stays
  off; before #5847 PATCH answered 200, stored the pointer and turned on
  `enable_classify_and_switch_llm_tool` with no meta-profile behind it. The
  trap clears the pointer in case a PATCH succeeds.
- **Agent profile that no longer loads (`F18.secret-scope-profile-errors`).**
  Save an agent profile that scopes `QA_F18_TOKEN` (arrange), break its file
  so it no longer validates (`secret_refs` a string instead of a list), then
  list secrets scoped by its id.
  Requires: `F18.secret-put-list-get`
  ```sh
  AP="$AGENT_SERVER_VERIFY_RUN/home/.openhands/agent-profiles"
  trap 'rm -f "$AP/qa-f18-broken.json" || true' EXIT
  control-agent-server api POST /api/agent-profiles/qa-f18-broken --json '{"llm_profile_ref": "qa-f18-llm", "secret_refs": ["QA_F18_TOKEN"]}' --expect 201
  BROKEN=$(control-agent-server api GET /api/agent-profiles/qa-f18-broken --field profile.id)
  control-agent-server api GET /api/settings/secrets --query "agent_profile_id=$BROKEN" --expect 200 --check secrets len-eq 1
  jq '.secret_refs = "QA_F18_TOKEN"' "$AP/qa-f18-broken.json" > "$F18/qa-f18-broken.json"
  cp "$F18/qa-f18-broken.json" "$AP/qa-f18-broken.json"
  control-agent-server api GET /api/agent-profiles/qa-f18-broken --expect 400 \
    --check detail contains 'Failed to load profile' --save F18.secret-scope-profile-errors/agent-profile-route
  control-agent-server api GET /api/settings/secrets --query "agent_profile_id=$BROKEN" --expect 400 \
    --check detail contains 'Failed to load profile' --save F18.secret-scope-profile-errors/unloadable
  ```
  Scoping works while the profile is valid (one secret), and the
  agent-profile route reports the broken file as 400 `Failed to load profile
  ...`. The scoped list answers the same 400 with the load error in
  `detail`: it reports profile store errors with the statuses the
  agent-profile routes use. The trap removes the profile file.
- **Agent-profile store busy (`F18.secret-scope-profile-errors`).**
  Another process (here `flock`, standing in for a second server on the same
  persistence directory) holds the agent-profile store's lock for 75 seconds.
  The server's own 30-second lock timeout is under test, so the bullet waits
  for it twice and then for the lock to be released.
  ```sh
  AP="$AGENT_SERVER_VERIFY_RUN/home/.openhands/agent-profiles"
  HELD="$F18/agent-profiles-lock-held"
  rm -f "$HELD"
  flock -x "$AP/.agent-profiles.lock" sh -c "touch '$HELD'; sleep 75" >/dev/null 2>&1 &
  LOCKER=$!
  trap 'wait "$LOCKER" || true' EXIT
  for i in $(seq 100); do test -e "$HELD" && break; sleep 0.1; done
  test -e "$HELD"
  control-agent-server api GET /api/agent-profiles/qa-f18-busy --timeout 60 --expect 503 \
    --check exception eq '503: Profile store is busy. Please retry.' --save F18.secret-scope-profile-errors/agent-profile-busy
  control-agent-server api GET /api/settings/secrets --query agent_profile_id=00000000-0000-4000-8000-0000000000f1 --timeout 60 \
    --expect 503 --check exception eq '503: Profile store is busy. Please retry.' --save F18.secret-scope-profile-errors/secrets-busy
  ```
  After 30 seconds the agent-profile route answers 503 `Profile store is
  busy. Please retry.`, and the scoped secrets list answers the same 503
  after the same wait. The trap waits until `flock` lets go.
- **Documented status for an invalid name (`F18.secret-name-contract`).**
  Read the status the published OpenAPI description promises for an invalid
  secret name, then send one.
  ```sh
  control-agent-server api GET /openapi.json --expect 200 --quiet --raw-out "$F18/openapi.json"
  CLAIMED=$(jq -r '.paths["/api/settings/secrets/{name}"].get.description // ""' "$F18/openapi.json" | sed -n 's/.* \([0-9][0-9][0-9]\) if name format is invalid.*/\1/p')
  control-agent-server api GET /api/settings/secrets/1bad --expect "${CLAIMED:-422}" --save F18.secret-name-contract/invalid-name
  ```
  Expected: the documented and the real status agree. The descriptions of
  `GET` and `DELETE /api/settings/secrets/{name}` say `422 if name format is
  invalid` (`PUT /api/settings/secrets` says `422 if the name or value is
  invalid`), and every one answers 422 (`F18.secret-name-validation`), so
  clients generated from the OpenAPI document get the right promise.
- **Cipher key lost (`F18.secret-key-rotation`).** Store a
  secret and an LLM key; rotate the cipher key without keeping the old one
  and rotate back with no write in between (the control); then rotate again,
  write something unrelated under the new key, and rotate back.
  ```sh
  restore_values() {
    control-agent-server api DELETE /api/settings/secrets/QA_F18_ROTATED --expect 200,404 >/dev/null
    control-agent-server api PUT /api/settings/secrets --json "{\"name\": \"QA_F18_TOKEN\", \"value\": \"$QA_F18_SECRET\", \"description\": \"qa f18 token\"}" --expect 200 >/dev/null
    control-agent-server api PATCH /api/settings --json "{\"agent_settings_diff\": {\"llm\": {\"api_key\": \"$QA_F18_LLM_KEY\"}}}" --expect 200 >/dev/null
  }
  trap 'restore_values || true' EXIT
  control-agent-server api PUT /api/settings/secrets --json "{\"name\": \"QA_F18_TOKEN\", \"value\": \"$QA_F18_SECRET\", \"description\": \"qa f18 token\"}" --expect 200
  control-agent-server api PATCH /api/settings --json "{\"agent_settings_diff\": {\"llm\": {\"api_key\": \"$QA_F18_LLM_KEY\"}}}" --expect 200 --check llm_api_key_is_set eq true
  control-agent-server state cat home/.openhands/secrets.json --check custom_secrets.QA_F18_TOKEN.secret matches '^gAAAAA'
  control-agent-server state cat home/.openhands/settings.json --check agent_settings.llm.api_key matches '^gAAAAA'
  control-agent-server restart --rotate-secret-key
  control-agent-server api GET /api/settings/secrets/QA_F18_TOKEN --expect 200,404,409,500 --save F18.secret-key-rotation/read-under-new-key
  control-agent-server api GET /api/settings --expect 200 --check llm_api_key_is_set eq false --save F18.secret-key-rotation/settings-under-new-key
  control-agent-server restart --restore-secret-key
  control-agent-server api GET /api/settings/secrets/QA_F18_TOKEN --expect 200 --check . eq "$QA_F18_SECRET" --save F18.secret-key-rotation/control-rotated-back
  control-agent-server api GET /api/settings --header 'X-Expose-Secrets: plaintext' --check agent_settings.llm.api_key eq "$QA_F18_LLM_KEY"
  control-agent-server restart --rotate-secret-key
  control-agent-server api PUT /api/settings/secrets --json '{"name": "QA_F18_ROTATED", "value": "qa-f18-rotated-value"}' --expect 500 --save F18.secret-key-rotation/put-under-new-key
  control-agent-server api PATCH /api/settings --json '{"misc_settings_diff": {"qa_f18_rotated": true}}' --expect 409 --check detail contains 'encrypted with a different key' --check detail contains OH_PREVIOUS_SECRET_KEYS --save F18.secret-key-rotation/patch-under-new-key
  control-agent-server restart --restore-secret-key
  control-agent-server state cat home/.openhands/secrets.json --check custom_secrets.QA_F18_TOKEN.secret matches '^gAAAAA'
  control-agent-server state cat home/.openhands/settings.json --check agent_settings.llm.api_key matches '^gAAAAA'
  control-agent-server api GET /api/settings/secrets/QA_F18_TOKEN --expect 200 --check . eq "$QA_F18_SECRET" --save F18.secret-key-rotation/after-rotating-back
  control-agent-server api GET /api/settings --header 'X-Expose-Secrets: plaintext' --check agent_settings.llm.api_key eq "$QA_F18_LLM_KEY" --save F18.secret-key-rotation/settings-after-rotating-back
  ```
  Under the new key every read degrades silently: the secret is 404 `Secret
  not found`, `GET /api/settings` is 200 (not the 409 of an unparsable
  file, `F18.corrupted-files`) with `llm_api_key_is_set` `false`, and the log says `Failed to
  decrypt secret value`; rotating straight back reads both values again (the
  control). A write under the new key refuses with the store's own
  "encrypted with a different key" protection (409 for the settings PATCH,
  whose detail says to restore the key or add it to
  `OH_PREVIOUS_SECRET_KEYS`; 500 for the secrets PUT, #5622) and leaves both
  files untouched, so after rotating back the original key reads
  `QA_F18_TOKEN.secret` and `llm.api_key` again. The trap stores both values
  again and deletes `QA_F18_ROTATED` in case a write went through.
- **Supported key rotation (`F18.secret-key-previous-keys`).** Store a secret
  and an LLM key; rotate the cipher key keeping the old one as
  `OH_PREVIOUS_SECRET_KEYS_0`, read and write under the new key, then restart
  without the old key.
  ```sh
  trap 'control-agent-server api DELETE /api/settings/secrets/QA_F18_PREVIOUS --expect 200,404,409,500 >/dev/null || true' EXIT
  control-agent-server api PUT /api/settings/secrets --json "{\"name\": \"QA_F18_TOKEN\", \"value\": \"$QA_F18_SECRET\", \"description\": \"qa f18 token\"}" --expect 200
  control-agent-server api PATCH /api/settings --json "{\"agent_settings_diff\": {\"llm\": {\"api_key\": \"$QA_F18_LLM_KEY\"}}}" --expect 200 --check llm_api_key_is_set eq true
  control-agent-server restart --rotate-secret-key --keep-previous-secret-key
  control-agent-server api GET /api/settings/secrets/QA_F18_TOKEN --expect 200 --check . eq "$QA_F18_SECRET" --save F18.secret-key-previous-keys/read-under-new-key
  control-agent-server api GET /api/settings --header 'X-Expose-Secrets: plaintext' --check agent_settings.llm.api_key eq "$QA_F18_LLM_KEY" --save F18.secret-key-previous-keys/settings-under-new-key
  control-agent-server api PUT /api/settings/secrets --json '{"name": "QA_F18_PREVIOUS", "value": "qa-f18-previous-value"}' --expect 200 --save F18.secret-key-previous-keys/put-under-new-key
  control-agent-server api PATCH /api/settings --json '{"misc_settings_diff": {"qa_f18_previous": true}}' --expect 200 --save F18.secret-key-previous-keys/patch-under-new-key
  control-agent-server restart
  control-agent-server api GET /api/settings/secrets/QA_F18_TOKEN --expect 200 --check . eq "$QA_F18_SECRET" --save F18.secret-key-previous-keys/read-without-old-key
  control-agent-server api GET /api/settings/secrets/QA_F18_PREVIOUS --expect 200 --check . eq qa-f18-previous-value
  control-agent-server api GET /api/settings --header 'X-Expose-Secrets: plaintext' --check agent_settings.llm.api_key eq "$QA_F18_LLM_KEY" --check misc_settings.qa_f18_previous eq true --save F18.secret-key-previous-keys/settings-without-old-key
  control-agent-server api PATCH /api/settings --json '{"misc_settings_diff": {"qa_f18_previous": null}}' --expect 200
  ```
  With the old key in `OH_PREVIOUS_SECRET_KEYS`, every read and write under
  the new key works: the server decrypts with the new key first, then each
  previous key, and encrypts only with the new key. At startup it also
  re-encrypts `settings.json` and `secrets.json` under the new key (the log
  says `Re-encrypted the settings store under the current key`), so after the
  plain `restart`, which drops the previous key again, both files still read.
  Other encrypted files (conversations, LLM profiles, provider connections)
  are re-encrypted only when next saved, so keep the old key listed while
  they matter. When `OH_SECRET_KEY` is unset the cipher is the first session
  key: rotating that key is the same operation, with the old session key in
  `OH_PREVIOUS_SECRET_KEYS`.

## Gotchas

- Agent Canvas lists `marketplace` under Settings → Experimental (it renders
  whatever this list returns), but Canvas main does not read the flag yet:
  turning it on changes nothing under Customize until
  [OpenHands/OpenHands#20198](https://github.com/OpenHands/OpenHands/pull/20198)
  (issue [#20050](https://github.com/OpenHands/OpenHands/issues/20050)) lands.
- Agent Canvas main reads `message_queue` (merged
  [OpenHands/OpenHands#20755](https://github.com/OpenHands/OpenHands/pull/20755)):
  with the switch on, its composer offers **Send when it finishes** while a
  turn runs and holds the message in the browser until the turn ends. Canvas
  pins Agent Server 1.73.1, which does not list the switch, so Canvas users
  get it only once Canvas moves its pin to a release that lists it.
- Settings and secrets live in `OH_PERSISTENCE_DIR` (launched runs:
  `<run>/home/.openhands/settings.json` and `secrets.json`), not next to the
  conversations. The stores re-read the files on every request, so a heredoc
  edit takes effect without a restart.
- The cipher is `OH_SECRET_KEY`, else the first session key, else none
  (plaintext at rest, `encrypted` 503). Rotating the session key without
  setting `OH_SECRET_KEY` therefore changes the cipher too
  (`F18.secret-key-rotation`); keep the old key readable with
  `OH_PREVIOUS_SECRET_KEYS` (`restart --rotate-secret-key
  --keep-previous-secret-key`, `F18.secret-key-previous-keys`), which a
  later plain `restart` drops again. Go back to the run's previous cipher
  with `restart --restore-secret-key`, not `restart --env OH_SECRET_KEY=...`:
  an `--env` override sticks to every later restart and silently turns a
  later `--rotate-secret-key` into a no-op.
- The Fernet key is the SHA-256 of the cipher key string, URL-safe base64
  encoded, so any `OH_SECRET_KEY` string is valid (`F18.secret-key-any-value`).
  Newer `cryptography` releases refuse a Fernet key text with
  standard-base64 `+` or `/`, so that recipe is the one that breaks if the
  derivation ever stops being URL-safe. Agent Canvas pins an Agent Server
  release that still derives with standard base64, so a Canvas key of that
  kind needs the pin bump or Canvas's own key check
  (OpenHands/OpenHands#20220).
- `**********` (and an empty string) posted as a secret means "no secret"
  in a settings PATCH, where it clears the key; a secrets PUT refuses it (and
  a blank value) with a validation 422 on `value` (`F18.secret-empty-value`).
  Round-trip with `X-Expose-Secrets: encrypted`, which the server decrypts.
- PATCH responses are always redacted, and `conversation_settings` is always
  redacted, whatever `X-Expose-Secrets` says. Any authenticated caller may ask
  for `plaintext`; there is no role split, and without session keys the
  secrets routes are open to anyone.
- `agent_settings_diff` is RFC 7386 (a `null` anywhere unsets);
  `conversation_settings_diff` and `misc_settings_diff` unset only nested
  entries, so a top-level `null` is a 422 for conversation settings and a
  stored `null` in `misc_settings` (a client cannot delete a top-level misc
  key). The `update_settings` docstring ("three diffs deep-merged") and the
  `SettingsUpdateRequest` docstring ("same semantics as
  `agent_settings_diff`") both overstate this.
- Changing `agent_kind` starts from a fresh base of the target variant that
  keeps only `mcp_config`, `agent_context.load_memory` and
  `verification.critic_api_key`, so a switch to ACP and back drops the LLM and
  its key but not those. ACP settings hold only the critic key under
  `verification` and do not list that section in the agent schema.
- A corrupted `settings.json` (unparsable, empty, or JSON that fails
  validation) answers 409 on GET and PATCH, unlike a missing one, which
  reads as defaults. A `settings.json` whose secrets were encrypted under
  another key is not corrupted: GET is 200 with those secrets unset
  (`F18.secret-key-rotation`), and only a write refuses (409).
  `GET /api/settings/experimental` never fails on it and reads every
  feature off. A corrupted `secrets.json` lists as
  empty; PUT and DELETE answer 500.
- Agent Canvas reads `GET /api/settings` in two places that do not expect
  the 409 yet: its local-backend health probe shows a server whose
  `settings.json` is unreadable as "Disconnected"
  ([OpenHands/OpenHands#20200](https://github.com/OpenHands/OpenHands/issues/20200)),
  and its settings pages show defaults (Confirmation Mode off) with no error
  ([OpenHands/OpenHands#19959](https://github.com/OpenHands/OpenHands/issues/19959)).
  Canvas pins Agent Server 1.65.0, which does not answer 409 here.
- 5xx bodies are rewritten to `{"detail": "Internal Server Error",
  "exception": "<code>: <reason>"}`; assert on the status and `exception`.
- Invalid secret names are 422, as the route docstrings, and so the OpenAPI
  descriptions, say (`F18.secret-name-contract`). The 404 detail
  is always `Secret not found`, also for a stored `null` value.
- `?agent_profile_id=` loads the agent profile under the store's error
  mapping: a profile file that no longer validates answers 400, and a lock
  held by another process for 30 seconds answers 503, as on the
  agent-profile routes (`F18.secret-scope-profile-errors`). Scoped secret
  listing and settings updates wait for profile-store locks in worker
  threads, so other requests remain responsive while those locks are held.
- `RemoteWorkspace.clone_repos` runs `git` on the client's machine, not on
  the server, and leaves the token in the clone's `remote.origin.url`
  (`https://<GITHUB_TOKEN>@github.com/...`). A local stand-in therefore
  needs a git config on the client side (`exec --env GIT_CONFIG_GLOBAL=...`);
  the short `owner/repo` form gets `.git` appended, full URLs do not.
- The known-bug bullets stop at their `# bug` line under `set -e`, so the
  state they change is put back by an `EXIT` trap whose commands end in
  `|| true`: a failing command inside the trap would otherwise be recorded
  as the bullet's failing command.
- `GET /api/agent-profiles` lazily seeds a default agent profile (and may
  write a `default` LLM profile and `active_agent_profile_id`) when none
  exists; this family avoids calling it so `active_agent_profile_id` stays
  null. Use `GET /api/agent-profiles/{name}` to read ids.
- Settings and secrets changes emit no WebSocket events and only affect
  conversations created afterwards; the second view is always another GET,
  the file on disk, or a consumer (`RemoteWorkspace`).
- The CLI prints Fernet tokens as `<redacted:encrypted>`, and `--field`
  redacts them too; `--check` sees the real value. A recipe that feeds a
  token back adds `--unsafe-unredacted` to its `--field` read
  (`TOKEN=$(... --field ... --unsafe-unredacted)`) and keeps it out of
  evidence.
- The switch cache is keyed on `settings.json`'s modification time and
  size only: an edit that keeps the size and puts the old modification time
  back (`touch -r`) is not seen until the next save or restart.
- `experimental_features` lives inside `settings.json` schema v7 without a
  version bump. A server older than the experimental routes ignores the key
  and drops it on its next save, so restarting on such a release
  (`restart --checkout`), saving any setting there and coming back turns
  every feature off again (v1.62.0 is such a release).
- `factory_dashboards` is a switch with no server behavior: Agent Canvas
  lists it on Settings > Experimental (it renders every feature the server
  returns), but the factory Overview it gates is still unmerged in Canvas
  ([OpenHands/OpenHands#20798](https://github.com/OpenHands/OpenHands/pull/20798),
  gated by [#20853](https://github.com/OpenHands/OpenHands/pull/20853)), so
  turning it on changes nothing a user sees yet. The server does not enforce
  "Needs Factories": it saves on its own.
