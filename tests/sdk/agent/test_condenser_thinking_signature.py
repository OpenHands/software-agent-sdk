"""Regression tests for prefix-bound Anthropic thinking blocks after condensation.

Reproduces https://github.com/OpenHands/software-agent-sdk/issues/7457:
Anthropic adaptive-thinking models (e.g. Claude Opus 5.5) cryptographically bind
``thinking`` / ``redacted_thinking`` block signatures to the exact preceding
conversation prefix. When a condenser forgets earlier events or inserts a
summary ahead of kept assistant events, replaying those stale thinking blocks
causes a deterministic 400 BadRequestError.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from litellm.exceptions import APIConnectionError
from litellm.types.utils import Choices, Message as LiteLLMMessage, ModelResponse
from pydantic import Field, PrivateAttr, SecretStr

from openhands.sdk.agent import Agent
from openhands.sdk.agent.utils import aprepare_llm_messages, prepare_llm_messages
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.context.condenser.base import CondenserBase
from openhands.sdk.context.view import View
from openhands.sdk.conversation import Conversation
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import (
    ActionEvent,
    Condensation,
    MessageEvent,
    ObservationEvent,
    SystemPromptEvent,
)
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.llm import (
    LLM,
    FallbackStrategy,
    LLMResponse,
    Message,
    MessageToolCall,
    MetricsSnapshot,
    ModelRuntimeMetadata,
    RedactedThinkingBlock,
    RouterLLM,
    TextContent,
    ThinkingBlock,
    llm as llm_module,
)
from openhands.sdk.llm.call_context import LLMCallContext
from openhands.sdk.llm.exceptions import LLMBadRequestError
from openhands.sdk.llm.streaming import AnyTokenCallbackType, TokenCallbackType
from openhands.sdk.tool import Action, Observation, Tool, ToolDefinition, ToolExecutor
from openhands.sdk.tool.registry import register_tool


class _ThinkingBindingEchoAction(Action):
    value: str = Field(description="Value to echo")


class _ThinkingBindingEchoObservation(Observation):
    pass


class _ThinkingBindingEchoExecutor(
    ToolExecutor[_ThinkingBindingEchoAction, _ThinkingBindingEchoObservation]
):
    def __call__(
        self, action: _ThinkingBindingEchoAction, conversation: Any = None
    ) -> _ThinkingBindingEchoObservation:
        return _ThinkingBindingEchoObservation.from_text(f"echo:{action.value}")


class _ThinkingBindingEchoTool(
    ToolDefinition[_ThinkingBindingEchoAction, _ThinkingBindingEchoObservation]
):
    name = "echo_tool_7457"

    @classmethod
    def create(cls, conv_state=None, **params) -> Sequence[_ThinkingBindingEchoTool]:
        return [
            cls(
                description="Echo a string value.",
                action_type=_ThinkingBindingEchoAction,
                observation_type=_ThinkingBindingEchoObservation,
                executor=_ThinkingBindingEchoExecutor(),
            )
        ]


register_tool("echo_tool_7457", _ThinkingBindingEchoTool)


@pytest.fixture(autouse=True)
def _enable_llm_logger(monkeypatch: pytest.MonkeyPatch) -> None:
    """Restore the real LLM logger so caplog captures thinking-drop warnings."""
    monkeypatch.setattr(
        llm_module, "logger", logging.getLogger("openhands.sdk.llm.llm")
    )


def _strip_cache_control(obj: Any) -> Any:
    """Remove ephemeral prompt-caching markers that move across turns."""
    if isinstance(obj, dict):
        return {
            k: _strip_cache_control(v) for k, v in obj.items() if k != "cache_control"
        }
    if isinstance(obj, list):
        return [_strip_cache_control(item) for item in obj]
    return obj


def _prefix_signature(formatted_messages: list[dict[str, Any]]) -> str:
    """Compute a deterministic signature bound to the exact preceding message prefix."""
    canonical = json.dumps(
        _strip_cache_control(formatted_messages), sort_keys=True, default=str
    )
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def _make_raw_response(response_id: str) -> ModelResponse:
    return ModelResponse(
        id=response_id,
        choices=[
            Choices(
                finish_reason="stop",
                index=0,
                message=LiteLLMMessage(role="assistant", content="ok"),
            )
        ],
        model="anthropic/claude-opus-5-5",
    )


class _PrefixBindingAnthropicLLM(LLM):
    """Fake Anthropic LLM that enforces prefix-bound thinking block signatures.

    Every emitted assistant turn carries a ``ThinkingBlock`` signed with the
    hash of the exact formatted messages that preceded it. On every subsequent
    call, any replayed ``thinking`` or ``redacted_thinking`` block whose
    preceding prefix hash no longer matches raises the exact ``LLMBadRequestError``
    reported in OpenHands/software-agent-sdk#7457.
    """

    _tool_turns: int = PrivateAttr(default=10)
    _turn: int = PrivateAttr(default=0)
    _seen_requests: list[list[dict[str, Any]]] = PrivateAttr(default_factory=list)

    def __init__(
        self,
        *,
        model: str = "anthropic/claude-opus-5-5",
        tool_turns: int = 10,
    ) -> None:
        super().__init__(
            model=model,
            reasoning_effort="high",
            extended_thinking_budget=200_000,
            usage_id="test-prefix-binding-llm",
        )
        self._tool_turns = tool_turns
        self._turn = 0
        self._seen_requests = []

    def resolve_runtime_metadata(
        self, *, force: bool = False
    ) -> ModelRuntimeMetadata | None:
        return None

    async def aresolve_runtime_metadata(
        self, *, force: bool = False
    ) -> ModelRuntimeMetadata | None:
        return None

    def _validate_and_respond(self, messages: list[Message]) -> LLMResponse:
        formatted = self.format_messages_for_llm(messages)
        self._seen_requests.append(formatted)

        # Enforce Anthropic's prefix-binding check on every replayed thinking block.
        for idx, msg in enumerate(formatted):
            if msg.get("role") != "assistant":
                continue
            thinking_blocks = msg.get("thinking_blocks")
            if not thinking_blocks:
                continue
            expected_sig = _prefix_signature(formatted[:idx])
            for block_idx, block in enumerate(thinking_blocks):
                actual_sig = (
                    block.get("signature")
                    if block.get("type") == "thinking"
                    else block.get("data")
                )
                if actual_sig != expected_sig:
                    raise LLMBadRequestError(
                        'litellm.BadRequestError: AnthropicException - {"type":"error",'
                        '"error":{"type":"invalid_request_error",'
                        f'"message":"messages.{idx}.content.{block_idx}: '
                        "Invalid `signature` in `thinking` block. "
                        'The block is bound to a different conversation."}}'
                    )

        sig = _prefix_signature(formatted)
        self._turn += 1
        if self._turn <= self._tool_turns:
            call_id = f"call_{self._turn}"
            reply = Message(
                role="assistant",
                content=[TextContent(text=f"Step {self._turn}")],
                tool_calls=[
                    MessageToolCall(
                        id=call_id,
                        name="echo_tool_7457",
                        arguments=json.dumps({"value": f"step-{self._turn}"}),
                        origin="completion",
                    )
                ],
                thinking_blocks=[
                    ThinkingBlock(
                        thinking=f"Reasoning for step {self._turn}", signature=sig
                    )
                ],
            )
        else:
            reply = Message(
                role="assistant",
                content=[TextContent(text="All steps completed.")],
                thinking_blocks=[
                    ThinkingBlock(thinking="Final wrap-up reasoning", signature=sig)
                ],
            )

        return LLMResponse(
            message=reply,
            metrics=MetricsSnapshot(model_name=self.model),
            raw_response=_make_raw_response(f"resp_{self._turn}"),
        )

    def completion(
        self,
        messages: list[Message],
        tools: Sequence[ToolDefinition] | None = None,
        add_security_risk_prediction: bool = False,
        on_token: TokenCallbackType | None = None,
        call_context: LLMCallContext | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        return self._validate_and_respond(messages)

    async def acompletion(
        self,
        messages: list[Message],
        tools: Sequence[ToolDefinition] | None = None,
        add_security_risk_prediction: bool = False,
        on_token: AnyTokenCallbackType | None = None,
        call_context: LLMCallContext | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        return self._validate_and_respond(messages)


class _StaticSummaryLLM(LLM):
    """Minimal summary LLM for LLMSummarizingCondenser."""

    _calls: int = PrivateAttr(default=0)

    def __init__(self) -> None:
        super().__init__(model="anthropic/claude-opus-5-5", usage_id="test-summary-llm")
        self._calls = 0

    def resolve_runtime_metadata(
        self, *, force: bool = False
    ) -> ModelRuntimeMetadata | None:
        return None

    async def aresolve_runtime_metadata(
        self, *, force: bool = False
    ) -> ModelRuntimeMetadata | None:
        return None

    def _summarize(self) -> LLMResponse:
        self._calls += 1
        return LLMResponse(
            message=Message(
                role="assistant",
                content=[TextContent(text=f"Summary #{self._calls} of prior steps.")],
            ),
            metrics=MetricsSnapshot(model_name=self.model),
            raw_response=_make_raw_response(f"summary_{self._calls}"),
        )

    def completion(
        self,
        messages: list[Message],
        tools: Sequence[ToolDefinition] | None = None,
        add_security_risk_prediction: bool = False,
        on_token: TokenCallbackType | None = None,
        call_context: LLMCallContext | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        return self._summarize()

    async def acompletion(
        self,
        messages: list[Message],
        tools: Sequence[ToolDefinition] | None = None,
        add_security_risk_prediction: bool = False,
        on_token: AnyTokenCallbackType | None = None,
        call_context: LLMCallContext | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        return self._summarize()


def test_condensation_drops_prefix_bound_thinking_blocks_across_multiple_condensations(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Reproduces #7457: repeated LLMSummarizingCondenser condensations avoid 400."""
    agent_llm = _PrefixBindingAnthropicLLM(
        model="anthropic/claude-opus-5-5",
        tool_turns=10,
    )
    condenser = LLMSummarizingCondenser(
        llm=_StaticSummaryLLM(),
        max_size=10,
        keep_first=2,
    )
    agent = Agent(
        llm=agent_llm,
        tools=[Tool(name="echo_tool_7457")],
        condenser=condenser,
        system_prompt_kwargs={"cli_mode": True},
    )
    conversation = Conversation(agent=agent, workspace=str(tmp_path))

    with caplog.at_level(logging.WARNING, logger="openhands.sdk.llm.llm"):
        conversation.send_message("Run 10 echo steps and report when done.")
        conversation.run()

    events = list(conversation.state.events)
    condensations = [e for e in events if isinstance(e, Condensation)]
    errors = [e for e in events if isinstance(e, ConversationErrorEvent)]

    assert errors == []
    assert conversation.state.execution_status == ConversationExecutionStatus.FINISHED
    assert len(condensations) >= 2, (
        f"Expected at least 2 condensations, got {len(condensations)}"
    )
    # Dropping invalidated thinking blocks must be visible in logs (not silent).
    assert any(
        "thinking block" in record.getMessage().lower()
        and "condensation" in record.getMessage().lower()
        for record in caplog.records
    )


