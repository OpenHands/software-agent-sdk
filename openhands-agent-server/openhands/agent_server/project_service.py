"""Projects' part of the conversation service.

:class:`ProjectService` sits beside
:class:`~openhands.agent_server.conversation_service.ConversationService` and
holds what only Projects needs: starting a coordinator and its workers, the
server-owned tags (membership and board state) and their per-conversation
lock, resolving, the board that watches each member's events, and catching up
on coordinator updates after a restart. It reaches conversations only through
the conversation service's public methods.
"""

import asyncio
import functools
from collections.abc import Coroutine, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import UUID, uuid4
from weakref import WeakValueDictionary

from openhands.agent_server.event_service import EventService
from openhands.agent_server.exceptions import ServiceInactive
from openhands.agent_server.experimental_features import feature_enabled_now
from openhands.agent_server.launch import LaunchFailure
from openhands.agent_server.models import (
    ConversationInfo,
    StartChildConversationRequest,
    StartChildConversationResponse,
    StartConversationRequest,
    StoredConversation,
    UpdateConversationRequest,
)
from openhands.agent_server.persistence import PersistedSettings, ServerStores
from openhands.agent_server.persistence.models import ProjectItem
from openhands.agent_server.project_board import (
    AGENT_RESOLVE_NOTE,
    ConversationOutcomeSubscriber,
)
from openhands.agent_server.project_memory import MEMORY_INDEX, ProjectMemoryStore
from openhands.agent_server.project_profiles import (
    ensure_project_profile,
    runs_in_a_project,
)
from openhands.agent_server.project_prompts import (
    SenderRole,
    project_context,
)
from openhands.agent_server.project_wake import (
    conversation_context,
    latest_turn_start,
    notify_coordinator,
    notify_coordinator_of_stop,
    pass_on_answer,
    reconcile_coordinator_updates,
    relay_user_message,
    relay_user_reaction,
)
from openhands.agent_server.resolution_judge import make_resolution_judge
from openhands.sdk import LLM, Message, TextContent
from openhands.sdk.agent.base import PROJECT_COORDINATOR_PROMPT, PROJECT_WORKER_PROMPT
from openhands.sdk.conversation.message_request import SendMessageRequest
from openhands.sdk.conversation.request import ConversationConfig
from openhands.sdk.conversation.types import (
    BOARD_TAG_KEYS,
    PROJECT_TAG_KEY,
    PULL_REQUESTS_TAG_KEY,
    RESOLVE_NOTE_TAG_KEY,
    RESOLVED_TAG_KEY,
    SYSTEM_SENDER,
)
from openhands.sdk.errors import Conflict, Unprocessable
from openhands.sdk.event.ask_user import ASK_USER_TOOL_NAME
from openhands.sdk.launch.finalize import ProjectRole
from openhands.sdk.logger import get_logger
from openhands.sdk.tool import Tool
from openhands.sdk.workspace import LocalWorkspace


if TYPE_CHECKING:
    from openhands.agent_server.conversation_service import ConversationService


logger = get_logger(__name__)


PROJECT_MEMBER_TOOLS = (
    "write_artifact",
    "read_artifact",
    "list_artifacts",
    "read_project_memory",
    "update_project_memory",
    "read_conversation",
)
"""Tools every project conversation gets: save deliverables, keep the
project's memory, and read a conversation the user or the coordinator
mentions, such as one outside the project the user turned into it."""


PROJECT_WORKER_TOOLS = (
    *PROJECT_MEMBER_TOOLS,
    "resolve_conversation",
    ASK_USER_TOOL_NAME,
)
"""Tools the server adds to a conversation a project member starts. Workers
also resolve their own conversation when nothing is left in it; the
coordinator is not on the board, so it does not. A worker's ``ask_user``
question reaches the user on the coordinator's card."""


COORDINATOR_ASK_USER = Tool(name=ASK_USER_TOOL_NAME, params={"for_conversations": True})
"""The coordinator's ``ask_user``: it also passes on the members' questions, so
the user answers them all in the coordinator's conversation."""


PROJECT_COORDINATOR_TOOLS = (
    "list_workers",
    "message_worker",
    "read_worker",
    "start_child_conversation",
    "find_conversations",
    *PROJECT_MEMBER_TOOLS,
)
"""Tools the server adds to a coordinator it starts with a new project."""


