from unittest.mock import patch

import pytest
from pydantic import Field, PrivateAttr

from openhands.sdk.agent import Agent
from openhands.sdk.context.condenser.base import CondenserBase
from openhands.sdk.context.view import View
from openhands.sdk.conversation import Conversation
from openhands.sdk.conversation.condensation import (
    acondense_if_needed,
    condense_if_needed,
    request_condensation,
)
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.event import ActionEvent
from openhands.sdk.event.condenser import Condensation, CondensationRequest
from openhands.sdk.llm import (
    LLM,
    Message,
    MessageToolCall,
    ModelRuntimeMetadata,
    TextContent,
)
from openhands.sdk.llm.exceptions import (
    LLMContextWindowExceedError,
    LLMMalformedConversationHistoryError,
)
from openhands.sdk.llm.utils import runtime_metadata as rm
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool.schema import Action


class PreflightLLM(LLM):
    """OpenRouter LLM that seeds a route-aware runtime limit on resolution.

    Mirrors what a real provider-aware resolution would publish so tests can
    assert the agent establishes the route before the condenser sees the
    context window (the regression for review re: wiring).
    """

    _route_limit: int = PrivateAttr(default=262144)

    def __init__(self, *, route_limit: int = 262144):
        super().__init__(
            model="openrouter/deepseek/deepseek-v4-flash-0731",
            usage_id="test-llm",
        )
        self._route_limit = route_limit

    def _seed(self) -> ModelRuntimeMetadata:
        self._runtime_metadata = ModelRuntimeMetadata(
            max_input_tokens=self._route_limit, source="test"
        )
        self._runtime_metadata_fetched_at = rm.time.monotonic()
        return self._runtime_metadata

    def resolve_runtime_metadata(self, *, force: bool = False):  # type: ignore[override]
        return self._seed()

    async def aresolve_runtime_metadata(self, *, force: bool = False):  # type: ignore[override]
        return self._seed()

    def completion(self, *, messages, tools=None, **kwargs):  # type: ignore[override]
        raise LLMContextWindowExceedError()

    def responses(self, *, messages, tools=None, **kwargs):  # type: ignore[override]
        raise LLMContextWindowExceedError()

    async def acompletion(self, *, messages, tools=None, **kwargs):  # type: ignore[override]
        raise LLMContextWindowExceedError()

    async def aresponses(self, *, messages, tools=None, **kwargs):  # type: ignore[override]
        raise LLMContextWindowExceedError()


class RaisingLLM(LLM):
    _force_responses: bool = PrivateAttr(default=False)

    def __init__(self, *, model: str = "test-model", force_responses: bool = False):
        super().__init__(model=model, usage_id="test-llm")
        self._force_responses = force_responses

    def uses_responses_api(self) -> bool:  # override gating
        return self._force_responses

    def completion(self, *, messages, tools=None, **kwargs):  # type: ignore[override]
        raise LLMContextWindowExceedError()

    def responses(self, *, messages, tools=None, **kwargs):  # type: ignore[override]
        raise LLMContextWindowExceedError()


class MalformedHistoryRaisingLLM(LLM):
    _force_responses: bool = PrivateAttr(default=False)

    def __init__(self, *, model: str = "test-model", force_responses: bool = False):
        super().__init__(model=model, usage_id="test-llm")
        self._force_responses = force_responses

    def uses_responses_api(self) -> bool:  # override gating
        return self._force_responses

    def completion(self, *, messages, tools=None, **kwargs):  # type: ignore[override]
        raise LLMMalformedConversationHistoryError(
            "messages.134: `tool_use` ids were found without `tool_result` blocks "
            "immediately after"
        )

    async def acompletion(self, *, messages, tools=None, **kwargs):  # type: ignore[override]
        raise LLMMalformedConversationHistoryError(
            "messages.134: `tool_use` ids were found without `tool_result` blocks "
            "immediately after"
        )

    def responses(self, *, messages, tools=None, **kwargs):  # type: ignore[override]
        raise LLMMalformedConversationHistoryError(
            "messages.134: `tool_use` ids were found without `tool_result` blocks "
            "immediately after"
        )

    async def aresponses(self, *, messages, tools=None, **kwargs):  # type: ignore[override]
        raise LLMMalformedConversationHistoryError(
            "messages.134: `tool_use` ids were found without `tool_result` blocks "
            "immediately after"
        )


