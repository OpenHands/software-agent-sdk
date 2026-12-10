# Windows live check: ACP processes left after shutdown

Runs:
- https://github.com/OpenHands/software-agent-sdk/actions/runs/48626926594 tested 67d66dcaf, where the ACP agent and the PowerShell terminal share `openhands.sdk.utils.windows_job.WindowsJob`.
- https://github.com/OpenHands/software-agent-sdk/actions/runs/48613942598 tested 22b1159ed, before the two Job Objects were merged into one.

Both runs gave the same counts, cell for cell.

## Setup

- GitHub `windows-latest` runner (Windows Server 2025 Datacenter), Node 24.21.0 with npm 11.19.0, Python 3.12 and 3.13 (one job each).
- `base` is #7412 alone. `head` is #7412 merged with this PR. #7412 is needed in both, because without it the presets do not launch on Windows at all. The base tree has no `openhands.sdk.utils.windows_job`; the job log checks this.
- Both trees run the same script, `windows_tree_check.py`, with no credentials.
- **close**: `discover_acp_models()` starts the server through `ACPAgent` and then closes the agent. The script counts the `node.exe`, `codex.exe`, `claude.exe` and `cmd.exe` processes started since the scenario began, 0, 5 and 30 seconds after close. Afterwards it kills whatever is left, so scenarios do not affect each other.
- **crash**: the same launch, but `ACPAgent.close` is replaced by `os._exit(3)`, which also skips `atexit` cleanup. A fresh Python process then counts what survived.
- To rerun: on a scratch branch, make a merge whose first parent is the baseline and whose second parent is this PR. On top of it, add one commit with `windows-tree-check.yml` under `.github/workflows/` (branch filter changed to the scratch branch) and the two scripts.

## Results

Python 3.12 and 3.13 gave identical counts. Each cell is one run; "running at crash" is the number of tree processes alive when `close` would have started.

| scenario | mode | runs | base | head |
|---|---|---|---|---|
| Codex preset (`npx`) | close | 3 | 5/5/5, 5/5/5, 5/5/5 | 0/0/0 ×3 |
| Claude preset (`npx`) | close | 2 | 4/4/4, 4/4/4 | 0/0/0 ×2 |
| Codex via `npx.cmd` | close | 1 | 5/5/5 | 0/0/0 |
| Codex preset, preinstalled `codex-acp` | close | 2 | 3/3/3, 3/3/3 | 0/0/0 ×2 |
| Codex preset (`npx`) | crash | 2 | running 5, then 0/0/0 | running 0, then 0/0/0 |
| Claude preset (`npx`) | crash | 2 | running 5, then 0/0/0 | running 5, then 0/0/0 |
| Codex preset, preinstalled | crash | 1 | running 3, then 0/0/0 | running 0, then 0/0/0 |

Counts are processes still alive 0, 5 and 30 seconds after close (or after the crash).

The processes left behind on `base` are everything below the wrapper that `terminate()` stops:
- Codex via npx: the npx `node.exe`, the `cmd.exe /d /s /c codex-acp` it starts, two more `node.exe` and `codex.exe`.
- Claude via npx: the npx `node.exe`, `cmd.exe /d /s /c claude-agent-acp`, the claude-agent-acp `node.exe` and `claude.exe`.
- Preinstalled Codex: two `node.exe` and `codex.exe`.

## What the results show

- **Close.** Every close on `base` left everything below the wrapper running. Every close on `head` left nothing: 16 launches, none with a survivor.
- **Error-path cleanup.** Without credentials, Codex fails with `ACPAuthRequired`, which runs `ACPAgent._cleanup()` before discovery reaches `close`. That is why the Codex crash rows show processes "running at crash" on `base` (5 via npx, 3 preinstalled) and none on `head`. The restart/error path is reaped too.
- **Owner crash.** When the Python process exits hard, the tree had already exited on both trees when a fresh process counted it (the 0 s column), most likely because the servers see their pipes close. So with these servers an owner crash does not leak, and the crash rows do not separate `base` from `head`, apart from the error-path effect above. The leak is a long-lived-process problem: after `close()` the tree keeps running until the owning process exits.
- **Assignment race.** The process is put in the job after it starts. `cmd.exe` starts `node.exe` right away, so a child that won the race would escape the job and survive, as everything does on `base`. In 22 launches on `head` (16 closes and 6 error-path cleanups), no process escaped.