def test_persisted_conversation_loads_and_condenses_without_migration(
    tmp_path: Path,
) -> None:
    """Persisted conversations with signed thinking blocks load and condense."""
    persistence_dir = tmp_path / "persisted"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    # Phase 1: run 4 tool turns (below max_size=10) so signed thinking blocks are
    # persisted to disk without having condensed yet.
    llm_phase1 = _PrefixBindingAnthropicLLM(
        model="anthropic/claude-opus-5-5",
        tool_turns=4,
    )
    condenser = LLMSummarizingCondenser(
        llm=_StaticSummaryLLM(),
        max_size=10,
        keep_first=2,
    )
    agent1 = Agent(
        llm=llm_phase1,
        tools=[Tool(name="echo_tool_7457")],
        condenser=condenser,
        system_prompt_kwargs={"cli_mode": True},
    )
    conv1 = Conversation(
        agent=agent1,
        workspace=str(workspace_dir),
        persistence_dir=str(persistence_dir),
    )
    conv1.send_message("First batch of steps.")
    conv1.run()
    conv_id = conv1.id
    assert conv1.state.execution_status == ConversationExecutionStatus.FINISHED
    assert not any(isinstance(e, Condensation) for e in conv1.state.events)

    # Phase 2: reload the exact persisted conversation and continue until
    # condensation fires and the post-condensation call succeeds.
    llm_phase2 = _PrefixBindingAnthropicLLM(
        model="anthropic/claude-opus-5-5",
        tool_turns=4,
    )
    agent2 = Agent(
        llm=llm_phase2,
        tools=[Tool(name="echo_tool_7457")],
        condenser=LLMSummarizingCondenser(
            llm=_StaticSummaryLLM(),
            max_size=10,
            keep_first=2,
        ),
        system_prompt_kwargs={"cli_mode": True},
    )
    conv2 = Conversation(
        agent=agent2,
        workspace=str(workspace_dir),
        persistence_dir=str(persistence_dir),
        conversation_id=conv_id,
    )
    conv2.send_message("Continue with more steps.")
    conv2.run()

    events = list(conv2.state.events)
    assert not any(isinstance(e, ConversationErrorEvent) for e in events)
    assert conv2.state.execution_status == ConversationExecutionStatus.FINISHED
    assert any(isinstance(e, Condensation) for e in events)


