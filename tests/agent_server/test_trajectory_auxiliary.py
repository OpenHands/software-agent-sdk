import asyncio
import json
import threading
import time
from contextlib import closing
from uuid import uuid4

import pytest
from litellm import ModelResponse
from pydantic import SecretStr

from openhands.agent_server.conversation_service import AutoTitleSubscriber
from openhands.agent_server.event_service import EventService
from openhands.agent_server.models import StoredConversation
from openhands.agent_server.persistence import ServerStores
from openhands.agent_server.resolution_judge import make_resolution_judge
from openhands.sdk import Agent, LocalConversation
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.conversation.goal import GoalOutcome, run_goal
from openhands.sdk.conversation.resolution import RESOLUTION_QUESTIONS, ResolutionState
from openhands.sdk.event import MessageEvent
from openhands.sdk.event.condenser import Condensation, CondensationRequest
from openhands.sdk.llm import LLM, Message, TextContent
from openhands.sdk.llm.meta_profile_store import MetaProfileStore
from openhands.sdk.observability.trajectory_capture import (
    ShadowCapture,
    capture_operation,
    capture_run,
)
from openhands.sdk.observability.trajectory_journal import Journal
from openhands.sdk.observability.trajectory_writer import TrajectoryWriter
from openhands.sdk.tool.builtins import (
    ClassifyAndSwitchLLMAction,
    ClassifyAndSwitchLLMObservation,
    ClassifyAndSwitchLLMTool,
)
from openhands.sdk.workspace import LocalWorkspace


@pytest.fixture
def enrolled(tmp_path, monkeypatch):
    conversation_id = uuid4()
    root = tmp_path / "shadow"
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_SPOOL", str(root))
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_IDS", str(conversation_id))
    return conversation_id, root


def _llm(usage_id):
    return LLM(model="gpt-4o", api_key=SecretStr("key"), usage_id=usage_id)


def _script_provider(monkeypatch, replies):
    calls = []

    def provider(**kwargs):
        calls.append(kwargs["messages"])
        return ModelResponse(
            id="provider-response",
            model="gpt-4o",
            choices=[
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": next(replies)},
                }
            ],
        )

    async def aprovider(**kwargs):
        return provider(**kwargs)

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", provider)
    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_acompletion", aprovider)
    return calls


def _records(root, conversation_id):
    with Journal(root, str(conversation_id)).read() as (_, items):
        return [record for record, _ in items]


def test_unowned_title_does_not_inherit_the_enrolled_run(
    tmp_path, monkeypatch, enrolled
):
    conversation_id, root = enrolled
    wire = _script_provider(monkeypatch, iter(["Private title", "Recorded reply"]))
    capture = ShadowCapture.from_environment(str(conversation_id))
    assert capture is not None
    other_conversation_id = uuid4()
    with closing(
        LocalConversation(
            Agent(llm=_llm("agent")),
            workspace=str(tmp_path),
            conversation_id=other_conversation_id,
            visualizer=None,
        )
    ) as conversation:
        conversation.send_message("An unenrolled conversation's message")
        with capture_run(capture, lambda: None, lambda: "finished"):
            assert conversation.generate_title() == "Private title"
            with capture_operation("test_operation", "Capture an inherited call"):
                _llm("inherited").completion(
                    messages=[Message(role="user", content=[TextContent(text="Reply")])]
                )

    assert len(wire) == 2
    assert not (root / f"{other_conversation_id}.sqlite3").exists()
    records = _records(root, conversation_id)
    (attempt,) = [record for record in records if record.kind == "attempt_start"]
    assert attempt.data["operation"] == "test_operation"


@pytest.mark.parametrize("capture", [False, True])
def test_title_ask_and_manual_condense_record_detached_attempts(
    tmp_path, monkeypatch, enrolled, capture
):
    conversation_id, root = enrolled
    if not capture:
        conversation_id = uuid4()
    wire = _script_provider(monkeypatch, iter(["Recorded title", "Answer", "Summary"]))
    agent = Agent(
        llm=_llm("agent"),
        condenser=LLMSummarizingCondenser(
            llm=_llm("summarizer"), max_size=30, keep_first=1
        ),
    )
    with closing(
        LocalConversation(
            agent,
            workspace=str(tmp_path),
            conversation_id=conversation_id,
            visualizer=None,
        )
    ) as conversation:
        for index in range(8):
            conversation.send_message(f"Request {index}")
        assert conversation.generate_title() == "Recorded title"
        assert conversation.ask_agent("What did I ask?") == "Answer"
        conversation.condense()
        events = list(conversation.state.events)
    assert len(wire) == 3
    if not capture:
        assert not root.exists()
        return

    records = _records(root, conversation_id)
    starts = {
        record.data["operation"]: record.data
        for record in records
        if record.kind == "operation_start"
    }
    assert starts.keys() == {
        "title_generation",
        "ask_agent",
        "manual_condensation",
        "condensation_summary",
    }
    assert starts["title_generation"]["event_id"] == next(
        event.id
        for event in events
        if isinstance(event, MessageEvent) and event.source == "user"
    )
    assert starts["manual_condensation"]["event_id"] == next(
        event.id for event in events if isinstance(event, CondensationRequest)
    )
    assert not starts["manual_condensation"]["expected_provider"]
    summary = starts["condensation_summary"]
    assert (
        summary["parent_operation_id"] == starts["manual_condensation"]["operation_id"]
    )
    summary_end = next(
        record.data
        for record in records
        if record.kind == "operation_end"
        and record.data["operation_id"] == summary["operation_id"]
    )
    assert summary_end["result_event_id"] == next(
        event.id for event in events if isinstance(event, Condensation)
    )
    attempts = [record for record in records if record.kind == "attempt_start"]
    assert [record.data["operation"] for record in attempts] == [
        "title_generation",
        "ask_agent",
        "condensation_summary",
    ]
    assert all(record.run_id is None for record in attempts)
    for record in attempts:
        operation = starts[record.data["operation"]]
        assert record.data["operation_id"] == operation["operation_id"]
        assert record.data["purpose"] == operation["purpose"]


