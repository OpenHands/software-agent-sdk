# Git changes, diffs, commits and repository search

Read-only git views of a directory on the agent server's host, for the
Changes and Commits tabs that show what an agent did. `changes` lists the
working tree's files against a display base (`UPDATED`, `ADDED`, `DELETED`;
untracked files are `ADDED`, renames are a `DELETED` plus an `ADDED`), sorted
by path, including repositories nested one level down. `diff` returns the full
`original` and `modified` text of one file, either against a base (`ref`) or
as one commit changed it (`commit`). `commits` pages the history reachable
from `HEAD`, newest first, and `commits/{sha}/changes` lists the files one
commit changed against its first parent. A path that is not a repository
gives an empty result, not an error; other git failures are 400. Every
operation except repository search also exists under
`/api/conversations/{runtime_conversation_id}/git/...`, where `path` must
resolve inside the conversation's workspace. Repository search is not about
local directories: it lists the repositories a GitHub token stored in the
server's secrets can access (`missing_token` when there is none), and
pull-request status reads one GitHub pull request's state and the combined CI
result of its head commit with the same token (409 `missing_provider_token`
when there is none), for status badges.

Source: `openhands-agent-server/openhands/agent_server/git_router.py`, `openhands-agent-server/openhands/agent_server/git_provider_service.py`, `openhands-agent-server/openhands/agent_server/runtime_router.py`, `openhands-sdk/openhands/sdk/git/`, `openhands-sdk/openhands/sdk/workspace/remote/remote_workspace_mixin.py`, `clients/typescript/src/workspace/remote-workspace.ts`, `clients/typescript/src/client/git-client.ts`

Needs: `llm`, `git`, `node`

Routes: `GET /api/conversations/{runtime_conversation_id}/git/changes`,
`GET /api/conversations/{runtime_conversation_id}/git/diff`,
`GET /api/conversations/{runtime_conversation_id}/git/commits`,
`GET /api/conversations/{runtime_conversation_id}/git/commits/{sha}/changes`,
`GET /api/git/repositories/search`, `GET /api/git/changes`,
`GET /api/git/diff`, `GET /api/git/commits`, `GET /api/git/commits/{sha}/changes`,
`GET /api/git/repositories/{owner}/{repo}/pull-requests/{number}`

## Sub-features

- `F15.auth`: every global and conversation-scoped git route answers 401 without a valid session key.
- `F15.changes`: `changes` on the fixture repository lists the modified tracked file as `UPDATED` and the untracked file as `ADDED`, sorted by path, as repository-relative POSIX paths, matching `git status`.
- `F15.changes-statuses`: a staged deletion is `DELETED`, a staged new file `ADDED`, and a staged rename a `DELETED` old path plus an `ADDED` new path.
- `F15.changes-base`: without `ref` the display base is `HEAD` on a remote-less default branch, the fork point from local `main` on a feature branch (committed work stays visible), the fork point from `origin`'s default branch on a fully pushed clean branch, and the branch's own upstream once the tree is dirty.
- `F15.changes-ref`: `ref=HEAD` gives `git status`-style changes and an older commit adds its later commits' files; an unknown or option-shaped `ref` is 400 and never runs as a git option; no `path` is 422.
- `F15.changes-nested-repo`: changes inside a repository nested one level below the requested repository are listed with the nested directory as prefix, the nested directory itself is not listed, and `diff` of such an entry reads the nested repository.
- `F15.changes-repo-below-path`: a non-repository directory that holds one repository (the layout of a repository-backed conversation) lists that repository's changes with its directory as prefix.
- `F15.changes-special-names`: a modified tracked file whose name has a space or a non-ASCII character is listed under its real name.
- `F15.changes-subdir-paths`: `changes` for a subdirectory of a repository lists only the changes under it, tracked and untracked alike, as paths relative to the requested directory.
- `F15.non-repo`: on a plain directory, a missing directory and a non-repository file every operation answers 200 with an empty result (`[]`, `{"original": null, "modified": null}`, `{"commits": [], "has_more": false}`); a repository without commits lists its files as `ADDED` and has no commits.
- `F15.diff`: `diff` for a modified file returns the base text as `original` and the disk text as `modified` (final newline dropped on both sides), an untracked file has `original` `""`, and an explicit `ref` moves the base.
- `F15.diff-commit`: `commit=<sha>` returns the file as that commit changed it, read from git objects: `original` from the first parent (empty for the root commit or an added file), `modified` from the commit (empty for a file it deleted), also for files no longer on disk and for abbreviated SHAs; a directory at the path on either side counts as empty (known bug #7322: the side holds a `git show` tree listing).
- `F15.diff-errors`: `ref` together with `commit` is 400, a non-hex `commit` 422, an unknown commit or ref 400, a missing file 400, a file over 1 MiB 400, and no `path` 422.
- `F15.diff-whitespace`: an unchanged file with leading indentation or trailing blank lines diffs to identical `original` and `modified`, so a file that `changes` does not list shows no diff.
- `F15.diff-deleted-file`: the working-tree diff of a file that `changes` lists as `DELETED` returns its base text as `original` and `""` as `modified`; a path missing both on disk and at the base is still 400 `File does not exist`.
- `F15.commits`: `commits` lists the history newest first with `sha`, `short_sha`, `subject`, `author` and an ISO 8601 `timestamp`, `has_more` tells whether `limit` cut it, and `limit` outside 1..200 is 422.
- `F15.commit-changes`: `commits/{sha}/changes` lists one commit's files against its first parent (the root commit as all `ADDED`, a rename as `DELETED` plus `ADDED`), accepts abbreviated SHAs, answers 400 for an unknown SHA and 422 for a non-hex or shorter-than-4 SHA.
- `F15.scoped`: the four conversation-scoped routes on a conversation whose workspace is the fixture repository return exactly what the global routes return.
- `F15.scoped-guard`: scoped routes refuse a `path` outside the workspace (another directory, a same-prefix sibling, `..`, a symlink escape, a relative path, a second `path` parameter pointing outside) with 422 while the global route serves it; an unknown conversation is 404, a malformed id 422, and there is no scoped repository search.
- `F15.scoped-restart`: after a restart the scoped routes still resolve the conversation's workspace and return the same changes.
- `F15.sdk-workspace`: the Python SDK's `RemoteWorkspace.git_changes` and `git_diff` join relative paths to `working_dir` and return the same results plain and scoped (`runtime_conversation_id`), and the scoped workspace refuses a path outside it with 422.
- `F15.ts-client`: the TypeScript client's `RemoteWorkspace.gitChanges` (with `ref`) and `gitDiff` return the same results plain and with `conversationId`, the scoped one rejects a path outside the workspace, and `GitClient.searchRepositories` returns the `missing_token` page.
- `F15.agent-changes`: after a real model run writes a file in a repository workspace, the scoped `changes` lists it as `ADDED` and the scoped `diff` shows the written text, and the event stream has the file editor's observation.
- `F15.repo-search-token`: without a stored token, GitHub search is 200 `{"items": [], "next_page_id": null, "missing_token": true}`; a secret named `github_token` or `GH_TOKEN` is picked up (a malformed `page_id` is then validated and refused with 400), and deleting it restores `missing_token`.
- `F15.repo-search-errors`: `gitlab` and `bitbucket` are 400 (not supported), an unknown or missing `provider` is 422, and `limit` outside 1..100 is 422.
- `F15.repo-search-unreachable`: when GitHub cannot be reached the search is 502 with the generic masked body and no token in it.
- `F15.repo-search-timeout`: when GitHub does not answer within 15 s the search is 504 with the masked body `GitHub request timed out` and no token in it.
- `F15.repo-search-github`: with a real GitHub token, search lists the token's repositories with a `page:offset` cursor and a case-insensitive `query` filter.
- `F15.repo-search-rejected-token`: a provider's HTTP 401 for a rejected token is passed through as 401 with a generic error, without exposing the token.
- `F15.pr-status-token`: without a stored GitHub token, pull-request status is 409 with `detail.code` `missing_provider_token` (no request leaves the server).
- `F15.pr-status-errors`: `gitlab`, `bitbucket`, `azure_devops` and `bitbucket_data_center` are 400 (not supported, checked before the token); a missing or unknown `provider`, `number` below 1 or not an integer, an `owner` or `repo` of `.` or `..`, and an `owner` or `repo` outside `[A-Za-z0-9_.-]` are 422.
- `F15.pr-status-unreachable`: when GitHub cannot be reached, pull-request status is 502 with the masked body `GitHub request failed` and no token in it.
- `F15.pr-status-state`: against a local TLS stand-in for `api.github.com`, the status reports `open`, `closed`, `merged` and `draft`, `head_sha` (null without a head), and `checks` folded from check runs and commit statuses (`success`, `failure` wins over `pending`, `none` when there are none, `pending` when more than 500 check runs exist); the token is picked up under `GITHUB_TOKEN` or `github` and sent as a bearer token.
- `F15.pr-status-provider-errors`: GitHub's 404 stays 404, a rate limit (429, or 403 with `X-RateLimit-Remaining: 0`) is 429 with GitHub's `Retry-After`, a rejected token (401, other 403) is 502 `GitHub rejected the configured token`, 5xx (also from the check-runs call) is 502 and other 4xx 400, never exposing the token.
- `F15.pr-status-timeout`: when GitHub does not answer within 15 s the status is 504 with the masked body `GitHub request timed out`.
- `F15.pr-status-github`: with a real GitHub token, a real merged pull request reads back as `merged` with its 40-hex `head_sha` and a valid `checks` value.

## How to get to it (agent POV)

- REST, global: `GET /api/git/changes?path=<repo>&ref=<ref>`,
  `GET /api/git/diff?path=<file>&ref=<ref>|commit=<sha>`,
  `GET /api/git/commits?path=<repo>&limit=1..200`,
  `GET /api/git/commits/{sha}/changes?path=<repo>`. `path` is any absolute
  path the server user can read; a relative path resolves against the server
  process's working directory. Every bullet except the scoped ones drives
  these.
- REST, conversation-scoped: the same four under
  `/api/conversations/{runtime_conversation_id}/git/...`; the
  `bind_local_conversation_runtime` dependency refuses a `path` that is not
  absolute or does not resolve inside `workspace.working_dir`. Driven by
  `F15.auth`, `F15.scoped`, `F15.scoped-guard`, `F15.scoped-restart` and
  `F15.agent-changes`, and through the clients by `F15.sdk-workspace` and
  `F15.ts-client`.
- REST, provider search (global only):
  `GET /api/git/repositories/search?provider=github&query=...&limit=1..100&page_id=...`;
  the token comes from the server's secrets store (`PUT /api/settings/secrets`,
  names `GITHUB_TOKEN`, `github_token`, `GH_TOKEN`, `github`, in that order).
- REST, pull-request status (global only):
  `GET /api/git/repositories/{owner}/{repo}/pull-requests/{number}?provider=github`
  returns `GitPullRequestStatus` (`git_provider`, `repository`, `number`,
  `state` `open|closed|merged`, `draft`, `title`, `url`, `head_sha`, `checks`
  `success|failure|pending|none`); same token lookup as search. No SDK or
  TypeScript client method calls it yet. Driven by the `F15.pr-status-*`
  bullets; the provider-dependent ones go through a local TLS stand-in for
  `api.github.com` (translated), and `F15.pr-status-github` is the real one.
- SDK: `RemoteWorkspace.git_changes(path)` and `git_diff(path)` (and the
  `AsyncRemoteWorkspace` versions) join a relative `path` to `working_dir` and
  call the global routes, or the scoped ones when the workspace has
  `runtime_conversation_id`. They send neither `ref` nor `commit`, and there is
  no SDK method for `commits` or repository search. Driven by
  `F15.sdk-workspace` (an `exec` program).
