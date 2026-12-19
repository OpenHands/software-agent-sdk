"""Repair GLM's answers with the Helper before the user reads them.

GLM models (any version) sometimes return garbled characters in otherwise
sound answers. When a conversation's agent runs on GLM and the intelligent
interface's helper is ready, and the conversation started with the switch
on, each terminal message (a plain answer or the
``finish`` message) goes through the helper with the SDK's cleanup prompt
before it is stored. It spends from the helper's daily limit like any nicety,
and fails open: no helper,
paused, failing, slow, or an answer that does not look like a repair, and the
original text is kept.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Final

from openhands.agent_server.intelligent_ui import ask_helper
from openhands.agent_server.persistence import ServerStores
from openhands.sdk.conversation.outward_text import OutwardTextFilter
from openhands.sdk.llm.cleanup_profile import CLEANUP_SYSTEM_PROMPT, cleanup_request
from openhands.sdk.logger import get_logger


logger = get_logger(__name__)

_GLM: Final = re.compile(r"(?:^|[/:_.-])glm(?:$|[-_.\d])", re.IGNORECASE)
WAIT_SECONDS: Final = 45.0
"""Longest a finished answer waits for its repair; ask_helper's own timeout
is 30 s with one retry."""


def is_glm(model: str) -> bool:
    """Whether ``model`` names a GLM model, any version or provider:
    ``zai/glm-4.6``, ``openrouter/z-ai/glm-4.5-air``, ``glm-5``."""
    return _GLM.search(model) is not None


def plausible_repair(original: str, repaired: str | None) -> str:
    """``repaired`` when it reads as the same message with its surface fixed,
    else ``original``: a cleanup model that answers or summarizes the
    message instead of repairing it changes its length a lot."""
    if not repaired or not repaired.strip():
        return original
    slack = 40
    if not (
        len(original) * 0.6 - slack <= len(repaired) <= len(original) * 1.4 + slack
    ):
        logger.info("Cleanup reply does not look like a repair; keeping the original")
        return original
    return repaired


def glm_cleanup(
    stores: Callable[[], ServerStores | None],
    model: Callable[[], str | None],
    loop: asyncio.AbstractEventLoop,
) -> OutwardTextFilter:
    """An outward text filter for one conversation. ``model`` returns the
    agent's current model, so switching to or from GLM mid-conversation takes
    effect on the next answer. The SDK calls it off the event loop (``arun``
    hands it to a worker thread); it waits there for the Helper on ``loop``."""

    def clean(text: str) -> str:
        name = model()
        server_stores = stores()
        if not name or not is_glm(name) or server_stores is None:
            return text
        if _on_loop(loop):
            return text
        future = asyncio.run_coroutine_threadsafe(
            ask_helper(
                server_stores,
                "cleanup",
                CLEANUP_SYSTEM_PROMPT,
                cleanup_request(text),
                max_output_tokens=min(4000, len(text) // 2 + 200),
            ),
            loop,
        )
        try:
            repaired = future.result(timeout=WAIT_SECONDS)
        except (FutureTimeout, Exception):
            future.cancel()
            return text
        return plausible_repair(text, repaired)

    return clean


def _on_loop(loop: asyncio.AbstractEventLoop) -> bool:
    """Waiting on ``loop`` from its own thread would deadlock."""
    try:
        return asyncio.get_running_loop() is loop
    except RuntimeError:
        return False
