"""Regression tests for routed LLM serialization in the condenser."""

from base64 import urlsafe_b64encode
from typing import Any
from uuid import uuid4

from pydantic import SecretStr

from openhands.sdk.agent import Agent
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.context.view import View
from openhands.sdk.conversation.state import ConversationState
from openhands.sdk.event.condenser import Condensation
from openhands.sdk.event.llm_convertible import MessageEvent
from openhands.sdk.llm import LLM, Message, RouterLLM, TextContent
from openhands.sdk.llm.router.state import ModelRouterSelection
from openhands.sdk.settings.model import (
    LLMSummarizingCondenserSettings,
    OpenHandsAgentSettings,
)
from openhands.sdk.utils.cipher import Cipher
from openhands.sdk.utils.pydantic_secrets import cipher_context
from openhands.sdk.workspace import LocalWorkspace
from tests.conftest import create_mock_litellm_response


def _router(*, secret: bool = False) -> RouterLLM:
    return RouterLLM(
        llms_for_routing={
            "alpha": LLM(
                model="openai/alpha",
                usage_id="alpha",
                api_key="sk-test-alpha" if secret else None,
            ),
            "beta": LLM(
                model="openai/beta",
                usage_id="beta",
                api_key="sk-test-beta" if secret else None,
            ),
        },
        selection=ModelRouterSelection(mode="manual", manual_route_name="alpha"),
    )


def _condenser_agent(
    *,
    max_size: int = 80,
    secret: bool = False,
    mode: str = "manual",
) -> Agent:
    router = _router(secret=secret)
    if mode == "auto":
        router = router.with_auto_routing()
    return OpenHandsAgentSettings(
        llm=router,
        tools=[],
        mcp_config={},
        condenser=LLMSummarizingCondenserSettings(max_size=max_size, keep_first=2),
    ).create_agent()


def _message_event(content: str) -> MessageEvent:
    return MessageEvent(
        llm_message=Message(role="user", content=[TextContent(text=content)]),
        source="user",
    )


def _cipher() -> Cipher:
    return Cipher(urlsafe_b64encode(b"a" * 32).decode("ascii"))


def test_routed_llm_survives_agent_roundtrip():
    restored = Agent.model_validate(_condenser_agent().model_dump(mode="json"))

    condenser = restored.condenser
    assert isinstance(condenser, LLMSummarizingCondenser)
    assert isinstance(condenser.llm, RouterLLM)
    assert set(condenser.llm.llms_for_routing) == {"alpha", "beta"}
    assert condenser.llm.selection.mode == "manual"
    assert condenser.llm.selection.manual_route_name == "alpha"
    assert condenser.llm.usage_id == "condenser"
    assert condenser.llm.stream is False


def test_routed_llm_survives_json_and_repeated_roundtrips():
    restored = Agent.model_validate_json(_condenser_agent().model_dump_json())
    assert isinstance(restored.condenser, LLMSummarizingCondenser)
    assert isinstance(restored.condenser.llm, RouterLLM)

    payload = restored.model_dump(mode="json")
    repeated = Agent.model_validate(payload).model_dump(mode="json")
    assert repeated["condenser"]["llm"]["llms_for_routing"].keys() == (
        payload["condenser"]["llm"]["llms_for_routing"].keys()
    )
    assert (
        repeated["condenser"]["llm"]["selection"]
        == (payload["condenser"]["llm"]["selection"])
    )


def test_auto_mode_selection_survives_roundtrip():
    restored = Agent.model_validate(
        _condenser_agent(mode="auto").model_dump(mode="json")
    )

    condenser = restored.condenser
    assert isinstance(condenser, LLMSummarizingCondenser)
    assert isinstance(condenser.llm, RouterLLM)
    assert condenser.llm.selection.mode == "auto"
    assert condenser.llm.selection.manual_route_name is None


def test_legacy_bare_router_condenser_llm_is_repaired():
    payload = _condenser_agent().model_dump(mode="json")
    payload["condenser"]["llm"] = {
        "model": "router",
        "usage_id": "condenser",
        "stream": False,
    }

    restored = Agent.model_validate(payload)

    condenser = restored.condenser
    assert isinstance(condenser, LLMSummarizingCondenser)
    assert isinstance(condenser.llm, RouterLLM)
    assert condenser.llm.llms_for_routing["alpha"].model == "openai/alpha"
    assert condenser.llm.llms_for_routing["beta"].model == "openai/beta"
    assert condenser.llm.usage_id == "condenser"