def test_goal_judge_links_to_the_finished_run(tmp_path, monkeypatch, enrolled):
    conversation_id, root = enrolled
    verdict = json.dumps({"score": 1, "complete": True, "missing": ""})
    wire = _script_provider(monkeypatch, iter(["Done", verdict]))
    with closing(
        LocalConversation(
            Agent(llm=_llm("agent")),
            workspace=str(tmp_path),
            conversation_id=conversation_id,
            visualizer=None,
        )
    ) as conversation:
        outcome = run_goal(conversation, "Complete the goal", _llm("judge"))
        assert isinstance(outcome, GoalOutcome)
        assert outcome.status == "complete"
    assert len(wire) == 2
    records = _records(root, conversation_id)
    (run_end,) = [record for record in records if record.kind == "run_end"]
    (operation,) = [record for record in records if record.kind == "operation_start"]
    assert operation.run_id is None
    assert operation.data["parent_run_id"] == run_end.run_id
    assert operation.data["event_id"] == run_end.data["branch_head"]
    attempts = [record for record in records if record.kind == "attempt_start"]
    assert [record.data["operation"] for record in attempts] == [
        "agent_turn",
        "goal_judge",
    ]
    assert attempts[1].data["operation_id"] == operation.data["operation_id"]


def test_direct_tool_call_keeps_classifier_provenance(tmp_path, monkeypatch, enrolled):
    conversation_id, root = enrolled
    wire = _script_provider(monkeypatch, iter(["1"]))
    (tool,) = ClassifyAndSwitchLLMTool.create(
        active_meta_profile="fixture",
        meta_profile={
            "classifier_model": "classifier",
            "classes": [{"description": "Review", "model": "fast"}],
        },
        meta_profile_llms={"classifier": _llm("classifier"), "fast": _llm("fast")},
        meta_profile_store=MetaProfileStore(base_dir=tmp_path / "profiles"),
    )
    with closing(
        LocalConversation(
            Agent(llm=_llm("agent")),
            workspace=str(tmp_path),
            conversation_id=conversation_id,
            visualizer=None,
        )
    ) as conversation:
        conversation._ensure_agent_ready()
        conversation.agent.add_runtime_tools([tool])
        result = conversation.execute_tool(
            "route_task_to_model", ClassifyAndSwitchLLMAction()
        )
        assert isinstance(result, ClassifyAndSwitchLLMObservation)
        assert not result.is_error
    assert len(wire) == 1
    records = _records(root, conversation_id)
    starts = [record for record in records if record.kind == "operation_start"]
    assert [record.data["operation"] for record in starts] == [
        "direct_tool_execution",
        "model_classifier",
    ]
    assert starts[1].data["parent_operation_id"] == starts[0].data["operation_id"]
    (attempt,) = [record for record in records if record.kind == "attempt_start"]
    assert attempt.data["operation_id"] == starts[1].data["operation_id"]
    assert attempt.run_id is None


async def test_agent_server_auto_title_and_goal_capture(
    tmp_path, monkeypatch, enrolled
):
    conversation_id, root = enrolled
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    service = EventService(
        stored=StoredConversation(
            id=conversation_id, workspace=LocalWorkspace(working_dir=str(workspace))
        ),
        conversations_dir=tmp_path / "conversations",
        agent=Agent(llm=_llm("agent"), tools=[]),
    )
    verdict = json.dumps({"score": 1, "complete": True, "missing": ""})
    wire = _script_provider(monkeypatch, iter(["Server title", "Done", verdict]))
    await service.start()
    try:
        await service.subscribe_internal(AutoTitleSubscriber(service))
        await service.send_message(
            Message(role="user", content=[TextContent(text="Name this work")]),
            run=False,
        )
        async with asyncio.timeout(5):
            while service.stored.title is None:
                await asyncio.sleep(0.01)
        assert service.stored.title == "Server title"
        await service.start_goal_loop("Finish this work", judge_llm=_llm("judge"))
        goal_task = service._goal_loop_task
        assert goal_task is not None
        await asyncio.wait_for(goal_task, timeout=10)
        assert service._goal_loop_outcome is not None
        assert service._goal_loop_outcome.status == "complete"
    finally:
        await service.close()

    assert len(wire) == 3
    records = _records(root, conversation_id)
    starts = [record for record in records if record.kind == "operation_start"]
    assert [record.data["operation"] for record in starts] == [
        "title_generation",
        "goal_judge",
    ]
    first_input = next(
        record.data["event_id"] for record in records if record.data.get("input_role")
    )
    assert starts[0].data["event_id"] == first_input
    assert starts[1].data["parent_run_id"] == next(
        record.run_id for record in records if record.kind == "run_end"
    )
    attempts = [record for record in records if record.kind == "attempt_start"]
    assert [record.data["operation"] for record in attempts] == [
        "title_generation",
        "agent_turn",
        "goal_judge",
    ]


