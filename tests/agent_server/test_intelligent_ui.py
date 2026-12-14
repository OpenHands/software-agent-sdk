"""Tests for the intelligent interface's helper model and its settings."""

import asyncio
import threading
import time
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from openhands.agent_server import intelligent_ui
from openhands.agent_server.api import add_domain_error_handler
from openhands.agent_server.dependencies import get_settings_store, get_stores
from openhands.agent_server.intelligent_ui import (
    HelperLedger,
    ask_helper,
    ledger,
)
from openhands.agent_server.intelligent_ui_router import (
    intelligent_ui_router,
    last_exchange,
    parse_replies,
)
from openhands.agent_server.persistence import (
    IntelligentUISettings,
    PersistedSettings,
    ServerStores,
)
from openhands.sdk import LLM
from openhands.sdk.event import ActionEvent, MessageEvent
from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.tool.builtins.finish import FinishAction


def _turn_on(stores: ServerStores, ui: IntelligentUISettings) -> None:
    stores.settings.save(
        PersistedSettings(
            experimental_features={"intelligent_ui": True}, intelligent_ui=ui
        )
    )


def _save_profile(stores: ServerStores, name: str, model: str) -> None:
    stores.llm_profiles.save(
        name,
        LLM(model=model, api_key=SecretStr("k"), usage_id=name),
        include_secrets=True,
    )


@pytest.fixture
def calls(monkeypatch) -> list[tuple[str, str]]:
    """Every helper call as (model, usage_id); each answers 'ok' for $0.01."""
    seen: list[tuple[str, str]] = []

    def fake_call(llm: LLM, system: str, user: str) -> tuple[str, float]:
        seen.append((llm.model, llm.usage_id))
        return "ok", 0.01

    monkeypatch.setattr(intelligent_ui, "_call", fake_call)
    return seen


# ask_helper


@pytest.mark.asyncio
async def test_helper_stays_off_without_the_feature_or_a_picked_model(
    server_stores, calls
):
    _save_profile(server_stores, "small", "deepseek/deepseek-chat")
    server_stores.settings.save(
        PersistedSettings(intelligent_ui=IntelligentUISettings(helper_profile="small"))
    )
    assert await ask_helper(server_stores, "summary", "s", "u") is None

    _turn_on(server_stores, IntelligentUISettings())
    assert await ask_helper(server_stores, "summary", "s", "u") is None
    assert calls == []


@pytest.mark.asyncio
async def test_helper_runs_on_its_profile_and_records_the_spend(server_stores, calls):
    _save_profile(server_stores, "small", "deepseek/deepseek-chat")
    _turn_on(server_stores, IntelligentUISettings(helper_profile="small"))

    assert await ask_helper(server_stores, "summary", "s", "u") == "ok"

    assert calls == [("deepseek/deepseek-chat", "helper:summary")]
    today = ledger(server_stores).read().today(datetime.now(UTC).astimezone().date())
    assert (today.uses, today.cost) == (1, 0.01)


@pytest.mark.asyncio
async def test_helper_pauses_once_the_daily_limit_is_spent(server_stores, calls):
    _save_profile(server_stores, "small", "deepseek/deepseek-chat")
    _turn_on(
        server_stores, IntelligentUISettings(helper_profile="small", daily_limit=0.015)
    )

    assert await ask_helper(server_stores, "a", "s", "u") == "ok"
    assert await ask_helper(server_stores, "b", "s", "u") == "ok"
    assert await ask_helper(server_stores, "c", "s", "u") is None
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_concurrent_calls_cannot_overspend_the_daily_limit(
    server_stores, monkeypatch
):
    # A model with no known price and no spend yet: nothing to estimate from.
    _save_profile(server_stores, "local", "custom/unpriced-model")
    _turn_on(
        server_stores, IntelligentUISettings(helper_profile="local", daily_limit=0.01)
    )
    started = 0

    def slow_call(llm: LLM, system: str, user: str) -> tuple[str, float]:
        nonlocal started
        started += 1
        time.sleep(0.05)
        return "ok", 0.01

    monkeypatch.setattr(intelligent_ui, "_call", slow_call)

    replies = await asyncio.gather(
        *(ask_helper(server_stores, f"p{i}", "s", "u") for i in range(3))
    )

    assert replies.count("ok") == 1 and replies.count(None) == 2
    assert started == 1
    today = datetime.now(UTC).astimezone().date()
    assert ledger(server_stores).read().today(today).cost == pytest.approx(0.01)


