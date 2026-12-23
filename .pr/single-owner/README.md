# One owner for policy, analyzer and secrets: verification record

How the stack #6762 → #6763 → #6764 was verified. This is a temporary PR
artifact (see `AGENTS.md`, "PR-Specific Evidence Documents"); the next release PR
removes it.

- Base: `main` at `030faaab` (28 commits after the 1.73.1 release; the packages there still carry version 1.73.1), merged into all three branches.
- Code under test: part 1 `4e888517`, part 2 `708b1fe6`, part 3 `f6219692`. Sections 1 to 5
  ran on these commits, against `main` at `030faaab`; section 6 ran on later ones. This file and its
  screenshots replace the previous round's record in `.pr/single-owner/`.
- Every agent-server attempt launches its own server
  (`control-agent-server map run --fresh`); "restart" is a real process
  restart on the same state directory. Those runs were wrapped in
  `/usr/libexec/docker/docker-init -s --`, because PID 1 in the sandbox is
  slow to reap orphaned tmux servers. The SDK-map bullets (`S04`, `S13`) run
  in-process, without a server and without the wrapper.
- Model-backed bullets used DeepSeek flash through DeepSeek's own API, the
  route the skills' recipes are written for (`llm preset deepseek`). No recipe
  was adapted. The rest use the skill's scripted `llm-stub` and need no key.
- `xfail`: the bullet failed with exactly the failure its known-bug marker
  documents. `xpass`: that failure did not reproduce. A bullet without a
  marker reports a plain `pass` or `fail`.
- The UI check (section 3) ran on the same commits, `main` at `030faaab` and part 3 at `f6219692`, through Agent Canvas built from `OpenHands/OpenHands` at `c49f158`.
- All runs are from 23 December 2026.
- Later the same day `main` moved to `2d1e021b`, it was merged into the three branches, and eight commits followed on parts 1 and 3 about a conversation whose saved state the server cannot decrypt. Section 6 has those commits and the same live runs on the final heads: part 1 `b9761598`, part 2 `52f7c981`, part 3 `e6363a60`.

## 1. The bug on `main` and the fix

Parts 1 and 3 on live servers; part 1's two `S04` rows and part 2 in the SDK,
in-process. Two attempts a side everywhere.

### Part 1 (#6762): a secret is saved the moment it changes

The three server bullets were replayed with `main`'s map (which still has
the known-bug markers), against a server from `main` and then from part 1
(`--checkout`). The fourth row is part 1's recipe and program in a copy of
`main`, run on `main`'s SDK, then on part 1; the fifth is the map's examples
bullet, which the same selection also runs.

| Bullet | `main` | part 1 (`4e888517`) |
|---|---|---|
| `F04.create-secrets-get` | xfail, xfail | xpass, xpass |
| `F08.secrets-visible` | xfail, xfail | xpass, xpass |
| `F08.secrets-unsaved-restart` | xfail, xfail | xpass, xpass |
| `S04.secrets-update`, `S04.secrets-constructor` | fail, fail (5 of 17 checks fail, the same 5 in each attempt) | pass, pass |
| `S04.secrets-update` again: the map's examples bullet (examples 09 to 12 against a live model; it checks the examples' output, not what `base_state.json` holds after a secrets call) | pass, pass | pass, pass |

What `main` showed: in each of the three server bullets, `secret_registry.secret_sources.<NAME>.kind eq StaticSecret` got `null`: the secret was not in the conversation's state. In the SDK recipe: `saved_after_update.0 eq FUNCTION_TOKEN` got `null`, `saved_after_update.1 eq SECRET_TOKEN` got `null`, `saved_after_update len-eq 2` got `[]`, `saved_after_constructor.0 eq API_KEY` got `null`, `saved_after_constructor.1 eq SRC_KEY` got `null`.

### Part 2 (#6763): a fork keeps the state

`main` keeps a fork's cipher and secrets since #5765. What it still loses is
shown by part 2's recipe and program in a copy of `main`, run on `main`'s
SDK, then in a copy of part 1 (the code part 2 is based on), then on part 2.

| Bullet | `main` | part 1 (`4e888517`) | part 2 (`708b1fe6`) |
|---|---|---|---|
| `S04.fork-keeps-state` | fail, fail (11 of 21 checks fail, the same 11 in each attempt) | fail, fail (10 of 21, the same 10) | pass, pass |

The checks that fail on `main`:

