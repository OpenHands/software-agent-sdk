"""What each conversation needs from the user: the conversation service's part.

:class:`AttentionService` sits beside
:class:`~openhands.agent_server.conversation_service.ConversationService` and
keeps the tags that say what a conversation needs from the user (``turn``,
``ask``, ``resolved``, ``resolvenote``; see
:mod:`~openhands.agent_server.conversation_attention`). It holds their
per-conversation lock, resolving and reopening, and the
:class:`~openhands.agent_server.conversation_outcome.ConversationOutcomeSubscriber`
that follows each tracked conversation's events.

A conversation is tracked when it is a project's member (with Projects on), or
when the user has the ``inbox`` experimental feature on. Any other
conversation carries none of this machinery, and its tags are all the
client's. It reaches conversations only through the conversation service's
public methods.
"""

import asyncio
import functools
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal
from uuid import UUID
from weakref import WeakValueDictionary

from openhands.agent_server.conversation_outcome import (
    AGENT_RESOLVE_NOTE,
    ConversationOutcomeSubscriber,
)
from openhands.agent_server.event_service import EventService
from openhands.agent_server.exceptions import ServiceInactive
from openhands.agent_server.experimental_features import INBOX, feature_enabled_now
from openhands.agent_server.models import UpdateConversationRequest
from openhands.agent_server.persistence import ServerStores
from openhands.agent_server.project_service import RESERVED_TAG_KEYS
from openhands.agent_server.resolution_judge import (
    conversation_context,
    make_resolution_judge,
)
from openhands.sdk import LLM
from openhands.sdk.conversation.types import (
    BOARD_TAG_KEYS,
    PROJECT_TAG_KEY,
    RESOLVE_NOTE_TAG_KEY,
    RESOLVED_TAG_KEY,
)
from openhands.sdk.logger import get_logger


if TYPE_CHECKING:
    from openhands.agent_server.conversation_service import ConversationService


logger = get_logger(__name__)


def _agent_llm(event_service: EventService) -> LLM | None:
    try:
        conversation = event_service.get_conversation()
    except ServiceInactive:
        return None
    return getattr(conversation.agent, "llm", None)


