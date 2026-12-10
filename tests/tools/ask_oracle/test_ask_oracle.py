from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import PrivateAttr

from openhands.sdk import LLM, LocalConversation, Tool
from openhands.sdk.agent import Agent
from openhands.sdk.llm import (
    LLMResponse,
    Message,
    TextContent,
    TokenCallbackType,
    llm_profile_store,
)
from openhands.sdk.llm.llm import LLMCallContext
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import ToolDefinition
from openhands.tools.ask_oracle import (
    ORACLE_PROFILE_NAME,
    AskOracleAction,
    AskOracleObservation,
    AskOracleTool,
)
from openhands.tools.ask_oracle.impl import AskOracleExecutor


class CapturingTestLLM(TestLLM):
    _last_messages: list[Message] = PrivateAttr(default_factory=list)
    _last_tools: Sequence[ToolDefinition] | None = PrivateAttr(default=None)

    @property
    def last_messages(self) -> list[Message]:
        return self._last_messages

    @property
    def last_tools(self) -> Sequence[ToolDefinition] | None:
        return self._last_tools

    def completion(
        self,
        messages: list[Message],
        tools: Sequence[ToolDefinition] | None = None,
        add_security_risk_prediction: bool = False,
        on_token: TokenCallbackType | None = None,
        call_context: LLMCallContext | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        self._last_messages = list(messages)
        self._last_tools = tools
        return super().completion(
            messages=messages,
            tools=tools,
            add_security_risk_prediction=add_security_risk_prediction,
            on_token=on_token,
            call_context=call_context,
            **kwargs,
        )


def _make_llm(model: str, usage_id: str) -> LLM:
    return TestLLM.from_messages([], model=model, usage_id=usage_id)


def _assistant_message(text: str) -> Message:
    return Message(role="assistant", content=[TextContent(text=text)])


def _message_text(message: Message) -> str:
    return "".join(
        content.text for content in message.content if isinstance(content, TextContent)
    )


def _make_conversation() -> LocalConversation:
    return LocalConversation(
        agent=Agent(
            llm=_make_llm("default-model", "default"),
            tools=[Tool(name=AskOracleTool.name)],
            include_default_tools=[],
        ),
        workspace=Path.cwd(),
    )


def test_ask_oracle_tool_description_guides_second_opinion_usage() -> None:
    tool = AskOracleTool.create()[0]

    assert "Ask the Oracle for a second opinion" in tool.description
    assert "Treat the Oracle's response as strong guidance" in tool.description
    assert tool.annotations is not None
    assert tool.annotations.openWorldHint


def test_ask_oracle_tool_rejects_unknown_parameters() -> None:
    with pytest.raises(ValueError, match="accepts only profile_name"):
        AskOracleTool.create(model="custom")


def test_ask_oracle_tool_consults_the_profile_it_was_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    oracle_llm = TestLLM.from_messages(
        [_assistant_message("Use the typed field.")],
        model="big-model",
        usage_id="oracle",
    )
    asked: list[tuple[str, str]] = []

    def load_profile(self: LocalConversation, profile_name: str, usage_id: str) -> LLM:
        asked.append((profile_name, usage_id))
        return oracle_llm

    monkeypatch.setattr(LocalConversation, "get_or_create_profile_llm", load_profile)
    conversation = LocalConversation(
        agent=Agent(
            llm=_make_llm("default-model", "default"),
            tools=[Tool(name=AskOracleTool.name, params={"profile_name": "big"})],
            include_default_tools=[],
        ),
        workspace=Path.cwd(),
    )

    observation = conversation.execute_tool(
        "ask_oracle", AskOracleAction(question="One field or two?")
    )

    assert not observation.is_error
    assert asked == [("big", "oracle:big")]


def test_ask_oracle_tool_added_by_name() -> None:
    agent = Agent(
        llm=_make_llm("default-model", "default"),
        tools=[Tool(name=AskOracleTool.name)],
        include_default_tools=[],
    )
    conversation = LocalConversation(agent=agent, workspace=Path.cwd())
    conversation._ensure_agent_ready()
    # Plugin loading replaces conversation.agent with an initialized copy, so
    # assert on the live agent rather than the now-stale local reference.
    assert "ask_oracle" in conversation.agent.tools_map


def test_ask_oracle_tool_requires_active_conversation() -> None:
    observation = AskOracleExecutor()(
        AskOracleAction(question="What should I do next?")
    )

    assert observation.is_error
    assert observation.text == "Cannot ask the Oracle without an active conversation."


def test_ask_oracle_tool_returns_oracle_recommendation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    oracle_llm = cast(
        CapturingTestLLM,
        CapturingTestLLM.from_messages(
            [_assistant_message("Prefer the smaller, typed settings field.")],
            model="oracle-model",
            usage_id="oracle",
        ),
    )

    def load_profile(
        self: LocalConversation,
        profile_name: str,
        usage_id: str,
    ) -> LLM:
        assert profile_name == ORACLE_PROFILE_NAME
        assert usage_id == f"oracle:{ORACLE_PROFILE_NAME}"
        return oracle_llm

    monkeypatch.setattr(LocalConversation, "get_or_create_profile_llm", load_profile)
    conversation = _make_conversation()

    observation = conversation.execute_tool(
        "ask_oracle",
        AskOracleAction(
            question="Should I add one setting or two?",
            context="The tool needs an Oracle profile name.",
        ),
    )

    assert isinstance(observation, AskOracleObservation)
    assert not observation.is_error
    assert observation.text == "Prefer the smaller, typed settings field."
    assert "Prefer the smaller" in observation.visualize.plain
    assert [message.role for message in oracle_llm.last_messages] == ["system", "user"]
    assert "You are the Oracle" in _message_text(oracle_llm.last_messages[0])
    assert "Should I add one setting or two?" in _message_text(
        oracle_llm.last_messages[1]
    )
    assert "The tool needs an Oracle profile name." in _message_text(
        oracle_llm.last_messages[1]
    )
    assert oracle_llm.last_tools is None
    assert conversation.agent.llm.model == "default-model"
    assert conversation.state.agent.llm.model == "default-model"


def test_ask_oracle_tool_reports_missing_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_dir = tmp_path / "profiles"
    profile_dir.mkdir()

    monkeypatch.setattr(llm_profile_store, "_DEFAULT_PROFILE_DIR", profile_dir)
    conversation = _make_conversation()

    observation = conversation.execute_tool(
        "ask_oracle",
        AskOracleAction(question="What should I do next?"),
    )

    assert isinstance(observation, AskOracleObservation)
    assert observation.is_error
    assert "not available" in observation.text
    assert ORACLE_PROFILE_NAME in observation.text


def test_ask_oracle_tool_reports_empty_oracle_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    oracle_llm = TestLLM.from_messages(
        [Message(role="assistant", content=[])],
        model="oracle-model",
        usage_id="oracle",
    )

    def load_profile(
        self: LocalConversation,
        profile_name: str,
        usage_id: str,
    ) -> LLM:
        return oracle_llm

    monkeypatch.setattr(LocalConversation, "get_or_create_profile_llm", load_profile)
    conversation = _make_conversation()

    observation = conversation.execute_tool(
        "ask_oracle",
        AskOracleAction(question="What should I do next?"),
    )

    assert isinstance(observation, AskOracleObservation)
    assert observation.is_error
    assert "did not return a response" in observation.text
