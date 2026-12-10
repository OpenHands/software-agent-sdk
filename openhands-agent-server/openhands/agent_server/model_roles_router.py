"""Routes for the intelligent interface: model roles and suggested replies.

Experimental: answered only while the ``intelligent_ui`` feature is on, and
left out of the OpenAPI schema (see agent_server/AGENTS.md).
"""

import asyncio
from collections import OrderedDict
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Annotated, Final

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from openhands.agent_server.dependencies import (
    get_event_service,
    get_settings_store,
    get_stores,
)
from openhands.agent_server.event_service import EventService
from openhands.agent_server.experimental_features import (
    INTELLIGENT_UI,
    feature_enabled_now,
)
from openhands.agent_server.model_roles import (
    ROLE_NAMES,
    HelperUsage,
    RoleName,
    RoleStatus,
    ask_helper,
    cost_per_use,
    helper_state,
    ledger,
)
from openhands.agent_server.persistence import (
    FileSettingsStore,
    ModelRoles,
    PersistedSettings,
    ServerStores,
    run_store,
)
from openhands.agent_server.project_turns import starts_turn
from openhands.sdk.conversation.title_utils import extract_message_text
from openhands.sdk.errors import Conflict, NotFound, Unprocessable
from openhands.sdk.event import ActionEvent, Event, MessageEvent
from openhands.sdk.tool.builtins.finish import FinishAction


INTELLIGENT_UI_OFF_DETAIL = "The intelligent interface is turned off"


async def _require_intelligent_ui(
    settings_store: Annotated[FileSettingsStore, Depends(get_settings_store)],
) -> None:
    if not await feature_enabled_now(INTELLIGENT_UI.key, settings_store):
        raise NotFound(INTELLIGENT_UI_OFF_DETAIL)


model_roles_router = APIRouter(
    tags=["Intelligent interface"],
    dependencies=[Depends(_require_intelligent_ui)],
    include_in_schema=False,
)


class RoleInfo(BaseModel):
    role: RoleName
    profile: str | None = Field(
        description="The saved LLM profile the role uses; None for its default."
    )
    model: str | None = None
    status: RoleStatus = Field(
        description=(
            "`off`: nothing picked (helper) · `default`: the role's own default "
            "(decisions: `resolution_judge`) · `ready` · `missing`: the profile "
            "was deleted · `paused`: today's limit is spent (helper) · "
            "`failing`: the last calls failed (helper)."
        )
    )
    cost_per_use: float | None = Field(
        default=None, description="Typical cost of one use, in US dollars."
    )


class HelperSpend(BaseModel):
    daily_limit: float
    today_cost: float
    today_uses: int
    week_cost: float
    week_uses: int
    last_ok_at: datetime | None = None
    last_error: str | None = None
    last_error_at: datetime | None = None


class ProfileChoice(BaseModel):
    profile: str
    model: str
    cost_per_use: float | None = None


class ModelRolesResponse(BaseModel):
    roles: list[RoleInfo]
    helper: HelperSpend
    choices: list[ProfileChoice] = Field(
        description="Every saved LLM profile, cheapest typical use first."
    )


class ModelRolesUpdate(BaseModel):
    """Fields left out keep their value; ``null`` clears a role."""

    helper: str | None = None
    decisions: str | None = None
    oracle: str | None = None
    helper_daily_limit: float | None = Field(default=None, ge=0)


def _choices(stores: ServerStores) -> list[ProfileChoice]:
    choices = [
        ProfileChoice(
            profile=str(s["name"]),
            model=str(s.get("model") or ""),
            cost_per_use=cost_per_use(str(s.get("model") or "")),
        )
        for s in stores.llm_profiles.list_summaries()
    ]
    return sorted(
        choices,
        key=lambda c: (c.cost_per_use is None, c.cost_per_use or 0.0, c.profile),
    )


def _describe(
    roles: ModelRoles, usage: HelperUsage, choices: list[ProfileChoice]
) -> ModelRolesResponse:
    by_name = {c.profile: c for c in choices}
    now = datetime.now(UTC)
    helper = helper_state(roles, usage, set(by_name), now)

    def info(role: RoleName) -> RoleInfo:
        profile: str | None = roles.model_dump()[role]
        choice = by_name.get(profile) if profile else None
        status: RoleStatus
        if role == "helper":
            status = helper.status
        elif profile is None:
            status = "default" if role == "decisions" else "off"
        else:
            status = "ready" if choice else "missing"
        return RoleInfo(
            role=role,
            profile=profile,
            model=choice.model if choice else None,
            status=status,
            cost_per_use=choice.cost_per_use if choice else None,
        )

    today = now.astimezone().date()
    day, week = usage.today(today), usage.week(today)
    return ModelRolesResponse(
        roles=[info(role) for role in ROLE_NAMES],
        helper=HelperSpend(
            daily_limit=roles.helper_daily_limit,
            today_cost=day.cost,
            today_uses=day.uses,
            week_cost=week.cost,
            week_uses=week.uses,
            last_ok_at=usage.last_ok_at,
            last_error=usage.last_error,
            last_error_at=usage.last_error_at,
        ),
        choices=choices,
    )


async def _current(stores: ServerStores) -> ModelRolesResponse:
    settings = await run_store(stores.settings.load) or PersistedSettings()
    usage = await asyncio.to_thread(ledger(stores).read)
    choices = await asyncio.to_thread(_choices, stores)
    return _describe(settings.model_roles, usage, choices)


@model_roles_router.get("/model-roles", response_model=ModelRolesResponse)
async def get_model_roles(
    stores: Annotated[ServerStores, Depends(get_stores)],
) -> ModelRolesResponse:
    """The user's model roles, what the helper spent, and the profiles to
    pick from."""
    return await _current(stores)