@dataclass
class AttentionService:
    """The attention tags of a :class:`ConversationService`'s conversations."""

    conversations: "ConversationService"
    # Per conversation: serializes the read-merge-write of its tags.
    _tag_locks: WeakValueDictionary[UUID, asyncio.Lock] = field(
        default_factory=WeakValueDictionary, init=False
    )
    # The live conversations whose events a subscriber follows.
    _watched: WeakValueDictionary[UUID, EventService] = field(
        default_factory=WeakValueDictionary, init=False
    )

    @property
    def stores(self) -> ServerStores | None:
        return self.conversations.stores

    async def inbox_enabled(self) -> bool:
        """Whether the user has the inbox on right now."""
        return await feature_enabled_now(
            INBOX.key, self.stores.settings if self.stores else None
        )

    async def tracks(self, tags: Mapping[str, str]) -> bool:
        """Whether the server keeps the attention tags of a conversation with
        ``tags`` right now: the inbox is on, or it is a project's member."""
        if await self.inbox_enabled():
            return True
        return await self.conversations.projects.member_of(tags) is not None

    async def server_owned_tags(self, tags: Mapping[str, str]) -> frozenset[str]:
        """The tag keys a client cannot change on a conversation with
        ``tags``: a project member's reserved tags, or, with the inbox on, the
        attention tags of any conversation."""
        projects = self.conversations.projects
        if await projects.member_of(tags) is not None:
            return RESERVED_TAG_KEYS
        if await self.inbox_enabled():
            return BOARD_TAG_KEYS
        return frozenset()

    # The subscriber

    async def watch(self, event_service: EventService) -> None:
        """Follow a tracked conversation's events.

        Called when a conversation goes live, when a live conversation joins
        a project, and for every live conversation when the user turns the
        inbox on. Watching the same live conversation twice changes nothing.
        """
        conversation_id = event_service.stored.id
        if self._watched.get(conversation_id) is event_service:
            return
        if not await self.tracks(event_service.stored.tags):
            return
        self._watched[conversation_id] = event_service
        subscriber = ConversationOutcomeSubscriber(
            conversation_id=conversation_id,
            tags=lambda: event_service.stored.tags,
            set_tag=self.set_conversation_tag,
            keeps_attention=lambda: self.tracks(event_service.stored.tags),
            judge=make_resolution_judge(
                functools.partial(_agent_llm, event_service),
                lambda: self.stores,
                functools.partial(conversation_context, event_service),
                lambda: event_service._conversation,
            ),
            **self.conversations.projects.relays(event_service),
        )
        try:
            await event_service.subscribe_internal(subscriber)
        except BaseException:
            self._watched.pop(conversation_id, None)
            raise

    async def watch_live(self) -> None:
        """Follow every live conversation, once the inbox is on."""
        for event_service in await self.conversations.live_event_services():
            try:
                await self.watch(event_service)
            except Exception:
                logger.warning(
                    "Could not follow conversation %s",
                    event_service.stored.id,
                    exc_info=True,
                )

    def is_watched(self, conversation_id: UUID) -> bool:
        return conversation_id in self._watched

    # Tags

    def tag_lock(self, conversation_id: UUID) -> asyncio.Lock:
        """The lock that serializes changes to one conversation's tags."""
        lock = self._tag_locks.get(conversation_id)
        if lock is None:
            lock = asyncio.Lock()
            self._tag_locks[conversation_id] = lock
        return lock

    async def set_conversation_tag(
        self,
        conversation_id: UUID,
        key: str,
        value: str | None,
        *,
        expected: str | None = None,
        only_if_absent: bool = False,
    ) -> dict[str, str] | None:
        """Set or remove one tag, keeping the conversation's other tags.

        ``UpdateConversationRequest.tags`` replaces the whole set, so callers
        that change a single tag would otherwise race each other. Changes made
        here are serialized; a concurrent ``PATCH`` of the full set still
        replaces it. Setting ``project`` starts following the conversation.

        Args:
            conversation_id: The conversation to change.
            key: The tag key.
            value: The new value, or ``None`` to remove the tag.
            expected: When given, change the tag only if it currently holds
                this value.
            only_if_absent: Change nothing when the tag is already set.

        Returns:
            The conversation's tags after the change, or ``None`` when the
            conversation does not exist.

        Raises:
            ValueError: If ``expected`` is given and does not match.
        """
        async with self.tag_lock(conversation_id):
            event_service = await self.conversations.get_event_service(conversation_id)
            if event_service is None:
                return None
            tags = dict(event_service.stored.tags)
            if expected is not None and tags.get(key) != expected:
                raise ValueError(f"Tag '{key}' does not hold the expected value")
            if only_if_absent and key in tags:
                return tags
            if value is None:
                if key not in tags:
                    return tags
                del tags[key]
            else:
                if tags.get(key) == value:
                    return tags
                tags[key] = value
            await self.conversations.update_conversation(
                conversation_id, UpdateConversationRequest(tags=tags)
            )
            if key == PROJECT_TAG_KEY and value is not None:
                await self.watch(event_service)
            return dict(event_service.stored.tags)

    async def set_resolved(
        self,
        conversation_id: UUID,
        resolved: bool,
        *,
        by: Literal["user", "agent"] = "user",
    ) -> dict[str, str] | None:
        """Resolve a conversation, or reopen it.

        The user's resolve (``by="user"``) sets ``resolved=user``; the
        conversation's own agent (``by="agent"``) sets ``resolved=auto`` with
        the note :data:`AGENT_RESOLVE_NOTE`, unless the user already resolved
        it. Otherwise the auto-resolve note goes. Returns the tags after the
        change, or ``None`` when the conversation does not exist.
        """
        async with self.tag_lock(conversation_id):
            event_service = await self.conversations.get_event_service(conversation_id)
            if event_service is None:
                return None
            current = dict(event_service.stored.tags)
            if resolved and by == "agent" and current.get(RESOLVED_TAG_KEY) == "user":
                return current
            tags = dict(current)
            tags.pop(RESOLVE_NOTE_TAG_KEY, None)
            tags.pop(RESOLVED_TAG_KEY, None)
            if resolved and by == "agent":
                tags[RESOLVED_TAG_KEY] = "auto"
                tags[RESOLVE_NOTE_TAG_KEY] = AGENT_RESOLVE_NOTE
            elif resolved:
                tags[RESOLVED_TAG_KEY] = "user"
            if tags != current:
                await self.conversations.update_conversation(
                    conversation_id, UpdateConversationRequest(tags=tags)
                )
            return dict(event_service.stored.tags)
