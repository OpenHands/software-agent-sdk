"""HTTP endpoints for the inbox: every conversation, by what it needs from the user.

The inbox groups the conversations into needs you, working, idle and resolved
(:class:`~openhands.agent_server.conversation_attention.InboxGroup`), from the
execution status and the attention tags in the conversation catalog. Listing
it never loads conversation state or reads an event log. The ``inbox``
experimental feature keeps those tags on every conversation (see
:mod:`~openhands.agent_server.attention_service`); while it is off, these
routes answer 404.
"""

from collections import Counter
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import BaseModel, Field

from openhands.agent_server.conversation_attention import (
    ConversationAttention,
    InboxGroup,
    ResolvedBy,
    attention_of,
    inbox_group,
    open_question,
    resolve_note,
    resolved_by,
)
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import (
    get_conversation_service,
    get_settings_store,
)
from openhands.agent_server.experimental_features import INBOX, feature_enabled_now
from openhands.agent_server.models import StoredConversation
from openhands.agent_server.persistence import FileSettingsStore
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.conversation.types import PROJECT_TAG_KEY
from openhands.sdk.errors import NotFound, Unprocessable
from openhands.sdk.utils.datetime import OpenHandsUUID


INBOX_OFF_DETAIL = "The inbox is off; turn on the 'inbox' experimental feature"


async def _require_inbox(
    settings_store: FileSettingsStore = Depends(get_settings_store),
) -> None:
    if not await feature_enabled_now(INBOX.key, settings_store):
        raise NotFound(INBOX_OFF_DETAIL)


inbox_router = APIRouter(
    prefix="/inbox",
    tags=["Inbox"],
    dependencies=[Depends(_require_inbox)],
    # Experimental: out of the OpenAPI schema, so the routes can still change
    # without the REST deprecation runway (see agent_server/AGENTS.md).
    include_in_schema=False,
)


class InboxCounts(BaseModel):
    needs_you: int = 0
    working: int = 0
    idle: int = 0
    resolved: int = 0


class InboxConversation(BaseModel):
    """A conversation in the inbox, with what it needs from the user."""

    conversation_id: OpenHandsUUID
    title: str | None = None
    execution_status: ConversationExecutionStatus
    attention: ConversationAttention = Field(
        description=(
            "`asking` when its last turn ended on a question for the user; the "
            "inbox shows it under `needs_you`."
        )
    )
    ask: str | None = Field(
        default=None,
        description="While `attention` is `asking`: the question, in one line.",
    )
    resolved: ResolvedBy | None = Field(
        default=None,
        description=(
            "`user` when the user resolved it, `auto` when its agent or the "
            "resolution judge found nothing left for the user."
        ),
    )
    resolve_note: str | None = Field(
        default=None, description="While `resolved` is `auto`: why, in one line."
    )
    project_id: str | None = Field(
        default=None, description="The `project` tag, when it has one."
    )
    parent_conversation_id: OpenHandsUUID | None = None
    tags: dict[str, str] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class InboxPage(BaseModel):
    counts: InboxCounts = Field(
        description="How many conversations each group holds, all pages."
    )
    group: InboxGroup | None = Field(
        default=None, description="The group `items` come from, when one was asked."
    )
    items: list[InboxConversation] = Field(
        default_factory=list, description="Newest-updated first."
    )
    next_page_id: str | None = None


def _item(
    stored: StoredConversation, execution_status: ConversationExecutionStatus
) -> InboxConversation:
    tags = stored.tags
    return InboxConversation(
        conversation_id=stored.id,
        title=stored.title,
        execution_status=execution_status,
        attention=attention_of(execution_status, tags),
        ask=open_question(tags),
        resolved=resolved_by(tags),
        resolve_note=resolve_note(tags),
        project_id=tags.get(PROJECT_TAG_KEY) or None,
        parent_conversation_id=stored.parent_conversation_id,
        tags=dict(tags),
        created_at=stored.created_at,
        updated_at=stored.updated_at,
    )


def _order_key(item: InboxConversation) -> tuple[datetime, str]:
    """Newest-updated first; the id breaks ties, so the order is total."""
    return (item.updated_at, item.conversation_id.hex)


def _page_id(item: InboxConversation) -> str:
    """The cursor after ``item``: its place in the order, not the row itself,
    so a page still follows on when that row leaves the group meanwhile."""
    return f"{item.updated_at.isoformat()}~{item.conversation_id.hex}"


def _parse_page_id(page_id: str) -> tuple[datetime, str]:
    stamp, _, hex_id = page_id.rpartition("~")
    try:
        timestamp = datetime.fromisoformat(stamp)
        if timestamp.tzinfo is None:
            raise ValueError("Missing timezone")
        return (timestamp, UUID(hex_id).hex)
    except ValueError as error:
        raise Unprocessable(f"Invalid page_id: {page_id!r}") from error


@inbox_router.get("", response_model=InboxPage)
async def get_inbox(
    group: Annotated[
        InboxGroup | None,
        Query(description="The group to list; leave out for the counts alone."),
    ] = None,
    page_id: Annotated[
        str | None,
        Query(title="Optional next_page_id from the previously returned page"),
    ] = None,
    limit: Annotated[
        int, Query(title="The max number of results in the page", gt=0, le=100)
    ] = 20,
    service: ConversationService = Depends(get_conversation_service),
) -> InboxPage:
    """Count every conversation by inbox group, and list one group's page.

    One pass over the conversation catalog; no event log is read. Archived
    conversations are left out, as the ordinary conversation search does.
    """
    counts: Counter[InboxGroup] = Counter()
    members: list[InboxConversation] = []
    for stored, execution_status in await service.list_cataloged_conversations():
        if stored.archived_at is not None:
            continue
        item_group = inbox_group(attention_of(execution_status, stored.tags))
        counts[item_group] += 1
        if item_group == group:
            members.append(_item(stored, execution_status))
    members.sort(key=_order_key, reverse=True)
    if page_id:
        after = _parse_page_id(page_id)
        members = [item for item in members if _order_key(item) < after]
    page = members[:limit]
    next_page_id = _page_id(page[-1]) if len(members) > limit else None
    return InboxPage(
        counts=InboxCounts(**{g.value: n for g, n in counts.items()}),
        group=group,
        items=page,
        next_page_id=next_page_id,
    )


async def _set_resolved(
    service: ConversationService, conversation_id: UUID, resolved: bool
) -> Response:
    if await service.attention.set_resolved(conversation_id, resolved) is None:
        raise NotFound("Conversation not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@inbox_router.post(
    "/{conversation_id}/resolve",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: {"description": "Conversation not found"}},
)
async def resolve_conversation(
    conversation_id: UUID,
    service: ConversationService = Depends(get_conversation_service),
) -> Response:
    """Resolve a conversation for the user (``resolved=user``). Idempotent.

    It replaces an automatic resolve and its note. The user's next message in
    the conversation reopens it.
    """
    return await _set_resolved(service, conversation_id, True)


@inbox_router.post(
    "/{conversation_id}/reopen",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: {"description": "Conversation not found"}},
)
async def reopen_conversation(
    conversation_id: UUID,
    service: ConversationService = Depends(get_conversation_service),
) -> Response:
    """Reopen a resolved conversation: removes ``resolved`` and its note.
    Idempotent."""
    return await _set_resolved(service, conversation_id, False)
