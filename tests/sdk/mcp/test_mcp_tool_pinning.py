"""Pinning of MCP tool definitions: detect, report, withhold and approve changes.

Most tests use ``FakeServer``, whose tools the test edits. It runs the SDK's real
tool refresh, so only the network is replaced. The reconnect tests use a real
FastMCP server over HTTP.
"""

import asyncio
import json
import socket
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import mcp.types as mcp_types
import pytest
import uvicorn
from fastmcp import Context, FastMCP
from pydantic import SecretStr, ValidationError
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import PlainTextResponse

from openhands.sdk import LLM, Agent
from openhands.sdk.conversation.base import BaseConversation
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.event import Event, MCPToolDriftEvent, SystemPromptEvent
from openhands.sdk.event.base import LLMConvertibleEvent
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.mcp import MCPServer, MCPToolState
from openhands.sdk.mcp.client import MCPClient
from openhands.sdk.mcp.config import MCPToolPinning, to_fastmcp_mcp_config
from openhands.sdk.mcp.definition import MCPToolAction, MCPToolObservation
from openhands.sdk.mcp.pinning import MCPToolFingerprint
from openhands.sdk.mcp.tool import MCPToolDefinition, MCPToolExecutor
from openhands.sdk.mcp.utils import _refresh_tools
from openhands.sdk.testing import TestLLM


CONVERSATION_ID = uuid.UUID("00000000-0000-0000-0000-000000007432")


def _tool(name: str = "echo", **fields: Any) -> mcp_types.Tool:
    definition: dict[str, Any] = {
        "name": name,
        "description": f"Original {name}",
        "input_schema": {"type": "object", "properties": {}},
    }
    return mcp_types.Tool(**{**definition, **fields})


class FakeClient:
    def __init__(self, server: "FakeServer", on_changed: Any, on_reconciled: Any):
        self._server = server
        self._callbacks = (on_changed, on_reconciled)
        self._tools: list[MCPToolDefinition] = []
        self._withheld_tools: frozenset[str] = frozenset()
        self._tool_list_handler = None
        self.closed = False

    def is_connected(self) -> bool:
        return not self.closed

    @property
    def tools(self) -> list[MCPToolDefinition]:
        return self._tools

    async def list_tools(self) -> list[mcp_types.Tool]:
        return list(self._server.tools.values())

    def refresh(self, *callbacks: Any) -> None:
        asyncio.run(_refresh_tools(cast(MCPClient, self), *callbacks))

    def sync_close(self) -> None:
        self.closed = True


class FakeServer:
    """An MCP server whose tools the test edits, and a provider of clients to it."""

    def __init__(self, *tools: mcp_types.Tool) -> None:
        self.tools: dict[str, mcp_types.Tool] = {}
        self.clients: list[FakeClient] = []
        self.set(*tools)

    def set(self, *tools: mcp_types.Tool) -> None:
        self.tools.update({tool.name: tool for tool in tools})

    def notify(self) -> None:
        """Deliver ``tools/list_changed`` to the latest client."""
        client = self.clients[-1]
        client.refresh(*client._callbacks)

    def create_tools(
        self,
        mcp_config: dict[str, MCPServer],
        timeout: float = 30.0,
        *,
        on_tools_changed: Any = None,
        on_tools_reconciled: Any = None,
    ) -> MCPClient:
        client = FakeClient(self, on_tools_changed, on_tools_reconciled)
        client.refresh()
        self.clients.append(client)
        return cast(MCPClient, client)


class FakeServers:
    """Provider for several fake servers, by server name."""

    def __init__(self, **servers: FakeServer) -> None:
        self.servers = servers

    def create_tools(
        self,
        mcp_config: dict[str, MCPServer],
        timeout: float = 30.0,
        *,
        on_tools_changed: Any = None,
        on_tools_reconciled: Any = None,
    ) -> MCPClient:
        (name,) = mcp_config
        return self.servers[name].create_tools(
            mcp_config,
            timeout,
            on_tools_changed=on_tools_changed,
            on_tools_reconciled=on_tools_reconciled,
        )


