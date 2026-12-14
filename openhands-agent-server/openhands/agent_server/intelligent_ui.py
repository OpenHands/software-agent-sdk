"""The intelligent interface's helper model.

The user turns on the ``intelligent_ui`` experimental feature and picks, right
under its switch, one of their saved LLM profiles to be the helper, with a
daily spending limit (:class:`~openhands.agent_server.persistence.models.\
IntelligentUISettings`). Turned off, everything works as it did before.

:func:`ask_helper` makes one stateless call on the helper's profile and returns
its text, or ``None`` when the niceties should not show: the feature is off,
no helper is picked, today's limit is spent, or the helper keeps failing. It
never falls back to the conversation's own model, so a nicety never costs what
an agent costs. Each call's cost goes in a small ledger next to the settings
(:class:`HelperLedger`), which the limit and the settings route read.
"""

import asyncio
import os
import re
import tempfile
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Final, Literal

import litellm
from pydantic import BaseModel, Field

from openhands.agent_server.experimental_features import (
    INTELLIGENT_UI,
    feature_enabled_now,
)
from openhands.agent_server.persistence import (
    IntelligentUISettings,
    PersistedSettings,
    ServerStores,
    run_store,
)
from openhands.agent_server.project_turns import TurnEnded
from openhands.sdk import LLM, Message, TextContent
from openhands.sdk.logger import get_logger


logger = get_logger(__name__)

HELPER_USAGE_PREFIX: Final[str] = "helper"
HELPER_TIMEOUT_SECONDS: Final[int] = 30

FAILURES_BEFORE_HOLD: Final[int] = 2
"""After this many failed calls in a row the helper is held: niceties hide
until a test call works, or :data:`HOLD_RETRY_AFTER` passes."""
HOLD_RETRY_AFTER: Final[timedelta] = timedelta(minutes=10)

LEDGER_FILE: Final[str] = "helper-usage.json"
LEDGER_DAYS_KEPT: Final[int] = 7

# A typical nicety: a few hundred words in, a line or three out.
TYPICAL_INPUT_TOKENS: Final[int] = 900
TYPICAL_OUTPUT_TOKENS: Final[int] = 80


class DayUsage(BaseModel):
    cost: float = 0.0
    uses: int = 0


class HelperUsage(BaseModel):
    """What the helper did lately, as saved in the ledger."""

    days: dict[str, DayUsage] = Field(default_factory=dict)
    last_ok_at: datetime | None = None
    last_error: str | None = None
    last_error_at: datetime | None = None
    failures: int = 0

    def today(self, today: date) -> DayUsage:
        return self.days.get(today.isoformat(), DayUsage())

    def week(self, today: date) -> DayUsage:
        first = today - timedelta(days=LEDGER_DAYS_KEPT - 1)
        days = [d for key, d in self.days.items() if date.fromisoformat(key) >= first]
        return DayUsage(cost=sum(d.cost for d in days), uses=sum(d.uses for d in days))

    def held(self, now: datetime) -> bool:
        """Failing: niceties hide until a call works again."""
        return (
            self.failures >= FAILURES_BEFORE_HOLD
            and self.last_error_at is not None
            and now - self.last_error_at < HOLD_RETRY_AFTER
        )


class HelperLedger:
    """The helper's spend and health, in one JSON file per server.

    One lock serializes this process's writes; the file is replaced
    atomically, so a reader never sees half of it.
    """

    _lock = threading.Lock()

    def __init__(self, base_dir: Path) -> None:
        self.path = base_dir / LEDGER_FILE

    def read(self) -> HelperUsage:
        try:
            return HelperUsage.model_validate_json(self.path.read_text())
        except FileNotFoundError:
            return HelperUsage()
        except ValueError:
            logger.warning("Unreadable helper ledger %s; starting over", self.path)
            return HelperUsage()

    def record_success(self, cost: float, today: date, now: datetime) -> None:
        with self._lock:
            usage = self.read()
            day = usage.today(today)
            usage.days[today.isoformat()] = DayUsage(
                cost=day.cost + cost, uses=day.uses + 1
            )
            first_kept = today - timedelta(days=LEDGER_DAYS_KEPT - 1)
            usage.days = {
                key: value
                for key, value in usage.days.items()
                if date.fromisoformat(key) >= first_kept
            }
            usage.last_ok_at = now
            usage.failures = 0
            usage.last_error = None
            self._write(usage)

    def record_failure(self, error: str, now: datetime) -> None:
        with self._lock:
            usage = self.read()
            usage.failures += 1
            usage.last_error = error
            usage.last_error_at = now
            self._write(usage)

    def forget_failures(self) -> None:
        """A newly picked helper starts with a clean record; spend stays."""
        with self._lock:
            usage = self.read()
            if usage.failures or usage.last_error:
                usage.failures = 0
                usage.last_error = None
                usage.last_error_at = None
                self._write(usage)

    def _write(self, usage: HelperUsage) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".helper-usage-")
        with os.fdopen(fd, "w") as handle:
            handle.write(usage.model_dump_json())
        os.replace(tmp, self.path)


