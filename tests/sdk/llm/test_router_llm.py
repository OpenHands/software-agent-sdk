import asyncio
import uuid
from base64 import urlsafe_b64encode
from pathlib import Path

import pytest
from pydantic import SecretStr

from openhands.sdk.agent import Agent
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.conversation.state import ConversationState
from openhands.sdk.llm import LLM, Message, RouterLLM, TextContent
from openhands.sdk.llm.llm_response import LLMResponse
from openhands.sdk.testing import TestLLM
from openhands.sdk.utils.cipher import FERNET_TOKEN_PREFIX, Cipher
from openhands.sdk.utils.pydantic_secrets import cipher_context
from openhands.sdk.workspace import LocalWorkspace


class FirstRouter(RouterLLM):
    router_name: str = "first_router"

    def select_llm(self, messages: list[Message]) -> str:  # noqa: ARG002
        return "first"


def _message(text: str = "hi") -> list[Message]:
    return [Message(role="user", content=[TextContent(text=text)])]


def _router() -> FirstRouter:
    first = TestLLM.from_messages(
        [Message(role="assistant", content=[TextContent(text="first")])],
        usage_id="first",
    )
    second = TestLLM.from_messages(
        [Message(role="assistant", content=[TextContent(text="second")])],
        usage_id="second",
    )
    return FirstRouter(llms_for_routing={"first": first, "second": second})


def _response_text(response: LLMResponse) -> str:
    content = response.message.content[0]
    assert isinstance(content, TextContent)
    return content.text


def test_base_router_defaults_to_first_route_and_roundtrips():
    router = RouterLLM(
        llms_for_routing={
            "default": TestLLM.from_messages(
                [Message(role="assistant", content=[TextContent(text="default")])],
                usage_id="default",
            ),
            "second": TestLLM.from_messages(
                [Message(role="assistant", content=[TextContent(text="second")])],
                usage_id="second",
            ),
        }
    )

    response = router.completion(_message())
    restored = RouterLLM.model_validate_router(router.model_dump())

    assert _response_text(response) == "default"
    assert router.last_selected_route_name == "default"
    assert isinstance(restored, RouterLLM)
    assert restored.available_routes() == ("default", "second")


def test_router_auto_selects_and_records_selected_route_name():
    router = _router()

    response = router.completion(_message())

    assert _response_text(response) == "first"
    assert router.selection.mode == "auto"
    assert router.selection.manual_route_name is None
    assert router.last_selected_route_name == "first"
    assert router.active_llm is router.llms_for_routing["first"]


def test_router_manual_switch_returns_copy_and_routes_to_key():
    router = _router()

    switched = router.with_manual_route("second")
    response = switched.completion(_message())

    assert router.selection.mode == "auto"
    assert router.selection.manual_route_name is None
    assert router.last_selected_route_name is None
    assert switched.selection.mode == "manual"
    assert switched.selection.manual_route_name == "second"
    assert switched.last_selected_route_name == "second"
    assert _response_text(response) == "second"


def test_router_rejects_unknown_manual_key():
    router = _router()

    with pytest.raises(ValueError, match="missing"):
        router.with_manual_route("missing")


def test_router_with_route_returns_copy_with_added_route():
    router = _router()
    added_llm = TestLLM.from_messages([], usage_id="third")

    updated = router.with_route("third", added_llm)

    assert "third" not in router.llms_for_routing
    assert updated.llms_for_routing["third"] is added_llm
    assert [route.name for route in updated.status().routes] == [
        "first",
        "second",
        "third",
    ]


def test_router_with_route_rejects_duplicate_key():
    router = _router()

    with pytest.raises(ValueError, match="already exists"):
        router.with_route("first", TestLLM.from_messages([], usage_id="other"))


def test_router_async_generate_delegates_to_manual_key():
    router = _router().with_manual_route("second")

    response = asyncio.run(router.agenerate(_message()))

    assert _response_text(response) == "second"
    assert router.selection.manual_route_name == "second"
    assert router.last_selected_route_name == "second"


def _test_cipher() -> Cipher:
    key = urlsafe_b64encode(b"r" * 32).decode("ascii")
    return Cipher(key)


def _router_with_secret_keys() -> FirstRouter:
    return FirstRouter(
        llms_for_routing={
            "first": LLM(
                usage_id="first",
                model="openai/gpt-5",
                api_key=SecretStr("test-route-key-primary"),
            ),
            "second": LLM(
                usage_id="second",
                model="anthropic/claude-sonnet-4-5",
                api_key=SecretStr("test-route-key-secondary"),
            ),
        }
    )


def test_router_model_validate_router_decrypts_secrets_with_cipher_context():
    cipher = _test_cipher()
    ctx = cipher_context(cipher)
    router = _router_with_secret_keys()

    dumped = router.model_dump(context=ctx)
    assert dumped["llms_for_routing"]["first"]["api_key"].startswith(
        FERNET_TOKEN_PREFIX
    )
    assert dumped["llms_for_routing"]["second"]["api_key"].startswith(
        FERNET_TOKEN_PREFIX
    )

    restored = RouterLLM.model_validate_router(dumped, context=ctx)
    assert isinstance(restored, FirstRouter)
    first_key = restored.llms_for_routing["first"].api_key
    second_key = restored.llms_for_routing["second"].api_key
    assert isinstance(first_key, SecretStr)
    assert isinstance(second_key, SecretStr)
    assert first_key.get_secret_value() == "test-route-key-primary"
    assert second_key.get_secret_value() == "test-route-key-secondary"
    assert not first_key.get_secret_value().startswith(FERNET_TOKEN_PREFIX)
    assert not second_key.get_secret_value().startswith(FERNET_TOKEN_PREFIX)


