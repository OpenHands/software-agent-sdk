"""Classify LLM responses and dispatch to type-specific handlers.

Contains:
  - ``LLMResponseType`` — enum for response classification.
  - ``classify_response`` — pure classifier function (no side effects).
  - ``ResponseDispatchMixin`` — handler methods mixed into ``Agent``.
"""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING, Any

from openhands.sdk.agent.stream_context import StreamContext
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import MessageEvent
from openhands.sdk.llm import (
    LLMResponse,
    Message,
    RedactedThinkingBlock,
    TextContent,
    ThinkingBlock,
)
from openhands.sdk.logger import get_logger


if TYPE_CHECKING:
    from openhands.sdk.conversation import (
        ConversationCallbackType,
        ConversationState,
        LocalConversation,
    )
    from openhands.sdk.critic.base import CriticBase, CriticResult
    from openhands.sdk.event import ActionEvent
    from openhands.sdk.llm import MessageToolCall, ReasoningItemModel
    from openhands.sdk.llm.chat_replay import ChatReplay
    from openhands.sdk.security.analyzer import SecurityAnalyzerBase

logger = get_logger(__name__)

# Maximum consecutive output-token-limit continuations before stopping
# (3rd consecutive truncated response transitions to FINISHED).
_MAX_OUTPUT_LIMIT_CONTINUATIONS = 2


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


class LLMResponseType(StrEnum):
    """Mutually exclusive classification of an LLM response."""

    TOOL_CALLS = "tool_calls"
    CONTENT = "content"
    REASONING_ONLY = "reasoning_only"
    EMPTY = "empty"


def classify_response(message: Message) -> LLMResponseType:
    """Classify an LLM response message into exactly one type.

    Decision priority (first match wins):
      1. TOOL_CALLS  — message contains tool calls
      2. CONTENT     — message contains non-blank TextContent
      3. REASONING_ONLY — message has reasoning but no visible content
      4. EMPTY       — nothing useful

    This function is pure: no side effects, no logging, no mutation.
    """
    if message.tool_calls:
        return LLMResponseType.TOOL_CALLS

    if any(isinstance(c, TextContent) and c.text.strip() for c in message.content):
        return LLMResponseType.CONTENT

    if (
        message.responses_reasoning_item is not None
        or (
            message.chat_replay is not None
            and bool(message.chat_replay.reasoning_details)
        )
        or message.reasoning_content is not None
        or message.thinking_blocks
    ):
        return LLMResponseType.REASONING_ONLY

    return LLMResponseType.EMPTY


# ---------------------------------------------------------------------------
# Dispatch mixin
# ---------------------------------------------------------------------------