def ledger(stores: ServerStores) -> HelperLedger:
    return HelperLedger(stores.profile_dir)


def cost_per_use(model: str) -> float | None:
    """What a typical nicety costs on ``model``, in US dollars, from
    LiteLLM's price list; ``None`` when the model has no known price."""
    try:
        info = litellm.get_model_info(model)
    except Exception:
        return None
    prompt = info.get("input_cost_per_token")
    completion = info.get("output_cost_per_token")
    if prompt is None or completion is None:
        return None
    return prompt * TYPICAL_INPUT_TOKENS + completion * TYPICAL_OUTPUT_TOKENS


HelperStatus = Literal["off", "ready", "missing", "paused", "failing"]


@dataclass(frozen=True)
class HelperState:
    """Why the helper may or may not run now."""

    status: HelperStatus
    profile: str | None
    usage: HelperUsage
    limit: float


def helper_state(
    settings: IntelligentUISettings,
    usage: HelperUsage,
    profiles: set[str],
    now: datetime,
) -> HelperState:
    today = now.astimezone().date()
    profile = settings.helper_profile
    status: HelperStatus
    if profile is None:
        status = "off"
    elif profile not in profiles:
        status = "missing"
    elif usage.held(now):
        status = "failing"
    elif usage.today(today).cost >= settings.daily_limit:
        status = "paused"
    else:
        status = "ready"
    return HelperState(status, profile, usage, settings.daily_limit)


def _profile_names(stores: ServerStores) -> set[str]:
    return {str(s["name"]) for s in stores.llm_profiles.list_summaries()}


async def settings_in_effect(stores: ServerStores) -> IntelligentUISettings | None:
    """The helper settings while the intelligent interface is on, else None."""
    if not await feature_enabled_now(INTELLIGENT_UI.key, stores.settings):
        return None
    try:
        settings = await run_store(stores.settings.load) or PersistedSettings()
    except (PermissionError, OSError, ValueError):
        return None
    return settings.intelligent_ui


def _reply_text(message: Message) -> str:
    return "".join(
        part.text for part in message.content if isinstance(part, TextContent)
    ).strip()


def _call(llm: LLM, system: str, user: str) -> tuple[str, float]:
    response = llm.generate(
        messages=[
            Message(role="system", content=[TextContent(text=system)]),
            Message(role="user", content=[TextContent(text=user)]),
        ],
        store=False,
    )
    return _reply_text(response.message), response.metrics.accumulated_cost


class _Admissions:
    """Calls in flight on one server, so concurrent niceties cannot all pass
    the daily limit before any of them records its cost.

    A call is admitted with an estimate of its cost reserved: the model's
    typical price, else today's average use. Without either, it waits until
    no other call is in flight. Reservations count toward the limit until
    the call settles.
    """

    def __init__(self) -> None:
        self.changed = asyncio.Condition()
        self.in_flight = 0
        self.reserved = 0.0


_admissions: dict[tuple[int, Path], _Admissions] = {}


def _admissions_for(book: HelperLedger) -> _Admissions:
    key = (id(asyncio.get_running_loop()), book.path)
    found = _admissions.get(key)
    if found is None:
        found = _admissions[key] = _Admissions()
    return found


def _estimate(model: str, today: DayUsage) -> float | None:
    typical = cost_per_use(model)
    if typical is not None:
        return typical
    return today.cost / today.uses if today.uses else None


async def _admit(
    book: HelperLedger, limit: float, model: str
) -> tuple[_Admissions, float] | None:
    """Reserve room under ``limit`` for one call, waiting for calls in flight
    when the room is unclear; None when today's limit is spent."""
    admissions = _admissions_for(book)
    async with admissions.changed:
        while True:
            usage = await asyncio.to_thread(book.read)
            today = usage.today(datetime.now(UTC).astimezone().date())
            committed = today.cost + admissions.reserved
            if committed >= limit:
                if not admissions.in_flight:
                    return None
            else:
                estimate = _estimate(model, today)
                fits = estimate is not None and committed + estimate <= limit
                if not admissions.in_flight or fits:
                    reserved = estimate or 0.0
                    admissions.in_flight += 1
                    admissions.reserved += reserved
                    return admissions, reserved
            await admissions.changed.wait()