def test_agent_model_validate_decrypts_router_and_condenser_secrets():
    cipher = _test_cipher()
    ctx = cipher_context(cipher)

    agent = Agent(
        llm=_router_with_secret_keys(),
        condenser=LLMSummarizingCondenser(
            llm=LLM(
                usage_id="condenser",
                model="openai/gpt-5-mini",
                api_key=SecretStr("test-condenser-key"),
            )
        ),
    )

    dumped = agent.model_dump(context=ctx)
    assert dumped["llm"]["llms_for_routing"]["first"]["api_key"].startswith(
        FERNET_TOKEN_PREFIX
    )
    assert dumped["llm"]["llms_for_routing"]["second"]["api_key"].startswith(
        FERNET_TOKEN_PREFIX
    )
    assert dumped["condenser"]["llm"]["api_key"].startswith(FERNET_TOKEN_PREFIX)

    # Round-trip via dict model_validate with cipher context
    restored = Agent.model_validate(dumped, context=ctx)
    assert isinstance(restored.llm, FirstRouter)
    first_key = restored.llm.llms_for_routing["first"].api_key
    second_key = restored.llm.llms_for_routing["second"].api_key
    assert isinstance(first_key, SecretStr)
    assert isinstance(second_key, SecretStr)
    assert first_key.get_secret_value() == "test-route-key-primary"
    assert second_key.get_secret_value() == "test-route-key-secondary"
    assert not first_key.get_secret_value().startswith(FERNET_TOKEN_PREFIX)
    assert not second_key.get_secret_value().startswith(FERNET_TOKEN_PREFIX)

    # Condenser LLM secret on the same agent still decrypts
    assert isinstance(restored.condenser, LLMSummarizingCondenser)
    condenser_key = restored.condenser.llm.api_key
    assert isinstance(condenser_key, SecretStr)
    assert condenser_key.get_secret_value() == "test-condenser-key"

    # Round-trip via JSON model_validate_json with cipher context
    restored_json = Agent.model_validate_json(
        agent.model_dump_json(context=ctx), context=ctx
    )
    assert isinstance(restored_json.llm, FirstRouter)
    json_first_key = restored_json.llm.llms_for_routing["first"].api_key
    json_second_key = restored_json.llm.llms_for_routing["second"].api_key
    assert isinstance(json_first_key, SecretStr)
    assert isinstance(json_second_key, SecretStr)
    assert json_first_key.get_secret_value() == "test-route-key-primary"
    assert json_second_key.get_secret_value() == "test-route-key-secondary"

    # Context-less validation keeps raw ciphertext values unchanged
    raw_restored = Agent.model_validate(dumped)
    assert isinstance(raw_restored.llm, FirstRouter)
    raw_first_key = raw_restored.llm.llms_for_routing["first"].api_key
    raw_second_key = raw_restored.llm.llms_for_routing["second"].api_key
    assert isinstance(raw_first_key, SecretStr)
    assert isinstance(raw_second_key, SecretStr)
    assert raw_first_key.get_secret_value().startswith(FERNET_TOKEN_PREFIX)
    assert raw_second_key.get_secret_value().startswith(FERNET_TOKEN_PREFIX)

    # Direct non-router LLM on Agent continues to decrypt without regression
    direct_agent = Agent(
        llm=LLM(
            usage_id="direct",
            model="openai/gpt-5",
            api_key=SecretStr("test-direct-key"),
        )
    )
    direct_restored = Agent.model_validate(
        direct_agent.model_dump(context=ctx), context=ctx
    )
    assert isinstance(direct_restored.llm.api_key, SecretStr)
    assert direct_restored.llm.api_key.get_secret_value() == "test-direct-key"


def test_conversation_state_resume_decrypts_router_llm_secrets(tmp_path: Path):
    cipher = _test_cipher()
    work_dir = tmp_path / "work"
    persist_dir = tmp_path / "persist"
    work_dir.mkdir()
    conv_id = uuid.uuid4()

    agent = Agent(llm=_router_with_secret_keys())
    ConversationState.create(
        id=conv_id,
        agent=agent,
        workspace=LocalWorkspace(working_dir=str(work_dir)),
        persistence_dir=str(persist_dir),
        cipher=cipher,
    )

    # Persisted base_state.json stores encrypted ciphertext, not plaintext
    base_state_text = (persist_dir / "base_state.json").read_text(encoding="utf-8")
    assert "test-route-key-primary" not in base_state_text
    assert "test-route-key-secondary" not in base_state_text
    assert FERNET_TOKEN_PREFIX in base_state_text

    # Resuming from disk with agent=None (idle-eviction reload path) and the same
    # cipher decrypts every routing LLM's api_key from base_state.json
    resumed = ConversationState.create(
        id=conv_id,
        agent=None,
        workspace=LocalWorkspace(working_dir=str(work_dir)),
        persistence_dir=str(persist_dir),
        cipher=cipher,
    )
    assert isinstance(resumed.agent.llm, FirstRouter)
    first_key = resumed.agent.llm.llms_for_routing["first"].api_key
    second_key = resumed.agent.llm.llms_for_routing["second"].api_key
    assert isinstance(first_key, SecretStr)
    assert isinstance(second_key, SecretStr)
    assert first_key.get_secret_value() == "test-route-key-primary"
    assert second_key.get_secret_value() == "test-route-key-secondary"
