import json
from collections import Counter
from threading import Barrier, Lock
from uuid import uuid4

import pytest
from litellm import ModelResponse
from litellm.exceptions import RateLimitError
from pydantic import SecretStr

from openhands.sdk import Agent, LocalConversation, Tool
from openhands.sdk.event import ObservationEvent
from openhands.sdk.llm import LLM
from openhands.sdk.observability.trajectory_capture import use_admission, use_ingress
from openhands.sdk.observability.trajectory_journal import Journal, encode, model_input
from openhands.sdk.subagent.registry import _reset_registry_for_tests, register_agent
from openhands.tools.task import TaskObservation, TaskToolSet
from openhands.tools.task.impl import TaskExecutor


def _reply(*, text=None, tasks=()):
    message = {"role": "assistant", "content": text}
    if tasks:
        message["tool_calls"] = [
            {
                "id": f"tool-{index}",
                "type": "function",
                "function": {"name": "task", "arguments": json.dumps(task)},
            }
            for index, task in enumerate(tasks)
        ]
    return ModelResponse(
        id="same-provider-response",
        model="gpt-4o",
        choices=[
            {
                "index": 0,
                "message": message,
                "finish_reason": "tool_calls" if tasks else "stop",
            }
        ],
    )


def _task(prompt, *, resume=None):
    return {"prompt": prompt, "subagent_type": "trajectory-child", "resume": resume}


def _conversation(tmp_path, conversation_id):
    llm = LLM(
        model="gpt-4o",
        api_key=SecretStr("local-test"),
        stream=False,
        num_retries=2,
        retry_min_wait=0,
        retry_max_wait=0,
    )
    return LocalConversation(
        Agent(llm=llm, tools=[Tool(name=TaskToolSet.name)], tool_concurrency_limit=2),
        workspace=tmp_path,
        conversation_id=conversation_id,
        visualizer=None,
    )


@pytest.fixture
def enrollment(tmp_path, monkeypatch):
    _reset_registry_for_tests()
    register_agent(
        name="trajectory-child",
        factory_func=lambda llm: Agent(llm=llm),
        description="Test child",
    )
    conversation_id = uuid4()
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_IDS", str(conversation_id))
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_SPOOL", str(tmp_path / "shadow"))
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_WITNESS_SPOOL", str(tmp_path / "witness"))
    yield conversation_id
    _reset_registry_for_tests()


def _journal_records(root, conversation_id):
    journal = Journal(root, str(conversation_id))
    payloads = {}
    records = []
    with journal.read() as (_, items):
        for record, new_payloads in items:
            payloads.update(new_payloads)
            ordered_payloads = tuple(
                payloads[ref] for ref in record.data.get("payload_refs", [])
            )
            records.append((record, ordered_payloads))
    return records


