"""Agent Server restart recovery for ExplicitConfirm conversations.

Each test leaves a real conversation as a crashed run would (status RUNNING
on disk, an approved batch waiting), then lets a second ConversationService
take over the expired lease and recover it.
"""

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID

import pytest

from openhands.agent_server.conversation_lease import LEASE_FILE_NAME
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.models import StartConversationRequest
from openhands.sdk import LLM, Agent
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import (
    ActionEvent,
    AgentErrorEvent,
    ConversationStateUpdateEvent,
    ObservationEvent,
)
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.llm import MessageToolCall, TextContent
from openhands.sdk.security.confirmation_policy import ExplicitConfirm
from openhands.sdk.tool import Tool
from openhands.sdk.workspace import LocalWorkspace
from tests.sdk.conversation.explicit_confirmation_fixture import (
    MARKER_ENV,
    TOOL_NAME,
    MarkerAction,
)


RUNNING = ConversationExecutionStatus.RUNNING


@pytest.fixture
def marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "marker"
    monkeypatch.setenv(MARKER_ENV, str(path))
    return path


def _marks(marker: Path) -> list[str]:
    return marker.read_text().splitlines() if marker.exists() else []


def _action(label: str) -> ActionEvent:
    call_id = f"call_{label}"
    return ActionEvent(
        thought=[TextContent(text="")],
        action=MarkerAction(label=label),
        tool_name=TOOL_NAME,
        tool_call_id=call_id,
        tool_call=MessageToolCall(
            id=call_id,
            name=TOOL_NAME,
            arguments=json.dumps({"label": label}),
            origin="completion",
        ),
        llm_response_id="response_1",
    )


def _dispatch_reports(conversation: LocalConversation) -> list:
    return [
        e
        for e in conversation.state.events
        if isinstance(e, ConversationErrorEvent) and e.code == "ToolDispatchNotStarted"
    ]


def _expire_lease(conversation_dir: Path) -> None:
    lease_path = conversation_dir / LEASE_FILE_NAME
    payload = json.loads(lease_path.read_text())
    payload["expires_at"] = 0
    lease_path.write_text(json.dumps(payload))


def _approve_then_mark_running(
    conversation: LocalConversation, *, dispatch_started: bool
) -> None:
    """Wait on one proposed call, approve it, then persist what a crash left.

    ``send_message`` initializes the agent (system prompt first) as usual; the
    action stands in for the model's reply, so no model is called.
    """
    conversation.send_message("go")
    with conversation._state:
        conversation._on_event(_action("a"))
    conversation.run()  # explicit mode only mints the request and waits
    request = conversation.state.current_confirmation
    assert request is not None and request.pending
    conversation.decide_confirmation(
        request.request_id,
        approve=True,
        # Managed confirmation needs the digest the trusted caller attests.
        actions_digest=(
            request.actions_digest if conversation.managed_confirmation else None
        ),
    )
    with conversation._state:
        conversation._state.transition(RUNNING, "run started")
        if dispatch_started:
            conversation.begin_tool_dispatch(
                conversation.state.waiting_actions(), pending=True
            )


def _explicit_request(workspace_dir: Path) -> StartConversationRequest:
    return StartConversationRequest(
        agent=Agent(
            llm=LLM(model="gpt-4o", usage_id="test-llm"),
            tools=[Tool(name=TOOL_NAME)],
        ),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=ExplicitConfirm(),
        autotitle=False,
    )


@contextlib.asynccontextmanager
async def _crashed_then_recovered(
    tmp_path: Path, *, dispatch_started: bool, managed: bool = False
) -> AsyncIterator[tuple[LocalConversation, str]]:
    """Yield the conversation a second service recovered, and its decision id."""
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    async with ConversationService(
        conversations_dir=conversations_dir, managed_confirmation=managed
    ) as primary:
        info, _ = await primary.start_conversation(_explicit_request(workspace_dir))
        assert primary._event_services is not None
        conversation = primary._event_services[info.id]._conversation
        assert conversation is not None
        await asyncio.to_thread(
            _approve_then_mark_running,
            conversation,
            dispatch_started=dispatch_started,
        )
        record = conversation.state.current_confirmation
        assert record is not None and record.decision_id is not None
        conversation_dir = conversations_dir / info.id.hex
        on_disk = json.loads((conversation_dir / "base_state.json").read_text())
        assert on_disk["execution_status"] == RUNNING.value
        assert on_disk["confirmation_records"][-1]["dispatch_started"] is (
            dispatch_started
        )
        async with _take_over(conversations_dir, info.id, managed) as recovered:
            yield recovered, record.decision_id