def test_single_profile_condenser_llm_is_unchanged():
    agent = OpenHandsAgentSettings(
        llm=LLM(model="openai/only", usage_id="default"),
        tools=[],
        mcp_config={},
        condenser=LLMSummarizingCondenserSettings(),
    ).create_agent()

    restored = Agent.model_validate(agent.model_dump(mode="json"))

    condenser = restored.condenser
    assert isinstance(condenser, LLMSummarizingCondenser)
    assert not isinstance(condenser.llm, RouterLLM)
    assert condenser.llm.model == "openai/only"
    assert condenser.llm.usage_id == "condenser"


def test_routed_condenser_secrets_decrypt_on_roundtrip():
    cipher = _cipher()
    payload = _condenser_agent(secret=True).model_dump(
        mode="json", context=cipher_context(cipher)
    )
    assert "sk-test-alpha" not in repr(payload)

    restored = Agent.model_validate(payload, context=cipher_context(cipher))

    condenser = restored.condenser
    assert isinstance(condenser, LLMSummarizingCondenser)
    assert isinstance(condenser.llm, RouterLLM)
    assert isinstance(restored.llm, RouterLLM)
    for route, expected in (
        ("alpha", "sk-test-alpha"),
        ("beta", "sk-test-beta"),
    ):
        key = condenser.llm.llms_for_routing[route].api_key
        assert isinstance(key, SecretStr)
        assert key.get_secret_value() == expected
        agent_key = restored.llm.llms_for_routing[route].api_key
        assert isinstance(agent_key, SecretStr)
        assert agent_key.get_secret_value() == expected


def test_legacy_bare_router_repair_decrypts_secrets():
    cipher = _cipher()
    payload = _condenser_agent(secret=True).model_dump(
        mode="json", context=cipher_context(cipher)
    )
    payload["condenser"]["llm"] = {
        "model": "router",
        "usage_id": "condenser",
        "stream": False,
    }

    restored = Agent.model_validate(payload, context=cipher_context(cipher))

    condenser = restored.condenser
    assert isinstance(condenser, LLMSummarizingCondenser)
    assert isinstance(condenser.llm, RouterLLM)
    key = condenser.llm.llms_for_routing["alpha"].api_key
    assert isinstance(key, SecretStr)
    assert key.get_secret_value() == "sk-test-alpha"


def test_conversation_state_roundtrip_preserves_routed_condenser():
    cipher = _cipher()
    state = ConversationState.create(
        id=uuid4(),
        agent=_condenser_agent(secret=True),
        workspace=LocalWorkspace(working_dir="/tmp"),
    )

    serialized = state.model_dump_json(context=cipher_context(cipher))
    restored = ConversationState.model_validate_json(
        serialized, context=cipher_context(cipher)
    )

    condenser = restored.agent.condenser
    assert isinstance(condenser, LLMSummarizingCondenser)
    assert isinstance(condenser.llm, RouterLLM)
    assert set(condenser.llm.llms_for_routing) == {"alpha", "beta"}
    assert condenser.llm.selection.manual_route_name == "alpha"
    key = condenser.llm.llms_for_routing["beta"].api_key
    assert isinstance(key, SecretStr)
    assert key.get_secret_value() == "sk-test-beta"


def test_restored_condenser_executes_summary_through_route(monkeypatch):
    calls: list[str] = []

    def complete(**kwargs: Any) -> Any:
        calls.append(kwargs["model"])
        return create_mock_litellm_response(
            content="routed summary", model=kwargs["model"]
        )

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", complete)
    agent = _condenser_agent(max_size=20)
    restored = Agent.model_validate(agent.model_dump(mode="json"))
    assert isinstance(restored.condenser, LLMSummarizingCondenser)

    view = View.from_events([_message_event(f"history {i}") for i in range(25)])
    result = restored.condenser.condense(view, agent_llm=restored.llm)

    assert isinstance(result, Condensation)
    assert result.summary == "routed summary"
    assert calls == ["alpha"]