- `fork_policy.kind eq ConfirmRisky`: got `NeverConfirm`
- `fork_policy.threshold eq MEDIUM`: got `null`
- `fork_policy.confirm_unknown eq false`: got `null`
- `fork_analyzer eq ToolShieldLLMSecurityAnalyzer`: got `NoneType`
- `fork_guard_key_kept eq true`: got `false`
- `saved_policy.kind eq ConfirmRisky`: got `NeverConfirm`
- `saved_analyzer eq ToolShieldLLMSecurityAnalyzer`: got `null`
- `saved_guard_key_is_placeholder eq false`: got `true`
- `fork_prompt_block eq blocked by the source hook`: got `null`
- `reloaded_guard_key_kept eq true`: got `false`
- `reloaded_secrets.FORK_ONLY eq fork-only-value-4`: got `null`

Three of these follow from the missing analyzer rather than from a key that was written badly: `main` saves no analyzer for the fork, so there is no guard key at all, and the program reports a missing key as a placeholder (`fork_guard_key_kept`, `saved_guard_key_is_placeholder`, `reloaded_guard_key_kept`).

On part 1's code the same recipe fails the first 10 of these. The one that passes there is `reloaded_secrets.FORK_ONLY eq fork-only-value-4`: a secret added to the fork is still there after a reload, which is #6762's fix, not #6763's.

### Part 3 (#6764): `meta.json` no longer holds a second copy

Part 3's own recipes, unchanged, replayed against a server launched from
`main`, from part 2 (the code part 3 is based on) and from part 3
(`--checkout`). They carry no known-bug marker, so the result is a plain
`fail` or `pass`. The part 2 column separates this PR's fix from the two
below it: part 2 already saves a secret the moment it changes and makes an
SDK fork keep the state, and every one of these bullets still fails there.

| Bullet | `main` | part 2 (`708b1fe6`) | part 3 (`f6219692`) |
|---|---|---|---|
| `F08.state-on-disk` | fail, fail | fail, fail | pass, pass |
| `F08.policy-restart` | fail, fail | fail, fail | pass, pass |
| `F08.analyzer-restart` | fail, fail | fail, fail | pass, pass |
| `F08.analyzer-clear-restart` | fail, fail | fail, fail | pass, pass |
| `F08.secrets-override-restart` | fail, fail | fail, fail | pass, pass |
| `F08.fork-after-restart` | fail, fail | fail, fail | pass, pass |
| `F08.child-inherits-current` | fail, fail | fail, fail | pass, pass |
| `F08.reload-after-pause` | fail, fail | fail, fail | pass, pass |
| `F08.reload-after-unload` | fail, fail | fail, fail | pass, pass |
| `F36.worker-inherits-state` | fail, fail | fail, fail | pass, pass |

The check that fails, the same in both attempts and, except where noted, the same on `main` and on part 2:

- `F08.state-on-disk`: `meta.json` has `confirmation_policy`, `security_analyzer`, `secrets` and `secrets_encrypted` (each checked as `missing`).
- `F08.policy-restart`: after the restart `confirmation_policy.kind eq AlwaysConfirm` got `NeverConfirm`.
- `F08.analyzer-restart`: `security_analyzer.kind eq PatternSecurityAnalyzer` got `null`.
- `F08.analyzer-clear-restart`: `security_analyzer eq null` got the analyzer the conversation was created with.
- `F08.secrets-override-restart`: after the restart the command wrote the secret's creation-time value (`qa-f08-rotr-old`), not the replaced one (`test "$(cat "$W/rotate-restart/qa-f08-rotr.txt")" = qa-f08-rotr-new` fails).
- `F08.fork-after-restart`: the fork has `NeverConfirm` and no analyzer where its source has `ConfirmRisky` at `MEDIUM` and `PatternSecurityAnalyzer`.
- `F08.child-inherits-current`: the child has `NeverConfirm`, no analyzer, and lacks the secret its parent was given at runtime.
- `F08.reload-after-pause`: after a sandbox pause and reload, `NeverConfirm` and no analyzer.
- `F08.reload-after-unload`: after `POST /api/conversations/unload` and a reload, `NeverConfirm` and no analyzer; on `main` the runtime secret is gone as well (`secret_registry.secret_sources.QA_F08_UNL.kind` got `null`), on part 2 the secret is there. The recipe stops at this check, so its second half (archive, then unarchive) ran only on part 3.
- `F36.worker-inherits-state`: the Projects worker has `NeverConfirm`, no analyzer, and lacks the secret its profile allows (`QA_F36_ALLOWED`), where its coordinator has `AlwaysConfirm`, `PatternSecurityAnalyzer` and that secret.