@pytest.mark.asyncio
async def test_a_known_price_lets_calls_run_together_within_the_limit(
    server_stores, monkeypatch
):
    _save_profile(server_stores, "small", "deepseek/deepseek-chat")
    _turn_on(
        server_stores, IntelligentUISettings(helper_profile="small", daily_limit=1.0)
    )
    monkeypatch.setattr(intelligent_ui, "cost_per_use", lambda model: 0.3)
    lock = threading.Lock()
    three_running = threading.Event()
    running = 0
    most = 0

    def slow_call(llm: LLM, system: str, user: str) -> tuple[str, float]:
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
            if running == 3:
                three_running.set()
        three_running.wait(timeout=2)
        with lock:
            running -= 1
        return "ok", 0.3

    monkeypatch.setattr(intelligent_ui, "_call", slow_call)

    replies = await asyncio.gather(
        *(ask_helper(server_stores, f"p{i}", "s", "u") for i in range(4))
    )

    # Three fit under $1 at $0.30 each; the fourth waits, then finds $0.90
    # spent and runs as the last one admitted (the limit pauses once reached).
    assert replies.count("ok") == 4
    assert most == 3


@pytest.mark.asyncio
async def test_a_failing_helper_is_held_until_a_test_call_works(
    server_stores, monkeypatch
):
    _save_profile(server_stores, "small", "deepseek/deepseek-chat")
    _turn_on(server_stores, IntelligentUISettings(helper_profile="small"))
    attempts: list[str] = []
    answer: list[str | Exception] = [RuntimeError("401 invalid key")]

    def flaky_call(llm: LLM, system: str, user: str) -> tuple[str, float]:
        attempts.append(llm.usage_id)
        if isinstance(answer[0], Exception):
            raise answer[0]
        return answer[0], 0.0

    monkeypatch.setattr(intelligent_ui, "_call", flaky_call)

    assert await ask_helper(server_stores, "a", "s", "u") is None
    assert await ask_helper(server_stores, "b", "s", "u") is None
    # Held now: no third call.
    assert await ask_helper(server_stores, "c", "s", "u") is None
    assert len(attempts) == 2
    assert "401 invalid key" in (ledger(server_stores).read().last_error or "")

    answer[0] = "ready"
    assert await ask_helper(server_stores, "test", "s", "u", force=True) == "ready"
    assert await ask_helper(server_stores, "d", "s", "u") == "ready"


def test_ledger_keeps_a_week_and_survives_a_corrupt_file(tmp_path):
    book = HelperLedger(tmp_path)
    book.path.write_text("{not json")
    assert book.read().days == {}

    today = date(2026, 12, 9)
    now = datetime(2026, 12, 9, 12, tzinfo=UTC)
    book.record_success(0.5, today - timedelta(days=9), now)
    book.record_success(0.25, today, now)

    usage = book.read()
    assert list(usage.days) == ["2026-12-09"]
    assert usage.week(today).cost == 0.25


# Routes


@pytest.fixture
async def client(server_stores: ServerStores) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    add_domain_error_handler(app)
    app.dependency_overrides[get_settings_store] = lambda: server_stores.settings
    app.dependency_overrides[get_stores] = lambda: server_stores
    app.include_router(intelligent_ui_router, prefix="/api")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


URL = "/api/settings/intelligent-ui"


@pytest.mark.asyncio
async def test_settings_answer_404_with_the_feature_off(client):
    assert (await client.get(URL)).status_code == 404


@pytest.mark.asyncio
async def test_picking_the_helper_and_reading_it_back(client, server_stores):
    _turn_on(server_stores, IntelligentUISettings())
    _save_profile(server_stores, "small", "deepseek/deepseek-chat")
    _save_profile(server_stores, "big", "anthropic/claude-opus-4-5")

    before = (await client.get(URL)).json()
    assert (before["helper"]["profile"], before["helper"]["status"]) == (None, "off")
    assert before["daily_limit"] == 0.25
    # Cheapest typical use first.
    assert [c["profile"] for c in before["choices"]] == ["small", "big"]

    response = await client.patch(
        URL, json={"helper_profile": "small", "daily_limit": 0.5}
    )
    assert response.status_code == 200
    body = response.json()
    assert (body["helper"]["profile"], body["helper"]["status"]) == ("small", "ready")
    assert body["helper"]["model"] == "deepseek/deepseek-chat"
    assert body["daily_limit"] == 0.5

    kept = await client.patch(URL, json={"daily_limit": 1})
    assert kept.json()["helper"]["profile"] == "small"
    cleared = await client.patch(URL, json={"helper_profile": None})
    assert cleared.json()["helper"]["status"] == "off"
    assert cleared.json()["daily_limit"] == 1