def _make_action(
    event_id: str,
    call_id: str,
    thinking_blocks: list[ThinkingBlock | RedactedThinkingBlock] | None = None,
) -> ActionEvent:
    return ActionEvent(
        id=event_id,
        thought=[TextContent(text=f"thought {event_id}")],
        action=_ThinkingBindingEchoAction(value=event_id),
        tool_name="echo_tool_7457",
        tool_call_id=call_id,
        tool_call=MessageToolCall(
            id=call_id,
            name="echo_tool_7457",
            arguments=json.dumps({"value": event_id}),
            origin="completion",
        ),
        llm_response_id=f"resp_{event_id}",
        thinking_blocks=thinking_blocks or [],
    )


def _make_obs(event_id: str, action_id: str, call_id: str) -> ObservationEvent:
    return ObservationEvent(
        id=event_id,
        observation=_ThinkingBindingEchoObservation.from_text(f"obs {event_id}"),
        action_id=action_id,
        tool_name="echo_tool_7457",
        tool_call_id=call_id,
    )


def test_keep_first_preserves_prefix_thinking_and_strips_tail_only() -> None:
    """Events before the condensation edit point keep their valid thinking blocks;
    kept-tail events after the edit point drop both thinking and redacted blocks.
    """
    sys_evt = SystemPromptEvent(
        id="sys",
        system_prompt=TextContent(text="system"),
        tools=[],
    )
    user_evt = MessageEvent(
        id="u0",
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="start")]),
    )
    a1 = _make_action("a1", "c1", [ThinkingBlock(thinking="prefix", signature="sig1")])
    o1 = _make_obs("o1", "a1", "c1")
    a2 = _make_action(
        "a2", "c2", [ThinkingBlock(thinking="forgotten", signature="sig2")]
    )
    o2 = _make_obs("o2", "a2", "c2")
    a3 = _make_action(
        "a3",
        "c3",
        [
            ThinkingBlock(thinking="tail", signature="sig3"),
            RedactedThinkingBlock(data="redacted_sig3"),
        ],
    )
    o3 = _make_obs("o3", "a3", "c3")
    agent_msg = MessageEvent(
        id="m_tail",
        source="agent",
        llm_message=Message(
            role="assistant",
            content=[TextContent(text="tail reply")],
            thinking_blocks=[ThinkingBlock(thinking="msg tail", signature="sig_m")],
        ),
    )
    user_follow = MessageEvent(
        id="u1",
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="next")]),
    )
    cond = Condensation(
        id="cond1",
        forgotten_event_ids={"a2", "o2"},
        summary="Summarized a2/o2.",
        summary_offset=4,
        llm_response_id="sum1",
    )
    a_after = _make_action(
        "a4", "c4", [ThinkingBlock(thinking="fresh after cond", signature="sig4")]
    )
    o_after = _make_obs("o4", "a4", "c4")

    view = View.from_events(
        [
            sys_evt,
            user_evt,
            a1,
            o1,
            a2,
            o2,
            a3,
            o3,
            agent_msg,
            user_follow,
            cond,
            a_after,
            o_after,
        ]
    )

    adaptive_llm = LLM(model="anthropic/claude-opus-5-5", usage_id="adaptive")
    messages = prepare_llm_messages(view, llm=adaptive_llm)

    # First message remains system (system-first invariant).
    assert messages[0].role == "system"
    # Transient invalidation marker never alters Message serialization or equality.
    tail_action_msg = [m for m in messages if m.role == "assistant"][1]
    assert tail_action_msg == Message.model_validate(tail_action_msg.model_dump())
    assert "_prefix_modified_thinking" not in tail_action_msg.model_dump()

    formatted = adaptive_llm.format_messages_for_llm(messages)
    assert formatted[0]["role"] == "system"
    assistant_msgs = [m for m in formatted if m["role"] == "assistant"]
    assert len(assistant_msgs) == 4
    # Prefix action a1 (before summary_offset=4) keeps its valid thinking block.
    assert len(assistant_msgs[0].get("thinking_blocks", [])) == 1
    assert assistant_msgs[0]["thinking_blocks"][0]["signature"] == "sig1"
    # Tail action a3 and tail assistant message m_tail drop stale thinking blocks.
    assert "thinking_blocks" not in assistant_msgs[1]
    assert "thinking_blocks" not in assistant_msgs[2]
    # Fresh action a4 generated AFTER condensation keeps its new thinking block.
    assert len(assistant_msgs[3].get("thinking_blocks", [])) == 1
    assert assistant_msgs[3]["thinking_blocks"][0]["signature"] == "sig4"

    # Original view events and prepared Message objects remain immutable and untouched.
    assert len(a3.thinking_blocks) == 2
    assert len(agent_msg.thinking_blocks) == 1
    assert len(tail_action_msg.thinking_blocks) == 2