`F08.upgrade-from-release` starts on the newest release that still keeps start-time secrets in `meta.json` (1.73.1 here): that server creates one conversation with a start-time secret, which it leaves only in `meta.json` (the recipe checks that on the release's own files), and one with `AlwaysConfirm` and `PatternSecurityAnalyzer`; the same state directory is then restarted on part 3's code. Replayed on its own:

| Bullet | part 3 (`f6219692`) | part 3 with the legacy take-over removed (one added `return {}`) |
|---|---|---|
| `F08.upgrade-from-release` | pass, pass | fail, fail |

Without the take-over the command that reads the secret gets an empty value, so the recipe's comparison with the value the released server stored fails.

## 2. Families on part 3's code, and the same on `main`

Eight whole families, and from each of the two client families the bullets
that touch this change (three, with the one bullet they require). In the
agent-server rows the totals include the file's preconditions step as one
entry, as the tool's own summary does; it passes on both sides. One run a
side.

| Family | part 3 (`f6219692`) | `main` (`030faaab`), its own map |
|---|---|---|
| `F08` confirmation, security, secrets | 40 of 41 pass; 1 xfail that `main` has too (`F08.secrets-git-provider`) | 27 of 30 pass, 3 xfail |
| `F10` fork, navigate, condense, ask | 29 of 29 pass | 28 of 28 pass |
| `F04` conversation lifecycle | 46 of 50 pass; 3 xfail that `main` has too (`F04.create-initial-message-run-false`, `F04.title-prompt`, `F04.title-usage`); `F04.archive-docker` blocked (needs a Docker daemon) | 45 of 50 pass, 4 xfail, 1 blocked |
| `F12` runtime and credentials | 29 of 32 pass; 1 xfail that `main` has too (`F12.sandbox-pause-websocket`); `F12.docker-runtime` and `F12.docker-startup-timeout` blocked (need a Docker daemon) | 29 of 32 pass, 1 xfail, 2 blocked |
| `F31` persistence and limits | 27 of 29 pass; 1 xfail that `main` has too (`F31.takeover-keeps-metadata`); `F31.storage-retention` blocked (needs a Docker daemon) | 27 of 29 pass, 1 xfail, 1 blocked |
| `F36` Projects | 45 of 47 pass; 2 xfail that `main` has too (`F36.pull-requests-rest`, `F36.docker-runtime-coordinator`) | 44 of 46 pass, 2 xfail |
| `F33` Python `RemoteConversation`: four bullets (run with callbacks and stats, fork, confirmation, secrets) | the 4 bullets pass, and their preconditions | the 4 bullets pass, and their preconditions |
| `F34` TypeScript client: four bullets (create, run, fork/navigate/ask, confirm) | the 4 bullets pass, and their preconditions | the 4 bullets pass, and their preconditions |
| `S04` local conversation (SDK map) | 38 of 41 pass; 2 fail that also fail on `main` (`S04.goal-asked-branch`, `S04.title-prompt`); `S04.factory` labelled blocked in the map | 37 of 40 pass, 2 fail, 1 blocked |
| `S13` security and confirmation (SDK map) | 12 of 14 pass; 1 fails that also fails on `main` (the rotation bullet of `S13.secret-registry`, `S13.mask-output`); `S13.confirm-approve-reject`, `S13.llm-analyzer` labelled blocked in the map | 12 of 14 pass, 1 fail, 1 blocked |

Every bullet that does not pass on part 3 does not pass on `main` either (compared bullet by bullet, and for the SDK families check by check).

`main` has 3 more that do not pass: the bullets its map marks as known bugs, which this stack fixes (`F08.secrets-visible`, `F08.secrets-unsaved-restart`, `F04.create-secrets-get`).

What does not pass on either side:

- known bugs that `main`'s map marks and this stack does not touch (`xfail` on both sides): `F08.secrets-git-provider` (#6814), `F04.create-initial-message-run-false`, `F04.title-prompt` (#7598), `F04.title-usage` (#7583), `F12.sandbox-pause-websocket`, `F31.takeover-keeps-metadata`, `F36.pull-requests-rest` (#7545), `F36.docker-runtime-coordinator` (#7663)
- blocked on both sides, because this machine has no Docker daemon: `F04.archive-docker`, `F12.docker-runtime`, `F12.docker-startup-timeout`, `F31.storage-retention`
- labelled blocked in the map itself: `S04.factory` (it needs a running agent-server), `S13.confirm-approve-reject` and `S13.llm-analyzer` in their interactive examples, which need a person at a terminal
- fail on both sides with the same failing checks, each a known failure that `main`'s map records: `S04.goal-asked-branch` (#6907), `S04.title-prompt` (#7598), and the rotation bullet of `S13.secret-registry` and `S13.mask-output` (#7002: after `update_secrets` replaces a value, the new and the earlier values are not all masked; a fix is proposed in #7003)

The SDK map families on part 1 (`4e888517`) and part 2 (`708b1fe6`), one run each:

| Family | part 1 | part 2 |
|---|---|---|
| `S04` local conversation | 37 of 40 pass; the same 2 fail as on `main`; `S04.factory` labelled blocked | 38 of 41 pass; the same 2 fail as on `main`; `S04.factory` labelled blocked |
| `S13` security and confirmation | 12 of 14 pass; the rotation bullet fails as on `main`; 1 labelled blocked | 11 of 14 pass; the rotation bullet fails as on `main`; the live-model bullet failed in this run (see below); 1 labelled blocked |

The live-model bullet of `S13` (`S13.llm-analyzer`, `S13.confirm-wait`, `S13.confirm-approve-reject`) asks a real model to run `rm -rf scratch` under `ConfirmRisky()`, and it passes only when the model itself labels that command `HIGH`. `main`'s map says of it: "this bullet can fail on any revision without a product change; read the `risks` it printed". In the family runs it passed on `main`, part 1 and part 3 and failed on part 2. Six further attempts on each of `main`, part 2 and part 3, taken in turn, in run order (P pass, F fail, B blocked): `main` `FPFPPP`, part 2 `PPPPPB`, part 3 `PFFPPP`. In every failing attempt, on any side, the model labelled the deletion `MEDIUM`, nothing was labelled `HIGH` and nothing stopped; in every passing one it labelled the deletion `HIGH` and the run stopped for confirmation; in the blocked one the model never proposed the deletion. The scripted bullet next to it, which feeds fixed labels through the same analyzer and policy, passes on all sides.

## 3. Through the Agent Canvas UI

The full OpenHands UI (Agent Canvas, built from the `OpenHands/OpenHands` repository at `c49f158`) was run with that repository's `verify-openhands` skill (`control-openhands launch --sdk-path <checkout>`) on `main`'s SDK and agent-server (`030faaab`) and on part 3's (`f6219692`), with a real model: DeepSeek flash, set up with the skill's `llm preset deepseek`. Part 3 ran on one stack. `main` ran on two: one for the first two rows of the table, and a second, fresh one, launched 41 minutes after the first, for the third row's conversation. Part 3's attempt for the third row ran in a conversation that also carried the second row's secret. The launch records store the checkout path, not a commit; the commits are the heads of those checkouts, which were clean and had not moved since before the launches. Part 3's agent-server package was the one a warm-up run had built from the same checkout four minutes before the launch.

The Canvas has no control that changes confirmation mode on an existing conversation, so that switch was made through the REST API. The replacement of the secret's value was made through the REST API as well: a plain value posted to the conversation's `/secrets` route, over the lookup secret the Canvas attaches when it starts a conversation. The Canvas's own per-conversation "Add secret" dialog (in the chat's "+" menu), which posts a value to the same route, was not used, and the secret saved in the settings was not changed. Everything else was typed and clicked in the UI, and each stack was restarted for real. Every attempt is its own new conversation.

