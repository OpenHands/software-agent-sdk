"""Hook integration for conversations."""

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from openhands.sdk.conversation.visualizer import ConversationVisualizerBase
from openhands.sdk.event import (
    ActionEvent,
    Event,
    HookExecutionEvent,
    MessageEvent,
    ObservationEvent,
)
from openhands.sdk.hooks.config import HookConfig
from openhands.sdk.hooks.executor import HookResult
from openhands.sdk.hooks.manager import HookManager
from openhands.sdk.hooks.types import HookDecision, HookEventType
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.logger import get_logger


if TYPE_CHECKING:
    from openhands.sdk.conversation.conversation_stats import ConversationStats
    from openhands.sdk.conversation.state import ConversationState
    from openhands.sdk.llm import LLM
    from openhands.sdk.llm.call_context import LLMCallContext

logger = get_logger(__name__)

# Max number of characters we persist in HookExecutionEvent log fields.
# Hooks can emit arbitrary output; truncation prevents event persistence bloat.
MAX_HOOK_LOG_CHARS = 50_000
_TRUNCATION_SUFFIX = "\n<TRUNCATED>"


def _truncate_hook_log(value: str | None) -> str | None:
    if value is None:
        return None
    if len(value) <= MAX_HOOK_LOG_CHARS:
        return value
    if MAX_HOOK_LOG_CHARS <= len(_TRUNCATION_SUFFIX):
        return value[:MAX_HOOK_LOG_CHARS]
    return value[: MAX_HOOK_LOG_CHARS - len(_TRUNCATION_SUFFIX)] + _TRUNCATION_SUFFIX


# Type alias for the callback function that emits events
EventEmitter = Callable[[Event], None]