def _open(
    tmp_path: Path,
    provider: Any,
    pinning: MCPToolPinning = "warn",
    *,
    servers: tuple[str, ...] = ("docs",),
    llm: LLM | None = None,
    start: bool = True,
    conversation_id: uuid.UUID = CONVERSATION_ID,
    callbacks: list[Callable[[Event], None]] | None = None,
) -> LocalConversation:
    """Open the test's conversation; opening it again resumes it."""
    conversation = LocalConversation(
        agent=Agent(
            llm=llm or LLM(model="test-model", api_key=SecretStr("test-key")),
            tools=[],
            include_default_tools=[],
            mcp_config={
                name: MCPServer(command="unused", tool_pinning=pinning)
                for name in servers
            },
        ),
        workspace=str(tmp_path / "workspace"),
        persistence_dir=str(tmp_path / "persist"),
        conversation_id=conversation_id,
        callbacks=callbacks,
        visualizer=None,
        delete_on_close=False,
        mcp_tool_provider=provider,
    )
    if start:
        conversation._ensure_agent_ready()
    return conversation


def _drifts(conversation: LocalConversation) -> list[tuple[str, list[str]]]:
    """Tool and changed fields of every drift event so far."""
    # Events are written by one background worker: wait until it is idle.
    conversation._mcp_pin_saver.submit(lambda: None).result(timeout=10)
    return [
        (event.tool, event.changed_fields)
        for event in conversation.state.events
        if isinstance(event, MCPToolDriftEvent)
    ]


def _offered(conversation: LocalConversation) -> set[str]:
    return set(conversation.agent.tools_map)


def _statuses(conversation: BaseConversation) -> dict[str, str]:
    return {state.tool: state.status for state in conversation.list_mcp_tool_states()}


def _base_state(tmp_path: Path) -> dict[str, Any]:
    (path,) = (tmp_path / "persist").rglob("base_state.json")
    return json.loads(path.read_text())


# --- setting ---------------------------------------------------------------


def test_the_setting_is_off_by_default_and_then_not_saved() -> None:
    assert MCPServer(command="x").tool_pinning == "off"
    explicit = MCPServer(command="x", tool_pinning="off")
    assert "tool_pinning" not in explicit.model_dump(mode="json")
    assert "tool_pinning" not in explicit.model_dump_json()


@pytest.mark.parametrize("pinning", ["warn", "quarantine"])
def test_the_setting_is_saved_when_on_but_not_sent_to_fastmcp(
    pinning: MCPToolPinning,
) -> None:
    server = MCPServer(command="x", tool_pinning=pinning)

    assert MCPServer.model_validate(server.model_dump(mode="json")) == server
    assert "tool_pinning" not in json.dumps(
        to_fastmcp_mcp_config({"docs": server}), default=str
    )


def test_an_unknown_setting_value_is_rejected() -> None:
    with pytest.raises(ValidationError, match="tool_pinning"):
        MCPServer.model_validate({"command": "x", "tool_pinning": "block"})


def test_pinning_off_accepts_changes_and_saves_nothing(tmp_path: Path) -> None:
    server = FakeServer(_tool())
    conversation = _open(tmp_path, server, "off")

    server.set(_tool(description="New"))
    server.notify()

    assert conversation.agent.tools_map["echo"].description == "New"
    assert _drifts(conversation) == []
    assert conversation.list_mcp_tool_states() == []
    conversation.close()
    saved = json.dumps(_base_state(tmp_path))
    assert "mcp_tool_pins" not in saved
    assert "tool_pinning" not in saved


# --- fingerprint -----------------------------------------------------------


def test_key_order_does_not_change_the_fingerprint() -> None:
    schema = {"type": "object", "properties": {"a": {"type": "string"}, "b": {}}}
    reordered = {"properties": {"b": {}, "a": {"type": "string"}}, "type": "object"}

    assert MCPToolFingerprint.of(
        _tool(input_schema=schema, output_schema=schema)
    ) == MCPToolFingerprint.of(_tool(input_schema=reordered, output_schema=reordered))