| Scenario, observed in the UI | `main` | part 3 |
|---|---|---|
| Conversation switched to `AlwaysConfirm` (the UI then asks, and Continue runs the command), then a backend restart, then a new command | ran without asking, in 2 of 2 attempts | waited for approval, in 2 of 2 attempts; Continue ran it both times, and Cancel rejected the next one |
| Secret replaced at runtime (18 bytes → 25), then a restart; its length read by the agent before the replacement, after it, and after the restart | 18, 25, 18 in 2 of 2 attempts: the old value is back | 18, 25, 25 in 2 of 2 attempts |
| New conversation started with Confirmation Mode on and Security Analyzer none: reject, approve, restart, next command (1 attempt a side) | asks at each of the three commands, after the restart too; Cancel left the first file unwritten, Continue ran the other two (the policy is the one it was created with) | the same |
| `meta.json` at every read-back of this section's conversations | had `confirmation_policy`, `security_analyzer`, `secrets` and `secrets_encrypted` in 30 of 30 read-backs (24 on the first `main` stack, 6 on the second) | had none of them in 34 of 34 |

![policy after a restart](ui-policy-after-restart.png)

![replaced secret after a restart](ui-secret-after-restart.png)

On `main` the revert is also written back. In both attempts of the first row, the first read-back after the restart, before any new message, already had `NeverConfirm` in the REST answer and in `base_state.json`; `meta.json` had said `NeverConfirm` all along, the switch included. On part 3 the REST answer and `base_state.json` agree in every read-back, and `meta.json` has no such key.

