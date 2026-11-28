# #5690: evidence for the Nov 23 review

Scripts and output for the eight inline comments from the Nov 23 review. These
are temporary review artifacts (see `AGENTS.md`, "PR-Specific Evidence
Documents").

| File | What it does |
|---|---|
| `repro_review_nov23.py` | At least one probe per inline comment, plus one for the toggle path. Prints PASS when the finding is fixed and FAIL with what happened otherwise. The save-after-swap probe only reports the state (follow-up issue). |
| `repro_load_path_http.py` | The load-path comment over HTTP: a real uvicorn server, lock timeout 3 s, another process holding the skills lock, `POST /api/conversations` with `load_user_skills` while `/health` is timed every 100 ms. |

Run both from the repository root on Linux or macOS (the Canvas backend probes
start a real backend process):

```
uv run python .pr/5690/repro_review_nov23.py
uv run python .pr/5690/repro_load_path_http.py
```

"Before" is `035960392` (the PR head `4471833` merged with `main` at
`cf8158bc2`). "After" is `9c185e087`. Linux runs: WSL 2, Ubuntu 24.04,
Python 3.13.18, non-root.

## Probes

| Comment | Commit | Before | After |
|---|---|---|---|
| installed.py:132, Canvas install | `0585485ea` | FAIL: install raised `InstallationMetadataLockTimeoutError`, on-disk `enabled=True` | PASS: no error, `enabled=False` |
| installed.py L175-180, Canvas discovery | `0585485ea` | FAIL: list raised `InstallationMetadataLockTimeoutError`, on-disk `enabled=True` | PASS: no error, `enabled=False` |
| Canvas enable/disable discovering another directory (also on `main`) | `0585485ea` | FAIL: recorded `enabled=True` | PASS: `enabled=False` |
| canvas_extensions_router.py L386, enable | `d13cca97f` | FAIL: 503, backend `ready` | PASS: 503, backend `stopped` |
| canvas_extensions_router.py:592, revoke | `d13cca97f` | FAIL: 503, backend `ready` | PASS: 503, backend `stopped` |
| manager.py:362, load path | `dca2674be` | FAIL: raised `InstallationMetadataLockTimeoutError` after 0.50 s, loaded nothing | PASS: 0.00 s, loaded `hand-copied` and `magic-test`, metadata unchanged |
| metadata.py:296, torn file | `af8c5ab2b` | FAIL: list raised `InstallationMetadataLoadError` | PASS: listed `magic-test`, backup holds the original bytes |
| metadata.py:296, unreadable file | `af8c5ab2b` | FAIL: HTTP 500, local path in the response | PASS: HTTP 409, no path in the response |
| manager.py:218, backup check | `f2886f248` | FAIL: 1 "Could not restore" log, `.magic-test.installing-*` left behind | PASS: no log, nothing left |
| manager.py:278, uninstall `rmtree` | `6b020977c` | FAIL: lock held during `rmtree` | PASS: lock free during `rmtree`, nothing left |
| manager.py:210, update vs uninstall | `9c185e087` | FAIL: update returned info, tracked again with `enabled=True` | PASS: update returned `None`, not tracked |
| manager.py:214, save after swap | follow-up issue | INFO: code 2.0.0, metadata 1.0.0 | INFO: unchanged (not in this PR) |

12 probes: before, 11 failing; after, 0 failing. The 12th is the INFO line.

## Load path over HTTP

| | `POST /api/conversations` | Slowest `/health` meanwhile |
|---|---|---|
| Before (`035960392`) | 201 after 8.07 s | 3.03 s |
| After (`9c185e087`) | 201 after 0.08 s | 0.02 s |
| `main` (`cf8158bc2`, no lock) | 201 after 0.17 s | 0.05 s |

## The description's real workflow, rerun on Windows

`api_repro_5496.py` (in the PR description) against a running Agent Server at
`9c185e087`: Windows 11, Python 3.13.14, fresh server and persistence dir per
run, `LOG_JSON=1`, 30 cycles.

| | 1 file | 601 files (`--assets 600`) |
|---|---|---|
| Source lost | 0/30 | 0/30 |
| Disable lost | 0/30 | 0/30 |
| Update failed | 0/30 | 0/30 |
| HTTP errors on install/disable | 0 | 0 |
| Raced Update ran (state restored first) | 30 (0) | 30 (0) |
| Raced Update re-enabled the plugin | 0/30 | 0/30 |
| Raced Update lost the source | 0/30 | 0/30 |
| Raced Update HTTP errors | 0 | 0 |
| "Discovered untracked extension" log entries | 0 | 0 |
| "Failed to load installed extension metadata" log entries | 0 | 0 |

Each run logged 90 completed installs and 60 Updates, so the zero counts come
from a full run.
