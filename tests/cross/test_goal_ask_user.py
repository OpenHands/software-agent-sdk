from contextlib import closing
from unittest.mock import Mock

from openhands.sdk import Agent, Message, TextContent
from openhands.sdk.conversation import LocalConversation
from openhands.sdk.conversation.goal import Continue, GoalAsked, run_goal
from openhands.sdk.llm import MessageToolCall
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import Tool
from openhands.tools.ask_user import AskUserTool


def test_goal_question_after_correction_preserves_accounting(tmp_path):
    ask = MessageToolCall(
        id="ask1",
        name="ask_user",
        origin="completion",
        arguments='{"question":"Which?", "options":[{"label":"A"},{"label":"B"}]}',
    )
    llm = TestLLM.from_messages(
        [
            Message(role="assistant", content=[TextContent(text="draft")]),
            Message(role="assistant", content=[], tool_calls=[ask]),
        ]
    )
    agent = Agent(llm=llm, tools=[Tool(name=AskUserTool.name)])
    check = Mock(return_value=Continue("clarify"))
    with closing(LocalConversation(agent=agent, workspace=tmp_path)) as conversation:
        result = run_goal(conversation, "write", evaluate=check)
        assert result.status == "interrupted" and result.reason == "pending_ask"
        assert result.ask and result.ask.question == "Which?"
        assert result.iterations == result.followups == 1
        check.assert_called_once()
        waiting = run_goal(conversation, "write", TestLLM.from_messages([]))
        assert isinstance(waiting, GoalAsked) and waiting.ask_id == result.ask.ask_id
