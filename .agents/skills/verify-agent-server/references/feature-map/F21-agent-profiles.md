# Agent profiles

Named, secret-free launch specs a consumer saves once and starts
conversations from. An Agent Profile is either an OpenHands agent that names a
saved LLM profile (`llm_profile_ref`) plus tools, persona, prompt suffix,
skill deny-list, condenser and critic policy, or an ACP agent that names an
ACP backend (`acp_server`); both kinds carry an MCP allow-list
(`mcp_server_refs`) and a secret allow-list (`secret_refs`). Each profile is
one JSON file under `OH_PERSISTENCE_DIR/agent-profiles`, keyed by a renameable
name, with a server-managed stable `id` and a `revision` that every overwrite
bumps. The server keeps a separate active pointer
(`settings.active_agent_profile_id`, set by id and never copied into
`agent_settings`), restores a missing or dangling pointer to `default`
(seeding it when absent), previews a
launch without starting anything (`materialize`), and resolves a profile when
a conversation is started with `agent_profile_id`. The TypeScript
`AgentProfilesClient` and Agent Canvas's profile editor are the consumers.

Source: `openhands-agent-server/openhands/agent_server/agent_profiles_router.py`, `openhands-agent-server/openhands/agent_server/launch.py`, `openhands-agent-server/openhands/agent_server/_secrets_exposure.py`, `openhands-sdk/openhands/sdk/profiles/`, `openhands-sdk/openhands/sdk/launch/`, `clients/typescript/src/client/agent-profiles-client.ts`

Needs: `llm`

Routes: `GET /api/agent-profiles`, `GET /api/agent-profiles/{name}`,
`POST /api/agent-profiles/{name}`, `DELETE /api/agent-profiles/{name}`,
`POST /api/agent-profiles/{name}/rename`,
`POST /api/agent-profiles/{profile_id}/activate`,
`POST /api/agent-profiles/{name}/materialize`

## Sub-features

- `F21.auth-required`: every agent-profile route answers 401 without a valid `X-Session-API-Key`, and nothing is written (not even the lazy seed).
- `F21.lazy-seed`: the first list on an empty store seeds one `default` OpenHands profile (revision 0, `llm_profile_ref` = the active LLM profile), points `active_agent_profile_id` at it, and later lists reuse it; a persisted missing or dangling pointer is repaired to the same default.
- `F21.seed-no-ghost-llm`: on a never-configured server the seeded `default` keeps a soft `llm_profile_ref` `default` without writing a keyless `default` LLM profile (materialize reports it unresolved); once the live LLM has a real key, the next seed mirrors it into a keyed `default` LLM profile.
- `F21.seed-acp`: when the live `agent_settings` are ACP, the first list seeds an ACP `default` profile with the live backend and model, no LLM reference, and no LLM profile written.
- `F21.save-create`: `POST /api/agent-profiles/{name}` answers 201 and stores the profile under the path name with a server-minted id (a client `id` and body `name` are ignored) at revision 0; GET, the list summary and the file agree.
- `F21.save-overwrite`: saving an existing name replaces the whole profile (no merge), keeps its `id` and sets `revision` to the previous one plus one, ignoring a client `revision`.
- `F21.save-case-variant`: when the profile store is on a case-insensitive filesystem (macOS and Windows defaults), saving a name that differs only in case from a stored profile (`QA-F21-CASE` next to `qa-f21-case`) is 409 ``Profile `QA-F21-CASE` collides with an existing profile whose name differs only in case``, and the stored profile keeps its id, revision and body. Same promise: `S19.profile-store-case-variant`.
- `F21.case-distinct-names`: on a case-sensitive filesystem (Linux) names that differ only in case are separate profiles: both saves are 201 with their own ids and files, each GET serves its own body, and renaming one onto the other is 409 `already exists`. Same promise: `S19.profile-store-case-names`.
- `F21.acp-kind`: an ACP profile (`agent_kind` `acp`, `acp_server`) saves with its ACP defaults and lists with `llm_profile_ref` null.
- `F21.save-validation`: a missing `llm_profile_ref`, a field of the other kind or an unknown field, an invalid `acp_server` or `agent_kind`, a too-new `schema_version` and a non-object body are 422 with a reason, and nothing is stored.
- `F21.name-rules`: names must match `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$` on every name route and in `new_name`; 64 characters are accepted, 65, a leading dot or dash and a space are 422; activate's id is at most 128 characters (422).
- `F21.not-found`: GET, rename and stored materialize of an unknown name are 404 `Agent profile '<name>' not found`, activate of an unknown id or of a name is 404, and DELETE of an unknown name is 200.
- `F21.activate`: `POST /api/agent-profiles/{profile_id}/activate` sets only `active_agent_profile_id` (`agent_settings_applied` false): the list and settings show the id and `agent_settings` is unchanged.
- `F21.activate-corrupt-settings`: with an unparsable `settings.json`, activate answers 500 `Failed to activate agent profile` (where LLM and meta-profile activation answer 409) and leaves the file as it was; the same activation works again once the file is restored.
- `F21.corrupt-settings-fail-closed`: with an unparsable `settings.json`, the list and a stored materialize answer 409 `Settings file is corrupted or encrypted with a different key` instead of building from defaults, and DELETE of a stored profile is 409 with the profile file still there; GET by name (which reads only the profile file) stays 200, and DELETE works again once the file is restored.
- `F21.rename`: rename moves the profile to the new name with the same `id` and `revision`, keeps the active pointer, frees the old name (404), answers 200 "unchanged" for the same name and 409 when the target exists.
- `F21.delete`: DELETE removes the profile file; deleting another profile leaves the pointer alone, deleting the active one selects the existing default, or reseeds it when absent.
- `F21.delete-rename-race`: a DELETE whose profile is renamed away while it is in flight (after it looked the name up, before it removed the file) answers 200, deletes nothing, and leaves the active pointer on the renamed profile, which still exists with the same id.
- `F21.delete-active-acp-reset`: deleting the active profile while `agent_settings` are ACP resets them to OpenHands defaults, keeps the server's `mcp_config`, and selects the default profile.
- `F21.materialize-valid`: materializing a stored profile whose references resolve answers `valid` true with `llm_profile_resolved`, `llm_api_key_set`, the resolved MCP keys and skills, the secret allow-list and `resolved_settings` with the key masked (the raw key appears nowhere), and persists nothing.
- `F21.materialize-dangling`: dangling LLM, MCP and meta-profile references and a tool the server cannot run give 200 `valid` false with every problem in `errors`, the dangling names in their fields, and no `resolved_settings`.
- `F21.materialize-draft`: a draft body is previewed under the path name without being saved: an ACP draft reports its credential secret names, `disabled_skills` removes a skill from `resolved_skills`, `mcp_server_refs` null exposes every configured MCP server and `[]` none, and an invalid draft or an extra top-level key is 422.
- `F21.limit`: the store holds at most 50 profiles: creating a 51st is 409 and writes nothing, overwriting one at the cap still works.
- `F21.corrupt-file`: a profile file that is not valid JSON is skipped by the list, GET, stored materialize and rename of it are 400 with the parse error, and DELETE still removes it.
- `F21.conversation-start`: a conversation started with `agent_profile_id` runs the profile's LLM profile and tool selection (not the live settings'), records `launched_agent_profile` with the id and the revision it launched with, and its stats and events name the profile's model after a run.
- `F21.secret-scope`: a profile's `secret_refs` keep only the allowed names of the secrets a conversation is started with, without an error, and the dropped name is not persisted with the conversation; a profile without `secret_refs` keeps them all.
- `F21.launch-additions`: a conversation started with `agent_profile_id` and `agent_launch_additions.system_message_suffix_append` gets the text appended to the profile's `system_message_suffix` in its agent and its `SystemPromptEvent`, the additions are not stored in `meta.json`, and the stored profile keeps its revision; an unknown key or a value over 32768 characters is 422 and creates nothing.
- `F21.llm-routes`: an OpenHands profile's `available_llm_profile_refs` (a list, stored with `llm_profile_ref` first, or `"all"`) launches a `RouterLLM` pinned to `llm_profile_ref` or to `agent_launch_additions.selected_llm_profile_ref`, which must be one of the routes (422 otherwise); dangling routes make materialize `valid` false and the start 422 with `dangling_llm_profile_refs`; route refs block deleting and follow renaming the LLM profile.
- `F21.ts-client`: the TypeScript `AgentProfilesClient` lists the seed, saves, reads, renames, activates (by id) and deletes a profile, previews a draft and the stored profile with `materializeAgentProfile`, `AgentServerClient.agentProfiles` reads the same store, and an unknown or invalid name rejects with a 404 or 422 `HttpError`.
- `F21.restart`: profiles, their ids and revisions, and the active pointer survive a restart.
- `F21.acp-skill-sourcing`: materializing an ACP profile injects no skills under the default `acp_skill_sourcing` `native`, and the discovered catalog (with `qa-f21-skill`) once the server runs with `OH_ACP_SKILL_SOURCING=openhands_managed` (what the shipped image sets); an OpenHands profile gets the catalog either way.
- `F21.store-busy`: while another process holds the profile store lock, a profile request answers 503 `Profile store is busy` after the 30-second lock timeout, and works again once the lock is free.
- `F21.launch-store-busy`: while another process holds the profile store lock, `POST /api/conversations` with `agent_profile_id` answers 503 `Agent profile store is busy` (retryable) after the 30-second lock timeout and creates nothing, and `/alive` keeps answering meanwhile (the launch resolves the profile off the event loop).
- `F21.busy-blocks-server`: waiting for the profile store lock must not stall the rest of the server; `/alive` keeps answering promptly.
- `F21.dangling-llm-report`: how materialize reports a dangling LLM reference must match what the server's seed code documents: the documented `dangling_llm_profile_ref` field (the one the launch's 422 carries) is in the materialize body, or the documentation stops promising it.
- `F21.ts-payload-types`: the TypeScript client's exported `AgentProfileSummary`, `AgentProfileDiagnostics`, `OpenHandsAgentProfile` and `ACPAgentProfile` types accept the payloads the server sends, as its generated contract does: every field the server sends is declared and every required field is sent.
- `F21.json-suffix-identity`: saving a name that ends in `.json` twice must keep one `id` and bump `revision`, like any other name, and deleting it while active must move the pointer off it (to `default`) (or the name must be refused with 422 and nothing stored).
- `F21.sandbox-metadata`: both profile kinds take an optional `sandbox: {"spec_id": "..."}` (a sandbox spec the provisioning host offers): it is stored and served back by GET, absent means `null`, an empty or missing `spec_id`, an extra key or a non-object is 422 and saves nothing; it never enters the resolved launch (materialize gives the same `resolved_settings` as the same profile without it), and a conversation still starts from such a profile on a server that does not provision sandboxes.
- `F21.sandbox-grouping-strategy`: both profile kinds take an optional `sandbox_grouping_strategy` string beside `sandbox` (the host's own value, at least one character): it is stored, served back by GET and replaced by an overwrite (the REST route and the TypeScript `AgentProfilesClient` alike), absent means `null`, an empty string or a non-string is 422 and saves nothing; it never enters the resolved launch (materialize gives the same `resolved_settings` as the same profile without it), and a conversation started from such a profile starts with the same agent settings and never mentions it.
- `F21.sandbox-permission-level`: both profile kinds take an optional `sandbox_permission_level` string beside `sandbox` and `sandbox_grouping_strategy` (how much of the host's API the credentials inside a new sandbox may use, in the host's own values, at least one character): it is stored, served back by GET and replaced by an overwrite (the REST route and the TypeScript `AgentProfilesClient` alike), absent means `null`, an empty string or a non-string is 422 and saves nothing; it never enters the resolved launch (materialize gives the same `resolved_settings` as the same profile without it), and a conversation started from such a profile starts with the same agent settings and never mentions it. Same promise: `S19.profile-sandbox-permission-level`.

## How to get to it (agent POV)

- REST: `GET /api/agent-profiles` (summaries `{id, name, agent_kind,
  revision, llm_profile_ref, available_llm_profile_refs, mcp_server_refs}` and
  `active_agent_profile_id`; repairs an unset or dangling pointer by
  selecting `default`, seeding it when absent),
  `GET /api/agent-profiles/{name}` (`{name, profile}`),
  `POST /api/agent-profiles/{name}` (the body is the profile; 201 `{name,
  message}` without the id, so read it back with GET),
  `DELETE /api/agent-profiles/{name}`,
  `POST /api/agent-profiles/{name}/rename` (`{"new_name": ...}`),
  `POST /api/agent-profiles/{profile_id}/activate` (the uuid, not the name),
  `POST /api/agent-profiles/{name}/materialize` (no body or `{}` for the
  stored profile, `{"profile": {...}}` for a draft). A profile body may
  carry `sandbox: {"spec_id": ...}` (`ProfileSandboxSettings`, the
  same name in the TypeScript client), `sandbox_grouping_strategy` and
  `sandbox_permission_level` (host-defined strings, `null` by default;
  declared on the client's `OpenHandsAgentProfile`, `ACPAgentProfile` and
  `AgentProfileSaveInput`).
  Every recipe below
  drives these routes directly.
- REST (other families, used here as second views or setup):
  `GET /api/settings` and `PATCH /api/settings` (`active_agent_profile_id`,
  `agent_settings`; F18), `POST /api/conversations` with `agent_profile_id`
  and optional `agent_launch_additions` (`system_message_suffix_append`,
  `selected_llm_profile_ref` and its deprecated alias `llm_profile_ref`;
  F04; reached through
  `conversation start --agent-profile NAME`, which resolves the name to the
  id with the list route, or with `api POST` and the id when the list would
  block or a 422 is expected), `GET /api/profiles` and
  `POST /api/profiles/{name}/activate` (LLM profiles; F20),
  `GET /api/conversations/{conversation_id}/model_router` (the routes a
  multi-route profile launched with; F09), and
  `POST`/`DELETE /api/settings/mcp/{settings_key}` (MCP servers; F19).
- WebSocket: profile routes emit no events; a conversation started from a
  profile streams its events on `/sockets/events/{conversation_id}` (F06),
  checked here by replay.
- TypeScript client: `AgentProfilesClient.listAgentProfiles`,
  `getAgentProfile`, `saveAgentProfile`, `deleteAgentProfile`,
  `renameAgentProfile`, `activateAgentProfile(profileId)` and
  `materializeAgentProfile(name, draft?)`; `ConversationManager.agentProfiles`
  and `AgentServerClient.agentProfiles` expose the same client. Driven by
  `F21.ts-client` (a `node` program against the built client); the
  exported payload types (`AgentProfileSummary`, `AgentProfile`,
  `AgentProfileDiagnostics`) are type-checked against live payloads by
  `F21.ts-payload-types`.
- Config: `acp_skill_sourcing` (`OH_ACP_SKILL_SOURCING`, `native` by
  default, `openhands_managed` in the agent-server image) decides whether an
  ACP launch, and its materialize preview, gets the server's skill catalog
  (`F21.acp-skill-sourcing`, through `restart --env`). A server whose
  `conversation_runtime` is `docker` always previews as `openhands_managed`.
- SDK: `RemoteConversation.create(workspace, StartConversationRequest(...,
  agent_profile_id=...))` starts from a saved profile;
  `RemoteWorkspace.get_secrets(agent_profile_id=...)` lists the secrets a
  profile may see (F18).
- Agent Canvas: the profile picker and editor (list, save, materialize
  preview, activate); for context only.

## Driving it with control-agent-server

Preconditions:

- A run is live and exported (`launch --new`) and `doctor` is ok. Nothing
  has called `GET /api/agent-profiles` yet (`doctor` does not), so the
  profile store is empty.
- `$DEEPSEEK_API_KEY` is set; the block below saves `deepseek-flash`
  (active) and `deepseek-pro`, and writes one user skill `qa-f21-skill`
  under the run's private `HOME` for the materialize bullets. `jq`,
  `flock` (util-linux) and `node` are on `PATH` (`F21.ts-client` builds
  `clients/typescript` when `dist/` is missing).
- Bullets share `SEED`, `CODER`, `ACP` and `RUNNER` (ids read back with
  GET; `RUNNER` and its profile `qa-f21-runner` come from the
  conversation-start bullet and are reused by the secret-scope bullet). The
  ACP reset bullet leaves the MCP server `qa-f21-mcp` for the materialize
  bullets; the draft bullet deletes it. The two seed bullets each launch
  and stop a server of their own.
- `F21.activate-corrupt-settings` and `F21.corrupt-settings-fail-closed`
  overwrite the run's `settings.json` and put the original back (also on
  failure); `F21.delete-rename-race` turns it into a named pipe for a
  moment, serves the saved copy through it, and leaves a regular file
  (and the active pointer it found) behind. `F21.acp-skill-sourcing`
  restarts the run twice (with `OH_ACP_SKILL_SOURCING=openhands_managed`,
  then with `--reset-config`). `F21.store-busy`, `F21.launch-store-busy`
  and `F21.busy-blocks-server` hold the store lock for about 30 seconds
  each. `F21.busy-blocks-server`, `F21.dangling-llm-report` and
  `F21.ts-payload-types` come last, then `F21.json-suffix-identity`,
  which activates its own profile and ends by deleting it, so the run is left with `default` active.

