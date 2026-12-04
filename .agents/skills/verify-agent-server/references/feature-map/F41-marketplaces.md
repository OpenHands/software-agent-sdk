# Marketplaces: sources, combined catalog and trusted installs

A marketplace is a repository (a git source, the `github:owner/repo`
shorthand or a local folder) whose `.plugin/marketplace.json` lists skills
and plugins, and whose `catalogs` globs declare further kinds (`mcp`, `app`,
`automation`) as JSON files. `/api/marketplaces` lists two scopes: the
**instance** marketplaces (the default OpenHands extensions marketplace,
`openhands-extensions`, read from `EXTENSIONS_PATH` when set, plus the
operator's `OH_REGISTERED_MARKETPLACES`), which are trusted and cannot be
changed or removed here, and the **personal** marketplaces a user adds,
stored in `settings.json` `marketplaces`. A personal marketplace starts
untrusted: its entries can be browsed and the ones that run nothing (skills,
hosted MCP servers) installed, while plugins, Apps and local-command MCP
servers are refused with 403 until the user marks it `trusted`. The combined
catalog lists every entry with `kind`, `runs_code`, install coordinates and
an `install_state`, plus the errors of what could not be read; a source that
cannot be fetched still adds and contributes one error. Installs go through
the existing skill, plugin and Canvas App installers or, for an MCP server,
into `mcp_config`. A conversation launched from an agent profile
auto-loads the plugins and skills of every trusted, token-free personal
marketplace whose `auto_load` is set. The TypeScript `MarketplacesClient`
wraps every route.

Source: `openhands-agent-server/openhands/agent_server/marketplaces_router.py`, `openhands-agent-server/openhands/agent_server/marketplaces_service.py`, `openhands-agent-server/openhands/agent_server/marketplaces_catalog.py`, `openhands-agent-server/openhands/agent_server/marketplaces_composition.py`, `openhands-sdk/openhands/sdk/marketplace/catalog.py`, `clients/typescript/src/client/marketplaces-client.ts`

Needs: `git`

Routes: `GET /api/marketplaces`, `POST /api/marketplaces`,
`PATCH /api/marketplaces/{name}`, `DELETE /api/marketplaces/{name}`,
`POST /api/marketplaces/{name}/refresh`, `GET /api/marketplaces/catalog`,
`POST /api/marketplaces/{name}/install`

## Sub-features

- `F41.auth`: every marketplace route answers 401 without a valid session key and adds nothing.
- `F41.list-instance`: the list starts with the instance marketplaces: `openhands-extensions` (read from `EXTENSIONS_PATH`, `is_default` true) and each `OH_REGISTERED_MARKETPLACES` entry, all with scope `instance` and `trusted` true.
- `F41.instance-protected`: PATCH and DELETE of an instance marketplace are 403 `Marketplace '<name>' is set by the instance` and change nothing; adding an instance marketplace's name, its repository, or the public extensions repository (which the default stands for even when read from a local copy) is 409.
- `F41.add`: `POST /api/marketplaces` answers 201 with scope `personal`, `trusted` false, `auto_load` false, the name derived from the source, `resolved_ref` the fetched commit, `last_refreshed_at` and an `error_count` of the catalog problems; the list shows it after the instance ones and `settings.json` stores it.
- `F41.add-unreachable`: a source that cannot be fetched still adds (201, `error_count` 1, `resolved_ref` null); its catalog has no entries and one source-level error, and the combined catalog still lists every other marketplace's entries.
- `F41.add-validation`: an invalid name, a `repo_path` that leaves the repository, an empty source, a token on a source that cannot take one and an unset token secret are 422; a taken name or a repository already listed under another name is 409; nothing is stored.
- `F41.catalog`: `GET /api/marketplaces/catalog?marketplace=<name>` lists that marketplace's skills, plugins (a folder with hooks), MCP servers and Apps from its `catalogs` globs, each with `kind`, `id`, `runs_code` (false for a skill and a hosted MCP server, true for a plugin, an App and a stdio MCP server), install coordinates in the source repository and `install_state`, and reports an unreadable catalog file as an error with its kind and path; without the query it combines every marketplace; an unknown name is 404.
- `F41.update`: `PATCH /api/marketplaces/{name}` changes only the fields it names (`trusted`, `auto_load` as a boolean or a list of names), and the list and `settings.json` agree; an unknown name is 404 and a non-boolean `trusted` is 422.
- `F41.profile-auto-load`: a conversation launched from an agent profile (and its materialize preview) gets exactly the trusted personal marketplaces with `auto_load` in `agent_context.registered_marketplaces`: an untrusted one or one without `auto_load` is left out; the first message loads the marketplace's plugin (its `UserPromptSubmit` hook runs) and skills; a conversation started from `agent_settings` gets none.
- `F41.install-trust`: from an untrusted marketplace a skill and a hosted MCP server install (200, the skills store and `mcp_config` show them) while a plugin, an App, a stdio MCP server and a local-command server for a hosted entry are 403 and install nothing; after `PATCH {"trusted": true}` the plugin, the App (installed disabled) and the stdio server install, and the catalog's `install_state` reads `installed` for each.
- `F41.install-errors`: installing an installed plugin again is 409 and `force: true` reinstalls it; an MCP `settings_key` already in use is 409; an entry of another kind or name, an unknown marketplace and a marketplace that could not be fetched are 404; `kind: automation` and an MCP install without `settings_key` or `mcp_server` are 422.
- `F41.refresh`: a new commit in the source is not in the cached catalog until `POST /api/marketplaces/{name}/refresh`, which answers the new `resolved_ref` and `last_refreshed_at`, after which the catalog lists the new entry; an unknown name is 404.
- `F41.unreadable-settings`: with an unparsable `settings.json` every marketplace route answers 409 `Settings file is corrupted or encrypted with a different key` without touching the file, and works again once it is restored.
- `F41.remove`: `DELETE /api/marketplaces/{name}` answers 204, the list, the catalog and `settings.json` drop it, a second DELETE and an install from it are 404, and what was installed from it stays installed.
- `F41.restart`: personal marketplaces, their `trusted` and `auto_load` values survive a restart.
- `F41.ts-client`: the TypeScript `MarketplacesClient` (standalone and as `AgentServerClient.marketplaces`) lists, adds, reads one and all catalogs, installs, trusts, refreshes and removes a marketplace with the REST results, and rejects 403, 404 and 409 as `HttpError` with the server's detail.
- `F41.default-switch`: without `EXTENSIONS_PATH` the default marketplace is the public `https://github.com/OpenHands/extensions` at `main` (listing it fetches nothing), and `OH_PUBLIC_CATALOG_ENABLED=false` drops it from the list while personal marketplaces stay.

## How to get to it (agent POV)

- REST: `GET /api/marketplaces` (a list of `MarketplaceSource`: `name`,
  `source`, `ref`, `repo_path`, `scope`, `trusted`, `auto_load`,
  `token_secret`, `is_default`, `resolved_ref`, `last_refreshed_at`,
  `error_count`; instance first), `POST /api/marketplaces`
  (`AddMarketplaceRequest`: `source` required, `name`, `ref`, `repo_path`,
  `trusted`, `auto_load`, `token_secret`; 201), `PATCH
  /api/marketplaces/{name}` (`{"trusted", "auto_load"}`), `DELETE
  /api/marketplaces/{name}` (204), `POST /api/marketplaces/{name}/refresh`,
  `GET /api/marketplaces/catalog[?marketplace=<name>]`
  (`{marketplaces, entries, errors}`) and `POST
  /api/marketplaces/{name}/install` (`{"kind": "skill"|"plugin"|"app"|"mcp",
  "name", "force"}`, plus `settings_key` and `mcp_server` for `mcp`;
  answers `{kind, skill|plugin|app|settings_key}`). Every bullet but
  `F41.ts-client` drives these directly.
- Second views: `GET /api/skills/installed/{name}` (F25),
  `GET /api/plugins/installed/{name}` (F26),
  `GET /api/canvas-extensions/installed/{name}` (F28), `GET /api/settings`
  `agent_settings.mcp_config` (F18/F19), `settings.json` `marketplaces` on
  disk, and for auto-load `POST /api/agent-profiles/{name}/materialize` and
  `GET /api/conversations/{id}` `agent.agent_context.registered_marketplaces`
  (F21, F04).
- TypeScript client: `MarketplacesClient` (`clients/typescript/src/client/marketplaces-client.ts`,
  exported from `dist/clients.js`, also `AgentServerClient.marketplaces`):
  `listMarketplaces`, `addMarketplace`, `updateMarketplace`,
  `removeMarketplace`, `refreshMarketplace`, `getCatalog(marketplace?)`,
  `installEntry(marketplace, request)`; its default timeout is 120 s because
  adding and refreshing clone the repository. Driven by `F41.ts-client`.
- Configuration: `EXTENSIONS_PATH` (a local copy of the default marketplace),
  `EXTENSIONS_REF` (its ref otherwise), `OH_PUBLIC_CATALOG_ENABLED` (default
  marketplace on or off, read per request) and `OH_REGISTERED_MARKETPLACES`
  (a JSON list of `{name, source, ref, repo_path, auto_load}`, read at
  start). The family sets them with `restart --env`.
- Python SDK: no remote client; `openhands.sdk.marketplace.catalog.load_catalog`
  is the reader the server uses.
- Agent Canvas (context only): the Customize screen lists, adds, trusts and
  installs from marketplaces.

## Driving it with control-agent-server

Preconditions:

- A run is live and exported, `doctor` is ok, `git` is installed. No LLM key
  and no network are needed: every marketplace is a run-owned local fixture,
  and the only model a bullet names (`F41.profile-auto-load`) is never
  called.
- The block below builds the fixtures and restarts the server with
  `EXTENSIONS_PATH` pointing at a stand-in for the public extensions
  repository (`qa-f41-ext`, a local folder with a skill and a plugin) and
  `OH_REGISTERED_MARKETPLACES` naming an operator marketplace
  (`qa-f41-ops`). `qa-f41` is a git repository (added as `file://`) whose
  manifest lists the skill `qa-f41-skill` and the plugin `qa-f41-plugin`
  (with hooks), and declares `catalogs` for `mcp` (`integrations/*.json`: a
  hosted `qa-f41-http`, a stdio `qa-f41-stdio` and an unparsable file) and
  `app` (`apps/catalog.json`: the Canvas App `qa-f41-app` in
  `apps/qa-f41-app`). `qa-f41-auto` (a local folder) is the auto-load
  marketplace and `qa-f41-ts` the TypeScript client's. `HEAD1` is
  `qa-f41`'s commit and `S` the run's `settings.json`.
  ```sh
  export GIT_CONFIG_GLOBAL="$AGENT_SERVER_VERIFY_RUN/home/.gitconfig"
  MK=$(control-agent-server fixture marketplace --name qa-f41 --print-path)
  EXT=$(control-agent-server fixture marketplace --name qa-f41-ext --print-path)
  OPS=$(control-agent-server fixture marketplace --name qa-f41-ops --print-path)
  AUTO=$(control-agent-server fixture marketplace --name qa-f41-auto --print-path)
  TSM=$(control-agent-server fixture marketplace --name qa-f41-ts --print-path)
  APP=$(control-agent-server fixture canvas-app --name qa-f41-app --print-path)
  if [ ! -d "$MK/.git" ]; then
    mkdir -p "$MK/integrations" "$MK/apps"
    cp -r "$APP" "$MK/apps/qa-f41-app" && rm -rf "$MK/apps/qa-f41-app/.git"
    printf '%s\n' '[{"id": "qa-f41-app", "name": "QA app", "source": "./apps/qa-f41-app"}]' > "$MK/apps/catalog.json"
    printf '%s\n' '{"id": "qa-f41-http", "name": "QA HTTP", "connectionOptions": [{"provider": "mcp", "transport": {"kind": "shttp", "url": "http://127.0.0.1:9/mcp"}}]}' \
      > "$MK/integrations/qa-f41-http.json"
    printf '%s\n' '{"id": "qa-f41-stdio", "name": "QA stdio", "connectionOptions": [{"provider": "mcp", "transport": {"kind": "stdio", "command": "python3", "args": ["-m", "qa_f41"]}}]}' \
      > "$MK/integrations/qa-f41-stdio.json"
    printf '{broken' > "$MK/integrations/qa-f41-broken.json"
    jq '. + {catalogs: {mcp: "integrations/*.json", app: "apps/catalog.json"}}' "$MK/.plugin/marketplace.json" > "$MK/manifest.tmp"
    mv "$MK/manifest.tmp" "$MK/.plugin/marketplace.json"
    git -C "$MK" init -q -b main && git -C "$MK" add -A
    git -C "$MK" -c user.name=QA -c user.email=qa@example.invalid -c commit.gpgsign=false commit -qm v1
  fi
  HEAD1=$(git -C "$MK" rev-parse HEAD)
  S="$AGENT_SERVER_VERIFY_RUN/home/.openhands/settings.json"
  control-agent-server restart --env EXTENSIONS_PATH="$EXT" \
    --env OH_REGISTERED_MARKETPLACES="[{\"name\": \"qa-f41-ops\", \"source\": \"$OPS\"}]"
  ```

- **No key, no access (`F41.auth`).** Every route without the session key,
  then a positive control.
  ```sh
  control-agent-server api GET /api/marketplaces --auth none --expect 401 --check detail eq Unauthorized --save F41.auth/list
  control-agent-server api GET /api/marketplaces --auth bad --expect 401
  control-agent-server api POST /api/marketplaces --auth none --json "{\"source\": \"file://$MK\"}" --expect 401 --save F41.auth/add
  control-agent-server api PATCH /api/marketplaces/qa-f41 --auth none --json '{"trusted": true}' --expect 401
  control-agent-server api DELETE /api/marketplaces/qa-f41 --auth none --expect 401
  control-agent-server api POST /api/marketplaces/qa-f41/refresh --auth none --expect 401
  control-agent-server api GET /api/marketplaces/catalog --auth none --expect 401
  control-agent-server api POST /api/marketplaces/qa-f41/install --auth none --json '{"kind": "skill", "name": "qa-f41-skill"}' --expect 401
  control-agent-server api GET /api/marketplaces --expect 200 --check . len-eq 2
  ```
  Each answers 401 `Unauthorized`; with the key the list holds only the two
  instance marketplaces, so the refused add stored nothing.

- **Instance marketplaces (`F41.list-instance`).**
  ```sh
  control-agent-server api GET /api/marketplaces --expect 200 --check . len-eq 2 \
    --check 0.name eq openhands-extensions --check 0.source eq "$EXT" --check 0.ref eq null --check 0.scope eq instance \
    --check 0.trusted eq true --check 0.is_default eq true --check 0.auto_load eq false \
    --check 1.name eq qa-f41-ops --check 1.source eq "$OPS" --check 1.scope eq instance --check 1.trusted eq true \
    --check 1.is_default eq false --save F41.list-instance/list
  ```
  The default marketplace comes first, read from the `EXTENSIONS_PATH`
  folder, then the operator's entry; both are trusted instance
  marketplaces.

- **Instance marketplaces are protected (`F41.instance-protected`).**
  ```sh
  control-agent-server api PATCH /api/marketplaces/openhands-extensions --json '{"trusted": false}' --expect 403 \
    --check detail eq "Marketplace 'openhands-extensions' is set by the instance" --save F41.instance-protected/patch-default
  control-agent-server api PATCH /api/marketplaces/qa-f41-ops --json '{"auto_load": true}' --expect 403 \
    --check detail eq "Marketplace 'qa-f41-ops' is set by the instance"
  control-agent-server api DELETE /api/marketplaces/openhands-extensions --expect 403 --save F41.instance-protected/delete-default
  control-agent-server api DELETE /api/marketplaces/qa-f41-ops --expect 403
  control-agent-server api POST /api/marketplaces --json "{\"source\": \"$AUTO\", \"name\": \"qa-f41-ops\"}" --expect 409 \
    --check detail eq "A marketplace named 'qa-f41-ops' already exists"
  control-agent-server api POST /api/marketplaces --json "{\"source\": \"$OPS\", \"name\": \"qa-f41-ops-again\"}" --expect 409 \
    --check detail eq "Marketplace 'qa-f41-ops' already lists this repository"
  control-agent-server api POST /api/marketplaces --json '{"source": "github:OpenHands/extensions", "name": "qa-f41-public"}' --expect 409 \
    --check detail eq "Marketplace 'openhands-extensions' already lists this repository" --save F41.instance-protected/public-repo
  control-agent-server api GET /api/marketplaces --expect 200 --check . len-eq 2 --check 0.trusted eq true --check 1.auto_load eq false
  ```
  Both instance marketplaces refuse PATCH and DELETE with 403 and are listed
  unchanged; a personal marketplace cannot take an instance name or
  repository, and the public `OpenHands/extensions` repository counts as
  the default's although the default is read from a local copy.

- **Add a personal marketplace (`F41.add`).** Add `qa-f41` by its `file://`
  URL without a name.
  ```sh
  control-agent-server api POST /api/marketplaces --json "{\"source\": \"file://$MK\"}" --expect 201 \
    --check name eq qa-f41 --check source eq "file://$MK" --check scope eq personal --check trusted eq false \
    --check auto_load eq false --check is_default eq false --check token_secret eq null --check resolved_ref eq "$HEAD1" \
    --check error_count eq 1 --check last_refreshed_at exists --save F41.add/add
  control-agent-server api GET /api/marketplaces --expect 200 --check . len-eq 3 --check 2.name eq qa-f41 \
    --check 2.scope eq personal --check 2.resolved_ref eq "$HEAD1" --check 2.error_count eq 1 --save F41.add/list
  control-agent-server state cat home/.openhands/settings.json --check marketplaces len-eq 1 --check marketplaces.0.name eq qa-f41 \
    --check marketplaces.0.source eq "file://$MK" --check marketplaces.0.trusted eq false --check marketplaces.0.auto_load eq false
  ```
  The name comes from the repository folder, `resolved_ref` is the
  fixture's commit and `error_count` 1 is the unparsable MCP file. The list
  shows it third, after the instance marketplaces, and `settings.json`
  stores it untrusted.

- **A source that cannot be fetched (`F41.add-unreachable`).**
  ```sh
  control-agent-server api POST /api/marketplaces --json "{\"source\": \"$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f41-missing\", \"name\": \"qa-f41-gone\"}" \
    --expect 201 --check scope eq personal --check error_count eq 1 --check resolved_ref eq null --save F41.add-unreachable/add
  control-agent-server api GET /api/marketplaces/catalog --query marketplace=qa-f41-gone --expect 200 --check entries len-eq 0 \
    --check errors len-eq 1 --check errors.0.marketplace eq qa-f41-gone --check errors.0.kind eq null --check errors.0.entry eq null \
    --check errors.0.message exists --save F41.add-unreachable/catalog
  control-agent-server api GET /api/marketplaces/catalog --expect 200 --quiet --check marketplaces len-eq 4 --check entries len-eq 9 \
    --check errors len-eq 2 --check errors.0.marketplace eq qa-f41 --check errors.1.marketplace eq qa-f41-gone \
    --save F41.add-unreachable/combined
  ```
  The missing folder is added anyway with one error and no commit. The
  combined catalog still lists the nine entries of the three readable
  marketplaces (two each in `openhands-extensions` and `qa-f41-ops`, five in
  `qa-f41`) next to both errors.

- **Refused additions (`F41.add-validation`).**
  ```sh
  control-agent-server api POST /api/marketplaces --json "{\"source\": \"$AUTO\", \"name\": \"a/b\"}" --expect 422 \
    --check detail.0.type eq string_pattern_mismatch --check detail.0.loc contains name --save F41.add-validation/name
  control-agent-server api POST /api/marketplaces --json "{\"source\": \"$AUTO\", \"name\": \".hidden\"}" --expect 422
  control-agent-server api POST /api/marketplaces --json '{"source": ""}' --expect 422 --check detail.0.loc contains source
  control-agent-server api POST /api/marketplaces --json "{\"source\": \"$AUTO\", \"name\": \"qa-f41-up\", \"repo_path\": \"../up\"}" --expect 422 \
    --check detail contains 'path traversal' --save F41.add-validation/repo-path
  control-agent-server api POST /api/marketplaces --json "{\"source\": \"$AUTO\", \"name\": \"qa-f41-tok\", \"token_secret\": \"QA_F41_TOKEN\"}" \
    --expect 422 --check detail eq 'A token can only be used with a GitHub shorthand or an https git URL'
  control-agent-server api POST /api/marketplaces --json '{"source": "github:qa-f41/private", "token_secret": "QA_F41_NOT_SET"}' \
    --expect 422 --check detail eq "Secret 'QA_F41_NOT_SET' is not set" --save F41.add-validation/token
  control-agent-server api POST /api/marketplaces --json "{\"source\": \"$AUTO\", \"name\": \"qa-f41\"}" --expect 409 \
    --check detail eq "A marketplace named 'qa-f41' already exists"
  control-agent-server api POST /api/marketplaces --json "{\"source\": \"file://$MK\", \"name\": \"qa-f41-twin\"}" --expect 409 \
    --check detail eq "Marketplace 'qa-f41' already lists this repository" --save F41.add-validation/same-repo
  control-agent-server api GET /api/marketplaces --expect 200 --check . len-eq 4
  control-agent-server state cat home/.openhands/settings.json --check marketplaces len-eq 2
  ```
  Each refusal is 422 (bad name, empty source, traversal, token on a local
  path, unset secret) or 409 (taken name, repository already listed), and
  the list and `settings.json` still hold only `qa-f41` and `qa-f41-gone`.

- **Catalog entries (`F41.catalog`).**
  ```sh
  control-agent-server api GET /api/marketplaces/catalog --query marketplace=qa-f41 --expect 200 \
    --check marketplaces len-eq 1 --check marketplaces.0.name eq qa-f41 --check entries len-eq 5 \
    --check entries.0.kind eq plugin --check entries.0.name eq qa-f41-plugin --check entries.0.id eq plugin:qa-f41-plugin@qa-f41 \
    --check entries.0.runs_code eq true --check entries.0.install_source.source eq "file://$MK" \
    --check entries.0.install_source.repo_path eq plugins/qa-f41-plugin --check entries.0.install_state eq not_installed \
    --check entries.1.kind eq skill --check entries.1.name eq qa-f41-skill --check entries.1.runs_code eq false \
    --check entries.1.install_source.repo_path eq skills/qa-f41-skill \
    --check entries.2.kind eq mcp --check entries.2.name eq qa-f41-http --check entries.2.runs_code eq false \
    --check entries.2.install_source eq null --check entries.2.manifest.connectionOptions.0.transport.kind eq shttp \
    --check entries.3.kind eq mcp --check entries.3.name eq qa-f41-stdio --check entries.3.runs_code eq true \
    --check entries.4.kind eq app --check entries.4.name eq qa-f41-app --check entries.4.runs_code eq true \
    --check entries.4.install_source.repo_path eq apps/qa-f41-app --check entries.4.install_state eq not_installed \
    --check errors len-eq 1 --check errors.0.kind eq mcp --check errors.0.entry eq integrations/qa-f41-broken.json \
    --check errors.0.message contains 'Cannot read JSON' --save F41.catalog/one
  control-agent-server api GET /api/marketplaces/catalog --query marketplace=openhands-extensions --expect 200 \
    --check entries len-eq 2 --check entries.0.kind eq plugin --check entries.0.name eq qa-f41-ext-plugin \
    --check entries.0.install_source.source eq "$EXT/plugins/qa-f41-ext-plugin" --check entries.0.install_state eq not_installed \
    --check entries.1.kind eq skill --check entries.1.install_state eq installed --check errors len-eq 0 --save F41.catalog/default
  control-agent-server api GET /api/marketplaces/catalog --query marketplace=qa-f41-nope --expect 404 \
    --check detail eq "No marketplace named 'qa-f41-nope'"
  ```
  The manifest gives the plugin (its folder has hooks, so it runs code) and
  the skill; the `catalogs` globs give the two MCP servers (only the stdio
  one runs code, neither has install coordinates) and the App. The
  unparsable file is an error, not an entry. A local default marketplace's
  entries install from their folders, and its skills read `installed`
  because public skills load into every conversation already.

- **Trust and auto-load (`F41.update`).**

  Requires: `F41.add`
  ```sh
  control-agent-server api PATCH /api/marketplaces/qa-f41 --json '{"auto_load": ["qa-f41-plugin"]}' --expect 200 \
    --check trusted eq false --check auto_load len-eq 1 --check auto_load.0 eq qa-f41-plugin --save F41.update/auto-load-list
  control-agent-server api PATCH /api/marketplaces/qa-f41 --json '{}' --expect 200 --check trusted eq false --check auto_load.0 eq qa-f41-plugin
  control-agent-server api GET /api/marketplaces --expect 200 --check 2.name eq qa-f41 --check 2.auto_load.0 eq qa-f41-plugin
  control-agent-server state cat home/.openhands/settings.json --check marketplaces.0.auto_load.0 eq qa-f41-plugin --check marketplaces.0.trusted eq false
  control-agent-server api PATCH /api/marketplaces/qa-f41 --json '{"auto_load": false}' --expect 200 --check auto_load eq false
  control-agent-server api PATCH /api/marketplaces/qa-f41 --json '{"trusted": "maybe"}' --expect 422 --check detail.0.loc contains trusted
  control-agent-server api PATCH /api/marketplaces/qa-f41-nope --json '{"trusted": true}' --expect 404 \
    --check detail eq "No marketplace named 'qa-f41-nope'" --save F41.update/unknown
  control-agent-server state cat home/.openhands/settings.json --check marketplaces.0.auto_load eq false --check marketplaces.0.trusted eq false
  ```
  An `auto_load` list is stored as given and an empty PATCH changes nothing;
  the list and the file agree. `qa-f41` ends untrusted without auto-load
  for the install bullets.

- **Auto-load in profile launches (`F41.profile-auto-load`).** An LLM
  profile that is never called, an agent profile without MCP servers, and
  `qa-f41-auto` added with `auto_load` but untrusted; everything it creates
  is deleted at the end.

  Requires: `F41.add`
  ```sh
  control-agent-server llm set --profile qa-f41-llm --model openai/qa-f41 --base-url http://127.0.0.1:9/v1 \
    --no-api-key --no-validate --no-activate --num-retries 0
  control-agent-server api POST /api/agent-profiles/qa-f41-prof --expect 201 \
    --json '{"llm_profile_ref": "qa-f41-llm", "tools": [], "mcp_server_refs": []}'
  control-agent-server api POST /api/marketplaces --json "{\"source\": \"$AUTO\", \"auto_load\": true}" --expect 201 \
    --check name eq qa-f41-auto --check trusted eq false --check auto_load eq true
  control-agent-server api POST /api/agent-profiles/qa-f41-prof/materialize --json '{}' --expect 200 --quiet \
    --check resolved_settings.agent_context.registered_marketplaces len-eq 0 --save F41.profile-auto-load/untrusted
  control-agent-server api PATCH /api/marketplaces/qa-f41-auto --json '{"trusted": true, "auto_load": false}' --expect 200
  control-agent-server api POST /api/agent-profiles/qa-f41-prof/materialize --json '{}' --expect 200 --quiet \
    --check resolved_settings.agent_context.registered_marketplaces len-eq 0
  control-agent-server api PATCH /api/marketplaces/qa-f41-auto --json '{"auto_load": true}' --expect 200 --check trusted eq true
  control-agent-server api POST /api/agent-profiles/qa-f41-prof/materialize --json '{}' --expect 200 --quiet \
    --check resolved_settings.agent_context.registered_marketplaces len-eq 1 \
    --check resolved_settings.agent_context.registered_marketplaces.0.name eq qa-f41-auto \
    --check resolved_settings.agent_context.registered_marketplaces.0.source eq "$AUTO" \
    --check resolved_settings.agent_context.registered_marketplaces.0.auto_load eq true --save F41.profile-auto-load/trusted
  AW="$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f41-work"
  mkdir -p "$AW"
  ACID=$(control-agent-server conversation start --agent-profile qa-f41-prof --workspace "$AW" --no-autotitle --no-run --print-id)
  control-agent-server api GET "/api/conversations/$ACID" --expect 200 --check agent.agent_context.registered_marketplaces len-eq 1 \
    --check agent.agent_context.registered_marketplaces.0.name eq qa-f41-auto --save F41.profile-auto-load/conversation
  control-agent-server api POST "/api/conversations/$ACID/events" --expect 200 \
    --json '{"role": "user", "content": [{"type": "text", "text": "hello"}], "run": false}'
  control-agent-server conversation events "$ACID" --kinds HookExecutionEvent --contains QA_PLUGIN_HOOK --expect-count 1 \
    --save F41.profile-auto-load/hook
  control-agent-server api GET "/api/conversations/$ACID" --query include_skills=true --expect 200 \
    --check agent.agent_context.skills contains '"name": "qa-f41-auto-plugin:qa-hello"' \
    --check agent.agent_context.skills contains '"name": "qa-f41-auto-skill"' --save F41.profile-auto-load/skills
  PCID=$(control-agent-server conversation start --tools none --workspace "$AW" --no-autotitle --no-run --print-id)
  control-agent-server api GET "/api/conversations/$PCID" --expect 200 --check agent.agent_context.registered_marketplaces len-eq 0
  control-agent-server api DELETE "/api/conversations/$ACID" --expect 200
  control-agent-server api DELETE "/api/conversations/$PCID" --expect 200
  control-agent-server api DELETE /api/marketplaces/qa-f41-auto --expect 204
  control-agent-server api DELETE /api/agent-profiles/qa-f41-prof --expect 200
  control-agent-server api DELETE /api/profiles/qa-f41-llm --expect 200
  ```
  The preview leaves `qa-f41-auto` out while it is untrusted, and while it
  is trusted without `auto_load`; once both hold it is the only registered
  marketplace (the untrusted `qa-f41` and `qa-f41-gone` never are). The
  conversation launched from the profile carries it, and the first message
  (not run) loads its plugin: the plugin's `UserPromptSubmit` hook runs
  once, and the plugin's command skill and the marketplace's skill are in
  the agent. A conversation started from the stored `agent_settings` gets
  no marketplace.

- **Installs follow trust (`F41.install-trust`).**

  Requires: `F41.update`
  ```sh
  control-agent-server api POST /api/marketplaces/qa-f41/install --json '{"kind": "skill", "name": "qa-f41-skill"}' --expect 200 \
    --check kind eq skill --check skill.name eq qa-f41-skill --check skill.source eq "file://$MK" \
    --check skill.repo_path eq skills/qa-f41-skill --check skill.resolved_ref eq "$HEAD1" --check plugin eq null \
    --save F41.install-trust/skill
  control-agent-server api GET /api/skills/installed/qa-f41-skill --expect 200 --check source eq "file://$MK"
  control-agent-server api POST /api/marketplaces/qa-f41/install --expect 200 --check kind eq mcp --check settings_key eq qa-f41-http \
    --json '{"kind": "mcp", "name": "qa-f41-http", "settings_key": "qa-f41-http", "mcp_server": {"url": "http://127.0.0.1:9/mcp"}}' \
    --save F41.install-trust/mcp-http
  control-agent-server api GET /api/settings --expect 200 --check agent_settings.mcp_config.qa-f41-http.url eq http://127.0.0.1:9/mcp
  control-agent-server api POST /api/marketplaces/qa-f41/install --json '{"kind": "plugin", "name": "qa-f41-plugin"}' --expect 403 \
    --check detail eq "'qa-f41-plugin' runs code; trust marketplace 'qa-f41' to install it" --save F41.install-trust/plugin-untrusted
  control-agent-server api POST /api/marketplaces/qa-f41/install --json '{"kind": "app", "name": "qa-f41-app"}' --expect 403 \
    --check detail eq "'qa-f41-app' runs code; trust marketplace 'qa-f41' to install it"
  control-agent-server api POST /api/marketplaces/qa-f41/install --expect 403 \
    --json '{"kind": "mcp", "name": "qa-f41-stdio", "settings_key": "qa-f41-stdio", "mcp_server": {"command": "python3", "args": ["-m", "qa_f41"]}}'
  control-agent-server api POST /api/marketplaces/qa-f41/install --expect 403 --save F41.install-trust/local-command \
    --json '{"kind": "mcp", "name": "qa-f41-http", "settings_key": "qa-f41-local", "mcp_server": {"command": "python3", "args": ["-m", "qa_f41"]}}'
  control-agent-server api GET /api/plugins/installed/qa-f41-plugin --expect 404
  control-agent-server api GET /api/canvas-extensions/installed/qa-f41-app --expect 404
  control-agent-server api GET /api/settings --expect 200 --check agent_settings.mcp_config.qa-f41-stdio missing \
    --check agent_settings.mcp_config.qa-f41-local missing
  control-agent-server api GET /api/marketplaces/catalog --query marketplace=qa-f41 --expect 200 --quiet \
    --check entries.0.install_state eq not_installed --check entries.1.install_state eq installed \
    --check entries.2.install_state eq installed --check entries.3.install_state eq not_installed \
    --check entries.4.install_state eq not_installed
  control-agent-server api PATCH /api/marketplaces/qa-f41 --json '{"trusted": true}' --expect 200 --check trusted eq true
  control-agent-server api POST /api/marketplaces/qa-f41/install --json '{"kind": "plugin", "name": "qa-f41-plugin"}' --expect 200 \
    --check kind eq plugin --check plugin.name eq qa-f41-plugin --check plugin.enabled eq true \
    --check plugin.repo_path eq plugins/qa-f41-plugin --check plugin.resolved_ref eq "$HEAD1" --save F41.install-trust/plugin-trusted
  control-agent-server api GET /api/plugins/installed/qa-f41-plugin --expect 200 --check source eq "file://$MK"
  control-agent-server api POST /api/marketplaces/qa-f41/install --json '{"kind": "app", "name": "qa-f41-app"}' --expect 200 \
    --check kind eq app --check app.name eq qa-f41-app --check app.enabled eq false --check app.repo_path eq apps/qa-f41-app \
    --save F41.install-trust/app-trusted
  control-agent-server api GET /api/canvas-extensions/installed/qa-f41-app --expect 200 --check enabled eq false
  control-agent-server api POST /api/marketplaces/qa-f41/install --expect 200 --check settings_key eq qa-f41-stdio \
    --json '{"kind": "mcp", "name": "qa-f41-stdio", "settings_key": "qa-f41-stdio", "mcp_server": {"command": "python3", "args": ["-m", "qa_f41"]}}'
  control-agent-server api GET /api/settings --expect 200 --check agent_settings.mcp_config.qa-f41-stdio.command eq python3
  control-agent-server api GET /api/marketplaces/catalog --query marketplace=qa-f41 --expect 200 --quiet \
    --check entries.0.install_state eq installed --check entries.3.install_state eq installed \
    --check entries.4.install_state eq installed --save F41.install-trust/catalog
  ```
  Untrusted, the skill and the hosted MCP server install and show in the
  skills store and `mcp_config`; the plugin, the App, the stdio server and a
  local command offered for the hosted entry are 403 and nothing of them
  exists. Trusted, all three install (the App disabled, as every Canvas App
  install), and the catalog reads `installed` for every entry.

- **Install errors (`F41.install-errors`).**

  Requires: `F41.install-trust`
  ```sh
  control-agent-server api POST /api/marketplaces/qa-f41/install --json '{"kind": "plugin", "name": "qa-f41-plugin"}' --expect 409 \
    --save F41.install-errors/again
  AT=$(control-agent-server api GET /api/plugins/installed/qa-f41-plugin --field installed_at)
  control-agent-server api POST /api/marketplaces/qa-f41/install --json '{"kind": "plugin", "name": "qa-f41-plugin", "force": true}' \
    --expect 200 --check plugin.installed_at ne "$AT" --save F41.install-errors/force
  control-agent-server api POST /api/marketplaces/qa-f41/install --expect 409 \
    --json '{"kind": "mcp", "name": "qa-f41-http", "settings_key": "qa-f41-http", "mcp_server": {"url": "http://127.0.0.1:9/mcp"}}'
  control-agent-server api POST /api/marketplaces/qa-f41/install --json '{"kind": "plugin", "name": "qa-f41-skill"}' --expect 404 \
    --check detail eq "No plugin 'qa-f41-skill' in marketplace 'qa-f41'" --save F41.install-errors/wrong-kind
  control-agent-server api POST /api/marketplaces/qa-f41/install --json '{"kind": "skill", "name": "qa-f41-nope"}' --expect 404
  control-agent-server api POST /api/marketplaces/qa-f41-nope/install --json '{"kind": "skill", "name": "qa-f41-skill"}' --expect 404 \
    --check detail eq "No marketplace named 'qa-f41-nope'"
  control-agent-server api POST /api/marketplaces/qa-f41-gone/install --json '{"kind": "skill", "name": "qa-f41-skill"}' --expect 404
  control-agent-server api POST /api/marketplaces/qa-f41/install --json '{"kind": "automation", "name": "x"}' --expect 422 \
    --check detail.0.loc contains kind
  control-agent-server api POST /api/marketplaces/qa-f41/install --json '{"kind": "mcp", "name": "qa-f41-http"}' --expect 422 \
    --check detail eq 'An MCP server needs settings_key and mcp_server' --save F41.install-errors/mcp-config
  ```
  A second install of the plugin is 409 and `force` replaces it (a new
  `installed_at`); a taken MCP key is 409; wrong kind, unknown entry,
  unknown marketplace and the unfetchable `qa-f41-gone` are 404; the
  automation kind (set up by the automation service) and an MCP install
  without its configuration are 422.

- **Refresh (`F41.refresh`).** Commit a third MCP server to `qa-f41`.

  Requires: `F41.add`
  ```sh
  printf '%s\n' '{"id": "qa-f41-new", "name": "QA new", "connectionOptions": []}' > "$MK/integrations/qa-f41-new.json"
  git -C "$MK" add -A && git -C "$MK" -c user.name=QA -c user.email=qa@example.invalid -c commit.gpgsign=false commit -qm v2
  HEAD2=$(git -C "$MK" rev-parse HEAD)
  T1=$(control-agent-server api GET /api/marketplaces --field 2.last_refreshed_at)
  control-agent-server api GET /api/marketplaces/catalog --query marketplace=qa-f41 --expect 200 --quiet --check entries len-eq 5 \
    --check marketplaces.0.resolved_ref eq "$HEAD1"
  control-agent-server api POST /api/marketplaces/qa-f41/refresh --expect 200 --check name eq qa-f41 --check resolved_ref eq "$HEAD2" \
    --check last_refreshed_at ne "$T1" --check error_count eq 1 --save F41.refresh/refresh
  control-agent-server api GET /api/marketplaces/catalog --query marketplace=qa-f41 --expect 200 --quiet --check entries len-eq 6 \
    --check entries.3.kind eq mcp --check entries.3.name eq qa-f41-new --save F41.refresh/catalog
  control-agent-server api GET /api/marketplaces --expect 200 --check 2.resolved_ref eq "$HEAD2"
  control-agent-server api POST /api/marketplaces/qa-f41-nope/refresh --expect 404
  ```
  The catalog is served from the cache (five entries at `HEAD1`) until the
  refresh, which answers the new commit and time; then the new entry is
  listed and the list shows the new commit.

- **Unreadable settings (`F41.unreadable-settings`).** The original
  `settings.json` comes back on exit.

  Requires: `F41.add`
  ```sh
  KEEP="$AGENT_SERVER_VERIFY_RUN/private/qa-f41-settings.json"
  cp "$S" "$KEEP"
  trap 'cp "$KEEP" "$S" && rm -f "$KEEP"' EXIT
  printf '{not json' > "$S"
  BAD='Settings file is corrupted or encrypted with a different key'
  control-agent-server api GET /api/marketplaces --expect 409 --check detail eq "$BAD" --save F41.unreadable-settings/list
  control-agent-server api POST /api/marketplaces --json "{\"source\": \"$TSM\"}" --expect 409 --check detail eq "$BAD" \
    --save F41.unreadable-settings/add
  control-agent-server api PATCH /api/marketplaces/qa-f41 --json '{"trusted": false}' --expect 409 --check detail eq "$BAD"
  control-agent-server api DELETE /api/marketplaces/qa-f41 --expect 409 --check detail eq "$BAD"
  control-agent-server api POST /api/marketplaces/qa-f41/refresh --expect 409 --check detail eq "$BAD"
  control-agent-server api GET /api/marketplaces/catalog --expect 409 --check detail eq "$BAD"
  control-agent-server api POST /api/marketplaces/qa-f41/install --json '{"kind": "skill", "name": "qa-f41-skill"}' --expect 409 \
    --check detail eq "$BAD"
  test "$(cat "$S")" = '{not json'
  cp "$KEEP" "$S"
  control-agent-server api GET /api/marketplaces --expect 200 --check . len-eq 4 --check 2.name eq qa-f41
  ```
  All seven routes refuse with 409 instead of reading the file as empty
  settings, the file still holds the broken text, and with the original
  back the list is whole again.

- **Remove (`F41.remove`).** Remove `qa-f41`; what was installed from it
  stays, then is cleaned up.

  Requires: `F41.install-trust`
  ```sh
  control-agent-server api DELETE /api/marketplaces/qa-f41 --expect 204 --save F41.remove/delete
  control-agent-server api GET /api/marketplaces --expect 200 --check . len-eq 3 --check 2.name eq qa-f41-gone --save F41.remove/list
  control-agent-server state cat home/.openhands/settings.json --check marketplaces len-eq 1 --check marketplaces.0.name eq qa-f41-gone
  control-agent-server api GET /api/marketplaces/catalog --query marketplace=qa-f41 --expect 404
  control-agent-server api GET /api/marketplaces/catalog --expect 200 --quiet --check marketplaces len-eq 3 --check entries len-eq 4
  control-agent-server api DELETE /api/marketplaces/qa-f41 --expect 404 --check detail eq "No marketplace named 'qa-f41'"
  control-agent-server api POST /api/marketplaces/qa-f41/install --json '{"kind": "skill", "name": "qa-f41-skill"}' --expect 404
  control-agent-server api GET /api/skills/installed/qa-f41-skill --expect 200
  control-agent-server api GET /api/plugins/installed/qa-f41-plugin --expect 200
  control-agent-server api GET /api/canvas-extensions/installed/qa-f41-app --expect 200
  control-agent-server api GET /api/settings --expect 200 --check agent_settings.mcp_config.qa-f41-http exists \
    --check agent_settings.mcp_config.qa-f41-stdio exists --save F41.remove/installed-stay
  control-agent-server api DELETE /api/skills/installed/qa-f41-skill --expect 200
  control-agent-server api DELETE /api/plugins/installed/qa-f41-plugin --expect 200
  control-agent-server api DELETE /api/canvas-extensions/installed/qa-f41-app --expect 200
  control-agent-server api DELETE /api/settings/mcp/qa-f41-http --expect 200,204
  control-agent-server api DELETE /api/settings/mcp/qa-f41-stdio --expect 200,204
  ```
  The marketplace is gone from the list, the file and the catalog, and its
  name is 404 everywhere; the skill, plugin, App and MCP servers installed
  from it are still there until they are uninstalled on their own routes.

- **Restart (`F41.restart`).**

  Requires: `F41.add-unreachable`
  ```sh
  control-agent-server api PATCH /api/marketplaces/qa-f41-gone --json '{"trusted": true, "auto_load": true}' --expect 200
  control-agent-server restart
  control-agent-server api GET /api/marketplaces --expect 200 --check . len-eq 3 --check 0.source eq "$EXT" --check 1.name eq qa-f41-ops \
    --check 2.name eq qa-f41-gone --check 2.scope eq personal --check 2.trusted eq true --check 2.auto_load eq true \
    --save F41.restart/list
  control-agent-server api GET /api/marketplaces/catalog --query marketplace=qa-f41-gone --expect 200 --check errors len-eq 1
  ```
  The personal marketplace keeps its trust and auto-load across the
  restart (the restart keeps the run's `--env` values, so the instance
  entries are the same), and its catalog is fetched again.

- **TypeScript client (`F41.ts-client`).** Every `MarketplacesClient`
  method from the built client, on the `qa-f41-ts` marketplace.

  Needs: `node`
  ```sh
  TSF="$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f41-ts.mjs"
  cat > "$TSF" <<'JS'
  import assert from 'node:assert/strict';
  import { resolve } from 'node:path';
  import { pathToFileURL } from 'node:url';

  const { MarketplacesClient, AgentServerClient } = await import(pathToFileURL(resolve('clients/typescript/dist/clients.js')).href);
  const options = { host: process.env.AGENT_SERVER_URL, apiKey: process.env.SESSION_API_KEY };
  const client = new MarketplacesClient(options);
  const source = process.env.QA_F41_TS_SOURCE;
  const before = await client.listMarketplaces();
  const added = await client.addMarketplace({ source });
  assert.equal(added.name, 'qa-f41-ts');
  assert.equal(added.scope, 'personal');
  assert.equal(added.trusted, false);
  assert.equal(added.error_count, 0);
  const listed = await new AgentServerClient(options).marketplaces.listMarketplaces();
  assert.deepEqual(listed.map((m) => m.name), [...before.map((m) => m.name), 'qa-f41-ts']);
  const one = await client.getCatalog('qa-f41-ts');
  assert.deepEqual(one.marketplaces.map((m) => m.name), ['qa-f41-ts']);
  assert.deepEqual(one.entries.map((e) => [e.kind, e.name, e.runs_code]),
    [['plugin', 'qa-f41-ts-plugin', true], ['skill', 'qa-f41-ts-skill', false]]);
  const all = await client.getCatalog();
  assert.equal(all.marketplaces.length, listed.length);
  assert.ok(all.entries.some((e) => e.id === 'skill:qa-f41-ts-skill@qa-f41-ts'));
  await assert.rejects(client.installEntry('qa-f41-ts', { kind: 'plugin', name: 'qa-f41-ts-plugin' }),
    (err) => err.name === 'HttpError' && err.status === 403
      && err.detail === "'qa-f41-ts-plugin' runs code; trust marketplace 'qa-f41-ts' to install it");
  const skill = await client.installEntry('qa-f41-ts', { kind: 'skill', name: 'qa-f41-ts-skill' });
  assert.equal(skill.kind, 'skill');
  assert.equal(skill.skill.name, 'qa-f41-ts-skill');
  const trusted = await client.updateMarketplace('qa-f41-ts', { trusted: true });
  assert.equal(trusted.trusted, true);
  const plugin = await client.installEntry('qa-f41-ts', { kind: 'plugin', name: 'qa-f41-ts-plugin' });
  assert.equal(plugin.plugin.name, 'qa-f41-ts-plugin');
  const refreshed = await client.refreshMarketplace('qa-f41-ts');
  assert.equal(refreshed.name, 'qa-f41-ts');
  assert.ok(refreshed.last_refreshed_at > added.last_refreshed_at);
  assert.equal(await client.removeMarketplace('qa-f41-ts'), undefined);
  await assert.rejects(client.refreshMarketplace('qa-f41-ts'),
    (err) => err.name === 'HttpError' && err.status === 404 && err.detail === "No marketplace named 'qa-f41-ts'");
  await assert.rejects(client.updateMarketplace('openhands-extensions', { trusted: false }),
    (err) => err.name === 'HttpError' && err.status === 403);
  await assert.rejects(client.addMarketplace({ source, name: 'openhands-extensions' }),
    (err) => err.name === 'HttpError' && err.status === 409);
  console.log('QA_F41_TS_OK');
  JS
  test -f clients/typescript/dist/clients.js || (cd clients/typescript && npm ci && npm run build)
  control-agent-server exec --env QA_F41_TS_SOURCE="$TSM" --timeout 180 --expect-output QA_F41_TS_OK --save F41.ts-client/program -- node "$TSF"
  control-agent-server api GET /api/marketplaces --expect 200 --check . not-contains '"name": "qa-f41-ts"'
  control-agent-server api GET /api/plugins/installed/qa-f41-ts-plugin --expect 200 --check source eq "$TSM/plugins/qa-f41-ts-plugin"
  control-agent-server api DELETE /api/plugins/installed/qa-f41-ts-plugin --expect 200
  control-agent-server api DELETE /api/skills/installed/qa-f41-ts-skill --expect 200
  ```
  The program prints `QA_F41_TS_OK`: the add, both list views and both
  catalog forms agree, the untrusted plugin is a 403 `HttpError` with the
  server's detail, the skill installs, trust lets the plugin install,
  refresh and remove answer as REST does, and the refusals carry 404, 403
  and 409. The server no longer lists `qa-f41-ts` and the plugin installed
  through the client is in the store (from the marketplace's folder).

- **Default marketplace switch (`F41.default-switch`).** Drops the run's
  `--env` overrides; the last bullet of the family.
  ```sh
  control-agent-server restart --reset-config
  control-agent-server api GET /api/marketplaces --expect 200 --check 0.name eq openhands-extensions \
    --check 0.source eq https://github.com/OpenHands/extensions --check 0.ref eq main --check 0.is_default eq true \
    --check 0.resolved_ref eq null --check . not-contains '"name": "qa-f41-ops"' --save F41.default-switch/public
  control-agent-server restart --env OH_PUBLIC_CATALOG_ENABLED=false
  control-agent-server api GET /api/marketplaces --expect 200 --check . not-contains '"name": "openhands-extensions"' \
    --check 0.scope eq personal --save F41.default-switch/off
  ```
  Without `EXTENSIONS_PATH` the default is the public repository at `main`,
  listed without being fetched (`resolved_ref` null), and the operator
  entry is gone with its variable; with the public catalog switched off the
  list starts with the personal marketplaces.

## Gotchas

- Agent Canvas does not call these routes yet and pins an Agent Server
  release that predates them; the Canvas side is OpenHands/OpenHands#20199
  (add marketplaces from other repositories) and #20198 (one Marketplace for
  the whole catalog), under OpenHands/OpenHands#20050. The default
  marketplace lists `mcp`, `app` and `automation` entries only once the
  extensions repository declares its `catalogs` (OpenHands/extensions#1029);
  until then it lists skills and plugins.

- `EXTENSIONS_PATH` and `OH_REGISTERED_MARKETPLACES` are read by the server
  process, so the family sets them with `restart --env` once the fixture
  paths exist; `OH_PUBLIC_CATALOG_ENABLED` is read per request but also
  needs a restart to change from outside. Without `EXTENSIONS_PATH`, the
  combined catalog (`GET /api/marketplaces/catalog` with no query) clones
  the public extensions repository, which needs network and takes seconds;
  the list does not fetch.
- Catalogs are cached in memory per marketplace name until a refresh, a
  remove (and re-add) or a restart; a PATCH does not fetch again, and a
  source whose fetch failed is retried after one minute. `resolved_ref`, `last_refreshed_at` and `error_count`
  come from that cache, so right after a restart they read `null`/`0` until
  the catalog is fetched again.
- `trusted` only gates installs and auto-load: an untrusted marketplace's
  plugins are listed and browsable. A local command is code whatever the
  entry says: an MCP install whose `mcp_server` has a `command` is 403 from
  an untrusted marketplace even for a hosted entry.
- A marketplace's skill entries come from its manifest's plugin and skill
  lists: a plugin entry is `kind: plugin` only when its folder carries
  hooks or MCP servers (or it lives under `./plugins/`), otherwise it is a
  skill. Public skills from the default marketplace read `installed`
  because every conversation loads them.
- Auto-load applies only to conversations launched from an agent profile
  (`agent_profile_id`): the server adds the trusted, token-free personal
  marketplaces with `auto_load` to the resolved `agent_context`. A
  conversation started from `agent_settings` or an inline `agent` gets
  whatever the client sends. Instance marketplaces are never added (public
  skills already come from the default).
- Installs from a marketplace that needs a token (`token_secret`) are 422
  except MCP servers; driving a private repository needs a real token and
  is not mapped here.
- Removing a marketplace leaves everything installed from it; uninstall
  through F25, F26, F28 or `DELETE /api/settings/mcp/{key}` (F19).