- TypeScript client: `RemoteWorkspace.gitChanges(path, {ref})` and
  `gitDiff(path, {ref})` (scoped through the runtime transport when a
  `conversationId` is set); `GitClient.searchRepositories({provider, query,
  limit, pageId})`. Driven by `F15.ts-client` (a `node` program on
  `clients/typescript/dist`). `GitClient.getCommits(path, {limit})` and
  `getCommitChanges(path, sha)` (`GET /api/git/commits` and
  `.../commits/{sha}/changes`, through the runtime transport, so scoped
  when a `conversationId` is set), also as `ConversationManager.git` and
  `AgentServerClient.git`; driven by `F34.git-commits`.
- Agent Canvas (context only): the Changes tab (changes and diff), the
  Commits tab (commits, commit changes, diff with `commit`), the
  repository picker (search) and pull-request status badges.

## Driving it with control-agent-server

Preconditions:

- A run is live and exported, `doctor` is ok, `git` and `node` are
  installed and `$DEEPSEEK_API_KEY` is set (only `F15.agent-changes` uses the
  model; only `F15.ts-client` uses `node`, and builds the TypeScript client
  with `npm ci && npm run build` if `clients/typescript/dist` is missing). No
  launch flags are needed; the `repo-search` and `pr-status` bullets that
  need GitHub to fail or answer restart the run with a dead, silent or
  stand-in HTTPS proxy and restore it (`restart --reset-config`).
- The block below activates `deepseek-flash`, points `git` at the run's
  private config (author `QA Verify`, so commits made here need no global git
  identity), creates the `qa-f15-repo` fixture (commits `Initial commit` =
  `C1` and `Add util` = `C2`, a modified `README.md`, an untracked
  `notes.txt`) and a never-run conversation `CID` whose workspace is that
  repository. Bullets that mutate a repository work on copies under `$F`.
  The run directory must not sit inside any git repository: the
  non-repository bullets would silently test the enclosing one (and
  `F15.changes-repo-below-path` would falsely pass), so the block stops with
  the enclosing repository's path instead (see Gotchas).
  ```sh
  control-agent-server llm preset deepseek
  export GIT_CONFIG_GLOBAL="$AGENT_SERVER_VERIFY_RUN/home/.gitconfig"
  F="$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f15"
  rm -rf "$F"
  mkdir -p "$F"
  if ENCLOSING=$(git -C "$F" rev-parse --show-toplevel 2>/dev/null); then
    echo "environment: $F is inside the git repository $ENCLOSING; set AGENT_SERVER_VERIFY_HOME outside it" >&2
    exit 1
  fi
  REPO=$(control-agent-server fixture git-repo --name qa-f15-repo --print-path)
  C1=$(git -C "$REPO" rev-parse HEAD~1)
  C2=$(git -C "$REPO" rev-parse HEAD)
  CID=$(control-agent-server conversation start --workspace "$REPO" --tools none --no-autotitle --print-id)
  control-agent-server api GET "/api/conversations/$CID" --expect 200 --check workspace.working_dir eq "$REPO"
  ```

- **Session key required (`F15.auth`).** The run's key gets in (positive
  control); then every route without a key (one with a wrong key).
  ```sh
  control-agent-server api GET /api/git/changes --query path="$REPO" --expect 200 --check . len-eq 2
  control-agent-server api GET "/api/conversations/$CID/git/changes" --query path="$REPO" --expect 200 --check . len-eq 2
  control-agent-server api GET /api/git/changes --auth none --query path="$REPO" --expect 401
  control-agent-server api GET /api/git/diff --auth none --query path="$REPO/README.md" --expect 401
  control-agent-server api GET /api/git/commits --auth bad --query path="$REPO" --expect 401
  control-agent-server api GET "/api/git/commits/$C2/changes" --auth none --query path="$REPO" --expect 401
  control-agent-server api GET /api/git/repositories/search --auth none --query provider=github --expect 401
  control-agent-server api GET "/api/conversations/$CID/git/changes" --auth none --query path="$REPO" --expect 401
  control-agent-server api GET "/api/conversations/$CID/git/diff" --auth none --query path="$REPO/README.md" --expect 401
  control-agent-server api GET "/api/conversations/$CID/git/commits" --auth none --query path="$REPO" --expect 401
  control-agent-server api GET "/api/conversations/$CID/git/commits/$C2/changes" --auth none --query path="$REPO" \
    --expect 401 --check detail eq Unauthorized --save F15.auth/scoped-commit-changes
  ```
  With the key both views answer 200; without it all nine answer
  `401 {"detail": "Unauthorized"}`.
- **Working-tree changes (`F15.changes`).** The fixture as created.
  ```sh
  control-agent-server api GET /api/git/changes --query path="$REPO" --expect 200 --check . len-eq 2 \
    --check 0.status eq UPDATED --check 0.path eq README.md --check 1.status eq ADDED --check 1.path eq notes.txt \
    --save F15.changes/fixture
  git -C "$REPO" status --porcelain > "$F/status.txt"
  grep -qx ' M README.md' "$F/status.txt"
  grep -qx '?? notes.txt' "$F/status.txt"
  test "$(wc -l < "$F/status.txt")" -eq 2
  ```
  Exactly `[{"status": "UPDATED", "path": "README.md"}, {"status": "ADDED", "path": "notes.txt"}]`,
  the same two entries `git status --porcelain` shows.
- **Staged deletions, additions and renames (`F15.changes-statuses`).** On a
  copy, delete `src/util.py`, rename `src/app.py`, stage a new file.
  ```sh
  cp -r "$REPO" "$F/statuses"
  git -C "$F/statuses" rm -q src/util.py
  git -C "$F/statuses" mv src/app.py src/main.py
  printf 'staged\n' > "$F/statuses/staged.txt"
  git -C "$F/statuses" add staged.txt
  control-agent-server api GET /api/git/changes --query path="$F/statuses" --expect 200 --check . len-eq 6 \
    --check 0.path eq README.md --check 1.path eq notes.txt \
    --check 2.status eq DELETED --check 2.path eq src/app.py --check 3.status eq ADDED --check 3.path eq src/main.py \
    --check 4.status eq DELETED --check 4.path eq src/util.py --check 5.status eq ADDED --check 5.path eq staged.txt \
    --save F15.changes-statuses/staged
  ```
  The rename `src/app.py -> src/main.py` shows as `DELETED src/app.py` plus
  `ADDED src/main.py`; the list stays sorted by path. There is no `MOVED` in
  practice although the enum has it.
- **Default display base (`F15.changes-base`).** A feature branch forked from
  local `main`, then a clone of a local bare remote with a pushed branch.
  ```sh
  cp -r "$REPO" "$F/branch"
  git -C "$F/branch" checkout -qb qa-feat
  printf 'feat\n' > "$F/branch/feat.txt"
  git -C "$F/branch" add feat.txt
  git -C "$F/branch" commit -qm 'QA feat'
  control-agent-server api GET /api/git/changes --query path="$F/branch" --expect 200 --check . len-eq 3 \
    --check 1.status eq ADDED --check 1.path eq feat.txt --save F15.changes-base/feature-branch
  control-agent-server api GET /api/git/diff --query path="$F/branch/feat.txt" --expect 200 \
    --check original eq '' --check modified eq feat
  git clone -q --bare "$REPO" "$F/origin.git"
  git clone -q "$F/origin.git" "$F/clone"
  git -C "$F/clone" checkout -qb qa-pr
  printf 'pr\n' > "$F/clone/pr.txt"
  git -C "$F/clone" add pr.txt
  git -C "$F/clone" commit -qm 'QA pr'
  git -C "$F/clone" push -q -u origin qa-pr
  control-agent-server api GET /api/git/changes --query path="$F/clone" --expect 200 --check . len-eq 1 \
    --check 0.status eq ADDED --check 0.path eq pr.txt --save F15.changes-base/pushed-clean
  printf 'edit\n' >> "$F/clone/pr.txt"
  control-agent-server api GET /api/git/changes --query path="$F/clone" --expect 200 --check . len-eq 1 \
    --check 0.status eq UPDATED --check 0.path eq pr.txt --save F15.changes-base/pushed-dirty
  ```
  On the fixture's own `main` (no remote) the base is `HEAD`, which is why
  `F15.changes` shows no committed file. On `qa-feat` the committed
  `feat.txt` stays visible (base = merge-base with local `main`) and its diff
  has an empty `original`. On the pushed, clean `qa-pr` the base is the fork
  point from `origin/main`, so the PR's `pr.txt` is `ADDED`; once the tree is
  dirty the base becomes `origin/qa-pr` and only the edit shows (`UPDATED`).
- **Explicit base and its errors (`F15.changes-ref`).**
  ```sh
  control-agent-server api GET /api/git/changes --query path="$F/branch" --query ref=HEAD --expect 200 --check . len-eq 2 \
    --check 0.path eq README.md --check 1.path eq notes.txt --save F15.changes-ref/head
  control-agent-server api GET /api/git/changes --query path="$REPO" --query ref="$C1" --expect 200 --check . len-eq 3 \
    --check 2.status eq ADDED --check 2.path eq src/util.py --save F15.changes-ref/older-commit
  control-agent-server api GET /api/git/changes --query path="$REPO" --query ref=qa-f15-no-such-ref --expect 400 \
    --check detail contains 'Git command failed' --save F15.changes-ref/unknown
  control-agent-server api GET /api/git/changes --query path="$REPO" --query ref="--output=$F/injected" --expect 400
  test ! -e "$F/injected"
  control-agent-server api GET /api/git/changes --expect 422 --check detail.0.loc contains path
  ```
  `ref=HEAD` drops the feature branch's committed `feat.txt`; `ref=<C1>` adds
  `src/util.py` (committed after `C1`); an unknown ref is 400
  `Git command failed: git --no-pager rev-parse --verify 'qa-f15-no-such-ref^{commit}'`;
  an option-shaped ref only ever reaches `rev-parse --verify` with a
  `^{commit}` suffix, so it is 400 and writes nothing.
- **Nested repository (`F15.changes-nested-repo`).** A copy of the fixture
  inside another copy.
  ```sh
  cp -r "$REPO" "$F/outer"
  cp -r "$REPO" "$F/outer/inner"
  control-agent-server api GET /api/git/changes --query path="$F/outer" --expect 200 --check . len-eq 4 \
    --check 0.path eq README.md --check 1.status eq UPDATED --check 1.path eq inner/README.md \
    --check 2.status eq ADDED --check 2.path eq inner/notes.txt --check 3.path eq notes.txt \
    --save F15.changes-nested-repo/outer
  git -C "$F/outer" status --porcelain | grep -qx '?? inner/'
  control-agent-server api GET /api/git/diff --query path="$F/outer/inner/README.md" --expect 200 \
    --check original eq "$(git -C "$F/outer/inner" show HEAD:README.md)" --check modified eq "$(cat "$F/outer/inner/README.md")" \
    --save F15.changes-nested-repo/inner-diff
  ```
  `git status` of the outer repository shows `?? inner/`; the API instead
  lists the inner repository's own changes under `inner/` and not the
  directory itself, and the diff of `inner/README.md` is read from the inner
  repository (its committed text against the edit).
- **Repository below the requested directory (`F15.changes-repo-below-path`).**
  A plain directory that holds one repository, as a repository-backed
  conversation's workspace does (`{base}/{repo}`).
  ```sh
  mkdir -p "$F/ws"
  cp -r "$REPO" "$F/ws/proj"
  if git -C "$F/ws" rev-parse --git-dir >/dev/null 2>&1; then false; fi
  control-agent-server api GET /api/git/changes --query path="$F/ws/proj" --expect 200 --check . len-eq 2 \
    --check 0.path eq README.md --check 1.path eq notes.txt
  control-agent-server api GET /api/git/changes --query path="$F/ws" --expect 200 --check . len-eq 2 \
    --check 0.path eq proj/README.md --check 1.path eq proj/notes.txt --save F15.changes-repo-below-path/ws
  ```
  `$F/ws` itself is not a repository and the repository below it answers
  with its two changes (positive control). The directory answers with the
  repository's two changes under `proj/`, sorted by path, as for a nested
  repository (and as `GET /api/file/archive` resolves the same layout), so
  consumers that pass the workspace root of a repository-backed conversation
  see its changes. The directory contributes no changes of its own.
