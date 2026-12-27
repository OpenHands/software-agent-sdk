"""A tool that holds a step, and its state lock, until the test releases it."""

import threading
from collections.abc import Sequence
from typing import ClassVar

from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.tool import (
    Action,
    Observation,
    ToolDefinition,
    ToolExecutor,
    register_tool,
)


# Longer than the send budget, so a blocked send_message fails the test instead
# of hanging the suite.
TOOL_TIMEOUT_SECS = 5.0
SEND_BUDGET_SECS = 2.0


class _Gate:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def block(self) -> None:
        self.started.set()
        self.release.wait(TOOL_TIMEOUT_SECS)


GATE = _Gate()


class _StepHoldAction(Action):
    pass


class _StepHoldObservation(Observation):
    @property
    def to_llm_content(self) -> Sequence[TextContent]:
        return [TextContent(text="unblocked")]


class _StepHoldExecutor(ToolExecutor[_StepHoldAction, _StepHoldObservation]):
    def __call__(
        self, action: _StepHoldAction, conversation=None
    ) -> _StepHoldObservation:
        GATE.block()
        return _StepHoldObservation()


class StepHoldTool(ToolDefinition[_StepHoldAction, _StepHoldObservation]):
    name: ClassVar[str] = "block_until_released"

    @classmethod
    def create(cls, conv_state=None, **params) -> Sequence["StepHoldTool"]:
        return [
            cls(
                description="Blocks until the test releases it",
                action_type=_StepHoldAction,
                observation_type=_StepHoldObservation,
                executor=_StepHoldExecutor(),
            )
        ]


register_tool(StepHoldTool.name, StepHoldTool)


def step_hold_call() -> Message:
    return Message(
        role="assistant",
        content=[TextContent(text="")],
        tool_calls=[
            MessageToolCall(
                id="call_1",
                name=StepHoldTool.name,
                arguments="{}",
                origin="completion",
            )
        ],
    )