```sh
control-agent-server llm preset deepseek
control-agent-server state ls 'home/.openhands/agent-profiles/*.json' --expect-count 0
mkdir -p "$AGENT_SERVER_VERIFY_RUN/home/.agents/skills/qa-f21-skill"
printf -- '---\nname: qa-f21-skill\ndescription: QA F21 user skill\n---\nQA_F21_SKILL_BODY\n' \
  > "$AGENT_SERVER_VERIFY_RUN/home/.agents/skills/qa-f21-skill/SKILL.md"
```

- **No key, no access (`F21.auth-required`).** Every route without a key
  (one with a wrong key), before anything was seeded.
  ```sh
  control-agent-server api GET /api/agent-profiles --auth none --expect 401 --save F21.auth-required/list
  control-agent-server api GET /api/agent-profiles/qa-f21-coder --auth bad --expect 401
  control-agent-server api POST /api/agent-profiles/qa-f21-coder --auth none --json '{"llm_profile_ref": "deepseek-flash"}' --expect 401
  control-agent-server api DELETE /api/agent-profiles/qa-f21-coder --auth none --expect 401
  control-agent-server api POST /api/agent-profiles/qa-f21-coder/rename --auth none --json '{"new_name": "qa-f21-x"}' --expect 401
  control-agent-server api POST /api/agent-profiles/00000000-0000-4000-8000-000000000000/activate --auth none --expect 401
  control-agent-server api POST /api/agent-profiles/qa-f21-coder/materialize --auth none --json '{}' --expect 401
  control-agent-server api GET /api/agent-profiles/qa-f21-coder --expect 404 --check detail eq "Agent profile 'qa-f21-coder' not found"
  control-agent-server state ls 'home/.openhands/agent-profiles/*.json' --expect-count 0
  control-agent-server api GET /api/settings --check active_agent_profile_id missing
  ```
  All seven answer 401, while the same GET with the run's key gets through
  to the store (404: nothing is saved yet). No profile file exists and no
  pointer is set, so the refused list did not seed.