RESERVED_TAG_KEYS = BOARD_TAG_KEYS | {PROJECT_TAG_KEY, PULL_REQUESTS_TAG_KEY}
"""Tags the server owns on a project's members: membership, the board's state
and the pull requests a member opened.

Only on a conversation whose ``project`` tag names an existing project, with
Projects on (:meth:`ProjectService.member_of`). There a client's tag ``PATCH``
keeps their current values (see :func:`_client_tags`), and the projects routes
change them. On any other conversation they are ordinary client tags.
"""


def _client_tags(current: Mapping[str, str], requested: Mapping[str, str]) -> dict:
    """The tags a client's full-set ``PATCH`` leaves on a conversation.

    The reserved keys keep their current values, so a client that read the
    tags a moment ago cannot undo a board update made since, nor set board
    state or membership. Resolving goes through the project's resolve and
    reopen routes.
    """
    tags = {k: v for k, v in requested.items() if k not in RESERVED_TAG_KEYS}
    for key in RESERVED_TAG_KEYS:
        if key in current:
            tags[key] = current[key]
    return tags


async def _logged_turn_sender(event_service: EventService) -> str | None:
    """``sender`` of the latest message that started a turn, from the log.

    For a board that did not see the turn begin (the server restarted in
    between, or the conversation joined mid-turn); ``None`` means the user,
    or no turn found.
    """
    start = await latest_turn_start(event_service)
    return start.sender if start is not None else None


def _agent_llm(event_service: EventService) -> LLM | None:
    try:
        conversation = event_service.get_conversation()
    except ServiceInactive:
        return None
    return getattr(conversation.agent, "llm", None)


def _coordinator_profile_id(stores: ServerStores) -> UUID | None:
    """The predefined coordinator profile, or the user's active one."""
    return ensure_project_profile("coordinator", stores) or _active_agent_profile_id(
        stores
    )


def _project_profile(stores: ServerStores, profile_id: UUID | None) -> UUID | None:
    """``profile_id`` when it can run in a project (not an ACP agent)."""
    if profile_id is None or not runs_in_a_project(stores, profile_id):
        return None
    return profile_id


def _active_agent_profile_id(stores: ServerStores) -> UUID | None:
    settings = stores.settings.load() or PersistedSettings()
    active = settings.active_agent_profile_id
    return UUID(str(active)) if active else None


def _load_project(stores: ServerStores, project_hex: str) -> ProjectItem | None:
    persisted = stores.projects.load()
    return next(
        (
            p
            for p in (persisted.projects if persisted else [])
            if p.id.hex == project_hex
        ),
        None,
    )


async def _project_prompt(
    stores: ServerStores | None,
    project_hex: str,
    started_by: tuple[str | None, UUID] | None,
    coordinator_id: UUID | None = None,
) -> tuple[str | None, SenderRole]:
    """The ``<PROJECT>`` block for a conversation of ``project_hex``.

    ``started_by`` is the title and id of the conversation that starts a
    worker, or ``None`` for the coordinator, whose id is ``coordinator_id``.
    Returns the block's body (``None``
    when the project cannot be read) and how the starter relates to the
    project, for the sender line of the worker's brief.
    """
    try:
        project = (
            await asyncio.to_thread(_load_project, stores, project_hex)
            if stores is not None
            else None
        )
    except (OSError, ValueError):
        logger.warning("Projects unreadable; no project context for %s", project_hex)
        project = None
    role: SenderRole = "worker"
    if started_by is not None and project is not None:
        if project.coordinator_conversation_id == started_by[1]:
            role = "coordinator"
    if project is None or stores is None:
        return None, role
    memory = None
    try:
        store = ProjectMemoryStore(stores.projects.persistence_dir)
        index = await asyncio.to_thread(store.get, project.id, MEMORY_INDEX)
        memory = index.content if index is not None else None
    except (ValueError, OSError):
        logger.warning("Project memory unreadable for project %s", project_hex)
    context = project_context(
        project.name,
        project.description,
        started_by=None if started_by is None else (*started_by, role),
        memory=memory,
        coordinator_id=coordinator_id,
    )
    return context, role


