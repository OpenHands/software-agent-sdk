"""The judge that decides whether a conversation is resolved.

It asks the typed questions in :mod:`openhands.sdk.conversation.resolution`
of the saved ``resolution_judge`` LLM profile, which is created on first use
as a copy of the conversation's own LLM (see
:func:`~openhands.sdk.conversation.resolution.resolution_judge`).
"""

from collections.abc import Awaitable, Callable, Iterator
from itertools import islice
from typing import TYPE_CHECKING

from openhands.agent_server.conversation_outcome import ResolutionJudge
from openhands.agent_server.conversation_turns import first_turn_start, starts_turn
from openhands.agent_server.persistence import ServerStores
from openhands.agent_server.persistence.async_store import run_store
from openhands.sdk.conversation.resolution import (
    EARLIER_REQUESTS_KEPT,
    ResolutionState,
    ResolutionVerdict,
    judge_resolution,
    resolution_judge,
)
from openhands.sdk.conversation.title_utils import extract_message_text
from openhands.sdk.event import Event, MessageEvent
from openhands.sdk.llm import LLM
from openhands.sdk.trajectory.capture import bind_capture


if TYPE_CHECKING:
    from openhands.agent_server.event_service import EventService


ConversationContext = Callable[[], Awaitable[tuple[str | None, list[str]]]]
"""Reads a conversation's first message and the user's requests since,
oldest first, for :attr:`ResolutionState.task` and ``earlier``."""


def make_resolution_judge(
    agent_llm: Callable[[], LLM | None],
    stores: Callable[[], ServerStores | None],
    context: ConversationContext | None = None,
    conversation: Callable[[], object] | None = None,
) -> ResolutionJudge:
    """A judge for one conversation; ``agent_llm`` returns its live LLM (the
    profile's default when there is none yet), ``stores`` the server's
    current stores, and ``context`` what the conversation was asked to do
    before this turn."""

    async def judge(state: ResolutionState) -> ResolutionVerdict | None:
        llm = agent_llm()
        server_stores = stores()
        if llm is None or server_stores is None:
            return None
        model = await run_store(resolution_judge, llm, server_stores.llm_profiles)
        if context is not None:
            task, earlier = await context()
            state = state.model_copy(update={"task": task, "earlier": earlier})
        with bind_capture(conversation() if conversation is not None else None):
            return await judge_resolution(model, state)

    return judge


async def conversation_context(
    event_service: "EventService",
) -> tuple[str | None, list[str]]:
    """The conversation's first message and the requests between it and the
    current turn, oldest first, for the resolution judge."""
    task_event = await event_service.scan_events(first_turn_start, newest_first=False)

    def latest_starts(events: Iterator[Event]) -> list[MessageEvent]:
        # Newest first: the current turn's message, then the ones before it.
        starts = (e for e in events if starts_turn(e))
        return [
            e
            for e in islice(starts, EARLIER_REQUESTS_KEPT + 1)
            if isinstance(e, MessageEvent)
        ]

    turns = (await event_service.scan_events(latest_starts))[1:]
    earlier = [
        text
        for e in reversed(turns)
        if task_event is not None
        and e.id != task_event.id
        and (text := extract_message_text(e))
    ]
    task = extract_message_text(task_event) if task_event is not None else None
    return task, earlier