- **Lazy seed (`F21.lazy-seed`).** The first authenticated list.
  ```sh
  SEED=$(control-agent-server api GET /api/agent-profiles --expect 200 --check profiles len-eq 1 \
    --check profiles.0.name eq default --check profiles.0.agent_kind eq openhands --check profiles.0.revision eq 0 \
    --check profiles.0.llm_profile_ref eq deepseek-flash --save F21.lazy-seed/first-list --field active_agent_profile_id)
  control-agent-server api GET /api/agent-profiles/default --check profile.id eq "$SEED" \
    --check profile.llm_profile_ref eq deepseek-flash --check profile.mcp_server_refs missing --check profile.disabled_skills len-eq 0
  control-agent-server api GET /api/settings --check active_agent_profile_id eq "$SEED" --check active_profile eq deepseek-flash
  control-agent-server state cat home/.openhands/agent-profiles/default.json --check id eq "$SEED" --check name eq default
  control-agent-server api GET /api/agent-profiles --check profiles len-eq 1 --check active_agent_profile_id eq "$SEED" --save F21.lazy-seed/second-list
  SETTINGS="$AGENT_SERVER_VERIFY_RUN/home/.openhands/settings.json"
  jq '.active_agent_profile_id = "00000000-0000-4000-8000-000000000000"' "$SETTINGS" > "$SETTINGS.tmp"
  mv "$SETTINGS.tmp" "$SETTINGS"
  control-agent-server api GET /api/agent-profiles --check profiles len-eq 1 --check active_agent_profile_id eq "$SEED" \
    --save F21.lazy-seed/repaired-pointer
  control-agent-server api GET /api/settings --check active_agent_profile_id eq "$SEED"
  ```
  One `default` profile appears, referencing the active LLM profile
  `deepseek-flash`, and the pointer names its id in the list, in settings
  and in the file; the second list returns the same single profile. After
  arranging a stale persisted pointer, the next list restores that same
  default id in both views (#5983).
- **No ghost LLM profile (`F21.seed-no-ghost-llm`).** A second server that
  never had an LLM configured, then the same server with a real key.
  ```sh
  B=$(control-agent-server launch --new --name f21-seed --print-run)
  trap 'control-agent-server stop --run "$B" >/dev/null' EXIT
  control-agent-server api GET /api/agent-profiles --run "$B" --expect 200 --check profiles len-eq 1 \
    --check profiles.0.name eq default --check profiles.0.llm_profile_ref eq default --save F21.seed-no-ghost-llm/keyless-seed
  control-agent-server api GET /api/profiles --run "$B" --check profiles len-eq 0 --check active_profile missing
  control-agent-server state ls 'home/.openhands/profiles/*.json' --run "$B" --expect-count 0
  control-agent-server api POST /api/agent-profiles/default/materialize --run "$B" --json '{}' --expect 200 \
    --check valid eq false --check llm_profile_resolved eq false --check errors contains "LLM profile 'default' not found"
  control-agent-server api PATCH /api/settings --run "$B" \
    --json '{"agent_settings_diff": {"llm": {"model": "openai/qa-f21-model", "api_key": "qa-f21-fake-key"}}}' \
    --expect 200 --check llm_api_key_is_set eq true
  control-agent-server api DELETE /api/agent-profiles/default --run "$B" --expect 200
  RESEEDED=$(control-agent-server api GET /api/agent-profiles/default --run "$B" --field profile.id)
  control-agent-server api GET /api/settings --run "$B" --check active_agent_profile_id eq "$RESEEDED"
  control-agent-server api GET /api/agent-profiles --run "$B" --check profiles len-eq 1 --check profiles.0.llm_profile_ref eq default \
    --check active_agent_profile_id exists
  control-agent-server api GET /api/profiles --run "$B" --check profiles len-eq 1 --check profiles.0.name eq default \
    --check profiles.0.model eq openai/qa-f21-model --check profiles.0.api_key_set eq true --save F21.seed-no-ghost-llm/mirrored
  control-agent-server api POST /api/agent-profiles/default/materialize --run "$B" --json '{}' --expect 200 \
    --check llm_profile_resolved eq true --check llm_api_key_set eq true
  ```
  The keyless seed writes no LLM profile and materialize calls its
  reference unresolved. After the live LLM gets a key, deleting the active
  `default` immediately reseeds and selects its replacement, this time
  mirroring the LLM into a keyed `default` LLM
  profile that the agent profile resolves. Server B is stopped on exit.
- **ACP seed (`F21.seed-acp`).** A third server whose live settings are
  switched to ACP before anything lists the profiles.
  ```sh
  C=$(control-agent-server launch --new --name f21-seed-acp --print-run)
  trap 'control-agent-server stop --run "$C" >/dev/null' EXIT
  control-agent-server api PATCH /api/settings --run "$C" --expect 200 --check agent_settings.agent_kind eq acp \
    --json '{"agent_settings_diff": {"agent_kind": "acp", "acp_server": "codex", "acp_model": "gpt-5.5"}}'
  ACP_SEED=$(control-agent-server api GET /api/agent-profiles --run "$C" --expect 200 --check profiles len-eq 1 \
    --check profiles.0.name eq default --check profiles.0.agent_kind eq acp --check profiles.0.llm_profile_ref missing \
    --save F21.seed-acp/seed --field active_agent_profile_id)
  control-agent-server api GET /api/agent-profiles/default --run "$C" --check profile.id eq "$ACP_SEED" --check profile.revision eq 0 \
    --check profile.acp_server eq codex --check profile.acp_model eq gpt-5.5 --check profile.llm_profile_ref missing
  control-agent-server api GET /api/settings --run "$C" --check active_agent_profile_id eq "$ACP_SEED" --check agent_settings.agent_kind eq acp
  control-agent-server api GET /api/profiles --run "$C" --check profiles len-eq 0
  ```
  The seed follows the live agent kind: one ACP `default` carrying `codex`
  and `gpt-5.5`, pointed at in settings, and no LLM profile is written.
  Server C is stopped on exit.
- **Create (`F21.save-create`).** A body that also carries a client `id`
  and a different `name`.
  ```sh
  control-agent-server api POST /api/agent-profiles/qa-f21-coder --expect 201 \
    --json '{"name": "qa-f21-body-name", "id": "11111111-1111-4111-8111-111111111111", "llm_profile_ref": "deepseek-pro", "tools": [], "mcp_server_refs": [], "system_message_suffix": "QA F21 suffix"}' \
    --check name eq qa-f21-coder --check message eq "Agent profile 'qa-f21-coder' saved" --save F21.save-create/save
  CODER=$(control-agent-server api GET /api/agent-profiles/qa-f21-coder --expect 200 \
    --check name eq qa-f21-coder --check profile.name eq qa-f21-coder --check profile.id ne 11111111-1111-4111-8111-111111111111 \
    --check profile.revision eq 0 --check profile.schema_version eq 4 --check profile.agent_kind eq openhands \
    --check profile.llm_profile_ref eq deepseek-pro --check profile.tools len-eq 0 --check profile.mcp_server_refs len-eq 0 \
    --check profile.system_message_suffix eq 'QA F21 suffix' --check profile.agent eq CodeActAgent \
    --save F21.save-create/get --field profile.id)
  control-agent-server api GET /api/agent-profiles/qa-f21-body-name --expect 404
  control-agent-server api GET /api/agent-profiles --field profiles \
    | jq -e --arg id "$CODER" 'map(select(.name == "qa-f21-coder" and .id == $id and .revision == 0 and .llm_profile_ref == "deepseek-pro")) | length == 1'
  control-agent-server state cat home/.openhands/agent-profiles/qa-f21-coder.json --check id eq "$CODER" --check name eq qa-f21-coder
  ```
  The response carries no id; GET shows a fresh server-minted id at
  revision 0 under the path name, the body name stores nothing, and the
  list summary and the file agree.
- **Overwrite (`F21.save-overwrite`).** Save the same name again with a
  different body and a client `revision`.

  Requires: `F21.save-create`
  ```sh
  control-agent-server api POST /api/agent-profiles/qa-f21-coder --expect 201 \
    --json '{"llm_profile_ref": "deepseek-pro", "tools": [], "mcp_server_refs": [], "persona": "QA F21 persona", "revision": 41}'
  control-agent-server api GET /api/agent-profiles/qa-f21-coder --check profile.id eq "$CODER" --check profile.revision eq 1 \
    --check profile.persona eq 'QA F21 persona' --check profile.system_message_suffix missing --save F21.save-overwrite/get
  ```
  The id is unchanged, the revision is 1 (not 41), and the suffix of the
  first save is gone: an overwrite replaces the whole profile.
- **Case variant on a case-insensitive store (`F21.save-case-variant`), blocked: needs the run's profile store on a case-insensitive filesystem.**
  The store refuses a save whose file name the filesystem would fold
  onto another profile's file (`AgentProfileStore.save`, #7586). Linux
  filesystems are case-sensitive; this machine also cannot mount one that
  folds case (its kernel lacks `CONFIG_UNICODE`, so ext4 `casefold` and
  tmpfs `casefold` mounts are refused, and it has no vfat driver or
  `fusermount`). On macOS or Windows, or with the run's `home/.openhands`
  on an ext4 `casefold` directory (`chattr +F`), drop the label: the first
  two lines prove the store folds case.
  ```sh
  D="$AGENT_SERVER_VERIFY_RUN/home/.openhands/agent-profiles"
  control-agent-server api GET /api/agent-profiles --expect 200 --quiet
  touch "$D/qa-f21-probe.tmp" && test -e "$D/QA-F21-PROBE.TMP" && rm "$D/qa-f21-probe.tmp"
  control-agent-server api POST /api/agent-profiles/qa-f21-case --json '{"llm_profile_ref": "deepseek-flash", "persona": "QA F21 lower"}' --expect 201
  CASE_ID=$(control-agent-server api GET /api/agent-profiles/qa-f21-case --check profile.revision eq 0 --field profile.id)
  control-agent-server api POST /api/agent-profiles/QA-F21-CASE --json '{"llm_profile_ref": "deepseek-pro"}' --expect 409 \
    --check detail eq 'Profile `QA-F21-CASE` collides with an existing profile whose name differs only in case' \
    --save F21.save-case-variant/conflict
  control-agent-server api GET /api/agent-profiles/qa-f21-case --check profile.id eq "$CASE_ID" --check profile.revision eq 0 \
    --check profile.name eq qa-f21-case --check profile.llm_profile_ref eq deepseek-flash --check profile.persona eq 'QA F21 lower'
  control-agent-server api GET /api/agent-profiles --field profiles \
    | jq -e 'map(.name | ascii_downcase) | map(select(. == "qa-f21-case")) | length == 1'
  control-agent-server api DELETE /api/agent-profiles/qa-f21-case --expect 200
  ```
  The variant is 409 with the collision message; the stored profile keeps
  its lower-case name, id, revision 0 and body, and the list shows one
  profile under either spelling.
- **Names that differ in case on Linux (`F21.case-distinct-names`).**
  The run's store is on the run's own (case-sensitive) directory.
  ```sh
  D="$AGENT_SERVER_VERIFY_RUN/home/.openhands/agent-profiles"
  control-agent-server api GET /api/agent-profiles --expect 200 --quiet
  touch "$D/qa-f21-probe.tmp"
  if [ -e "$D/QA-F21-PROBE.TMP" ]; then rm "$D/qa-f21-probe.tmp"; echo 'case-insensitive store: F21.save-case-variant applies' >&2; false; fi
  rm "$D/qa-f21-probe.tmp"
  control-agent-server api POST /api/agent-profiles/qa-f21-case --json '{"llm_profile_ref": "deepseek-flash"}' --expect 201
  control-agent-server api POST /api/agent-profiles/QA-F21-CASE --json '{"llm_profile_ref": "deepseek-pro"}' --expect 201 \
    --save F21.case-distinct-names/save-upper
  LOWER_ID=$(control-agent-server api GET /api/agent-profiles/qa-f21-case --check profile.llm_profile_ref eq deepseek-flash --field profile.id)
  control-agent-server api GET /api/agent-profiles/QA-F21-CASE --check profile.name eq QA-F21-CASE --check profile.llm_profile_ref eq deepseek-pro \
    --check profile.id ne "$LOWER_ID" --check profile.revision eq 0 --save F21.case-distinct-names/get-upper
  control-agent-server state ls 'home/.openhands/agent-profiles/qa-f21-case.json' --expect-count 1
  control-agent-server state ls 'home/.openhands/agent-profiles/QA-F21-CASE.json' --expect-count 1
  control-agent-server api POST /api/agent-profiles/qa-f21-case/rename --json '{"new_name": "QA-F21-CASE"}' --expect 409 \
    --check detail eq "Agent profile 'QA-F21-CASE' already exists"
  control-agent-server api DELETE /api/agent-profiles/QA-F21-CASE --expect 200
  control-agent-server api GET /api/agent-profiles/qa-f21-case --expect 200 --check profile.id eq "$LOWER_ID"
  control-agent-server api DELETE /api/agent-profiles/qa-f21-case --expect 200
  ```
  Both saves are 201 and create their own file; each name serves its own
  LLM reference and id, the rename onto the other spelling is 409, and
  deleting the upper-case profile leaves the lower-case one.
- **ACP profile (`F21.acp-kind`).**
  ```sh
  control-agent-server api POST /api/agent-profiles/qa-f21-acp --expect 201 \
    --json '{"agent_kind": "acp", "acp_server": "codex", "acp_model": "gpt-5.5", "secret_refs": ["OPENAI_API_KEY"]}'
  ACP=$(control-agent-server api GET /api/agent-profiles/qa-f21-acp --check profile.agent_kind eq acp \
    --check profile.acp_server eq codex --check profile.acp_model eq gpt-5.5 --check profile.acp_prompt_timeout eq 1800 \
    --check profile.acp_startup_timeout eq 90 --check profile.llm_profile_ref missing --check profile.secret_refs contains OPENAI_API_KEY \
    --check profile.revision eq 0 --save F21.acp-kind/get --field profile.id)
  control-agent-server api GET /api/agent-profiles --field profiles \
    | jq -e --arg id "$ACP" 'map(select(.id == $id and .agent_kind == "acp" and .llm_profile_ref == null)) | length == 1'
  ```
  The ACP profile stores its backend and the default timeouts (1800 s
  prompt, 90 s startup) and has no LLM reference in GET or in the list.
- **Save validation (`F21.save-validation`).** Bad bodies under one name.
  ```sh
  control-agent-server api POST /api/agent-profiles/qa-f21-bad --json '{}' --expect 422 \
    --check detail.0.loc contains llm_profile_ref --check detail.0.type eq missing --save F21.save-validation/missing-ref
  control-agent-server api POST /api/agent-profiles/qa-f21-bad --json '{"agent_kind": "acp", "llm_profile_ref": "deepseek-flash"}' \
    --expect 422 --check detail.0.type eq extra_forbidden --check detail.0.loc contains llm_profile_ref
  control-agent-server api POST /api/agent-profiles/qa-f21-bad --json '{"llm_profile_ref": "deepseek-flash", "acp_server": "codex"}' \
    --expect 422 --check detail.0.type eq extra_forbidden --check detail.0.loc contains acp_server
  control-agent-server api POST /api/agent-profiles/qa-f21-bad --json '{"llm_profile_ref": "deepseek-flash", "qa_unknown": 1}' \
    --expect 422 --check detail.0.loc contains qa_unknown
  control-agent-server api POST /api/agent-profiles/qa-f21-bad --json '{"agent_kind": "acp", "acp_server": "qa-nope"}' \
    --expect 422 --check detail.0.type eq literal_error --check detail.0.msg contains claude-code
  control-agent-server api POST /api/agent-profiles/qa-f21-bad --json '{"agent_kind": "qa-nope"}' --expect 422 --check detail.0.type eq union_tag_invalid
  control-agent-server api POST /api/agent-profiles/qa-f21-bad --json '{"llm_profile_ref": "deepseek-flash", "tool_concurrency_limit": 0}' \
    --expect 422 --check detail.0.type eq greater_than_equal --check detail.0.loc contains tool_concurrency_limit
  control-agent-server api POST /api/agent-profiles/qa-f21-bad --json '{"llm_profile_ref": "deepseek-flash", "schema_version": 99}' \
    --expect 422 --check detail eq 'Invalid agent profile'
  control-agent-server api POST /api/agent-profiles/qa-f21-bad --json '["qa"]' --expect 422 --check detail.0.type eq dict_type
  control-agent-server api GET /api/agent-profiles/qa-f21-bad --expect 404
  control-agent-server state ls 'home/.openhands/agent-profiles/qa-f21-bad*' --expect-count 0
  ```
  Each is 422 with `loc`, `type` and `msg` (the schema-version failure
  gives only `Invalid agent profile`), and no `qa-f21-bad` file exists.
- **Name rules (`F21.name-rules`).** The boundary and the bad shapes, on
  every route that takes a name.

  Requires: `F21.save-create`
  ```sh
  L64=qa-f21-$(printf 'n%.0s' $(seq 1 57))
  test ${#L64} -eq 64
  control-agent-server api POST "/api/agent-profiles/$L64" --json '{"llm_profile_ref": "deepseek-flash"}' --expect 201
  control-agent-server api GET "/api/agent-profiles/$L64" --check profile.name eq "$L64"
  control-agent-server api DELETE "/api/agent-profiles/$L64" --expect 200
  control-agent-server api POST "/api/agent-profiles/${L64}n" --json '{"llm_profile_ref": "deepseek-flash"}' --expect 422 \
    --check detail.0.type eq string_too_long --save F21.name-rules/too-long
  control-agent-server api POST /api/agent-profiles/.qa-f21 --json '{"llm_profile_ref": "deepseek-flash"}' --expect 422 \
    --check detail.0.type eq string_pattern_mismatch --save F21.name-rules/leading-dot
  control-agent-server api POST /api/agent-profiles/-qa-f21 --json '{"llm_profile_ref": "deepseek-flash"}' --expect 422
  control-agent-server api POST '/api/agent-profiles/qa%20f21' --json '{"llm_profile_ref": "deepseek-flash"}' --expect 422
  control-agent-server api GET /api/agent-profiles/.qa-f21 --expect 422
  control-agent-server api DELETE /api/agent-profiles/.qa-f21 --expect 422
  control-agent-server api POST /api/agent-profiles/.qa-f21/materialize --json '{}' --expect 422
  control-agent-server api POST /api/agent-profiles/.qa-f21/rename --json '{"new_name": "qa-f21-ok"}' --expect 422
  control-agent-server api POST /api/agent-profiles/qa-f21-coder/rename --json '{"new_name": ".qa-f21"}' --expect 422 \
    --check detail.0.loc contains new_name
  control-agent-server api POST /api/agent-profiles/qa-f21-coder/rename --json '{}' --expect 422 --check detail.0.type eq missing
  ID129=$(printf 'a%.0s' $(seq 1 129))
  control-agent-server api POST "/api/agent-profiles/$ID129/activate" --expect 422 \
    --check detail.0.type eq string_too_long --check detail.0.loc contains profile_id
  control-agent-server api GET /api/agent-profiles/qa-f21-coder --check profile.id eq "$CODER"
  control-agent-server state ls 'home/.openhands/agent-profiles/qa-f21-n*' --expect-count 0
  ```
  The 64-character name round-trips; 65 characters, a leading dot or dash
  and a space are 422 on save, and a leading dot is 422 on GET, DELETE,
  materialize and rename too (every name route shares one path validator),
  as is a bad or missing `new_name`. Activate takes an id with no pattern,
  only a 128-character limit. `qa-f21-coder` is untouched.
- **Unknown names and ids (`F21.not-found`).**

  Requires: `F21.lazy-seed`
  ```sh
  control-agent-server api GET /api/agent-profiles/qa-f21-nope --expect 404 \
    --check detail eq "Agent profile 'qa-f21-nope' not found" --save F21.not-found/get
  control-agent-server api POST /api/agent-profiles/qa-f21-nope/rename --json '{"new_name": "qa-f21-nope2"}' --expect 404 \
    --check detail eq "Agent profile 'qa-f21-nope' not found"
  control-agent-server api POST /api/agent-profiles/qa-f21-nope/materialize --expect 404
  control-agent-server api POST /api/agent-profiles/qa-f21-nope/materialize --json '{}' --expect 404
  control-agent-server api POST /api/agent-profiles/00000000-0000-4000-8000-000000000000/activate --expect 404 \
    --check detail eq "Agent profile with id '00000000-0000-4000-8000-000000000000' not found"
  control-agent-server api POST /api/agent-profiles/qa-f21-coder/activate --expect 404 \
    --check detail eq "Agent profile with id 'qa-f21-coder' not found" --save F21.not-found/activate-by-name
  control-agent-server api DELETE /api/agent-profiles/qa-f21-nope --expect 200 \
    --check message eq "Agent profile 'qa-f21-nope' deleted" --save F21.not-found/delete
  control-agent-server api GET /api/agent-profiles/qa-f21-nope2 --expect 404
  control-agent-server api GET /api/settings --check active_agent_profile_id eq "$SEED"
  ```
  Unknown names are 404 on GET, rename and materialize (with or without an
  empty body); activate is keyed on the id, so a name is 404 too. DELETE is
  idempotent and the pointer is untouched.
- **Activate by id (`F21.activate`).** Point at `qa-f21-coder`, whose LLM
  (`deepseek-pro`), tools and persona differ from the live settings.

  Requires: `F21.save-create`
  ```sh
  BEFORE=$(control-agent-server api GET /api/settings --field agent_settings | jq -S -c .)
  control-agent-server api POST "/api/agent-profiles/$CODER/activate" --expect 200 --check id eq "$CODER" \
    --check agent_settings_applied eq false --save F21.activate/activate
  control-agent-server api GET /api/agent-profiles --check active_agent_profile_id eq "$CODER"
  control-agent-server api GET /api/settings --check active_agent_profile_id eq "$CODER" --check active_profile eq deepseek-flash \
    --check agent_settings.llm.model eq deepseek/deepseek-flash --save F21.activate/settings
  AFTER=$(control-agent-server api GET /api/settings --field agent_settings | jq -S -c .)
  test "$BEFORE" = "$AFTER"
  ```
  The pointer moves in both views while `agent_settings` (still
  `deepseek-flash`) is identical before and after.
- **Activate over a corrupt settings file (`F21.activate-corrupt-settings`).**
  The settings file is replaced with text that is not JSON (as a crash or a
  bad edit would leave it), then restored.

  Requires: `F21.save-create`
  ```sh
  SETTINGS="$AGENT_SERVER_VERIFY_RUN/home/.openhands/settings.json"
  KEEP="$AGENT_SERVER_VERIFY_RUN/private/qa-f21-settings.json"
  cp "$SETTINGS" "$KEEP"
  trap 'cp "$KEEP" "$SETTINGS" && rm -f "$KEEP"' EXIT
  control-agent-server api POST "/api/agent-profiles/$CODER/activate" --expect 200 --check id eq "$CODER"
  printf '{not json' > "$SETTINGS"
  control-agent-server api POST "/api/agent-profiles/$CODER/activate" --expect 500 \
    --check exception contains 'Failed to activate agent profile' --save F21.activate-corrupt-settings/corrupt
  test "$(cat "$SETTINGS")" = '{not json'
  cp "$KEEP" "$SETTINGS"
  control-agent-server api POST "/api/agent-profiles/$CODER/activate" --expect 200 --check id eq "$CODER"
  control-agent-server api GET /api/settings --check active_agent_profile_id eq "$CODER" --check llm_api_key_is_set eq true \
    --check agent_settings.llm.model eq deepseek/deepseek-flash
  ```
  With a readable file the activation is 200. Over the corrupt file it is a
  deliberate 500 (`exception` `500: Failed to activate agent profile`; the
  LLM-profile and meta-profile activations answer 409 here, F20 and F22),
  and the file still holds the corrupt text: the server refused to replace
  it with defaults. With the original file back, activation is 200 again
  and the settings, key included, are intact.
- **Reads and delete over a corrupt settings file (`F21.corrupt-settings-fail-closed`).**
  The same unparsable `settings.json` as the activation bullet, with a
  throwaway profile to try to delete; the original file comes back on exit.

  Requires: `F21.save-create`
  ```sh
  SETTINGS="$AGENT_SERVER_VERIFY_RUN/home/.openhands/settings.json"
  KEEP="$AGENT_SERVER_VERIFY_RUN/private/qa-f21-settings-reads.json"
  cp "$SETTINGS" "$KEEP"
  trap 'cp "$KEEP" "$SETTINGS" && rm -f "$KEEP"; control-agent-server api DELETE /api/agent-profiles/qa-f21-doomed --expect 200,409 >/dev/null || true' EXIT
  control-agent-server api POST /api/agent-profiles/qa-f21-doomed --json '{"llm_profile_ref": "deepseek-flash"}' --expect 201
  control-agent-server api GET /api/agent-profiles --expect 200 --quiet
  printf '{not json' > "$SETTINGS"
  control-agent-server api GET /api/agent-profiles --expect 409 \
    --check detail eq 'Settings file is corrupted or encrypted with a different key' --save F21.corrupt-settings-fail-closed/list
  control-agent-server api POST /api/agent-profiles/qa-f21-coder/materialize --json '{}' --expect 409 \
    --check detail eq 'Settings file is corrupted or encrypted with a different key' --save F21.corrupt-settings-fail-closed/materialize
  control-agent-server api GET /api/agent-profiles/qa-f21-coder --expect 200 --check profile.id eq "$CODER"
  control-agent-server api DELETE /api/agent-profiles/qa-f21-doomed --expect 409 \
    --check detail eq 'Settings file is corrupted or encrypted with a different key' --save F21.corrupt-settings-fail-closed/delete
  control-agent-server state ls 'home/.openhands/agent-profiles/qa-f21-doomed.json' --expect-count 1
  test "$(cat "$SETTINGS")" = '{not json'
  cp "$KEEP" "$SETTINGS"
  control-agent-server api GET /api/agent-profiles --expect 200 --field profiles | jq -e 'map(.name) | index("qa-f21-doomed") != null'
  control-agent-server api DELETE /api/agent-profiles/qa-f21-doomed --expect 200
  control-agent-server state ls 'home/.openhands/agent-profiles/qa-f21-doomed.json' --expect-count 0
  ```
  Over the corrupt file the list and the stored materialize are 409 rather
  than answers built from default settings; reading one profile by name
  does not touch the settings and stays 200. DELETE reads the settings
  before removing anything, so it is 409 and `qa-f21-doomed.json` is still
  on disk. The corrupt text is left as written; with the original file
  back the list shows the profile and DELETE removes it.
- **Rename (`F21.rename`).** Rename the active profile, then the edge cases.

  Requires: `F21.save-create`, `F21.acp-kind`
  ```sh
  control-agent-server api POST /api/agent-profiles/qa-f21-coder/rename --json '{"new_name": "qa-f21-coder2"}' --expect 200 \
    --check name eq qa-f21-coder2 --check message eq "Agent profile 'qa-f21-coder' renamed to 'qa-f21-coder2'" --save F21.rename/rename
  control-agent-server api GET /api/agent-profiles/qa-f21-coder2 --check profile.id eq "$CODER" --check profile.name eq qa-f21-coder2 \
    --check profile.revision eq 1 --save F21.rename/get
  control-agent-server api GET /api/agent-profiles/qa-f21-coder --expect 404
  control-agent-server api GET /api/agent-profiles --check active_agent_profile_id eq "$CODER"
  control-agent-server state cat home/.openhands/agent-profiles/qa-f21-coder2.json --check name eq qa-f21-coder2 --check id eq "$CODER"
  control-agent-server state ls 'home/.openhands/agent-profiles/qa-f21-coder.json' --expect-count 0
  control-agent-server api POST /api/agent-profiles/qa-f21-coder2/rename --json '{"new_name": "qa-f21-coder2"}' --expect 200 \
    --check message eq "Agent profile 'qa-f21-coder2' unchanged (same name)"
  control-agent-server api POST /api/agent-profiles/qa-f21-coder2/rename --json '{"new_name": "qa-f21-acp"}' --expect 409 \
    --check detail eq "Agent profile 'qa-f21-acp' already exists" --save F21.rename/conflict
  control-agent-server api GET /api/agent-profiles/qa-f21-acp --check profile.id eq "$ACP"
  control-agent-server api POST /api/agent-profiles/qa-f21-coder2/rename --json '{"new_name": "qa-f21-coder"}' --expect 200
  control-agent-server api GET /api/agent-profiles/qa-f21-coder --check profile.id eq "$CODER"
  ```
  The id and revision move with the file (whose `name` field is
  rewritten), the pointer still names the id, the old name is free, the
  same-name rename is a no-op, and a taken name is 409 with both profiles
  intact. The profile is renamed back for later bullets.
- **Delete (`F21.delete`).** A profile that is not active, then one that is.

  Requires: `F21.save-create`
  ```sh
  DEFAULT_ID=$(control-agent-server api GET /api/agent-profiles --field profiles | jq -r '.[] | select(.name == "default") | .id')
  control-agent-server api POST "/api/agent-profiles/$CODER/activate" --expect 200
  control-agent-server api POST /api/agent-profiles/qa-f21-tmp --json '{"llm_profile_ref": "deepseek-flash"}' --expect 201
  control-agent-server api DELETE /api/agent-profiles/qa-f21-tmp --expect 200 --check message eq "Agent profile 'qa-f21-tmp' deleted" \
    --save F21.delete/delete
  control-agent-server api GET /api/agent-profiles/qa-f21-tmp --expect 404
  control-agent-server state ls 'home/.openhands/agent-profiles/qa-f21-tmp.json' --expect-count 0
  control-agent-server api GET /api/settings --check active_agent_profile_id eq "$CODER"
  control-agent-server api POST /api/agent-profiles/qa-f21-doomed --json '{"llm_profile_ref": "deepseek-flash"}' --expect 201
  DOOMED=$(control-agent-server api GET /api/agent-profiles/qa-f21-doomed --field profile.id)
  control-agent-server api POST "/api/agent-profiles/$DOOMED/activate" --expect 200
  control-agent-server api DELETE /api/agent-profiles/qa-f21-doomed --expect 200
  control-agent-server api GET /api/agent-profiles --check active_agent_profile_id eq "$DEFAULT_ID" --save F21.delete/list-after-active \
    --field profiles | jq -e 'map(.name) | (index("qa-f21-doomed") == null) and (map(select(. == "default")) | length == 1)'
  control-agent-server api GET /api/settings --check active_agent_profile_id eq "$DEFAULT_ID" --check agent_settings.agent_kind eq openhands \
    --check agent_settings.llm.model eq deepseek/deepseek-flash
  control-agent-server api POST "/api/agent-profiles/$CODER/activate" --expect 200
  ```
  The inactive delete removes the file and keeps the pointer; deleting the
  active profile selects the existing default in both views, leaves
  OpenHands settings alone, and preserves the default id. The pointer
  goes back to `qa-f21-coder`.
- **Delete racing a rename (`F21.delete-rename-race`), known bug #7588.**
  DELETE looks the id up by name, reads `settings.json`, removes the file
  by name, then clears the pointer if it still names that id. To land the
  rename between the lookup and the removal every time, `settings.json` is
  briefly a named pipe: the DELETE blocks on reading it, the rename runs,
  and a small feeder then serves the saved settings to each read until the
  server writes a regular file again (or the DELETE ends; a regular copy is
  put back then). Only real routes are driven; the pipe only holds the
  DELETE still.
  ```sh
  SETTINGS="$AGENT_SERVER_VERIFY_RUN/home/.openhands/settings.json"
  KEEP="$AGENT_SERVER_VERIFY_RUN/private/qa-f21-race-settings.json"
  FEED="$AGENT_SERVER_VERIFY_RUN/private/qa-f21-race-feed.py"
  GO="$AGENT_SERVER_VERIFY_RUN/private/qa-f21-race-go"
  PREV=$(control-agent-server api GET /api/agent-profiles --field active_agent_profile_id)
  control-agent-server api POST /api/agent-profiles/qa-f21-race --json '{"llm_profile_ref": "deepseek-flash"}' --expect 201
  RACE=$(control-agent-server api GET /api/agent-profiles/qa-f21-race --field profile.id)
  control-agent-server api POST "/api/agent-profiles/$RACE/activate" --expect 200
  cat > "$FEED" <<'PY'
  import errno, os, stat, sys, time
  fifo, src, go = sys.argv[1:4]
  data, end, first = open(src, "rb").read(), time.time() + 60, True
  def is_fifo():
      try:
          return stat.S_ISFIFO(os.stat(fifo).st_mode)
      except FileNotFoundError:
          return False
  while time.time() < end and is_fifo():
      try:
          fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
      except OSError as e:
          if e.errno != errno.ENXIO:
              raise
          time.sleep(0.01)
          continue
      if first:  # a reader is waiting: hold it until the go file appears
          open(go + ".ready", "w").close()
          while not os.path.exists(go) and time.time() < end:
              time.sleep(0.01)
          first = False
      os.set_blocking(fd, True)
      os.write(fd, data)
      os.close(fd)
      time.sleep(0.2)
  PY
  cp "$SETTINGS" "$KEEP"
  qa_f21_race_cleanup() {
    touch "$GO"
    kill "$FEEDER" 2>/dev/null || true
    if [ -p "$SETTINGS" ]; then rm -f "$SETTINGS"; cp "$KEEP" "$SETTINGS"; fi
    rm -f "$KEEP" "$FEED" "$GO" "$GO.ready"
    control-agent-server api DELETE /api/agent-profiles/qa-f21-raced --expect 200 >/dev/null
    control-agent-server api DELETE /api/agent-profiles/qa-f21-race --expect 200 >/dev/null
    control-agent-server api POST "/api/agent-profiles/$PREV/activate" --expect 200 >/dev/null
  }
  trap qa_f21_race_cleanup EXIT
  rm "$SETTINGS" && mkfifo -m 600 "$SETTINGS"
  python3 "$FEED" "$SETTINGS" "$KEEP" "$GO" &
  FEEDER=$!
  control-agent-server api DELETE /api/agent-profiles/qa-f21-race --expect 200 --check message eq "Agent profile 'qa-f21-race' deleted" \
    --save F21.delete-rename-race/delete &
  DEL=$!
  for _ in $(seq 1 300); do [ -e "$GO.ready" ] && break; sleep 0.1; done
  test -e "$GO.ready"
  control-agent-server api POST /api/agent-profiles/qa-f21-race/rename --json '{"new_name": "qa-f21-raced"}' --expect 200 \
    --save F21.delete-rename-race/rename
  touch "$GO"
  wait "$DEL"
  kill "$FEEDER" 2>/dev/null || true
  if [ -p "$SETTINGS" ]; then rm "$SETTINGS"; cp "$KEEP" "$SETTINGS"; fi
  control-agent-server api GET /api/agent-profiles/qa-f21-raced --expect 200 --check profile.id eq "$RACE"
  control-agent-server api GET /api/agent-profiles/qa-f21-race --expect 404
  ACTIVE=$(control-agent-server api GET /api/agent-profiles --expect 200 --save F21.delete-rename-race/list \
    | jq -r '.response.body as $b | [$b.profiles[] | select(.id == $b.active_agent_profile_id) | .name][0]')
  control-agent-server assert --value "{\"active\": \"$ACTIVE\"}" --check active eq qa-f21-raced  # bug: value.active eq default
  ```
  The DELETE is held after its lookup; the rename answers 200; the DELETE
  then answers 200 having removed nothing, and `qa-f21-raced` still has
  `RACE`. The pointer should still be on `qa-f21-raced`; with #7588 the
  DELETE compares the pointer with the id it looked up, clears it, and
  `default` becomes active (both clients saw 200). The exit trap deletes
  `qa-f21-raced` and points back at the profile that was active before.
- **Active ACP reset (`F21.delete-active-acp-reset`).** Live settings on
  ACP with one MCP server, then the active profile is deleted.

  Requires: `F21.save-create`
  ```sh
  DEFAULT_ID=$(control-agent-server api GET /api/agent-profiles --field profiles | jq -r '.[] | select(.name == "default") | .id')
  control-agent-server api PATCH /api/settings --json '{"agent_settings_diff": {"agent_kind": "acp", "acp_server": "codex"}}' \
    --expect 200 --check agent_settings.agent_kind eq acp
  control-agent-server api POST /api/settings/mcp/qa-f21-mcp --expect 201 \
    --json '{"transport": "http", "url": "https://example.invalid/mcp", "description": "QA F21"}'
  control-agent-server api POST /api/agent-profiles/qa-f21-acp-active --json '{"agent_kind": "acp", "acp_server": "codex"}' --expect 201
  ACTIVE_ACP=$(control-agent-server api GET /api/agent-profiles/qa-f21-acp-active --field profile.id)
  control-agent-server api POST "/api/agent-profiles/$ACTIVE_ACP/activate" --expect 200
  control-agent-server api GET /api/settings --check active_agent_profile_id eq "$ACTIVE_ACP" --check agent_settings.agent_kind eq acp \
    --check agent_settings.mcp_config.qa-f21-mcp exists
  control-agent-server api DELETE /api/agent-profiles/qa-f21-acp-active --expect 200
  control-agent-server api GET /api/settings --check active_agent_profile_id eq "$DEFAULT_ID" --check agent_settings.agent_kind eq openhands \
    --check agent_settings.acp_server missing --check agent_settings.mcp_config.qa-f21-mcp.url eq https://example.invalid/mcp \
    --save F21.delete-active-acp-reset/settings
  control-agent-server api POST /api/profiles/deepseek-flash/activate --expect 200
  control-agent-server api POST "/api/agent-profiles/$CODER/activate" --expect 200
  control-agent-server api GET /api/settings --check agent_settings.llm.model eq deepseek/deepseek-flash \
    --check llm_api_key_is_set eq true --check active_agent_profile_id eq "$CODER"
  ```
  After the delete the pointer selects `default` and `agent_settings` are fresh
  OpenHands defaults that still hold `qa-f21-mcp`. Re-activating the
  `deepseek-flash` LLM profile and `qa-f21-coder` restores the run.
- **Materialize a resolvable profile (`F21.materialize-valid`).** A stored
  profile that names the active LLM profile, `qa-f21-mcp` and a secret.

  Requires: `F21.save-create`
  ```sh
  control-agent-server api POST /api/agent-profiles/qa-f21-preview --expect 201 \
    --json '{"llm_profile_ref": "deepseek-flash", "tools": [], "mcp_server_refs": ["qa-f21-mcp"], "secret_refs": ["QA_F21_ALLOWED"], "system_message_suffix": "QA F21 suffix"}'
  N_CONV=$(control-agent-server api GET /api/conversations/count --field .)
  control-agent-server api POST /api/agent-profiles/qa-f21-preview/materialize --expect 200 --quiet \
    --check agent_kind eq openhands --check valid eq true --check errors len-eq 0 --check llm_profile_ref eq deepseek-flash \
    --check llm_profile_resolved eq true --check llm_api_key_set eq true --check resolved_mcp_config_keys contains qa-f21-mcp \
    --check dangling_mcp_server_refs len-eq 0 --check resolved_skills contains qa-f21-skill --check secret_refs contains QA_F21_ALLOWED \
    --check resolved_settings.llm.model eq deepseek/deepseek-flash --check resolved_settings.llm.api_key eq '**********' \
    --check resolved_settings.tools len-eq 0 --check resolved_settings.mcp_config.qa-f21-mcp.url eq https://example.invalid/mcp \
    --check resolved_settings.agent_context.system_message_suffix eq 'QA F21 suffix' --save F21.materialize-valid/stored
  RAW="$AGENT_SERVER_VERIFY_RUN/private/qa-f21-materialize.json"
  control-agent-server api POST /api/agent-profiles/qa-f21-preview/materialize --expect 200 --quiet --raw-out "$RAW"
  grep -q deepseek/deepseek-flash "$RAW"
  if grep -qF "$DEEPSEEK_API_KEY" "$RAW"; then false; fi
  rm -f "$RAW"
  control-agent-server api GET /api/agent-profiles/qa-f21-preview --check profile.revision eq 0
  control-agent-server api GET /api/conversations/count --check . eq "$N_CONV"
  control-agent-server api GET /api/settings --check active_agent_profile_id eq "$CODER"
  ```
  The preview resolves everything, lists `qa-f21-skill` among the skills,
  masks the key in `resolved_settings`, and the raw body (kept in the
  run's private directory and removed) never contains the key. The
  profile's revision, the conversation count and the pointer are
  unchanged.
- **Dangling references (`F21.materialize-dangling`).** Saving does not
  check references; materialize reports them.
  ```sh
  control-agent-server api POST /api/agent-profiles/qa-f21-dangling --expect 201 \
    --json '{"llm_profile_ref": "qa-f21-missing", "tools": [], "mcp_server_refs": ["qa-f21-mcp", "qa-f21-nomcp"], "enable_classify_and_switch_llm_tool": true, "meta_profile_ref": "qa-f21-nometa"}'
  control-agent-server api POST /api/agent-profiles/qa-f21-dangling/materialize --expect 200 --check valid eq false \
    --check errors contains "LLM profile 'qa-f21-missing' not found" --check errors contains 'MCP server(s) not configured: qa-f21-nomcp' \
    --check errors contains "Meta-profile 'qa-f21-nometa' not found" --check llm_profile_resolved eq false \
    --check dangling_mcp_server_refs len-eq 1 --check dangling_mcp_server_refs contains qa-f21-nomcp \
    --check resolved_mcp_config_keys contains qa-f21-mcp --check dangling_meta_profile_ref eq qa-f21-nometa \
    --check resolved_settings missing --save F21.materialize-dangling/stored
  control-agent-server api POST /api/agent-profiles/qa-f21-dangling/materialize --expect 200 \
    --json '{"profile": {"llm_profile_ref": "deepseek-flash", "tools": [{"name": "qa_no_such_tool"}], "mcp_server_refs": []}}' \
    --check valid eq false --check unusable_tools contains qa_no_such_tool \
    --check errors contains 'Tool(s) this server cannot run: qa_no_such_tool' --check resolved_settings missing --save F21.materialize-dangling/tool
  control-agent-server api DELETE /api/agent-profiles/qa-f21-dangling --expect 200
  ```
  Both are 200 with `valid` false: the three missing references are listed
  together (the existing `qa-f21-mcp` still resolves), and an unknown tool
  is reported as unusable.
- **Draft preview (`F21.materialize-draft`).** Drafts are never saved.
  ```sh
  control-agent-server api POST /api/agent-profiles/qa-f21-draft/materialize --expect 200 \
    --json '{"profile": {"name": "qa-f21-other", "agent_kind": "acp", "acp_server": "claude-code"}}' \
    --check agent_kind eq acp --check valid eq true --check acp_api_key_secret_name eq ANTHROPIC_API_KEY \
    --check acp_base_url_secret_name eq ANTHROPIC_BASE_URL --check llm_profile_ref missing \
    --check resolved_settings.acp_server eq claude-code --save F21.materialize-draft/acp
  control-agent-server api GET /api/agent-profiles/qa-f21-draft --expect 404
  control-agent-server api GET /api/agent-profiles/qa-f21-other --expect 404
  control-agent-server api POST /api/agent-profiles/qa-f21-acp/materialize --expect 200 \
    --check acp_api_key_secret_name eq OPENAI_API_KEY --check acp_file_secret_names contains CODEX_AUTH_JSON
  control-agent-server api POST /api/agent-profiles/qa-f21-preview/materialize --expect 200 --quiet \
    --json '{"profile": {"llm_profile_ref": "deepseek-flash", "tools": [], "mcp_server_refs": [], "disabled_skills": ["qa-f21-skill"]}}' \
    --check valid eq true --check disabled_skills contains qa-f21-skill --check resolved_skills not-contains qa-f21-skill \
    --check resolved_skills len-ge 1 --check resolved_mcp_config_keys len-eq 0 --save F21.materialize-draft/disabled-skill
  control-agent-server api POST /api/agent-profiles/qa-f21-preview/materialize --expect 200 --quiet \
    --json '{"profile": {"llm_profile_ref": "deepseek-flash", "tools": []}}' --check valid eq true --check mcp_server_refs missing \
    --check resolved_mcp_config_keys contains qa-f21-mcp --check resolved_settings.mcp_config.qa-f21-mcp.url eq https://example.invalid/mcp \
    --save F21.materialize-draft/all-mcp
  control-agent-server api GET /api/agent-profiles/qa-f21-preview --check profile.disabled_skills len-eq 0 \
    --check profile.mcp_server_refs contains qa-f21-mcp --check profile.revision eq 0
  control-agent-server api POST /api/agent-profiles/qa-f21-draft/materialize --json '{"profile": "qa"}' --expect 422 \
    --check detail.0.msg contains 'profile must be an object'
  control-agent-server api POST /api/agent-profiles/qa-f21-draft/materialize --expect 422 \
    --json '{"profile": {"agent_kind": "acp", "llm_profile_ref": "deepseek-flash"}}' --check detail.0.type eq extra_forbidden
  control-agent-server api POST /api/agent-profiles/qa-f21-draft/materialize --json '{"qa_extra": 1}' --expect 422 \
    --check detail.0.type eq extra_forbidden --save F21.materialize-draft/extra-key
  control-agent-server api DELETE /api/settings/mcp/qa-f21-mcp --expect 200
  ```
  The ACP drafts report the provider's credential secret names (Claude
  Code: `ANTHROPIC_API_KEY`; the stored Codex profile: `OPENAI_API_KEY` or
  the `CODEX_AUTH_JSON` file) and nothing is stored under either name. A
  draft over the stored `qa-f21-preview` drops `qa-f21-skill` from the
  skills (the stored preview listed it) and, with `mcp_server_refs` `[]`,
  resolves no MCP server, while a draft without `mcp_server_refs` (null)
  resolves `qa-f21-mcp`; the stored profile stays as it was. A non-object
  draft, a cross-kind field and an unknown top-level key are 422. The MCP
  server is removed.
- **At most 50 (`F21.limit`).** Fill the store to the cap. About fifty API
  calls each way, so the bullet takes about a minute.
  ```sh
  N=$(control-agent-server api GET /api/agent-profiles --field profiles | jq length)
  test "$N" -lt 50
  for i in $(seq "$N" 49); do
    control-agent-server api POST "/api/agent-profiles/qa-f21-fill-$i" --json '{"llm_profile_ref": "deepseek-flash"}' --expect 201 --quiet >/dev/null
  done
  control-agent-server api GET /api/agent-profiles --check profiles len-eq 50 --quiet
  control-agent-server api POST /api/agent-profiles/qa-f21-over --json '{"llm_profile_ref": "deepseek-flash"}' --expect 409 \
    --check detail eq 'Agent profile limit reached (50). Delete a profile before saving a new one.' --save F21.limit/over
  control-agent-server api GET /api/agent-profiles/qa-f21-over --expect 404
  control-agent-server state ls 'home/.openhands/agent-profiles/qa-f21-over.json' --expect-count 0
  control-agent-server api POST /api/agent-profiles/qa-f21-fill-49 --json '{"llm_profile_ref": "deepseek-pro"}' --expect 201
  control-agent-server api GET /api/agent-profiles/qa-f21-fill-49 --check profile.revision eq 1 --check profile.llm_profile_ref eq deepseek-pro
  for i in $(seq "$N" 49); do
    control-agent-server api DELETE "/api/agent-profiles/qa-f21-fill-$i" --expect 200 --quiet >/dev/null
  done
  control-agent-server api GET /api/agent-profiles --check profiles len-eq "$N" --quiet
  ```
  The 51st create is 409 and leaves no file, while an overwrite at the cap
  is 201; the fillers are deleted again.
- **Corrupt file (`F21.corrupt-file`).** A file in the store that is not
  JSON (written directly, as a crash or a bad edit would leave it).
  ```sh
  printf '{not json' > "$AGENT_SERVER_VERIFY_RUN/home/.openhands/agent-profiles/qa-f21-corrupt.json"
  control-agent-server api GET /api/agent-profiles --expect 200 --field profiles \
    | jq -e 'map(.name) | (index("qa-f21-corrupt") == null) and (index("qa-f21-coder") != null)'
  control-agent-server api GET /api/agent-profiles/qa-f21-corrupt --expect 400 \
    --check detail contains 'Failed to load profile' --save F21.corrupt-file/get
  control-agent-server api POST /api/agent-profiles/qa-f21-corrupt/materialize --json '{}' --expect 400 --check detail contains 'Failed to load profile'
  control-agent-server api POST /api/agent-profiles/qa-f21-corrupt/rename --json '{"new_name": "qa-f21-corrupt2"}' --expect 400
  control-agent-server api DELETE /api/agent-profiles/qa-f21-corrupt --expect 200
  control-agent-server state ls 'home/.openhands/agent-profiles/qa-f21-corrupt*' --expect-count 0
  ```
  The list skips the file and still answers; reading, previewing or
  renaming it is 400 with the JSON error; DELETE removes it.
- **Start a conversation from a profile (`F21.conversation-start`).** One
  tiny DeepSeek run on a profile that names `deepseek-pro`, while
  `deepseek-flash` stays the active LLM.
  ```sh
  control-agent-server api POST /api/agent-profiles/qa-f21-runner --json '{"llm_profile_ref": "deepseek-pro", "tools": [], "mcp_server_refs": []}' --expect 201
  RUNNER=$(control-agent-server api GET /api/agent-profiles/qa-f21-runner --field profile.id)
  control-agent-server api GET /api/settings --check active_profile eq deepseek-flash --check agent_settings.llm.model eq deepseek/deepseek-flash \
    --check agent_settings.tools missing
  RCID=$(control-agent-server conversation start --agent-profile qa-f21-runner --no-autotitle --prompt 'Reply with exactly: ok' \
    --wait --until finished,error,stuck --timeout 240 --print-id --save F21.conversation-start/start)
  control-agent-server api GET "/api/conversations/$RCID" --quiet --check execution_status eq finished \
    --check launched_agent_profile.agent_profile_id eq "$RUNNER" --check launched_agent_profile.revision eq 0 \
    --check agent.llm.model eq deepseek/deepseek-v4-pro --check agent.tools len-eq 0 \
    --check stats.usage_to_metrics.default.model_name eq deepseek/deepseek-v4-pro \
    --check stats.usage_to_metrics.default.accumulated_token_usage.prompt_tokens gt 0 --save F21.conversation-start/get
  control-agent-server conversation events "$RCID" --key stats --contains deepseek/deepseek-v4-pro --expect-min 1
  control-agent-server ws listen "/sockets/events/$RCID" --query resend_mode=all --expect-kind SystemPromptEvent \
    --expect-kind MessageEvent --duration 5 --save F21.conversation-start/ws-replay
  control-agent-server api POST /api/agent-profiles/qa-f21-runner --json '{"llm_profile_ref": "deepseek-flash", "tools": [], "mcp_server_refs": []}' --expect 201
  control-agent-server api GET /api/agent-profiles/qa-f21-runner --check profile.revision eq 1 --check profile.id eq "$RUNNER"
  control-agent-server api GET "/api/conversations/$RCID" --quiet --check launched_agent_profile.revision eq 0 \
    --check agent.llm.model eq deepseek/deepseek-v4-pro
  ```
  The conversation finishes on `deepseek/deepseek-v4-pro` (the profile's
  LLM, not the active `deepseek-flash`): the agent, the stats, the `stats`
  state event and the WebSocket replay agree. Its agent has the profile's
  empty tool list, where the live settings (`tools` null) would give the
  server's standard tools, and `launched_agent_profile`
  names the profile id at revision 0. Editing the profile afterwards bumps
  its revision but not the conversation's record or model.
- **Secret scope (`F21.secret-scope`).** The same two start-time secrets on
  a scoped and an unscoped profile; neither conversation runs.

  Requires: `F21.conversation-start`
  ```sh
  control-agent-server api POST /api/agent-profiles/qa-f21-scoped --expect 201 \
    --json '{"llm_profile_ref": "deepseek-flash", "tools": [], "mcp_server_refs": [], "secret_refs": ["QA_F21_ALLOWED"]}'
  SCID=$(control-agent-server conversation start --agent-profile qa-f21-scoped --no-autotitle \
    --secret QA_F21_ALLOWED=qa-f21-allowed-value --secret QA_F21_OTHER=qa-f21-other-value --print-id)
  UCID=$(control-agent-server conversation start --agent-profile qa-f21-runner --no-autotitle \
    --secret QA_F21_ALLOWED=qa-f21-allowed-value --secret QA_F21_OTHER=qa-f21-other-value --print-id)
  control-agent-server api PATCH "/api/conversations/$SCID" --json '{"tags": {"qa": "f21-scope"}}' --expect 200 --quiet
  control-agent-server api PATCH "/api/conversations/$UCID" --json '{"tags": {"qa": "f21-scope"}}' --expect 200 --quiet
  control-agent-server api GET "/api/conversations/$SCID" --quiet --check launched_agent_profile.secret_refs len-eq 1 \
    --check launched_agent_profile.secret_refs contains QA_F21_ALLOWED \
    --check secret_registry.secret_sources.QA_F21_ALLOWED.kind eq StaticSecret \
    --check secret_registry.secret_sources.QA_F21_OTHER missing --save F21.secret-scope/scoped
  control-agent-server api GET "/api/conversations/$UCID" --quiet --check launched_agent_profile.agent_profile_id eq "$RUNNER" \
    --check launched_agent_profile.secret_refs missing \
    --check secret_registry.secret_sources.QA_F21_ALLOWED.kind eq StaticSecret \
    --check secret_registry.secret_sources.QA_F21_OTHER.kind eq StaticSecret --save F21.secret-scope/unscoped
  control-agent-server state grep QA_F21_OTHER --glob "server/workspace/conversations/${UCID//-/}/base_state.json"
  control-agent-server state grep QA_F21_ALLOWED --glob "server/workspace/conversations/${SCID//-/}/base_state.json"
  control-agent-server state grep QA_F21_OTHER --glob "server/workspace/conversations/${SCID//-/}/**/*" --expect-none
  control-agent-server state grep qa-f21-other-value --glob 'server/**/*' --expect-none
  ```
  Both creates succeed. After a tag edit saves each conversation's state,
  the scoped one records the allow-list and keeps only `QA_F21_ALLOWED`,
  while the unscoped one (also launched from a profile, `qa-f21-runner`,
  which has no `secret_refs`) keeps both, so the filter comes from
  `secret_refs`. On disk the unscoped conversation's state names
  `QA_F21_OTHER` and the scoped one's names only `QA_F21_ALLOWED` (no file
  of the scoped conversation mentions the dropped name). No plaintext
  secret value is stored.
