import contextlib
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TypeVar, cast

from openhands.sdk.conversation.conversation_stats import ConversationStats
from openhands.sdk.conversation.events_list_base import EventsListBase
from openhands.sdk.conversation.queued_message import MessageDelivery, QueuedMessage
from openhands.sdk.conversation.secret_registry import SecretValue
from openhands.sdk.conversation.types import (
    ConversationCallbackType,
    ConversationID,
    ConversationTokenCallbackType,
    TraceMetadataValue,
)
from openhands.sdk.event.types import EventID
from openhands.sdk.llm.llm import LLM
from openhands.sdk.llm.message import Message
from openhands.sdk.observability.laminar import (
    RootSpan,
    default_observability_span_name_from_env,
    end_root_span,
    merge_observability_metadata,
    observability_parent_span_context_from_env,
    should_enable_observability,
    start_child_span,
    start_root_span,
)
from openhands.sdk.security.analyzer import SecurityAnalyzerBase
from openhands.sdk.security.confirmation_policy import (
    ConfirmationPolicyBase,
    NeverConfirm,
)
from openhands.sdk.tool.schema import Action, Observation
from openhands.sdk.workspace.base import BaseWorkspace


def _conversation_tag_attributes(
    tags: Mapping[str, str] | None,
) -> dict[str, str] | None:
    if not tags:
        return None
    return {f"conversation.tags.{key}": value for key, value in tags.items()}


if TYPE_CHECKING:
    from openhands.sdk.agent.base import AgentBase
    from openhands.sdk.conversation.secret_registry import SecretRegistry
    from openhands.sdk.conversation.state import ConversationExecutionStatus
    from openhands.sdk.hooks import HookConfig


CallbackType = TypeVar(
    "CallbackType",
    ConversationCallbackType,
    ConversationTokenCallbackType,
)


class ConversationStateProtocol(Protocol):
    """Protocol defining the interface for conversation state objects."""

    @property
    def id(self) -> ConversationID:
        """The conversation ID."""
        ...

    @property
    def events(self) -> EventsListBase:
        """Access to the events list."""
        ...

    @property
    def execution_status(self) -> "ConversationExecutionStatus":
        """The current conversation execution status."""
        ...

    @property
    def confirmation_policy(self) -> ConfirmationPolicyBase:
        """The confirmation policy."""
        ...

    @property
    def security_analyzer(self) -> SecurityAnalyzerBase | None:
        """The security analyzer."""
        ...

    @property
    def activated_knowledge_skills(self) -> list[str]:
        """List of activated knowledge skills."""
        ...

    @property
    def invoked_skills(self) -> list[str]:
        """Names of progressive-disclosure skills explicitly invoked."""
        ...

    @property
    def queued_messages(self) -> list[QueuedMessage]:
        """Messages waiting for the current turn to end, oldest first."""
        ...

    @property
    def workspace(self) -> BaseWorkspace:
        """The workspace for agent operations and tool execution."""
        ...

    @property
    def persistence_dir(self) -> str | None:
        """The persistence directory from the FileStore.

        If None, it means the conversation is not being persisted.
        """
        ...

    @property
    def agent(self) -> "AgentBase":
        """The agent running in the conversation."""
        ...

    @property
    def stats(self) -> ConversationStats:
        """The conversation statistics."""
        ...

    @property
    def hook_config(self) -> "HookConfig | None":
        """The hook configuration for this conversation."""
        ...

    @property
    def secret_registry(self) -> "SecretRegistry":
        """The secret registry for this conversation."""
        ...