@pytest.mark.asyncio
async def test_switching_the_helper_forgets_its_failures(client, server_stores):
    _turn_on(server_stores, IntelligentUISettings(helper_profile="broken"))
    _save_profile(server_stores, "broken", "deepseek/deepseek-chat")
    _save_profile(server_stores, "small", "deepseek/deepseek-chat")
    book = ledger(server_stores)
    now = datetime.now(UTC)
    book.record_success(0.01, now.date(), now)
    book.record_failure("bad key", now)
    book.record_failure("bad key", now)
    assert (await client.get(URL)).json()["helper"]["status"] == "failing"

    response = await client.patch(URL, json={"helper_profile": "small"})

    body = response.json()
    assert body["helper"]["status"] == "ready"
    assert body["spend"]["last_error"] is None
    assert body["spend"]["today_cost"] == 0.01


@pytest.mark.asyncio
async def test_picking_an_unknown_profile_is_refused(client, server_stores):
    _turn_on(server_stores, IntelligentUISettings())

    response = await client.patch(URL, json={"helper_profile": "nope"})

    assert response.status_code == 422
    settings = server_stores.settings.load()
    assert settings is not None and settings.intelligent_ui.helper_profile is None


@pytest.mark.asyncio
async def test_a_deleted_helper_profile_shows_as_missing(client, server_stores):
    _turn_on(server_stores, IntelligentUISettings(helper_profile="gone"))

    helper = (await client.get(URL)).json()["helper"]

    assert helper["status"] == "missing"


# Suggested replies


def _user(text: str) -> MessageEvent:
    return MessageEvent(
        source="user",
        llm_message=Message(role="user", content=[TextContent(text=text)]),
    )


def _agent(text: str) -> MessageEvent:
    return MessageEvent(
        source="agent",
        llm_message=Message(role="assistant", content=[TextContent(text=text)]),
    )


def _finish(text: str) -> ActionEvent:
    return ActionEvent(
        source="agent",
        thought=[TextContent(text="")],
        action=FinishAction(message=text),
        tool_name="finish",
        tool_call_id="call_1",
        tool_call=MessageToolCall(
            id="call_1", name="finish", arguments="{}", origin="completion"
        ),
        llm_response_id="r1",
    )


def test_last_exchange_pairs_the_latest_reply_with_its_request():
    reply = _finish("Opened PR #12.")
    newest_first = [reply, _agent("Working on it"), _user("Fix it"), _agent("Hi")]

    found = last_exchange(iter(newest_first))

    assert found is not None
    assert (found[0].id, found[1], found[2]) == (reply.id, "Opened PR #12.", "Fix it")


def test_no_suggestions_while_the_user_spoke_last():
    assert last_exchange(iter([_user("And the docs?"), _agent("Done.")])) is None
    assert last_exchange(iter([])) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            'Ship it\n- Show me the diff\n3. "Add a test"',
            ["Ship it", "Show me the diff", "Add a test"],
        ),  # noqa: E501
        ("Yes\nYes\n\nNo\nMaybe\nLater", ["Yes", "No", "Maybe"]),
        ("", []),
        ("x" * 200, []),
    ],
)
def test_parse_replies_keeps_three_short_distinct_lines(text, expected):
    assert parse_replies(text) == expected


async def test_summary_is_plain_text(monkeypatch):
    from openhands.agent_server.project_turns import TurnEnded

    async def helper(*_args, **_kwargs):
        return "  `count.py` **done** and tested.\n"

    async def context():
        return "write count.py", []

    monkeypatch.setattr(intelligent_ui, "ask_helper", helper)
    ended = TurnEnded(
        turn="finished",
        ask=None,
        score=None,
        text="Done.",
        sender=None,
        sender_known=False,
        judged=None,
    )
    line = await intelligent_ui.summarize_turn(lambda: object(), context, None, ended)  # type: ignore[arg-type]
    assert line == "count.py done and tested"


def test_short_error_keeps_the_providers_sentence():
    error = Exception(
        "litellm.AuthenticationError: AuthenticationError: DeepseekException - "
        "Authentication Fails, Your api key: ****-key is invalid (request_id: 1)"
    )
    assert (
        intelligent_ui.short_error(error)
        == "Authentication Fails, Your api key: ****-key is invalid"
    )
    assert intelligent_ui.short_error(TimeoutError()) == "TimeoutError"
