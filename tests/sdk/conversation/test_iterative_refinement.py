"""Conversation-level tests for iterative refinement state."""

import json

from pydantic import Field

from openhands.sdk import Agent
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.critic.base import (
    CriticBase,
    CriticResult,
    IterativeRefinementConfig,
)
from openhands.sdk.event import ActionEvent
from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool.builtins.finish import FinishAction


class AlwaysLowCritic(CriticBase):
    """Return a failing score so every request uses its retry budget."""

    def evaluate(self, events, git_patch=None):
        return CriticResult(score=0.0, message="Keep refining")


class SequencedCritic(CriticBase):
    """Return the given scores in order, one per evaluation."""

    scores: list[float] = Field(default_factory=list)

    def evaluate(self, events, git_patch=None):
        return CriticResult(score=self.scores.pop(0), message="Sequenced score")


def _finish_response(index: int) -> Message:
    return Message(
        role="assistant",
        content=[TextContent(text="Finishing")],
        tool_calls=[
            MessageToolCall(
                id=f"finish-{index}",
                name="finish",
                arguments=json.dumps({"message": "done"}),
                origin="completion",
            )
        ],
    )


def _finish_events(conversation: LocalConversation) -> list[ActionEvent]:
    return [
        event
        for event in conversation.state.events
        if isinstance(event, ActionEvent) and isinstance(event.action, FinishAction)
    ]


def test_iterative_refinement_budget_resets_for_each_user_request(tmp_path):
    llm = TestLLM.from_messages([_finish_response(index) for index in range(8)])
    conversation = LocalConversation(
        agent=Agent(
            llm=llm,
            critic=AlwaysLowCritic(
                iterative_refinement=IterativeRefinementConfig(
                    success_threshold=0.6, max_iterations=3
                )
            ),
        ),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "conversation",
        visualizer=None,
        delete_on_close=True,
    )

    try:
        conversation.send_message("First request")
        conversation.run()
        first_request_finishes = _finish_events(conversation)

        conversation.send_message("Second request")
        conversation.run()

        assert len(first_request_finishes) == 4
        assert len(_finish_events(conversation)) == 8
        assert conversation.state.agent_state["iterative_refinement_iteration"] == 3
    finally:
        conversation.close()


def test_low_scoring_request_after_passing_request_gets_full_budget(tmp_path):
    # First request scores low once, then passes, using one of its retries.
    # Second request scores low throughout and must still get all three.
    llm = TestLLM.from_messages([_finish_response(index) for index in range(6)])
    conversation = LocalConversation(
        agent=Agent(
            llm=llm,
            critic=SequencedCritic(
                scores=[0.0, 1.0, 0.0, 0.0, 0.0, 0.0],
                iterative_refinement=IterativeRefinementConfig(
                    success_threshold=0.6, max_iterations=3
                ),
            ),
        ),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "conversation",
        visualizer=None,
        delete_on_close=True,
    )

    try:
        conversation.send_message("First request")
        conversation.run()
        first_request_finishes = _finish_events(conversation)

        conversation.send_message("Second request")
        conversation.run()

        # Passing stopped the first request after one retry, not at the cap.
        assert len(first_request_finishes) == 2
        # Second request: initial finish plus all three retries.
        assert len(_finish_events(conversation)) == 6
        assert conversation.state.agent_state["iterative_refinement_iteration"] == 3
    finally:
        conversation.close()
