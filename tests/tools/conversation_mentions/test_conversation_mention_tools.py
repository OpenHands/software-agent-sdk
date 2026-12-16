"""Tests for the ``find_conversations`` and ``read_conversation`` tools."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest

from openhands.sdk.event import ActionEvent, MessageEvent
from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.tool.builtins.finish import FinishAction
from openhands.sdk.utils.internal_credential import is_internal_credential
from openhands.tools.conversation_mentions import (
    FindConversationsAction,
    FindConversationsTool,
    ReadConversationAction,
    ReadConversationTool,
)
from openhands.tools.conversation_mentions.definition import (
    CONVERSATION_MENTIONS_GUIDANCE,
)
from openhands.tools.conversation_mentions.impl import (
    PAGE_SIZE,
    FindConversationsExecutor,
    ReadConversationExecutor,
)


SERVER = "http://server"


def _info(
    title: str | None, status: str = "finished", prs: str | None = None
) -> dict[str, Any]:
    return {
        "id": str(uuid4()),
        "title": title,
        "execution_status": status,
        "updated_at": "2026-11-14T09:30:12.5",
        "tags": {"prs": prs} if prs else {},
    }


def _find(
    pages: list[list[dict[str, Any]]], own_id: UUID | None = None
) -> tuple[FindConversationsExecutor, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url.path == "/api/conversations/search"
        index = int(request.url.params.get("page_id") or 0)
        next_page = str(index + 1) if index + 1 < len(pages) else None
        return httpx.Response(
            200, json={"items": pages[index], "next_page_id": next_page}
        )

    executor = FindConversationsExecutor(
        own_id, server_url=SERVER, transport=httpx.MockTransport(handler)
    )
    return executor, seen


def test_find_lists_matching_titles_as_mentions():
    export = _info("Fix Safari export button", "idle")
    other = _info("Write release notes")
    executor, seen = _find([[export, other]])

    result = executor(FindConversationsAction(query="EXPORT safari"))

    assert not result.is_error
    hex_id = UUID(export["id"]).hex
    assert (
        f"- [Fix Safari export button](conversation:{hex_id}): idle, "
        "last active 2026-11-14 09:30 UTC"
    ) in result.text
    assert "release notes" not in result.text
    params = seen[0].url.params
    assert params["sort_order"] == "UPDATED_AT_DESC"
    assert params["limit"] == str(PAGE_SIZE)


def test_find_skips_the_own_conversation_and_reads_more_pages():
    own = _info("Fix the export")
    first = _info("Export, part one")
    second = _info("Export, part two")
    executor, seen = _find([[own, first], [second]], own_id=UUID(own["id"]))

    result = executor(FindConversationsAction(query="export"))

    assert UUID(own["id"]).hex not in result.text
    assert "part one" in result.text and "part two" in result.text
    assert len(seen) == 2


def test_find_stops_at_the_limit():
    executor, seen = _find([[_info(f"Task {i}") for i in range(5)], [_info("x")]])

    result = executor(FindConversationsAction(limit=2))

    assert result.text.startswith("Latest conversations")
    assert result.text.count("conversation:") == 2
    assert len(seen) == 1


def test_find_says_when_nothing_matches():
    executor, _ = _find([[_info("Something else")]])

    result = executor(FindConversationsAction(query="export"))

    assert not result.is_error
    assert result.text == "No conversation whose title matches 'export'."


@pytest.mark.parametrize(
    "pull_request",
    [
        "https://github.com/OpenHands/software-agent-sdk/pull/7546",
        "https://github.com/openhands/software-agent-sdk/pull/7546/files",
        "OpenHands/software-agent-sdk#7546",
        "#7546",
        "7546",
    ],
)
def test_find_by_the_pull_request_a_conversation_opened(pull_request):
    opener = _info(
        "Record PRs opened through the API",
        "idle",
        prs="OpenHands/software-agent-sdk#7540,OpenHands/software-agent-sdk#7546",
    )
    other = _info("Unrelated", prs="OpenHands/OpenHands#75460")
    executor, _ = _find([[other, _info("No PRs"), opener]])

    result = executor(FindConversationsAction(pull_request=pull_request))

    assert not result.is_error
    hex_id = UUID(opener["id"]).hex
    assert f"(conversation:{hex_id}): idle" in result.text
    assert result.text.endswith(", opened OpenHands/software-agent-sdk#7546")
    assert result.text.count("conversation:") == 1


def test_find_by_pull_request_keeps_to_its_repository():
    same_number = _info("Other repo", prs="OpenHands/OpenHands#7546")
    executor, _ = _find([[same_number]])

    by_repo = executor(
        FindConversationsAction(pull_request="OpenHands/software-agent-sdk#7546")
    )
    by_number = executor(FindConversationsAction(pull_request="7546"))

    assert by_repo.text.startswith(
        "No conversation that opened pull request OpenHands/software-agent-sdk#7546."
    )
    assert "project conversations" in by_repo.text
    assert UUID(same_number["id"]).hex in by_number.text


def test_find_by_pull_request_and_title_needs_both():
    fix = _info("Fix the export", prs="a/b#1")
    docs = _info("Docs for the export", prs="a/b#2")
    executor, _ = _find([[fix, docs]])

    result = executor(FindConversationsAction(query="export", pull_request="a/b#2"))

    assert result.text.startswith(
        "Conversations whose title matches 'export' and that opened pull "
        "request a/b#2, newest activity first:"
    )
    assert "Docs for the export" in result.text
    assert "Fix the export" not in result.text


@pytest.mark.parametrize(
    "pull_request",
    [
        "the export PR",
        "a/b",
        "a/repo2",
        "https://x.dev/1",
        "https://github.com/a/b/pull/42abc",
        "https://othergithub.com/a/b/pull/42",
    ],
)
def test_find_needs_a_pull_request_it_can_read(pull_request):
    executor, seen = _find([[_info("x")]])

    result = executor(FindConversationsAction(pull_request=pull_request))

    assert result.is_error
    assert "is not a pull request URL" in result.text
    assert not seen


def test_find_reports_a_server_error():
    executor = FindConversationsExecutor(
        server_url=SERVER,
        transport=httpx.MockTransport(lambda _: httpx.Response(500, text="boom")),
    )

    result = executor(FindConversationsAction())

    assert result.is_error
    assert "500" in result.text


def _message(source: str, text: str, sender: str | None = None) -> dict[str, Any]:
    return MessageEvent(
        source=source,  # type: ignore[arg-type]
        llm_message=Message(
            role="user" if source == "user" else "assistant",
            content=[TextContent(text=text)],
        ),
        sender=sender,
    ).model_dump(mode="json", exclude_none=True)


def _finish(text: str) -> dict[str, Any]:
    return ActionEvent(
        source="agent",
        thought=[],
        action=FinishAction(message=text),
        tool_name="finish",
        tool_call_id="call",
        tool_call=MessageToolCall(
            id="call", name="finish", arguments="{}", origin="completion"
        ),
        llm_response_id="response",
    ).model_dump(mode="json", exclude_none=True)


def _read(
    title: str | None, events: list[dict[str, Any]], status_code: int = 200
) -> tuple[ReadConversationExecutor, UUID, list[httpx.Request]]:
    cid = uuid4()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if status_code != 200:
            return httpx.Response(status_code, json={"detail": "nope"})
        if request.url.path == f"/api/conversations/{cid.hex}":
            return httpx.Response(
                200, json={"id": str(cid), "title": title, "execution_status": "idle"}
            )
        assert request.url.path == f"/api/conversations/{cid.hex}/events/search"
        kind = request.url.params["kind"]
        items = [e for e in events if e["kind"] == kind]
        return httpx.Response(200, json={"items": items, "next_page_id": None})

    executor = ReadConversationExecutor(
        server_url=SERVER, transport=httpx.MockTransport(handler)
    )
    return executor, cid, seen


def test_read_gives_messages_and_finish_oldest_first():
    events = [
        _message("user", "The export button does nothing on Safari."),
        _message("agent", "Looking at it."),
        _finish("Fixed: the click handler now runs on Safari."),
        _message("user", "Thanks!", sender="conversation:" + "a" * 32),
    ]
    executor, cid, _ = _read("Fix Safari export", list(reversed(events)))

    result = executor(
        ReadConversationAction(conversation=f"[Old title](conversation:{cid.hex})")
    )

    assert not result.is_error
    assert result.text.startswith(
        f"Latest 4 messages of [Fix Safari export](conversation:{cid.hex}) (idle)"
    )
    assert (
        f"look the conversation up by its id, {cid.hex}, on this server"
        in (result.text.split("\n\n", 1)[0])
    )
    body = result.text.split("\n\n", 1)[1].split("\n\n")
    assert body == [
        "[the user] The export button does nothing on Safari.",
        "[agent] Looking at it.",
        "[agent (finish)] Fixed: the click handler now runs on Safari.",
        f"[user, from conversation:{'a' * 32}] Thanks!",
    ]


def test_read_shows_the_agents_messages_as_edited():
    from openhands.sdk.event import MessageEditEvent

    def edit(target: dict[str, Any], text: str) -> dict[str, Any]:
        return MessageEditEvent(target_event_id=target["id"], text=text).model_dump(
            mode="json"
        )

    # Created in order, so their timestamps are in order too.
    events = [question := _message("agent", "Which port should I use?")]
    events.append(_message("user", "8080"))
    events.append(edit(question, "~~Which port should I use?~~ [Edit: 8080.]"))
    events.append(answer := _finish("Using port 8080."))
    events.append(_message("user", "8080 is taken, use 9090"))
    events.append(edit(answer, "~~Using port 8080.~~ [Edit: 9090.]"))
    events.append(edit(answer, "~~Using port 8080.~~ [Edit: 9090, 8080 is taken.]"))
    executor, cid, _ = _read("Port", list(reversed(events)))

    result = executor(ReadConversationAction(conversation=str(cid)))

    body = result.text.split("\n\n", 1)[1].split("\n\n")
    assert body == [
        "[agent, edited] ~~Which port should I use?~~ [Edit: 8080.]",
        "[the user] 8080",
        "[agent (finish), edited] ~~Using port 8080.~~ [Edit: 9090, 8080 is taken.]",
        "[the user] 8080 is taken, use 9090",
    ]


def test_read_keeps_the_latest_messages_within_the_limit():
    events = [_message("user", f"message {i}") for i in range(5)]
    executor, cid, _ = _read("T", events)

    result = executor(ReadConversationAction(conversation=str(cid), limit=2))

    assert "message 3" in result.text and "message 4" in result.text
    assert "message 2" not in result.text


def test_read_never_writes():
    executor, cid, seen = _read("T", [_message("user", "hi")])

    executor(ReadConversationAction(conversation=cid.hex))

    assert seen and all(r.method == "GET" for r in seen)


@pytest.mark.parametrize("text", ["", "the export one", "conversation:123"])
def test_read_needs_a_mention_or_an_id(text):
    executor, _, seen = _read("T", [])

    result = executor(ReadConversationAction(conversation=text))

    assert result.is_error
    assert "not a conversation mention or id" in result.text
    assert seen == []


def test_read_an_unknown_conversation():
    executor, cid, _ = _read("T", [], status_code=404)

    result = executor(ReadConversationAction(conversation=str(cid)))

    assert result.is_error
    assert result.text == f"There is no conversation {cid.hex}."


def test_tools_are_read_only_and_carry_the_mention_guidance():
    for tool_class in (FindConversationsTool, ReadConversationTool):
        (tool,) = tool_class.create(None)
        assert tool.annotations is not None
        assert tool.annotations.readOnlyHint
        assert tool.prompt_guidance == CONVERSATION_MENTIONS_GUIDANCE
    assert FindConversationsTool.name == "find_conversations"
    assert ReadConversationTool.name == "read_conversation"


def test_users_pick_the_tools_for_an_agent_profile():
    """Selectable in the catalog, but not in the standard set: off by default."""
    from openhands.sdk.tool.registry import list_tool_catalog

    catalog = {entry.name: entry for entry in list_tool_catalog(check_usable=False)}

    for name in ("find_conversations", "read_conversation"):
        entry = catalog[name]
        assert entry.user_selectable
        assert entry.description
        assert not entry.in_default_set


def test_tools_call_the_server_like_start_child_conversation(monkeypatch):
    monkeypatch.setenv("OH_INTERNAL_SERVER_URL", "http://internal:9000/")
    monkeypatch.setenv("SESSION_API_KEY", "qa-key")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"items": [], "next_page_id": None})

    executor = FindConversationsExecutor(transport=httpx.MockTransport(handler))

    executor(FindConversationsAction())

    assert str(seen[0].url).startswith("http://internal:9000/api/conversations/search")
    assert is_internal_credential(seen[0].headers["X-Session-API-Key"])


def test_a_slow_server_reads_as_a_timeout():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    executor = ReadConversationExecutor(
        server_url=SERVER, timeout=3, transport=httpx.MockTransport(handler)
    )

    result = executor(ReadConversationAction(conversation=uuid4().hex))

    assert result.is_error
    assert "did not answer within 3 seconds" in result.text


def test_the_tools_do_not_depend_on_projects():
    """Mentions work for every user: nothing here loads Projects code."""
    import subprocess
    import sys

    loaded = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, openhands.tools.conversation_mentions.impl; "
            "print('\\n'.join(sys.modules))",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()

    assert not [
        name
        for name in loaded
        if name.startswith(("openhands.tools.project", "openhands.agent_server"))
    ]