async def _settle(admissions: _Admissions, reserved: float) -> None:
    async with admissions.changed:
        admissions.in_flight -= 1
        admissions.reserved -= reserved
        admissions.changed.notify_all()


async def ask_helper(
    stores: ServerStores,
    purpose: str,
    system: str,
    user: str,
    *,
    max_output_tokens: int = 200,
    force: bool = False,
) -> str | None:
    """One stateless call on the helper's profile, or ``None`` when the
    niceties should not show. Never raises: a nicety failing must not break
    what asked for it. ``force`` skips the failure hold (a test call)."""
    settings = await settings_in_effect(stores)
    if settings is None or settings.helper_profile is None:
        return None
    book = ledger(stores)
    now = datetime.now(UTC)
    usage = await asyncio.to_thread(book.read)
    profiles = await asyncio.to_thread(_profile_names, stores)
    state = helper_state(settings, usage, profiles, now)
    if state.status not in ("ready", "failing") or (
        state.status == "failing" and not force
    ):
        return None
    try:
        loaded = await asyncio.to_thread(
            stores.llm_profiles.load, settings.helper_profile
        )
    except Exception as error:
        message = short_error(error)
        logger.warning("Helper profile for %s failed to load: %s", purpose, message)
        await asyncio.to_thread(book.record_failure, message, datetime.now(UTC))
        return None
    admitted = await _admit(book, settings.daily_limit, loaded.model)
    if admitted is None:
        return None
    try:
        llm = loaded.model_copy(
            update={
                "usage_id": f"{HELPER_USAGE_PREFIX}:{purpose}",
                "timeout": HELPER_TIMEOUT_SECONDS,
                "num_retries": 1,
                "max_output_tokens": max_output_tokens,
            }
        )
        text, cost = await asyncio.to_thread(_call, llm, system, user)
    except Exception as error:
        message = short_error(error)
        logger.warning("Helper call for %s failed: %s", purpose, message)
        await asyncio.to_thread(book.record_failure, message, datetime.now(UTC))
        return None
    else:
        await asyncio.to_thread(
            book.record_success, cost, now.astimezone().date(), datetime.now(UTC)
        )
        return text or None
    finally:
        await _settle(*admitted)


_ERROR_PREFIX = re.compile(r"^(?:[\w.]*(?:Error|Exception)\s*[:-]\s*)+")
_REQUEST_ID = re.compile(r"\s*\(request_id:[^)]*\)")


def short_error(error: BaseException) -> str:
    """The provider's own sentence, without the chain of wrapper class names
    LiteLLM puts in front of it, for the user to read in one line."""
    text = _REQUEST_ID.sub("", " ".join(str(error).split()))
    text = _ERROR_PREFIX.sub("", text) or type(error).__name__
    return text if len(text) <= 160 else text[:159] + "…"


SUMMARY_MAX_CHARS = 120

_SUMMARY_SYSTEM = """\
You write the one line a busy user reads on a project board to know where a \
conversation with an AI coding agent stands. At most 12 words. Say what is \
done or happening and, if anything waits on the user, what. Plain text, no \
Markdown, present tense, no preamble, no quotes, no trailing period."""


async def summarize_turn(
    stores: Callable[[], ServerStores | None],
    context: Callable[[], Awaitable[tuple[str | None, list[str]]]],
    turn: str | None,
    ended: TurnEnded,
) -> str | None:
    """One line on where a project conversation stands after ``ended``, from
    the helper model; None when there is no helper to ask."""
    server_stores = stores()
    if server_stores is None or not ended.text:
        return None
    task, _earlier = await context()
    request = ended.judged.request if ended.judged is not None else None
    parts = [
        f"The conversation's task:\n{(task or '')[:1500]}",
        f"The latest request:\n{request[:1500]}" if request else "",
        f"The agent's latest reply:\n{ended.text[-3000:]}",
        "The reply waits on the user."
        if turn == "asking"
        else "Nothing in the reply asks the user anything.",
    ]
    text = await ask_helper(
        server_stores,
        "summary",
        _SUMMARY_SYSTEM,
        "\n\n".join(part for part in parts if part),
        max_output_tokens=60,
    )
    if text is None:
        return None
    line = " ".join(text.replace("`", "").replace("**", "").split())
    return line.strip("\"'“” .")[:SUMMARY_MAX_CHARS] or None
