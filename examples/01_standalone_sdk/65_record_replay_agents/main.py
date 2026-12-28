"""Develop one agent of a multi-agent run while the others replay.

A writer drafts release notes, a critic reviews them, the writer revises.
``recording/<agent>/<turn>.json`` holds each agent's replies, keyed by ``usage_id``
(hand-written here; ``LLMRecording.record`` writes the same files). The whole run
replays offline; with ``LLM_API_KEY`` set, it replays again with the critic live.
"""

import os
from pathlib import Path

from pydantic import SecretStr

from openhands.sdk import LLM, Agent, Conversation
from openhands.sdk.conversation.response_utils import get_agent_final_response
from openhands.sdk.testing import LLMRecording


RECORDING = Path(__file__).parent / "recording"
BRIEF = "Write two-line release notes for v2.4: background exports, emoji crash fix."

api_key = os.getenv("LLM_API_KEY")
llm = LLM(
    model=os.getenv("LLM_MODEL", "gpt-5.5"),
    api_key=SecretStr(api_key) if api_key else None,
    base_url=os.getenv("LLM_BASE_URL"),
)
writer_llm = llm.model_copy(update={"usage_id": "writer"})
critic_llm = llm.model_copy(update={"usage_id": "critic"})


def review(recording: LLMRecording) -> None:
    """Run the writer, then the critic, then the writer's revision."""
    agents = [Agent(llm=recording.wrap(x), tools=[]) for x in (writer_llm, critic_llm)]
    writer, critic = (Conversation(agent=a, workspace=os.getcwd()) for a in agents)
    writer.send_message(BRIEF)
    writer.run()
    draft = get_agent_final_response(writer.state.events)
    critic.send_message(f"Review these notes in two sentences:\n\n{draft}")
    critic.run()
    writer.send_message(get_agent_final_response(critic.state.events))
    writer.run()
    recording.check()
    print(f"\nFinal notes:\n{get_agent_final_response(writer.state.events)}\n")


print("== 1. Full replay: no model is called ==")
review(LLMRecording.replay(RECORDING))
if api_key:
    print("== 2. The writer replays; the critic calls the real model ==")
    review(LLMRecording.replay(RECORDING, live={"critic"}))

# Replayed turns cost nothing; only live calls reach the model.
cost = writer_llm.metrics.accumulated_cost + critic_llm.metrics.accumulated_cost
print(f"EXAMPLE_COST: {cost}")