class HookEventProcessor:
    """Processes events and runs hooks at appropriate points.

    Call set_conversation_state() after creating Conversation for blocking to work.

    HookExecutionEvent is emitted for each hook execution when emit_hook_events=True,
    providing full observability into hook execution for clients.
    """

    def __init__(
        self,
        hook_manager: HookManager,
        original_callback: Any = None,
        emit_hook_events: bool = True,
    ):
        self.hook_manager = hook_manager
        self.original_callback = original_callback
        self._conversation_state: ConversationState | None = None
        self.emit_hook_events = emit_hook_events
        # SessionStart additional_context collected by run_session_start() and
        # delivered later by inject_pending_additional_context(); see those methods.
        self._pending_additional_context: list[str] = []

    def set_conversation_state(self, state: "ConversationState") -> None:
        """Set conversation state for blocking support."""
        self._conversation_state = state

    def _emit_hook_execution_event(
        self,
        hook_event_type: HookEventType,
        hook_command: str,
        result: HookResult,
        tool_name: str | None = None,
        action_id: str | None = None,
        message_id: str | None = None,
        hook_input: dict[str, Any] | None = None,
    ) -> None:
        """Emit a HookExecutionEvent for observability."""
        if not self.emit_hook_events or not self.original_callback:
            return

        event = HookExecutionEvent(
            hook_event_type=hook_event_type.value,
            hook_command=hook_command,
            tool_name=tool_name,
            decision=result.decision.value if result.decision is not None else None,
            success=result.success,
            blocked=result.blocked,
            exit_code=result.exit_code,
            stdout=_truncate_hook_log(result.stdout) or "",
            stderr=_truncate_hook_log(result.stderr) or "",
            reason=_truncate_hook_log(result.reason),
            additional_context=_truncate_hook_log(result.additional_context),
            error=_truncate_hook_log(result.error),
            action_id=action_id,
            message_id=message_id,
            hook_input=hook_input,
        )
        self.original_callback(event)

    def on_event(self, event: Event) -> None:
        """Process an event and run appropriate hooks."""
        # Track the event to pass to callbacks (may be modified by hooks)
        callback_event = event

        # Run PreToolUse hooks for action events
        if isinstance(event, ActionEvent) and event.action is not None:
            callback_event = self._handle_pre_tool_use(event)

        # Run PostToolUse hooks for observation events
        if isinstance(event, ObservationEvent):
            self._handle_post_tool_use(event)

        # Run UserPromptSubmit hooks for user messages
        if isinstance(event, MessageEvent) and event.source == "user":
            callback_event = self._handle_user_prompt_submit(event)

        # Call original callback with (possibly modified) event
        if self.original_callback:
            self.original_callback(callback_event)

    def _handle_pre_tool_use(self, event: ActionEvent) -> ActionEvent:
        """Handle PreToolUse hooks. Blocked actions are marked in conversation state."""
        if not self.hook_manager.has_hooks(HookEventType.PRE_TOOL_USE):
            return event

        tool_name = event.tool_name
        tool_input: dict[str, Any] = {}

        # Extract tool input from action
        if event.action is not None:
            try:
                tool_input = event.action.model_dump()
            except Exception as e:
                logger.debug(f"Could not extract tool input: {e}")

        # Get hooks to emit events with command info
        hooks = self.hook_manager.config.get_hooks_for_event(
            HookEventType.PRE_TOOL_USE, tool_name
        )

        should_continue, results = self.hook_manager.run_pre_tool_use(
            tool_name=tool_name,
            tool_input=tool_input,
        )

        # Emit HookExecutionEvents for each hook
        for hook, result in zip(hooks, results, strict=False):
            self._emit_hook_execution_event(
                hook_event_type=HookEventType.PRE_TOOL_USE,
                hook_command=hook.display_command,
                result=result,
                tool_name=tool_name,
                action_id=event.id,
                hook_input={"tool_name": tool_name, "tool_input": tool_input},
            )

        if not should_continue:
            reason = self.hook_manager.get_blocking_reason(results)
            logger.warning(f"Hook blocked action {tool_name}: {reason}")

            # Mark this action as blocked in the conversation state
            # The Agent will check this and emit a rejection instead of executing
            if self._conversation_state is not None:
                block_reason = reason or "Blocked by hook"
                self._conversation_state.block_action(event.id, block_reason)
            else:
                logger.warning(
                    "Cannot block action: conversation state not set. "
                    "Call processor.set_conversation_state(conversation.state) "
                    "after creating the Conversation."
                )
            return event

        asks = [result for result in results if result.decision == HookDecision.ASK]
        if not asks or self._conversation_state is None:
            return event
        reasons = "\n".join(result.reason for result in asks if result.reason)
        reason = _truncate_hook_log(reasons) or "PreToolUse hook requested confirmation"
        if self._conversation_state.hook_approvals is None:
            self._conversation_state.block_action(event.id, reason)
        else:
            self._conversation_state.request_hook_confirmation(event.id)
        # Hook log entries are not ancestors of the action in the event tree.
        # A fork can retain even a blocked action without its later rejection.
        return event.model_copy(update={"hook_confirmation_reason": reason})

    def _handle_post_tool_use(self, event: ObservationEvent) -> None:
        """Handle PostToolUse hooks after an action completes."""
        if not self.hook_manager.has_hooks(HookEventType.POST_TOOL_USE):
            return

        # O(1) lookup of corresponding action from state events
        action_event = None
        if self._conversation_state is not None:
            try:
                idx = self._conversation_state.events.get_index(event.action_id)
                event_at_idx = self._conversation_state.events[idx]
                if isinstance(event_at_idx, ActionEvent):
                    action_event = event_at_idx
            except KeyError:
                pass  # action not found

        if action_event is None:
            return

        tool_name = event.tool_name
        tool_input: dict[str, Any] = {}
        tool_response: dict[str, Any] = {}

        # Extract tool input from action
        if action_event.action is not None:
            try:
                tool_input = action_event.action.model_dump()
            except Exception as e:
                logger.debug(f"Could not extract tool input: {e}")

        # Extract structured tool response from observation
        if event.observation is not None:
            try:
                tool_response = event.observation.model_dump()
            except Exception as e:
                logger.debug(f"Could not extract tool response: {e}")

        # Get hooks to emit events with command info
        hooks = self.hook_manager.config.get_hooks_for_event(
            HookEventType.POST_TOOL_USE, tool_name
        )

        results = self.hook_manager.run_post_tool_use(
            tool_name=tool_name,
            tool_input=tool_input,
            tool_response=tool_response,
        )

        # Emit HookExecutionEvents for each hook and log errors
        for hook, result in zip(hooks, results, strict=False):
            self._emit_hook_execution_event(
                hook_event_type=HookEventType.POST_TOOL_USE,
                hook_command=hook.display_command,
                result=result,
                tool_name=tool_name,
                action_id=action_event.id,
                hook_input={
                    "tool_name": tool_name,
                    "tool_input": tool_input,
                    "tool_response": tool_response,
                },
            )
            if result.error:
                logger.warning(f"PostToolUse hook error: {result.error}")

    def _handle_user_prompt_submit(self, event: MessageEvent) -> MessageEvent:
        """Handle UserPromptSubmit hooks before processing a user message.

        Returns the (possibly modified) event. If hooks inject additional_context,
        a new MessageEvent is created with the context appended to extended_content.
        """
        if not self.hook_manager.has_hooks(HookEventType.USER_PROMPT_SUBMIT):
            return event

        # Extract message text
        message = ""
        if event.llm_message and event.llm_message.content:
            for content in event.llm_message.content:
                if isinstance(content, TextContent):
                    message += content.text

        # Get hooks to emit events with command info
        hooks = self.hook_manager.config.get_hooks_for_event(
            HookEventType.USER_PROMPT_SUBMIT
        )

        should_continue, additional_context, results = (
            self.hook_manager.run_user_prompt_submit(message=message)
        )

        # Emit HookExecutionEvents for each hook
        for hook, result in zip(hooks, results, strict=False):
            self._emit_hook_execution_event(
                hook_event_type=HookEventType.USER_PROMPT_SUBMIT,
                hook_command=hook.display_command,
                result=result,
                message_id=event.id,
                hook_input={"message": message},
            )

        if not should_continue:
            reason = self.hook_manager.get_blocking_reason(results)
            logger.warning(f"Hook blocked user message: {reason}")

            # Mark this message as blocked in the conversation state
            # The Agent will check this and skip processing the message
            if self._conversation_state is not None:
                block_reason = reason or "Blocked by hook"
                self._conversation_state.block_message(event.id, block_reason)
            else:
                logger.warning(
                    "Cannot block message: conversation state not set. "
                    "Call processor.set_conversation_state(conversation.state) "
                    "after creating the Conversation."
                )

        # Inject additional_context into extended_content
        if additional_context:
            logger.debug(f"Hook injecting context: {additional_context[:100]}...")
            new_extended_content = list(event.extended_content) + [
                TextContent(text=additional_context)
            ]
            # MessageEvent is frozen, so create a new one
            event = MessageEvent(
                source=event.source,
                llm_message=event.llm_message,
                llm_response_id=event.llm_response_id,
                activated_skills=event.activated_skills,
                extended_content=new_extended_content,
                sender=event.sender,
            )

        return event

    def is_action_blocked(self, action_id: str) -> bool:
        """Check if an action was blocked by a hook."""
        if self._conversation_state is None:
            return False
        return action_id in self._conversation_state.blocked_actions

    def is_message_blocked(self, message_id: str) -> bool:
        """Check if a message was blocked by a hook."""
        if self._conversation_state is None:
            return False
        return message_id in self._conversation_state.blocked_messages

    def run_session_start(self) -> None:
        """Run SessionStart hooks. Call after conversation is created."""
        hooks = self.hook_manager.config.get_hooks_for_event(
            HookEventType.SESSION_START
        )
        results = self.hook_manager.run_session_start()

        for hook, result in zip(hooks, results, strict=False):
            self._emit_hook_execution_event(
                hook_event_type=HookEventType.SESSION_START,
                hook_command=hook.display_command,
                result=result,
            )
            if result.error:
                logger.warning(f"SessionStart hook error: {result.error}")

        # Collect additional_context for delivery to the agent, but do not emit
        # it here. run_session_start() runs while plugins load, before the agent
        # emits its SystemPromptEvent, so emitting now would place a user message
        # ahead of the system prompt and break the system-first invariant (and the
        # prompt cache, which only applies to a leading system message). The
        # conversation flushes it with inject_pending_additional_context() once
        # init_state() has emitted the system prompt.
        self._pending_additional_context.extend(
            r.additional_context for r in results if r.additional_context
        )

    def inject_pending_additional_context(self) -> None:
        """Deliver collected SessionStart additional_context to the agent.

        Emits the context as a single ``MessageEvent``. Call this after the
        agent's ``SystemPromptEvent`` is in the log so the system prompt stays
        first in the request, mirroring the ``UserPromptSubmit`` path (which
        extends the existing user turn rather than prepending a new one). The
        pending context is cleared on delivery, so re-running SessionStart hooks
        (for example when runtime plugin hooks merge) does not deliver it twice.
        """
        if not self._pending_additional_context or not self.original_callback:
            return

        additional_context = "\n".join(self._pending_additional_context)
        self._pending_additional_context = []
        logger.debug(
            f"SessionStart hook injecting context: {additional_context[:100]}..."
        )
        self.original_callback(
            MessageEvent(
                source="environment",
                llm_message=Message(
                    role="user",
                    content=[TextContent(text=additional_context)],
                ),
            )
        )

    def run_session_end(self) -> None:
        """Run SessionEnd hooks. Call before conversation is closed."""
        hooks = self.hook_manager.config.get_hooks_for_event(HookEventType.SESSION_END)
        results = self.hook_manager.run_session_end()

        for hook, result in zip(hooks, results, strict=False):
            self._emit_hook_execution_event(
                hook_event_type=HookEventType.SESSION_END,
                hook_command=hook.display_command,
                result=result,
            )
            if result.error:
                logger.warning(f"SessionEnd hook error: {result.error}")

    def has_stop_hooks(self) -> bool:
        return self.hook_manager.has_hooks(HookEventType.STOP)

    def run_stop(self, reason: str | None = None) -> tuple[bool, str | None]:
        """Run Stop hooks. Returns (should_stop, feedback)."""
        if not self.has_stop_hooks():
            return True, None

        should_stop, results = self.hook_manager.run_stop(reason=reason)
        return self.handle_stop_results(should_stop, results, reason)

    async def arun_stop_hooks(
        self, reason: str | None = None
    ) -> tuple[bool, list[HookResult]]:
        """Execute Stop hooks in a worker thread so the event loop stays free.

        Only runs the hook processes; it does not touch conversation state.
        Pass the result to :meth:`handle_stop_results` on the thread that owns
        the state lock.
        """
        return await asyncio.to_thread(self.hook_manager.run_stop, reason=reason)

    def handle_stop_results(
        self,
        should_stop: bool,
        results: list[HookResult],
        reason: str | None = None,
    ) -> tuple[bool, str | None]:
        """Emit events for executed Stop hooks. Returns (should_stop, feedback)."""
        hooks = self.hook_manager.config.get_hooks_for_event(HookEventType.STOP)

        # Emit events and log errors
        for hook, result in zip(hooks, results, strict=False):
            self._emit_hook_execution_event(
                hook_event_type=HookEventType.STOP,
                hook_command=hook.display_command,
                result=result,
                hook_input={"reason": reason} if reason else None,
            )
            if result.error:
                logger.warning(f"Stop hook error: {result.error}")

        # Collect feedback if denied
        feedback = None
        if not should_stop:
            reason_text = self.hook_manager.get_blocking_reason(results)
            logger.info(f"Stop hook denied stopping: {reason_text}")
            feedback_parts = [
                r.additional_context for r in results if r.additional_context
            ]
            if feedback_parts:
                feedback = "\n".join(feedback_parts)
            elif reason_text:
                feedback = reason_text

        return should_stop, feedback


