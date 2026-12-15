# Live check on Windows: #6117

Run: https://github.com/OpenHands/software-agent-sdk/actions/runs/48599805571
(per-scenario JSON reports are in the run's `reports-3.12` and `reports-3.13` artifacts).

## Setup

- Windows Server 2025 Datacenter (10.0.26100), GitHub `windows-latest` runner.
- Node v24.21.0 with npm 11.19.0, the same versions as the issue report. npm installs `npx`, `npx.cmd` and `npx.ps1` side by side.
- Python 3.12.10 and 3.13.17, one job each.
- `base` is the `main` commit this PR is merged with; `head` is this PR. Both trees run the same script, `windows_live_check.py`, with no credentials.
- The script builds `ACPAgentSettings`, then runs `discover_acp_models()`. That goes through the real `ACPAgent._start_acp_server`, including the npx cache warm and the ACP handshake.
- `alive@0/5/30s` counts the child processes (`node.exe`, `codex.exe`, `claude.exe`, `cmd.exe`) that are still running 0, 5 and 30 seconds after discovery has closed the agent.
- To rerun, push `windows-live-check.yml` as `.github/workflows/` on a scratch branch and change its branch filter to that branch.

## Results, Python 3.13 (3.12 has the same outcomes)

| tree | phase | scenario | command | outcome | alive@0/5/30s |
|---|---|---|---|---|---|
| base | npx | codex-preset | `npx -y --prefer-offline @agentclientprotocol/codex-acp@2.2.2` | `ACPSpawnError: [WinError 2]` | 0/0/0 |
| base | npx | custom-npx-codex | same, as a user-supplied `acp_command` | `ACPSpawnError: [WinError 2]` | 0/0/0 |
| base | npx | claude-preset | `npx -y --prefer-offline @agentclientprotocol/claude-agent-acp@0.99.1` | `ACPSpawnError: [WinError 2]` | 0/0/0 |
| base | npx | custom-npxcmd-codex | `npx.cmd …`, the workaround from the report | initialize ✓, then `ACPAuthRequired` | 5/5/5 |
| base | pinned | codex-preset | `codex-acp` (after `npm install -g`) | `ACPSpawnError: [WinError 2]` | 0/0/0 |
| head | npx | codex-preset | `npx -y --prefer-offline @agentclientprotocol/codex-acp@2.2.2` | initialize ✓ (`codex-acp 2.2.2`), then `ACPAuthRequired` | 5/5/5 |
| head | npx | custom-npx-codex | same, as a user-supplied `acp_command` | initialize ✓, then `ACPAuthRequired` | 5/5/5 |
| head | npx | claude-preset | `npx -y --prefer-offline @agentclientprotocol/claude-agent-acp@0.99.1` | initialize ✓, session created, models listed (opus, fable, sonnet, haiku) | 5/4/4 |
| head | npx | custom-npxcmd-codex | `npx.cmd …` | initialize ✓, then `ACPAuthRequired` | 5/5/5 |
| head | pinned | codex-preset | `codex-acp` | initialize ✓, then `ACPAuthRequired` | 3/3/3 |

`ACPAuthRequired` is expected because no credentials were supplied. It comes after a successful spawn and `initialize`.

On `head`:
- in the three `npx` rows the cache warm ran and logged no failure; the `npx.cmd` and pinned rows do not warm;
- for the presets, `acp_server` stayed `codex` / `claude-code` and the saved `acp_command` stayed `[]`;
- every row detected the expected provider from its launch command.

On `base`, every row except the `npx.cmd` workaround fails to launch with `[WinError 2]`, and in the three `npx` rows the cache warm fails the same way.

## Known gap, not addressed here: process tree after close

On Windows, `ACPAgent.close()` calls `process.terminate()`. That ends only the top `cmd.exe`, so the tree under it keeps running. For the npx Codex launch, these processes were still alive 30 seconds after close:

```
cmd.exe  /d /s /c codex-acp
node.exe npx-cli.js -y --prefer-offline @agentclientprotocol/codex-acp@2.2.2
node.exe …\@agentclientprotocol\codex-acp\dist\index.js
node.exe …\@openai\codex\bin\codex.js app-server
codex.exe app-server
```

The `npx.cmd` workaround on `main` leaves the same five processes, so this gap already exists. This PR makes it reachable through the default presets. Reaping the tree on Windows is the subject of #4409.