- **File names with a space or non-ASCII characters (`F15.changes-special-names`).**
  ```sh
  mkdir -p "$F/names"
  git -C "$F/names" init -q -b main
  printf 'a\n' > "$F/names/my notes.md"
  printf 'b\n' > "$F/names/café.txt"
  git -C "$F/names" add -A
  git -C "$F/names" commit -qm 'QA names'
  printf 'u\n' > "$F/names/untracked note.md"
  control-agent-server api GET /api/git/changes --query path="$F/names" --expect 200 --check . len-eq 1 \
    --check 0.status eq ADDED --check 0.path eq 'untracked note.md'
  rm "$F/names/untracked note.md"
  printf 'a2\n' > "$F/names/my notes.md"
  control-agent-server api GET /api/git/changes --query path="$F/names" --expect 200 --check . len-eq 1 \
    --check 0.status eq UPDATED --check 0.path eq 'my notes.md' --save F15.changes-special-names/space
  git -C "$F/names" checkout -q -- 'my notes.md'
  printf 'b2\n' > "$F/names/café.txt"
  control-agent-server api GET /api/git/changes --query path="$F/names" --expect 200 --check . len-eq 1 \
    --check 0.path eq café.txt --save F15.changes-special-names/non-ascii
  ```
  The committed repository answers for an untracked name with a space
  (positive control: the route and the space in a name are fine on their
  own). Expected: each modified file under its real name, `my notes.md` and
  `café.txt`, never a 400 or git's C-quoted octal form. The server reads
  `git diff --name-status -z` and `git ls-files -z`, whose NUL-separated
  fields carry names verbatim, so `GET /api/git/commits/{sha}/changes` and
  untracked files keep real names too.