@dataclass
class ProjectService:
    """Projects on top of a :class:`ConversationService`."""

    conversations: "ConversationService"
    # Per conversation: serializes the read-merge-write of its tags.
    _tag_locks: WeakValueDictionary[UUID, asyncio.Lock] = field(
        default_factory=WeakValueDictionary, init=False
    )
    # The live conversations whose events the board watches.
    _watched: WeakValueDictionary[UUID, EventService] = field(
        default_factory=WeakValueDictionary, init=False
    )
    # Work started in the background; kept so it is not garbage collected,
    # and cancelled on close.
    _background: set[asyncio.Task] = field(default_factory=set, init=False)
    _closed: bool = field(default=False, init=False)

    @property
    def stores(self) -> ServerStores | None:
        return self.conversations.stores

    async def enabled(self) -> bool:
        """Whether the user has Projects on right now."""
        return await feature_enabled_now(
            "projects", self.stores.settings if self.stores else None
        )

    async def member_of(self, tags: Mapping[str, str]) -> ProjectItem | None:
        """The project a conversation with ``tags`` is a member of.

        A member's ``project`` tag names an existing project, and Projects is
        on. Only a member has board state, reserved tags and workers; any
        other ``project`` tag (a client's own metadata, or a deleted project)
        is an ordinary tag.
        """
        project_hex = tags.get(PROJECT_TAG_KEY)
        stores = self.stores
        if not project_hex or stores is None or not await self.enabled():
            return None
        return await asyncio.to_thread(_load_project, stores, project_hex)

    # Lifecycle

    def catch_up(self) -> None:
        """Deliver, in the background, coordinator updates a restart left
        undelivered."""
        self.in_background(self._reconcile())

    async def _reconcile(self) -> None:
        try:
            delivered = await reconcile_coordinator_updates(self.conversations)
        except Exception:
            logger.warning("Catching up on coordinator updates failed", exc_info=True)
            return
        if delivered:
            logger.info("Delivered %d missed coordinator update(s)", delivered)

    def in_background(self, work: Coroutine[Any, Any, None]) -> None:
        """Run ``work`` until it ends or the service closes."""
        if self._closed:
            work.close()
            return
        task = asyncio.create_task(work)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def close(self) -> None:
        self._closed = True
        tasks = list(self._background)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # The board

    async def watch(self, event_service: EventService) -> None:
        """Let the project board follow a member's events.

        Called when a member's conversation goes live, and when a live
        conversation joins a project. A conversation that never joins one
        carries no Projects machinery. Watching the same live conversation
        twice changes nothing.

        A coordinator saved before it was given ``COORDINATOR_ASK_USER``
        (started while decision cards were an experimental switch that was
        off) gets it here, before its first step, so it can pass on the
        questions its workers now ask.
        """
        conversation_id = event_service.stored.id
        if self._watched.get(conversation_id) is event_service:
            return
        if await self.member_of(event_service.stored.tags) is None:
            return
        if await self._is_coordinator(event_service):
            event_service.give_tool(COORDINATOR_ASK_USER)
        self._watched[conversation_id] = event_service
        service = self.conversations
        board = ConversationOutcomeSubscriber(
            conversation_id=conversation_id,
            tags=lambda: event_service.stored.tags,
            set_tag=self.set_conversation_tag,
            on_finished=functools.partial(notify_coordinator, service, conversation_id),
            on_user_message=functools.partial(
                relay_user_message, service, conversation_id
            ),
            on_user_reaction=functools.partial(
                relay_user_reaction, service, conversation_id
            ),
            on_stopped=functools.partial(
                notify_coordinator_of_stop, service, conversation_id
            ),
            on_user_answer=functools.partial(pass_on_answer, service, conversation_id),
            turn_sender_lookup=functools.partial(_logged_turn_sender, event_service),
            is_member=functools.partial(self._is_member, event_service),
            is_coordinator=functools.partial(self._is_coordinator, event_service),
            judge=make_resolution_judge(
                functools.partial(_agent_llm, event_service),
                lambda: self.stores,
                functools.partial(conversation_context, event_service),
                lambda: event_service._conversation,
            ),
        )
        try:
            await event_service.subscribe_internal(board)
        except BaseException:
            self._watched.pop(conversation_id, None)
            raise

    async def _is_member(self, event_service: EventService) -> bool:
        return await self.member_of(event_service.stored.tags) is not None

    async def _is_coordinator(self, event_service: EventService) -> bool:
        project = await self.member_of(event_service.stored.tags)
        return (
            project is not None
            and project.coordinator_conversation_id == event_service.stored.id
        )

    # Tags

    def _tag_lock(self, conversation_id: UUID) -> asyncio.Lock:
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
        replaces it. Setting ``project`` starts the board on the conversation.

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
        async with self._tag_lock(conversation_id):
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

    async def release_members(self, project_hex: str) -> None:
        """Remove a deleted project's tags from its conversations: the
        ``project`` tag and the board's state. Their other tags stay."""
        members = await self.conversations.list_tagged_conversations(
            PROJECT_TAG_KEY, project_hex
        )
        for stored, _ in members:
            await self.release_member(stored.id, project_hex)

    async def release_member(self, conversation_id: UUID, project_hex: str) -> bool:
        """Take a conversation out of project ``project_hex``: remove the
        ``project`` tag and the board's state, so no stale chip stays. Its
        other tags stay.

        Returns:
            Whether the conversation was a member of that project.
        """
        async with self._tag_lock(conversation_id):
            event_service = await self.conversations.get_event_service(conversation_id)
            if event_service is None:
                return False
            tags = event_service.stored.tags
            if tags.get(PROJECT_TAG_KEY) != project_hex:
                return False
            await self.conversations.update_conversation(
                conversation_id,
                UpdateConversationRequest(
                    tags={k: v for k, v in tags.items() if k not in RESERVED_TAG_KEYS}
                ),
            )
            return True

    async def update_conversation_from_client(
        self, conversation_id: UUID, request: UpdateConversationRequest
    ) -> bool:
        """``update_conversation`` for a client's ``PATCH``.

        On a project's member, its tags are merged under the conversation's
        tag lock, so the server-owned keys (:data:`RESERVED_TAG_KEYS`) keep
        their values; see :func:`_client_tags`. No other conversation joins a
        project this way: only its coordinator starts a project's
        conversations.

        Raises:
            Unprocessable: If the tags would make the conversation a member.
        """
        if request.tags is None:
            return await self.conversations.update_conversation(
                conversation_id, request
            )
        async with self._tag_lock(conversation_id):
            event_service = await self.conversations.get_event_service(conversation_id)
            if event_service is None:
                return False
            current = event_service.stored.tags
            if await self.member_of(current) is not None:
                tags = _client_tags(current, request.tags)
            elif await self.member_of(request.tags) is not None:
                raise Unprocessable(
                    "A conversation joins a project only when the project's "
                    "coordinator starts it"
                )
            else:
                tags = dict(request.tags)
            return await self.conversations.update_conversation(
                conversation_id, request.model_copy(update={"tags": tags})
            )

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
        async with self._tag_lock(conversation_id):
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

    def resolve_for_agent(self, conversation_id: UUID) -> None:
        """Resolve a conversation for its own agent, without waiting.

        The agent asks from inside a tool call, and a running conversation
        holds its state lock for the whole call, so waiting for the state's
        copy of the tags would hold the call until it times out. The tags
        are saved first, so the board sees the resolve at once; the state's
        copy follows when the tool call ends.
        """

        async def resolve() -> None:
            try:
                await self.set_resolved(conversation_id, True, by="agent")
            except Exception:
                logger.warning(
                    "Agent resolve failed for conversation %s",
                    conversation_id,
                    exc_info=True,
                )

        self.in_background(resolve())

    # Starting conversations

    async def start_coordinator(
        self,
        project_hex: str,
        working_dir: str,
        *,
        agent_profile_id: UUID | None = None,
        title: str | None = None,
        options: Mapping[str, Any] | None = None,
        first_note: str | None = None,
    ) -> ConversationInfo:
        """Start the coordinator conversation of a new project.

        It runs ``agent_profile_id``, or else the predefined coordinator
        profile (or the user's active one when that cannot be made), with
        the coordinator's prompt, project context and project tools added by
        the server, and joins the project through its ``project`` tag.
        ``options`` are more ``StartConversationRequest`` fields from the
        client (its own tags, launch additions, policies). With ``first_note``,
        a message the server writes for the user (:data:`SYSTEM_SENDER`), it
        runs on that note at once; without one it waits for the user.

        Raises ValueError when there is no profile to run or it cannot start.
        """
        self.conversations.ensure_active()
        stores = self.stores
        if agent_profile_id is None and stores is None:
            raise ValueError("This server has no profile stores")
        profile_id = agent_profile_id or await asyncio.to_thread(
            _coordinator_profile_id, cast(ServerStores, stores)
        )
        if profile_id is None:
            raise ValueError(
                "No agent profile to start the coordinator from: pass "
                "agent_profile_id or set an active agent profile"
            )
        if (
            stores is not None
            and await asyncio.to_thread(runs_in_a_project, stores, profile_id) is False
        ):
            raise ValueError(
                f"Agent profile {profile_id} cannot coordinate a project: an "
                "ACP agent takes neither the coordinator's prompt nor its tools"
            )
        extra = dict(options or {})
        tags = {**extra.pop("tags", {}), PROJECT_TAG_KEY: project_hex}
        # The server picks the coordinator's id, so its prompt can name it:
        # a coordinator that calls the API itself sends as that conversation.
        conversation_id = uuid4()
        context, _ = await _project_prompt(
            stores, project_hex, None, coordinator_id=conversation_id
        )
        start = StartConversationRequest(
            **extra,
            conversation_id=conversation_id,
            workspace=LocalWorkspace(working_dir=working_dir),
            agent_profile_id=profile_id,
            tags=tags,
            autotitle=title is None,
        )
        # COORDINATOR_ASK_USER takes the place of a plain ask_user the agent
        # profile may have picked.
        tools = [Tool(name=name) for name in PROJECT_COORDINATOR_TOOLS]
        tools.append(COORDINATOR_ASK_USER)
        try:
            info, _ = await self.conversations.start_conversation(
                start,
                project_role=ProjectRole(PROJECT_COORDINATOR_PROMPT, context, tools),
            )
        except Exception as exc:
            if not isinstance(exc, LaunchFailure):
                raise
            raise ValueError(
                f"Cannot start the coordinator from agent profile {profile_id}: {exc}"
            ) from exc
        info = await self._titled(info, title)
        if first_note is not None:
            coordinator = await self.conversations.get_event_service(info.id)
            assert coordinator is not None  # started just now
            await coordinator.send_message(
                Message(role="user", content=[TextContent(text=first_note)]),
                True,
                sender=SYSTEM_SENDER,
            )
        return info

    async def _titled(
        self, info: ConversationInfo, title: str | None
    ) -> ConversationInfo:
        """``info`` with ``title`` saved, when one was given (a start request
        has no title of its own)."""
        if title is None:
            return info
        await self.conversations.update_conversation(
            info.id, UpdateConversationRequest(title=title)
        )
        return info.model_copy(update={"title": title})

    async def start_worker(
        self,
        coordinator_service: EventService,
        request: StartChildConversationRequest,
    ) -> StartChildConversationResponse:
        """A project's new member: a worker that runs an agent profile.

        Only the project's coordinator starts conversations in a project, so
        each member's work is the coordinator's to follow.

        Raises:
            Conflict: If the starting conversation is not the project's coordinator.
            ValueError: If there is no agent profile to start the worker from.
        """
        coordinator = coordinator_service.stored
        await self._require_coordinator(coordinator)
        worker_profile = await self._worker_profile(coordinator)
        if worker_profile is None:
            raise ValueError(
                "No agent profile to start a worker from: set the project's "
                "worker profile, or an active agent profile the server can run"
            )
        return await self._start_worker_from_profile(
            coordinator_service, request, worker_profile
        )

    async def _require_coordinator(self, coordinator: StoredConversation) -> None:
        stores = self.stores
        project_hex = coordinator.tags[PROJECT_TAG_KEY]
        project = (
            await asyncio.to_thread(_load_project, stores, project_hex)
            if stores is not None
            else None
        )
        if project is None or project.coordinator_conversation_id != coordinator.id:
            raise Conflict(
                "Only the project's coordinator starts conversations in a project"
            )

    async def _worker_profile(self, coordinator: StoredConversation) -> UUID | None:
        """The agent profile a new worker starts from.

        A worker is a normal conversation of the user's: it runs the
        project's ``worker_agent_profile_id``, or else the predefined
        "worker" profile, or else the user's active agent profile. ``None``
        when there is no project, no profile, or a workspace a normal start
        cannot take.
        """
        project_hex = coordinator.tags.get(PROJECT_TAG_KEY)
        stores = self.stores
        if (
            stores is None
            or not project_hex
            or not isinstance(coordinator.workspace, LocalWorkspace)
        ):
            return None

        def lookup() -> UUID | None:
            try:
                project_id = UUID(hex=project_hex)
            except ValueError:
                return None
            persisted = stores.projects.load()
            project = next(
                (
                    p
                    for p in (persisted.projects if persisted else [])
                    if p.id == project_id
                ),
                None,
            )
            # An ACP agent takes neither the worker's prompt nor its tools,
            # so an ACP profile does not count.
            if project is not None and project.worker_agent_profile_id is not None:
                return _project_profile(stores, project.worker_agent_profile_id)
            predefined = ensure_project_profile("worker", stores)
            if predefined is not None:
                return predefined
            return _project_profile(stores, _active_agent_profile_id(stores))

        try:
            return await asyncio.to_thread(lookup)
        except Exception:
            logger.warning(
                "Cannot choose a worker agent profile for project %s",
                project_hex,
                exc_info=True,
            )
            return None

    async def _start_worker_from_profile(
        self,
        coordinator_service: EventService,
        request: StartChildConversationRequest,
        profile_id: UUID,
    ) -> StartChildConversationResponse:
        """Start a worker from the project's worker agent profile.

        It keeps what makes it part of the project: the ``project`` tag, the
        coordinator's workspace (in a worktree when asked), the parent link to
        the coordinator, the user's confirmation policy, plugins, hooks and
        secrets, the coordinator as sender of the task (with a sender line saying
        so), the worker's prompt and project context, and the project tools a
        worker uses. It does not take the coordinator's agent, launch
        additions or client tools.
        """
        coordinator = coordinator_service.stored
        coordinator_id = coordinator.id
        worker_id = uuid4()
        context, _ = await _project_prompt(
            self.stores,
            coordinator.tags[PROJECT_TAG_KEY],
            (coordinator.title, coordinator_id),
        )
        config = {
            name: getattr(coordinator, name) for name in ConversationConfig.model_fields
        }
        config.update(
            conversation_id=worker_id,
            parent_conversation_id=coordinator_id,
            worktree=request.isolation == "worktree",
            worktree_options=None,
            secrets_encrypted=False,
            client_tools=[],
            agent_launch_additions=None,
            # The coordinator sends the task, which opens with its sender line.
            initial_message=SendMessageRequest(
                role="user",
                content=[TextContent(text=request.task)],
                sender_conversation_id=coordinator_id,
            ),
            # A worker joins the project and nothing else: the coordinator's
            # other tags (an app's role or controller markers) describe it.
            tags={PROJECT_TAG_KEY: coordinator.tags[PROJECT_TAG_KEY]},
            autotitle=request.title is None,
            prompt=None,
        )
        start = StartConversationRequest(
            **config,
            agent_profile_id=profile_id,
            max_budget_per_run=(
                coordinator_service.get_conversation().max_budget_per_run
            ),
        )
        try:
            info, _ = await self.conversations.start_conversation(
                start,
                project_role=ProjectRole(
                    PROJECT_WORKER_PROMPT,
                    context,
                    [Tool(name=name) for name in PROJECT_WORKER_TOOLS],
                ),
            )
        except Exception as exc:
            if not isinstance(exc, LaunchFailure):
                raise
            raise ValueError(
                f"Cannot start the conversation from agent profile {profile_id}: {exc}"
            ) from exc
        info = await self._titled(info, request.title)
        workspace = cast(LocalWorkspace, info.workspace)
        coordinator_workspace = cast(LocalWorkspace, coordinator.workspace)
        shared = await asyncio.to_thread(
            lambda: (
                Path(workspace.working_dir).resolve()
                == Path(coordinator_workspace.working_dir).resolve()
            )
        )
        return StartChildConversationResponse(
            conversation_id=worker_id,
            parent_conversation_id=coordinator_id,
            status=info.execution_status.value,
            title=info.title,
            workspace=str(workspace.working_dir),
            isolation="shared" if shared else "worktree",
        )
