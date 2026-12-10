"""Tests for the GLM answer cleanup through the Helper."""

import asyncio
import threading
from collections.abc import Iterator

import pytest

from openhands.agent_server import outward_cleanup
from openhands.agent_server.outward_cleanup import (
    glm_cleanup,
    is_glm,
    plausible_repair,
)


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("zai/glm-4.6", True),
        ("openrouter/z-ai/glm-4.5-air", True),
        ("glm-5", True),
        ("litellm_proxy/GLM4.7", True),
        ("deepseek/deepseek-flash", False),
        ("anthropic/claude-glmish", False),
        ("openai/gpt-5", False),
    ],
)
def test_is_glm(model, expected):
    assert is_glm(model) is expected


def test_plausible_repair_keeps_the_original_when_the_reply_is_not_a_repair():
    original = "Done: the tests pass and the PR is open. " * 5
    assert plausible_repair(original, original.replace("Done", "Fixed")) != original
    assert plausible_repair(original, "Great work!") == original
    assert plausible_repair(original, original * 3) == original
    assert plausible_repair(original, None) == original
    assert plausible_repair("ok ðŸ‘", "ok 👍") == "ok 👍"


@pytest.fixture
def loop() -> Iterator[asyncio.AbstractEventLoop]:
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join()
    loop.close()


def test_glm_answers_go_through_the_helper(monkeypatch, loop):
    calls = []

    async def helper(stores, purpose, system, user, **kwargs):
        calls.append((purpose, user))
        return "ok 👍"

    monkeypatch.setattr(outward_cleanup, "ask_helper", helper)
    model = {"name": "zai/glm-4.6"}
    clean = glm_cleanup(lambda: object(), lambda: model["name"], loop)  # type: ignore[arg-type]

    assert clean("ok ðŸ‘") == "ok 👍"
    assert calls[0][0] == "cleanup" and "ok ðŸ‘" in calls[0][1]

    model["name"] = "deepseek/deepseek-flash"
    assert clean("ok ðŸ‘") == "ok ðŸ‘"
    assert len(calls) == 1


def test_no_helper_or_an_error_keeps_the_text(monkeypatch, loop):
    async def no_helper(*_args, **_kwargs):
        return None

    monkeypatch.setattr(outward_cleanup, "ask_helper", no_helper)
    clean = glm_cleanup(lambda: object(), lambda: "glm-4.6", loop)  # type: ignore[arg-type]
    assert clean("text") == "text"

    async def broken(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(outward_cleanup, "ask_helper", broken)
    assert clean("text") == "text"
    assert glm_cleanup(lambda: None, lambda: "glm-4.6", loop)("text") == "text"