@model_roles_router.patch("/model-roles", response_model=ModelRolesResponse)
async def update_model_roles(
    payload: ModelRolesUpdate,
    stores: Annotated[ServerStores, Depends(get_stores)],
) -> ModelRolesResponse:
    """Pick, change or clear roles, or change the helper's daily limit."""
    changes = payload.model_dump(include=payload.model_fields_set)
    names = {str(s["name"]) for s in stores.llm_profiles.list_summaries()}
    for role in ROLE_NAMES:
        picked = changes.get(role)
        if picked is not None and picked not in names:
            raise Unprocessable(f"No saved LLM profile named {picked!r}")
    if changes.get("helper_daily_limit", 0) is None:
        changes.pop("helper_daily_limit")

    switched = False

    def apply(settings: PersistedSettings) -> PersistedSettings:
        nonlocal switched
        previous = settings.model_roles.helper
        settings.model_roles = settings.model_roles.model_copy(update=changes)
        switched = settings.model_roles.helper != previous
        return settings

    try:
        await run_store(stores.settings.update, apply)
    except RuntimeError:
        raise Conflict("Settings file is corrupted or encrypted with a different key")
    if switched:
        await asyncio.to_thread(ledger(stores).forget_failures)
    return await _current(stores)


class HelperTest(BaseModel):
    ok: bool
    roles: ModelRolesResponse


@model_roles_router.post("/model-roles/helper/test", response_model=HelperTest)
async def test_helper(
    stores: Annotated[ServerStores, Depends(get_stores)],
) -> HelperTest:
    """Make one tiny call on the helper, even while it is failing, so the
    user can see whether it works again. Counts toward today's spend."""
    reply = await ask_helper(
        stores,
        "test",
        "You check that a model answers. Reply with the single word: ready",
        "Are you there?",
        max_output_tokens=5,
        force=True,
    )
    return HelperTest(ok=reply is not None, roles=await _current(stores))


# Suggested replies

_REPLIES_SYSTEM = """\
You suggest what the user might send next to an AI coding agent, after the \
agent's latest reply. Give at most three short replies, each under 60 \
characters, in the user's own voice: answers to a question the agent asked, \
or the natural next step. One reply per line, no numbering, no quotes. If the \
agent offered options, the first lines are those options. Return nothing if no \
reply would help."""

REPLY_MAX_LENGTH: Final[int] = 80
REPLIES_KEPT: Final[int] = 3
_EVENTS_READ: Final[int] = 400
_CACHE_SIZE: Final[int] = 256


class SuggestedReplies(BaseModel):
    replies: list[str] = Field(
        default_factory=list,
        description="Empty when the helper is off, paused or failing.",
    )
    for_event_id: str | None = Field(
        default=None, description="The agent message the replies answer."
    )
    profile: str | None = None
    model: str | None = None
    cost_per_use: float | None = None


_cache: "OrderedDict[tuple[str, str], list[str]]" = OrderedDict()


def _agent_text(event: Event) -> str | None:
    if isinstance(event, MessageEvent) and event.source == "agent":
        return extract_message_text(event) or None
    if (
        isinstance(event, ActionEvent)
        and event.source == "agent"
        and isinstance(event.action, FinishAction)
    ):
        return event.action.message or None
    return None


def last_exchange(events: Iterator[Event]) -> tuple[Event, str, str | None] | None:
    """The agent's latest reply and the user message it answers, read newest
    first and at most :data:`_EVENTS_READ` events back. None while the user
    spoke last."""
    reply: tuple[Event, str] | None = None
    for count, event in enumerate(events):
        if count >= _EVENTS_READ:
            break
        if reply is None:
            if starts_turn(event):
                return None
            text = _agent_text(event)
            if text:
                reply = (event, text)
        elif starts_turn(event):
            assert isinstance(event, MessageEvent)
            return reply[0], reply[1], extract_message_text(event) or None
    return (reply[0], reply[1], None) if reply else None


def parse_replies(text: str) -> list[str]:
    replies: list[str] = []
    for line in text.splitlines():
        reply = line.strip().lstrip("-*•0123456789.) ").strip().strip("\"'“”")
        if reply and len(reply) <= REPLY_MAX_LENGTH and reply not in replies:
            replies.append(reply)
    return replies[:REPLIES_KEPT]


@model_roles_router.post(
    "/conversations/{conversation_id}/suggested-replies",
    response_model=SuggestedReplies,
)
async def suggested_replies(
    stores: Annotated[ServerStores, Depends(get_stores)],
    event_service: Annotated[EventService, Depends(get_event_service)],
) -> SuggestedReplies:
    """Up to three replies the user might send next, made by the helper
    model. Asked again for the same agent message, it answers from memory
    without a new call."""
    exchange = await event_service.scan_events(last_exchange)
    if exchange is None:
        return SuggestedReplies()
    event, reply, request = exchange
    key = (str(event_service.stored.id), event.id)
    replies = _cache.get(key)
    if replies is None:
        user = f"The agent's latest reply:\n{reply[-4000:]}"
        if request:
            user = f"The user's request:\n{request[-2000:]}\n\n{user}"
        text = await ask_helper(stores, "replies", _REPLIES_SYSTEM, user)
        if text is None:
            return SuggestedReplies(for_event_id=event.id)
        replies = parse_replies(text)
        _cache[key] = replies
        while len(_cache) > _CACHE_SIZE:
            _cache.popitem(last=False)
    roles = await _current(stores)
    helper = roles.roles[0]
    return SuggestedReplies(
        replies=replies,
        for_event_id=event.id,
        profile=helper.profile,
        model=helper.model,
        cost_per_use=helper.cost_per_use,
    )
