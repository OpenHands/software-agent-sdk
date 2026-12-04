# Marketplace fetch recovery for issue #7100

## Verified baseline

- Local base is main at 6295d70fd, described as v1.66.0-11-g6295d70fd.
- The report reproduced the failure through a real Git HTTP endpoint at af85e224. PR #7158 records a separate SDK and Agent Server reproduction at d7263334.
- The cold-cache checkout failure became a generic fetch error. Both the plugin loader and the agent readiness guard then skipped retry on later turns.
- PR #6460 merged as 45683af28 and introduced the error event. PR #7261 addresses strict pinned-plugin preflight in issue #7260. The Git history and PR searches found no existing fix for this recovery path. [Issue #7100](https://github.com/OpenHands/software-agent-sdk/issues/7100) · [PR #7158](https://github.com/OpenHands/software-agent-sdk/pull/7158) · [PR #6460](https://github.com/OpenHands/software-agent-sdk/pull/6460) · [PR #7261](https://github.com/OpenHands/software-agent-sdk/pull/7261)

## Decisions

- The SDK owns the change. Agent Server submits messages to LocalConversation and reaches the same async run path.
- Each call attempts a transient marketplace fetch up to three times, with short exponential backoff and jitter. A later send or run can retry a registration that exhausted its attempts. The pending set lives on the conversation object.
- A successful fetch removes the pending registration. Recovery uses the existing runtime plugin attachment path and merges standalone marketplace skills. A running conversation defers recovery to a later turn.
- Existing URL and secret redaction helpers sanitize the reported cause. Permanent failures report once. Warm-cache fallback and explicit attachment retain their existing behavior.
- The regression tests reuse the Git smart HTTP fixture and inject failures at the HTTP boundary. They exercise immediate recovery, bounded retries across messages, sync and async run recovery, permanent failure, redaction, and hook deduplication.

## Verification

The first real-HTTP test run passed all three transient cases. Its permanent failure assertion expected the literal HTTP status, while Git on Windows reported that the repository was not found. The assertion now accepts either diagnostic. All five final real-HTTP regression cases passed, including async run recovery. Eight selected Agent Server marketplace tests passed. Pre-commit passed for all changed Python files, including Ruff and Pyright.

The wider SDK group passed 290 tests and failed seven catalog tests. All seven reproduced on a clean archive of HEAD in the same Windows environment. Five need privilege to create symlinks, one calls unavailable os.mkfifo, and one asserts POSIX-style install coordinates for a local path.


## Contribution review follow-up

Before the precedence change, a real Git HTTP reproduction returned 503 during initialization, then recovered on the next message. The conversation initially held the explicitly attached skill text `Explicit instruction`. Recovery replaced it with the marketplace skill text `Hi`. All five original HTTP cases also failed on the clean `6295d70fd` baseline.

Recovery now filters skill and MCP server names contributed by explicitly attached plugins. The resolved source list keeps marketplace entries ahead of explicit entries so reusing that list preserves explicit precedence. The new test compares healthy startup with 503 recovery, checks both contributions and the saved source order, and confirms the recovered hook is registered once.

On the final working tree, all seven Git HTTP regression cases, 88 SDK conversation and Git cache tests, and 16 Agent Server checks passed. The required pre-commit hooks and `git diff --check` passed as well.

```powershell
uv run pytest -q tests/sdk/plugin/test_plugin_source_secret_encoding.py -k "fetch_recovery or preserves_explicit_plugin_precedence"
uv run pytest -q tests/sdk/conversation/test_local_conversation_plugins.py tests/sdk/git/test_cached_repo.py
uv run pytest -q tests/agent_server/test_conversation_service_plugin.py tests/agent_server/test_marketplaces_router.py -k "unreachable_marketplace or conversations_load or test_load_plugin or test_conversation"
```