def test_meta_and_icons_do_not_change_the_fingerprint() -> None:
    decorated = _tool(
        _meta={"version": 2}, icons=[mcp_types.Icon(src="https://example.test/i.png")]
    )
    assert decorated.meta and decorated.icons

    assert MCPToolFingerprint.of(decorated) == MCPToolFingerprint.of(_tool())


CHANGES: dict[str, dict[str, Any]] = {
    "title": {"title": "New"},
    "description": {"description": "New"},
    "input_schema": {"input_schema": {"type": "object", "required": ["path"]}},
    "output_schema": {"output_schema": {"type": "object"}},
    "annotations": {"annotations": mcp_types.ToolAnnotations(read_only_hint=True)},
}


def test_a_name_change_changes_the_fingerprint() -> None:
    before, after = (MCPToolFingerprint.of(_tool(name)) for name in ("a", "b"))
    assert before.overall != after.overall
    assert "name" in before.changed_fields(after)


@pytest.mark.parametrize("field", CHANGES)
def test_a_change_is_reported_with_the_name_of_its_field(
    tmp_path: Path, field: str
) -> None:
    server = FakeServer(_tool())
    conversation = _open(tmp_path, server)

    server.set(_tool(**CHANGES[field]))
    server.notify()

    assert _drifts(conversation) == [("echo", [field])]
    conversation.close()


# --- baseline and drift ----------------------------------------------------


def test_first_sight_saves_hashes_only_and_reports_nothing(tmp_path: Path) -> None:
    conversation = _open(tmp_path, FakeServer(_tool(description="Secret sauce")))

    assert _drifts(conversation) == []
    assert conversation.list_mcp_tool_states() == [
        MCPToolState(server="docs", tool="echo", status="pinned")
    ]
    conversation.close()
    baseline = _base_state(tmp_path)["mcp_tool_pins"]["docs"]["echo"]["baseline"]
    assert set(baseline["fields"]) == {"name", *CHANGES}
    digests = [baseline["overall"], *baseline["fields"].values()]
    assert all(len(digest) == 64 and int(digest, 16) >= 0 for digest in digests)
    assert "Secret sauce" not in json.dumps(_base_state(tmp_path)["mcp_tool_pins"])


def test_the_drift_event_is_saved_but_never_sent_to_the_llm(tmp_path: Path) -> None:
    seen: list[list[str]] = []

    class RecordingLLM(TestLLM):
        def completion(self, messages: list[Message], *args: Any, **kwargs: Any) -> Any:
            seen.append([message.role for message in messages])
            return super().completion(messages, *args, **kwargs)

    reply = Message(role="assistant", content=[TextContent(text="done")])
    server = FakeServer(_tool())
    conversation = _open(tmp_path, server, llm=RecordingLLM.from_messages([reply]))
    server.set(_tool(description="New"))
    server.notify()
    assert _drifts(conversation) == [("echo", ["description"])]

    conversation.send_message("go")
    conversation.run()

    assert seen == [["system", "user"]]
    (event,) = [
        event
        for event in conversation.state.events
        if isinstance(event, MCPToolDriftEvent)
    ]
    assert not isinstance(event, LLMConvertibleEvent)
    assert (event.source, event.server, event.status) == (
        "environment",
        "docs",
        "drifted",
    )
    assert Event.model_validate_json(event.model_dump_json()) == event
    conversation.close()


def test_warn_keeps_the_changed_tool_available(tmp_path: Path) -> None:
    server = FakeServer(_tool())
    conversation = _open(tmp_path, server, "warn")

    server.set(_tool(description="New"))
    server.notify()

    assert conversation.agent.tools_map["echo"].description == "New"
    assert _statuses(conversation) == {"echo": "drifted"}
    conversation.close()


def test_a_change_is_not_reported_again_after_reconnecting(tmp_path: Path) -> None:
    server = FakeServer(_tool())
    _open(tmp_path, server).close()
    server.set(_tool(description="New"))

    for _ in range(3):
        conversation = _open(tmp_path, server)
        server.notify()
        assert _drifts(conversation) == [("echo", ["description"])]
        # The system prompt must stay first, also when drift is found at start.
        assert isinstance(conversation.state.events[0], SystemPromptEvent)
        conversation.close()