@pytest.mark.asyncio
async def test_parallel_delegation_retry_and_resume(tmp_path, monkeypatch, enrollment):
    child_inputs = []
    child_turns = Barrier(2)
    counted_prompts = Counter()
    counts_lock = Lock()

    def child_provider(**kwargs):
        messages = kwargs["messages"]
        prompt = [
            message["content"] for message in messages if message["role"] == "user"
        ][-1]
        prompt_text = json.dumps(prompt)
        with counts_lock:
            counted_prompts[prompt_text] += 1
            first = counted_prompts[prompt_text] == 1
            child_inputs.append(messages)
        if first and ("alpha work" in prompt_text or "beta work" in prompt_text):
            child_turns.wait(timeout=10)
        if first and "alpha work" in prompt_text:
            raise RateLimitError("retry", llm_provider="openai", model="gpt-4o")
        return _reply(text="child output")

    async def parent_provider(**kwargs):
        message = kwargs["messages"][-1]
        if message["role"] != "user":
            return _reply(text="parent output")
        prompt = json.dumps(message["content"])
        if "start parallel" in prompt:
            return _reply(tasks=[_task("alpha work"), _task("beta work")])
        if "resume alpha" in prompt:
            return _reply(tasks=[_task("continue alpha", resume=resume_task_id)])
        return _reply(tasks=[_task("private control")])

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", child_provider)
    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_acompletion", parent_provider)

    parent = _conversation(tmp_path, enrollment)
    admitted_run_ids = []
    try:
        for prompt in ("start parallel", "resume alpha"):
            ticket = parent._admit_trajectory_run()
            assert ticket is not None
            admitted_run_ids.append(ticket.run_id)
            with use_admission(ticket), use_ingress(prompt):
                parent.send_message(prompt)
                await parent.arun()
            observations = {
                event.action_id: event.observation
                for event in parent.state.events
                if isinstance(event, ObservationEvent)
                and isinstance(event.observation, TaskObservation)
            }
            resume_task_id = next(iter(observations.values())).task_id
    finally:
        parent.close()

    control = _conversation(tmp_path, uuid4())
    try:
        control.send_message("run unenrolled control")
        await control.arun()
        (control_observation,) = (
            event.observation
            for event in control.state.events
            if isinstance(event, ObservationEvent)
            and isinstance(event.observation, TaskObservation)
        )
        assert control_observation.child_conversation_id is None
    finally:
        control.close()

    spool = tmp_path / "shadow"
    assert {path.name for path in spool.glob("*.sqlite3")} == {f"{enrollment}.sqlite3"}
    records = _journal_records(spool, enrollment)
    operations = {
        row.data["operation_id"]: row.data
        for row, _ in records
        if row.kind == "child_operation"
    }
    assert len(operations) == len(observations) == 3
    assert {row["action_id"] for row in operations.values()} == observations.keys()
    assert {row["child_id"] for row in operations.values()} == {
        observation.child_conversation_id for observation in observations.values()
    }
    assert len({row["child_id"] for row in operations.values()}) == 2
    assert all(not observation.is_error for observation in observations.values())
    tool_starts = {
        row.data["execution_id"]: row.data["action_id"]
        for row, _ in records
        if row.kind == "tool_start" and not row.data.get("child_operation_id")
    }
    assert {row["execution_id"]: row["action_id"] for row in operations.values()} == (
        tool_starts
    )
    child_runs = set()
    for operation_id, operation in operations.items():
        child = [
            row
            for row, _ in records
            if row.data.get("child_operation_id") == operation_id
        ]
        assert {row.data["child_conversation_id"] for row in child} == {
            operation["child_id"]
        }
        assert all("ingress_ref" not in row.data for row in child)
        assert child[-1].kind == "child_operation_end"
        assert child[-1].data["status"] == "completed"
        (run_start,) = (row for row in child if row.kind == "run_start")
        (run_end,) = (row for row in child if row.kind == "run_end")
        assert (
            run_end.run_id == run_start.run_id and run_end.data["status"] == "finished"
        )
        child_runs.add(run_start.run_id)
    assert len(child_runs) == 3
    assert child_runs.isdisjoint(admitted_run_ids)

    recorded_inputs = Counter(
        encode(model_input(row.data, payloads)["messages"])
        for row, payloads in records
        if row.kind == "attempt_start" and row.data.get("child_operation_id")
    )
    assert len(child_inputs) == 5
    assert recorded_inputs == Counter(
        encode(messages) for messages in child_inputs[:-1]
    )
    assert "private control" in repr(child_inputs[-1])
    assert "private control" not in repr(records)


@pytest.mark.asyncio
async def test_owned_resume_does_not_promote_uncaptured_child_history(
    tmp_path, monkeypatch, enrollment
):
    def child_provider(**kwargs):
        assert "private history canary" in repr(kwargs["messages"])
        return _reply(text="child output")

    async def parent_provider(**kwargs):
        if kwargs["messages"][-1]["role"] == "user":
            return _reply(tasks=[_task("resume prompt", resume=prior.id)])
        return _reply(text="parent output")

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", child_provider)
    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_acompletion", parent_provider)
    parent = _conversation(tmp_path, enrollment)
    try:
        parent._ensure_agent_ready()
        executor = parent.agent.tools_map["task"].executor
        assert isinstance(executor, TaskExecutor)
        prior = executor._manager.start_task(
            "private history canary", "trajectory-child", conversation=parent
        )
        assert prior.result == "child output"
        parent.send_message("resume the prior task")
        await parent.arun()
        (observation,) = (
            event.observation
            for event in parent.state.events
            if isinstance(event, ObservationEvent)
            and isinstance(event.observation, TaskObservation)
        )
        assert not observation.is_error
        assert observation.child_conversation_id == str(prior.conversation_id)
    finally:
        parent.close()

    records = _journal_records(tmp_path / "shadow", enrollment)
    assert "private history canary" not in repr(records)
    (operation,) = (row.data for row, _ in records if row.kind == "child_operation")
    (gap,) = (row.data for row, _ in records if row.kind == "capture_gap")
    assert operation["child_id"] == str(prior.conversation_id)
    assert gap["child_operation_id"] == operation["operation_id"]
    assert gap["error_type"] == "uncaptured_child_history"
    assert not any(
        row.kind == "attempt_start" and row.data.get("child_operation_id")
        for row, _ in records
    )
