from base64 import urlsafe_b64encode

from pydantic import SecretStr

from openhands.sdk.agent import Agent
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.llm import LLM, RouterLLM
from openhands.sdk.llm.router.state import ModelRouterSelection
from openhands.sdk.settings.model import (
    LLMSummarizingCondenserSettings,
    OpenHandsAgentSettings,
)
from openhands.sdk.utils.cipher import Cipher
from openhands.sdk.utils.pydantic_secrets import cipher_context


def _router() -> RouterLLM:
    return RouterLLM(
        llms_for_routing={
            "alpha": LLM(model="openai/alpha", usage_id="alpha"),
            "beta": LLM(model="openai/beta", usage_id="beta"),
        },
        selection=ModelRouterSelection(mode="manual", manual_route_name="alpha"),
    )


def _condenser_agent() -> Agent:
    return OpenHandsAgentSettings(
        llm=_router(),
        tools=[],
        mcp_config={},
        condenser=LLMSummarizingCondenserSettings(),
    ).create_agent()


def test_routed_llm_survives_agent_roundtrip():
    restored = Agent.model_validate(_condenser_agent().model_dump(mode="json"))

    condenser = restored.condenser
    assert isinstance(condenser, LLMSummarizingCondenser)
    assert isinstance(condenser.llm, RouterLLM)
    assert set(condenser.llm.llms_for_routing) == {"alpha", "beta"}
    assert condenser.llm.usage_id == "condenser"
    assert condenser.llm.stream is False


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


def _secret_router_agent() -> Agent:
    router = RouterLLM(
        llms_for_routing={
            "alpha": LLM(
                model="openai/alpha", usage_id="alpha", api_key="sk-test-alpha"
            ),
        },
        selection=ModelRouterSelection(mode="manual", manual_route_name="alpha"),
    )
    return OpenHandsAgentSettings(
        llm=router,
        tools=[],
        mcp_config={},
        condenser=LLMSummarizingCondenserSettings(),
    ).create_agent()


def _cipher() -> Cipher:
    return Cipher(urlsafe_b64encode(b"a" * 32).decode("ascii"))


def test_routed_condenser_secrets_decrypt_on_roundtrip():
    cipher = _cipher()
    payload = _secret_router_agent().model_dump(
        mode="json", context=cipher_context(cipher)
    )
    assert "sk-test-alpha" not in repr(payload)

    restored = Agent.model_validate(payload, context=cipher_context(cipher))

    condenser = restored.condenser
    assert isinstance(condenser, LLMSummarizingCondenser)
    assert isinstance(condenser.llm, RouterLLM)
    api_key = condenser.llm.llms_for_routing["alpha"].api_key
    assert isinstance(api_key, SecretStr)
    assert api_key.get_secret_value() == "sk-test-alpha"
    assert isinstance(restored.llm, RouterLLM)
    agent_api_key = restored.llm.llms_for_routing["alpha"].api_key
    assert isinstance(agent_api_key, SecretStr)
    assert agent_api_key.get_secret_value() == "sk-test-alpha"


def test_legacy_bare_router_repair_decrypts_secrets():
    cipher = _cipher()
    payload = _secret_router_agent().model_dump(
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
    api_key = condenser.llm.llms_for_routing["alpha"].api_key
    assert isinstance(api_key, SecretStr)
    assert api_key.get_secret_value() == "sk-test-alpha"
