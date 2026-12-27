"""Park a batch of built-in tool calls waiting for confirmation."""

import json

from pydantic import SecretStr

from openhands.sdk import LLM, Agent
from openhands.sdk.conversation import LocalConversation
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import ActionEvent, ConfirmationDecisionEvent
from openhands.sdk.llm import Message, MessageToolCall
from openhands.sdk.security.confirmation_policy import AlwaysConfirm
from openhands.sdk.tool import Action
from openhands.sdk.tool.builtins import FinishAction, ThinkAction


def make_agent() -> Agent:
    return Agent(
        llm=LLM(model="gpt-4o-mini", api_key=SecretStr("test-key"), usage_id="test"),
        tools=[],
        include_default_tools=["FinishTool", "ThinkTool"],
    )


def _call(action: Action, name: str, call_id: str, response_id: str) -> ActionEvent:
    return ActionEvent(
        thought=[],
        action=action,
        tool_name=name,
        tool_call_id=call_id,
        tool_call=MessageToolCall(
            id=call_id,
            name=name,
            arguments=json.dumps(action.model_dump(exclude={"kind"})),
            origin="completion",
        ),
        llm_response_id=response_id,
    )


def think_call(call_id: str, response_id: str = "resp_batch") -> ActionEvent:
    return _call(ThinkAction(thought="checking"), "think", call_id, response_id)


def finish_call(call_id: str, response_id: str = "resp_batch") -> ActionEvent:
    return _call(FinishAction(message="done"), "finish", call_id, response_id)


def think_batch_message() -> Message:
    return Message(
        role="assistant",
        tool_calls=[think_call("first").tool_call, think_call("second").tool_call],
    )


def park_batch(
    conversation: LocalConversation, *calls: ActionEvent
) -> list[ActionEvent]:
    """Leave ``calls`` waiting for confirmation, as an ``AlwaysConfirm`` step does."""
    conversation.set_confirmation_policy(AlwaysConfirm())
    conversation.send_message("Run the tools.")
    for call in calls:
        conversation._on_event(call)
    conversation.state.execution_status = (
        ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
    )
    return list(calls)


def decisions(conversation: LocalConversation) -> list[ConfirmationDecisionEvent]:
    return [
        e for e in conversation.state.events if isinstance(e, ConfirmationDecisionEvent)
    ]
