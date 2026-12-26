"""Exercise the provider boundary for default condensers on routed agents."""

from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from pydantic import SecretStr

from openhands.sdk import LLM, Agent, LocalConversation, Message, TextContent
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.context.view import View
from openhands.sdk.event import Condensation, MessageEvent
from openhands.sdk.llm import RouterLLM
from openhands.sdk.settings.model import LLMSummarizingCondenserSettings
from openhands.sdk.utils.cipher import Cipher
from tests.conftest import create_mock_litellm_response


def _provider(name: str) -> LLM:
    return LLM(
        model=f"openai/{name}",
        base_url=f"https://{name}.example.com/v1",
        api_key=SecretStr(f"{name}-key"),
        stream=True,
        api_mode="chat",
        num_retries=1,
    )


@pytest.mark.parametrize("resume", [False, True], ids=["live", "resumed"])
def test_condense_after_route_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resume: bool
) -> None:
    """Switch after the condenser was built and, optionally, persisted."""
    calls: list[tuple[str, str, str | None, bool]] = []

    def complete(**kwargs: Any) -> Any:
        calls.append(
            (
                kwargs["model"],
                kwargs["api_base"],
                kwargs.get("api_key"),
                kwargs.get("stream", False),
            )
        )
        return create_mock_litellm_response(
            content="Inventory summary", model=kwargs["model"]
        )

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", complete)
    router = RouterLLM(
        llms_for_routing={name: _provider(name) for name in ("first", "second")},
        stream=True,
    ).with_manual_route("first")
    agent = Agent(
        llm=router,
        condenser=LLMSummarizingCondenserSettings().build_condenser(router),
        tools=[],
    )
    cid = uuid4()
    cipher = Cipher("test-state-key")
    store = str(tmp_path / "persist")

    def open_conversation(agent: Agent | None) -> LocalConversation:
        return LocalConversation(
            agent=agent,
            workspace=tmp_path,
            persistence_dir=store,
            conversation_id=cid,
            cipher=cipher,
            visualizer=None,
        )

    conv = open_conversation(agent)
    try:
        for i in range(12):
            conv.send_message(f"Inventory update {i}")
        if resume:
            conv.close()
            state = next(tmp_path.rglob("base_state.json")).read_text()
            assert "second-key" not in state
            conv = open_conversation(None)
        conv.switch_routed_llm("second")
        conv.condense()
        summaries = [
            e.summary for e in conv.state.events if isinstance(e, Condensation)
        ]
        assert summaries == ["Inventory summary"]
        assert calls == [
            ("second", "https://second.example.com/v1", "second-key", False)
        ]
        assert isinstance(conv.agent.llm, RouterLLM)
        assert conv.agent.llm.llms_for_routing["second"].stream
        assert not conv.state.view.unhandled_condensation_request
    finally:
        conv.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("last_route", [None, "second"])
async def test_auto_route_for_async_summaries(
    monkeypatch: pytest.MonkeyPatch, last_route: str | None
) -> None:
    """Use the latest automatic decision, or the policy if there hasn't been one."""
    calls: list[str] = []

    async def complete(**kwargs: Any) -> Any:
        calls.append(kwargs["model"])
        return create_mock_litellm_response(model=kwargs["model"])

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_acompletion", complete)
    router = RouterLLM(
        llms_for_routing={name: _provider(name) for name in ("first", "second")},
    )
    condenser = LLMSummarizingCondenserSettings(max_size=20).build_condenser(router)
    assert isinstance(condenser, LLMSummarizingCondenser)
    router.last_selected_route_name = last_route
    view = View.from_events(
        [
            MessageEvent(
                llm_message=Message(
                    role="user", content=[TextContent(text=f"Update {i}")]
                ),
                source="user",
            )
            for i in range(24)
        ]
    )
    await condenser.aget_condensation(view, agent_llm=router)
    await condenser.ahard_context_reset(view, agent_llm=router)
    assert calls == [last_route or "first"] * 2
    assert router.last_selected_route_name == last_route


def test_separate_summary_provider_is_preserved() -> None:
    router = RouterLLM(llms_for_routing={"first": _provider("first")})
    for llm in (
        LLM(model="router", base_url="https://summary.example.com/v1"),
        RouterLLM(llms_for_routing={"other": _provider("other")}),
    ):
        condenser = LLMSummarizingCondenserSettings().build_condenser(llm)
        assert isinstance(condenser, LLMSummarizingCondenser)
        assert condenser._summary_llm(router, []) is condenser.llm