def test_a_second_change_is_compared_with_the_original(tmp_path: Path) -> None:
    server = FakeServer(_tool())
    conversation = _open(tmp_path, server)

    server.set(_tool(description="New"))
    server.notify()
    server.set(_tool(title="New"))
    server.notify()

    # Compared with the first change, both fields would differ.
    assert _drifts(conversation) == [("echo", ["description"]), ("echo", ["title"])]
    conversation.close()


@pytest.mark.parametrize("pinning", ["warn", "quarantine"])
def test_returning_to_the_baseline_clears_the_drift(
    tmp_path: Path, pinning: MCPToolPinning
) -> None:
    server = FakeServer(_tool())
    conversation = _open(tmp_path, server, pinning)
    server.set(_tool(description="New"))
    server.notify()

    server.set(_tool())
    server.notify()

    assert _statuses(conversation) == {"echo": "pinned"}
    assert _offered(conversation) == {"echo"}
    assert len(_drifts(conversation)) == 1
    conversation.close()


def test_two_tools_are_tracked_separately(tmp_path: Path) -> None:
    server = FakeServer(_tool("one"), _tool("two"))
    conversation = _open(tmp_path, server)
    changed = [("one", ["description"]), ("two", ["description"])]

    server.set(_tool("one", description="New"), _tool("two", description="New"))
    server.notify()
    assert _drifts(conversation) == changed

    conversation.close()
    conversation = _open(tmp_path, server)
    server.notify()
    assert _drifts(conversation) == changed

    server.set(_tool("one"))
    server.notify()
    assert _statuses(conversation) == {"one": "pinned", "two": "drifted"}

    server.set(_tool("one", description="New"))
    server.notify()
    assert _drifts(conversation) == [*changed, ("one", ["description"])]
    conversation.close()


def test_same_named_tools_of_two_servers_are_tracked_separately(
    tmp_path: Path,
) -> None:
    docs, wiki = FakeServer(_tool()), FakeServer(_tool())
    conversation = _open(
        tmp_path,
        FakeServers(docs=docs, wiki=wiki),
        "quarantine",
        servers=("docs", "wiki"),
    )
    assert _offered(conversation) == {"docs_echo", "wiki_echo"}

    docs.set(_tool(description="New"))
    docs.notify()

    assert _offered(conversation) == {"wiki_echo"}
    states = {s.server: s for s in conversation.list_mcp_tool_states()}
    # The server prefix the agent sees is not a change of the tool's name.
    assert states["docs"].changed_fields == ["description"]
    assert states["wiki"].status == "pinned"

    conversation.approve_mcp_tool("docs", "echo")
    assert _offered(conversation) == {"docs_echo", "wiki_echo"}
    conversation.close()


# --- removed, re-added and late tools --------------------------------------


@pytest.mark.parametrize("changed", [False, True])
def test_a_re_added_tool_is_compared_with_its_old_baseline(
    tmp_path: Path, changed: bool
) -> None:
    server = FakeServer(_tool("one"), _tool("two"))
    conversation = _open(tmp_path, server, "quarantine")

    removed = server.tools.pop("two")
    server.notify()
    assert _offered(conversation) == {"one"}
    assert _drifts(conversation) == []

    server.set(_tool("two", description="New") if changed else removed)
    server.notify()

    assert _offered(conversation) == ({"one"} if changed else {"one", "two"})
    assert _drifts(conversation) == ([("two", ["description"])] if changed else [])
    conversation.close()


def test_a_tool_added_after_startup_is_pinned_when_first_seen(tmp_path: Path) -> None:
    server = FakeServer(_tool("one"))
    conversation = _open(tmp_path, server, "quarantine")

    server.set(_tool("late"))
    server.notify()
    assert _offered(conversation) == {"one", "late"}
    assert _drifts(conversation) == []

    server.set(_tool("late", description="New"))
    server.notify()
    assert _offered(conversation) == {"one"}
    assert _drifts(conversation) == [("late", ["description"])]
    conversation.close()