class HandlesRequestsCondenser(CondenserBase):
    def condense(self, view: View, agent_llm: LLM | None = None) -> View | Condensation:
        return view

    def handles_condensation_requests(self) -> bool:
        return True


class NoHandlesRequestsCondenser(CondenserBase):
    def condense(self, view: View, agent_llm: LLM | None = None) -> View | Condensation:
        return view

    def handles_condensation_requests(self) -> bool:
        return False


def _conversation(llm: LLM, condenser: CondenserBase | None):
    convo = Conversation(agent=Agent(llm=llm, tools=[], condenser=condenser))
    convo._ensure_agent_ready()
    return convo


# ---------------------------------------------------------------------------
# The agent no longer condenses: recoverable LLM errors leave Agent.step().
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("force_responses", [True, False])
def test_agent_step_raises_ctx_exceeded_even_with_condenser(force_responses: bool):
    convo = _conversation(
        RaisingLLM(force_responses=force_responses), HandlesRequestsCondenser()
    )
    seen: list = []

    with pytest.raises(LLMContextWindowExceedError):
        convo.agent.step(convo, on_event=seen.append)

    assert not any(isinstance(e, CondensationRequest) for e in seen)


# ---------------------------------------------------------------------------
# The conversation run loop turns those errors into condensation requests.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "llm",
    [
        RaisingLLM(),
        RaisingLLM(force_responses=True),
        MalformedHistoryRaisingLLM(),
        MalformedHistoryRaisingLLM(force_responses=True),
    ],
)
def test_run_requests_condensation_when_llm_call_fails(llm: LLM):
    convo = _conversation(llm, HandlesRequestsCondenser())
    convo.max_iteration_per_run = 1
    convo.send_message("hi")

    convo.run()

    assert any(isinstance(e, CondensationRequest) for e in convo.state.events)


@pytest.mark.parametrize(
    "llm", [RaisingLLM(), MalformedHistoryRaisingLLM()], ids=["ctx", "malformed"]
)
def test_run_raises_when_no_condenser_can_recover(llm: LLM):
    convo = _conversation(llm, None)
    convo.send_message("hi")

    with pytest.raises(ConversationRunError):
        convo.run()

    assert not any(isinstance(e, CondensationRequest) for e in convo.state.events)


def test_request_condensation_logs_malformed_history(caplog):
    convo = _conversation(MalformedHistoryRaisingLLM(), HandlesRequestsCondenser())
    seen: list = []
    error = LLMMalformedConversationHistoryError("tool_use without tool_result")

    with patch.object(
        type(convo._state), "rebuild_view", wraps=convo._state.rebuild_view
    ) as mock_rebuild:
        handled = request_condensation(error, convo.state, convo.agent, seen.append)
        assert mock_rebuild.call_count == 1

    assert handled is True
    assert any(isinstance(e, CondensationRequest) for e in seen)
    assert any(
        "triggering condensation retry with condensed history" in record.message
        for record in caplog.records
    )


def test_request_condensation_without_condenser_flags_malformed_history(caplog):
    convo = _conversation(MalformedHistoryRaisingLLM(), None)
    error = LLMMalformedConversationHistoryError("tool_use without tool_result")

    assert request_condensation(error, convo.state, convo.agent, lambda e: None) is (
        False
    )
    assert any(
        "event-stream or resume bug" in record.message for record in caplog.records
    )


def test_request_condensation_without_condenser_logs_ctx_warning(caplog):
    convo = _conversation(RaisingLLM(), None)

    handled = request_condensation(
        LLMContextWindowExceedError(), convo.state, convo.agent, lambda e: None
    )

    assert handled is False
    messages = "\n".join(record.message for record in caplog.records)
    assert "CONTEXT WINDOW EXCEEDED ERROR" in messages
    assert "no condenser is configured" in messages
    assert "Condenser: None" in messages
    assert "test-model" in messages


