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

import pytest
from litellm.types.utils import Choices, Message as LiteLLMMessage, ModelResponse
from pydantic import Field, PrivateAttr

from openhands.sdk.agent import Agent
from openhands.sdk.agent.utils import aprepare_llm_messages, prepare_llm_messages
from openhands.sdk.context.condenser import LLMSummarizingCondenser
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
    LLMResponse,
    Message,
    MessageToolCall,
    MetricsSnapshot,
    ModelRuntimeMetadata,
    RedactedThinkingBlock,
    RouterLLM,
    TextContent,
    ThinkingBlock,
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

    with caplog.at_level(logging.WARNING, logger="openhands.sdk.agent.utils"):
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
    assistant_msgs = [m for m in messages if m.role == "assistant"]
    assert len(assistant_msgs) == 4
    # Prefix action a1 (before summary_offset=4) keeps its valid thinking block.
    assert len(assistant_msgs[0].thinking_blocks) == 1
    assert isinstance(assistant_msgs[0].thinking_blocks[0], ThinkingBlock)
    assert assistant_msgs[0].thinking_blocks[0].signature == "sig1"
    # Tail action a3 and tail assistant message m_tail drop stale thinking blocks.
    assert assistant_msgs[1].thinking_blocks == []
    assert assistant_msgs[2].thinking_blocks == []
    # Fresh action a4 generated AFTER condensation keeps its new thinking block.
    assert len(assistant_msgs[3].thinking_blocks) == 1
    assert isinstance(assistant_msgs[3].thinking_blocks[0], ThinkingBlock)
    assert assistant_msgs[3].thinking_blocks[0].signature == "sig4"

    # Original view events remain immutable and untouched.
    assert len(a3.thinking_blocks) == 2
    assert len(agent_msg.thinking_blocks) == 1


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
    with caplog.at_level(logging.WARNING, logger="openhands.sdk.agent.utils"):
        uncondensed_msgs = await aprepare_llm_messages(
            uncondensed_view, llm=adaptive_llm
        )
    assert isinstance(uncondensed_msgs, list)
    assert all(
        len(m.thinking_blocks) == 1 for m in uncondensed_msgs if m.role == "assistant"
    )
    assert caplog.records == []

    # Manual-thinking model (Claude Sonnet 4.6) after condensation: untouched.
    with caplog.at_level(logging.WARNING, logger="openhands.sdk.agent.utils"):
        manual_msgs = await aprepare_llm_messages(condensed_view, llm=manual_llm)
    assert isinstance(manual_msgs, list)
    manual_asst = [m for m in manual_msgs if m.role == "assistant"]
    assert len(manual_asst) == 1
    assert len(manual_asst[0].thinking_blocks) == 1
    assert caplog.records == []

    # Adaptive-thinking model after condensation: stale tail thinking block stripped
    # and logged visibly.
    with caplog.at_level(logging.WARNING, logger="openhands.sdk.agent.utils"):
        adaptive_msgs = await aprepare_llm_messages(condensed_view, llm=adaptive_llm)
    assert isinstance(adaptive_msgs, list)
    adaptive_asst = [m for m in adaptive_msgs if m.role == "assistant"]
    assert len(adaptive_asst) == 1
    assert adaptive_asst[0].thinking_blocks == []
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

    asst_msgs = [m for m in messages if m.role == "assistant"]
    assert len(asst_msgs) == 1
    assert asst_msgs[0].tool_calls is not None
    assert len(asst_msgs[0].tool_calls) == 2
    assert asst_msgs[0].thinking_blocks == []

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
    """RouterLLM checks its underlying routes instead of its synthetic router model."""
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

    adaptive_route = LLM(model="anthropic/claude-opus-5-5", usage_id="adaptive-route")
    manual_route = LLM(model="anthropic/claude-sonnet-4-6", usage_id="manual-route")
    non_anthropic_route = LLM(model="openai/gpt-5.5", usage_id="openai-route")

    # 1. Auto-routing router containing an adaptive Anthropic route strips stale blocks
    #    and logs the adaptive route model name (not "base_router").
    auto_router = RouterLLM(
        llms_for_routing={
            "primary": adaptive_route,
            "secondary": manual_route,
        }
    )
    with caplog.at_level(logging.WARNING, logger="openhands.sdk.agent.utils"):
        auto_msgs = prepare_llm_messages(condensed_view, llm=auto_router)
    auto_asst = [m for m in auto_msgs if m.role == "assistant"]
    assert len(auto_asst) == 1
    assert auto_asst[0].thinking_blocks == []
    assert len(caplog.records) == 1
    assert "anthropic/claude-opus-5-5" in caplog.records[0].getMessage()
    assert "base_router" not in caplog.records[0].getMessage()

    # 2. Manual mode pinned to the adaptive route strips stale blocks and logs it.
    caplog.clear()
    manual_adaptive_router = auto_router.with_manual_route("primary")
    with caplog.at_level(logging.WARNING, logger="openhands.sdk.agent.utils"):
        pinned_adaptive_msgs = prepare_llm_messages(
            condensed_view, llm=manual_adaptive_router
        )
    pinned_adaptive_asst = [m for m in pinned_adaptive_msgs if m.role == "assistant"]
    assert len(pinned_adaptive_asst) == 1
    assert pinned_adaptive_asst[0].thinking_blocks == []
    assert len(caplog.records) == 1
    assert "anthropic/claude-opus-5-5" in caplog.records[0].getMessage()

    # 3. Manual mode pinned to a manual-thinking route preserves thinking blocks.
    caplog.clear()
    manual_non_adaptive_router = auto_router.with_manual_route("secondary")
    with caplog.at_level(logging.WARNING, logger="openhands.sdk.agent.utils"):
        pinned_manual_msgs = prepare_llm_messages(
            condensed_view, llm=manual_non_adaptive_router
        )
    pinned_manual_asst = [m for m in pinned_manual_msgs if m.role == "assistant"]
    assert len(pinned_manual_asst) == 1
    assert len(pinned_manual_asst[0].thinking_blocks) == 1
    assert caplog.records == []

    # 4. Auto-routing router with only non-adaptive routes preserves thinking blocks.
    caplog.clear()
    non_adaptive_router = RouterLLM(
        llms_for_routing={
            "sonnet": manual_route,
            "gpt": non_anthropic_route,
        }
    )
    with caplog.at_level(logging.WARNING, logger="openhands.sdk.agent.utils"):
        non_adaptive_msgs = prepare_llm_messages(
            condensed_view, llm=non_adaptive_router
        )
    non_adaptive_asst = [m for m in non_adaptive_msgs if m.role == "assistant"]
    assert len(non_adaptive_asst) == 1
    assert len(non_adaptive_asst[0].thinking_blocks) == 1
    assert caplog.records == []
