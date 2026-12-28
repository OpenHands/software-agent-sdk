"""The tool calls waiting for results are found without reading the whole log.

A conversation can hold tens of thousands of events, so the pending-call
lookups an agent step, a pause, a rejection or a restart make read back only
through the latest batch of tool calls.
"""

import uuid

from litellm import ChatCompletionMessageToolCall
from litellm.types.utils import Function

from openhands.sdk import LLM, Agent
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.state import ConversationState
from openhands.sdk.event import ActionEvent, MessageEvent, ObservationEvent
from openhands.sdk.io import InMemoryFileStore
from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.tool.schema import Action, Observation
from openhands.sdk.workspace import LocalWorkspace


class BoundedWalkTestAction(Action):
    command: str


class BoundedWalkTestObservation(Observation):
    result: str


def _action(call_id: str, response_id: str) -> ActionEvent:
    tool_call = MessageToolCall.from_chat_tool_call(
        ChatCompletionMessageToolCall(
            id=call_id,
            type="function",
            function=Function(name="t", arguments='{"command": "x"}'),
        )
    )
    return ActionEvent(
        source="agent",
        thought=[TextContent(text="")],
        action=BoundedWalkTestAction(command="x"),
        tool_name="t",
        tool_call_id=call_id,
        tool_call=tool_call,
        llm_response_id=response_id,
    )


def _observation(action: ActionEvent) -> ObservationEvent:
    return ObservationEvent(
        source="environment",
        observation=BoundedWalkTestObservation(result="ok"),
        action_id=action.id,
        tool_name=action.tool_name,
        tool_call_id=action.tool_call_id,
    )


def _state(tmp_path) -> ConversationState:
    return ConversationState.create(
        id=uuid.uuid4(),
        agent=Agent(llm=LLM(model="m", usage_id="m"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(tmp_path)),
        file_store=InMemoryFileStore(),
    )


def _count_reads(state: ConversationState) -> list[int]:
    reads: list[int] = []
    log = state.events
    read = log._get_single_item

    def counted(idx):
        reads.append(int(idx))
        return read(idx)

    log._get_single_item = counted  # type: ignore[method-assign]
    log._event_cache.clear()
    return reads


def test_waiting_actions_reads_only_the_latest_batch(tmp_path):
    state = _state(tmp_path)
    state.append_event(
        MessageEvent(
            source="user",
            llm_message=Message(role="user", content=[TextContent(text="go")]),
        )
    )
    # A long history of answered calls...
    for i in range(200):
        action = _action(f"old_{i}", f"resp_{i}")
        state.append_event(action)
        state.append_event(_observation(action))
    # ...then a batch of two calls, one answered.
    first, second = _action("new_a", "resp_new"), _action("new_b", "resp_new")
    state.append_event(first)
    state.append_event(second)
    state.append_event(_observation(first))

    reads = _count_reads(state)
    waiting = state.waiting_actions()

    assert [a.tool_call_id for a in waiting] == ["new_b"]
    # The batch, its result, and the older result that ends the walk.
    assert len(reads) <= 4, reads


def test_latest_batch_window_from_another_leaf(tmp_path):
    state = _state(tmp_path)
    old = _action("old", "resp_old")
    state.append_event(old)
    state.append_event(_observation(old))
    pending = _action("pending", "resp_pending")
    state.append_event(pending)

    window = ConversationState.latest_batch_window(state.events.walk_back(pending.id))

    assert [e.id for e in window] == [pending.id]
    assert [a.id for a in ConversationState.get_unmatched_actions(window)] == [
        pending.id
    ]


def test_rejecting_pending_calls_does_not_read_the_whole_log(tmp_path):
    conversation = LocalConversation(
        agent=Agent(llm=LLM(model="m", usage_id="m"), tools=[]),
        workspace=str(tmp_path),
        persistence_dir=str(tmp_path / "conv"),
        visualizer=None,
    )
    state = conversation.state
    for i in range(200):
        action = _action(f"old_{i}", f"resp_{i}")
        state.append_event(action)
        state.append_event(_observation(action))
    state.append_event(_action("pending", "resp_pending"))

    reads = _count_reads(state)
    conversation.reject_pending_actions("no")

    assert state.waiting_actions() == []
    assert len(reads) < 20, len(reads)