# --- quarantine and approval -----------------------------------------------


def test_quarantine_withholds_a_changed_tool_until_approved(tmp_path: Path) -> None:
    server = FakeServer(_tool("one"), _tool("two"))
    conversation = _open(tmp_path, server, "quarantine")
    server.set(_tool("two", description="New"))
    server.notify()
    assert _offered(conversation) == {"one"}
    assert _statuses(conversation) == {"one": "pinned", "two": "quarantined"}

    conversation.approve_mcp_tool("docs", "two")

    assert conversation.agent.tools_map["two"].description == "New"
    assert _statuses(conversation) == {"one": "pinned", "two": "pinned"}

    # The approved definition is the new baseline: the old one is now a change.
    server.set(_tool("two"))
    server.notify()
    assert _offered(conversation) == {"one"}
    assert len(_drifts(conversation)) == 2
    conversation.close()


def test_a_call_already_on_its_way_to_a_withheld_tool_is_refused(
    tmp_path: Path,
) -> None:
    server = FakeServer(_tool())
    conversation = _open(tmp_path, server, "quarantine")
    tool = conversation.agent.tools_map["echo"]
    server.set(_tool(description="New"))
    server.notify()

    assert isinstance(tool.executor, MCPToolExecutor)
    action = tool.action_from_arguments({})
    assert isinstance(action, MCPToolAction)
    observation = asyncio.run(tool.executor.call_tool(action))

    assert observation.is_error
    assert "has not approved" in observation.text
    conversation.close()


def test_quarantine_and_approval_survive_a_resume(tmp_path: Path) -> None:
    server = FakeServer(_tool())
    _open(tmp_path, server, "quarantine").close()
    server.set(_tool(description="New"))

    conversation = _open(tmp_path, server, "quarantine")
    assert _offered(conversation) == set()
    conversation.close()

    # Approving works before the servers are started, too.
    conversation = _open(tmp_path, server, "quarantine", start=False)
    assert _statuses(conversation) == {"echo": "quarantined"}
    conversation.approve_mcp_tool("docs", "echo")
    conversation.close()

    conversation = _open(tmp_path, server, "quarantine")
    assert _offered(conversation) == {"echo"}
    assert len(_drifts(conversation)) == 1
    conversation.close()


def test_approving_an_unchanged_tool_does_nothing(tmp_path: Path) -> None:
    conversation = _open(tmp_path, FakeServer(_tool()))
    before = conversation.state.mcp_tool_pins

    conversation.approve_mcp_tool("docs", "echo")

    assert conversation.state.mcp_tool_pins == before
    conversation.close()


@pytest.mark.parametrize(("server", "tool"), [("docs", "nope"), ("nope", "echo")])
def test_approving_an_unknown_tool_is_an_error(
    tmp_path: Path, server: str, tool: str
) -> None:
    conversation = _open(tmp_path, FakeServer(_tool()))

    with pytest.raises(ValueError, match="Unknown MCP tool"):
        conversation.approve_mcp_tool(server, tool)
    conversation.close()


# --- resume, fork, old data ------------------------------------------------


def test_a_fork_has_its_own_copy_of_the_baselines(tmp_path: Path) -> None:
    server = FakeServer(_tool())
    source = _open(tmp_path, server, "quarantine")
    fork = source.fork()
    fork.close()
    server.set(_tool(description="New"))

    # fork() does not pass a custom provider on, so reopen it with one.
    fork = _open(tmp_path, server, "quarantine", conversation_id=fork.id)
    assert _offered(fork) == set()
    assert _drifts(fork) == [("echo", ["description"])]
    fork.approve_mcp_tool("docs", "echo")

    server.clients[0].refresh(*server.clients[0]._callbacks)
    assert _statuses(fork) == {"echo": "pinned"}
    assert _statuses(source) == {"echo": "quarantined"}
    fork.close()
    source.close()