@pytest.mark.asyncio
async def test_aprepare_llm_messages_matches_sync_stripping_and_preserves_manual_models(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Async preparation strips for adaptive models and keeps manual models intact."""
    sys_evt = SystemPromptEvent(
        id="sys",
        system_prompt=TextContent(text="system"),
        tools=[],
    )
    user_evt = MessageEvent(
        id="u0",
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="start")]),
    )
    a1 = _make_action("a1", "c1", [ThinkingBlock(thinking="drop me", signature="sig1")])
    o1 = _make_obs("o1", "a1", "c1")
    a2 = _make_action(
        "a2", "c2", [ThinkingBlock(thinking="kept tail", signature="sig2")]
    )
    o2 = _make_obs("o2", "a2", "c2")
    cond = Condensation(
        id="cond1",
        forgotten_event_ids={"a1", "o1"},
        summary="Summary of a1/o1.",
        summary_offset=2,
        llm_response_id="sum1",
    )

    uncondensed_view = View.from_events([sys_evt, user_evt, a1, o1, a2, o2])
    condensed_view = View.from_events([sys_evt, user_evt, a1, o1, a2, o2, cond])

    adaptive_llm = LLM(model="anthropic/claude-opus-5-5", usage_id="adaptive")
    manual_llm = LLM(model="anthropic/claude-sonnet-4-6", usage_id="manual")

    # Uncondensed run on adaptive model: thinking blocks untouched, no warning logged.
    with caplog.at_level(logging.WARNING, logger="openhands.sdk.llm.llm"):
        uncondensed_msgs = await aprepare_llm_messages(
            uncondensed_view, llm=adaptive_llm
        )
        assert isinstance(uncondensed_msgs, list)
        uncondensed_formatted = await adaptive_llm.aformat_messages_for_llm(
            uncondensed_msgs
        )
    assert all(
        len(m.get("thinking_blocks", [])) == 1
        for m in uncondensed_formatted
        if m["role"] == "assistant"
    )
    assert caplog.records == []

    # Manual-thinking model (Claude Sonnet 4.6) after condensation: untouched.
    with caplog.at_level(logging.WARNING, logger="openhands.sdk.llm.llm"):
        manual_msgs = await aprepare_llm_messages(condensed_view, llm=manual_llm)
        assert isinstance(manual_msgs, list)
        manual_formatted = await manual_llm.aformat_messages_for_llm(manual_msgs)
    manual_asst = [m for m in manual_formatted if m["role"] == "assistant"]
    assert len(manual_asst) == 1
    assert len(manual_asst[0].get("thinking_blocks", [])) == 1
    assert caplog.records == []

    # Adaptive-thinking model after condensation: stale tail thinking block stripped
    # and logged visibly.
    with caplog.at_level(logging.WARNING, logger="openhands.sdk.llm.llm"):
        adaptive_msgs = await aprepare_llm_messages(condensed_view, llm=adaptive_llm)
        assert isinstance(adaptive_msgs, list)
        adaptive_formatted = await adaptive_llm.aformat_messages_for_llm(adaptive_msgs)
    adaptive_asst = [m for m in adaptive_formatted if m["role"] == "assistant"]
    assert len(adaptive_asst) == 1
    assert "thinking_blocks" not in adaptive_asst[0]
    assert len(caplog.records) == 1
    assert "thinking block" in caplog.records[0].getMessage().lower()


def test_parallel_action_batch_and_enforced_snapshot_strip_stale_thinking_blocks(
    tmp_path: Path,
) -> None:
    """Parallel action batches in the kept tail and ask_agent() snapshots drop stale
    thinking blocks on prefix-bound models.
    """
    sys_evt = SystemPromptEvent(
        id="sys",
        system_prompt=TextContent(text="system"),
        tools=[],
    )
    user_evt = MessageEvent(
        id="u0",
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="start")]),
    )
    a1 = _make_action("a1", "c1", [ThinkingBlock(thinking="forgotten", signature="s1")])
    o1 = _make_obs("o1", "a1", "c1")
    # Parallel batch in the kept tail: shared thinking_blocks live on the first action.
    a2a = ActionEvent(
        id="a2a",
        thought=[TextContent(text="parallel batch")],
        action=_ThinkingBindingEchoAction(value="p1"),
        tool_name="echo_tool_7457",
        tool_call_id="c2a",
        tool_call=MessageToolCall(
            id="c2a",
            name="echo_tool_7457",
            arguments=json.dumps({"value": "p1"}),
            origin="completion",
        ),
        llm_response_id="resp_parallel",
        thinking_blocks=[ThinkingBlock(thinking="batch thinking", signature="s2")],
    )
    a2b = ActionEvent(
        id="a2b",
        thought=[],
        action=_ThinkingBindingEchoAction(value="p2"),
        tool_name="echo_tool_7457",
        tool_call_id="c2b",
        tool_call=MessageToolCall(
            id="c2b",
            name="echo_tool_7457",
            arguments=json.dumps({"value": "p2"}),
            origin="completion",
        ),
        llm_response_id="resp_parallel",
        thinking_blocks=[],
    )
    o2a = _make_obs("o2a", "a2a", "c2a")
    o2b = _make_obs("o2b", "a2b", "c2b")
    cond = Condensation(
        id="cond1",
        forgotten_event_ids={"a1", "o1"},
        summary="Summarized a1/o1.",
        summary_offset=2,
        llm_response_id="sum1",
    )

    view = View.from_events([sys_evt, user_evt, a1, o1, a2a, a2b, o2a, o2b, cond])
    adaptive_llm = LLM(model="anthropic/claude-opus-5-5", usage_id="adaptive")
    messages = prepare_llm_messages(view, llm=adaptive_llm)

    formatted = adaptive_llm.format_messages_for_llm(messages)
    asst_msgs = [m for m in formatted if m["role"] == "assistant"]
    assert len(asst_msgs) == 1
    assert len(asst_msgs[0]["tool_calls"]) == 2
    assert "thinking_blocks" not in asst_msgs[0]

    # Verify ask_agent() after condensation also succeeds against the prefix-binding
    # validator because enforced_view_snapshot preserves prefix_modified_event_ids.
    agent_llm = _PrefixBindingAnthropicLLM(
        model="anthropic/claude-opus-5-5",
        tool_turns=6,
    )
    agent = Agent(
        llm=agent_llm,
        tools=[Tool(name="echo_tool_7457")],
        condenser=LLMSummarizingCondenser(
            llm=_StaticSummaryLLM(),
            max_size=10,
            keep_first=2,
        ),
        system_prompt_kwargs={"cli_mode": True},
    )
    conversation = Conversation(agent=agent, workspace=str(tmp_path))
    conversation.send_message("Run 6 steps.")
    conversation.run()
    assert any(isinstance(e, Condensation) for e in conversation.state.events)

    snapshot = conversation.state.enforced_view_snapshot()
    assert snapshot.prefix_modified_event_ids == (
        conversation.state.view.prefix_modified_event_ids
    )
    answer = conversation.ask_agent("What did you just do?")
    assert answer == "All steps completed."


def test_router_llm_resolves_adaptive_routes_and_logs_real_model_name(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """RouterLLM strips per selected route and logs its real model name."""
    sys_evt = SystemPromptEvent(
        id="sys",
        system_prompt=TextContent(text="system"),
        tools=[],
    )
    user_evt = MessageEvent(
        id="u0",
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="start")]),
    )
    a1 = _make_action("a1", "c1", [ThinkingBlock(thinking="forgotten", signature="s1")])
    o1 = _make_obs("o1", "a1", "c1")
    a2 = _make_action("a2", "c2", [ThinkingBlock(thinking="kept tail", signature="s2")])
    o2 = _make_obs("o2", "a2", "c2")
    cond = Condensation(
        id="cond1",
        forgotten_event_ids={"a1", "o1"},
        summary="Summary of a1/o1.",
        summary_offset=2,
        llm_response_id="sum1",
    )
    condensed_view = View.from_events([sys_evt, user_evt, a1, o1, a2, o2, cond])

    adaptive_route = LLM(
        model="anthropic/claude-opus-5-5",
        api_key=SecretStr("k"),
        usage_id="adaptive-route",
        num_retries=0,
    )
    manual_route = LLM(
        model="anthropic/claude-sonnet-4-6",
        api_key=SecretStr("k"),
        usage_id="manual-route",
        num_retries=0,
    )
    non_anthropic_route = LLM(
        model="openai/gpt-5.5",
        api_key=SecretStr("k"),
        usage_id="openai-route",
        num_retries=0,
    )

    captured: list[dict[str, Any]] = []

    def fake_completion(**kwargs: Any) -> ModelResponse:
        captured.append(kwargs)
        return _make_raw_response(f"router_{len(captured)}")

    with patch("openhands.sdk.llm.llm.litellm_completion", side_effect=fake_completion):
        # 1. Default auto-routing router selecting the first (adaptive) route strips
        #    stale blocks and logs the adaptive route model name (not "base_router").
        auto_router = RouterLLM(
            llms_for_routing={
                "primary": adaptive_route,
                "secondary": manual_route,
            }
        )
        auto_msgs = prepare_llm_messages(condensed_view, llm=auto_router)
        with caplog.at_level(logging.WARNING, logger="openhands.sdk.llm.llm"):
            auto_router.completion(auto_msgs)
        auto_asst = [m for m in captured[-1]["messages"] if m["role"] == "assistant"]
        assert len(auto_asst) == 1
        assert "thinking_blocks" not in auto_asst[0]
        assert len(caplog.records) == 1
        assert "anthropic/claude-opus-5-5" in caplog.records[0].getMessage()
        assert "base_router" not in caplog.records[0].getMessage()

        # 2. Manual mode pinned to the adaptive route strips stale blocks and logs it.
        caplog.clear()
        manual_adaptive_router = auto_router.with_manual_route("primary")
        pinned_adaptive_msgs = prepare_llm_messages(
            condensed_view, llm=manual_adaptive_router
        )
        with caplog.at_level(logging.WARNING, logger="openhands.sdk.llm.llm"):
            manual_adaptive_router.completion(pinned_adaptive_msgs)
        pinned_adaptive_asst = [
            m for m in captured[-1]["messages"] if m["role"] == "assistant"
        ]
        assert len(pinned_adaptive_asst) == 1
        assert "thinking_blocks" not in pinned_adaptive_asst[0]
        assert len(caplog.records) == 1
        assert "anthropic/claude-opus-5-5" in caplog.records[0].getMessage()

        # 3. Manual mode pinned to a manual-thinking route preserves thinking blocks.
        caplog.clear()
        manual_non_adaptive_router = auto_router.with_manual_route("secondary")
        pinned_manual_msgs = prepare_llm_messages(
            condensed_view, llm=manual_non_adaptive_router
        )
        with caplog.at_level(logging.WARNING, logger="openhands.sdk.llm.llm"):
            manual_non_adaptive_router.completion(pinned_manual_msgs)
        pinned_manual_asst = [
            m for m in captured[-1]["messages"] if m["role"] == "assistant"
        ]
        assert len(pinned_manual_asst) == 1
        assert len(pinned_manual_asst[0].get("thinking_blocks", [])) == 1
        assert caplog.records == []

        # 4. Auto-routing router with only non-adaptive routes keeps thinking blocks.
        caplog.clear()
        non_adaptive_router = RouterLLM(
            llms_for_routing={
                "sonnet": manual_route,
                "gpt": non_anthropic_route,
            }
        )
        non_adaptive_msgs = prepare_llm_messages(
            condensed_view, llm=non_adaptive_router
        )
        with caplog.at_level(logging.WARNING, logger="openhands.sdk.llm.llm"):
            non_adaptive_router.completion(non_adaptive_msgs)
        non_adaptive_asst = [
            m for m in captured[-1]["messages"] if m["role"] == "assistant"
        ]
        assert len(non_adaptive_asst) == 1
        assert len(non_adaptive_asst[0].get("thinking_blocks", [])) == 1
        assert caplog.records == []


class _SelectableRouterLLM(RouterLLM):
    """Test auto-routing RouterLLM whose chosen route can be toggled per call."""

    router_name: str = "selectable_test_router"
    _next_route: str = PrivateAttr(default="sonnet")

    def select_llm(self, messages: list[Message]) -> str:  # noqa: ARG002
        return self._next_route


class _MiddleCuttingCondenser(CondenserBase):
    """Custom condenser returning a fresh View with middle events cut out."""

    cut_start: int = 4
    cut_end: int = 6

    def condense(self, view: View, agent_llm: LLM | None = None) -> View | Condensation:  # noqa: ARG002
        return View(events=view.events[: self.cut_start] + view.events[self.cut_end :])


def _make_keep_first_condensed_view() -> View:
    """Build a condensed view with a kept prefix turn (a1), forgotten middle (a2/o2),
    and kept tail tool-use turn (a3/o3).
    """
    sys_evt = SystemPromptEvent(
        id="sys",
        system_prompt=TextContent(text="system"),
        tools=[],
    )
    user_evt = MessageEvent(
        id="u0",
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="start")]),
    )
    a1 = _make_action("a1", "c1", [ThinkingBlock(thinking="prefix", signature="sig1")])
    o1 = _make_obs("o1", "a1", "c1")
    a2 = _make_action(
        "a2", "c2", [ThinkingBlock(thinking="forgotten", signature="sig2")]
    )
    o2 = _make_obs("o2", "a2", "c2")
    a3 = _make_action(
        "a3",
        "c3",
        [
            ThinkingBlock(thinking="tail", signature="sig3"),
            RedactedThinkingBlock(data="redacted_sig3"),
        ],
    )
    o3 = _make_obs("o3", "a3", "c3")
    cond = Condensation(
        id="cond1",
        forgotten_event_ids={"a2", "o2"},
        summary="Summarized a2/o2.",
        summary_offset=4,
        llm_response_id="sum1",
    )
    return View.from_events([sys_evt, user_evt, a1, o1, a2, o2, a3, o3, cond])


@pytest.mark.asyncio
async def test_mixed_auto_router_strips_only_when_adaptive_route_is_selected(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Mixed Opus 5.5 + Sonnet 4.6 auto RouterLLM decides per selected route."""
    condensed_view = _make_keep_first_condensed_view()

    opus_route = LLM(
        model="anthropic/claude-opus-5-5",
        api_key=SecretStr("k"),
        usage_id="opus-route",
        num_retries=0,
    )
    sonnet_route = LLM(
        model="anthropic/claude-sonnet-4-6",
        api_key=SecretStr("k"),
        usage_id="sonnet-route",
        extended_thinking_budget=200_000,
        num_retries=0,
    )
    router = _SelectableRouterLLM(
        llms_for_routing={"opus": opus_route, "sonnet": sonnet_route}
    )

    captured: list[dict[str, Any]] = []

    def fake_completion(**kwargs: Any) -> ModelResponse:
        captured.append(kwargs)
        return _make_raw_response(f"resp_{len(captured)}")

    async def fake_acompletion(**kwargs: Any) -> ModelResponse:
        captured.append(kwargs)
        return _make_raw_response(f"aresp_{len(captured)}")

    with (
        patch("openhands.sdk.llm.llm.litellm_completion", side_effect=fake_completion),
        patch(
            "openhands.sdk.llm.llm.litellm_acompletion",
            new=AsyncMock(side_effect=fake_acompletion),
        ),
    ):
        # 1. Route to manual Sonnet 4.6: thinking param is enabled AND the kept-tail
        #    tool_use assistant turn keeps its thinking blocks (no 400).
        router._next_route = "sonnet"
        messages = prepare_llm_messages(condensed_view, llm=router)
        with caplog.at_level(logging.WARNING, logger="openhands.sdk.llm.llm"):
            router.completion(messages)

        assert len(captured) == 1
        assert captured[0].get("thinking", {}).get("type") == "enabled"
        sonnet_asst = [m for m in captured[0]["messages"] if m["role"] == "assistant"]
        assert len(sonnet_asst) == 2
        assert len(sonnet_asst[0].get("thinking_blocks", [])) == 1
        assert len(sonnet_asst[1].get("thinking_blocks", [])) == 2
        assert caplog.records == []

        # 2. Route to adaptive Opus 5.5 (sync): prefix keeps its valid thinking block,
        #    kept-tail drops its stale thinking blocks, and Opus model name is logged.
        caplog.clear()
        router._next_route = "opus"
        with caplog.at_level(logging.WARNING, logger="openhands.sdk.llm.llm"):
            router.completion(messages)

        assert len(captured) == 2
        opus_asst = [m for m in captured[1]["messages"] if m["role"] == "assistant"]
        assert len(opus_asst) == 2
        assert len(opus_asst[0].get("thinking_blocks", [])) == 1
        assert "thinking_blocks" not in opus_asst[1]
        assert len(caplog.records) == 1
        assert "anthropic/claude-opus-5-5" in caplog.records[0].getMessage()

        # 3. Async agenerate/acompletion: same per-selected-route behavior.
        caplog.clear()
        router._next_route = "sonnet"
        async_messages = await aprepare_llm_messages(condensed_view, llm=router)
        assert isinstance(async_messages, list)
        await router.acompletion(async_messages)
        sonnet_async_asst = [
            m for m in captured[2]["messages"] if m["role"] == "assistant"
        ]
        assert len(sonnet_async_asst[1].get("thinking_blocks", [])) == 2

        router._next_route = "opus"
        await router.acompletion(async_messages)
        opus_async_asst = [
            m for m in captured[3]["messages"] if m["role"] == "assistant"
        ]
        assert "thinking_blocks" not in opus_async_asst[1]


@pytest.mark.asyncio
async def test_fallback_strategy_adapts_thinking_stripping_per_target_model(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fallback LLMs apply their own thinking_mode rules in both directions."""
    condensed_view = _make_keep_first_condensed_view()

    # Case A: Manual Sonnet 4.6 primary fails transiently -> adaptive Opus 5.5 fallback
    # must strip the invalidated kept-tail thinking blocks before calling Opus.
    opus_fallback = LLM(
        model="anthropic/claude-opus-5-5",
        api_key=SecretStr("k"),
        usage_id="opus-fb",
        num_retries=0,
    )
    sonnet_strategy = FallbackStrategy(fallback_llms=["opus-fallback"])
    sonnet_strategy._resolved = {None: [opus_fallback]}
    sonnet_primary = LLM(
        model="anthropic/claude-sonnet-4-6",
        api_key=SecretStr("k"),
        usage_id="sonnet-primary",
        extended_thinking_budget=200_000,
        num_retries=0,
        fallback_strategy=sonnet_strategy,
    )

    captured_a: list[dict[str, Any]] = []

    def side_effect_a(**kwargs: Any) -> ModelResponse:
        captured_a.append(kwargs)
        if "sonnet" in kwargs["model"]:
            raise APIConnectionError(
                message="transient failure",
                llm_provider="anthropic",
                model=kwargs["model"],
            )
        return _make_raw_response("fb_opus_ok")

    messages_a = prepare_llm_messages(condensed_view, llm=sonnet_primary)
    with (
        patch("openhands.sdk.llm.llm.litellm_completion", side_effect=side_effect_a),
        caplog.at_level(logging.WARNING, logger="openhands.sdk.llm.llm"),
    ):
        sonnet_primary.completion(messages_a)

    assert len(captured_a) == 2
    primary_asst = [m for m in captured_a[0]["messages"] if m["role"] == "assistant"]
    fallback_asst = [m for m in captured_a[1]["messages"] if m["role"] == "assistant"]
    # Primary Sonnet 4.6 kept its tail thinking blocks.
    assert len(primary_asst[0].get("thinking_blocks", [])) == 1
    assert len(primary_asst[1].get("thinking_blocks", [])) == 2
    # Fallback Opus 5.5 kept valid prefix block and stripped invalidated tail blocks.
    assert len(fallback_asst[0].get("thinking_blocks", [])) == 1
    assert "thinking_blocks" not in fallback_asst[1]
    assert any(
        "anthropic/claude-opus-5-5" in r.getMessage()
        and "thinking block" in r.getMessage().lower()
        for r in caplog.records
    )

    # Case A (async): acompletion on Sonnet 4.6 failing -> Opus 5.5 fallback.
    captured_async: list[dict[str, Any]] = []

    async def async_primary_fail(**kwargs: Any) -> ModelResponse:
        captured_async.append(kwargs)
        raise APIConnectionError(
            message="transient async failure",
            llm_provider="anthropic",
            model=kwargs["model"],
        )

    def sync_fallback_ok(**kwargs: Any) -> ModelResponse:
        captured_async.append(kwargs)
        return _make_raw_response("fb_opus_async_ok")

    messages_async = await aprepare_llm_messages(condensed_view, llm=sonnet_primary)
    assert isinstance(messages_async, list)
    with (
        patch(
            "openhands.sdk.llm.llm.litellm_acompletion",
            new=AsyncMock(side_effect=async_primary_fail),
        ),
        patch("openhands.sdk.llm.llm.litellm_completion", side_effect=sync_fallback_ok),
    ):
        await sonnet_primary.acompletion(messages_async)

    assert len(captured_async) == 2
    async_fb_asst = [
        m for m in captured_async[1]["messages"] if m["role"] == "assistant"
    ]
    assert len(async_fb_asst[0].get("thinking_blocks", [])) == 1
    assert "thinking_blocks" not in async_fb_asst[1]

    # Case B: Adaptive Opus 5.5 primary fails transiently -> manual Sonnet 4.6 fallback
    # must still receive the kept-tail thinking blocks intact (not mutated by Opus).
    sonnet_fallback = LLM(
        model="anthropic/claude-sonnet-4-6",
        api_key=SecretStr("k"),
        usage_id="sonnet-fb",
        extended_thinking_budget=200_000,
        num_retries=0,
    )
    opus_strategy = FallbackStrategy(fallback_llms=["sonnet-fallback"])
    opus_strategy._resolved = {None: [sonnet_fallback]}
    opus_primary = LLM(
        model="anthropic/claude-opus-5-5",
        api_key=SecretStr("k"),
        usage_id="opus-primary",
        num_retries=0,
        fallback_strategy=opus_strategy,
    )

    captured_b: list[dict[str, Any]] = []

    def side_effect_b(**kwargs: Any) -> ModelResponse:
        captured_b.append(kwargs)
        if "opus" in kwargs["model"]:
            raise APIConnectionError(
                message="transient opus failure",
                llm_provider="anthropic",
                model=kwargs["model"],
            )
        return _make_raw_response("fb_sonnet_ok")

    messages_b = prepare_llm_messages(condensed_view, llm=opus_primary)
    with patch("openhands.sdk.llm.llm.litellm_completion", side_effect=side_effect_b):
        opus_primary.completion(messages_b)

    assert len(captured_b) == 2
    opus_attempt_asst = [
        m for m in captured_b[0]["messages"] if m["role"] == "assistant"
    ]
    sonnet_fb_asst = [m for m in captured_b[1]["messages"] if m["role"] == "assistant"]
    # Primary Opus 5.5 stripped tail blocks on its own attempt.
    assert len(opus_attempt_asst[0].get("thinking_blocks", [])) == 1
    assert "thinking_blocks" not in opus_attempt_asst[1]
    # Fallback Sonnet 4.6 received thinking=enabled AND the kept-tail thinking blocks.
    assert captured_b[1].get("thinking", {}).get("type") == "enabled"
    assert len(sonnet_fb_asst[0].get("thinking_blocks", [])) == 1
    assert len(sonnet_fb_asst[1].get("thinking_blocks", [])) == 2


@pytest.mark.asyncio
async def test_custom_condenser_returning_fresh_view_strips_stale_tail_thinking() -> (
    None
):
    """Custom CondenserBase.condense returning a fresh View(events=...) still strips
    stale thinking blocks on events after the cut point for adaptive models.
    """
    sys_evt = SystemPromptEvent(
        id="sys",
        system_prompt=TextContent(text="system"),
        tools=[],
    )
    user_evt = MessageEvent(
        id="u0",
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="start")]),
    )
    a1 = _make_action("a1", "c1", [ThinkingBlock(thinking="prefix", signature="sig1")])
    o1 = _make_obs("o1", "a1", "c1")
    a2 = _make_action(
        "a2", "c2", [ThinkingBlock(thinking="cut middle", signature="sig2")]
    )
    o2 = _make_obs("o2", "a2", "c2")
    a3 = _make_action(
        "a3",
        "c3",
        [
            ThinkingBlock(thinking="tail after cut", signature="sig3"),
            RedactedThinkingBlock(data="redacted_sig3"),
        ],
    )
    o3 = _make_obs("o3", "a3", "c3")

    full_view = View.from_events([sys_evt, user_evt, a1, o1, a2, o2, a3, o3])
    assert full_view.prefix_modified_event_ids == set()

    condenser = _MiddleCuttingCondenser(cut_start=4, cut_end=6)
    adaptive_llm = LLM(model="anthropic/claude-opus-5-5", usage_id="adaptive")
    manual_llm = LLM(model="anthropic/claude-sonnet-4-6", usage_id="manual")

    # Sync path
    msgs_sync = prepare_llm_messages(full_view, condenser=condenser, llm=adaptive_llm)
    assert isinstance(msgs_sync, list)
    opus_formatted = adaptive_llm.format_messages_for_llm(msgs_sync)
    opus_asst = [m for m in opus_formatted if m["role"] == "assistant"]
    assert len(opus_asst) == 2
    # a1 before cut keeps its valid thinking block; a3 after cut drops stale blocks.
    assert len(opus_asst[0].get("thinking_blocks", [])) == 1
    assert "thinking_blocks" not in opus_asst[1]

    # Manual model keeps both thinking blocks on the exact same messages.
    sonnet_formatted = manual_llm.format_messages_for_llm(msgs_sync)
    sonnet_asst = [m for m in sonnet_formatted if m["role"] == "assistant"]
    assert len(sonnet_asst[0].get("thinking_blocks", [])) == 1
    assert len(sonnet_asst[1].get("thinking_blocks", [])) == 2

    # Async path matches sync path.
    msgs_async = await aprepare_llm_messages(
        full_view, condenser=condenser, llm=adaptive_llm
    )
    assert isinstance(msgs_async, list)
    opus_async_formatted = await adaptive_llm.aformat_messages_for_llm(msgs_async)
    opus_async_asst = [m for m in opus_async_formatted if m["role"] == "assistant"]
    assert len(opus_async_asst[0].get("thinking_blocks", [])) == 1
    assert "thinking_blocks" not in opus_async_asst[1]

    # Front-slicing custom condenser (e.g. View(events=view.events[k:])) invalidates
    # all surviving events after the dropped leading prefix.
    front_slicer = _MiddleCuttingCondenser(cut_start=0, cut_end=2)
    front_msgs = prepare_llm_messages(
        full_view, condenser=front_slicer, llm=adaptive_llm
    )
    assert isinstance(front_msgs, list)
    front_asst = [
        m
        for m in adaptive_llm.format_messages_for_llm(front_msgs)
        if m["role"] == "assistant"
    ]
    assert len(front_asst) == 3
    assert all("thinking_blocks" not in m for m in front_asst)

    # Fresh View copy preserving identical events retains prior view invalidations.
    passthrough = _MiddleCuttingCondenser(cut_start=0, cut_end=0)
    prior_condensed = _make_keep_first_condensed_view()
    passthrough_msgs = prepare_llm_messages(
        prior_condensed, condenser=passthrough, llm=adaptive_llm
    )
    assert isinstance(passthrough_msgs, list)
    passthrough_asst = [
        m
        for m in adaptive_llm.format_messages_for_llm(passthrough_msgs)
        if m["role"] == "assistant"
    ]
    assert len(passthrough_asst[0].get("thinking_blocks", [])) == 1
    assert "thinking_blocks" not in passthrough_asst[1]
