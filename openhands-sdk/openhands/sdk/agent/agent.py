from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pydantic import Field, PrivateAttr, ValidationError, model_validator

import openhands.sdk.security.analyzer as analyzer
import openhands.sdk.security.risk as risk
from openhands.sdk.agent.base import AgentBase
from openhands.sdk.agent.critic_mixin import CriticMixin
from openhands.sdk.agent.parallel_executor import (
    ParallelToolExecutor,
    _ToolBatchCancelled,
)
from openhands.sdk.agent.response_dispatch import (
    LLMResponseType,
    ResponseDispatchMixin,
    classify_response,
)
from openhands.sdk.agent.stream_context import StreamContext
from openhands.sdk.agent.utils import (
    aprepare_llm_messages,
    fix_malformed_tool_arguments,
    normalize_tool_call,
    parse_tool_call_arguments,
    prepare_llm_messages,
)
from openhands.sdk.context.condenser import AgentResetCondenser
from openhands.sdk.context.prompts.presets import PromptPreset, create_registry
from openhands.sdk.conversation import (
    CancellationToken,
    ConversationCallbackType,
    ConversationState,
    ConversationTokenCallbackType,
    LocalConversation,
)
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import (
    ActionEvent,
    AgentErrorEvent,
    Event,
    MessageEditEvent,
    MessageEvent,
    ObservationEvent,
    SystemPromptEvent,
    TokenEvent,
    UserRejectObservation,
)
from openhands.sdk.event.condenser import (
    Condensation,
    CondensationRequest,
)
from openhands.sdk.event.error_classification import AGENT_OUTCOME
from openhands.sdk.event.llm_convertible.observation import ToolValidationError
from openhands.sdk.event.security import SecurityAnalysisEvent
from openhands.sdk.event.types import ROOT_PARENT_ID, EventID
from openhands.sdk.llm import (
    LLM,
    ImageContent,
    LLMResponse,
    Message,
    MessageToolCall,
    ReasoningItemModel,
    RedactedThinkingBlock,
    TextContent,
    ThinkingBlock,
)
from openhands.sdk.llm.call_context import llm_call_context_scope
from openhands.sdk.llm.chat_replay import ChatReplay
from openhands.sdk.llm.exceptions import (
    FunctionCallValidationError,
    LLMContentPolicyViolationError,
    LLMContextWindowExceedError,
    LLMMalformedConversationHistoryError,
)
from openhands.sdk.llm.router.base import RouterLLM
from openhands.sdk.logger import get_logger
from openhands.sdk.observability.laminar import (
    maybe_init_laminar,
    observe,
    record_tool_result,
    should_enable_observability,
)
from openhands.sdk.observability.utils import extract_action_name
from openhands.sdk.tool import (
    Action,
    Observation,
)


if TYPE_CHECKING:
    from openhands.sdk.llm.llm import LLMCallContext
    from openhands.sdk.tool import ToolDefinition
from openhands.sdk.mcp.tool import MCPToolDefinition
from openhands.sdk.tool.builtins import (
    FinishAction,
    FinishTool,
    ThinkAction,
)
from openhands.sdk.tool.builtins.vision_inspect import VISION_INSPECT_TOOL_NAME


logger = get_logger(__name__)
maybe_init_laminar()


def _tool_has_summary_param(tool: ToolDefinition) -> bool:
    """Return True if the tool's own schema declares ``summary`` as a parameter.

    Checks both regular tool action_type model_fields and MCP tool inputSchema
    so that ``_extract_summary`` can avoid popping the field when it belongs
    to the tool (e.g. Jira's ticket title).
    """
    if "summary" in tool.action_type.model_fields:
        return True
    if isinstance(tool, MCPToolDefinition):
        props = tool.mcp_tool.input_schema.get("properties", {})
        if "summary" in props:
            return True
    return False


# Maximum number of events to scan during init_state defensive checks.
# SystemPromptEvent must appear within this prefix (at index 0 or 1).
INIT_STATE_PREFIX_SCAN_WINDOW = 3


def _latest_user_message_contains_image(messages: list[Message]) -> bool:
    """Check if the most recent user message contains image content.

    Scans the message list in reverse order to find the latest user message
    and checks whether it contains any image attachments.

    Args:
        messages: List of conversation messages to search.

    Returns:
        True if the most recent user message contains images, False otherwise.
        Returns False if no user messages are found.
    """
    for message in reversed(messages):
        if message.role == "user":
            return message.contains_image
    return False


def _messages_contain_image(messages: list[Message]) -> bool:
    """True if any message (user, tool observation, ...) carries an image."""
    return any(message.contains_image for message in messages)


def _non_multimodal_image_message(model: str) -> Message:
    """Create an error message for when images are sent to a non-vision model.

    Constructs a user-friendly assistant message explaining that the current
    model does not support image understanding and suggesting the user switch
    to a multimodal model.

    Args:
        model: The name of the current model that does not support vision.

    Returns:
        A Message object containing an assistant response with the error explanation.
    """
    return Message(
        role="assistant",
        content=[
            TextContent(
                text=(
                    "I received your image, but the currently selected model "
                    f"({model}) does not support image understanding. Please "
                    "switch to a multimodal model to analyze the image."
                )
            )
        ],
    )


def _replace_images_with_references(
    messages: list[Message],
) -> list[Message]:
    """Replace images in every image-bearing message with vision references.

    Covers tool observations (e.g. browser screenshots) and non-latest user
    messages, not just the latest user message: the LLM request guard rejects
    image-bearing requests to text-only models, so every image must become
    delegable. Each image URL becomes a textual reference to the
    inspect_image_with_vision tool, numbered in conversation order matching
    the vision executor's ``image_index``.

    Args:
        messages: List of conversation messages to process.

    Returns:
        A new list with image-bearing messages copied and their images
        replaced. Non-image content is unchanged.
    """
    rewritten = list(messages)
    image_index = 0
    for index, message in enumerate(rewritten):
        if not message.contains_image:
            continue

        content: list[TextContent | ImageContent] = []
        for item in message.content:
            if isinstance(item, ImageContent):
                for _ in item.image_urls:
                    content.append(
                        TextContent(
                            text=(
                                f"[Image {image_index} is attached in the "
                                "conversation history. Use the "
                                "inspect_image_with_vision tool with "
                                f"image_index={image_index} to inspect it.]"
                            )
                        )
                    )
                    image_index += 1
            else:
                content.append(item)

        rewritten[index] = message.model_copy(update={"content": content})
    return rewritten


# Backwards-compatible alias for the pre-generalization helper.
_replace_latest_user_images_with_references = _replace_images_with_references


def _should_handle_non_multimodal_image_input(
    llm: LLM, messages: list[Message]
) -> bool:
    if isinstance(llm, RouterLLM):
        return False
    return _messages_contain_image(messages) and not llm.vision_is_active()


_ONE_TURN_ENDER = (
    "Not shown: this response already ends the turn with an earlier call. "
    "Ask one question at a time; ask this one after the user answers."
)

_ONE_EDIT_PER_MESSAGE = (
    "Not edited: an earlier call in this response already edits this "
    "message, and both edits started from the same text. Edit it again in "
    "your next response, quoting it as it reads now:\n"
)


