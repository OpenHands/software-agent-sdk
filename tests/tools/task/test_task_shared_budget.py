"""Sub-agents draw on the budget of the conversation that delegated to them."""

import json
import threading
from pathlib import Path

import pytest
from litellm.types.utils import Choices, Message as LiteLLMMessage, ModelResponse, Usage
from pydantic import SecretStr

from openhands.sdk import Agent, Tool
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.llm import LLM, Message, MessageToolCall
from openhands.sdk.llm.utils.metrics import Metrics
from openhands.sdk.subagent.registry import _reset_registry_for_tests, register_agent
from openhands.sdk.testing import TestLLM
from openhands.tools.task import TaskToolSet
from openhands.tools.task.manager import TaskManager, TaskStatus


COST_PER_CALL = 0.125  # exact in binary, so sums compare exactly


def _call(name: str, call_id: str, **arguments: str) -> MessageToolCall:
    return MessageToolCall(
        id=call_id, name=name, arguments=json.dumps(arguments), origin="completion"
    )


@pytest.fixture
def register_worker(monkeypatch):
    """Register a sub-agent that thinks for `steps - 1` paid calls, then answers.

    Only the provider's reply is faked, so costs go through the SDK's accounting.
    With a barrier, parallel sub-agents wait for each other on their first call.
    """

    def register(steps: int = 50, barrier: threading.Barrier | None = None) -> None:
        def reply(**kwargs) -> ModelResponse:
            roles = [message["role"] for message in kwargs["messages"]]
            turn = roles[len(roles) - roles[::-1].index("user") :].count("assistant")
            message: dict = {"role": "assistant", "content": "done"}
            if turn < steps - 1:
                call = _call("think", f"think_{turn}", thought=f"step {turn}")
                function = {"name": call.name, "arguments": call.arguments}
                message["tool_calls"] = [
                    {"id": call.id, "type": "function", "function": function}
                ]
            if barrier is not None and turn == 0:
                barrier.wait(timeout=10)
            return ModelResponse(
                choices=[Choices(message=LiteLLMMessage(**message))],
                usage=Usage(prompt_tokens=0, completion_tokens=1),
                model="gpt-4o",
            )

        def factory(_llm: LLM) -> Agent:
            llm = LLM(
                model="gpt-4o",
                api_key=SecretStr("test-key"),
                usage_id="worker",
                input_cost_per_token=0.0,
                output_cost_per_token=COST_PER_CALL,
            )
            return Agent(llm=llm, tools=[])

        monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", reply)
        register_agent(name="worker", factory_func=factory, description="Works.")

    return register


def _parent(tmp_path: Path, agent: Agent | None = None, **kwargs) -> LocalConversation:
    return LocalConversation(
        agent=agent or Agent(llm=TestLLM.from_messages([]), tools=[]),
        workspace=str(tmp_path),
        visualizer=None,
        delete_on_close=False,
        **kwargs,
    )


def _spent(conversation: LocalConversation) -> float:
    return conversation.conversation_stats.get_combined_metrics().accumulated_cost


@pytest.fixture(autouse=True)
def _clean_registry():
    _reset_registry_for_tests()
    yield
    _reset_registry_for_tests()


def test_parallel_sub_agents_share_the_parent_budget(tmp_path, register_worker):
    """Five tasks called in one parent step share $1 instead of getting $1 each."""
    register_worker(barrier=threading.Barrier(5))
    calls = [
        _call("task", f"call_{i}", prompt="work", subagent_type="worker")
        for i in range(5)
    ]
    agent = Agent(
        llm=TestLLM.from_messages(
            [Message(role="assistant", content=[], tool_calls=calls)]
        ),
        tools=[Tool(name=TaskToolSet.name)],
        tool_concurrency_limit=5,
    )
    parent = _parent(tmp_path, agent, max_budget_per_run=1.0)
    parent.send_message("Delegate the work")
    parent.run()

    # A call in flight when the budget runs out still completes, one per sub-agent.
    assert 1.0 <= _spent(parent) < 1.0 + 5 * COST_PER_CALL
    assert parent.state.execution_status == ConversationExecutionStatus.ERROR
    errors = [e for e in parent.state.events if isinstance(e, ConversationErrorEvent)]
    assert [e.code for e in errors] == ["MaxBudgetReached"]
    assert parent._running_delegates == {}


def test_sub_agent_only_gets_what_the_parent_has_left(tmp_path, register_worker):
    register_worker()
    parent = _parent(tmp_path, max_budget_per_run=1.0)
    parent.conversation_stats.usage_to_metrics["agent"] = Metrics(accumulated_cost=0.75)

    task = TaskManager().start_task("work", "worker", conversation=parent)

    assert _spent(parent) == 1.0  # two calls, not a budget of its own
    assert task.status == TaskStatus.ERROR
    assert task.error is not None
    assert "Parent agent reached maximum budget limit ($1.0000)" in task.error


def test_resumed_sub_agent_is_not_counted_twice(tmp_path, register_worker):
    register_worker(steps=3)
    parent = _parent(tmp_path, max_budget_per_run=1.0)
    manager = TaskManager()

    task = manager.start_task("work", "worker", conversation=parent)
    assert task.status == TaskStatus.COMPLETED
    assert _spent(parent) == 0.375

    # $0.75 stays under the budget; counting the first run twice would not.
    task = manager.start_task("more", "worker", resume=task.id)
    assert task.status == TaskStatus.COMPLETED, task.error
    assert _spent(parent) == 0.75


def test_nested_sub_agent_counts_against_every_budget_above_it(tmp_path):
    top = _parent(tmp_path, max_budget_per_run=1.0)
    middle = _parent(tmp_path)
    nested = _parent(tmp_path)
    top._attach_delegate("task:1", middle)
    middle._attach_delegate("task:1", nested)

    metrics = Metrics(accumulated_cost=0.9)
    nested.conversation_stats.usage_to_metrics["agent"] = metrics
    assert nested._budget_exceeded_detail() is None
    metrics.add_cost(0.2)
    for conversation in (top, middle, nested):
        assert "$1.0000" in (conversation._budget_exceeded_detail() or "")


def test_no_budget_means_no_limit(tmp_path, register_worker):
    register_worker(steps=30)
    parent = _parent(tmp_path)
    task = TaskManager().start_task("work", "worker", conversation=parent)
    assert task.status == TaskStatus.COMPLETED
    assert _spent(parent) == 30 * COST_PER_CALL