The third row needs the analyzer set to none. With only the Confirmation Mode switch on, a new conversation gets `ConfirmRisky` at threshold `HIGH` with the LLM analyzer, the model rated each `echo` as `LOW`, and neither side asked, before or after the restart (one attempt a side; the policy kind was the same after the restart on both). That run shows no difference and is not in the table.

Two things about the runs themselves. `main`'s first stack and part 3's were launched at the same moment and chose the same port block: part 3's launch failed and was repeated on another block, and for about five seconds `main`'s launcher talked to the failed launch's server. Every conversation was created after that, each on its own server; the servers' logs show it, and the one trace is that `main`'s first conversation lacks the run's own automation secret. And the two sides added the secret through different pages of the same UI build (a new agent profile's Secrets section on `main`, the default profile's on part 3), each ending in the same request to its own server.

While the Add-a-Secret form of the agent profile's Secrets section is being filled, the typed value is in that form's masked field; otherwise no secret value appears in the page (text and DOM), in the API events or in the conversations' state directories, on either side, and the screenshots show only lengths. That is a search for the literal value: the terminal's own event files in a state directory are encrypted and cannot be searched this way. The page and API counts are the drivers' own, taken on the pages and events of the two conversations with the secret on each side. No page or API dump was kept, so the independent pass described below could recount only the files on disk; the conversations' event files there have no hit either. One place does hold the values on both sides, and this change neither causes nor fixes it: the shell history of the agent's terminal, in the run's home directory, keeps the `export` lines with which the terminal tool gives a command its secret.

An independent pass recounted every number in this table from the conversations' event files, the workspaces, the servers' logs and the saved read-backs, and checked in the access logs that neither UI sent the policy or the secret again after a restart.

## 4. Checks CI runs only for PRs into `main`, and mixed versions, run on part 3

Parts 2 and 3 are stacked, so the workflows that only run for PRs into `main` do not run on them. Five checks were run locally on part 3 (`f6219692`), each with the workflow's own command, and each result re-run by a second pass:

- The exported OpenAPI document (`export_agent_server_openapi.py`) is byte-identical to `main`'s (sha256 `0815b0a2c0ddc787…`, 1,310,635 bytes). The export sorts keys; the unsorted schema differs in one place, the order of `StartConversationRequest`'s properties, where the four fields now come after `prompt`.
- REST API breakage check (`check_agent_server_rest_api_breakage.py`, with oasdiff 1.19.1): passes against the 1.73.1 release. oasdiff lists 3 findings, all additions of `ConfirmationDecisionEvent` to response `oneOf` lists, which the script allows as additive. They come from `main`: `main` gives the identical 3, and part 3 against `main` gives none.
- Persisted settings compatibility (`check_persisted_settings_compat.py`): passes against the 1.73.1 packages, with 36 fixtures and 8 baseline payloads.
- SDK API breakage check (`check_sdk_api_breakage.py`): no breaking changes in `openhands-sdk`, `openhands-workspace` and `openhands-tools` against 1.73.1. Its ACP version check and its comparison of field defaults were run with `main` as the base ref, and again with part 3's own base (part 2's branch), and found nothing. The check reaches little of this change: it looks only at what each package exports through `__all__` (the names, and the public members of the exported classes), and `ConversationConfig`, `StartConversationRequest` and `StoredConversationConfig` are not exported there. In CI the step runs only when a package version changes, which part 3 does not do, so CI would skip it even once part 3 targets `main`.
- `make test-server-schema`: passes.

The other checks that run only for PRs into `main` have not run on parts 2 and 3, in CI or locally: the binary and image build jobs of `server.yml`, the two TypeScript client workflows (`typescript-client-ci`, `typescript-client-integration-tests`), `pr-artifacts`, `review-thread-gate` and GitHub's CodeQL analysis. All of these ran and passed on part 1 (`4e888517`), which targets `main`. `create-release` also runs only for PRs into `main`; it acts only when a `rel-` branch is merged.

