"""Synthetic tool and child-process entry point for explicit confirmation tests.

The tool only appends a label to a local marker file. The child modes stop
the process at a chosen point so a test can kill it and reopen the
conversation from the same directory.
"""

import json
import os
import sys
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import ClassVar

from openhands.sdk.agent import Agent
from openhands.sdk.conversation import LocalConversation
from openhands.sdk.io import LocalFileStore
from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.security.confirmation_policy import ExplicitConfirm
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import (
    Action,
    Observation,
    Tool,
    ToolDefinition,
    ToolExecutor,
    register_tool,
)


MARKER_ENV = "EXPLICIT_CONFIRMATION_MARKER"
HANG_ENV = "EXPLICIT_CONFIRMATION_HANG_ON"
READY_ENV = "EXPLICIT_CONFIRMATION_READY"
TOOL_NAME = "marker_tool"
SUPERSEDE_REASON = "Superseded by a new user message"


class MarkerAction(Action):
    label: str


class MarkerObservation(Observation):
    pass


def _signal_ready_and_hang() -> None:
    Path(os.environ[READY_ENV]).write_text("ready")
    time.sleep(600)


class MarkerExecutor(ToolExecutor[MarkerAction, MarkerObservation]):
    def __call__(
        self, action: MarkerAction, conversation: LocalConversation | None = None
    ) -> MarkerObservation:
        with open(os.environ[MARKER_ENV], "a") as f:
            f.write(action.label + "\n")
            f.flush()
            os.fsync(f.fileno())
        if os.environ.get(HANG_ENV) == f"tool:{action.label}":
            _signal_ready_and_hang()
        return MarkerObservation.from_text(f"marked {action.label}")


class MarkerTool(ToolDefinition[MarkerAction, MarkerObservation]):
    name: ClassVar[str] = TOOL_NAME

    @classmethod
    def create(cls, conv_state=None, **params) -> Sequence["MarkerTool"]:
        return [
            cls(
                description="Append a label to the marker file.",
                action_type=MarkerAction,
                observation_type=MarkerObservation,
                executor=MarkerExecutor(),
            )
        ]


register_tool(TOOL_NAME, MarkerTool)


class SubclassedAgent(Agent):
    """Inherits Agent without re-declaring explicit confirmation support."""


def tool_calls(*labels: str) -> Message:
    return Message(
        role="assistant",
        content=[TextContent(text="")],
        tool_calls=[
            MessageToolCall(
                id=f"call_{label}",
                name=TOOL_NAME,
                arguments=json.dumps({"label": label}),
                origin="completion",
            )
            for label in labels
        ],
    )


def text(reply: str = "done") -> Message:
    return Message(role="assistant", content=[TextContent(text=reply)])


def make_agent(*responses: Message) -> Agent:
    return Agent(
        llm=TestLLM.from_messages(list(responses)), tools=[Tool(name=TOOL_NAME)]
    )


class HangingStore(LocalFileStore):
    """Stops the process at a chosen point of its writes."""

    def write(self, path: str, contents: str | bytes) -> None:
        hang_on = os.environ.get(HANG_ENV)
        text = str(contents)
        # Before the second result is written: the first result and the HEAD
        # that includes it are already on disk.
        if (
            hang_on == "after_first_result"
            and path.startswith("events/")
            and "ObservationEvent" in text
            and "call_b" in text
        ):
            _signal_ready_and_hang()
        super().write(path, contents)
        if path == "base_state.json" and (
            (hang_on == "after_decision_commit" and '"decision":"approved"' in text)
            or (
                hang_on == "after_supersede_commit"
                and '"decision":"superseded"' in text
            )
        ):
            _signal_ready_and_hang()


def open_conversation(
    persistence_dir: str, conversation_id: str, agent: Agent, **kwargs
) -> LocalConversation:
    return LocalConversation(
        agent=agent,
        workspace=persistence_dir,
        persistence_dir=persistence_dir,
        conversation_id=uuid.UUID(conversation_id),
        visualizer=None,
        delete_on_close=False,
        **kwargs,
    )


def _child(mode: str, persistence_dir: str, conversation_id: str) -> None:
    store = HangingStore(str(Path(persistence_dir) / uuid.UUID(conversation_id).hex))
    if mode == "decision":
        agent = make_agent(tool_calls("a"))
        conversation = open_conversation(
            persistence_dir, conversation_id, agent, file_store=store
        )
        conversation.set_confirmation_policy(ExplicitConfirm())
        conversation.send_message("go")
        conversation.run()
        request = conversation.state.current_confirmation
        assert request is not None and request.pending
        conversation.decide_confirmation(request.request_id, approve=True)
    elif mode == "batch":
        agent = make_agent(tool_calls("a", "b"))
        conversation = open_conversation(
            persistence_dir, conversation_id, agent, file_store=store
        )
        conversation.set_confirmation_policy(ExplicitConfirm())
        conversation.send_message("go")
        conversation.run()
        request = conversation.state.current_confirmation
        assert request is not None and request.pending
        conversation.decide_confirmation(request.request_id, approve=True)
        conversation.run()
    elif mode == "supersede":
        agent = make_agent(tool_calls("a", "b"))
        conversation = open_conversation(
            persistence_dir, conversation_id, agent, file_store=store
        )
        conversation.set_confirmation_policy(ExplicitConfirm())
        conversation.send_message("go")
        conversation.run()
        conversation.send_message("never mind")
        # The path arun() takes when a message lands while a batch waits.
        with conversation._state:
            conversation._supersede_waiting_actions(SUPERSEDE_REASON)
    else:
        raise SystemExit(f"unknown mode {mode}")
    raise SystemExit("child was expected to be killed before finishing")


if __name__ == "__main__":
    _child(*sys.argv[1:4])