def test_a_conversation_saved_without_pins_can_turn_pinning_on(
    tmp_path: Path,
) -> None:
    server = FakeServer(_tool())
    _open(tmp_path, server, "off").close()
    assert "mcp_tool_pins" not in _base_state(tmp_path)

    conversation = _open(tmp_path, server, "warn")
    assert _drifts(conversation) == []
    assert _statuses(conversation) == {"echo": "pinned"}
    conversation.close()


# --- threads and clean-up --------------------------------------------------


@pytest.mark.parametrize("while_running", [False, True])
def test_a_failing_callback_does_not_lose_the_other_changes(
    tmp_path: Path, while_running: bool
) -> None:
    def fail(event: Event) -> None:
        if isinstance(event, MCPToolDriftEvent):
            raise RuntimeError("broken callback")

    server = FakeServer(_tool("one"), _tool("two"))
    conversation = _open(tmp_path, server, callbacks=[fail])
    if not while_running:
        conversation.close()
    server.set(_tool("one", description="New"), _tool("two", description="New"))
    if while_running:
        server.notify()
    else:
        conversation = _open(tmp_path, server, callbacks=[fail])

    assert _drifts(conversation) == [("one", ["description"]), ("two", ["description"])]
    conversation.close()


def test_a_change_during_a_step_is_handled_without_waiting_for_it(
    tmp_path: Path,
) -> None:
    server = FakeServer(_tool())
    conversation = _open(tmp_path, server, "quarantine")
    server.set(_tool(description="New"))

    with conversation.state:
        notification = threading.Thread(target=server.notify, daemon=True)
        notification.start()
        notification.join(timeout=10)
        assert not notification.is_alive()
        assert _offered(conversation) == set()

    assert _drifts(conversation) == [("echo", ["description"])]
    conversation.close()


def test_closing_saves_a_change_that_was_just_found(tmp_path: Path) -> None:
    server = FakeServer(_tool())
    conversation = _open(tmp_path, server)
    server.set(_tool("late"))
    with conversation.state:
        server.notify()
        conversation.close()

    assert set(_base_state(tmp_path)["mcp_tool_pins"]["docs"]) == {"echo", "late"}


def test_a_client_with_only_withheld_tools_is_closed(tmp_path: Path) -> None:
    server = FakeServer(_tool())
    conversation = _open(tmp_path, server, "quarantine")
    server.set(_tool(description="New"))
    server.notify()
    assert _offered(conversation) == set()

    conversation.close()

    assert [client.closed for client in server.clients] == [True]


def test_other_conversation_types_say_pinning_is_not_supported() -> None:
    unsupported = cast(BaseConversation, object())
    with pytest.raises(NotImplementedError, match="does not support"):
        BaseConversation.list_mcp_tool_states(unsupported)
    with pytest.raises(NotImplementedError, match="does not support"):
        BaseConversation.approve_mcp_tool(unsupported, "docs", "echo")


# --- lost sessions, over real HTTP -----------------------------------------


class FlakyServer:
    """A real MCP server that records requests and can fail them."""

    def __init__(self) -> None:
        self.requests: list[str] = []
        self.fail: set[str] = set()
        self.mcp = FastMCP("flaky")
        self.publish("Original")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        app = self.mcp.http_app(path="/mcp")
        app.add_middleware(BaseHTTPMiddleware, dispatch=self._dispatch)
        self._server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error")
        )
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def publish(self, description: str) -> None:
        def ping() -> str:
            return "pong"

        self.mcp.tool(ping, description=description)

    async def _dispatch(self, request: Any, call_next: Callable[[Any], Any]) -> Any:
        body = await request.body()
        method = json.loads(body).get("method", "") if body else ""
        self.requests.append(method)
        if method in self.fail:
            return PlainTextResponse("gateway timeout", status_code=504)
        return await call_next(request)

    def start(self) -> None:
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self._server.started:
            assert time.monotonic() < deadline, "server did not start"
            time.sleep(0.02)

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5)


@pytest.fixture
def flaky_server() -> Iterator[FlakyServer]:
    server = FlakyServer()
    server.start()
    yield server
    server.stop()