- **Launch additions (`F21.launch-additions`).** A deployment appends text
  to a profile's prompt suffix at start time; the conversation gets one
  queued message and does not run.
  ```sh
  control-agent-server api POST /api/agent-profiles/qa-f21-additions --expect 201 \
    --json '{"llm_profile_ref": "deepseek-flash", "tools": [], "mcp_server_refs": [], "system_message_suffix": "QA F21 profile suffix"}'
  ADDID=$(control-agent-server api GET /api/agent-profiles/qa-f21-additions --check profile.revision eq 0 --field profile.id)
  ACID=$(control-agent-server conversation start --agent-profile qa-f21-additions --no-autotitle --no-run --prompt 'QA F21 additions, not run' \
    --body-json '{"agent_launch_additions": {"system_message_suffix_append": "QA_F21_APPENDED"}}' --print-id --save F21.launch-additions/start)
  control-agent-server api GET "/api/conversations/$ACID" --quiet --check launched_agent_profile.agent_profile_id eq "$ADDID" \
    --check launched_agent_profile.revision eq 0 --check agent_launch_additions missing \
    --check agent.agent_context.system_message_suffix eq "$(printf 'QA F21 profile suffix\n\nQA_F21_APPENDED')" --save F21.launch-additions/get
  control-agent-server conversation events "$ACID" --kinds SystemPromptEvent --contains QA_F21_APPENDED --expect-count 1
  control-agent-server state grep QA_F21_APPENDED --glob "server/workspace/conversations/${ACID//-/}/base_state.json"
  control-agent-server state grep QA_F21_APPENDED --glob "server/workspace/conversations/${ACID//-/}/meta.json" --expect-none
  control-agent-server state cat meta.json --conversation "$ACID" --check agent_launch_additions missing --check launched_agent_profile.agent_profile_id eq "$ADDID"
  control-agent-server api GET /api/agent-profiles/qa-f21-additions --check profile.id eq "$ADDID" --check profile.revision eq 0 \
    --check profile.system_message_suffix eq 'QA F21 profile suffix'
  N_CONV=$(control-agent-server api GET /api/conversations/count --field .)
  W="$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f21-additions"
  mkdir -p "$W"
  control-agent-server api POST /api/conversations --expect 422 \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent_profile_id\": \"$ADDID\", \"agent_launch_additions\": {\"qa_unknown\": \"x\"}}" \
    --check detail.0.type eq extra_forbidden --check detail.0.loc contains qa_unknown --save F21.launch-additions/unknown-key
  LONG=$(printf 'a%.0s' $(seq 1 32769))
  control-agent-server api POST /api/conversations --expect 422 --quiet \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent_profile_id\": \"$ADDID\", \"agent_launch_additions\": {\"system_message_suffix_append\": \"$LONG\"}}" \
    --check detail.0.type eq string_too_long --check detail.0.loc contains system_message_suffix_append \
    --check detail.0.ctx.max_length eq 32768 --save F21.launch-additions/too-long
  control-agent-server api GET /api/conversations/count --check . eq "$N_CONV"
  ```
  The started agent's suffix is the profile's suffix, a blank line, then the
  appended text, and the `SystemPromptEvent` (emitted when the message is
  queued) carries it; the conversation records the profile at revision 0.
  The text is in the agent state (`base_state.json`) but the additions are
  not a stored conversation field (`meta.json` has neither the field nor
  the text), and the stored profile is unchanged. An unknown key and a
  32769-character value (the limit is 32768) are 422, and the conversation
  count does not move.