async def test_server_resolution_judge_captures_provider_request(
    tmp_path, monkeypatch, enrolled
):
    conversation_id, root = enrolled
    verdict = json.dumps(
        {
            key: {"probability": int(key in {"handled", "task_done"})}
            for key in RESOLUTION_QUESTIONS
        }
    )
    wire = _script_provider(monkeypatch, iter(["Done", verdict]))
    stores = ServerStores(
        cipher=None, profile_dir=tmp_path / "profile", workspace_dir=tmp_path
    )
    with closing(
        LocalConversation(
            Agent(llm=_llm("agent")),
            workspace=str(tmp_path),
            conversation_id=conversation_id,
            visualizer=None,
        )
    ) as conversation:
        conversation.send_message("Do the work")
        await conversation.arun()
        reply = next(
            event
            for event in conversation.state.events
            if isinstance(event, MessageEvent) and event.source == "agent"
        )
        state = ResolutionState(request="Do the work", reply="Done")
        state._reply_event_id = reply.id
        judge = make_resolution_judge(
            lambda: conversation.agent.llm,
            lambda: stores,
            trajectory=lambda: conversation._trajectory,
        )
        result = await judge(state)
        assert result is not None and result.resolved

    assert len(wire) == 2
    records = _records(root, conversation_id)
    (start,) = [record for record in records if record.kind == "operation_start"]
    assert start.data["event_id"] == reply.id
    assert start.data["operation"] == "resolution_judge"
    (attempt,) = [
        record
        for record in records
        if record.kind == "attempt_start" and record.run_id is None
    ]
    assert attempt.data["operation_id"] == start.data["operation_id"]


async def test_async_run_waits_for_durable_run_records_off_the_loop(
    tmp_path, monkeypatch, enrolled
):
    conversation_id, root = enrolled
    _script_provider(monkeypatch, iter(["Done"]))
    flush = TrajectoryWriter.flush

    def slow_flush(self, through=None):
        time.sleep(0.4)
        return flush(self, through)

    with closing(
        LocalConversation(
            Agent(llm=_llm("agent")),
            workspace=str(tmp_path),
            conversation_id=conversation_id,
            visualizer=None,
        )
    ) as conversation:
        conversation.send_message("Do the work")
        monkeypatch.setattr(TrajectoryWriter, "flush", slow_flush)
        loop = asyncio.get_running_loop()
        lags: list[float] = []
        stop = asyncio.Event()

        async def probe() -> None:
            while not stop.is_set():
                before = loop.time()
                await asyncio.sleep(0.01)
                lags.append(loop.time() - before - 0.01)

        ticker = asyncio.create_task(probe())
        try:
            await conversation.arun()
        finally:
            stop.set()
            await ticker

    assert max(lags) < 0.2
    kinds = [record.kind for record in _records(root, conversation_id)]
    assert kinds.index("run_start") < kinds.index("attempt_start")
    assert kinds[-1] == "run_end" or kinds.index("run_end") > kinds.index(
        "attempt_start"
    )


async def test_interrupt_during_run_start_flush_reaches_the_run(
    tmp_path, monkeypatch, enrolled
):
    conversation_id, root = enrolled
    _script_provider(monkeypatch, iter(["Done"]))
    flush = TrajectoryWriter.flush
    flushing = threading.Event()

    def slow_flush(self, through=None):
        flushing.set()
        time.sleep(0.3)
        return flush(self, through)

    with closing(
        LocalConversation(
            Agent(llm=_llm("agent")),
            workspace=str(tmp_path),
            conversation_id=conversation_id,
            visualizer=None,
        )
    ) as conversation:
        conversation.send_message("Do the work")
        monkeypatch.setattr(TrajectoryWriter, "flush", slow_flush)
        run = asyncio.create_task(conversation.arun())
        await asyncio.to_thread(flushing.wait, 5)
        run.cancel()
        await run
        assert not run.cancelled()
        assert conversation.state.execution_status.value == "paused"

    records = _records(root, conversation_id)
    (end,) = [record for record in records if record.kind == "run_end"]
    assert end.data["status"] == "paused"
    assert not [record for record in records if record.kind == "attempt_start"]