@contextlib.asynccontextmanager
async def _take_over(
    conversations_dir: Path, conversation_id: UUID, managed: bool = False
) -> AsyncIterator[LocalConversation]:
    """Start a new service on ``conversations_dir`` as a restart would.

    An earlier owner that is still open lost its lease when its process
    "died", so the lease is expired first. The service loads only RUNNING
    conversations at startup; any other is loaded on first use, as the REST
    routes do, through ``get_event_service``.
    """
    if (conversations_dir / conversation_id.hex / LEASE_FILE_NAME).exists():
        _expire_lease(conversations_dir / conversation_id.hex)
    async with ConversationService(
        conversations_dir=conversations_dir, managed_confirmation=managed
    ) as service:
        event_service = await service.get_event_service(conversation_id)
        assert event_service is not None
        recovered = event_service._conversation
        assert recovered is not None
        yield recovered


async def test_restart_before_dispatch_keeps_the_approval(tmp_path, marker):
    async with _crashed_then_recovered(tmp_path, dispatch_started=False) as (
        conversation,
        decision_id,
    ):
        state = conversation.state

        assert state.execution_status == ConversationExecutionStatus.ERROR
        record = state.current_confirmation
        assert record is not None
        assert record.decision == "approved" and record.decision_id == decision_id
        assert not record.dispatch_started and not record.retired
        [report] = _dispatch_reports(conversation)
        assert "No tool started" in report.detail
        assert report.classification is not None
        assert report.classification.retryable
        assert not [e for e in state.events if isinstance(e, AgentErrorEvent)]
        assert [a.id for a in state.waiting_actions()] == record.action_ids
        assert _marks(marker) == []

        # Resuming dispatches exactly the approved batch, once; one step only,
        # so the run stops before it would call the (unconfigured) model.
        conversation.max_iteration_per_run = 1
        await asyncio.to_thread(conversation.run)

        assert _marks(marker) == ["a"]
        resumed = state.current_confirmation
        assert resumed is not None and resumed.dispatch_started
        assert resumed.decision_id == decision_id
        results = [e for e in state.events if isinstance(e, ObservationEvent)]
        assert [r.tool_call_id for r in results] == ["call_a"]


async def test_restart_after_dispatch_started_does_not_replay(tmp_path, marker):
    async with _crashed_then_recovered(tmp_path, dispatch_started=True) as (
        conversation,
        _,
    ):
        state = conversation.state

        assert state.execution_status == ConversationExecutionStatus.ERROR
        assert _dispatch_reports(conversation) == []
        errors = [e for e in state.events if isinstance(e, AgentErrorEvent)]
        assert [e.tool_call_id for e in errors] == ["call_a"]
        assert "outcome unknown" in errors[0].error
        # Nothing is left to dispatch, so no later run can repeat the call.
        assert state.waiting_actions() == []
        assert _marks(marker) == []


async def test_managed_restart_before_dispatch_asks_again_without_interrupting(
    tmp_path, marker
):
    async with _crashed_then_recovered(
        tmp_path, dispatch_started=False, managed=True
    ) as (conversation, decision_id):
        state = conversation.state

        record = state.current_confirmation
        assert record is not None and record.pending
        assert record.decision_id != decision_id
        assert [a.id for a in state.waiting_actions()] == record.action_ids
        # The call never started: nothing answers it as interrupted.
        assert not [e for e in state.events if isinstance(e, AgentErrorEvent)]
        [report] = _dispatch_reports(conversation)
        assert "No tool started" in report.detail
        assert record.request_id in report.detail
        conversation.max_iteration_per_run = 1
        await asyncio.to_thread(conversation.run)
        assert _marks(marker) == []


async def test_managed_restart_after_dispatch_started_does_not_replay(tmp_path, marker):
    async with _crashed_then_recovered(
        tmp_path, dispatch_started=True, managed=True
    ) as (conversation, _):
        state = conversation.state

        assert _dispatch_reports(conversation) == []
        errors = [e for e in state.events if isinstance(e, AgentErrorEvent)]
        assert [e.tool_call_id for e in errors] == ["call_a"]
        assert "outcome unknown" in errors[0].error
        assert state.waiting_actions() == []
        assert _marks(marker) == []


