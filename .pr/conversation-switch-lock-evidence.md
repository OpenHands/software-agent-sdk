# Conversation switch_profile vs the profile store lock

Baseline: `origin/main` at `07323dd5b` (2026-12-14). The fix runs the
`switch_conversation_profile` store wait through `run_store`, the helper the
other store routes already use. `switch_conversation_llm` was moved onto
`run_store` upstream in #6781, so it is no longer part of the change; its case
stays in the ASGI test as a regression guard.

Verification ran on macOS with Python 3.13, once against the baseline (router
reverted) and once with the fix, using an in-process ASGI app
(`tests/agent_server/test_conversation_switch_lock_responsiveness.py`) and a
real launched agent-server with real HTTP requests and a `FileLock` held by the
test process (`tests/cross/test_remote_conversation_live_server.py::test_conversation_switch_profile_keeps_live_server_responsive`).
No LLM calls are made; no server responses are mocked. The safety timer releases
the held lock after five seconds so the red runs cannot hang. Terminal
behaviour is asserted after the release (404 for the missing profile).

| Waiting request | Baseline `/alive` | Fixed `/alive` | Status after release |
| --- | --- | --- | --- |
| POST switch_profile, profile=qa-busy (ASGI) | 5.1s | within the 2s budget | 404 |
| POST switch_llm, provider_connection_id=qa-missing (ASGI) | within the 2s budget (already off-loop upstream) | within the 2s budget | 422 |
| POST switch_profile (live server) | latency assertion fails | within the 2s budget | 404 |

Reproduce from the checkout root:

```sh
uv run pytest tests/agent_server/test_conversation_switch_lock_responsiveness.py -q
uv run pytest "tests/cross/test_remote_conversation_live_server.py::test_conversation_switch_profile_keeps_live_server_responsive" -q
```

On the baseline both switch_profile latency assertions fail (`/alive took ~5s
... the wait is blocking the event loop`); with the fix all three pass. The
pre-existing `test_profile_store_lock_responsiveness.py` passes unchanged
(8 tests). ruff format, ruff check, pycodestyle, pyright and the repository's
import, tool-registration, execution-status, async-store-access and
secret-field checks are clean on the changed files.