- **Subdirectory of a repository (`F15.changes-subdir-paths`).**
  `path` is `src/` of a copy with a modified `src/app.py` and an untracked
  `src/new.py`.
  ```sh
  cp -r "$REPO" "$F/subdir"
  printf 'def greet(name):\n    return name\n' > "$F/subdir/src/app.py"
  printf 'new\n' > "$F/subdir/src/new.py"
  control-agent-server api GET /api/git/changes --query path="$F/subdir" --expect 200 --check . len-eq 4 \
    --check 0.path eq README.md --check 1.path eq notes.txt --check 2.path eq src/app.py --check 3.path eq src/new.py
  control-agent-server api GET /api/git/changes --query path="$F/subdir/src" --expect 200 \
    --raw-out "$F/subdir.json" --save F15.changes-subdir-paths/src
  python3 - "$F/subdir.json" "$F/subdir/src" "$F/subdir" <<'PY' | control-agent-server assert --check paths eq '["app.py", "new.py"]' --check bases len-eq 1 --check 'bases.0' eq "$F/subdir/src"
  import json, os, sys
  changes = json.load(open(sys.argv[1]))
  paths = sorted(c["path"] for c in changes if c["status"] != "DELETED")
  bases = [b for b in sys.argv[2:] if all(os.path.exists(os.path.join(b, p)) for p in paths)]
  print(json.dumps({"paths": paths, "bases": bases}))
  PY
  ```
  The repository root lists all four changes on one base (positive
  control). For `src/` the list is `[UPDATED app.py, ADDED new.py]`: only the
  changes under `src/` (the root's `README.md` and `notes.txt` are left out),
  every path relative to the requested directory, so each one joined to
  `path` names a file that exists. `get_changes_in_repo` runs
  `git diff --name-status --relative`, which is scoped and relative the same
  way as `git ls-files --others` for untracked files.
- **Not a repository, or no commits yet (`F15.non-repo`).**
  ```sh
  mkdir -p "$F/plain"
  printf 'x\n' > "$F/plain/x.txt"
  control-agent-server api GET /api/git/changes --query path="$F/plain" --expect 200 --check . len-eq 0 --save F15.non-repo/changes
  control-agent-server api GET /api/git/changes --query path="$F/no-such-dir" --expect 200 --check . len-eq 0
  control-agent-server api GET /api/git/diff --query path="$F/plain/x.txt" --expect 200 \
    --check original eq null --check modified eq null --save F15.non-repo/diff
  control-agent-server api GET /api/git/commits --query path="$F/plain" --expect 200 \
    --check commits len-eq 0 --check has_more eq false --save F15.non-repo/commits
  control-agent-server api GET "/api/git/commits/$C2/changes" --query path="$F/plain" --expect 200 --check . len-eq 0
  mkdir -p "$F/unborn"
  git -C "$F/unborn" init -q -b main
  printf 'x\n' > "$F/unborn/x.txt"
  control-agent-server api GET /api/git/changes --query path="$F/unborn" --expect 200 --check . len-eq 1 \
    --check 0.status eq ADDED --check 0.path eq x.txt --save F15.non-repo/unborn
  control-agent-server api GET /api/git/changes --query path="$F/unborn" --query ref=HEAD --expect 200 --check 0.path eq x.txt
  control-agent-server api GET /api/git/commits --query path="$F/unborn" --expect 200 --check commits len-eq 0 --check has_more eq false
  ```
  Plain and missing directories give `[]`, a file outside any repository
  `{"original": null, "modified": null}` (not `""`), commits
  `{"commits": [], "has_more": false}`, commit changes `[]`. A fresh
  `git init` lists its files as `ADDED` (empty-tree base, also for
  `ref=HEAD`) and has an empty history.
- **Per-file diff (`F15.diff`).** The modified and the untracked file.
  ```sh
  control-agent-server api GET /api/git/diff --query path="$REPO/README.md" --expect 200 \
    --check original eq "$(git -C "$REPO" show HEAD:README.md)" --check modified eq "$(cat "$REPO/README.md")" \
    --check original ne "$(cat "$REPO/README.md")" --save F15.diff/modified
  control-agent-server api GET /api/git/diff --query path="$REPO/notes.txt" --expect 200 \
    --check original eq '' --check modified eq 'untracked file' --save F15.diff/untracked
  control-agent-server api GET /api/git/diff --query path="$REPO/src/util.py" --expect 200 \
    --check original eq "$(cat "$REPO/src/util.py")" --check modified eq "$(cat "$REPO/src/util.py")"
  control-agent-server api GET /api/git/diff --query path="$REPO/src/util.py" --query ref="$C1" --expect 200 \
    --check original eq '' --check modified eq "$(cat "$REPO/src/util.py")" --save F15.diff/explicit-ref
  ```
  `original` is `# QA fixture repo\n\nCreated by control-agent-server.` (the
  committed text, read with `git show`), `modified` is the text on disk; both
  lose the final newline (the shell's `$(...)` drops it too, so the checks
  compare like with like). An untracked file has `original` `""`. The
  unchanged `src/util.py` has identical sides against the default base
  (`HEAD`), and `ref=<C1>` (before `src/util.py` existed) moves the base so
  `original` is `""`.
- **Diff of one commit (`F15.diff-commit`).** The fixture's two commits, then
  a commit that deletes and renames, on a copy.
  ```sh
  control-agent-server api GET /api/git/diff --query path="$REPO/src/util.py" --query commit="$C2" --expect 200 \
    --check original eq '' --check modified eq "$(git -C "$REPO" show "$C2:src/util.py")" --save F15.diff-commit/added
  control-agent-server api GET /api/git/diff --query path="$REPO/README.md" --query commit="${C1:0:8}" --expect 200 \
    --check original eq '' --check modified eq "$(git -C "$REPO" show "$C1:README.md")"
  cp -r "$REPO" "$F/hist"
  git -C "$F/hist" rm -q src/util.py
  git -C "$F/hist" mv src/app.py src/main.py
  git -C "$F/hist" commit -qm 'QA delete and rename'
  C3=$(git -C "$F/hist" rev-parse HEAD)
  test ! -e "$F/hist/src/util.py"
  control-agent-server api GET /api/git/diff --query path="$F/hist/src/util.py" --query commit="$C3" --expect 200 \
    --check original eq "$(git -C "$REPO" show HEAD:src/util.py)" --check modified eq '' --save F15.diff-commit/deleted
  control-agent-server api GET /api/git/diff --query path="$F/hist/src/main.py" --query commit="$C3" --expect 200 \
    --check original eq '' --check modified eq "$(cat "$F/hist/src/main.py")"
  ```
  `Add util` added `src/util.py` (`original` `""`); the root commit, named by
  an 8-character prefix, added `README.md`; the delete commit renders the
  deleted file's old text although it is gone from disk; the rename's new
  path is all `modified`.
- **A file replaced by a directory (`F15.diff-commit`), known bug #7322.**
  On a copy, one commit replaces the file `src/util.py` with a directory
  holding `src/util.py/intro`, and the next turns it back into a file.
  ```sh
  cp -r "$REPO" "$F/swap"
  git -C "$F/swap" rm -q src/util.py
  mkdir "$F/swap/src/util.py"
  printf 'QA intro\n' > "$F/swap/src/util.py/intro"
  git -C "$F/swap" add src/util.py/intro
  git -C "$F/swap" commit -qm 'QA file to directory'
  CD=$(git -C "$F/swap" rev-parse HEAD)
  git -C "$F/swap" rm -rq src/util.py
  printf 'QA file again\n' > "$F/swap/src/util.py"
  git -C "$F/swap" add src/util.py
  git -C "$F/swap" commit -qm 'QA directory to file'
  CF=$(git -C "$F/swap" rev-parse HEAD)
  control-agent-server api GET /api/git/diff --query path="$F/swap/src/util.py/intro" --query commit="$CD" --expect 200 \
    --check original eq '' --check modified eq 'QA intro'
  control-agent-server api GET /api/git/diff --query path="$F/swap/src/util.py" --query commit="$CD" --expect 200 \
    --check original eq "$(git -C "$REPO" show HEAD:src/util.py)" --check modified eq '' --save F15.diff-commit/file-to-dir # bug: status eq 200 && response.body.modified matches '^tree [0-9a-f]+:src/util.py'
  control-agent-server api GET /api/git/diff --query path="$F/swap/src/util.py" --query commit="$CF" --expect 200 \
    --check original eq '' --check modified eq 'QA file again' --save F15.diff-commit/dir-to-file # bug: status eq 200 && response.body.original matches '^tree [0-9a-f]+:src/util.py'
  ```
  The change list marks the replaced file `DELETED` (and later `ADDED`), so
  its diff has the file's text on the file side and `""` on the directory
  side, like any deleted or added file; the child `intro` renders as an
  added file (both directory sides are marked; the first one stops the
  bullet today). Today the directory side holds `tree <sha>:src/util.py`, a
  blank line and `intro`: `_show_file_at_rev` sizes the path with
  `git cat-file -s`, which also succeeds for a tree, and `git show` then
  prints the listing. Fix proposed in #7335.
- **Diff errors (`F15.diff-errors`).**
  ```sh
  control-agent-server api GET /api/git/diff --query path="$REPO/README.md" --query ref=HEAD --query commit="$C2" \
    --expect 400 --check detail eq "'ref' and 'commit' are mutually exclusive" --save F15.diff-errors/ref-and-commit
  control-agent-server api GET /api/git/diff --query path="$REPO/README.md" --query commit=zz --expect 422 --check detail.0.loc contains commit
  control-agent-server api GET /api/git/diff --query path="$REPO/README.md" --query commit=deadbeefdeadbeef --expect 400 \
    --check detail contains 'Git command failed'
  control-agent-server api GET /api/git/diff --query path="$REPO/README.md" --query ref=qa-f15-no-such-ref --expect 400 \
    --check detail contains 'Git command failed'
  control-agent-server api GET /api/git/diff --query path="$REPO/missing.txt" --expect 400 \
    --check detail eq "File does not exist: $REPO/missing.txt" --save F15.diff-errors/missing
  head -c 1100000 /dev/zero | tr '\0' a > "$F/big.txt"
  cp "$F/big.txt" "$F/statuses/big.txt"
  control-agent-server api GET /api/git/diff --query path="$F/statuses/big.txt" --expect 400 \
    --check detail eq 'File too large for git diff: 1100000 bytes (max: 1048576 bytes)' --save F15.diff-errors/too-large
  control-agent-server api GET /api/git/diff --expect 422 --check detail.0.loc contains path
  ```
  400, 422, 400, 400, 400 (absolute path in the message), 400 for a file over
  1 MiB, and 422 without `path`.
- **Unchanged-file whitespace (`F15.diff-whitespace`).** Commit a
  file with leading indentation and one with trailing blank lines, change
  nothing, ask for their diffs.
  ```sh
  mkdir -p "$F/ws-files"
  git -C "$F/ws-files" init -q -b main
  printf '  indented line\nbody\n' > "$F/ws-files/lead.txt"
  printf 'body\n\n\n' > "$F/ws-files/trail.txt"
  printf 'one\r\ntwo\r\n' > "$F/ws-files/crlf.txt"
  git -C "$F/ws-files" add -A
  git -C "$F/ws-files" commit -qm 'QA whitespace'
  test -z "$(git -C "$F/ws-files" status --porcelain)"
  control-agent-server api GET /api/git/changes --query path="$F/ws-files" --expect 200 --check . len-eq 0
  for name in crlf lead trail; do
    control-agent-server api GET /api/git/diff --query path="$F/ws-files/$name.txt" --query ref=HEAD --expect 200 \
      --check modified len-ge 1 --raw-out "$F/ws-$name.json" --save "F15.diff-whitespace/$name"
    jq '{original, modified, same: (.original == .modified)}' "$F/ws-$name.json" \
      | control-agent-server assert --check same eq true
  done
  ```
  Expected: identical sides for every unchanged file (`changes` is `[]`):
  `lead.txt` gives `"  indented line\nbody"` and `trail.txt` `"body\n\n"` on
  both sides, and the CRLF file `"one\ntwo"`: `get_git_diff` reads the
  `git show` blob verbatim (`strip=False`) and normalizes it like
  `modified`, `"\n".join(text.splitlines())`. The commit-mode diff
  strips both sides alike, so it shows no phantom change but loses the
  whitespace.
- **Diff of a deleted file (`F15.diff-deleted-file`).** `changes` lists a
  deleted file; the diff the Changes tab opens for it shows the deletion.
  ```sh
  cp -r "$REPO" "$F/deleted"
  rm "$F/deleted/src/util.py"
  control-agent-server api GET /api/git/changes --query path="$F/deleted" --expect 200 \
    --check 2.status eq DELETED --check 2.path eq src/util.py
  control-agent-server api GET /api/git/diff --query path="$F/deleted/src/util.py" --expect 200 \
    --check original eq "$(git -C "$REPO" show HEAD:src/util.py)" --check modified eq '' --save F15.diff-deleted-file/diff
  ```
  Expected: the base text as `original` and `""` as `modified`, as the
  commit-mode diff does for deleted files; the old side of a working-tree
  rename diffs the same way. `get_git_diff` reads a path missing from disk
  from the base ref and answers `File does not exist` only when the base has
  no file there either (`F15.diff-errors/missing`).
- **Commit history (`F15.commits`).**
  ```sh
  control-agent-server api GET /api/git/commits --query path="$REPO" --expect 200 --check commits len-eq 2 \
    --check has_more eq false --check commits.0.sha eq "$C2" --check commits.0.subject eq 'Add util' \
    --check commits.0.short_sha eq "$(git -C "$REPO" log -1 --format=%h)" --check commits.0.author eq 'QA Verify' \
    --check commits.0.timestamp matches '^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(Z|[+-]\d\d:\d\d)$' \
    --check commits.1.sha eq "$C1" --check commits.1.subject eq 'Initial commit' --save F15.commits/all
  control-agent-server api GET /api/git/commits --query path="$REPO" --query limit=1 --expect 200 --check commits len-eq 1 \
    --check commits.0.sha eq "$C2" --check has_more eq true --save F15.commits/limit-1
  control-agent-server api GET /api/git/commits --query path="$REPO" --query limit=2 --expect 200 --check commits len-eq 2 \
    --check has_more eq false
  control-agent-server api GET /api/git/commits --query path="$F/branch" --query limit=200 --expect 200 --check commits len-eq 3 \
    --check commits.0.subject eq 'QA feat' --check has_more eq false
  test "$(git -C "$REPO" log --format=%H | head -1)" = "$C2"
  control-agent-server api GET /api/git/commits --query path="$REPO" --query limit=0 --expect 422
  control-agent-server api GET /api/git/commits --query path="$REPO" --query limit=201 --expect 422
  ```
  Newest first, matching `git log`; `limit=1` reports `has_more: true` and
  `limit=2` (exactly the history's length) `has_more: false`; the feature
  branch's history includes its own commit; 0 and 201 are 422.
- **Files of one commit (`F15.commit-changes`).**

  Requires: `F15.diff-commit`
  ```sh
  control-agent-server api GET "/api/git/commits/$C1/changes" --query path="$REPO" --expect 200 --check . len-eq 2 \
    --check 0.status eq ADDED --check 0.path eq README.md --check 1.status eq ADDED --check 1.path eq src/app.py \
    --save F15.commit-changes/root
  control-agent-server api GET "/api/git/commits/$C2/changes" --query path="$REPO" --expect 200 --check . len-eq 1 \
    --check 0.status eq ADDED --check 0.path eq src/util.py --save F15.commit-changes/add-util
  control-agent-server api GET "/api/git/commits/${C2:0:7}/changes" --query path="$REPO" --expect 200 --check 0.path eq src/util.py
  control-agent-server api GET "/api/git/commits/$C3/changes" --query path="$F/hist" --expect 200 --check . len-eq 3 \
    --check 0.status eq DELETED --check 0.path eq src/app.py --check 1.status eq ADDED --check 1.path eq src/main.py \
    --check 2.status eq DELETED --check 2.path eq src/util.py --save F15.commit-changes/delete-rename
  control-agent-server api GET /api/git/commits/deadbeefdeadbeef/changes --query path="$REPO" --expect 400 \
    --check detail contains 'Git command failed' --save F15.commit-changes/unknown
  control-agent-server api GET /api/git/commits/xyz/changes --query path="$REPO" --expect 422 --check detail.0.loc contains sha
  control-agent-server api GET /api/git/commits/abc/changes --query path="$REPO" --expect 422
  control-agent-server api GET "/api/git/commits/$C2/changes" --expect 422 --check detail.0.loc contains path
  ```
  The root commit is all `ADDED` (diffed against the empty tree), `Add util`
  adds one file, the rename is `DELETED` plus `ADDED` (in git's order, not
  re-sorted), a 7-character prefix resolves, an unknown SHA is 400, and a
  non-hex or 3-character SHA and a missing `path` are 422.
- **Conversation-scoped views (`F15.scoped`).** The four scoped routes on
  `CID`, compared byte for byte with the global ones.
  ```sh
  control-agent-server api GET "/api/conversations/$CID/git/changes" --query path="$REPO" --expect 200 \
    --raw-out "$F/scoped-changes.json" --save F15.scoped/changes
  control-agent-server api GET /api/git/changes --query path="$REPO" --expect 200 --raw-out "$F/global-changes.json"
  cmp "$F/scoped-changes.json" "$F/global-changes.json"
  control-agent-server api GET "/api/conversations/$CID/git/diff" --query path="$REPO/README.md" --expect 200 \
    --raw-out "$F/scoped-diff.json" --save F15.scoped/diff
  control-agent-server api GET /api/git/diff --query path="$REPO/README.md" --expect 200 --raw-out "$F/global-diff.json"
  cmp "$F/scoped-diff.json" "$F/global-diff.json"
  control-agent-server api GET "/api/conversations/$CID/git/commits" --query path="$REPO" --expect 200 \
    --raw-out "$F/scoped-commits.json" --save F15.scoped/commits
  control-agent-server api GET /api/git/commits --query path="$REPO" --expect 200 --raw-out "$F/global-commits.json"
  cmp "$F/scoped-commits.json" "$F/global-commits.json"
  control-agent-server api GET "/api/conversations/$CID/git/commits/$C2/changes" --query path="$REPO" --expect 200 \
    --check 0.path eq src/util.py --save F15.scoped/commit-changes
  control-agent-server api GET "/api/conversations/$CID/git/diff" --query path="$REPO/src/util.py" --query commit="$C2" \
    --expect 200 --check original eq ''
  ```
  Identical bodies for changes, diff and commits; the scoped commit changes
  and commit-mode diff work the same way.
- **Workspace guard (`F15.scoped-guard`).** A second never-run conversation
  `CID2` on a copy, so the symlink stays out of the main fixture. The
  workspace itself answers first (positive control), then every escape.
  ```sh
  cp -r "$REPO" "$F/guard"
  cp -r "$REPO" "$F/guard-sibling"
  CID2=$(control-agent-server conversation start --workspace "$F/guard" --tools none --no-autotitle --print-id)
  control-agent-server api GET "/api/conversations/$CID2/git/changes" --query path="$F/guard" --expect 200 --check . len-eq 2 \
    --check 0.path eq README.md --check 1.path eq notes.txt --save F15.scoped-guard/workspace
  control-agent-server api GET "/api/conversations/$CID2/git/diff" --query path="$F/guard/README.md" --expect 200 \
    --check modified eq "$(cat "$F/guard/README.md")"
  ln -s "$REPO" "$F/guard/qa-escape"
  control-agent-server api GET "/api/conversations/$CID2/git/changes" --query path="$REPO" --expect 422 \
    --check detail eq 'path must be inside the conversation workspace' --save F15.scoped-guard/other-dir
  control-agent-server api GET "/api/conversations/$CID2/git/changes" --query path="$F/guard-sibling" --expect 422
  control-agent-server api GET "/api/conversations/$CID2/git/changes" --query path="$F/guard/../outer" --expect 422
  control-agent-server api GET "/api/conversations/$CID2/git/changes" --query path="$F/guard/qa-escape" --expect 422 \
    --check detail eq 'path must be inside the conversation workspace' --save F15.scoped-guard/symlink
  control-agent-server api GET "/api/conversations/$CID2/git/diff" --query path="$F/guard/qa-escape/README.md" --expect 422
  control-agent-server api GET "/api/conversations/$CID2/git/diff" --query path=README.md --expect 422
  control-agent-server api GET "/api/conversations/$CID2/git/changes" --query path="$F/guard" --query path="$REPO" --expect 422 \
    --check detail eq 'path must be inside the conversation workspace' --save F15.scoped-guard/duplicate-path
  control-agent-server api GET "/api/conversations/$CID2/git/commits" --query path="$REPO" --expect 422
  control-agent-server api GET "/api/conversations/$CID2/git/commits/$C2/changes" --query path="$REPO" --expect 422
  control-agent-server api GET /api/git/changes --query path="$F/guard/qa-escape" --expect 200 --check . len-eq 2
  control-agent-server api GET /api/conversations/00000000-0000-4000-8000-000000000000/git/changes --query path="$REPO" \
    --expect 404 --check detail contains 'Conversation not found' --save F15.scoped-guard/unknown-conversation
  control-agent-server api GET /api/conversations/not-a-uuid/git/changes --query path="$REPO" --expect 422
  control-agent-server api GET /openapi.json --auth none --expect 200 --quiet \
    --check 'paths./api/git/repositories/search' exists \
    --check 'paths./api/conversations/{runtime_conversation_id}/git/changes' exists \
    --check 'paths./api/conversations/{runtime_conversation_id}/git/repositories/search' missing
  ```
  The workspace and a file in it are 200. Another directory, a sibling
  sharing the workspace's name as a prefix (`guard-sibling`), a `..` escape,
  a symlink inside the workspace that resolves outside it (as `path` and as a
  file below it), and a relative path are all
  `422 {"detail": "path must be inside the conversation workspace"}` on every
  scoped route, while the global route follows the same symlink. A repeated
  `path` (the workspace first, then an outside repository) is also 422: the
  guard and the handler both read the last value, so the guard cannot be
  sidestepped by sending a second `path`. An unknown
  conversation is 404, a malformed id 422, and repository search has no
  scoped variant: the OpenAPI document lists the global search and the scoped
  `changes` but no scoped search path.
- **After a restart (`F15.scoped-restart`).**
  ```sh
  control-agent-server restart
  control-agent-server api GET "/api/conversations/$CID/git/changes" --query path="$REPO" --expect 200 \
    --raw-out "$F/scoped-changes-restarted.json" --save F15.scoped-restart/changes
  cmp "$F/scoped-changes.json" "$F/scoped-changes-restarted.json"
  control-agent-server api GET "/api/conversations/$CID/git/commits" --query path="$REPO" --expect 200 --check commits.0.sha eq "$C2"
  control-agent-server doctor
  ```
  The restored conversation still binds its workspace; the scoped changes are
  byte-identical to before the restart.
- **Python SDK workspace (`F15.sdk-workspace`).** `RemoteWorkspace` with
  `working_dir` set to the fixture, once plain and once scoped to `CID`
  (`runtime_conversation_id`), through `exec`.
  ```sh
  cat > "$F/sdk_git.py" <<'PY'
  import os
  import sys
  from uuid import UUID

  import httpx

  from openhands.sdk.workspace.remote.base import RemoteWorkspace

  repo, cid = sys.argv[1], sys.argv[2]
  host, key = os.environ["AGENT_SERVER_URL"], os.environ["SESSION_API_KEY"]
  plain = RemoteWorkspace(host=host, api_key=key, working_dir=repo)
  scoped = RemoteWorkspace(host=host, api_key=key, working_dir=repo, runtime_conversation_id=UUID(cid))
  for ws in (plain, scoped):
      changes = [(c.status.value, c.path.as_posix()) for c in ws.git_changes(".")]
      assert changes == [("UPDATED", "README.md"), ("ADDED", "notes.txt")], changes
      diff = ws.git_diff("README.md")
      assert diff.original == "# QA fixture repo\n\nCreated by control-agent-server.", diff
      assert diff.modified == "# QA fixture repo\n\nModified, not committed.", diff
  try:
      scoped.git_changes("/")
  except httpx.HTTPStatusError as e:
      assert e.response.status_code == 422, e
  else:
      raise AssertionError("scoped git_changes('/') was not refused")
  print("SDK_GIT_OK")
  PY
  control-agent-server exec --expect-output SDK_GIT_OK --save F15.sdk-workspace/program -- uv run python "$F/sdk_git.py" "$REPO" "$CID"
  ```
  Relative paths (`"."`, `"README.md"`) are joined to `working_dir` before
  the call, both workspaces return the fixture's two changes and the README
  diff, and the scoped one raises a 422 `HTTPStatusError` for `/`.
- **TypeScript client (`F15.ts-client`).** `RemoteWorkspace.gitChanges` and
  `gitDiff` plain and with `conversationId`, and
  `GitClient.searchRepositories`, from the built client in
  `clients/typescript/dist` (built here when missing).
  ```sh
  test -f clients/typescript/dist/clients.js || (cd clients/typescript && npm ci && npm run build)
  cat > "$F/ts_git.mjs" <<'JS'
  import assert from 'node:assert/strict';
  import { resolve } from 'node:path';
  import { pathToFileURL } from 'node:url';

  const dist = (name) => pathToFileURL(resolve('clients/typescript/dist', name)).href;
  const { RemoteWorkspace } = await import(dist('index.js'));
  const { GitClient } = await import(dist('clients.js'));
  const [repo, cid, c1] = process.argv.slice(2);
  const host = process.env.AGENT_SERVER_URL;
  const apiKey = process.env.SESSION_API_KEY;
  for (const conversationId of [undefined, cid]) {
    const ws = new RemoteWorkspace({ host, apiKey, workingDir: repo, conversationId });
    assert.deepEqual(await ws.gitChanges(repo), [
      { status: 'UPDATED', path: 'README.md' },
      { status: 'ADDED', path: 'notes.txt' },
    ]);
    assert.deepEqual(await ws.gitChanges(repo, { ref: c1 }), [
      { status: 'UPDATED', path: 'README.md' },
      { status: 'ADDED', path: 'notes.txt' },
      { status: 'ADDED', path: 'src/util.py' },
    ]);
    const diff = await ws.gitDiff(`${repo}/README.md`);
    assert.equal(diff.modified, '# QA fixture repo\n\nModified, not committed.');
  }
  const scoped = new RemoteWorkspace({ host, apiKey, workingDir: repo, conversationId: cid });
  await assert.rejects(scoped.gitChanges('/'), /422|inside the conversation workspace/);
  const page = await new GitClient({ host, apiKey }).searchRepositories({ provider: 'github' });
  assert.deepEqual(page, { items: [], next_page_id: null, missing_token: true });
  console.log('TS_GIT_OK');
  JS
  control-agent-server exec --expect-output TS_GIT_OK --save F15.ts-client/program -- node "$F/ts_git.mjs" "$REPO" "$CID" "$C1"
  ```
  Both workspaces return the same changes and diff; `ref: C1` is passed
  through (it adds `src/util.py`, which the default base `HEAD` does not
  show, so a dropped `ref` would fail), the scoped one rejects `/` with the
  422, and
  `searchRepositories` returns the `missing_token` page (no token is stored
  yet at this point).
- **What the agent changed (`F15.agent-changes`).** A real model writes one
  file in a fresh copy of the fixture, then the scoped views show it.
  ```sh
  AREPO=$(control-agent-server fixture git-repo --name qa-f15-agent-repo --print-path)
  ACID=$(control-agent-server conversation start --workspace "$AREPO" --tools file_editor --no-autotitle \
    --prompt 'Use the file_editor tool to create the file qa-f15-agent.txt in the current working directory containing exactly: hi' \
    --wait --until finished --timeout 300 --print-id)
  control-agent-server conversation events "$ACID" --kinds ObservationEvent --contains qa-f15-agent.txt --expect-kind ObservationEvent
  control-agent-server api GET "/api/conversations/$ACID/git/changes" --query path="$AREPO" --expect 200 --check . len-eq 3 \
    --check 2.status eq ADDED --check 2.path eq qa-f15-agent.txt --save F15.agent-changes/changes
  control-agent-server api GET "/api/conversations/$ACID/git/diff" --query path="$AREPO/qa-f15-agent.txt" --expect 200 \
    --check original eq '' --check modified eq hi --save F15.agent-changes/diff
  ```
  The file editor's observation names the file; `changes` adds
  `ADDED qa-f15-agent.txt` after the fixture's two entries, and its diff is
  `""` against `hi`.
- **Token lookup (`F15.repo-search-token`).** No token, then each of two
  accepted secret names. A token's presence is observed without the network:
  `page_id` is only parsed once a token was found.
  ```sh
  control-agent-server api GET /api/git/repositories/search --query provider=github --expect 200 \
    --check items len-eq 0 --check next_page_id eq null --check missing_token eq true --save F15.repo-search-token/none
  control-agent-server api GET /api/git/repositories/search --query provider=github --query page_id=abc --expect 200 \
    --check missing_token eq true
  control-agent-server api PUT /api/settings/secrets --json '{"name": "github_token", "value": "qa-f15-not-a-real-token"}' --expect 200
  control-agent-server api GET /api/git/repositories/search --query provider=github --query page_id=abc --expect 400 \
    --check detail eq 'Invalid repository page_id' --save F15.repo-search-token/github-token
  control-agent-server api GET /api/git/repositories/search --query provider=github --query page_id=1:-1 --expect 400
  control-agent-server api DELETE /api/settings/secrets/github_token --expect 200
  control-agent-server api PUT /api/settings/secrets --json '{"name": "GH_TOKEN", "value": "qa-f15-not-a-real-token"}' --expect 200
  control-agent-server api GET /api/git/repositories/search --query provider=github --query page_id=0 --expect 400 \
    --check detail eq 'Invalid repository page_id' --save F15.repo-search-token/gh-token
  control-agent-server api DELETE /api/settings/secrets/GH_TOKEN --expect 200
  control-agent-server api GET /api/git/repositories/search --query provider=github --query page_id=abc --expect 200 \
    --check missing_token eq true --save F15.repo-search-token/deleted
  ```
  Without a token the answer is `missing_token: true` and a garbage `page_id`
  is ignored; with `github_token` or `GH_TOKEN` stored the same `page_id` is
  400 (no request reaches GitHub); after the delete it is `missing_token`
  again.
- **Provider and parameter validation (`F15.repo-search-errors`).**
  ```sh
  control-agent-server api GET /api/git/repositories/search --query provider=gitlab --expect 400 \
    --check detail eq "Repository discovery is not supported for provider 'gitlab'" --save F15.repo-search-errors/gitlab
  control-agent-server api GET /api/git/repositories/search --query provider=bitbucket --expect 400
  control-agent-server api GET /api/git/repositories/search --query provider=qa-nope --expect 422 --check detail.0.loc contains provider
  control-agent-server api GET /api/git/repositories/search --expect 422 --check detail.0.loc contains provider
  control-agent-server api GET /api/git/repositories/search --query provider=github --query limit=0 --expect 422
  control-agent-server api GET /api/git/repositories/search --query provider=github --query limit=101 --expect 422
  ```
  `gitlab` and `bitbucket` are known providers without discovery (400); an
  unknown or missing provider and `limit` 0 or 101 are 422.
- **GitHub unreachable (`F15.repo-search-unreachable`).** Store a token, then
  restart the server with its HTTPS proxy pointed at a closed port, so the
  call to `api.github.com` fails on any machine; restore afterwards.
  ```sh
  control-agent-server api PUT /api/settings/secrets --json '{"name": "github_token", "value": "qa-f15-not-a-real-token"}' --expect 200
  control-agent-server restart --env LITELLM_LOCAL_MODEL_COST_MAP=True --env HTTPS_PROXY=http://127.0.0.1:9 --env https_proxy=http://127.0.0.1:9 \
    --env NO_PROXY=localhost --env no_proxy=localhost
  control-agent-server api GET /api/git/repositories/search --query provider=github --expect 502 \
    --check detail eq 'Internal Server Error' --check exception eq '502: GitHub request failed' \
    --check . not-contains qa-f15-not-a-real-token --save F15.repo-search-unreachable/dead-proxy
  control-agent-server api DELETE /api/settings/secrets/github_token --expect 200
  control-agent-server restart --reset-config
  control-agent-server api GET /api/git/repositories/search --query provider=github --expect 200 --check missing_token eq true
  control-agent-server doctor
  ```
  502 with the server's masked 5xx body
  (`{"detail": "Internal Server Error", "exception": "502: GitHub request failed"}`),
  without the token. `restart --reset-config` drops the dead proxy again
  (the run has no launch flags to lose), and the search is back to
  `missing_token` once the secret is deleted.
- **GitHub timeout (`F15.repo-search-timeout`).** A local listener that
  accepts connections and never answers stands in for the HTTPS proxy, so the
  call to GitHub hits the server's own 15 s timeout (the timer is under test,
  so the bullet measures the wait). The listener is plain `python3`, started
  in the background and killed at the end.
  ```sh
  python3 -c 'import socket, time; s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen(8); print(s.getsockname()[1], flush=True); time.sleep(90)' \
    > "$F/hang-port" 2>/dev/null < /dev/null &
  HANG_PID=$!
  for i in $(seq 50); do test -s "$F/hang-port" && break; sleep 0.1; done
  HANG="http://127.0.0.1:$(cat "$F/hang-port")"
  control-agent-server api PUT /api/settings/secrets --json '{"name": "github_token", "value": "qa-f15-not-a-real-token"}' --expect 200
  control-agent-server restart --env LITELLM_LOCAL_MODEL_COST_MAP=True --env HTTPS_PROXY="$HANG" --env https_proxy="$HANG" --env NO_PROXY=localhost --env no_proxy=localhost
  T0=$SECONDS
  control-agent-server api GET /api/git/repositories/search --query provider=github --expect 504 --expect-max-ms 30000 \
    --check detail eq 'Internal Server Error' --check exception eq '504: GitHub request timed out' \
    --check . not-contains qa-f15-not-a-real-token --save F15.repo-search-timeout/silent-proxy
  test $((SECONDS - T0)) -ge 14
  kill "$HANG_PID"
  control-agent-server api DELETE /api/settings/secrets/github_token --expect 200
  control-agent-server restart --reset-config
  control-agent-server doctor
  ```
  504 after about 15 s (between 14 and 30), with the masked 5xx body
  `{"detail": "Internal Server Error", "exception": "504: GitHub request timed out"}`
  and no token in it.
- **Live GitHub listing (`F15.repo-search-github`), blocked: needs `QA_GITHUB_TOKEN` and egress to `api.github.com`.**
  Needs: `network`

  Set `$QA_GITHUB_TOKEN` to a GitHub token with read access to at least three
  repositories, including one named `agent-sdk`. Egress must allow
  `GET https://api.github.com/user/repos`. The token travels through stdin;
  the command-scoped `OPENHANDS_API_KEY` also registers that value with the
  CLI's redactor, so neither the exchange nor a failure prints it. This
  recipe only reads GitHub; its settings writes are on the owned local run.
  ```sh
  : "${QA_GITHUB_TOKEN:?Set a repository-read token before running this recipe}"
  trap 'control-agent-server api DELETE /api/settings/secrets/github_token --expect 200 >/dev/null 2>&1 || true' EXIT
  python3 -c 'import json, os; print(json.dumps({"name":"github_token","value":os.environ["QA_GITHUB_TOKEN"]}))' \
    | env OPENHANDS_API_KEY="$QA_GITHUB_TOKEN" control-agent-server api PUT /api/settings/secrets --stdin --expect 200 --quiet
  NEXT=$(control-agent-server api GET /api/git/repositories/search --query provider=github --query limit=2 --expect 200 \
    --check missing_token eq false --check items len-eq 2 --check items.0.git_provider eq github \
    --check next_page_id eq 1:2 --save F15.repo-search-github/page-1 --field next_page_id)
  control-agent-server api GET /api/git/repositories/search --query provider=github --query limit=2 --query page_id="$NEXT" \
    --expect 200 --check items len-ge 1 --save F15.repo-search-github/page-2
  control-agent-server api GET /api/git/repositories/search --query provider=github --query query=AGENT-SDK --query limit=5 \
    --expect 200 --check items.0.full_name matches '(?i)agent-sdk'
  control-agent-server api DELETE /api/settings/secrets/github_token --expect 200
  trap - EXIT
  ```
  Two repositories per page with a `1:2` cursor (page 1, offset 2) that
  continues the listing and a case-insensitive `query` match on `full_name`.
  Some managed egress proxies inject credentials even when a request supplies
  an invalid token; use the deterministic provider rejection below to prove
  the server's 401 behavior independently of that environment policy.
- **Rejected provider token (`F15.repo-search-rejected-token`).** A local TLS
  fixture receives the server's GitHub request through an owned CONNECT proxy
  and returns a provider 401. It never contacts GitHub and uses only a fake
  token; the preceding recipe proves the real provider's successful path.
  ```sh
  cat > "$F/reject-github.py" <<'PY'
  import datetime, json, pathlib, socketserver, ssl, sys
  from cryptography import x509
  from cryptography.hazmat.primitives import hashes, serialization
  from cryptography.hazmat.primitives.asymmetric import rsa
  from cryptography.x509.oid import NameOID
  root = pathlib.Path(sys.argv[1])
  key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
  name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'api.github.com')])
  now = datetime.datetime.now(datetime.timezone.utc)
  cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
      .public_key(key.public_key()).serial_number(x509.random_serial_number())
      .not_valid_before(now - datetime.timedelta(minutes=1))
      .not_valid_after(now + datetime.timedelta(days=1))
      .add_extension(x509.SubjectAlternativeName([x509.DNSName('api.github.com')]), critical=False)
      .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
      .sign(key, hashes.SHA256()))
  (root / 'reject-cert.pem').write_bytes(cert.public_bytes(serialization.Encoding.PEM))
  (root / 'reject-key.pem').write_bytes(key.private_bytes(serialization.Encoding.PEM,
      serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
  context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
  context.load_cert_chain(root / 'reject-cert.pem', root / 'reject-key.pem')
  def headers(conn):
      value = b''
      while b'\r\n\r\n' not in value:
          chunk = conn.recv(4096)
          if not chunk: raise ConnectionError('incomplete request')
          value += chunk
      return value.decode('latin1')
  class Handler(socketserver.BaseRequestHandler):
      def handle(self):
          if not headers(self.request).startswith('CONNECT api.github.com:443 '):
              self.request.sendall(b'HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
              return
          self.request.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
          with context.wrap_socket(self.request, server_side=True) as conn:
              request = headers(conn)
              assert request.startswith('GET /user/repos?')
              assert 'authorization: bearer qa-f15-rejected-token' in request.lower()
              (root / 'reject-observed.json').write_text(json.dumps({'request': 'GET /user/repos', 'fake_token_received': True, 'returned_status': 401}))
              body = b'{"message":"Bad credentials"}'
              conn.sendall(b'HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\nContent-Length: ' + str(len(body)).encode() + b'\r\nConnection: close\r\n\r\n' + body)
  with socketserver.ThreadingTCPServer(('127.0.0.1', 0), Handler) as server:
      (root / 'reject-port').write_text(str(server.server_address[1]))
      server.serve_forever()
  PY
  uv run --quiet python "$F/reject-github.py" "$F" > "$F/reject-log" 2>&1 &
  REJECT_PID=$!
  trap 'kill "$REJECT_PID" 2>/dev/null || true; control-agent-server api DELETE /api/settings/secrets/github_token --expect 200 >/dev/null 2>&1 || true; control-agent-server restart --reset-config >/dev/null 2>&1 || true' EXIT
  for i in $(seq 1 100); do test -s "$F/reject-port" && break; sleep 0.1; done
  REJECT_PROXY="http://127.0.0.1:$(cat "$F/reject-port")"
  control-agent-server api PUT /api/settings/secrets --json '{"name":"github_token","value":"qa-f15-rejected-token"}' --expect 200
  control-agent-server restart --env LITELLM_LOCAL_MODEL_COST_MAP=True --env HTTPS_PROXY="$REJECT_PROXY" --env https_proxy="$REJECT_PROXY" \
    --env HTTP_PROXY="$REJECT_PROXY" --env http_proxy="$REJECT_PROXY" \
    --env "SSL_CERT_FILE=$F/reject-cert.pem" --env NO_PROXY=localhost,127.0.0.1 --env no_proxy=localhost,127.0.0.1
  control-agent-server doctor
  control-agent-server api GET /api/git/repositories/search --query provider=github --expect 401 \
    --check detail eq 'GitHub request failed' --check . not-contains qa-f15-rejected-token --save F15.repo-search-rejected-token/rejected
  control-agent-server assert --json "$F/reject-observed.json" --check request eq 'GET /user/repos' \
    --check fake_token_received eq true --check returned_status eq 401
  cp "$F/reject-observed.json" "$AGENT_SERVER_VERIFY_RUN/evidence/F15.repo-search-rejected-token/provider.json"
  control-agent-server api DELETE /api/settings/secrets/github_token --expect 200
  kill "$REJECT_PID"
  wait "$REJECT_PID" || true
  control-agent-server restart --reset-config
  control-agent-server doctor
  trap - EXIT
  ```
  The fixture confirms that the fake credential reached the provider and that
  it returned 401. The live server preserves that status and returns only its
  generic error. Source policy also preserves 403, maps other 4xx to 400 and
  5xx to 502; connection failure and timeout are covered above.

- **Pull-request status without a token (`F15.pr-status-token`).** No GitHub
  secret is stored at this point (the search bullets deleted theirs), so the
  route answers before any network call.
  ```sh
  control-agent-server api GET /api/git/repositories/search --query provider=github --expect 200 --check missing_token eq true
  control-agent-server api GET /api/git/repositories/qa/f15/pull-requests/1 --query provider=github --expect 409 \
    --check detail.code eq missing_provider_token --check detail.message eq 'No github token is configured' \
    --save F15.pr-status-token/missing
  ```
  409 with `{"detail": {"code": "missing_provider_token", "message": "No github token is configured"}}`,
  so a client can hide the badge instead of showing an error.
- **Pull-request status validation (`F15.pr-status-errors`).** Still no token:
  every refusal here comes before the token lookup. `.` and `..` are sent
  percent-encoded, because an HTTP client collapses a literal `..` segment
  before sending (the request would then be a 404 on another path).
  ```sh
  P=/api/git/repositories/qa/f15/pull-requests
  control-agent-server api GET "$P/1" --query provider=gitlab --expect 400 \
    --check detail eq "Pull requests are not supported for provider 'gitlab'" --save F15.pr-status-errors/gitlab
  for PROVIDER in bitbucket azure_devops bitbucket_data_center; do
    control-agent-server api GET "$P/1" --query provider="$PROVIDER" --expect 400 \
      --check detail eq "Pull requests are not supported for provider '$PROVIDER'"
  done
  control-agent-server api GET "$P/1" --expect 422 --check detail.0.loc eq '["query", "provider"]' --save F15.pr-status-errors/no-provider
  control-agent-server api GET "$P/1" --query provider=qa-nope --expect 422 --check detail.0.type eq enum
  control-agent-server api GET "$P/0" --query provider=github --expect 422 \
    --check detail.0.loc eq '["path", "number"]' --check detail.0.type eq greater_than_equal --save F15.pr-status-errors/number-0
  control-agent-server api GET "$P/-1" --query provider=github --expect 422 --check detail.0.type eq greater_than_equal
  control-agent-server api GET "$P/x" --query provider=github --expect 422 --check detail.0.type eq int_parsing
  control-agent-server api GET /api/git/repositories/%2E%2E/f15/pull-requests/1 --query provider=github --expect 422 \
    --check detail eq "'owner' and 'repo' must not be '.' or '..'" --save F15.pr-status-errors/dot-dot-owner
  control-agent-server api GET /api/git/repositories/qa/%2E/pull-requests/1 --query provider=github --expect 422 \
    --check detail eq "'owner' and 'repo' must not be '.' or '..'"
  control-agent-server api GET '/api/git/repositories/qa~x/f15/pull-requests/1' --query provider=github --expect 422 \
    --check detail.0.loc eq '["path", "owner"]' --check detail.0.type eq string_pattern_mismatch --save F15.pr-status-errors/bad-owner
  control-agent-server api GET /api/git/repositories/qa/f15%20x/pull-requests/1 --query provider=github --expect 422 \
    --check detail.0.loc eq '["path", "repo"]' --check detail.0.type eq string_pattern_mismatch
  control-agent-server api GET "$P/1" --query provider=github --expect 409 --check detail.code eq missing_provider_token
  ```
  Unsupported providers are 400 with the provider named; FastAPI's 422 names
  the offending `loc`; the dot segments get the handler's own 422 string. The
  last call is the positive control: the same path with `github` reaches the
  token lookup.
- **GitHub unreachable for pull-request status (`F15.pr-status-unreachable`).**
  The `F15.repo-search-unreachable` dead proxy, for this route.
  ```sh
  control-agent-server api PUT /api/settings/secrets --json '{"name": "GITHUB_TOKEN", "value": "qa-f15-pr-token"}' --expect 200
  control-agent-server restart --env LITELLM_LOCAL_MODEL_COST_MAP=True --env HTTPS_PROXY=http://127.0.0.1:9 --env https_proxy=http://127.0.0.1:9 \
    --env NO_PROXY=localhost --env no_proxy=localhost
  control-agent-server api GET /api/git/repositories/qa/f15/pull-requests/1 --query provider=github --expect 502 \
    --check detail eq 'Internal Server Error' --check exception eq '502: GitHub request failed' \
    --check . not-contains qa-f15-pr-token --save F15.pr-status-unreachable/dead-proxy
  control-agent-server api DELETE /api/settings/secrets/GITHUB_TOKEN --expect 200
  control-agent-server restart --reset-config
  control-agent-server api GET /api/git/repositories/qa/f15/pull-requests/1 --query provider=github --expect 409 \
    --check detail.code eq missing_provider_token
  control-agent-server doctor
  ```
  502 with the masked 5xx body
  (`{"detail": "Internal Server Error", "exception": "502: GitHub request failed"}`)
  and no token; 409 again once the secret is deleted and the proxy dropped.
- **Pull-request state and CI result (`F15.pr-status-state`).** Translated: a
  local TLS stand-in for `api.github.com` (an owned CONNECT proxy with a
  self-signed certificate the server trusts through `SSL_CERT_FILE`, as in
  `F15.repo-search-rejected-token`) serves scripted pull requests under owner
  `qa`, one repository per scenario, and records what the server asked for in
  `pr-observed.json`. It runs as the helper `qa-f15-github`, which the next two
  bullets reuse; `F15.pr-status-timeout` stops it.
  ```sh
  cat > "$F/pr-github.py" <<'PY'
  import datetime, json, pathlib, socketserver, ssl, sys, threading, time
  from cryptography import x509
  from cryptography.hazmat.primitives import hashes, serialization
  from cryptography.hazmat.primitives.asymmetric import rsa
  from cryptography.x509.oid import NameOID
  root = pathlib.Path(sys.argv[1])
  key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
  name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'api.github.com')])
  now = datetime.datetime.now(datetime.timezone.utc)
  cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
      .public_key(key.public_key()).serial_number(x509.random_serial_number())
      .not_valid_before(now - datetime.timedelta(minutes=1))
      .not_valid_after(now + datetime.timedelta(days=1))
      .add_extension(x509.SubjectAlternativeName([x509.DNSName('api.github.com')]), critical=False)
      .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
      .sign(key, hashes.SHA256()))
  (root / 'pr-cert.pem').write_bytes(cert.public_bytes(serialization.Encoding.PEM))
  (root / 'pr-key.pem').write_bytes(key.private_bytes(serialization.Encoding.PEM,
      serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
  context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
  context.load_cert_chain(root / 'pr-cert.pem', root / 'pr-key.pem')
  SHA = {'ok': 'a' * 40, 'merged': 'b' * 40, 'closed': 'c' * 40, 'draft': 'd' * 40,
         'status-fail': 'e' * 40, 'many': 'f' * 40, 'checks-boom': '1' * 40}
  def pr(repo, number, **extra):
      body = {'number': number, 'state': 'open', 'draft': False, 'merged': False, 'merged_at': None,
              'title': f'QA {repo}', 'html_url': f'https://github.com/qa/{repo}/pull/{number}',
              'head': {'sha': SHA.get(repo)}}
      body.update(extra)
      return body
  PULLS = {'ok': pr('ok', 1), 'merged': pr('merged', 2, state='closed', merged=True, merged_at='2026-11-10T00:00:00Z'),
           'closed': pr('closed', 3, state='closed'), 'draft': pr('draft', 4, draft=True),
           'status-fail': pr('status-fail', 5), 'nohead': pr('nohead', 6, head={}), 'many': pr('many', 7),
           'checks-boom': pr('checks-boom', 8)}
  def run(status='completed', conclusion='success'):
      return {'status': status, 'conclusion': conclusion}
  RUNS = {'ok': [run(), run(conclusion='skipped')], 'merged': [], 'closed': [run(), run(conclusion='failure')],
          'draft': [run(status='in_progress', conclusion=None)], 'status-fail': [run(status='queued', conclusion=None)]}
  STATUSES = {'ok': [{'state': 'success'}], 'merged': [], 'closed': [], 'draft': [{'state': 'success'}],
              'status-fail': [{'state': 'success'}, {'state': 'error'}], 'many': [], 'checks-boom': []}
  ERRORS = {'gone': (404, {}), 'badtoken': (401, {}), 'forbidden': (403, {}),
            'ratelimit': (403, {'X-RateLimit-Remaining': '0', 'Retry-After': '42'}),
            'toomany': (429, {'Retry-After': '7'}), 'boom': (500, {}), 'unproc': (422, {})}
  lock = threading.Lock()
  observed = {'requests': 0, 'bad_auth': 0, 'api_version': None, 'accept': None, 'count': {}, 'many_pages': []}
  def record(repo, kind, headers, query):
      with lock:
          observed['requests'] += 1
          if headers.get('authorization') != 'Bearer qa-f15-pr-token':
              observed['bad_auth'] += 1
          observed['api_version'] = headers.get('x-github-api-version')
          observed['accept'] = headers.get('accept')
          per = observed['count'].setdefault(repo, {})
          per[kind] = per.get(kind, 0) + 1
          if repo == 'many' and kind == 'check_runs':
              observed['many_pages'].append(query)
          tmp = root / 'pr-observed.json.tmp'
          tmp.write_text(json.dumps(observed, indent=1, sort_keys=True))
          tmp.replace(root / 'pr-observed.json')
  def read_head(conn):
      value = b''
      while b'\r\n\r\n' not in value:
          chunk = conn.recv(4096)
          if not chunk: raise ConnectionError('incomplete request')
          value += chunk
      lines = value.decode('latin1').split('\r\n')
      headers = {}
      for line in lines[1:]:
          if ':' in line:
              k, v = line.split(':', 1)
              headers[k.strip().lower()] = v.strip()
      return lines[0], headers
  def reply(conn, status, body, headers=None):
      data = json.dumps(body).encode()
      extra = ''.join(f'{k}: {v}\r\n' for k, v in (headers or {}).items())
      conn.sendall(f'HTTP/1.1 {status} QA\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\n{extra}Connection: close\r\n\r\n'.encode() + data)
  def answer(conn, line, headers):
      method, target, _ = line.split(' ', 2)
      path, _, query = target.partition('?')
      parts = path.strip('/').split('/')
      if method != 'GET' or len(parts) < 5 or parts[:2] != ['repos', 'qa']:
          return reply(conn, 404, {'message': 'Not Found'})
      repo = parts[2]
      if parts[3] == 'pulls':
          record(repo, 'pulls', headers, query)
          if repo == 'slow':
              time.sleep(20)
          if repo in ERRORS:
              status, extra = ERRORS[repo]
              return reply(conn, status, {'message': 'qa'}, extra)
          if repo in PULLS:
              return reply(conn, 200, PULLS[repo])
          return reply(conn, 404, {'message': 'Not Found'})
      if parts[3] == 'commits' and parts[-1] == 'check-runs':
          record(repo, 'check_runs', headers, query)
          if repo == 'checks-boom':
              return reply(conn, 500, {'message': 'qa'})
          if repo == 'many':
              return reply(conn, 200, {'total_count': 600, 'check_runs': [run() for _ in range(100)]})
          runs = RUNS.get(repo, [])
          return reply(conn, 200, {'total_count': len(runs), 'check_runs': runs})
      if parts[3] == 'commits' and parts[-1] == 'status':
          record(repo, 'status', headers, query)
          return reply(conn, 200, {'state': 'pending', 'statuses': STATUSES.get(repo, [])})
      return reply(conn, 404, {'message': 'Not Found'})
  class Handler(socketserver.BaseRequestHandler):
      def handle(self):
          line, _ = read_head(self.request)
          if not line.startswith('CONNECT api.github.com:443 '):
              self.request.sendall(b'HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
              return
          self.request.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
          try:
              with context.wrap_socket(self.request, server_side=True) as conn:
                  answer(conn, *read_head(conn))
          except (OSError, ConnectionError):
              pass
  class Server(socketserver.ThreadingTCPServer):
      daemon_threads = True
  with Server(('127.0.0.1', 0), Handler) as server:
      (root / 'pr-port').write_text(str(server.server_address[1]))
      server.serve_forever()
  PY
  rm -f "$F/pr-port" "$F/pr-observed.json"
  control-agent-server helper start --name qa-f15-github -- uv run --quiet python "$F/pr-github.py" "$F"
  for i in $(seq 1 100); do test -s "$F/pr-port" && break; sleep 0.1; done
  PR_PROXY="http://127.0.0.1:$(cat "$F/pr-port")"
  control-agent-server api PUT /api/settings/secrets --json '{"name": "GITHUB_TOKEN", "value": "qa-f15-pr-token"}' --expect 200
  control-agent-server restart --env LITELLM_LOCAL_MODEL_COST_MAP=True --env HTTPS_PROXY="$PR_PROXY" --env https_proxy="$PR_PROXY" \
    --env HTTP_PROXY="$PR_PROXY" --env http_proxy="$PR_PROXY" \
    --env "SSL_CERT_FILE=$F/pr-cert.pem" --env NO_PROXY=localhost,127.0.0.1 --env no_proxy=localhost,127.0.0.1
  control-agent-server doctor
  PR=/api/git/repositories/qa
  control-agent-server api GET "$PR/ok/pull-requests/1" --query provider=github --expect 200 \
    --check git_provider eq github --check repository eq qa/ok --check number eq 1 --check state eq open \
    --check draft eq false --check title eq 'QA ok' --check url eq https://github.com/qa/ok/pull/1 \
    --check head_sha eq aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa --check checks eq success --save F15.pr-status-state/open-success
  control-agent-server api GET "$PR/merged/pull-requests/2" --query provider=github --expect 200 \
    --check state eq merged --check checks eq none --save F15.pr-status-state/merged-none
  control-agent-server api GET "$PR/closed/pull-requests/3" --query provider=github --expect 200 \
    --check state eq closed --check checks eq failure --save F15.pr-status-state/closed-failure
  control-agent-server api GET "$PR/draft/pull-requests/4" --query provider=github --expect 200 \
    --check state eq open --check draft eq true --check checks eq pending --save F15.pr-status-state/draft-pending
  control-agent-server api GET "$PR/status-fail/pull-requests/5" --query provider=github --expect 200 \
    --check checks eq failure --save F15.pr-status-state/status-error-wins
  control-agent-server api GET "$PR/nohead/pull-requests/6" --query provider=github --expect 200 \
    --check head_sha eq null --check checks eq none --save F15.pr-status-state/no-head
  control-agent-server api GET "$PR/many/pull-requests/7" --query provider=github --expect 200 \
    --check checks eq pending --save F15.pr-status-state/too-many-check-runs
  control-agent-server assert --json "$F/pr-observed.json" --check bad_auth eq 0 --check api_version eq 2022-11-28 \
    --check accept eq application/vnd.github+json --check count.ok.pulls eq 1 --check count.ok.check_runs eq 1 \
    --check count.ok.status eq 1 --check count.nohead.pulls eq 1 --check count.nohead.check_runs missing \
    --check count.many.check_runs eq 5 --check many_pages.0 eq 'per_page=100&page=1' --check many_pages.4 eq 'per_page=100&page=5'
  cp "$F/pr-observed.json" "$AGENT_SERVER_VERIFY_RUN/evidence/F15.pr-status-state/provider.json"
  control-agent-server api DELETE /api/settings/secrets/GITHUB_TOKEN --expect 200
  control-agent-server api GET "$PR/ok/pull-requests/1" --query provider=github --expect 409 --check detail.code eq missing_provider_token
  control-agent-server api PUT /api/settings/secrets --json '{"name": "github", "value": "qa-f15-pr-token"}' --expect 200
  control-agent-server api GET "$PR/ok/pull-requests/1" --query provider=github --expect 200 --check checks eq success \
    --save F15.pr-status-state/token-name-github
  control-agent-server assert --json "$F/pr-observed.json" --check bad_auth eq 0 --check count.ok.pulls eq 2
  ```
  Each scenario's `state`, `draft`, `head_sha` and `checks`: `success` from
  completed successful or skipped runs plus a successful status, `none` with
  neither, `failure` from a failed run or an `error` status (even beside a
  queued run), `pending` from an in-progress run, and `pending` when GitHub
  reports 600 runs (the server reads five pages of 100, then stops). Without
  a head SHA no commit endpoints are called. Every request carried the stored
  token as `Bearer`, `X-GitHub-Api-Version: 2022-11-28` and the GitHub JSON
  `Accept`; deleting `GITHUB_TOKEN` gives 409 although the stand-in is still
  up, and the lowest-priority name `github` is picked up again. The `github`
  secret stays for the next two bullets.
- **Provider errors for pull-request status (`F15.pr-status-provider-errors`).**
  The same stand-in answers per repository with GitHub's error statuses.
  Requires: `F15.pr-status-state`
  ```sh
  control-agent-server api GET "$PR/gone/pull-requests/1" --query provider=github --expect 404 \
    --check detail eq 'GitHub did not find it' --save F15.pr-status-provider-errors/not-found
  control-agent-server api GET "$PR/ratelimit/pull-requests/1" --query provider=github --expect 429 \
    --check detail eq 'GitHub rate limit reached' --check-header retry-after eq 42 --save F15.pr-status-provider-errors/rate-limit-403
  control-agent-server api GET "$PR/toomany/pull-requests/1" --query provider=github --expect 429 \
    --check detail eq 'GitHub rate limit reached' --check-header retry-after eq 7 --save F15.pr-status-provider-errors/rate-limit-429
  control-agent-server api GET "$PR/badtoken/pull-requests/1" --query provider=github --expect 502 \
    --check detail eq 'Internal Server Error' --check exception eq '502: GitHub rejected the configured token' \
    --check . not-contains qa-f15-pr-token --save F15.pr-status-provider-errors/rejected-401
  control-agent-server api GET "$PR/forbidden/pull-requests/1" --query provider=github --expect 502 \
    --check exception eq '502: GitHub rejected the configured token' --check . not-contains qa-f15-pr-token
  control-agent-server api GET "$PR/boom/pull-requests/1" --query provider=github --expect 502 \
    --check detail eq 'Internal Server Error' --check exception eq '502: GitHub request failed' --save F15.pr-status-provider-errors/server-error
  control-agent-server api GET "$PR/checks-boom/pull-requests/8" --query provider=github --expect 502 \
    --check exception eq '502: GitHub request failed' --save F15.pr-status-provider-errors/check-runs-error
  control-agent-server api GET "$PR/unproc/pull-requests/1" --query provider=github --expect 400 \
    --check detail eq 'GitHub request failed' --check . not-contains qa-f15-pr-token --save F15.pr-status-provider-errors/other-4xx
  control-agent-server assert --json "$F/pr-observed.json" --check bad_auth eq 0 --check count.gone.pulls eq 1 \
    --check count.checks-boom.check_runs eq 1 --check count.boom.check_runs missing
  ```
  404 stays 404 (`GitHub did not find it`); a 403 with
  `X-RateLimit-Remaining: 0` and a 429 both become 429 and carry GitHub's
  `Retry-After` (42 and 7); 401 and a plain 403 become 502 so a client never
  mistakes them for its own session key being wrong; GitHub 500 (on the pull
  request or on its check runs) is 502 and 422 is 400. The 5xx bodies are
  masked (`Internal Server Error`, reason in `exception`), and none contains
  the token.
- **Pull-request status timeout (`F15.pr-status-timeout`).** The stand-in holds
  the `qa/slow` pull request for 20 s, so the server's own 15 s timeout fires
  (the timer is under test, so the bullet measures the wait). Then the
  stand-in, the secret and the proxy settings are removed.
  Requires: `F15.pr-status-state`
  ```sh
  T0=$SECONDS
  control-agent-server api GET "$PR/slow/pull-requests/1" --query provider=github --expect 504 --expect-max-ms 30000 \
    --check detail eq 'Internal Server Error' --check exception eq '504: GitHub request timed out' \
    --check . not-contains qa-f15-pr-token --save F15.pr-status-timeout/slow
  test $((SECONDS - T0)) -ge 14
  control-agent-server helper stop qa-f15-github
  control-agent-server api DELETE /api/settings/secrets/github --expect 200
  control-agent-server restart --reset-config
  control-agent-server api GET "$PR/ok/pull-requests/1" --query provider=github --expect 409 --check detail.code eq missing_provider_token
  control-agent-server doctor
  ```
  504 after about 15 s (between 14 and 30) with
  `{"detail": "Internal Server Error", "exception": "504: GitHub request timed out"}`;
  afterwards the run is back to no token and no proxy (409).
- **Live pull-request status (`F15.pr-status-github`), blocked: needs `QA_GITHUB_TOKEN` and egress to `api.github.com`.**
  Needs: `network`

  Set `$QA_GITHUB_TOKEN` to a GitHub token that can read the public
  `OpenHands/agent-sdk` repository. Pull request 6704 (the one that added this
  route) is merged, so its state is fixed; its CI result is whatever GitHub
  reports, so only the value set is checked. The token travels through stdin
  and is registered with the redactor as in `F15.repo-search-github`.
  ```sh
  : "${QA_GITHUB_TOKEN:?Set a repository-read token before running this recipe}"
  trap 'control-agent-server api DELETE /api/settings/secrets/github_token --expect 200 >/dev/null 2>&1 || true' EXIT
  python3 -c 'import json, os; print(json.dumps({"name":"github_token","value":os.environ["QA_GITHUB_TOKEN"]}))' \
    | env OPENHANDS_API_KEY="$QA_GITHUB_TOKEN" control-agent-server api PUT /api/settings/secrets --stdin --expect 200 --quiet
  control-agent-server api GET /api/git/repositories/OpenHands/agent-sdk/pull-requests/6704 --query provider=github --expect 200 \
    --check state eq merged --check number eq 6704 --check repository eq OpenHands/agent-sdk \
    --check head_sha matches '^[0-9a-f]{40}$' --check checks matches '^(success|failure|pending|none)$' \
    --check url eq https://github.com/OpenHands/agent-sdk/pull/6704 --save F15.pr-status-github/merged
  control-agent-server api DELETE /api/settings/secrets/github_token --expect 200
  trap - EXIT
  ```
  `merged`, a 40-hex head SHA and one of the four `checks` values.

## Gotchas

- Agent Canvas does not call the pull-request status route yet, and it pins Agent Server 1.61.0, which predates it; the Canvas follow-up is [OpenHands/OpenHands#19644](https://github.com/OpenHands/OpenHands/issues/19644).
- `changes` and `diff` without `ref` use the *display* base policy
  (`get_valid_ref(..., purpose="display")`), which differs from the *export*
  policy of `GET /api/file/archive` (`git-delta`): on a remote-less fixture
  the Changes tab compares against `HEAD` while the archive patch is against
  the empty tree. Do not expect them to agree.
- A repository with an `origin` but no `origin/HEAD` makes base detection run
  `git remote show origin`, a network call with a 30 s timeout. Use
  remote-less fixtures or a local bare remote cloned with `git clone` (which
  records `origin/HEAD`), as `F15.changes-base` does.
- A non-repository `path` is not an error: `changes` is `[]` (unless a
  repository sits directly below it, `F15.changes-repo-below-path`), commits are
  empty and `diff` is `{"original": null, "modified": null}` (null, not `""`).
  A missing file inside a repository is 400, and so is a file over 1 MiB.
- "Not a repository" means no ancestor holds a `.git`: git searches upward
  and `diff` walks up in Python. A stray `.git` above the runs home (for
  example a `git init` that ran in `/tmp`) turns every fixture into part of
  that repository: `F15.non-repo` then lists `x.txt` as `ADDED` and
  `F15.changes-repo-below-path` passes for the wrong reason. The
  Preconditions block refuses such a run; launch with
  `AGENT_SERVER_VERIFY_HOME` outside the enclosing repository (for example
  under `/var/tmp`) or have its owner remove the stray `.git`.
- A relative `path` on the global routes resolves against the server
  process's working directory (the run directory for `launch`); always send
  absolute paths. The SDK joins relative paths to `working_dir` before
  calling.
- Both diff sides drop the final newline and line endings are normalized
  (`\r\n` becomes `\n`, so a file whose only change is LF to CRLF is listed as
  `UPDATED` but diffs to identical sides). Other leading and trailing
  whitespace is kept on both sides (`F15.diff-whitespace`); the commit-mode
  diff strips it from both.
- `diff` on a directory inside a repository is not refused: it returns
  `git show`'s tree listing (`"tree <sha>:src\n\napp.py\nutil.py"`) as
  `original` and `""` as `modified`.
- Nested repositories are only scanned one level below `path`
  (`./*/.git`), whether or not `path` is itself a repository; deeper ones
  show up as an untracked directory entry (or not at all below a
  non-repository `path`).
- `commits/{sha}/changes` keeps git's output order (renames as
  `DELETED`+`ADDED` pairs), unlike `changes`, which is sorted by path.
- Git calls reset `idle_time` (`update_last_execution_time`), like file
  operations; see `F01.idle-time`.
- Repository search is not a local directory scan: it needs a GitHub token in
  the server's secrets store (encrypted with `OH_SECRET_KEY`) and calls
  `https://api.github.com/user/repos` through the server's own proxy
  environment. A garbage `page_id` is only rejected once a token exists.
  Statuses from GitHub: 401 and 403 pass through, other 4xx are 400, 5xx and
  transport errors 502 (masked as `Internal Server Error` with the reason in
  `exception`), a timeout 504.
- Pull-request status shares the token lookup with search but not its error
  mapping: GitHub's 404 stays 404, a rate limit (429, or 403 with
  `X-RateLimit-Remaining: 0`) is 429 with `Retry-After` passed through, and a
  rejected token (401, other 403) is 502, never 401, so a client cannot
  mistake it for its own session key. No token is a 409 with
  `detail.code` `missing_provider_token`, not an empty page. Both provider
  routes now share the messages `GitHub request failed` and
  `GitHub request timed out` (search said `GitHub repository search ...`
  before #6704).
- A literal `.` or `..` path segment never reaches the pull-request route:
  the HTTP client normalizes it away first. Send `%2E` / `%2E%2E` to reach the
  handler's own 422.
- Every restart that points `HTTPS_PROXY` at a dead, silent or stand-in proxy
  also sets `LITELLM_LOCAL_MODEL_COST_MAP=True`. Otherwise `import litellm`
  tries to fetch its model cost map through that proxy at startup, fails, and
  can intermittently crash the server with a `_DeadlockError` on
  `litellm.rust_bridge.catalog` (seen once on the stand-in proxy:
  `Server exited with code 1 during startup`).
- `restart --env` values persist for later restarts of the run; clear them
  with `restart --reset-config` as `F15.repo-search-unreachable` does (that
  also drops `Launch:` flags, which this family has none of).