@dataclass(frozen=True, slots=True)
class _ActionBatch:
    """Immutable result of preparing a batch of actions for execution.

    Owns the full lifecycle of a tool-call batch: preparation (truncation,
    blocked-action partitioning, execution), event emission, and post-batch
    state transitions. Agent-specific logic (iterative refinement, state
    mutation) is injected via callables so the batch stays decoupled from
    the Agent class.
    """

    action_events: list[ActionEvent]
    has_finish: bool
    ends_turn: bool = False
    blocked_reasons: dict[str, str] = field(default_factory=dict)
    results_by_id: dict[str, list[Event]] = field(default_factory=dict)

    @staticmethod
    def _truncate_at_finish(
        action_events: list[ActionEvent],
    ) -> tuple[list[ActionEvent], bool]:
        """
        Return (events[:finish+1], True) or (events, False).
        Discards and logs any calls after FinishTool.
        """
        finish_idx = next(
            (
                i
                for i, ae in enumerate(action_events)
                if ae.tool_name == FinishTool.name
            ),
            None,
        )
        if finish_idx is None:
            return action_events, False

        discarded = action_events[finish_idx + 1 :]
        if discarded:
            names = [ae.tool_name for ae in discarded]
            logger.warning(
                f"Discarding {len(discarded)} tool call(s) "
                f"after FinishTool: {', '.join(names)}"
            )
        return action_events[: finish_idx + 1], True

    @staticmethod
    def _ends_turn(
        executed: list[ActionEvent],
        results_by_id: dict[str, list[Event]],
        tools: dict[str, ToolDefinition] | None,
    ) -> bool:
        """Whether a call to an ``ends_turn`` tool succeeded in this batch.

        Only the first such call counts: any later one in the same batch has
        its result replaced by an error, so one response asks one question
        and only that one waits for an answer.
        """
        ended = False
        for ae in executed:
            tool = (tools or {}).get(ae.tool_name)
            if tool is None or not tool.ends_turn:
                continue
            results = results_by_id.get(ae.id, [])
            succeeded = any(
                isinstance(event, ObservationEvent) and not event.observation.is_error
                for event in results
            )
            if not succeeded:
                continue
            if not ended:
                ended = True
                continue
            refused = (tool.observation_type or Observation).from_text(
                _ONE_TURN_ENDER, is_error=True
            )
            results_by_id[ae.id] = [
                event.model_copy(update={"observation": refused})
                if isinstance(event, ObservationEvent)
                else event
                for event in results
            ]
        return ended

    @staticmethod
    def _one_edit_per_message(
        executed: list[ActionEvent],
        results_by_id: dict[str, list[Event]],
        tools: dict[str, ToolDefinition] | None,
    ) -> None:
        """Refuse a second edit of the same message in one batch.

        Every call in a batch reads the conversation before any result is
        recorded, so two edits of one message both start from the same text
        and the later one would silently undo the earlier. The first edit in
        action order stands; a later one is replaced by an error that quotes
        the message as the first edit left it.
        """
        edited: dict[EventID, str] = {}
        for ae in executed:
            results = results_by_id.get(ae.id, [])
            edits = [e for e in results if isinstance(e, MessageEditEvent)]
            if not edits:
                continue
            if all(e.target_event_id not in edited for e in edits):
                edited.update((e.target_event_id, e.text) for e in edits)
                continue
            tool = (tools or {}).get(ae.tool_name)
            current = next(
                edited[e.target_event_id] for e in edits if e.target_event_id in edited
            )
            refused = (
                (tool.observation_type if tool else None) or Observation
            ).from_text(_ONE_EDIT_PER_MESSAGE + current, is_error=True)
            results_by_id[ae.id] = [
                event.model_copy(update={"observation": refused})
                if isinstance(event, ObservationEvent)
                else event
                for event in results
                if not isinstance(event, MessageEditEvent)
            ]

    @classmethod
    def prepare(
        cls,
        action_events: list[ActionEvent],
        state: ConversationState,
        executor: ParallelToolExecutor,
        tool_runner: Callable[[ActionEvent], list[Event]],
        tools: dict[str, ToolDefinition] | None = None,
        cancel_token: CancellationToken | None = None,
        span_owner: object | None = None,
    ) -> _ActionBatch:
        """Truncate, partition blocked actions, execute the rest, return the batch."""
        action_events, has_finish = cls._truncate_at_finish(action_events)

        blocked_reasons: dict[str, str] = {}
        executable: list[ActionEvent] = []
        for ae in action_events:
            reason = state.pop_blocked_action(ae.id)
            if reason is not None:
                blocked_reasons[ae.id] = reason
            else:
                executable.append(ae)

        executed_results = executor.execute_batch(
            executable,
            tool_runner,
            tools,
            cancel_token,
            span_owner=span_owner,
        )
        results_by_id = dict(zip([ae.id for ae in executable], executed_results))
        cls._one_edit_per_message(executable, results_by_id, tools)

        return cls(
            action_events=action_events,
            has_finish=has_finish,
            ends_turn=cls._ends_turn(executable, results_by_id, tools),
            blocked_reasons=blocked_reasons,
            results_by_id=results_by_id,
        )

    @classmethod
    async def aprepare(
        cls,
        action_events: list[ActionEvent],
        state: ConversationState,
        executor: ParallelToolExecutor,
        tool_runner: Callable[[ActionEvent], list[Event]],
        tools: dict[str, ToolDefinition] | None = None,
        cancel_token: CancellationToken | None = None,
        span_owner: object | None = None,
        *,
        on_cancel: Callable[[_ActionBatch], None],
    ) -> _ActionBatch:
        """Async variant of :meth:`prepare`.

        Uses :meth:`ParallelToolExecutor.aexecute_batch` so that each
        tool call runs in its own thread and multiple calls are
        dispatched concurrently via :func:`asyncio.gather`.
        """
        action_events, has_finish = cls._truncate_at_finish(action_events)

        blocked_reasons: dict[str, str] = {}
        executable: list[ActionEvent] = []
        for ae in action_events:
            reason = state.pop_blocked_action(ae.id)
            if reason is not None:
                blocked_reasons[ae.id] = reason
            else:
                executable.append(ae)

        interrupted: _ToolBatchCancelled | None = None
        try:
            executed_results = await executor.aexecute_batch(
                executable,
                tool_runner,
                tools,
                cancel_token,
                span_owner=span_owner,
            )
            results_by_id = dict(zip([ae.id for ae in executable], executed_results))
        except _ToolBatchCancelled as exc:
            interrupted = exc
            results_by_id = exc.results_by_id
        cls._one_edit_per_message(executable, results_by_id, tools)

        batch = cls(
            action_events=action_events,
            has_finish=has_finish,
            ends_turn=cls._ends_turn(executable, results_by_id, tools),
            blocked_reasons=blocked_reasons,
            results_by_id=results_by_id,
        )
        if interrupted is not None:
            on_cancel(batch)
            raise interrupted
        return batch

    def emit(
        self,
        conversation: LocalConversation,
        on_event: ConversationCallbackType,
    ) -> None:
        """Emit all events in original action order."""
        for ae in self.action_events:
            reason = self.blocked_reasons.get(ae.id)
            if reason is not None:
                logger.info(f"Action '{ae.tool_name}' blocked by hook: {reason}")
                rejection = UserRejectObservation(
                    action_id=ae.id,
                    tool_name=ae.tool_name,
                    tool_call_id=ae.tool_call_id,
                    rejection_reason=reason,
                    rejection_source="hook",
                )
                record_tool_result(
                    conversation,
                    name=extract_action_name(ae),
                    tool_call_id=ae.tool_call_id,
                    tool_input=ae.action,
                    tool_output=rejection.to_llm_message(),
                )
                on_event(rejection)
            else:
                for event in self.results_by_id.get(ae.id, []):
                    on_event(event)

    def finalize(
        self,
        on_event: ConversationCallbackType,
        check_iterative_refinement: Callable[[ActionEvent], tuple[bool, str | None]],
        mark_finished: Callable[[], None],
    ) -> None:
        """Transition state after FinishTool, or inject iterative-refinement followup.

        Args:
            on_event: Callback for emitting events.
            check_iterative_refinement: Returns (should_continue, followup)
                for a FinishTool action event.
            mark_finished: Called to set the conversation execution status
                to FINISHED when the agent is done.
        """
        if self.ends_turn:
            mark_finished()
            return

        # Nothing to finalise: no FinishTool, or it was blocked by a hook.
        if not self.has_finish or self.action_events[-1].id in self.blocked_reasons:
            return

        should_continue, followup = check_iterative_refinement(self.action_events[-1])
        if should_continue and followup:
            on_event(
                MessageEvent(
                    source="user",
                    llm_message=Message(
                        role="user",
                        content=[TextContent(text=followup)],
                    ),
                )
            )
        else:
            mark_finished()


