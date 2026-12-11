"""Regression: Agent resume must propagate the cipher context into RouterLLM routes.

Incident (2026-12-05, openhands-sdk 1.66.0): a model-router conversation
resumed from persistent storage presented the at-rest Fernet ciphertext of
each route's ``api_key`` as the bearer token; the LiteLLM door answered
``401 "LiteLLM Virtual Key expected. Received=gAAA..., expected to start
with 'sk-'"``. ``Agent._validate_system_prompt_fields`` rebuilt the router
via ``RouterLLM.model_validate_router`` without the validation context, so
the cipher never reached the nested routes' secret-field validators.
"""

from openhands.sdk.agent import Agent
from openhands.sdk.llm import LLM
from openhands.sdk.llm.router import RouterLLM
from openhands.sdk.utils.cipher import Cipher
from openhands.sdk.utils.pydantic_secrets import cipher_context

DUMMY_KEY = "sk-dummy-regression-key-000"


def _cipher() -> Cipher:
    return Cipher("regression-test-secret-key-not-real")


def test_router_routes_decrypt_on_agent_resume():
    cipher = _cipher()
    ctx = cipher_context(cipher)
    base = LLM(model="litellm_proxy/seat-a", api_key=DUMMY_KEY, usage_id="default")
    route = LLM(model="litellm_proxy/seat-b", api_key=DUMMY_KEY, usage_id="profile:seat-b")
    agent = Agent(llm=RouterLLM(llms_for_routing={"default": base, "seat-b": route}), tools=[])

    persisted = agent.model_dump(mode="json", context=ctx)
    token = persisted["llm"]["llms_for_routing"]["seat-b"]["api_key"]
    assert token.startswith("gAAAAA"), "dump must be encrypted at rest"

    resumed = Agent.model_validate(persisted, context=ctx)
    for name, llm in resumed.llm.llms_for_routing.items():
        assert llm.api_key is not None, f"route {name} lost its key on resume"
        assert llm.api_key.get_secret_value() == DUMMY_KEY, (
            f"route {name} kept ciphertext on resume"
        )


def test_single_llm_decrypts_on_agent_resume():
    ctx = cipher_context(_cipher())
    agent = Agent(llm=LLM(model="litellm_proxy/seat-a", api_key=DUMMY_KEY), tools=[])
    resumed = Agent.model_validate(agent.model_dump(mode="json", context=ctx), context=ctx)
    assert resumed.llm.api_key is not None
    assert resumed.llm.api_key.get_secret_value() == DUMMY_KEY


def test_model_validate_router_accepts_context_directly():
    cipher = _cipher()
    ctx = cipher_context(cipher)
    route = LLM(model="litellm_proxy/seat-b", api_key=DUMMY_KEY, usage_id="profile:seat-b")
    router = RouterLLM(llms_for_routing={"seat-b": route})
    dumped = router.model_dump(mode="json", context=ctx)
    resumed = RouterLLM.model_validate_router(dumped, context=ctx)
    assert resumed.llms_for_routing["seat-b"].api_key.get_secret_value() == DUMMY_KEY
