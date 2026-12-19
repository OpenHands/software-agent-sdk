from pathlib import Path

import pytest

from openhands.sdk.agent import Agent
from openhands.sdk.conversation import Conversation
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import MessageEvent
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.llm import TextContent


@pytest.mark.asyncio
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
async def test_responses_stream_recovers_from_content_policy(
    responses_provider, tmp_path: Path, use_async: bool
):
    llm, replies, requests = responses_provider
    replies.extend(
        [
            {
                "status": "failed",
                "error": {"code": "cyber_policy", "message": "Synthetic policy block."},
            },
            {
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "id": "msg-recovered",
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "Recovered.",
                                "annotations": [],
                            }
                        ],
                    }
                ],
            },
        ]
    )
    convo = Conversation(
        agent=Agent(llm=llm.model_copy(update={"stream": True}), tools=[]),
        workspace=tmp_path,
        visualizer=None,
        max_iteration_per_run=3,
        token_callbacks=[lambda _: None],
    )
    try:
        convo.send_message("Hello.")
        if use_async:
            await convo.arun()
        else:
            convo.run()

        events = list(convo.state.events)
        assert not any(isinstance(e, ConversationErrorEvent) for e in events)
        nudge = TextContent(
            text="Your previous response was blocked by the model's content "
            "filter. Please continue, rephrasing to avoid the flagged content."
        )
        assert (
            sum(
                isinstance(event, MessageEvent)
                and event.source == "user"
                and event.llm_message.content == [nudge]
                for event in events
            )
            == 1
        )
        assert convo.state.execution_status == ConversationExecutionStatus.FINISHED
        assert len(requests) == 2
        assert all(
            path == "/v1/responses" and request.get("stream") is True
            for path, request in requests
        )
    finally:
        convo.close()