class Agent(CriticMixin, ResponseDispatchMixin, AgentBase):
    """Main agent implementation for OpenHands.

    The Agent class provides the core functionality for running AI agents that can
    interact with tools, process messages, and execute actions. It inherits from
    AgentBase and implements the agent execution logic. Critic-related functionality
    is provided by CriticMixin.

    Attributes:
        llm: The language model instance used for reasoning.
        tools: List of tools available to the agent.
        system_prompt: Inline system prompt string. When provided the agent
            uses this text verbatim instead of rendering from a template.
            Mutually exclusive with a non-default ``system_prompt_filename``.
            **Not recommended** unless you know what you are doing (e.g.
            customising agent behaviour for a completely different task) —
            this will override OpenHands' built-in system instructions.
        system_prompt_filename: Jinja2 template filename resolved relative to
            the agent's prompts directory, or an absolute path. Defaults to
            ``"system_prompt.j2"``.
        system_prompt_kwargs: Extra kwargs forwarded to the Jinja2 template.

    Example:
        ```python
        from openhands.sdk import LLM, Agent, Tool
        from pydantic import SecretStr

        llm = LLM(model="gpt-5.6", api_key=SecretStr("key"))
        tools = [Tool(name="TerminalTool"), Tool(name="FileEditorTool")]
        agent = Agent(llm=llm, tools=tools)
        ```

        To override the system prompt entirely::

            agent = Agent(
                llm=llm,
                tools=tools,
                system_prompt="You are a helpful coding assistant.",
            )
    """

    persona: str | None = Field(
        default=None,
        description=(
            "Persona text that replaces OpenHands' built-in persona and "
            "coding-workflow sections of the system prompt. Capability and policy "
            "sections (memory, security policy, risk assessment, browser, external "
            "services, process management, model-specific guidance) and the dynamic "
            "context still apply. Ignored when `system_prompt` is set; a custom "
            "template receives it as the `persona` kwarg."
        ),
    )
    include_security_risk_prediction: bool = Field(
        default=True,
        description=(
            "Whether to inject the `security_risk` field into non-read-only tool "
            "schemas and include security risk assessment prompt guidance."
        ),
    )
    include_action_summary: bool = Field(
        default=True,
        description=(
            "Whether to inject the SDK `summary` metadata field into tool schemas."
        ),
    )
    _parallel_executor: ParallelToolExecutor = PrivateAttr(
        default_factory=ParallelToolExecutor
    )

    def model_post_init(self, __context: object) -> None:
        super().model_post_init(__context)
        self._parallel_executor = ParallelToolExecutor(
            max_workers=self.tool_concurrency_limit
        )

    def _resolved_template_kwargs(self) -> dict[str, object]:
        template_kwargs = super()._resolved_template_kwargs()
        if self.persona is not None:
            template_kwargs["persona"] = self.persona
        return template_kwargs

    @model_validator(mode="before")
    @classmethod
    def _add_security_prompt_as_default(cls, data):
        """Ensure llm_security_analyzer matches include_security_risk_prediction."""
        if not isinstance(data, dict):
            return data

        kwargs = data.get("system_prompt_kwargs") or {}
        if not isinstance(kwargs, dict):
            kwargs = {}

        default_risk = data.get("include_security_risk_prediction", True)
        kwargs.setdefault("llm_security_analyzer", bool(default_risk))
        data["system_prompt_kwargs"] = kwargs
        return data

    def init_state(
        self,
        state: ConversationState,
        on_event: ConversationCallbackType,
    ) -> None:
        """Initialize conversation state.

        Invariants enforced by this method:
        - If a SystemPromptEvent is already present, it must be within the first 3
          events (index 0 or 1 in practice; index 2 is included in the scan window
          to detect a user message appearing before the system prompt).
        - A user MessageEvent should not appear before the SystemPromptEvent.

        These invariants keep event ordering predictable for downstream components
        (condenser, UI, etc.) and also prevent accidentally materializing the full
        event history during initialization.
        """
        self._initialize(state)

        # Defensive check: Analyze state to detect unexpected initialization scenarios
        # These checks help diagnose issues related to lazy loading and event ordering
        # See: https://github.com/OpenHands/software-agent-sdk/issues/1785
        #
        # NOTE: len() is O(1) for EventLog (file-backed implementation).
        event_count = len(state.events)

        # NOTE: state.events is intentionally an EventsListBase (Sequence-like), not
        # a plain list. Avoid materializing the full history via list(state.events)
        # here (conversations can reach 30k+ events).
        #
        # Invariant: when init_state is called, SystemPromptEvent (if present) must be
        # at index 0 or 1.
        #
        # Rationale:
        # - Local conversations start empty and init_state is responsible for adding
        #   the SystemPromptEvent as the first event.
        # - Remote conversations may receive an initial ConversationStateUpdateEvent
        #   from the agent-server immediately after subscription. In a typical remote
        #   session prefix you may see:
        #     [ConversationStateUpdateEvent, SystemPromptEvent, MessageEvent, ...]
        #
        # We intentionally only inspect the first few events (cheap for both local and
        # remote) to enforce this invariant.
        prefix_events = state.events[:INIT_STATE_PREFIX_SCAN_WINDOW]

        has_system_prompt = any(isinstance(e, SystemPromptEvent) for e in prefix_events)
        has_user_message = any(
            isinstance(e, MessageEvent) and e.source == "user" for e in prefix_events
        )
        # Log state for debugging initialization order issues
        logger.debug(
            f"init_state called: conversation_id={state.id}, "
            f"event_count={event_count}, "
            f"has_system_prompt={has_system_prompt}, "
            f"has_user_message={has_user_message}"
        )

        if has_system_prompt:
            # Restoring/resuming conversations is normal: a system prompt already
            # present means this conversation was initialized previously.
            logger.debug(
                "init_state: SystemPromptEvent already present; skipping init. "
                f"conversation_id={state.id}, event_count={event_count}."
            )
            return

        # A damaged event log can lose the SystemPromptEvent's file. The first
        # surviving event still names it as its parent, or names the copy that an
        # earlier resume re-created under the same id.
        restored_prompt_id: EventID | None = None
        if has_user_message:
            parent_id = state.events[0].parent_id
            if parent_id is not None and parent_id in state.events:
                parent = state.events[state.events.get_index(parent_id)]
                if isinstance(parent, SystemPromptEvent):
                    return
            elif parent_id not in (None, ROOT_PARENT_ID):
                restored_prompt_id = parent_id

        # Assert: A user message should never appear before the system prompt.
        #
        # NOTE: This is a best-effort check based on the first few events only.
        # Remote conversations can include a ConversationStateUpdateEvent near the
        # start, so we scan a small prefix window.
        if has_user_message and restored_prompt_id is None:
            event_types = [type(e).__name__ for e in prefix_events]
            logger.error(
                f"init_state: User message found in prefix before SystemPromptEvent! "
                f"conversation_id={state.id}, prefix_events={event_types}"
            )
            raise AssertionError(
                "Unexpected state: user message exists before SystemPromptEvent. "
                f"conversation_id={state.id}, event_count={event_count}, "
                f"prefix_event_types={event_types}."
            )

        # Prepare system message with separate static and dynamic content.
        # The dynamic_context is included as a second content block in the
        # system message (without a cache marker) to enable cross-conversation
        # prompt caching of the static system prompt.
        #
        # Agent pulls secrets from conversation's secret_registry to include
        # them in the dynamic context. This ensures secret names and descriptions
        # appear in the system prompt.
        dynamic_context = self.get_dynamic_context(state)
        event = SystemPromptEvent(
            source="agent",
            system_prompt=TextContent(text=self.static_system_message),
            # Tools are stored as ToolDefinition objects and converted to
            # OpenAI format with security_risk parameter during LLM completion.
            # Agent calls always expose security risk prediction in tool schemas.
            tools=list(self.tools_map.values()),
            dynamic_context=TextContent(text=dynamic_context)
            if dynamic_context
            else None,
        )
        if restored_prompt_id is None:
            on_event(event)
            return

        # Re-create it as an explicit root under its old id, so the surviving
        # history hangs off it again; appending must not move HEAD onto it.
        logger.warning(
            "SystemPromptEvent '%s' is missing from the event log (its file was "
            "lost); re-creating it as the root of the surviving history. "
            "conversation_id=%s",
            restored_prompt_id,
            state.id,
        )
        head = state.active_branch(limit=1)
        head_is_empty = state.head_is_empty
        on_event(
            event.model_copy(
                update={"id": restored_prompt_id, "parent_id": ROOT_PARENT_ID}
            )
        )
        state.leaf_event_id = head[-1].id if head else None
        state.head_is_empty = head_is_empty
        state.rebuild_view()

    def get_dynamic_context(self, state: ConversationState) -> str | None:
        """Get dynamic context for the system prompt, including secrets from state.

        This method pulls secrets from the conversation's secret_registry and
        merges them with agent_context to build the dynamic portion of the
        system prompt, assembled from the dynamic-tier sections of the default
        registry. ``_build_prompt_context`` reproduces the legacy no-agent_context
        path: with no agent_context but registry secrets present, it resolves a
        default ``AgentContext()`` so the secrets (and its datetime) still render.

        Args:
            state: The conversation state containing the secret_registry.

        Returns:
            The dynamic context string, or None if no context is configured.
        """
        # Get secret infos from conversation's secret_registry
        secret_infos = state.secret_registry.get_secret_infos()

        ctx = self._build_prompt_context(additional_secret_infos=secret_infos)
        # The dynamic tier is preset-independent; fall back to the default tier for a
        # custom Jinja template (preset None), as before.
        preset = self._prompt_preset or PromptPreset.DEFAULT
        return create_registry(preset).build(ctx).dynamic

    def _emit_context_warning(
        self, state: ConversationState, on_event: ConversationCallbackType
    ) -> bool:
        """Record an advisory context warning, if one is due for this request."""
        if not isinstance(self.condenser, AgentResetCondenser):
            return False
        warning = self.condenser.context_warning(state.view, self.llm)
        if warning is None:
            return False
        on_event(warning)
        return True

    def _track_request_input(
        self, state: ConversationState, on_event: ConversationCallbackType
    ) -> ConversationCallbackType:
        """Mark this step's response with user input its request did not see.

        The state lock is released while the model generates, so a message can
        be logged before the response that never saw it. An agent reset keeps
        such input. Only the events logged during this step are read.
        """
        if not isinstance(self.condenser, AgentResetCondenser):
            return on_event

        request_end = len(state.events)
        unseen: tuple[EventID, ...] | None = None

        def record_response(event: Event) -> None:
            nonlocal unseen
            if isinstance(event, (MessageEvent, ActionEvent)) and (
                event.source == "agent"
            ):
                # Every action of a response came from the same request.
                if unseen is None:
                    unseen = tuple(
                        e.id
                        for e in state.events[request_end:]
                        if isinstance(e, MessageEvent) and e.source == "user"
                    )
                if unseen:
                    event = event.model_copy(update={"unseen_user_message_ids": unseen})
            on_event(event)

        return record_response

    @staticmethod
    def _mark_conversation_finished(state: ConversationState) -> None:
        state.transition(ConversationExecutionStatus.FINISHED, "agent finished")

    @staticmethod
    def _restore_resumed_batch(
        state: ConversationState, actions: list[ActionEvent]
    ) -> None:
        """Put resumed tool calls back into the view once their results exist.

        Navigation and cold load rebuild the view without tool calls that have
        no result yet. The view then only appends the new results, so the next
        request would carry results without their calls. Only the branch since
        the first resumed call is read to check; a rebuild, like the one
        navigation already did, happens only when a call is missing.
        """
        since = sum(1 for _ in state.walk_back(until=actions[0].id))
        recent = {event.id for event in state.view.events[-since:]}
        if any(action.id not in recent for action in actions):
            state.rebuild_view()

    def _execute_actions(
        self,
        conversation: LocalConversation,
        action_events: list[ActionEvent],
        on_event: ConversationCallbackType,
    ) -> None:
        """Prepare a batch, emit results, and handle finish."""
        state = conversation.state
        batch = _ActionBatch.prepare(
            action_events,
            state=state,
            executor=self._parallel_executor,
            tool_runner=lambda ae: self._execute_action_event(conversation, ae),
            tools=self.tools_map,
            cancel_token=conversation.cancel_token,
            span_owner=conversation,
        )
        batch.emit(conversation, on_event)
        batch.finalize(
            on_event=on_event,
            check_iterative_refinement=lambda ae: self._check_iterative_refinement(
                conversation, ae
            ),
            mark_finished=lambda: self._mark_conversation_finished(state),
        )

    async def _aexecute_actions(
        self,
        conversation: LocalConversation,
        action_events: list[ActionEvent],
        on_event: ConversationCallbackType,
    ) -> None:
        """Async variant of :meth:`_execute_actions`.

        Each tool call runs in its own thread via
        :meth:`ParallelToolExecutor.aexecute_batch`, giving the event
        loop an ``await`` boundary between every tool invocation.
        """
        state = conversation.state
        # Each tool masks its observation in a worker thread while arun() holds
        # the state lock. A lookup made there may call a server on this event
        # loop that registers secrets on the conversation, which needs that lock
        # (#6642). Resolve lookups first with the lock released, as astep does
        # for agent messages, so masking under the lock finds them cached.
        while True:
            sources = dict(state.secret_registry.secret_sources)
            async with conversation._released_state_lock_during_io():
                await asyncio.to_thread(state.secret_registry.resolve_uncached_values)
            if sources == state.secret_registry.secret_sources:
                break
        batch = await _ActionBatch.aprepare(
            action_events,
            state=state,
            executor=self._parallel_executor,
            tool_runner=lambda ae: self._execute_action_event(conversation, ae),
            tools=self.tools_map,
            cancel_token=conversation.cancel_token,
            span_owner=conversation,
            on_cancel=lambda partial: partial.emit(conversation, on_event),
        )
        batch.emit(conversation, on_event)
        batch.finalize(
            on_event=on_event,
            check_iterative_refinement=lambda ae: self._check_iterative_refinement(
                conversation, ae
            ),
            mark_finished=lambda: self._mark_conversation_finished(state),
        )

    @observe(name="agent.step", ignore_inputs=["state", "on_event"])
    def step(
        self,
        conversation: LocalConversation,
        on_event: ConversationCallbackType,
        on_token: ConversationTokenCallbackType | None = None,
    ) -> None:
        call_context = conversation.get_llm_call_context()
        with (
            llm_call_context_scope(call_context),
            StreamContext.open(conversation, on_token) as stream,
        ):
            self._step(conversation, on_event, stream)

    def _step(
        self,
        conversation: LocalConversation,
        on_event: ConversationCallbackType,
        stream: StreamContext,
    ) -> None:
        state = conversation.state
        # Check for pending actions (implicit confirmation)
        # and execute them before sampling new actions.
        pending_actions = ConversationState.get_unmatched_actions(state.active_branch())
        if pending_actions:
            logger.info(
                "Confirmation mode: Executing %d pending action(s)",
                len(pending_actions),
            )
            self._execute_actions(conversation, pending_actions, on_event)
            self._restore_resumed_batch(state, pending_actions)
            return

        # Check if the last user message was blocked by a UserPromptSubmit hook
        # If so, skip processing and mark conversation as finished
        if state.last_user_message_id is not None:
            reason = state.pop_blocked_message(state.last_user_message_id)
            if reason is not None:
                logger.info(f"User message blocked by hook: {reason}")
                state.transition(
                    ConversationExecutionStatus.FINISHED, "user message blocked by hook"
                )
                return
        elif state.blocked_messages:
            logger.debug(
                "Blocked messages exist but last_user_message_id is None; "
                "skipping hook check for legacy conversation state."
            )

        # Build per-conversation context once and thread it through all
        # LLM calls in this step (avoids shared mutable state on the LLM).
        call_context: LLMCallContext = conversation.get_llm_call_context()

        # Establish route-aware runtime metadata (cached, no I/O on a hit)
        # before the condenser decides a token threshold, so a routed model's
        # real endpoint limit drives condensation on the first step.
        self.llm.resolve_runtime_metadata()

        # Prepare LLM messages from the cached, incrementally-maintained view.
        # See https://github.com/OpenHands/software-agent-sdk/issues/3053.
        _messages_or_condensation = prepare_llm_messages(
            state.view, condenser=self.condenser, llm=self.llm
        )

        # Process condensation event before agent sampels another action
        if isinstance(_messages_or_condensation, Condensation):
            on_event(_messages_or_condensation)
            return

        _messages = _messages_or_condensation
        if self._emit_context_warning(state, on_event):
            _messages = prepare_llm_messages(state.view, llm=self.llm)

        if _should_handle_non_multimodal_image_input(self.llm, _messages):
            if VISION_INSPECT_TOOL_NAME in self.tools_map:
                logger.info(
                    "Image input received by non-vision model %s; exposing "
                    "image references and vision inspection tool",
                    self.llm.model,
                )
                _messages = _replace_images_with_references(_messages)
            elif _latest_user_message_contains_image(_messages):
                logger.info(
                    "Image input received while selected model does not support "
                    "vision: %s",
                    self.llm.model,
                )
                on_event(
                    MessageEvent(
                        source="agent",
                        llm_message=_non_multimodal_image_message(self.llm.model),
                    )
                )
                state.transition(
                    ConversationExecutionStatus.FINISHED,
                    "model cannot read the attached images",
                )
                return
            # Images only in tool observations or older messages, with no
            # vision tool to delegate to: fall through and let the formatter
            # drop the pixels so the turn continues degraded instead of
            # hard-failing (see LLM._validate_image_request).

        logger.debug(
            "Sending messages to LLM: "
            f"{json.dumps([m.model_dump() for m in _messages[1:]], indent=2)}"
        )

        on_event = self._track_request_input(state, on_event)
        try:
            llm_response = self.llm.generate(
                messages=_messages,
                tools=list(self.tools_map.values()),
                store=False,
                add_security_risk_prediction=self.include_security_risk_prediction,
                add_summary=self.include_action_summary,
                on_token=stream.token_callback,
                call_context=call_context,
            )
        except FunctionCallValidationError as e:
            logger.warning(f"LLM generated malformed function call: {e}")
            error_message = MessageEvent(
                source="user",
                llm_message=Message(
                    role="user",
                    content=[TextContent(text=str(e))],
                ),
            )
            on_event(error_message)
            return
        except LLMContentPolicyViolationError as e:
            # Content-policy blocks are deterministic; nudge the model and let the
            # run loop continue instead of emitting a fatal error.
            logger.warning(f"LLM output blocked by content filter: {e}")
            on_event(
                MessageEvent(
                    source="user",
                    llm_message=Message(
                        role="user",
                        content=[
                            TextContent(
                                text=(
                                    "Your previous response was blocked by the "
                                    "model's content filter. Please continue, "
                                    "rephrasing to avoid the flagged content."
                                )
                            )
                        ],
                    ),
                )
            )
            return
        except LLMMalformedConversationHistoryError as e:
            # The provider rejected the current message history as structurally
            # invalid (for example, broken tool_use/tool_result pairing). Route
            # this into condensation recovery, but keep the logs distinct from
            # true context-window exhaustion so upstream event-stream bugs remain
            # visible.
            if (
                self.condenser is not None
                and self.condenser.handles_condensation_requests()
            ):
                logger.warning(
                    "LLM raised malformed conversation history error, "
                    "triggering condensation retry with condensed history: "
                    f"{e}"
                )
                # The incremental view may itself be the source of the
                # malformed history.  Re-derive with full enforcement so
                # the condenser operates on a clean view.
                state.rebuild_view()
                on_event(CondensationRequest())
                return
            logger.warning(
                "LLM raised malformed conversation history error but no "
                "condenser can handle condensation requests. This usually "
                "indicates an upstream event-stream or resume bug: "
                f"{e}"
            )
            raise e
        except LLMContextWindowExceedError as e:
            # If condenser is available and handles requests, trigger condensation
            if (
                self.condenser is not None
                and self.condenser.handles_condensation_requests()
            ):
                logger.warning(
                    "LLM raised context window exceeded error, triggering condensation"
                )
                on_event(CondensationRequest())
                return
            # No condenser available or doesn't handle requests; log helpful warning
            self._log_context_window_exceeded_warning()
            raise e

        # LLMResponse already contains the converted message and metrics snapshot
        message: Message = llm_response.message
        response_type = classify_response(message)

        match response_type:
            case LLMResponseType.TOOL_CALLS:
                if message.chat_replay is not None:
                    message = self._mask_secrets(message, conversation)
                self._handle_tool_calls(
                    message, llm_response, conversation, state, on_event, stream
                )
            case LLMResponseType.CONTENT:
                self._handle_content_response(
                    message, llm_response, conversation, state, on_event, stream
                )
            case LLMResponseType.REASONING_ONLY | LLMResponseType.EMPTY:
                self._handle_no_content_response(
                    message,
                    llm_response,
                    conversation,
                    state,
                    on_event,
                    stream,
                    response_type=response_type,
                )

    @observe(name="agent.astep", ignore_inputs=["state", "on_event"])
    async def astep(
        self,
        conversation: LocalConversation,
        on_event: ConversationCallbackType,
        on_token: ConversationTokenCallbackType | None = None,
    ) -> None:
        """Async variant of :meth:`step`.

        The LLM completion is performed asynchronously via
        :meth:`LLM.agenerate`.  Tool dispatch uses
        :meth:`_aexecute_actions` which runs each tool call in its own
        thread via :func:`asyncio.loop.run_in_executor` and schedules
        parallel calls with :func:`asyncio.gather`, keeping the event
        loop responsive during blocking tool I/O.
        """
        call_context = conversation.get_llm_call_context()
        with (
            llm_call_context_scope(call_context),
            StreamContext.open(conversation, on_token) as stream,
        ):
            await self._astep(conversation, on_event, stream)

    async def _astep(
        self,
        conversation: LocalConversation,
        on_event: ConversationCallbackType,
        stream: StreamContext,
    ) -> None:
        state = conversation.state
        # Check for pending actions (implicit confirmation)
        pending_actions = ConversationState.get_unmatched_actions(state.active_branch())
        if pending_actions:
            logger.info(
                "Confirmation mode: Executing %d pending action(s)",
                len(pending_actions),
            )
            await self._aexecute_actions(conversation, pending_actions, on_event)
            self._restore_resumed_batch(state, pending_actions)
            return

        if state.last_user_message_id is not None:
            reason = state.pop_blocked_message(state.last_user_message_id)
            if reason is not None:
                logger.info(f"User message blocked by hook: {reason}")
                state.transition(
                    ConversationExecutionStatus.FINISHED, "user message blocked by hook"
                )
                return
        elif state.blocked_messages:
            logger.debug(
                "Blocked messages exist but last_user_message_id is None; "
                "skipping hook check for legacy conversation state."
            )

        call_context: LLMCallContext = conversation.get_llm_call_context()

        # Establish route-aware runtime metadata (cached, no I/O on a hit)
        # before the condenser decides a token threshold, so a routed model's
        # real endpoint limit drives condensation on the first step.
        await self.llm.aresolve_runtime_metadata()

        # Prepare LLM messages from the cached, incrementally-maintained view.
        # See https://github.com/OpenHands/software-agent-sdk/issues/3053.
        _messages_or_condensation = await aprepare_llm_messages(
            state.view, condenser=self.condenser, llm=self.llm
        )

        if isinstance(_messages_or_condensation, Condensation):
            on_event(_messages_or_condensation)
            return

        _messages = _messages_or_condensation
        if self._emit_context_warning(state, on_event):
            _messages = prepare_llm_messages(state.view, llm=self.llm)

        if _should_handle_non_multimodal_image_input(self.llm, _messages):
            if VISION_INSPECT_TOOL_NAME in self.tools_map:
                logger.info(
                    "Image input received by non-vision model %s; exposing "
                    "image references and vision inspection tool",
                    self.llm.model,
                )
                _messages = _replace_images_with_references(_messages)
            elif _latest_user_message_contains_image(_messages):
                logger.info(
                    "Image input received while selected model does not support "
                    "vision: %s",
                    self.llm.model,
                )
                on_event(
                    MessageEvent(
                        source="agent",
                        llm_message=_non_multimodal_image_message(self.llm.model),
                    )
                )
                state.transition(
                    ConversationExecutionStatus.FINISHED,
                    "model cannot read the attached images",
                )
                return
            # Images only in tool observations or older messages, with no
            # vision tool to delegate to: fall through and let the formatter
            # drop the pixels so the turn continues degraded instead of
            # hard-failing (see LLM._validate_image_request).

        logger.debug(
            "Sending messages to LLM: "
            f"{json.dumps([m.model_dump() for m in _messages[1:]], indent=2)}"
        )

        on_event = self._track_request_input(state, on_event)
        try:
            # Release the state lock for just the network wait so send_message()
            # and state snapshots aren't blocked for the whole response. No-op
            # unless the run loop holds the lock (e.g. direct astep() in tests).
            async with conversation._released_state_lock_during_io():
                llm_response = await self.llm.agenerate(
                    messages=_messages,
                    tools=list(self.tools_map.values()),
                    store=False,
                    add_security_risk_prediction=self.include_security_risk_prediction,
                    add_summary=self.include_action_summary,
                    on_token=stream.token_callback,
                    call_context=call_context,
                )
        except FunctionCallValidationError as e:
            logger.warning(f"LLM generated malformed function call: {e}")
            error_message = MessageEvent(
                source="user",
                llm_message=Message(
                    role="user",
                    content=[TextContent(text=str(e))],
                ),
            )
            on_event(error_message)
            return
        except LLMContentPolicyViolationError as e:
            # Content-policy blocks are deterministic; nudge the model and let the
            # run loop continue instead of emitting a fatal error.
            logger.warning(f"LLM output blocked by content filter: {e}")
            on_event(
                MessageEvent(
                    source="user",
                    llm_message=Message(
                        role="user",
                        content=[
                            TextContent(
                                text=(
                                    "Your previous response was blocked by the "
                                    "model's content filter. Please continue, "
                                    "rephrasing to avoid the flagged content."
                                )
                            )
                        ],
                    ),
                )
            )
            return
        except LLMMalformedConversationHistoryError as e:
            # The provider rejected the current message history as
            # structurally invalid (for example, broken
            # tool_use/tool_result pairing).  Route this into
            # condensation recovery, but keep the logs distinct from
            # true context-window exhaustion so upstream event-stream
            # bugs remain visible.
            if (
                self.condenser is not None
                and self.condenser.handles_condensation_requests()
            ):
                logger.warning(
                    "LLM raised malformed conversation history error, "
                    "triggering condensation retry with condensed "
                    "history: %s",
                    e,
                )
                # Mirror step(): re-derive the cached view with full
                # enforcement before the condensation retry.
                state.rebuild_view()
                on_event(CondensationRequest())
                return
            logger.warning(
                "LLM raised malformed conversation history error but "
                "no condenser can handle condensation requests. This "
                "usually indicates an upstream event-stream or resume "
                "bug: %s",
                e,
            )
            raise e
        except LLMContextWindowExceedError as e:
            # If condenser is available and handles requests, trigger
            # condensation
            if (
                self.condenser is not None
                and self.condenser.handles_condensation_requests()
            ):
                logger.warning(
                    "LLM raised context window exceeded error, triggering condensation"
                )
                on_event(CondensationRequest())
                return
            # No condenser available; log helpful warning
            self._log_context_window_exceeded_warning()
            raise e

        message: Message = llm_response.message
        response_type = classify_response(message)
        if (
            response_type is not LLMResponseType.TOOL_CALLS
            or message.chat_replay is not None
        ):
            # Resolve outside the event loop and state lock. A lookup may call
            # this server, and update_secrets() may register another source while
            # we await it. Repeat until the registry is stable under the lock.
            while True:
                sources = dict(state.secret_registry.secret_sources)
                async with conversation._released_state_lock_during_io():
                    message = await asyncio.to_thread(
                        self._mask_secrets, message, conversation
                    )
                if sources == state.secret_registry.secret_sources:
                    break

        match response_type:
            case LLMResponseType.TOOL_CALLS:
                await self._ahandle_tool_calls(
                    message, llm_response, conversation, state, on_event, stream
                )
            case LLMResponseType.CONTENT:
                self._handle_content_response(
                    message,
                    llm_response,
                    conversation,
                    state,
                    on_event,
                    stream,
                    mask_secrets=False,
                )
            case LLMResponseType.REASONING_ONLY | LLMResponseType.EMPTY:
                self._handle_no_content_response(
                    message,
                    llm_response,
                    conversation,
                    state,
                    on_event,
                    stream,
                    response_type=response_type,
                    mask_secrets=False,
                )

    def _requires_user_confirmation(
        self,
        state: ConversationState,
        action_events: list[ActionEvent],
        on_event: ConversationCallbackType | None = None,
    ) -> bool:
        """Analyze actions and record the verdict before applying the policy."""
        risks, event = self._analyze_for_confirmation(state, action_events)
        if event is not None and on_event is not None:
            on_event(state.secret_registry.mask_secrets_in_model(event))
        return self._set_confirmation_status(state, risks)

    async def _arequires_user_confirmation(
        self,
        conversation: LocalConversation,
        state: ConversationState,
        action_events: list[ActionEvent],
        on_event: ConversationCallbackType,
    ) -> bool:
        """Resolve audit secrets without blocking the loop or holding state."""
        risks, event = self._analyze_for_confirmation(state, action_events)
        if event is not None:
            while True:
                sources = dict(state.secret_registry.secret_sources)
                async with conversation._released_state_lock_during_io():
                    event = await asyncio.to_thread(
                        state.secret_registry.mask_secrets_in_model, event
                    )
                if sources == state.secret_registry.secret_sources:
                    break
            on_event(event)
        return self._set_confirmation_status(state, risks)

    def _analyze_for_confirmation(
        self, state: ConversationState, action_events: list[ActionEvent]
    ) -> tuple[list[risk.SecurityRisk], SecurityAnalysisEvent | None]:
        # A single `FinishAction` or `ThinkAction` never requires confirmation,
        # nor does a single call that only ends the turn (`ask_user`): it asks
        # the user, so confirming it would be asking twice.
        if len(action_events) == 1 and (
            isinstance(action_events[0].action, (FinishAction, ThinkAction))
            or self._only_ends_turn(action_events[0])
        ):
            return [], None

        if not action_events:
            return [], None

        if state.security_analyzer is None:
            return [risk.SecurityRisk.UNKNOWN] * len(action_events), None

        analyses = state.security_analyzer.analyze_actions(action_events)
        event = SecurityAnalysisEvent(
            analyzer=state.security_analyzer.__class__.__name__,
            policy=state.confirmation_policy.__class__.__name__,
            risks={action.id: analysis.risk for action, analysis in analyses},
            details={
                action.id: analysis.details
                for action, analysis in analyses
                if analysis.details is not None
            },
        )
        return [analysis.risk for _, analysis in analyses], event

    def _only_ends_turn(self, action_event: ActionEvent) -> bool:
        """Whether the call is to a read-only tool that ends the turn."""
        tool = self.tools_map.get(action_event.tool_name)
        return (
            tool is not None
            and tool.ends_turn
            and tool.annotations is not None
            and tool.annotations.readOnlyHint is True
        )

    @staticmethod
    def _set_confirmation_status(
        state: ConversationState, risks: list[risk.SecurityRisk]
    ) -> bool:
        if any(state.confirmation_policy.should_confirm(risk) for risk in risks):
            state.transition(
                ConversationExecutionStatus.WAITING_FOR_CONFIRMATION,
                "action needs user confirmation",
            )
            return True

        return False

    def _extract_security_risk(
        self,
        arguments: dict,
        read_only_tool: bool,
        security_analyzer: analyzer.SecurityAnalyzerBase | None = None,
    ) -> risk.SecurityRisk:
        raw = arguments.pop("security_risk", None)

        # Default risk value for action event
        # Tool is marked as read-only so security risk can be ignored
        if read_only_tool:
            return risk.SecurityRisk.UNKNOWN

        # When no security analyzer is configured, ignore any security_risk field
        # from LLM and return UNKNOWN. This ensures that security_risk is only
        # evaluated when a security analyzer is explicitly set.
        if security_analyzer is None:
            return risk.SecurityRisk.UNKNOWN

        # security_risk is optional: if the LLM omits it, default to UNKNOWN.
        if raw is None:
            return risk.SecurityRisk.UNKNOWN

        # Raises exception if invalid risk enum passed by LLM
        security_risk = risk.SecurityRisk(raw)
        return security_risk

    def _extract_summary(
        self,
        tool_name: str,
        arguments: dict,
        tool: ToolDefinition | None = None,
    ) -> str:
        """Extract and validate the summary field from tool arguments.

        Summary field is always requested but optional - if LLM doesn't provide
        it or provides invalid data, we generate a default summary using the
        tool name and arguments.

        When the tool's own schema declares ``summary`` as a real parameter
        (e.g. Jira's ticket title), the value is **read but not removed** so
        that ``action_from_arguments`` validation still succeeds.  The tool's
        own ``summary`` value is reused as the event-level summary because it
        is usually descriptive (e.g. a Jira ticket title).

        Args:
            tool_name: Name of the tool being called
            arguments: Dictionary of tool arguments from LLM
            tool: The tool definition (used to check if "summary" is a
                declared parameter of the tool's schema)

        Returns:
            The summary string - either from LLM or a default generated one
        """
        if tool is not None and _tool_has_summary_param(tool):
            # "summary" belongs to the tool — read it but don't pop it.
            # Reuse the tool's own value as the event summary (e.g. a Jira
            # ticket title is a reasonable description of the action).
            summary = arguments.get("summary")
            if isinstance(summary, str) and summary.strip():
                return summary.strip()
            args_str = json.dumps(arguments)
            return f"{tool_name}: {args_str}"

        summary = arguments.pop("summary", None)

        # If valid summary provided by LLM, use it
        if summary is not None and isinstance(summary, str) and summary.strip():
            return summary

        # Generate default summary: {tool_name}: {arguments}
        args_str = json.dumps(arguments)
        return f"{tool_name}: {args_str}"

    def _emit_tool_error(
        self,
        *,
        error: str,
        tool_name: str,
        span_name: str,
        conversation: LocalConversation,
        tool_call: MessageToolCall,
        llm_response_id: str,
        on_event: ConversationCallbackType,
        thought: list[TextContent] | None = None,
        chat_replay: ChatReplay | None = None,
        reasoning_content: str | None = None,
        thinking_blocks: list[ThinkingBlock | RedactedThinkingBlock] | None = None,
        responses_reasoning_item: ReasoningItemModel | None = None,
        stream: StreamContext | None = None,
        validation_errors: list[ToolValidationError] | None = None,
    ) -> None:
        try:
            json.loads(tool_call.arguments)
        except json.JSONDecodeError:
            tool_call = tool_call.model_copy(
                update={
                    "arguments": json.dumps(
                        {
                            "_openhands_malformed_tool_call": True,
                            "error": error,
                        }
                    )
                }
            )

        minted: dict[str, Any] = {}
        if stream is not None and (item_id := stream.claim()):
            minted["id"] = item_id
        tc_event = ActionEvent(
            **minted,
            source="agent",
            thought=thought or [],
            chat_replay=chat_replay,
            reasoning_content=reasoning_content,
            thinking_blocks=thinking_blocks or [],
            responses_reasoning_item=responses_reasoning_item,
            tool_call=tool_call,
            tool_name=tool_call.name,
            tool_call_id=tool_call.id,
            llm_response_id=llm_response_id,
            action=None,
        )
        on_event(tc_event)
        if stream is not None and minted:
            stream.commit()
        error_event = AgentErrorEvent(
            error=error,
            action_id=tc_event.id,
            tool_name=tool_name,
            tool_call_id=tool_call.id,
            classification=AGENT_OUTCOME,
            validation_errors=validation_errors,
        )
        record_tool_result(
            conversation,
            name=span_name,
            tool_call_id=tool_call.id,
            tool_input=tool_call,
            tool_output=error_event.to_llm_message(),
        )
        on_event(error_event)

    def _get_action_event(
        self,
        tool_call: MessageToolCall,
        conversation: LocalConversation,
        llm_response_id: str,
        on_event: ConversationCallbackType,
        security_analyzer: analyzer.SecurityAnalyzerBase | None = None,
        thought: list[TextContent] | None = None,
        chat_replay: ChatReplay | None = None,
        reasoning_content: str | None = None,
        thinking_blocks: list[ThinkingBlock | RedactedThinkingBlock] | None = None,
        responses_reasoning_item: ReasoningItemModel | None = None,
        stream: StreamContext | None = None,
    ) -> ActionEvent | None:
        """Converts a tool call into an ActionEvent, validating arguments.

        NOTE: state will be mutated in-place.
        """
        # Track the originally-requested tool name (before normalization) for
        # error messages when the tool is not found or validation fails.
        requested_tool_name = tool_call.name
        tool: ToolDefinition | None = None
        # Store the normalized tool call to persist correct name/args in events.
        normalized_tool_call = tool_call
        arguments: dict[str, object] | None = None

        security_risk: risk.SecurityRisk = risk.SecurityRisk.UNKNOWN
        try:
            # Parse arguments inside the try block so JSONDecodeError is caught.
            arguments = parse_tool_call_arguments(tool_call.arguments)

            # Normalize tool call (handles aliasing, terminal fallback, etc.)
            tool_name, arguments = normalize_tool_call(
                requested_tool_name,
                arguments,
                self.tools_map.keys(),
            )

            tool = self.tools_map.get(tool_name, None)
            if tool is None:
                available = list(self.tools_map.keys())
                err = f"Tool '{tool_name}' not found. Available: {available}"
                logger.error(err)
                self._emit_tool_error(
                    error=err,
                    tool_name=tool_name,
                    span_name="InvalidToolCall",
                    conversation=conversation,
                    tool_call=tool_call,
                    llm_response_id=llm_response_id,
                    on_event=on_event,
                    thought=thought,
                    chat_replay=chat_replay,
                    reasoning_content=reasoning_content,
                    thinking_blocks=thinking_blocks,
                    responses_reasoning_item=responses_reasoning_item,
                    stream=stream,
                )
                return

            arguments = fix_malformed_tool_arguments(arguments, tool.action_type)
            if tool.response_schema is not None:
                arguments = fix_malformed_tool_arguments(
                    arguments, tool.response_schema
                )
            normalized_tool_call = tool_call.model_copy(
                update={
                    "name": tool_name,
                    "arguments": json.dumps(arguments),
                }
            )
            security_risk = self._extract_security_risk(
                arguments,
                tool.annotations.readOnlyHint if tool.annotations else False,
                security_analyzer,
            )
            assert "security_risk" not in arguments, (
                "Unexpected 'security_risk' key found in tool arguments"
            )

            summary = self._extract_summary(tool.name, arguments, tool=tool)

            action: Action = tool.action_from_arguments(arguments)

        except (ValueError, json.JSONDecodeError, ValidationError) as e:
            # normalize_tool_call or Pydantic validation raised an error.
            # Build concise error message with parameter names only (not values).
            # Try to extract keys for the error message, but gracefully handle
            # truly unparseable JSON by showing "unparseable JSON" instead.

            # When normalize_tool_call raises about file_editor "Cannot infer",
            # the error message contains the alias target (e.g. "file_editor"),
            # not the original tool name. Extract it so error messages match.
            err_str = str(e)
            display_tool_name = requested_tool_name
            if "Cannot infer" in err_str:
                match = re.search(r"for tool '([^']+)'", err_str)
                if match:
                    display_tool_name = match.group(1)

            keys = list(arguments.keys()) if isinstance(arguments, dict) else None
            params = (
                f"Parameters provided: {keys}"
                if keys is not None
                else "Arguments: unparseable JSON"
            )
            err = f"Error validating tool '{display_tool_name}': {e}. {params}"
            self._emit_tool_error(
                error=err,
                tool_name=display_tool_name,
                span_name=(tool.action_type.__name__ if tool else "InvalidToolCall"),
                conversation=conversation,
                tool_call=tool_call,
                llm_response_id=llm_response_id,
                on_event=on_event,
                thought=thought,
                chat_replay=chat_replay,
                reasoning_content=reasoning_content,
                thinking_blocks=thinking_blocks,
                responses_reasoning_item=responses_reasoning_item,
                stream=stream,
                validation_errors=(
                    [
                        ToolValidationError(type=detail["type"], loc=detail["loc"])
                        for detail in e.errors(
                            include_url=False,
                            include_context=False,
                            include_input=False,
                        )
                    ]
                    if isinstance(e, ValidationError)
                    else None
                ),
            )
            return

        # Create initial action event. Claimed here rather than at the call
        # site so an error path, which never builds this event, leaves the slot
        # open for the abort in StreamContext.__exit__.
        minted: dict[str, Any] = {}
        if stream is not None and (item_id := stream.claim()):
            minted["id"] = item_id

        action_event = ActionEvent(
            **minted,
            action=action,
            thought=thought or [],
            chat_replay=chat_replay,
            reasoning_content=reasoning_content,
            thinking_blocks=thinking_blocks or [],
            responses_reasoning_item=responses_reasoning_item,
            tool_name=tool.name,
            tool_call_id=normalized_tool_call.id,
            tool_call=normalized_tool_call,
            llm_response_id=llm_response_id,
            security_risk=security_risk,
            summary=summary,
        )

        # Run critic evaluation if configured
        if self._should_evaluate_with_critic(action):
            critic_result = self._evaluate_with_critic(conversation, action_event)
            if critic_result is not None:
                # Create new event with critic result
                action_event = action_event.model_copy(
                    update={"critic_result": critic_result}
                )

        on_event(action_event)
        if stream is not None and minted:
            stream.commit()
        return action_event

    def _execute_action_event(
        self,
        conversation: LocalConversation,
        action_event: ActionEvent,
    ) -> list[Event]:
        """Execute a single tool and return the resulting events.

        Called from parallel threads by _execute_actions. This method must
        not mutate shared conversation state (blocked_actions,
        execution_status) — those transitions are handled by the caller
        on the main thread.

        Note: the tool itself receives ``conversation`` and may mutate it
        (e.g. filesystem, working directory). Thread safety of individual
        tools is the tool's responsibility.

        Returns a list of events (observation or error). Events are NOT
        emitted here — the caller is responsible for emitting them in order.
        """
        tool = self.tools_map.get(action_event.tool_name, None)
        if tool is None:
            raise RuntimeError(
                f"Tool '{action_event.tool_name}' not found. This should not happen "
                "as it was checked earlier."
            )

        # Execute actions!
        try:
            if should_enable_observability():
                tool_name = extract_action_name(action_event)
                observation: Observation = observe(
                    name=tool_name,
                    span_type="TOOL",
                    # Only the action is input; the conversation would serialize
                    # as a bare object repr carrying a memory address.
                    ignore_inputs=["conversation"],
                    metadata={"tool_call_id": action_event.tool_call.id},
                )(tool)(action_event.action, conversation)
            else:
                observation = tool(action_event.action, conversation)
            assert isinstance(observation, Observation), (
                f"Tool '{tool.name}' executor must return an Observation"
            )
        except ValueError as e:
            # Tool execution raised a ValueError (e.g., invalid argument combination)
            # Convert to AgentErrorEvent so the agent can correct itself
            err = f"Error executing tool '{tool.name}': {e}"
            logger.warning(err)
            error_event = AgentErrorEvent(
                error=err,
                action_id=action_event.id,
                tool_name=tool.name,
                tool_call_id=action_event.tool_call.id,
                classification=AGENT_OUTCOME,
            )
            return [error_event]

        obs_event = ObservationEvent(
            observation=observation,
            action_id=action_event.id,
            tool_name=tool.name,
            tool_call_id=action_event.tool_call.id,
        )
        return [obs_event, *observation.follow_up_events()]

    def _maybe_emit_vllm_tokens(
        self, llm_response: LLMResponse, on_event: ConversationCallbackType
    ) -> None:
        if (
            "return_token_ids" in self.llm.litellm_extra_body
        ) and self.llm.litellm_extra_body["return_token_ids"]:
            token_event = TokenEvent(
                source="agent",
                prompt_token_ids=llm_response.raw_response["prompt_token_ids"],
                response_token_ids=llm_response.raw_response["choices"][0][
                    "provider_specific_fields"
                ]["token_ids"],
            )
            on_event(token_event)

    def _log_context_window_exceeded_warning(self) -> None:
        """Log a helpful warning when context window is exceeded without a condenser."""
        if self.condenser is None:
            situation = (
                "The LLM's context window has been exceeded, but no condenser is "
                "configured."
            )
            config = f"  • Condenser: None\n  • LLM Model: {self.llm.model}"
            advice = (
                "To prevent this error, configure a condenser to automatically "
                "summarize\n"
                "conversation history when it gets too long."
            )
        else:
            condenser_type = type(self.condenser).__name__
            handles_requests = self.condenser.handles_condensation_requests()
            condenser_config = self.condenser.model_dump(
                exclude={"llm"}, exclude_none=True
            )
            condenser_llm_obj = self.condenser.get_llm()
            condenser_llm = (
                condenser_llm_obj.model if condenser_llm_obj is not None else "N/A"
            )

            situation = "The LLM's context window has been exceeded."
            config = (
                f"  • Condenser Type: {condenser_type}\n"
                f"  • Handles Condensation Requests: {handles_requests}\n"
                f"  • Condenser LLM: {condenser_llm}\n"
                f"  • Agent LLM Model: {self.llm.model}\n"
                f"  • Condenser Config: {json.dumps(condenser_config, indent=4)}"
            )
            advice = (
                "Your condenser is configured but does not handle condensation "
                "requests\n"
                "(handles_condensation_requests() returned False).\n"
                "\n"
                "To fix this:\n"
                "  1. Use LLMSummarizingCondenser which handles condensation "
                "requests, OR\n"
                "  2. Implement handles_condensation_requests() in your custom "
                "condenser"
            )

        logger.warning(
            "\n"
            "=" * 80 + "\n"
            "⚠️  CONTEXT WINDOW EXCEEDED ERROR\n"
            "=" * 80 + "\n"
            "\n"
            f"{situation}\n"
            "\n"
            "Current configuration:\n"
            f"{config}\n"
            "\n"
            f"{advice}\n"
            "\n"
            "Example configuration:\n"
            "\n"
            "  from openhands.sdk import Agent, LLM\n"
            "  from openhands.sdk.context.condenser import "
            "LLMSummarizingCondenser\n"
            "\n"
            "  agent = Agent(\n"
            "      llm=LLM(model='your-model'),\n"
            "      condenser=LLMSummarizingCondenser(\n"
            "          llm=LLM(model='your-model'),\n"
            "          max_size=240,\n"
            "          keep_first=2\n"
            "      )\n"
            "  )\n"
            "\n"
            "For more information, see: "
            "https://docs.openhands.dev/sdk/guides/context-condenser\n"
            "=" * 80
        )