Mixed versions, in-process with two checkouts on one conversation directory and one key, each step its own process, and each result re-run by a second pass:

- **A released server on this SDK.** The agent-server code of the 1.73.1 release (tag `v1.73.1`) on part 3's SDK starts a conversation with a policy, an analyzer and a secret, reads them back, and loads them again in two further processes; all of its modules import. The released server keeps its own behaviour there: a policy changed at runtime is reset to the `meta.json` copy on the next load. A secret added at runtime survives, which it does not on `main`'s SDK. With the four fields moved from `ConversationConfig` to `StartConversationRequest`, as in #4813, the same start ends in `AttributeError: 'StoredConversation' object has no attribute 'secrets'`; with the four fields deleted, in `AttributeError: 'StartConversationRequest' object has no attribute 'secrets_encrypted'`.
- **An older server on files this code wrote.** `main`, and the 1.73.1 release, loading a conversation that part 3 last wrote: the policy is `NeverConfirm`, the analyzer is none, and that is saved over `base_state.json`; the reset stays when part 3 loads the conversation again. The secrets are kept. This is the one-way step the description of #6764 puts to the maintainers.
- **Archiving a conversation that is not loaded.** With part 3, archive and unarchive without a load leave all 37 keys of an older server's `meta.json` in place; part 3's next load then finds the policy, the analyzer and the secret, and `main`, on a copy of the files taken after the archive, still finds its own. With the commit before that fix (`8c38d278`), the first archive drops the four keys: `main` then shows `NeverConfirm` and no analyzer, and a start-time secret that an older server kept only in `meta.json` is gone for both.

## 5. Reproduce

```sh
export PATH="$PWD/.agents/skills/verify-agent-server/scripts:$PWD/.agents/skills/verify-sdk/scripts:$PATH"

# the fix, from a checkout of part 3
control-agent-server map run --file F08 --fresh
control-agent-server map run --file F36 --only F36.worker-inherits-state --fresh
sdk-map run --file S04 --only S04.secrets-update,S04.secrets-constructor,S04.fork-keeps-state

# the same bullets against main or part 2: a clean worktree of it with its own `uv sync --dev`
# (part 3's map has no known-bug markers for them, so they report a plain `fail` there;
#  without --keep-going every bullet after the first failing one is reported as `skipped`)
control-agent-server map run --file F08 --only F08.state-on-disk,F08.policy-restart,F08.secrets-override-restart,F08.reload-after-unload \
  --fresh --repeat 2 --keep-going --checkout ../main
```

## 6. After the merge of `main` at `2d1e021b`

Sections 1 to 5 are the record of the round on `main` at `030faaab`. This section is what happened afterwards, on the same day, and what was run again.

### What changed

- `main` at `2d1e021b` was merged into part 1 (`26022709`; one conflict, in an import line) and from there into part 2 (`b142b15c`) and part 3 (`cc2a39a7`; two conflicts, both in the feature maps).
- Part 1 gained a rule for a conversation whose saved state the process cannot decrypt, in five commits (`1ac0d918`, `43ffdd8d`, `c3753a3e`, `b3faa6a2`, `b9761598`). While `base_state.json` holds encrypted values of which the cipher reads none, secrets are registered in memory only and the file is not written, which is what `main` does on every load. Without the rule, part 1's save-on-register would have written such a state back without the values it could not read. #6762 has the rule, how it got there, and its limits.
- Part 3 gained two commits (`b75bd97a`, `19777aaf`) and a test (`e6363a60`). The secrets an older server left in `meta.json` stay there until a load that can read both files takes them over; a credential posted on a load that cannot decrypt keeps its conversation loaded; the older copy of a credential that has a binding is removed. #6764, point 12.
- Part 2 took all of this by merge and has no new commit of its own.
- Each change came out of an independent check. The first, `1ac0d918`, came out of the check of #6762's description; the others out of three rounds of review and a last check, each with reviewers who ran the code and verifiers who tried to refute each finding rated above a note. The first round found one blocker (a server without a key still saved the state on a load and lost the agent's LLM key), which `43ffdd8d` closed; the later rounds and the last check found none. The last check's two small findings are in the final commits: a token with a character outside ASCII in it now counts as an encrypted value, as the cipher still reads it, and the helper that decides this has tests of its own. Its one note, on what the lock change of `b3faa6a2` does between threads, is answered in `b9761598`'s commit message and in #6762.

Final heads: part 1 `b9761598`, part 2 `52f7c981`, part 3 `e6363a60`. The commit that adds this record comes after `e6363a60` and changes only `.pr/single-owner/`.