def _dispatch_then_die(
    conversation: LocalConversation, state_file: Path, *, results: int
) -> None:
    """Approve a two-call batch, start it, record ``results`` results, "die".

    The server's real state-change callback persists a
    ``ConversationStateUpdateEvent`` for the RUNNING transition and for the
    dispatch record, between the saved HEAD and the first result. HEAD is
    only saved when the state lock is released; the process dies first, so
    ``base_state.json`` is put back to what the dispatch commit wrote.
    """
    conversation.send_message("go")
    with conversation._state:
        for label in ("a", "b"):
            conversation._on_event(_action(label))
    conversation.run()
    request = conversation.state.current_confirmation
    assert request is not None and request.pending
    conversation.decide_confirmation(request.request_id, approve=True)
    with conversation._state:
        conversation._state.transition(RUNNING, "run started")
        batch = conversation.state.waiting_actions()
        conversation.begin_tool_dispatch(batch, pending=True)
        durable = state_file.read_bytes()
        agent = conversation.agent
        assert isinstance(agent, Agent)
        for action_event in batch[:results]:
            for event in agent._execute_action_event(conversation, action_event):
                conversation._on_event(event)
    state_file.write_bytes(durable)


def _answer(event: object) -> tuple[str, str]:
    if type(event) is ObservationEvent:
        return ("result", event.tool_call_id)
    if isinstance(event, AgentErrorEvent) and "outcome unknown" in event.error:
        return ("unknown", event.tool_call_id)
    return (type(event).__name__, "")


def _active_after(conversation: LocalConversation, event_id: str) -> list:
    """The active branch after ``event_id``, which must be on it."""
    branch = conversation.state.active_branch()
    ids = [e.id for e in branch]
    assert event_id in ids, "the dispatch point left the active branch"
    return [_answer(e) for e in branch[ids.index(event_id) + 1 :]]


@pytest.mark.parametrize(
    ("results", "answers"),
    [
        (1, [("result", "call_a"), ("unknown", "call_b")]),
        (0, [("unknown", "call_a"), ("unknown", "call_b")]),
    ],
    ids=["one-result-then-state-updates", "state-updates-only"],
)
async def test_restart_keeps_results_saved_after_head_past_state_updates(
    tmp_path, marker, results, answers
):
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    async with ConversationService(conversations_dir=conversations_dir) as primary:
        info, _ = await primary.start_conversation(_explicit_request(workspace_dir))
        assert primary._event_services is not None
        conversation = primary._event_services[info.id]._conversation
        assert conversation is not None
        conversation_dir = conversations_dir / info.id.hex
        await asyncio.to_thread(
            _dispatch_then_die,
            conversation,
            conversation_dir / "base_state.json",
            results=results,
        )
        record = conversation.state.current_confirmation
        assert record is not None and record.dispatch_head_event_id is not None
        saved = json.loads((conversation_dir / "base_state.json").read_text())
        assert saved["leaf_event_id"] == record.dispatch_head_event_id
        assert saved["execution_status"] == RUNNING.value
        tail = list(conversation.state.events)
        tail = tail[[e.id for e in tail].index(record.dispatch_head_event_id) + 1 :]
        assert isinstance(tail[0], ConversationStateUpdateEvent)
        assert _marks(marker) == ["a"][:results]

        for _ in range(2):  # restart, then restart the recovered conversation
            async with _take_over(conversations_dir, info.id) as recovered:
                state = recovered.state
                assert state.leaf_event_id is not None
                head = state.events[state.events.get_index(state.leaf_event_id)]
                assert not isinstance(head, ConversationStateUpdateEvent)
                # Exactly one answer per call, chained straight onto the
                # dispatch point: the saved result (if any), then unknown
                # outcomes; no state update on the ancestry.
                assert (
                    _active_after(recovered, record.dispatch_head_event_id) == answers
                )
                # The whole log, not only the branch: no other result, and no
                # repeated or off-branch unknown outcome.
                logged = [_answer(e) for e in state.events]
                assert [a for a in logged if a[0] in ("result", "unknown")] == answers
                assert _dispatch_reports(recovered) == []
                assert state.waiting_actions() == []
                assert _marks(marker) == ["a"][:results]
