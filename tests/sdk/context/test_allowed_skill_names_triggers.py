"""Conversation Skill allowlists also constrain keyword-triggered context."""

from openhands.sdk.context.agent_context import AgentContext
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.skills import KeywordTrigger, Skill


def test_disallowed_skill_is_not_activated_by_keyword_trigger():
    context = AgentContext(
        skills=[
            Skill(
                name="allowed",
                content="ALLOWED_TRIGGER_CONTENT",
                trigger=KeywordTrigger(keywords=["shared trigger"]),
            ),
            Skill(
                name="blocked",
                content="BLOCKED_TRIGGER_CONTENT",
                trigger=KeywordTrigger(keywords=["shared trigger"]),
            ),
        ],
        allowed_skill_names=frozenset({"allowed"}),
    )

    result = context.get_user_message_suffix(
        Message(
            role="user",
            content=[TextContent(text="use the shared trigger")],
        ),
        skip_skill_names=[],
    )

    assert result is not None
    content, activated_skill_names = result
    assert activated_skill_names == ["allowed"]
    assert "ALLOWED_TRIGGER_CONTENT" in content.text
    assert "BLOCKED_TRIGGER_CONTENT" not in content.text