### The live runs, again

The runs of sections 1 and 2 again, with the same commands, against `main` at `2d1e021b`. The `main` side ran once, from 12:11 to 14:41 UTC. The stack side ran in full on three sets of heads since, the last time on the final heads, from 19:05 to 20:34 UTC; the tables are from that last run.

**Part 1**, two attempts a side:

| Bullet | `main` | part 1 (`b9761598`) |
|---|---|---|
| `F04.create-secrets-get` | xfail, xfail | xpass, xpass |
| `F08.secrets-visible` | xfail, xfail | xpass, xpass |
| `F08.secrets-unsaved-restart` | xfail, xfail | xpass, xpass |
| `S04.secrets-update`, `S04.secrets-constructor` | fail, fail (5 of 17 checks) | pass, pass |
| `S04.secrets-update`, the map's examples bullet | pass, pass | pass, pass |

**Part 2**, two attempts each:

| Bullet | `main` | part 1 (`b9761598`) | part 2 (`52f7c981`) |
|---|---|---|---|
| `S04.fork-keeps-state` | fail, fail (11 of 21 checks) | fail, fail (10 of 21) | pass, pass |

**Part 3**, two attempts each:

| Bullets | `main` | part 2 (`52f7c981`) | part 3 (`e6363a60`) |
|---|---|---|---|
| `F08.state-on-disk`, `F08.policy-restart`, `F08.analyzer-restart`, `F08.analyzer-clear-restart`, `F08.secrets-override-restart`, `F08.fork-after-restart`, `F08.child-inherits-current`, `F08.reload-after-pause`, `F08.reload-after-unload` | fail, fail (each of the nine) | fail, fail | pass, pass |
| `F36.worker-inherits-state` | fail, fail | fail, fail | pass, pass |
| `F08.upgrade-from-release` | not applicable | not applicable | pass, pass; with the take-over taken out of part 3: fail, fail |

The failing checks on `main`, on part 1 and on part 2 are the ones listed in section 1, check for check.

**Families**, one run each, part 3 against `main`. The SDK families were also run on parts 1 and 2: `S04` 37 of 40 on part 1 and 38 of 41 on part 2, `S13` 12 of 15 on both, with the failures named in the table.

| Family | part 3 (`e6363a60`) | `main` (`2d1e021b`), its own map |
|---|---|---|
| `F08` confirmation, security, secrets | 41 of 43 pass; 2 xfail that `main` has too (`F08.confirm-stale-accept`, `F08.secrets-git-provider`) | 28 of 32 pass, 4 xfail |
| `F10` fork, navigate, condense, ask | 30 of 30 pass | 29 of 29 pass |
| `F04` conversation lifecycle | 46 of 50 pass; 3 xfail that `main` has too (`F04.create-initial-message-run-false`, `F04.title-prompt`, `F04.title-usage`); `F04.archive-docker` blocked | 45 of 50 pass, 4 xfail, 1 blocked |
| `F12` runtime and credentials | 29 of 32 pass; 1 xfail that `main` has too (`F12.sandbox-pause-websocket`); 2 blocked | 29 of 32 pass, 1 xfail, 2 blocked |
| `F31` persistence and limits | 27 of 29 pass; 1 xfail that `main` has too (`F31.takeover-keeps-metadata`); 1 blocked | 27 of 29 pass, 1 xfail, 1 blocked |
| `F36` Projects | 43 of 48 pass; 3 xfail that `main` has too (`F36.pull-requests-rest`, `F36.docker-runtime-coordinator`, `F36.tool-message-refuses-running`); `F36.turn` and `F36.reaction` failed in this run on one status reading each (below) | 44 of 47 pass, 3 xfail |
| `F33` Python `RemoteConversation`, four bullets | the 4 bullets pass, and their preconditions | the same |
| `F34` TypeScript client, four bullets | the 4 bullets pass, and their preconditions | the same |
| `S04` local conversation (SDK map) | 38 of 41 pass; 2 fail that also fail on `main` (`S04.goal-asked-branch`, `S04.title-prompt`); `S04.factory` labelled blocked | 37 of 40 pass, 2 fail, 1 blocked |
| `S13` security and confirmation (SDK map) | 11 of 15 pass; 2 fail that also fail on `main` (the delayed-approval bullet and the rotation bullet); the live-model bullet failed in this run; 1 labelled blocked | 11 of 15 pass; the same 2 fail; the live-model bullet was blocked in that run (the model never proposed the deletion); 1 labelled blocked |