class ResponseDispatchMixin:
    """Handler methods for each ``LLMResponseType``. Mixed into ``Agent``.

    Expects the host class (``Agent``) to provide the members declared in the
    ``TYPE_CHECKING`` block below.
    """

    # Declared for pyright — the actual implementations live on Agent.
    if TYPE_CHECKING:
        critic: CriticBase | None
        _consecutive_truncations: int

        def _get_action_event(
            self,
            tool_call: MessageToolCall,
            conversation: LocalConversation,
            llm_response_id: str,
            on_event: ConversationCallbackType,
            security_analyzer: SecurityAnalyzerBase | None = None,
            thought: list[TextContent] | None = None,
            chat_replay: ChatReplay | None = None,
            reasoning_content: str | None = None,
            thinking_blocks: (
                list[ThinkingBlock | RedactedThinkingBlock] | None
            ) = None,
            responses_reasoning_item: ReasoningItemModel | None = None,
            stream: StreamContext | None = None,
        ) -> ActionEvent | None: ...

        def _execute_actions(
            self,
            conversation: LocalConversation,
            action_events: list[ActionEvent],
            on_event: ConversationCallbackType,
        ) -> None: ...

        async def _aexecute_actions(
            self,
            conversation: LocalConversation,
            action_events: list[ActionEvent],
            on_event: ConversationCallbackType,
        ) -> None: ...

        def _requires_user_confirmation(
            self,
            state: ConversationState,
            action_events: list[ActionEvent],
            on_event: ConversationCallbackType | None = None,
        ) -> bool: ...

        async def _arequires_user_confirmation(
            self,
            conversation: LocalConversation,
            state: ConversationState,
            action_events: list[ActionEvent],
            on_event: ConversationCallbackType,
        ) -> bool: ...

        def _maybe_emit_vllm_tokens(
            self,
            llm_response: LLMResponse,
            on_event: ConversationCallbackType,
        ) -> None: ...

        def _evaluate_with_critic(
            self,
            conversation: LocalConversation,
            event: ActionEvent | MessageEvent,
        ) -> CriticResult | None: ...

    def _handle_tool_calls(
        self,
        message: Message,
        llm_response: LLMResponse,
        conversation: LocalConversation,
        state: ConversationState,
        on_event: ConversationCallbackType,
        stream: StreamContext | None = None,
    ) -> None:
        """Handle LLM response containing tool calls."""
        if llm_response.is_truncated:
            self._consecutive_truncations += 1
        else:
            self._consecutive_truncations = 0
        if not all(isinstance(c, TextContent) for c in message.content):
            logger.warning(
                "LLM returned tool calls but message content is not all "
                "TextContent - ignoring non-text content"
            )

        thought_content = [c for c in message.content if isinstance(c, TextContent)]

        action_events: list[ActionEvent] = []
        assert message.tool_calls, "classify_response guarantees tool_calls"
        for i, tool_call in enumerate(message.tool_calls):
            action_event = self._get_action_event(
                tool_call.model_copy(update={"attempt_id": llm_response.attempt_id}),
                conversation=conversation,
                llm_response_id=llm_response.id,
                on_event=on_event,
                security_analyzer=state.security_analyzer,
                thought=thought_content if i == 0 else [],
                chat_replay=message.chat_replay if i == 0 else None,
                reasoning_content=(message.reasoning_content if i == 0 else None),
                thinking_blocks=(list(message.thinking_blocks) if i == 0 else []),
                responses_reasoning_item=(
                    message.responses_reasoning_item if i == 0 else None
                ),
                # The streamed text is this action's thought, so the first
                # action event is what retires the slot.
                stream=stream if i == 0 else None,
            )
            if action_event is None:
                continue
            action_events.append(action_event)

        if self._requires_user_confirmation(state, action_events, on_event):
            return

        if action_events:
            self._execute_actions(conversation, action_events, on_event)

        self._maybe_emit_vllm_tokens(llm_response, on_event)

    async def _ahandle_tool_calls(
        self,
        message: Message,
        llm_response: LLMResponse,
        conversation: LocalConversation,
        state: ConversationState,
        on_event: ConversationCallbackType,
        stream: StreamContext | None = None,
    ) -> None:
        """Async variant of :meth:`_handle_tool_calls`.

        Delegates tool execution to :meth:`_aexecute_actions` so each
        tool call runs in its own thread and multiple calls are scheduled
        concurrently via :func:`asyncio.gather`.
        """
        if llm_response.is_truncated:
            self._consecutive_truncations += 1
        else:
            self._consecutive_truncations = 0
        if not all(isinstance(c, TextContent) for c in message.content):
            logger.warning(
                "LLM returned tool calls but message content is not all "
                "TextContent - ignoring non-text content"
            )

        thought_content = [c for c in message.content if isinstance(c, TextContent)]

        action_events: list[ActionEvent] = []
        assert message.tool_calls, "classify_response guarantees tool_calls"
        for i, tool_call in enumerate(message.tool_calls):
            action_event = self._get_action_event(
                tool_call.model_copy(update={"attempt_id": llm_response.attempt_id}),
                conversation=conversation,
                llm_response_id=llm_response.id,
                on_event=on_event,
                security_analyzer=state.security_analyzer,
                thought=thought_content if i == 0 else [],
                chat_replay=message.chat_replay if i == 0 else None,
                reasoning_content=(message.reasoning_content if i == 0 else None),
                thinking_blocks=(list(message.thinking_blocks) if i == 0 else []),
                responses_reasoning_item=(
                    message.responses_reasoning_item if i == 0 else None
                ),
                # The streamed text is this action's thought, so the first
                # action event is what retires the slot.
                stream=stream if i == 0 else None,
            )
            if action_event is None:
                continue
            action_events.append(action_event)

        if await self._arequires_user_confirmation(
            conversation, state, action_events, on_event
        ):
            return

        if action_events:
            await self._aexecute_actions(conversation, action_events, on_event)

        self._maybe_emit_vllm_tokens(llm_response, on_event)

    def _handle_content_response(
        self,
        message: Message,
        llm_response: LLMResponse,
        conversation: LocalConversation,
        state: ConversationState,
        on_event: ConversationCallbackType,
        stream: StreamContext | None = None,
        *,
        mask_secrets: bool = True,
    ) -> None:
        """Emit text and finish unless the provider explicitly continues the turn."""
        self._emit_message_event(
            message,
            llm_response,
            conversation,
            on_event,
            stream,
            mask_secrets=mask_secrets,
        )
        self._maybe_emit_vllm_tokens(llm_response, on_event)
        if llm_response.continues_turn:
            self._consecutive_truncations = 0
            return
        if (
            llm_response.is_truncated
            and self._consecutive_truncations < _MAX_OUTPUT_LIMIT_CONTINUATIONS
        ):
            self._consecutive_truncations += 1
            logger.warning(
                "LLM response truncated by output token limit "
                "(finish_reason=%s, continuation %d/%d) - continuing agent loop",
                llm_response.finish_reason,
                self._consecutive_truncations,
                _MAX_OUTPUT_LIMIT_CONTINUATIONS,
            )
            self._send_output_limit_nudge(on_event)
            return
        self._consecutive_truncations = 0
        logger.debug("LLM produced a message response - awaits user input")
        state.transition(
            ConversationExecutionStatus.FINISHED, "agent replied with a message"
        )

    def _handle_no_content_response(
        self,
        message: Message,
        llm_response: LLMResponse,
        conversation: LocalConversation,
        state: ConversationState,
        on_event: ConversationCallbackType,
        stream: StreamContext | None = None,
        *,
        response_type: LLMResponseType,
        mask_secrets: bool = True,
    ) -> None:
        """Handle LLM response with no user-facing content.

        Covers both reasoning-only and empty responses. Emits the message
        event and sends corrective feedback so the model knows it must
        produce a tool call or user-facing content. Truncated responses are
        subject to the same bounded continuation cap as content responses.
        """
        if response_type is LLMResponseType.EMPTY:
            logger.warning("LLM produced empty response - continuing agent loop")
        self._emit_message_event(
            message,
            llm_response,
            conversation,
            on_event,
            stream,
            mask_secrets=mask_secrets,
        )
        self._maybe_emit_vllm_tokens(llm_response, on_event)
        if llm_response.is_truncated:
            if self._consecutive_truncations < _MAX_OUTPUT_LIMIT_CONTINUATIONS:
                self._consecutive_truncations += 1
                logger.warning(
                    "LLM no-content response truncated by output token limit "
                    "(finish_reason=%s, continuation %d/%d) - continuing agent loop",
                    llm_response.finish_reason,
                    self._consecutive_truncations,
                    _MAX_OUTPUT_LIMIT_CONTINUATIONS,
                )
                self._send_output_limit_nudge(on_event)
                return
            self._consecutive_truncations = 0
            logger.warning(
                "LLM no-content response hit output token limit after %d "
                "consecutive continuations - stopping agent loop",
                _MAX_OUTPUT_LIMIT_CONTINUATIONS,
            )
            state.transition(
                ConversationExecutionStatus.FINISHED,
                "agent hit output token limit repeatedly",
            )
            return
        self._consecutive_truncations = 0
        self._send_corrective_nudge(on_event)

    def _emit_message_event(
        self,
        message: Message,
        llm_response: LLMResponse,
        conversation: LocalConversation,
        on_event: ConversationCallbackType,
        stream: StreamContext | None = None,
        *,
        mask_secrets: bool = True,
    ) -> MessageEvent:
        """Create and emit a MessageEvent, running critic if configured.

        The message carries the id its own stream minted, so a client holding
        an open slot retires it on ``frame.event.id == slot.item_id``.
        """
        minted: dict[str, Any] = {}
        if stream is not None and (item_id := stream.claim()):
            minted["id"] = item_id
        if mask_secrets:
            message = self._mask_secrets(message, conversation)
        msg_event = MessageEvent(
            **minted,
            source="agent",
            llm_message=message.model_copy(
                update={"attempt_id": llm_response.attempt_id}
            ),
            llm_response_id=llm_response.id,
        )
        if self.critic is not None and self.critic.mode == "finish_and_message":
            critic_result = self._evaluate_with_critic(conversation, msg_event)
            if critic_result is not None:
                msg_event = msg_event.model_copy(
                    update={"critic_result": critic_result}
                )
        on_event(msg_event)
        # Retired only now: on_event can raise while persisting, and a slot
        # retired before that leaves the client holding it open forever.
        if stream is not None and minted:
            stream.commit()
        return msg_event

    @staticmethod
    def _mask_secrets(message: Message, conversation: LocalConversation) -> Message:
        """Return ``message`` with registered secret values masked in its text.

        ``responses_reasoning_item`` is left alone: it is a signed provider
        payload, and rewriting it invalidates the signature replayed on the
        next request. ``thinking_blocks`` are masked because they are persisted
        and rendered. A block whose text masking changed loses its signature,
        so the provider does not reject a mismatched replay; an unchanged block
        keeps it and is replayed as the provider signed it.
        """
        mask = conversation.state.secret_registry.mask_secrets_in_output
        reasoning = message.reasoning_content
        masked_thinking_blocks: list[ThinkingBlock | RedactedThinkingBlock] = []
        for tb in message.thinking_blocks:
            if isinstance(tb, ThinkingBlock):
                masked = mask(tb.thinking)
                if masked != tb.thinking:
                    tb = tb.model_copy(update={"thinking": masked, "signature": None})
            masked_thinking_blocks.append(tb)
        replay = message.chat_replay
        if replay and replay.reasoning_details:
            masked = conversation.state.secret_registry.mask_secrets_in_model(replay)
            if masked != replay:
                # Never persist the secret or replay a modified signed block.
                replay = replay.model_copy(update={"reasoning_details": []})
        return message.model_copy(
            update={
                "content": [
                    part.model_copy(update={"text": mask(part.text)})
                    if isinstance(part, TextContent)
                    else part
                    for part in message.content
                ],
                "chat_replay": replay,
                "reasoning_content": mask(reasoning) if reasoning else reasoning,
                "thinking_blocks": masked_thinking_blocks,
            }
        )

    def _send_corrective_nudge(self, on_event: ConversationCallbackType) -> None:
        """Inject corrective feedback when no tool call and no content.

        The model still receives this as a user-role message, but the event
        source marks that it came from the framework rather than the human.
        """
        logger.warning(
            "LLM response contained no tool call and no content"
            " - sending corrective feedback"
        )
        nudge = MessageEvent(
            source="environment",
            llm_message=Message(
                role="user",
                content=[
                    TextContent(
                        text=(
                            "Your last response did not include a "
                            "function call or a message. Please "
                            "use a tool to proceed with the task."
                        )
                    )
                ],
            ),
        )
        on_event(nudge)

    def _send_output_limit_nudge(self, on_event: ConversationCallbackType) -> None:
        """Inject continuation feedback when the model hit max output tokens."""
        nudge = MessageEvent(
            source="environment",
            llm_message=Message(
                role="user",
                content=[
                    TextContent(
                        text=(
                            "Your last response hit the output token limit "
                            "(finish_reason: length). Do not apologize, recap, "
                            "or repeat yourself. Continue from where you left "
                            "off, or break the remaining work into smaller "
                            "tool calls."
                        )
                    )
                ],
            ),
        )
        on_event(nudge)