- **LLM routes (`F21.llm-routes`).** A profile whose default route is
  `deepseek-pro` and which may also use `deepseek-flash` and a keyless
  `qa-f21-route-extra` (never called); one start on the default route, one
  with `selected_llm_profile_ref` that runs a tiny DeepSeek turn, the
  refused selections, dangling routes, `"all"`, a one-route list, and the
  LLM-profile delete and rename that the routes pin. Everything it creates
  is deleted at the end.
  ```sh
  control-agent-server llm set --profile qa-f21-route-extra --model openai/qa-f21-route --base-url http://127.0.0.1:9/v1 \
    --no-api-key --no-validate --no-activate --num-retries 0
  control-agent-server api POST /api/agent-profiles/qa-f21-routes --expect 201 \
    --json '{"llm_profile_ref": "deepseek-pro", "available_llm_profile_refs": ["deepseek-flash", "deepseek-pro", "qa-f21-route-extra"], "tools": [], "mcp_server_refs": []}'
  RT_ID=$(control-agent-server api GET /api/agent-profiles/qa-f21-routes --check profile.available_llm_profile_refs len-eq 3 \
    --check profile.available_llm_profile_refs.0 eq deepseek-pro --check profile.available_llm_profile_refs.1 eq deepseek-flash \
    --check profile.available_llm_profile_refs.2 eq qa-f21-route-extra --save F21.llm-routes/get --field profile.id)
  control-agent-server api GET /api/agent-profiles --field profiles \
    | jq -e 'map(select(.name == "qa-f21-routes"))[0].available_llm_profile_refs == ["deepseek-pro", "deepseek-flash", "qa-f21-route-extra"]'
  control-agent-server api POST /api/agent-profiles/qa-f21-routes/materialize --check valid eq true --check errors len-eq 0 \
    --check llm_profile_ref eq deepseek-pro --check resolved_settings.llm.model eq router --save F21.llm-routes/materialize
  RT_DEFAULT=$(control-agent-server conversation start --agent-profile qa-f21-routes --no-autotitle --no-run --print-id)
  control-agent-server api GET "/api/conversations/$RT_DEFAULT/model_router" --check enabled eq true --check selection.mode eq manual \
    --check selection.manual_route_name eq deepseek-pro --check routes len-eq 3 --check routes.0.name eq deepseek-pro \
    --check routes.1.model eq deepseek/deepseek-flash --check routes.2.name eq qa-f21-route-extra --save F21.llm-routes/default-route
  control-agent-server api GET "/api/conversations/$RT_DEFAULT" --quiet --check agent.llm.model eq router \
    --check launched_agent_profile.agent_profile_id eq "$RT_ID" --check launched_agent_profile.llm_profile_ref eq null
  RT_SELECTED=$(control-agent-server conversation start --agent-profile qa-f21-routes --no-autotitle --prompt 'Reply with exactly: ok' \
    --body-json '{"agent_launch_additions": {"selected_llm_profile_ref": "deepseek-flash"}}' \
    --wait --until finished,error,stuck --timeout 240 --print-id --save F21.llm-routes/selected-start)
  control-agent-server api GET "/api/conversations/$RT_SELECTED/model_router" --check selection.manual_route_name eq deepseek-flash \
    --check routes.0.name eq deepseek-flash --check last_route_name eq deepseek-flash --save F21.llm-routes/selected-route
  control-agent-server api GET "/api/conversations/$RT_SELECTED" --quiet --check execution_status eq finished \
    --check launched_agent_profile.llm_profile_ref eq deepseek-flash --save F21.llm-routes/selected-get
  RT_W="$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f21-routes"
  mkdir -p "$RT_W"
  RT_N=$(control-agent-server api GET /api/conversations/count --field .)
  control-agent-server api POST /api/conversations --expect 422 --check detail.code eq invalid_agent_launch \
    --check detail.message eq "LLM profile 'deepseek-flash-x' is not available to agent profile 'qa-f21-routes'" --save F21.llm-routes/not-available \
    --json "{\"workspace\": {\"working_dir\": \"$RT_W\"}, \"agent_profile_id\": \"$RT_ID\", \"agent_launch_additions\": {\"selected_llm_profile_ref\": \"deepseek-flash-x\"}}"
  control-agent-server api POST /api/conversations --expect 422 --check detail.0.msg contains 'must match when both are set' \
    --json "{\"workspace\": {\"working_dir\": \"$RT_W\"}, \"agent_profile_id\": \"$RT_ID\", \"agent_launch_additions\": {\"selected_llm_profile_ref\": \"deepseek-flash\", \"llm_profile_ref\": \"deepseek-pro\"}}"
  control-agent-server api POST /api/conversations --expect 422 \
    --json "{\"workspace\": {\"working_dir\": \"$RT_W\"}, \"agent_settings\": {}, \"agent_launch_additions\": {\"selected_llm_profile_ref\": \"deepseek-flash\"}}" \
    --check detail.0.msg contains 'selected_llm_profile_ref` requires `agent_profile_id`'
  control-agent-server api GET /api/conversations/count --check . eq "$RT_N"
  control-agent-server api POST /api/agent-profiles/qa-f21-routes-dangling --expect 201 \
    --json '{"llm_profile_ref": "deepseek-flash", "available_llm_profile_refs": ["qa-f21-gone-a", "qa-f21-gone-b"], "tools": [], "mcp_server_refs": []}'
  control-agent-server api POST /api/agent-profiles/qa-f21-routes-dangling/materialize --check valid eq false \
    --check errors.0 eq 'LLM profile(s) not found: qa-f21-gone-a, qa-f21-gone-b' --check dangling_llm_profile_refs len-eq 2 \
    --check resolved_settings missing --save F21.llm-routes/dangling-materialize
  RT_DANGLING=$(control-agent-server api GET /api/agent-profiles/qa-f21-routes-dangling --field profile.id)
  control-agent-server api POST /api/conversations --expect 422 --check detail.code eq unresolved_profile_references \
    --check detail.dangling_llm_profile_refs.0 eq qa-f21-gone-a --check detail.dangling_llm_profile_refs.1 eq qa-f21-gone-b \
    --json "{\"workspace\": {\"working_dir\": \"$RT_W\"}, \"agent_profile_id\": \"$RT_DANGLING\"}" --save F21.llm-routes/dangling-start
  control-agent-server api GET /api/conversations/count --check . eq "$RT_N"
  control-agent-server api POST /api/agent-profiles/qa-f21-routes-bad --json '{"llm_profile_ref": "deepseek-flash", "available_llm_profile_refs": []}' \
    --expect 422 --check detail.0.type eq too_short
  control-agent-server api GET /api/agent-profiles/qa-f21-routes-bad --expect 404
  RT_NLLM=$(control-agent-server api GET /api/profiles --field profiles | jq length)
  control-agent-server api POST /api/agent-profiles/qa-f21-routes-all --expect 201 \
    --json '{"llm_profile_ref": "deepseek-flash", "available_llm_profile_refs": "all", "tools": [], "mcp_server_refs": []}'
  control-agent-server api GET /api/agent-profiles/qa-f21-routes-all --check profile.available_llm_profile_refs eq all
  RT_ALL=$(control-agent-server conversation start --agent-profile qa-f21-routes-all --no-autotitle --no-run --print-id)
  control-agent-server api GET "/api/conversations/$RT_ALL/model_router" --check enabled eq true --check selection.manual_route_name eq deepseek-flash \
    --check routes len-eq "$RT_NLLM" --check routes.0.name eq deepseek-flash --save F21.llm-routes/all \
    | jq -e '[.response.body.routes[].name] | contains(["deepseek-pro", "qa-f21-route-extra"])'
  control-agent-server api POST /api/agent-profiles/qa-f21-routes-one --expect 201 \
    --json '{"llm_profile_ref": "deepseek-flash", "available_llm_profile_refs": ["deepseek-flash"], "tools": [], "mcp_server_refs": []}'
  RT_ONE=$(control-agent-server conversation start --agent-profile qa-f21-routes-one --no-autotitle --no-run --print-id)
  control-agent-server api GET "/api/conversations/$RT_ONE/model_router" --check enabled eq false --check routes len-eq 0
  control-agent-server api GET "/api/conversations/$RT_ONE" --quiet --check agent.llm.model eq deepseek/deepseek-flash
  control-agent-server api DELETE /api/agent-profiles/qa-f21-routes-all --expect 200
  control-agent-server api DELETE /api/profiles/qa-f21-route-extra --expect 409 \
    --check detail eq 'LLM profile is referenced by 1 agent profile(s): qa-f21-routes' --save F21.llm-routes/delete-guarded
  control-agent-server api POST /api/profiles/qa-f21-route-extra/rename --json '{"new_name": "qa-f21-route-renamed"}' --expect 200
  control-agent-server api GET /api/agent-profiles/qa-f21-routes --check profile.available_llm_profile_refs.2 eq qa-f21-route-renamed \
    --check profile.llm_profile_ref eq deepseek-pro --save F21.llm-routes/after-rename
  for p in qa-f21-routes qa-f21-routes-dangling qa-f21-routes-one; do control-agent-server api DELETE "/api/agent-profiles/$p" --expect 200 --quiet >/dev/null; done
  control-agent-server api DELETE /api/profiles/qa-f21-route-renamed --expect 200
  for c in "$RT_DEFAULT" "$RT_SELECTED" "$RT_ALL" "$RT_ONE"; do control-agent-server api DELETE "/api/conversations/$c" --expect 200 --quiet >/dev/null; done
  ```
  The stored list is normalized with `llm_profile_ref` first and no
  duplicates, in GET and in the list summary (`available_llm_profile_refs`;
  `null` on a profile without routes), and an empty list is 422. A profile
  with more than one route launches a `RouterLLM` (`agent.llm.model`
  `router`, also in materialize's `resolved_settings`) whose routes are named
  after the LLM profiles, selected route first, pinned in `manual` mode to
  `llm_profile_ref`, or to `agent_launch_additions.selected_llm_profile_ref`,
  which `launched_agent_profile.llm_profile_ref` then records (null on the
  default route). The selected run finishes on that route
  (`last_route_name` `deepseek-flash`). A selected ref outside the list is
  422 `invalid_agent_launch`; disagreeing `selected_llm_profile_ref` and its
  deprecated alias `llm_profile_ref`, or a selection without
  `agent_profile_id`, are 422 validation errors; none creates a
  conversation. Missing routes make materialize `valid` false with
  `dangling_llm_profile_refs` and the start 422
  `unresolved_profile_references` naming them all. `"all"` is stored as the
  string and launches every saved LLM profile as a route; a one-route list
  launches the plain LLM (`model_router` `enabled` false). An LLM profile
  that is only a route cannot be deleted (409 naming the agent profile), and
  renaming it rewrites the route in place. The SDK twin is
  `S19.profile-llm-routes`.
- **Sandbox metadata (`F21.sandbox-metadata`).** Self-contained: an LLM
  profile of its own (no key, never called), an OpenHands and an ACP
  profile with a sandbox spec, a twin without one, the refused shapes, two
  previews and a conversation start; everything it creates is deleted at
  the end.
  ```sh
  SBX_SPEC=registry.example/agent-server:qa-f21
  control-agent-server llm set --profile qa-f21-sbx-llm --model openai/qa-f21-sbx --base-url http://127.0.0.1:9/v1 \
    --no-api-key --no-validate --no-activate --num-retries 0
  control-agent-server api POST /api/agent-profiles/qa-f21-sbx --expect 201 \
    --json "{\"llm_profile_ref\": \"qa-f21-sbx-llm\", \"tools\": [], \"sandbox\": {\"spec_id\": \"$SBX_SPEC\"}}"
  SBX=$(control-agent-server api GET /api/agent-profiles/qa-f21-sbx --check profile.sandbox.spec_id eq "$SBX_SPEC" \
    --save F21.sandbox-metadata/get --field profile.id)
  control-agent-server state cat home/.openhands/agent-profiles/qa-f21-sbx.json --check sandbox.spec_id eq "$SBX_SPEC"
  control-agent-server api POST /api/agent-profiles/qa-f21-sbx-acp --expect 201 \
    --json "{\"agent_kind\": \"acp\", \"acp_server\": \"codex\", \"sandbox\": {\"spec_id\": \"$SBX_SPEC\"}}"
  control-agent-server api GET /api/agent-profiles/qa-f21-sbx-acp --check profile.agent_kind eq acp \
    --check profile.sandbox.spec_id eq "$SBX_SPEC" --save F21.sandbox-metadata/acp
  control-agent-server api POST /api/agent-profiles/qa-f21-nosbx --expect 201 --json '{"llm_profile_ref": "qa-f21-sbx-llm", "tools": []}'
  control-agent-server api GET /api/agent-profiles/qa-f21-nosbx --check profile.sandbox eq null
  control-agent-server api POST /api/agent-profiles/qa-f21-sbx-bad --json '{"llm_profile_ref": "qa-f21-sbx-llm", "sandbox": {"spec_id": ""}}' \
    --expect 422 --check detail.0.type eq string_too_short --check detail.0.loc contains spec_id --save F21.sandbox-metadata/empty-spec
  control-agent-server api POST /api/agent-profiles/qa-f21-sbx-bad --json '{"llm_profile_ref": "qa-f21-sbx-llm", "sandbox": {}}' \
    --expect 422 --check detail.0.type eq missing --check detail.0.loc contains spec_id
  control-agent-server api POST /api/agent-profiles/qa-f21-sbx-bad --json '{"llm_profile_ref": "qa-f21-sbx-llm", "sandbox": {"spec_id": "img", "size": "large"}}' \
    --expect 422 --check detail.0.type eq extra_forbidden --check detail.0.loc contains size
  control-agent-server api POST /api/agent-profiles/qa-f21-sbx-bad --json '{"llm_profile_ref": "qa-f21-sbx-llm", "sandbox": "img"}' \
    --expect 422 --check detail.0.type eq model_type --check detail.0.loc contains sandbox
  control-agent-server api GET /api/agent-profiles/qa-f21-sbx-bad --expect 404
  control-agent-server state ls 'home/.openhands/agent-profiles/qa-f21-sbx-bad*' --expect-count 0
  SBX_DIR="$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f21-sbx"
  mkdir -p "$SBX_DIR"
  control-agent-server api POST /api/agent-profiles/qa-f21-sbx/materialize --expect 200 --quiet --check valid eq true \
    --check resolved_settings.llm.model eq openai/qa-f21-sbx --raw-out "$SBX_DIR/with.json" --save F21.sandbox-metadata/materialize
  control-agent-server api POST /api/agent-profiles/qa-f21-nosbx/materialize --expect 200 --quiet --check valid eq true \
    --raw-out "$SBX_DIR/without.json"
  jq -e -s --arg spec "$SBX_SPEC" '[.[] | .resolved_settings | del(.agent_context.current_datetime)] | (.[0] == .[1]) and ((.[0] | tostring | contains($spec)) | not)' \
    "$SBX_DIR/with.json" "$SBX_DIR/without.json"
  SBX_CONV=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$SBX_DIR\"}, \"agent_profile_id\": \"$SBX\", \"autotitle\": false}" \
    --expect 201 --check launched_agent_profile.agent_profile_id eq "$SBX" --check agent.llm.model eq openai/qa-f21-sbx \
    --check execution_status eq idle --save F21.sandbox-metadata/conversation --field id)
  control-agent-server api DELETE "/api/conversations/$SBX_CONV" --expect 200
  control-agent-server api DELETE /api/agent-profiles/qa-f21-sbx --expect 200
  control-agent-server api DELETE /api/agent-profiles/qa-f21-sbx-acp --expect 200
  control-agent-server api DELETE /api/agent-profiles/qa-f21-nosbx --expect 200
  control-agent-server api DELETE /api/profiles/qa-f21-sbx-llm --expect 200
  ```
  GET and the stored file carry the spec id on both kinds and `null` on
  the twin; the four bad shapes are 422 at `sandbox` or `spec_id` and leave
  no file. The two previews are valid and their `resolved_settings` are
  identical (the preview's clock aside) and never mention the spec; the
  conversation starts `idle` from the profile on this local server, which
  provisions no sandbox.
- **Sandbox grouping strategy (`F21.sandbox-grouping-strategy`).**
  Self-contained like the sandbox bullet: an LLM profile of its own (no
  key, never called), an OpenHands and an ACP profile with a strategy, a
  twin without one, the refused values, an overwrite, the same field
  through the TypeScript client, two previews and two conversation starts;
  everything it creates is deleted at the end.
  ```sh
  control-agent-server llm set --profile qa-f21-grp-llm --model openai/qa-f21-grp --base-url http://127.0.0.1:9/v1 \
    --no-api-key --no-validate --no-activate --num-retries 0
  control-agent-server api POST /api/agent-profiles/qa-f21-grp --expect 201 \
    --json '{"llm_profile_ref": "qa-f21-grp-llm", "tools": [], "mcp_server_refs": [], "sandbox_grouping_strategy": "qa-f21-group-by-repo"}'
  GRP=$(control-agent-server api GET /api/agent-profiles/qa-f21-grp --check profile.sandbox_grouping_strategy eq qa-f21-group-by-repo \
    --check profile.sandbox eq null --check profile.revision eq 0 --save F21.sandbox-grouping-strategy/get --field profile.id)
  control-agent-server state cat home/.openhands/agent-profiles/qa-f21-grp.json --check sandbox_grouping_strategy eq qa-f21-group-by-repo
  control-agent-server api POST /api/agent-profiles/qa-f21-grp-acp --expect 201 \
    --json '{"agent_kind": "acp", "acp_server": "codex", "sandbox_grouping_strategy": "qa-f21-group-by-repo", "sandbox": {"spec_id": "qa-f21-img"}}'
  control-agent-server api GET /api/agent-profiles/qa-f21-grp-acp --check profile.agent_kind eq acp \
    --check profile.sandbox_grouping_strategy eq qa-f21-group-by-repo --check profile.sandbox.spec_id eq qa-f21-img \
    --save F21.sandbox-grouping-strategy/acp
  control-agent-server api POST /api/agent-profiles/qa-f21-nogrp --expect 201 --json '{"llm_profile_ref": "qa-f21-grp-llm", "tools": [], "mcp_server_refs": []}'
  control-agent-server api GET /api/agent-profiles/qa-f21-nogrp --check profile.sandbox_grouping_strategy eq null \
    --save F21.sandbox-grouping-strategy/default-null
  control-agent-server api POST /api/agent-profiles/qa-f21-grp-bad --json '{"llm_profile_ref": "qa-f21-grp-llm", "sandbox_grouping_strategy": ""}' \
    --expect 422 --check detail.0.type eq string_too_short --check detail.0.loc contains sandbox_grouping_strategy \
    --save F21.sandbox-grouping-strategy/empty
  control-agent-server api POST /api/agent-profiles/qa-f21-grp-bad --json '{"agent_kind": "acp", "acp_server": "codex", "sandbox_grouping_strategy": ""}' \
    --expect 422 --check detail.0.type eq string_too_short --check detail.0.loc contains sandbox_grouping_strategy
  control-agent-server api POST /api/agent-profiles/qa-f21-grp-bad --json '{"llm_profile_ref": "qa-f21-grp-llm", "sandbox_grouping_strategy": 7}' \
    --expect 422 --check detail.0.type eq string_type --check detail.0.loc contains sandbox_grouping_strategy
  control-agent-server api GET /api/agent-profiles/qa-f21-grp-bad --expect 404
  control-agent-server state ls 'home/.openhands/agent-profiles/qa-f21-grp-bad*' --expect-count 0
  GRP_DIR="$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f21-grp"
  mkdir -p "$GRP_DIR"
  cat > "$GRP_DIR/ts_strategy.mjs" <<'JS'
  import assert from 'node:assert/strict';
  import { resolve } from 'node:path';
  import { pathToFileURL } from 'node:url';

  const { AgentProfilesClient } = await import(pathToFileURL(resolve('clients/typescript/dist/clients.js')).href);
  const client = new AgentProfilesClient({ host: process.env.AGENT_SERVER_URL, apiKey: process.env.SESSION_API_KEY });
  const body = { agent_kind: 'openhands', llm_profile_ref: 'qa-f21-grp-llm', tools: [], mcp_server_refs: [],
    sandbox_grouping_strategy: 'qa-f21-group-by-user' };
  await client.saveAgentProfile('qa-f21-grp', body);
  const saved = (await client.getAgentProfile('qa-f21-grp')).profile;
  assert.equal(saved.sandbox_grouping_strategy, 'qa-f21-group-by-user');
  assert.equal(saved.revision, 1);
  await assert.rejects(client.saveAgentProfile('qa-f21-grp-bad', { ...body, sandbox_grouping_strategy: '' }),
    (err) => err.name === 'HttpError' && err.status === 422);
  client.close();
  console.log('QA_F21_GRP_TS_OK');
  JS
  test -f clients/typescript/dist/clients.js || (cd clients/typescript && npm ci && npm run build)
  control-agent-server exec --timeout 120 --expect-output QA_F21_GRP_TS_OK --save F21.sandbox-grouping-strategy/ts-client \
    -- node "$GRP_DIR/ts_strategy.mjs"
  control-agent-server api GET /api/agent-profiles/qa-f21-grp --check profile.id eq "$GRP" --check profile.revision eq 1 \
    --check profile.sandbox_grouping_strategy eq qa-f21-group-by-user --save F21.sandbox-grouping-strategy/overwritten
  control-agent-server api GET /api/agent-profiles/qa-f21-grp-bad --expect 404
  NOGRP=$(control-agent-server api GET /api/agent-profiles/qa-f21-nogrp --field profile.id)
  control-agent-server api POST /api/agent-profiles/qa-f21-grp/materialize --expect 200 --quiet --check valid eq true \
    --check resolved_settings.llm.model eq openai/qa-f21-grp --raw-out "$GRP_DIR/with.json" --save F21.sandbox-grouping-strategy/materialize
  control-agent-server api POST /api/agent-profiles/qa-f21-nogrp/materialize --expect 200 --quiet --check valid eq true \
    --raw-out "$GRP_DIR/without.json"
  jq -e -s '[.[] | .resolved_settings | del(.agent_context.current_datetime)] | (.[0] == .[1]) and ((.[0] | tostring | contains("qa-f21-group")) | not)' \
    "$GRP_DIR/with.json" "$GRP_DIR/without.json"
  GRP_CONV=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$GRP_DIR\"}, \"agent_profile_id\": \"$GRP\", \"autotitle\": false}" \
    --expect 201 --check launched_agent_profile.agent_profile_id eq "$GRP" --check agent.llm.model eq openai/qa-f21-grp \
    --check execution_status eq idle --raw-out "$GRP_DIR/conv-with.json" --save F21.sandbox-grouping-strategy/conversation --field id)
  NOGRP_CONV=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$GRP_DIR\"}, \"agent_profile_id\": \"$NOGRP\", \"autotitle\": false}" \
    --expect 201 --raw-out "$GRP_DIR/conv-without.json" --field id)
  jq -e -s '[.[] | .agent | del(.agent_context.current_datetime)] | (.[0] == .[1]) and ((.[0] | tostring | contains("qa-f21-group")) | not)' \
    "$GRP_DIR/conv-with.json" "$GRP_DIR/conv-without.json"
  test "$(grep -c qa-f21-group "$GRP_DIR/conv-with.json")" = 0
  control-agent-server api DELETE "/api/conversations/$GRP_CONV" --expect 200
  control-agent-server api DELETE "/api/conversations/$NOGRP_CONV" --expect 200
  control-agent-server api DELETE /api/agent-profiles/qa-f21-grp --expect 200
  control-agent-server api DELETE /api/agent-profiles/qa-f21-grp-acp --expect 200
  control-agent-server api DELETE /api/agent-profiles/qa-f21-nogrp --expect 200
  control-agent-server api DELETE /api/profiles/qa-f21-grp-llm --expect 200
  ```
  GET and the stored file carry the strategy on both kinds (beside
  `sandbox` on the ACP one) and `null` on the twin; an empty string on
  either kind and a number are 422 at `sandbox_grouping_strategy` and leave
  no file. The TypeScript client's save replaces it (revision 1, same id)
  and its empty value rejects with a 422 `HttpError`. The two previews and
  the two started conversations' agents are identical apart from the clock
  and never mention the strategy: it is host metadata that the server
  stores and serves but does not act on.
- **Sandbox permission level (`F21.sandbox-permission-level`).**
  Self-contained like the grouping bullet: an LLM profile of its own (no
  key, never called), an OpenHands and an ACP profile with a level, a
  twin without one, the refused values, an overwrite, the same field
  through the TypeScript client, two previews and two conversation starts;
  everything it creates is deleted at the end.
  ```sh
  control-agent-server llm set --profile qa-f21-perm-llm --model openai/qa-f21-perm --base-url http://127.0.0.1:9/v1 \
    --no-api-key --no-validate --no-activate --num-retries 0
  control-agent-server api POST /api/agent-profiles/qa-f21-perm --expect 201 \
    --json '{"llm_profile_ref": "qa-f21-perm-llm", "tools": [], "mcp_server_refs": [], "sandbox_permission_level": "qa-f21-level-read"}'
  PERM=$(control-agent-server api GET /api/agent-profiles/qa-f21-perm --check profile.sandbox_permission_level eq qa-f21-level-read \
    --check profile.sandbox eq null --check profile.sandbox_grouping_strategy eq null --check profile.revision eq 0 \
    --save F21.sandbox-permission-level/get --field profile.id)
  control-agent-server state cat home/.openhands/agent-profiles/qa-f21-perm.json --check sandbox_permission_level eq qa-f21-level-read
  control-agent-server api POST /api/agent-profiles/qa-f21-perm-acp --expect 201 \
    --json '{"agent_kind": "acp", "acp_server": "codex", "sandbox_permission_level": "qa-f21-level-read", "sandbox_grouping_strategy": "qa-f21-group-by-repo", "sandbox": {"spec_id": "qa-f21-img"}}'
  control-agent-server api GET /api/agent-profiles/qa-f21-perm-acp --check profile.agent_kind eq acp \
    --check profile.sandbox_permission_level eq qa-f21-level-read --check profile.sandbox_grouping_strategy eq qa-f21-group-by-repo \
    --check profile.sandbox.spec_id eq qa-f21-img --save F21.sandbox-permission-level/acp
  control-agent-server state cat home/.openhands/agent-profiles/qa-f21-perm-acp.json --check sandbox_permission_level eq qa-f21-level-read
  control-agent-server api POST /api/agent-profiles/qa-f21-noperm --expect 201 --json '{"llm_profile_ref": "qa-f21-perm-llm", "tools": [], "mcp_server_refs": []}'
  control-agent-server api GET /api/agent-profiles/qa-f21-noperm --check profile.sandbox_permission_level eq null \
    --save F21.sandbox-permission-level/default-null
  control-agent-server api POST /api/agent-profiles/qa-f21-perm-bad --json '{"llm_profile_ref": "qa-f21-perm-llm", "sandbox_permission_level": ""}' \
    --expect 422 --check detail.0.type eq string_too_short --check detail.0.loc contains sandbox_permission_level \
    --save F21.sandbox-permission-level/empty
  control-agent-server api POST /api/agent-profiles/qa-f21-perm-bad --json '{"agent_kind": "acp", "acp_server": "codex", "sandbox_permission_level": ""}' \
    --expect 422 --check detail.0.type eq string_too_short --check detail.0.loc contains sandbox_permission_level
  control-agent-server api POST /api/agent-profiles/qa-f21-perm-bad --json '{"llm_profile_ref": "qa-f21-perm-llm", "sandbox_permission_level": 7}' \
    --expect 422 --check detail.0.type eq string_type --check detail.0.loc contains sandbox_permission_level
  control-agent-server api GET /api/agent-profiles/qa-f21-perm-bad --expect 404
  control-agent-server state ls 'home/.openhands/agent-profiles/qa-f21-perm-bad*' --expect-count 0
  PERM_DIR="$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f21-perm"
  mkdir -p "$PERM_DIR"
  cat > "$PERM_DIR/ts_level.mjs" <<'JS'
  import assert from 'node:assert/strict';
  import { resolve } from 'node:path';
  import { pathToFileURL } from 'node:url';

  const { AgentProfilesClient } = await import(pathToFileURL(resolve('clients/typescript/dist/clients.js')).href);
  const client = new AgentProfilesClient({ host: process.env.AGENT_SERVER_URL, apiKey: process.env.SESSION_API_KEY });
  const body = { agent_kind: 'openhands', llm_profile_ref: 'qa-f21-perm-llm', tools: [], mcp_server_refs: [],
    sandbox_permission_level: 'qa-f21-level-write' };
  await client.saveAgentProfile('qa-f21-perm', body);
  const saved = (await client.getAgentProfile('qa-f21-perm')).profile;
  assert.equal(saved.sandbox_permission_level, 'qa-f21-level-write');
  assert.equal(saved.revision, 1);
  await assert.rejects(client.saveAgentProfile('qa-f21-perm-bad', { ...body, sandbox_permission_level: '' }),
    (err) => err.name === 'HttpError' && err.status === 422);
  client.close();
  console.log('QA_F21_PERM_TS_OK');
  JS
  test -f clients/typescript/dist/clients.js || (cd clients/typescript && npm ci && npm run build)
  control-agent-server exec --timeout 120 --expect-output QA_F21_PERM_TS_OK --save F21.sandbox-permission-level/ts-client \
    -- node "$PERM_DIR/ts_level.mjs"
  control-agent-server api GET /api/agent-profiles/qa-f21-perm --check profile.id eq "$PERM" --check profile.revision eq 1 \
    --check profile.sandbox_permission_level eq qa-f21-level-write --save F21.sandbox-permission-level/overwritten
  control-agent-server api GET /api/agent-profiles/qa-f21-perm-bad --expect 404
  NOPERM=$(control-agent-server api GET /api/agent-profiles/qa-f21-noperm --field profile.id)
  control-agent-server api POST /api/agent-profiles/qa-f21-perm/materialize --expect 200 --quiet --check valid eq true \
    --check resolved_settings.llm.model eq openai/qa-f21-perm --raw-out "$PERM_DIR/with.json" --save F21.sandbox-permission-level/materialize
  control-agent-server api POST /api/agent-profiles/qa-f21-noperm/materialize --expect 200 --quiet --check valid eq true \
    --raw-out "$PERM_DIR/without.json"
  jq -e -s '[.[] | .resolved_settings | del(.agent_context.current_datetime)] | (.[0] == .[1]) and ((.[0] | tostring | contains("qa-f21-level")) | not)' \
    "$PERM_DIR/with.json" "$PERM_DIR/without.json"
  PERM_CONV=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$PERM_DIR\"}, \"agent_profile_id\": \"$PERM\", \"autotitle\": false}" \
    --expect 201 --check launched_agent_profile.agent_profile_id eq "$PERM" --check agent.llm.model eq openai/qa-f21-perm \
    --check execution_status eq idle --raw-out "$PERM_DIR/conv-with.json" --save F21.sandbox-permission-level/conversation --field id)
  NOPERM_CONV=$(control-agent-server api POST /api/conversations \
    --json "{\"workspace\": {\"working_dir\": \"$PERM_DIR\"}, \"agent_profile_id\": \"$NOPERM\", \"autotitle\": false}" \
    --expect 201 --raw-out "$PERM_DIR/conv-without.json" --field id)
  jq -e -s '[.[] | .agent | del(.agent_context.current_datetime)] | (.[0] == .[1]) and ((.[0] | tostring | contains("qa-f21-level")) | not)' \
    "$PERM_DIR/conv-with.json" "$PERM_DIR/conv-without.json"
  test "$(grep -c qa-f21-level "$PERM_DIR/conv-with.json")" = 0
  control-agent-server api DELETE "/api/conversations/$PERM_CONV" --expect 200
  control-agent-server api DELETE "/api/conversations/$NOPERM_CONV" --expect 200
  control-agent-server api DELETE /api/agent-profiles/qa-f21-perm --expect 200
  control-agent-server api DELETE /api/agent-profiles/qa-f21-perm-acp --expect 200
  control-agent-server api DELETE /api/agent-profiles/qa-f21-noperm --expect 200
  control-agent-server api DELETE /api/profiles/qa-f21-perm-llm --expect 200
  ```
  GET and the stored file carry the level on both kinds (beside
  `sandbox` and `sandbox_grouping_strategy` on the ACP one) and `null` on
  the twin; an empty string on either kind and a number are 422 at
  `sandbox_permission_level` and leave no file. The TypeScript client's
  save replaces it (revision 1, same id) and its empty value rejects with
  a 422 `HttpError`. The two previews and the two started conversations'
  agents are identical apart from the clock and never mention the level:
  like the strategy, it is host metadata that the server stores and serves
  but does not act on.
- **TypeScript client (`F21.ts-client`).** Every `AgentProfilesClient`
  method from the built client (built here when missing), plus the same
  client reached through `AgentServerClient.agentProfiles`.

  Requires: `F21.lazy-seed`, `F21.save-create`
  ```sh
  test -f clients/typescript/dist/clients.js || (cd clients/typescript && npm ci && npm run build)
  control-agent-server api POST "/api/agent-profiles/$CODER/activate" --expect 200
  F21TS="$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f21-ts"
  mkdir -p "$F21TS"
  cat > "$F21TS/ts_agent_profiles.mjs" <<'JS'
  import assert from 'node:assert/strict';
  import { resolve } from 'node:path';
  import { pathToFileURL } from 'node:url';

  const { AgentProfilesClient, AgentServerClient } = await import(pathToFileURL(resolve('clients/typescript/dist/clients.js')).href);
  const options = { host: process.env.AGENT_SERVER_URL, apiKey: process.env.SESSION_API_KEY };
  const client = new AgentProfilesClient(options);
  const coder = process.env.QA_F21_CODER;
  const before = await client.listAgentProfiles();
  assert.equal(before.active_agent_profile_id, coder);
  assert.equal(before.profiles.filter((p) => p.name === 'default' && p.agent_kind === 'openhands').length, 1);
  const body = { agent_kind: 'openhands', llm_profile_ref: 'deepseek-flash', tools: [], mcp_server_refs: [] };
  assert.deepEqual(await client.saveAgentProfile('qa-f21-ts', body), { name: 'qa-f21-ts', message: "Agent profile 'qa-f21-ts' saved" });
  const saved = (await client.getAgentProfile('qa-f21-ts')).profile;
  assert.equal(saved.revision, 0);
  assert.equal(saved.llm_profile_ref, 'deepseek-flash');
  assert.equal((await client.renameAgentProfile('qa-f21-ts', 'qa-f21-ts2')).name, 'qa-f21-ts2');
  assert.equal((await client.getAgentProfile('qa-f21-ts2')).profile.id, saved.id);
  const activated = await client.activateAgentProfile(saved.id);
  assert.equal(activated.id, saved.id);
  assert.equal(activated.agent_settings_applied, false);
  const server = new AgentServerClient(options);
  assert.equal((await server.agentProfiles.listAgentProfiles()).active_agent_profile_id, saved.id);
  const draft = await client.materializeAgentProfile('qa-f21-ts2', { ...body, llm_profile_ref: 'deepseek-pro' });
  assert.equal(draft.valid, true);
  assert.equal(draft.llm_profile_ref, 'deepseek-pro');
  assert.equal(draft.resolved_settings.llm.model, 'deepseek/deepseek-v4-pro');
  const stored = await client.materializeAgentProfile('qa-f21-ts2');
  assert.equal(stored.valid, true);
  assert.equal(stored.resolved_settings.llm.model, 'deepseek/deepseek-flash');
  assert.equal((await client.getAgentProfile('qa-f21-ts2')).profile.revision, 0);
  assert.equal((await client.deleteAgentProfile('qa-f21-ts2')).message, "Agent profile 'qa-f21-ts2' deleted");
  assert.equal((await client.listAgentProfiles()).active_agent_profile_id, before.profiles.find((p) => p.name === 'default').id);
  assert.equal((await client.activateAgentProfile(coder)).id, coder);
  await assert.rejects(client.getAgentProfile('qa-f21-ts2'), (err) => err.name === 'HttpError' && err.status === 404);
  await assert.rejects(client.materializeAgentProfile('qa-f21-ts2'), (err) => err.name === 'HttpError' && err.status === 404);
  await assert.rejects(client.saveAgentProfile('-qa-f21-bad', body), (err) => err.name === 'HttpError' && err.status === 422);
  const after = await client.listAgentProfiles();
  assert.equal(after.active_agent_profile_id, coder);
  assert.equal(after.profiles.length, before.profiles.length);
  client.close();
  server.close();
  console.log('QA_F21_TS_OK');
  JS
  control-agent-server exec --env QA_F21_CODER="$CODER" --timeout 120 --expect-output QA_F21_TS_OK --save F21.ts-client/program \
    -- node "$F21TS/ts_agent_profiles.mjs"
  control-agent-server api GET /api/agent-profiles --check active_agent_profile_id eq "$CODER" --save F21.ts-client/list-after
  control-agent-server api GET /api/agent-profiles/qa-f21-ts --expect 404
  control-agent-server api GET /api/agent-profiles/qa-f21-ts2 --expect 404
  ```
  The program prints `QA_F21_TS_OK`: the list has the seeded `default`
  and `qa-f21-coder` active; the saved profile reads back at revision 0,
  keeps its id through the rename and is activated by that id
  (`agent_settings_applied` false), which `AgentServerClient.agentProfiles`
  sees too. A draft previews `deepseek-pro` while the stored profile still
  previews `deepseek-flash` at revision 0 (the draft saved nothing). Deleting the active profile selects the original default; after
  re-activating `qa-f21-coder`, reading or
  previewing it rejects with an `HttpError` 404 and an invalid name with
  422. The REST list afterwards agrees.
- **Restart (`F21.restart`).**

  Requires: `F21.lazy-seed`, `F21.save-create`, `F21.acp-kind`
  ```sh
  control-agent-server restart
  control-agent-server api GET /api/agent-profiles --check active_agent_profile_id eq "$CODER" --save F21.restart/list
  control-agent-server api GET /api/agent-profiles/qa-f21-coder --check profile.id eq "$CODER" --check profile.revision eq 1 \
    --check profile.persona eq 'QA F21 persona'
  control-agent-server api GET /api/agent-profiles/qa-f21-acp --check profile.id eq "$ACP" --check profile.agent_kind eq acp
  control-agent-server api GET /api/agent-profiles/default --check profile.id eq "$SEED"
  control-agent-server api GET /api/settings --check active_agent_profile_id eq "$CODER"
  control-agent-server doctor
  ```
  Every profile keeps its id and revision and the pointer still names
  `qa-f21-coder`; `doctor` is ok after the restart.
- **ACP skill sourcing (`F21.acp-skill-sourcing`).** The stored Codex
  profile `qa-f21-acp` and an OpenHands draft, previewed under the default
  `native` sourcing, under `openhands_managed`, and under the default again.
  No ACP binary is needed: materialize builds the agent without starting it.

  Requires: `F21.acp-kind`
  ```sh
  OH_DRAFT='{"profile": {"llm_profile_ref": "deepseek-flash", "tools": [], "mcp_server_refs": []}}'
  control-agent-server api POST /api/agent-profiles/qa-f21-skills/materialize --expect 200 --quiet --json "$OH_DRAFT" \
    --check valid eq true --check resolved_skills contains qa-f21-skill --save F21.acp-skill-sourcing/openhands-native
  control-agent-server api POST /api/agent-profiles/qa-f21-acp/materialize --expect 200 --quiet --check agent_kind eq acp \
    --check valid eq true --check resolved_skills len-eq 0 --check resolved_settings.agent_context.skills len-eq 0 \
    --check resolved_settings.agent_context.load_user_skills eq false --check resolved_settings.agent_context.load_public_skills eq false \
    --save F21.acp-skill-sourcing/acp-native
  control-agent-server restart --env OH_ACP_SKILL_SOURCING=openhands_managed
  control-agent-server api POST /api/agent-profiles/qa-f21-acp/materialize --expect 200 --quiet --check agent_kind eq acp \
    --check valid eq true --check resolved_skills contains qa-f21-skill \
    --check resolved_settings.agent_context.skills contains '"name": "qa-f21-skill"' \
    --check resolved_settings.agent_context.load_project_skills eq false --save F21.acp-skill-sourcing/acp-managed
  control-agent-server api POST /api/agent-profiles/qa-f21-skills/materialize --expect 200 --quiet --json "$OH_DRAFT" \
    --check valid eq true --check resolved_skills contains qa-f21-skill
  control-agent-server restart --reset-config
  control-agent-server api POST /api/agent-profiles/qa-f21-acp/materialize --expect 200 --quiet --check valid eq true \
    --check resolved_skills len-eq 0 --save F21.acp-skill-sourcing/acp-native-again
  control-agent-server api GET /api/agent-profiles/qa-f21-acp --check profile.id eq "$ACP" --check profile.revision eq 0
  control-agent-server api GET /api/agent-profiles/qa-f21-skills --expect 404
  ```
  Under `native` (a host-local server: the ACP CLI reads its own home
  configuration) the ACP preview carries no skills and no skill-loading
  flags, while the OpenHands draft on the same server lists
  `qa-f21-skill`, so the catalog is there. With
  `OH_ACP_SKILL_SOURCING=openhands_managed` the ACP preview injects the
  catalog, `qa-f21-skill` included (project skills stay off: the CLI reads
  `AGENTS.md` itself), and the OpenHands draft is unchanged. Back on the
  default the ACP preview is empty again; the stored profile never changed
  and the drafts saved nothing.
- **Store busy (`F21.store-busy`).** The bullet's own shell takes the
  store's file lock (`flock` on file descriptor 9, opened on the lock file
  the server uses), as another process sharing the persistence directory
  would.

  Requires: `F21.save-create`
  ```sh
  LOCK="$AGENT_SERVER_VERIFY_RUN/home/.openhands/agent-profiles/.agent-profiles.lock"
  exec 9>>"$LOCK"
  flock -w 5 9
  T0=$SECONDS
  control-agent-server api GET /api/agent-profiles/qa-f21-coder --timeout 90 --expect 503 \
    --check exception contains 'Profile store is busy' --save F21.store-busy/busy
  test $((SECONDS - T0)) -ge 25
  test $((SECONDS - T0)) -le 45
  flock -u 9
  control-agent-server api GET /api/agent-profiles/qa-f21-coder --expect 200 --check profile.id eq "$CODER"
  ```
  The request waits out the 30-second lock timeout and answers 503 (the
  5xx body is `{"detail": "Internal Server Error", "exception": "503:
  Profile store is busy. Please retry."}`); once the lock is released the
  same GET is 200. The lock also goes away when the bullet's shell exits.
- **Busy store at conversation start (`F21.launch-store-busy`).** The same
  held lock, this time against a profile-backed `POST /api/conversations`
  (sent with the id: `conversation start --agent-profile` would resolve the
  name through the list route, which waits on the same lock).

  Requires: `F21.save-create`
  ```sh
  W="$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f21-busy"
  mkdir -p "$W"
  N_CONV=$(control-agent-server api GET /api/conversations/count --field .)
  LOCK="$AGENT_SERVER_VERIFY_RUN/home/.openhands/agent-profiles/.agent-profiles.lock"
  exec 9>>"$LOCK"
  flock -w 5 9
  T0=$SECONDS
  (exec 9>&-; control-agent-server api POST /api/conversations --timeout 90 --expect 503 \
    --json "{\"workspace\": {\"working_dir\": \"$W\"}, \"agent_profile_id\": \"$CODER\", \"autotitle\": false}" \
    --check exception contains 'Agent profile store is busy' --save F21.launch-store-busy/busy) &
  BUSY=$!
  sleep 5
  control-agent-server api GET /alive --auth none --expect 200 --expect-max-ms 2000 --save F21.launch-store-busy/alive
  wait "$BUSY"
  test $((SECONDS - T0)) -ge 25
  test $((SECONDS - T0)) -le 45
  flock -u 9
  control-agent-server api GET /api/conversations/count --check . eq "$N_CONV"
  control-agent-server api GET /api/agent-profiles/qa-f21-coder --expect 200 --check profile.id eq "$CODER"
  ```
  The create waits out the 30-second lock timeout and answers 503
  (`exception` `503: Agent profile store is busy`, the retryable launch-store
  failure) and no conversation is created. Like the profile routes
  (`F21.busy-blocks-server`), the launch resolves the profile in a worker
  thread, so `/alive` answers within two seconds while the create waits
  (the bare `sleep 5` only lets the create reach the server).
- **Lock wait does not stall the server (`F21.busy-blocks-server`).**
  The handlers are plain `def` (and `materialize` loads the profile with
  `asyncio.to_thread`), so the store's synchronous file-lock wait runs in a
  worker thread, never on the event loop.
  ```sh
  control-agent-server api GET /alive --auth none --expect 200 --expect-max-ms 2000
  control-agent-server api GET /api/agent-profiles --expect 200 --quiet > /dev/null  # creates the store dir under --only
  LOCK="$AGENT_SERVER_VERIFY_RUN/home/.openhands/agent-profiles/.agent-profiles.lock"
  exec 9>>"$LOCK"
  flock -w 5 9
  (exec 9>&- >/dev/null 2>&1; control-agent-server api GET /api/agent-profiles/qa-f21-coder --timeout 90 --quiet) &
  sleep 5
  control-agent-server api GET /alive --auth none --expect 200 --timeout 60 --expect-max-ms 2000 --save F21.busy-blocks-server/alive
  flock -u 9
  wait
  ```
  `/alive` answers within two seconds while the profile request waits for
  the lock (the bare `sleep 5` only lets that request reach the server), so
  orchestrator probes keep passing while another process holds the lock.
  The background request does not inherit the lock, so it finishes as soon
  as the shell lets go.
- **How a dangling LLM reference is reported (`F21.dangling-llm-report`).**
  The server's seed code (`_seed_default_llm_profile` in the checkout that
  serves the run) documents how materialize reports a seeded `default`
  whose LLM profile does not exist. `dangling_llm_profile_ref` is the field
  the launch's 422 `unresolved_profile_references` detail carries (F04);
  the seed code must promise it from materialize only if materialize sends it.
  ```sh
  CHECKOUT=$(jq -r '.checkout // empty' "$AGENT_SERVER_VERIFY_RUN/run.json")
  SEEDSRC="${CHECKOUT:-$PWD}/openhands-agent-server/openhands/agent_server/agent_profiles_router.py"
  test -f "$SEEDSRC"
  RAW="$AGENT_SERVER_VERIFY_RUN/private/qa-f21-dangling-llm.json"
  trap 'rm -f "$RAW"' EXIT
  control-agent-server api POST /api/agent-profiles/qa-f21-draft/materialize --expect 200 --raw-out "$RAW" \
    --json '{"profile": {"llm_profile_ref": "qa-f21-missing", "tools": [], "mcp_server_refs": []}}' \
    --check valid eq false --check llm_profile_ref eq qa-f21-missing --check llm_profile_resolved eq false \
    --check errors contains "LLM profile 'qa-f21-missing' not found" --save F21.dangling-llm-report/materialize
  PROMISED=$(grep -c dangling_llm_profile_ref "$SEEDSRC" || true)
  jq -c --argjson promised "${PROMISED:-0}" '{promised: ($promised > 0), reported: .dangling_llm_profile_ref} | .agree = ((.promised | not) or .reported == "qa-f21-missing")' "$RAW" \
    | control-agent-server assert --check agree eq true
  ```
  Correct behavior: the two agree, either because materialize names the
  dangling reference in `dangling_llm_profile_ref` (as it names dangling
  MCP servers and meta-profiles in `dangling_mcp_server_refs` and
  `dangling_meta_profile_ref`) or because the seed code stops promising it.
  The draft is previewed without being saved and the arrange step proves
  the reference is reported (`valid` false, `llm_profile_resolved` false,
  the `errors` entry). The seed code describes exactly that report
  (`valid` false, `llm_profile_resolved` false, an `errors` entry) and does
  not name `dangling_llm_profile_ref`, which only the launch's 422 carries
  (#5871).
- **TypeScript payload types (`F21.ts-payload-types`).** The
  client's hand-written types in `clients/typescript/src/models/agent-profile.ts`
  against what the server sends: a list summary, an OpenHands and an ACP
  profile read back with GET, and a materialize report. Each payload's keys
  become an object literal that the client's own `tsc` type-checks, first
  against the generated contract (`dist/generated/agent-server-schema.js`,
  positive control), then against the exported types.

  Requires: `F21.save-create`, `F21.acp-kind`
  ```sh
  D="$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f21-types"
  mkdir -p "$D"
  test -x clients/typescript/node_modules/.bin/tsc || (cd clients/typescript && npm ci)
  control-agent-server api GET /api/agent-profiles --expect 200 --quiet --raw-out "$D/list.json"
  control-agent-server api GET /api/agent-profiles/qa-f21-coder --expect 200 --quiet --raw-out "$D/openhands.json"
  control-agent-server api GET /api/agent-profiles/qa-f21-acp --expect 200 --quiet --raw-out "$D/acp.json"
  control-agent-server api POST /api/agent-profiles/qa-f21-acp/materialize --expect 200 --quiet --raw-out "$D/diagnostics.json" \
    --check resolved_mcp_config_keys exists --check resolved_skills exists --check resolved_mcp_servers missing
  printf '%s\n' 'export type RequiredKeys<T> = { [K in keyof T]-?: {} extends Pick<T, K> ? never : K }[keyof T];' \
    'export type Shape<T> = Record<RequiredKeys<T>, true> & Partial<Record<keyof T, true>>;' > "$D/shape.ts"
  SUMMARY=$(jq -c '.profiles[0] | with_entries(.value = true)' "$D/list.json")
  OPENHANDS=$(jq -c '.profile | with_entries(.value = true)' "$D/openhands.json")
  ACPKEYS=$(jq -c '.profile | with_entries(.value = true)' "$D/acp.json")
  test "$(jq -c '[.profile | has("sandbox"), has("sandbox_grouping_strategy"), has("sandbox_permission_level")]' "$D/openhands.json" "$D/acp.json" | paste -sd,)" = '[true,true,true],[true,true,true]'
  DIAG=$(jq -c 'with_entries(.value = true)' "$D/diagnostics.json")
  DIST="$PWD/clients/typescript/dist"
  printf '%s\n' "import type { AgentProfileInfo, OpenHandsAgentProfile, AcpAgentProfile, AgentProfileDiagnostics } from '$DIST/generated/agent-server-schema.js';" \
    "import type { Shape } from './shape.js';" "export const summary: Shape<AgentProfileInfo> = $SUMMARY;" \
    "export const openhands: Shape<OpenHandsAgentProfile> = $OPENHANDS;" "export const acp: Shape<AcpAgentProfile> = $ACPKEYS;" \
    "export const diagnostics: Shape<AgentProfileDiagnostics> = $DIAG;" > "$D/contract.ts"
  printf '%s\n' "import type { AgentProfileSummary, OpenHandsAgentProfile, ACPAgentProfile, AgentProfileDiagnostics } from '$DIST/index.js';" \
    "import type { Shape } from './shape.js';" "export const summary: Shape<AgentProfileSummary> = $SUMMARY;" \
    "export const openhands: Shape<OpenHandsAgentProfile> = $OPENHANDS;" "export const acp: Shape<ACPAgentProfile> = $ACPKEYS;" \
    "export const diagnostics: Shape<AgentProfileDiagnostics> = $DIAG;" > "$D/exported.ts"
  TSC="clients/typescript/node_modules/.bin/tsc --noEmit --strict --skipLibCheck --target es2020 --module esnext --moduleResolution bundler"
  $TSC "$D/contract.ts"
  $TSC "$D/exported.ts" | control-agent-server assert --check . not-contains 'error TS'
  ```
  Expected: both files type-check, so a TypeScript consumer (Agent
  Canvas's profile editor) can read every field the server sends under its
  real name: `AgentProfileDiagnostics` declares `resolved_mcp_config_keys`,
  `resolved_skills`, `disabled_skills` and the meta-profile fields (and no
  `resolved_mcp_servers`), `OpenHandsAgentProfile` declares
  `disabled_skills`, `meta_profile_ref` and
  `enable_classify_and_switch_llm_tool` (and no `skills`, which a save
  refuses with 422 `extra_forbidden`), and `ACPAgentProfile` declares
  `acp_startup_timeout`. Both profile kinds also carry `sandbox`,
  `sandbox_grouping_strategy` and `sandbox_permission_level` (`null` when
  unset, `F21.sandbox-metadata`, `F21.sandbox-grouping-strategy`,
  `F21.sandbox-permission-level`), which both the exported types and the
  generated contract declare, so `contract.ts` checks every key the server
  sends. The client's unit test
  `agent-server-contract-types.test.ts` pins the same key sets against the
  generated contract. `public_skills` is declared on `OpenHandsAgentProfile` and `ACPAgentProfile`,
  and `acp_effort` (which the server's ACP profile carries) on both the
  generated `AcpAgentProfile` and the exported `ACPAgentProfile`. The
  generated contract is regenerated only from the pinned release image, so
  a field the server adds after the last release fails `contract.ts` with
  `TS2353 ... does not exist` until the next release regenerates it; the
  client's key-parity test requires the exported type to change with it.
- **`.json` names keep their identity (`F21.json-suffix-identity`).**
  The store strips a trailing `.json` from the file name and from the
  profile's `name`, so `x.json` and `x` are one profile.
  ```sh
  if control-agent-server api POST /api/agent-profiles/qa-f21-suffix.json --json '{"llm_profile_ref": "deepseek-flash"}' --expect 201 --quiet; then
    J1=$(control-agent-server api GET /api/agent-profiles/qa-f21-suffix.json --check profile.revision eq 0 \
      --check profile.llm_profile_ref eq deepseek-flash --field profile.id)
    control-agent-server api POST "/api/agent-profiles/$J1/activate" --expect 200
    control-agent-server api POST /api/agent-profiles/qa-f21-suffix.json --json '{"llm_profile_ref": "deepseek-pro"}' --expect 201
    control-agent-server api GET /api/agent-profiles/qa-f21-suffix.json --check profile.llm_profile_ref eq deepseek-pro \
      --save F21.json-suffix-identity/after-overwrite
    control-agent-server api GET /api/agent-profiles/qa-f21-suffix.json --check profile.id eq "$J1" --check profile.revision eq 1
    control-agent-server api DELETE /api/agent-profiles/qa-f21-suffix.json --expect 200
    DEF=$(control-agent-server api GET /api/agent-profiles/default --field profile.id)
    control-agent-server api GET /api/settings --check active_agent_profile_id ne "$J1" \
      --check active_agent_profile_id eq "$DEF"
  else
    control-agent-server api POST /api/agent-profiles/qa-f21-suffix.json --json '{"llm_profile_ref": "deepseek-flash"}' --expect 422
    control-agent-server state ls 'home/.openhands/agent-profiles/qa-f21-suffix*' --expect-count 0
  fi
  ```
  The overwrite keeps `J1` and moves to revision 1, and deleting the active
  profile moves the pointer off `J1` to `default`; or (the `else` branch, for a server that
  refuses the name) the save is 422 and stores nothing. The arrange steps
  first prove the overwrite landed (the second GET serves `deepseek-pro`).
  The stored and listed name is `qa-f21-suffix` (the file stem), and the
  identity lookup and DELETE compare against that name, so the `.json`
  spelling reaches the same id. This bullet stays last: it leaves the run
  with `default` active.

## Gotchas

- `GET /api/agent-profiles` is not read-only on an empty store with no
  valid pointer: it can write `agent-profiles/default.json` and `settings.json`, and
  mirrors a keyed live LLM into a `default` LLM profile when no LLM profile
  is active. An unset or dangling pointer selects `default`, seeding it
  when absent (#5983); an unreadable default or full store falls back to
  another profile. Deleting the active profile also repairs the pointer. Use other routes for
  read-only probes; `doctor` does.
- The seeded `default` references the active LLM profile, so that LLM
  profile cannot be deleted (409) while the agent profile exists (F20).
- Activate takes the stable uuid; every other route takes the name. The
  save response has no id: read it back with GET.
- Activation never touches `agent_settings`, and a conversation started
  with `agent_profile_id` resolves the profile at start time; the active
  pointer is only a UI selection. `conversation start` without
  `--agent-profile` starts from `agent_settings`, not from the pointer.
- A create keeps a client-supplied `revision` (a body with `"revision": 7`
  starts at 7); only overwrites ignore it. The recipes leave it out of
  creates.
- `PATCH /api/settings` that switches `agent_kind` and deleting the active
  profile both rebuild `agent_settings` from a fresh base that keeps the
  server-wide settings (F18).
- Materialize discovers user and public skills; the public catalog may be
  cloned from GitHub into `OH_PERSISTENCE_DIR/cache/skills` on first use
  (tolerated when offline). The recipes assert only on the run's own
  `qa-f21-skill` and `len-ge 1`.
- A profile always launches its LLM with streaming on; the meta-profile
  reference is only checked when `enable_classify_and_switch_llm_tool` is
  true.
- Secrets given at conversation start are kept in memory and survive a
  restart, but `GET /api/conversations/{id}` shows an empty
  `secret_registry` until the conversation's state is saved again (a run,
  a tag edit); the secret-scope bullet edits a tag first, as F08 does.
- A profile file that is valid JSON but not a valid profile is listed
  (summaries read raw JSON) yet is 400 on GET. Through other families'
  routes the same profile is a deliberate 500 `Could not load agent
  profile` on `POST /api/conversations`, and the same 400 `Failed to load
  profile` on `GET /api/settings/secrets?agent_profile_id=`, which also
  answers 503 `Profile store is busy` while the store is busy
  (`F18.secret-scope-profile-errors`).
- 5xx responses (the busy 503) carry `detail: "Internal Server Error"` and
  the real message in `exception`; 4xx carry `detail` directly.
- A launched run uses `acp_skill_sourcing` `native` unless told otherwise,
  while the agent-server image sets `openhands_managed`: an ACP preview or
  launch on a local run carries no OpenHands skills where the same profile
  in the image carries the whole catalog. `restart --env` overrides stay
  until `restart --reset-config`.
- The profile routes and `POST /api/conversations` wait for the store lock
  in a worker thread: a held lock delays only the requests that need the
  store, never `/alive` (`F21.busy-blocks-server`).
- `agent_launch_additions` act once, at start: they are not a stored
  conversation field and the profile is not modified, so only the agent
  state (`base_state.json`, the `SystemPromptEvent`) shows the appended
  text.
- Whether `Foo` and `foo` are one profile depends on the filesystem under
  `OH_PERSISTENCE_DIR`: on Linux they are two (`F21.case-distinct-names`),
  on a case-folding store the second save is 409 (`AgentProfileStore.save`
  compares the file name with the directory listing; `F21.save-case-variant`).
- DELETE and rename of the same profile are not serialized: a rename that
  lands between DELETE's id lookup and its removal makes the DELETE clear
  the pointer of a profile that still exists (#7588,
  `F21.delete-rename-race`). Two plain concurrent requests hit the window
  rarely (8 of 500 trials with a 0-4 ms rename delay), so the recipe holds
  the DELETE on a named-pipe `settings.json` instead of retrying.
- `--check` has no list projection, so recipes that look for a name in the
  list pipe `--field profiles` into `jq -e`.