def create_hook_callback(
    hook_config: HookConfig | None = None,
    working_dir: str | None = None,
    session_id: str | None = None,
    original_callback: Any = None,
    emit_hook_events: bool = True,
    llm: "LLM | None" = None,
    llm_getter: "Callable[[], LLM | None] | None" = None,
    llm_call_context: "LLMCallContext | None" = None,
    persistence_dir: str | None = None,
    visualizer: type[ConversationVisualizerBase]
    | ConversationVisualizerBase
    | None = None,
    conversation_stats: "ConversationStats | None" = None,
) -> tuple[HookEventProcessor, Any]:
    """Create a hook-enabled event callback. Returns (processor, callback).

    Args:
        hook_config: Configuration for hooks to run.
        working_dir: Working directory for hook execution.
        session_id: Session ID passed to hooks.
        original_callback: Callback to chain after hook processing.
        emit_hook_events: If True, emit HookExecutionEvent for each hook execution.
            Defaults to True for full observability.
        llm: LLM instance inherited from the parent conversation, used by agent hooks.
        llm_getter: Callable returning the conversation's current LLM. Preferred
            over ``llm`` so agent hooks follow switch_llm()/switch_profile().
        llm_call_context: Runtime context inherited by agent hook conversations.
        persistence_dir: Directory used to persist agent hook sub-conversation events.
        visualizer: Visualizer instance passed to agent hook sub-conversations.
        conversation_stats: Parent conversation stats that should include hook spend.

    Returns:
        Tuple of (HookEventProcessor, callback function).
    """
    hook_manager = HookManager(
        config=hook_config,
        working_dir=working_dir,
        session_id=session_id,
        llm=llm,
        llm_getter=llm_getter,
        llm_call_context=llm_call_context,
        persistence_dir=persistence_dir,
        visualizer=visualizer,
        conversation_stats=conversation_stats,
    )

    processor = HookEventProcessor(
        hook_manager=hook_manager,
        original_callback=original_callback,
        emit_hook_events=emit_hook_events,
    )

    return processor, processor.on_event