def test_request_condensation_with_non_handling_condenser_logs_ctx_warning(caplog):
    convo = _conversation(RaisingLLM(), NoHandlesRequestsCondenser())

    handled = request_condensation(
        LLMContextWindowExceedError(), convo.state, convo.agent, lambda e: None
    )

    assert handled is False
    messages = "\n".join(record.message for record in caplog.records)
    assert "does not handle condensation requests" in messages
    assert "NoHandlesRequestsCondenser" in messages
    assert "Handles Condensation Requests: False" in messages


# ---------------------------------------------------------------------------
# Route metadata must be established before the condenser's token decision.
# See: https://github.com/OpenHands/software-agent-sdk/issues/4421
# ---------------------------------------------------------------------------


class LimitRecordingCondenser(CondenserBase):
    seen_limits: list[int | None] = Field(default_factory=list)

    def condense(self, view: View, agent_llm: LLM | None = None) -> View | Condensation:
        assert agent_llm is not None
        self.seen_limits.append(agent_llm.effective_max_input_tokens)
        return view


def test_condense_resolves_runtime_metadata_first():
    condenser = LimitRecordingCondenser()
    convo = _conversation(PreflightLLM(route_limit=262144), condenser)

    assert condense_if_needed(convo.state, convo.agent) is convo.state.view
    assert condenser.seen_limits == [262144]


@pytest.mark.asyncio
async def test_acondense_resolves_runtime_metadata_first():
    condenser = LimitRecordingCondenser()
    convo = _conversation(PreflightLLM(route_limit=262144), condenser)

    assert await acondense_if_needed(convo.state, convo.agent) is convo.state.view
    assert condenser.seen_limits == [262144]


# ---------------------------------------------------------------------------
# Condensation is a step of its own, and waits for pending actions.
# ---------------------------------------------------------------------------


class AlwaysCondenses(CondenserBase):
    def condense(self, view: View, agent_llm: LLM | None = None) -> View | Condensation:
        return Condensation(
            forgotten_event_ids=set(), summary="earlier work", llm_response_id="r1"
        )


def test_condensation_replaces_the_agent_step():
    llm = RaisingLLM()  # would raise if the agent sampled the LLM
    convo = _conversation(llm, AlwaysCondenses())
    convo.max_iteration_per_run = 1
    convo.send_message("hi")

    convo.run()

    assert any(isinstance(e, Condensation) for e in convo.state.events)
    assert not any(isinstance(e, CondensationRequest) for e in convo.state.events)


class PendingAction(Action):
    command: str


def test_no_condensation_while_actions_are_pending():
    convo = _conversation(RaisingLLM(), AlwaysCondenses())
    convo._on_event(
        ActionEvent(
            source="agent",
            thought=[TextContent(text="run it")],
            action=PendingAction(command="ls"),
            tool_name="terminal",
            tool_call_id="call_1",
            tool_call=MessageToolCall(
                id="call_1",
                name="terminal",
                arguments='{"command": "ls"}',
                origin="completion",
            ),
            llm_response_id="response_1",
        )
    )
    assert condense_if_needed(convo.state, convo.agent) is None


class LatestInputCondenser(CondenserBase):
    def condense(self, view: View, agent_llm: LLM | None = None) -> View:
        return View(events=[view.events[0], view.events[-1]])


@pytest.mark.parametrize("use_async", [False, True])
async def test_custom_view_applies_only_to_the_request(use_async):
    reply = Message(role="assistant", content=[TextContent(text="answer")])
    llm = TestLLM.from_messages([reply, reply])
    convo = _conversation(llm, LatestInputCondenser())
    try:
        with patch.object(TestLLM, "completion", wraps=llm.completion) as completion:
            for prompt in ("first prompt", "second prompt"):
                convo.send_message(prompt)
                if use_async:
                    await convo.arun()
                else:
                    convo.run()

        messages = completion.call_args.kwargs["messages"]
        assert [m.role for m in messages] == ["system", "user"]
        assert messages[-1].content[0].text == "second prompt"
        assert len(convo.state.view.events) == 5
        assert convo.agent_view is convo.state.view
    finally:
        convo.close()