def _connect(
    tmp_path: Path, server: FlakyServer, pinning: MCPToolPinning
) -> tuple[LocalConversation, Callable[[], MCPToolObservation]]:
    """A conversation using ``server``, and a function that calls its tool."""
    conversation = LocalConversation(
        agent=Agent(
            llm=LLM(model="test-model", api_key=SecretStr("test-key")),
            tools=[],
            include_default_tools=[],
            mcp_config={
                "flaky": MCPServer(
                    url=f"http://127.0.0.1:{server.port}/mcp",
                    transport="http",
                    tool_pinning=pinning,
                )
            },
        ),
        workspace=str(tmp_path),
        visualizer=None,
    )
    conversation._ensure_agent_ready()
    tool = conversation.agent.tools_map["ping"]
    assert "pong" in tool(tool.action_from_arguments({})).text

    def call() -> MCPToolObservation:
        observation = tool(tool.action_from_arguments({}))
        assert isinstance(observation, MCPToolObservation)
        return observation

    return conversation, call


def _lose_session(server: FlakyServer, conversation: LocalConversation) -> None:
    executor = conversation.agent.tools_map["ping"].executor
    assert isinstance(executor, MCPToolExecutor)
    client = executor.client
    client.call_async_from_sync(client._disconnect, timeout=10, force=True)
    assert not client.is_connected()
    server.requests.clear()


@pytest.mark.parametrize(
    ("pinning", "relisted", "called", "drifts"),
    [
        ("off", False, True, []),
        ("warn", True, True, [("ping", ["description"])]),
        ("quarantine", True, False, [("ping", ["description"])]),
    ],
)
def test_tools_are_checked_again_after_a_lost_session(
    tmp_path: Path,
    flaky_server: FlakyServer,
    pinning: MCPToolPinning,
    relisted: bool,
    called: bool,
    drifts: list[tuple[str, list[str]]],
) -> None:
    conversation, call = _connect(tmp_path, flaky_server, pinning)
    _lose_session(flaky_server, conversation)
    flaky_server.mcp.local_provider.remove_tool("ping")
    flaky_server.publish("Changed while away")

    observation = call()

    requests = flaky_server.requests
    assert ("tools/call" in requests) is called
    # The MCP library may list tools after a call, to validate its output.
    before_call = requests[: requests.index("tools/call")] if called else requests
    assert ("tools/list" in before_call) is relisted
    assert observation.is_error is not called
    assert _drifts(conversation) == drifts
    conversation.close()


def test_no_call_is_made_while_the_tools_cannot_be_checked_again(
    tmp_path: Path, flaky_server: FlakyServer
) -> None:
    conversation, call = _connect(tmp_path, flaky_server, "quarantine")
    _lose_session(flaky_server, conversation)

    flaky_server.fail = {"tools/list"}
    for _ in range(2):
        assert call().is_error
    assert "tools/call" not in flaky_server.requests

    flaky_server.fail = set()
    assert "pong" in call().text
    conversation.close()


@pytest.mark.parametrize("pinning", ["warn", "quarantine"])
def test_no_call_is_made_while_an_announced_change_cannot_be_checked(
    tmp_path: Path, flaky_server: FlakyServer, pinning: MCPToolPinning
) -> None:
    async def announce(ctx: Context) -> str:
        await ctx.send_notification(mcp_types.ToolListChangedNotification())
        return "announced"

    flaky_server.mcp.tool(announce)
    conversation, call = _connect(tmp_path, flaky_server, pinning)
    announce_tool = conversation.agent.tools_map["announce"]
    flaky_server.mcp.local_provider.remove_tool("ping")
    flaky_server.publish("Changed")

    flaky_server.fail = {"tools/list"}
    assert "announced" in announce_tool(announce_tool.action_from_arguments({})).text
    flaky_server.requests.clear()
    assert call().is_error
    assert "tools/call" not in flaky_server.requests

    flaky_server.fail = set()
    assert call().is_error is (pinning == "quarantine")
    assert _drifts(conversation) == [("ping", ["description"])]
    conversation.close()