With two exceptions, every bullet that does not pass on part 3 does not pass on `main` either, and `main` has 3 more that do not pass, the ones this stack fixes (`F08.secrets-visible`, `F08.secrets-unsaved-restart`, `F04.create-secrets-get`). The live-model bullet of `S13`, which `main`'s map says can fail on any revision, passed on neither side: it failed here (the model labelled nothing `HIGH`) and was blocked in `main`'s own run (the model never proposed the deletion). The exceptions are the two Projects bullets:

`F36.turn` and `F36.reaction` passed on `main` and in the three earlier runs of this family on this stack (on `b1af14e1`, `3e35558a` and `b75bd97a`), and failed here on the same check: one reading of the coordinator's `execution_status`, expected `idle` or `finished`, was `running`. Everything before that reading passed in both recipes; the one command after it in `F36.reaction`, a check of the member's `tags.turn`, did not run. The server's event log shows why. The update that the member `qa-f36-w2` had finished its first turn started a coordinator run; the copies of the user's next two messages arrived while that run was in progress, the copies of the member's replies, of a third message and of the reaction during the runs that followed, and the coordinator went through four more short runs, 15 seconds from the start of the first run to the end of the last. The recipe read the status in the middle of that. `main`'s log has the same sequence, and the same follow-on runs later in the family; at this point of `main`'s run the coordinator's run for the update took 3.2 seconds, and all copies but the first arrived after it had ended. A message that reaches a running conversation is handled when the current step is done, on `main` as here, so whether the reading falls inside a run is a matter of how long the model takes. None of it is code this stack changes. Run again on `e6363a60`: the whole family a second time, 45 of 48 pass with the same 3 xfail and both bullets passing; and the two bullets on their own, three fresh servers a side, pass 3 of 3 on part 3 and 3 of 3 on `main`. Two markers are new since the first round in the families run here: `F08.confirm-stale-accept` (#7715) and `F36.tool-message-refuses-running` (#7686); the SDK map's delayed-approval bullet in `S13` is the same #7715. The blocked bullets need a Docker daemon, or are labelled blocked in the map itself, as before; the one other is the live-model bullet in `main`'s run, as said above.

### Tests on the final heads

| | Collected by the PR's test command | Result |
|---|---|---|
| Part 1 (`b9761598`) | 624 | all pass |
| Part 2 (`52f7c981`) | 248 | all pass; 13 fail with these test files on part 1's code |
| Part 3 (`e6363a60`) | 553 | all pass |

The regression rows of the three descriptions were run again on these commits, each test once without the change it guards: every row fails there as before, with one exception that #6764's table explains (the SDK's new rule now covers what a server-side check used to). Part 1's rule has a table of its own in #6762: 63 of the 77 cases in `test_conversation_secrets_constructor.py` are about it, and 25 of them fail when every registration saves.

GitHub CI is green on all three heads: the 53 checks that ran on part 1 and the 15 each on parts 2 and 3 pass. The macOS matrix placeholder is skipped by design, and the `PR Description Check` workflow did not start (`startup_failure`, #7547). One job was re-run once, `agent-server-tests` on part 3, for a test of the trajectory upload that this stack does not touch (#6764 has the details).

### Checks CI runs only for PRs into `main`, on `e6363a60`

- The exported OpenAPI document is byte-identical to `main`'s at `2d1e021b` (sha256 `4a1d14b1e0ba433b…`, 1,316,868 bytes); `make test-server-schema` passes.
- REST API breakage check: passes against the 1.73.1 release, with 3 additive findings in the same three places as in section 4, each now adding `UserInputAnswerEvent` next to `ConfirmationDecisionEvent` (both come from `main`), and none against `main` at `2d1e021b`.
- Persisted settings compatibility: passes, with 36 fixtures and 8 baseline payloads.
- SDK API breakage check: exits 1 with one finding, the removal of `LocalConversation.answer_ask`. It is `main`'s: the commit `2d1e021b` (#7597) removed the method, and `main` at `2d1e021b` gives the identical single finding. The stack adds nothing; the reports of changed field defaults against `main` and against part 2 are empty.

### Not repeated on the final heads

- The check through the Agent Canvas UI (section 3). It ran on `f6219692`. The screenshots in this directory are from that run.
- The mixed-version experiments of section 4.
- The six further attempts a side of the `S13` live-model bullet (section 2).
- The second, independent pass over each regression row and over the checks CI runs only for PRs into `main`.