class BaseConversation(ABC):
    """Abstract base class for conversation implementations.

    This class defines the interface that all conversation implementations must follow.
    Conversations manage the interaction between users and agents, handling message
    exchange, execution control, and state management.
    """

    _cleanup_initiated: bool = False
    _cleanup_complete: bool = False
    _hook_processor: Any = None

    def __init__(self) -> None:
        """Initialize the base conversation with span tracking."""
        self._span_ended = False
        self._cleanup_initiated = False
        self._cleanup_complete = False
        self._hook_processor = None
        # Owned root span. The ``observe`` decorator looks up this attribute
        # (by name ``_observability_root_span``) on ``self`` at every entry
        # point and re-attaches it via ``Laminar.use_span`` so that nested
        # spans correctly join the conversation trace even when the method
        # is called from a different asyncio task or thread than the one
        # that constructed the conversation.
        self._observability_root_span: RootSpan | None = None

    @property
    def cleanup_initiated(self) -> bool:
        """Whether conversation cleanup has started."""
        return self._cleanup_initiated

    @property
    def cleanup_complete(self) -> bool:
        """Whether conversation cleanup has finished."""
        return self._cleanup_complete

    @property
    def hook_processor(self) -> Any:
        """The active hook processor for the conversation, if configured."""
        return self._hook_processor

    def _start_observability_span(
        self,
        session_id: str,
        span_name: str = "conversation",
        user_id: str | None = None,
        metadata: dict[str, TraceMetadataValue] | None = None,
        tags: list[str] | None = None,
        conversation_tags: Mapping[str, str] | None = None,
        parent_span_context: str | None = None,
    ) -> None:
        """Start a per-conversation observability root span.

        Args:
            session_id: The session ID to associate with the trace
            span_name: Optional child span name to emit under the conversation root.
            user_id: Optional user ID to associate with the trace
            metadata: Optional trace-level metadata to attach to observability backends
            tags: Optional span tags to attach to the conversation root span
            conversation_tags: Optional conversation tags to add as root span attributes
        """
        if not should_enable_observability():
            return
        if self._observability_root_span is not None:
            # Idempotent: never start two roots for one conversation.
            return
        default_span_name = default_observability_span_name_from_env()
        if default_span_name and span_name == "conversation":
            span_name = default_span_name

        metadata = merge_observability_metadata(metadata)
        attributes: dict[str, TraceMetadataValue] = dict(metadata)
        tag_attributes = _conversation_tag_attributes(conversation_tags)
        if tag_attributes:
            attributes.update(tag_attributes)
        self._observability_root_span = start_root_span(
            "conversation",
            session_id=session_id,
            user_id=user_id,
            metadata=metadata,
            tags=tags,
            attributes=attributes,
            parent_span_context=parent_span_context
            or observability_parent_span_context_from_env(),
        )
        if span_name != "conversation":
            start_child_span(self._observability_root_span, span_name, tags=tags)

    def _end_observability_span(self) -> None:
        """End the observability span if it hasn't been ended already."""
        if self._span_ended:
            return
        if self._observability_root_span is not None:
            end_root_span(self._observability_root_span)
        self._observability_root_span = None
        self._span_ended = True

    @property
    @abstractmethod
    def id(self) -> ConversationID: ...

    @property
    @abstractmethod
    def state(self) -> ConversationStateProtocol: ...

    @property
    @abstractmethod
    def conversation_stats(self) -> ConversationStats: ...

    @abstractmethod
    def send_message(
        self,
        message: str | Message,
        sender: str | None = None,
        delivery: MessageDelivery = "steer",
    ) -> None:
        """Send a message to the agent.

        Args:
            message: Either a string (which will be converted to a user message)
                    or a Message object
            sender: Optional identifier of the sender. Can be used to track
                   message origin in multi-agent scenarios. For example, when
                   one agent delegates to another, the sender can be set to
                   identify which agent is sending the message.
            delivery: When a message sent while the agent works reaches it:
                   ``"steer"`` (after the current step), ``"queue"`` (after
                   the turn ends, held in ``state.queued_messages``) or
                   ``"interrupt"`` (now, cancelling the running step). See
                   :data:`~openhands.sdk.conversation.queued_message.MessageDelivery`.
        """
        ...

    def remove_queued_message(self, queued_message_id: str) -> bool:
        """Drop a queued message before it is sent.

        Returns:
            Whether a queued message with that id was found and removed.
        """
        raise NotImplementedError

    def send_queued_message_now(self, queued_message_id: str) -> bool:
        """Take a queued message out of the queue and steer it now.

        Like ``send_message(..., delivery="steer")``: it reaches a running
        agent after its current step; an idle conversation needs ``run()``.

        Returns:
            Whether a queued message with that id was found and sent.
        """
        raise NotImplementedError

    @abstractmethod
    def run(self) -> None:
        """Execute the agent to process messages and perform actions.

        This method runs the agent until it finishes processing the current
        message or reaches the maximum iteration limit.

        When the run ends because the iteration limit is reached
        (``ERROR``) or the agent is stuck (``STUCK``), the implementations
        differ: ``LocalConversation.run()`` returns and leaves that status in
        ``state.execution_status``, while ``RemoteConversation.run()`` raises
        :class:`ConversationRunError`. Errors raised during the run, such as
        LLM errors, raise ``ConversationRunError`` in both.
        """
        ...

    async def arun(self) -> None:
        """Async variant of :meth:`run`.

        Default implementation delegates to the synchronous ``run()``.
        Subclasses (e.g., :class:`LocalConversation`) should override this
        to use async agent steps for non-blocking LLM I/O.
        """
        self.run()

    @contextlib.asynccontextmanager
    async def _released_state_lock_during_io(self) -> AsyncIterator[None]:
        """Release any run-loop state lock across an awaited LLM call.

        No-op by default; :class:`LocalConversation` overrides it.
        """
        yield

    @abstractmethod
    def set_confirmation_policy(self, policy: ConfirmationPolicyBase) -> None:
        """Set the confirmation policy for the conversation."""
        ...

    @abstractmethod
    def set_security_analyzer(self, analyzer: SecurityAnalyzerBase | None) -> None:
        """Set the security analyzer for the conversation."""
        ...

    @property
    def confirmation_policy_active(self) -> bool:
        return not isinstance(self.state.confirmation_policy, NeverConfirm)

    @property
    def is_confirmation_mode_active(self) -> bool:
        """Check if confirmation mode is active.

        Returns True if BOTH conditions are met:
        1. The conversation state has a security analyzer set (not None)
        2. The confirmation policy is active

        """
        return (
            self.state.security_analyzer is not None and self.confirmation_policy_active
        )

    @abstractmethod
    def reject_pending_actions(
        self, reason: str = "User rejected the action"
    ) -> None: ...

    def respond_to_confirmation(
        self, accept: bool, reason: str = "User rejected the action"
    ) -> None:
        """Answer the tool calls waiting for confirmation with your decision.

        Accepting runs the conversation, as :meth:`run` does, and returns when
        that run returns. Rejecting gives each waiting call a
        ``UserRejectObservation`` with ``reason`` and does not run it.

        ``LocalConversation`` and ``RemoteConversation`` also record the
        decision as a ``ConfirmationDecisionEvent``. It says what you allowed;
        the calls' observations and errors show what ran. This default, for
        other subclasses, records nothing.
        """
        if accept:
            self.run()
        else:
            self.reject_pending_actions(reason)

    @abstractmethod
    def pause(self) -> None: ...

    def interrupt(self) -> None:
        """Immediately cancel an in-flight ``arun()`` LLM call.

        Unlike :meth:`pause`, which lets the current step finish,
        ``interrupt()`` cancels the asyncio task that is driving
        ``arun()``, so the cancellation takes effect at the very next
        ``await`` boundary — typically inside the streaming HTTP read.

        If no async run is in progress (e.g. the synchronous ``run()`` is
        active instead), the call silently falls back to :meth:`pause`.

        After an interrupt the conversation status is set to ``PAUSED``
        and an :class:`~openhands.sdk.event.InterruptEvent` is emitted,
        so the conversation can be resumed with a subsequent ``run()``
        or ``arun()`` call.
        """
        # Default: fall back to pause for subclasses that don't override.
        self.pause()

    @abstractmethod
    def update_secrets(self, secrets: Mapping[str, SecretValue]) -> None: ...

    @abstractmethod
    def close(self) -> None: ...

    @abstractmethod
    def generate_title(self, llm: LLM | None = None, max_length: int = 50) -> str:
        """Generate a title for the conversation based on the first user message.

        Args:
            llm: Optional LLM to use for title generation. If not provided,
                 uses the agent's LLM.
            max_length: Maximum length of the generated title.

        Returns:
            A generated title for the conversation.

        Raises:
            ValueError: If no user messages are found in the conversation.
        """
        ...

    @staticmethod
    def get_persistence_dir(
        persistence_base_dir: str | Path, conversation_id: ConversationID
    ) -> str:
        """Get the persistence directory for the conversation.

        Args:
            persistence_base_dir: Base directory for persistence. Can be a string
                path or Path object.
            conversation_id: Unique conversation ID.

        Returns:
            String path to the conversation-specific persistence directory.
            Always returns a normalized string path even if a Path was provided.
        """
        return str(Path(persistence_base_dir) / conversation_id.hex)

    @abstractmethod
    def ask_agent(self, question: str) -> str:
        """Ask the agent a simple, stateless question and get a direct LLM response.

        This bypasses the normal conversation flow and does **not** modify, persist,
        or become part of the conversation state. The request is not remembered by
        the main agent, no events are recorded, and execution status is untouched.
        It is also thread-safe and may be called while `conversation.run()` is
        executing in another thread.

        Args:
            question: A simple string question to ask the agent

        Returns:
            A string response from the agent
        """
        ...

    @abstractmethod
    def condense(self) -> None:
        """Force condensation of the conversation history.

        This method uses the existing condensation request pattern to trigger
        condensation. It adds a CondensationRequest event to the conversation
        and forces the agent to take a single step to process it.

        The condensation will be applied immediately and will modify the conversation
        state by adding a condensation event to the history.

        Raises:
            ValueError: If no condenser is configured or the condenser doesn't
                       handle condensation requests.
        """
        ...

    @abstractmethod
    def execute_tool(self, tool_name: str, action: Action) -> Observation:
        """Execute a tool directly without going through the agent loop.

        This method allows executing tools before or outside of the normal
        conversation.run() flow. It handles agent initialization automatically,
        so tools can be executed before the first run() call.

        Note: This method bypasses the agent loop, including confirmation
        policies and security analyzer checks. Callers are responsible for
        applying any safeguards before executing potentially destructive tools.

        This is useful for:
        - Pre-run setup operations (e.g., indexing repositories)
        - Manual tool execution for environment setup
        - Testing tool behavior outside the agent loop

        Args:
            tool_name: The name of the tool to execute (e.g., "sleeptime_compute")
            action: The action to pass to the tool executor

        Returns:
            The observation returned by the tool execution

        Raises:
            KeyError: If the tool is not found in the agent's tools
            NotImplementedError: If the tool has no executor
        """
        ...

    def load_plugin(self, plugin_ref: str) -> None:
        """Load a plugin from a registered marketplace.

        Implementations that support marketplace-registered plugins resolve the
        reference against the conversation agent's registered marketplaces and
        merge the plugin's skills, hooks, and MCP configuration into the agent.

        Args:
            plugin_ref: Plugin reference, either ``plugin-name`` or
                ``plugin-name@marketplace-name``.
        """
        raise NotImplementedError("This conversation does not support loading plugins")

    @abstractmethod
    def fork(
        self,
        *,
        conversation_id: ConversationID | None = None,
        agent: "AgentBase | None" = None,
        title: str | None = None,
        tags: dict[str, str] | None = None,
        reset_metrics: bool = True,
        from_event_id: EventID | None = None,
    ) -> "BaseConversation":
        """Deep-copy this conversation with a new ID.

        Events are copied so the source remains immutable. The fork starts
        in ``execution_status='idle'``; calling ``run()`` resumes from the
        copied state — meaning the agent has full event memory of the source.

        Args:
            conversation_id: ID for the forked conversation (auto-generated
                if ``None``).
            agent: Agent for the fork. Defaults to a deep-copy of the
                source agent.
            title: Honoured by ``RemoteConversation`` (passed to the agent
                server which stores it on ``StoredConversation``); accepted
                but ignored by ``LocalConversation``, which has no title
                field.
            tags: Optional tags for the forked conversation.
            reset_metrics: If ``True`` (default), cost/token stats start
                fresh on the fork.
            from_event_id: If set, copy only the branch up to this event and set
                the fork's HEAD there. If ``None`` (default), full copy.

        Returns:
            A new conversation that shares the same event history but has
            its own identity and independent state going forward.
        """
        ...

    @abstractmethod
    def navigate_to(self, event_id: EventID | None) -> None:
        """Move the conversation HEAD to an existing event within this conversation.

        Re-roots the active branch in place: the agent's next context becomes
        ``path_to_root(event_id)``. All branches stay on disk; unlike
        :meth:`fork`, no new conversation is created.

        Args:
            event_id: Event to make the new HEAD, or ``None`` for the empty tree.

        Raises:
            ValueError: If ``event_id`` is not ``None`` and not in this
                conversation.
        """
        ...

    @staticmethod
    def compose_callbacks(callbacks: Iterable[CallbackType]) -> CallbackType:
        """Compose multiple callbacks into a single callback function.

        Args:
            callbacks: An iterable of callback functions

        Returns:
            A single callback function that calls all provided callbacks
        """

        def composed(event) -> None:
            for cb in callbacks:
                if cb:
                    cb(event)

        return cast(CallbackType, composed)
