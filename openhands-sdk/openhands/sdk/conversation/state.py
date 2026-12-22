# state.py
import json
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager
from enum import Enum
from pathlib import Path
from typing import Any, Self, cast

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

from openhands.sdk.agent.base import AgentBase
from openhands.sdk.context.view import View
from openhands.sdk.conversation.conversation_stats import ConversationStats
from openhands.sdk.conversation.event_store import (
    ROOT_PARENT_ID,
    UNREADABLE_EVENT_FILE_CODE,
    EventLog,
)
from openhands.sdk.conversation.fifo_lock import FIFOLock
from openhands.sdk.conversation.persistence_const import BASE_STATE, EVENTS_DIR
from openhands.sdk.conversation.secret_registry import SecretRegistry
from openhands.sdk.conversation.types import (
    GOAL_LOOP_SENDER,
    ConversationCallbackType,
    ConversationID,
    ConversationTags,
)
from openhands.sdk.event import (
    ActionEvent,
    MessageEvent,
    ObservationEvent,
    UserRejectObservation,
)
from openhands.sdk.event.base import Event
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.event.conversation_state import ConversationStateUpdateEvent
from openhands.sdk.event.tool_outcomes import iter_tool_outcome_candidates
from openhands.sdk.event.types import EventID
from openhands.sdk.hooks import HookConfig
from openhands.sdk.io import FileStore, InMemoryFileStore, LocalFileStore
from openhands.sdk.logger import get_logger
from openhands.sdk.mcp.config import drop_mcp_servers_without_endpoint
from openhands.sdk.security.analyzer import SecurityAnalyzerBase
from openhands.sdk.security.confirmation_policy import (
    ConfirmationPolicyBase,
    NeverConfirm,
)
from openhands.sdk.utils.cipher import Cipher
from openhands.sdk.utils.models import OpenHandsModel
from openhands.sdk.utils.pydantic_secrets import cipher_context
from openhands.sdk.workspace.base import BaseWorkspace


logger = get_logger(__name__)
LEGACY_GOAL_STATUS_SCAN_LIMIT = 500


class ConversationExecutionStatus(str, Enum):
    """Enum representing the current execution state of the conversation."""

    IDLE = "idle"  # Conversation is ready to receive tasks
    RUNNING = "running"  # Conversation is actively processing
    PAUSED = "paused"  # Conversation execution is paused by user
    WAITING_FOR_CONFIRMATION = (
        "waiting_for_confirmation"  # Conversation is waiting for user confirmation
    )
    FINISHED = "finished"  # Conversation has completed the current task
    ERROR = "error"  # Conversation encountered an error (optional for future use)
    STUCK = "stuck"  # Conversation is stuck in a loop or unable to proceed
    DELETING = "deleting"  # Conversation is in the process of being deleted

    def is_terminal(self) -> bool:
        """Check if this status represents a terminal state.

        Terminal states indicate the run has completed and the agent is no longer
        actively processing. These are: FINISHED, ERROR, STUCK.

        Note: IDLE is NOT a terminal state - it's the initial state of a conversation
        before any run has started. Including IDLE would cause false positives when
        the WebSocket delivers the initial state update during connection.

        Returns:
            True if this is a terminal status, False otherwise.
        """
        return self in (
            ConversationExecutionStatus.FINISHED,
            ConversationExecutionStatus.ERROR,
            ConversationExecutionStatus.STUCK,
        )


_Status = ConversationExecutionStatus

# Moves no code path makes: ConversationState.transition() rejects these and
# accepts every other move. In practice the lifecycle is almost fully
# connected:
# - a run can fail, be paused or (re)start from any status;
# - a step can run under any status (``condense()``, a direct ``agent.step()``,
#   or the sync loop retrying after ACPAgent reported a timeout as ERROR), so
#   FINISHED, WAITING_FOR_CONFIRMATION and STUCK can follow ERROR;
# - a pause can land mid-step (arun() releases the state lock for LLM I/O, ACP
#   steps run without it), so PAUSED can be followed by the step's outcome;
# - DELETING is only ever set on the webhook payload, never on the state, so
#   it gets no special case. ERROR and PAUSED, the targets of the run loop's
#   exception handlers, stay reachable from every status, so a handler can
#   never mask the original error.
_UNREACHED_MOVES: dict[_Status, frozenset[_Status]] = {
    # Stuck detection runs under the same lock right after the run loop has
    # stopped on PAUSED or FINISHED.
    _Status.PAUSED: frozenset({_Status.STUCK}),
    _Status.FINISHED: frozenset({_Status.STUCK}),
    # Only send_message() (from FINISHED/STUCK), reject_pending_actions() (from
    # WAITING_FOR_CONFIRMATION) and the run loop move to IDLE, and the run loop
    # stops on ERROR.
    _Status.ERROR: frozenset({_Status.IDLE}),
}

_ALLOWED_TRANSITIONS: dict[_Status, frozenset[_Status]] = {
    status: frozenset(_Status) - {status} - _UNREACHED_MOVES.get(status, frozenset())
    for status in _Status
}


class InvalidExecutionStatusTransitionError(ValueError):
    """Raised when ``ConversationState.transition`` is asked for a move the
    status table does not allow."""

    def __init__(
        self,
        current: ConversationExecutionStatus,
        target: ConversationExecutionStatus,
        reason: str,
    ) -> None:
        super().__init__(
            f"execution_status cannot move from {current.value} to "
            f"{target.value} ({reason})"
        )
        self.current = current
        self.target = target
        self.reason = reason


class GoalReceipt(BaseModel):
    id: EventID
    parent_id: EventID | None = None
    timestamp: str


class ConversationState(OpenHandsModel):
    # ===== Public, validated fields =====
    id: ConversationID = Field(description="Unique conversation ID")

    agent: AgentBase = Field(
        ...,
        description=(
            "The agent running in the conversation. "
            "This is persisted to allow resuming conversations and "
            "check agent configuration to handle e.g., tool changes, "
            "LLM changes, etc."
        ),
    )
    workspace: BaseWorkspace = Field(
        ...,
        description=(
            "Workspace used by the agent to execute commands and read/write files. "
            "Not the process working directory."
        ),
    )
    persistence_dir: str | None = Field(
        default="workspace/conversations",
        description="Directory for persisting conversation state and events. "
        "If None, conversation will not be persisted.",
    )

    max_iterations: int = Field(
        default=500,
        gt=0,
        description="Maximum number of iterations the agent can "
        "perform in a single run.",
    )
    max_budget_per_run: float | None = Field(
        default=None,
        description="USD limit on accumulated conversation LLM cost; "
        "None means unbounded.",
    )
    stuck_detection: bool = Field(
        default=True,
        description="Whether to enable stuck detection for the agent.",
    )

    # Enum-based state management
    execution_status: ConversationExecutionStatus = Field(
        default=ConversationExecutionStatus.IDLE
    )
    confirmation_policy: ConfirmationPolicyBase = NeverConfirm()
    security_analyzer: SecurityAnalyzerBase | None = Field(
        default=None,
        description="Optional security analyzer to evaluate action risks.",
    )

    activated_knowledge_skills: list[str] = Field(
        default_factory=list,
        description="List of activated knowledge skills name",
    )

    activated_path_rules: list[str] = Field(
        default_factory=list,
        description=(
            "Names of path-scoped rules already injected on file-touch. "
            "Mirrors activated_knowledge_skills to dedup rule injection "
            "once per conversation."
        ),
    )

    invoked_skills: list[str] = Field(
        default_factory=list,
        description=(
            "Names of progressive-disclosure skills explicitly invoked via the "
            "`invoke_skill` tool. Parallel to `activated_knowledge_skills`, "
            "which tracks trigger-based activations."
        ),
    )

    # Ambient (installed/local) plugins are re-discovered on every load, but their
    # contributions are merged into the persisted agent. Recording what they
    # contributed lets a resumed conversation drop them before re-discovery, so
    # a since-disabled or removed plugin does not linger. ``None`` marks a
    # conversation persisted before these fields existed.
    ambient_plugin_skills: list[str] | None = Field(
        default=None,
        description="Skill names contributed by ambient plugins at the last load.",
    )
    ambient_plugin_mcp_servers: list[str] | None = Field(
        default=None,
        description="MCP server names contributed by ambient plugins at the last load.",
    )

    runtime_mcp_servers: list[str] = Field(
        default_factory=list,
        description=(
            "Names of MCP servers added with add_mcp_servers after the "
            "conversation started. Their tools are named `<server>_<tool>`; "
            "recording them keeps those names, and the names of the other "
            "servers, when the conversation is reopened."
        ),
    )

    # Hook-blocked actions: action_id -> blocking reason
    blocked_actions: dict[str, str] = Field(
        default_factory=dict,
        description="Actions blocked by PreToolUse hooks, keyed by action ID",
    )

    # Hook-blocked messages: message_id -> blocking reason
    blocked_messages: dict[str, str] = Field(
        default_factory=dict,
        description="Messages blocked by UserPromptSubmit hooks, keyed by message ID",
    )

    # Track the most recent user MessageEvent ID to avoid event log scans.
    last_user_message_id: EventID | None = Field(
        default=None,
        description=(
            "Most recent user MessageEvent id for hook block checks. "
            "Updated when user messages are emitted so Agent.step can pop "
            "blocked_messages without scanning the event log. If None, "
            "hook-blocked checks are skipped (legacy conversations)."
        ),
    )

    # Movable HEAD of the conversation tree.
    leaf_event_id: EventID | None = Field(
        default=None,
        description=(
            "HEAD of the conversation tree: the parent of the next appended "
            "event. None means an empty tree (or, pre-feature, the linear tail; "
            "see _resolve_active_leaf). Moving it re-roots the active branch."
        ),
    )

    # Distinguishes a deliberate empty HEAD (navigate_to(None)) from an unset
    # ``leaf_event_id``, which triggers legacy back-compat. Without it, emptying a
    # single-root tree is indistinguishable from a pre-tree conversation. Persisted
    # so the empty HEAD survives a save/reload. See _resolve_active_leaf.
    head_is_empty: bool = Field(default=False)

    # Conversation statistics for LLM usage tracking
    stats: ConversationStats = Field(
        default_factory=ConversationStats,
        description="Conversation statistics for tracking LLM metrics",
    )

    # Secret registry for handling sensitive data
    secret_registry: SecretRegistry = Field(
        default_factory=SecretRegistry,
        description="Registry for handling secrets and sensitive data",
    )

    # User-defined tags (key-value metadata)
    tags: ConversationTags = Field(
        default_factory=dict,
        description="User-defined key-value tags for the conversation. "
        "Keys must be lowercase alphanumeric. Values are arbitrary strings "
        "up to 256 characters.",
    )

    # Agent-specific runtime state (simple dict for flexibility)
    agent_state: dict[str, Any] = Field(
        default_factory=dict,
        description="Dictionary for agent-specific runtime state that persists across "
        "iterations. Agents can store feature-specific state using string keys. "
        "To trigger autosave, always reassign: "
        "state.agent_state = {**state.agent_state, key: value}. "
        "See https://docs.openhands.dev/sdk/guides/convo-persistence#how-state-persistence-works",
    )

    goal: dict[str, Any] | None = Field(
        default=None,
        description="Latest /goal loop status as a GoalStatus payload, or None.",
    )
    goal_receipt: GoalReceipt | None = Field(default=None)
    goal_log_cursor: SkipJsonSchema[int | None] = Field(default=None, exclude=True)

    # Hook configuration for the conversation
    hook_config: HookConfig | None = Field(
        default=None,
        description=(
            "Hook configuration for this conversation. Includes definitions for "
            "PreToolUse, PostToolUse, UserPromptSubmit, SessionStart, SessionEnd, "
            "and Stop hooks. When set, these hooks are executed at the appropriate "
            "points during conversation execution."
        ),
    )

    # ===== Private attrs (NOT Fields) =====
    _fs: FileStore = PrivateAttr(default=cast(Any, None))  # filestore for persistence
    _events: EventLog = PrivateAttr()  # now the storage for events
    # Cached projection of `_events` for the *active branch*, lazily updated on
    # read. Derived state — never persisted. `_view_branch_leaf` is the resolved
    # leaf the cache reflects: equal to the active leaf -> reuse; an ancestor ->
    # extend with the tail; otherwise -> rebuild (branch switch).
    # See https://github.com/OpenHands/software-agent-sdk/issues/3053.
    _view: View = PrivateAttr(default_factory=View)
    _view_branch_leaf: EventID | None = PrivateAttr(default=None)
    _view_lock: threading.RLock = PrivateAttr(default_factory=threading.RLock)
    _cipher: Cipher | None = PrivateAttr(default=None)  # cipher for secret encryption
    _autosave_enabled: bool = PrivateAttr(
        default=False
    )  # to avoid recursion during init
    _on_state_change: ConversationCallbackType | None = PrivateAttr(
        default=None
    )  # callback for state changes
    _write_guard: Callable[[], AbstractContextManager[None]] | None = PrivateAttr(
        default=None
    )
    _lock: FIFOLock = PrivateAttr(
        default_factory=FIFOLock
    )  # FIFO lock for thread safety
    _save_depth: int = PrivateAttr(default=0)  # context-manager nesting depth
    _dirty: bool = PrivateAttr(default=False)  # pending unsaved field changes
    # The pending changes already failed to save and that error was raised once.
    _save_failure_raised: bool = PrivateAttr(default=False)

    @model_serializer(mode="wrap")
    def _serialize_goal_cursor(
        self, handler: SerializerFunctionWrapHandler, info: SerializationInfo
    ):
        payload = handler(self)
        if (
            self.goal_log_cursor is not None
            and isinstance(info.context, dict)
            and info.context.get("persist_goal_cursor")
        ):
            payload["goal_log_cursor"] = self.goal_log_cursor
        return payload

    @model_validator(mode="before")
    @classmethod
    def _drop_stored_mcp_servers_without_endpoint(cls, data: Any) -> Any:
        """Let a persisted state with an endpoint-less MCP server still load.

        Such a server was accepted before ``MCPServer`` required ``command``
        or ``url``; it never contributed tools, so drop it rather than fail.
        """
        if not isinstance(data, dict):
            return data
        agent = data.get("agent")
        if isinstance(agent, dict) and isinstance(agent.get("mcp_config"), dict):
            mcp_config = drop_mcp_servers_without_endpoint(agent["mcp_config"])
            data = {**data, "agent": {**agent, "mcp_config": mcp_config}}
        return data

    @property
    def events(self) -> EventLog:
        return self._events

    def _resolve_active_leaf(self) -> EventID | None:
        """The effective HEAD, resolving a ``None`` ``leaf_event_id`` by lineage.

        A set leaf is returned as-is. ``head_is_empty`` marks a deliberate empty
        HEAD (``navigate_to(None)``) -> no active branch. Otherwise a ``None`` leaf
        (pre-feature conversation) falls back to the last *real* event, so legacy
        history loads unbranched.

        Trailing non-tree artifacts -- a ``ConversationStateUpdateEvent`` or
        ``ConversationErrorEvent`` a newer server may have written onto a legacy
        tail during an interrupted startup -- are skipped: they are not tree
        nodes (see ``append_event``), so treating one as the leaf would both make
        it the parent of the next event and, because it carries a ``parent_id``,
        cut the legacy linear fallback and strand all prior history (#4057).
        """
        if self.leaf_event_id is not None:
            return self.leaf_event_id
        if self.head_is_empty:
            return None
        if len(self._events) == 0:
            return None
        artifacts = (ConversationStateUpdateEvent, ConversationErrorEvent)
        for i in range(len(self._events) - 1, -1, -1):
            if not isinstance(self._events[i], artifacts):
                return self._events.get_id(i)
        return None

    def _repair_missing_leaf(self) -> bool:
        """Move a persisted HEAD whose event file was lost onto a surviving event.

        The lost event held its own parent, so the branch it was on cannot be
        recovered; HEAD falls back to the lineage rule (the last real event, or
        no HEAD for an empty log), and the warning says so. Returns whether
        HEAD was moved.
        """
        lost = self.leaf_event_id
        if lost is None or lost in self._events:
            return False
        self.leaf_event_id = None
        self.leaf_event_id = self._resolve_active_leaf()
        logger.warning(
            "HEAD event '%s' is missing from the event log (its file was lost); "
            "moved HEAD to '%s', the last surviving event. If HEAD was on "
            "another branch, navigate back to it.",
            lost,
            self.leaf_event_id,
        )
        return True

    def active_branch(self, limit: int | None = None) -> list[Event]:
        """Raw events on the active branch (``path_to_root(leaf)``), root-first.

        Excludes abandoned branches, so consumers reasoning about the *current*
        conversation (stuck detection, pending actions) see only the live path.
        ``limit`` returns just the last ``limit`` events, kept O(limit).
        """
        return self._events.path_to_root(self._resolve_active_leaf(), limit=limit)

    def walk_back(self, until: EventID | None = None) -> Iterator[Event]:
        """The active branch newest first, read only as far as the caller goes.

        With ``until``, the walk ends at that event, or as soon as it is behind
        it when it is not on the active branch (see ``EventLog.walk_back``).
        """
        return self._events.walk_back(self._resolve_active_leaf(), until=until)

    def waiting_actions(self) -> list[ActionEvent]:
        """The tool calls still waiting for their results, in order.

        Like ``get_unmatched_actions`` on the active branch, but it reads back
        only through the agent's latest batch of tool calls, never the whole
        log: a step answers its calls before the agent samples again. A batch
        is the calls of one LLM response (one ``llm_batch_id``); other
        events can sit between its calls (a malformed call's error, a hook's
        record). The walk ends before the batch, at a message or a result, or
        at the agent's latest message (a step with no tool calls) when no
        call came after it.
        """
        batch_events: list[Event] = []
        batch: str | None = None
        for event in self.walk_back():
            if isinstance(event, ActionEvent):
                if batch is None:
                    batch = event.llm_batch_id
                elif event.llm_batch_id != batch:
                    break
            elif batch is not None and isinstance(
                event, (ObservationEvent, UserRejectObservation)
            ):
                break
            elif isinstance(event, MessageEvent) and (
                batch is not None or event.source == "agent"
            ):
                break
            batch_events.append(event)
        batch_events.reverse()
        return self.get_unmatched_actions(batch_events)

    def _stamp_parent_id(self, event: Event) -> Event:
        """Return ``event`` with ``parent_id`` set to the active leaf if unset."""
        if event.parent_id is not None:
            return event
        parent = self._resolve_active_leaf()
        # Empty HEAD over a non-empty log = deliberate new root (navigate_to(None));
        # mark it so it is not misread as a legacy event chained to its neighbour.
        if parent is None and len(self._events) > 0:
            parent = ROOT_PARENT_ID
        return event.model_copy(update={"parent_id": parent})

    def append_event(self, event: Event) -> int:
        """Single storage chokepoint: stamp parent_id, append, advance HEAD.

        Stamping here (not only at the emit callback) ensures no event enters the
        log unstamped, even one a hook swaps in downstream. ``fork`` copies
        pre-stamped events and sets HEAD itself, so it bypasses this.

        Returns:
            The sequence number ``EventLog`` assigned to the appended event.
        """
        event = self._stamp_parent_id(event)
        seq = self._events.append(event)
        # ConversationStateUpdateEvent is a state-sync artifact, not a tree node;
        # advancing HEAD for it would recurse (moving HEAD re-emits one).
        if isinstance(event, ConversationStateUpdateEvent):
            if event.key == "goal":
                self._remember_goal_event(event)
                self.save_soon()
        else:
            self.leaf_event_id = event.id
            if self.head_is_empty:  # HEAD now points at a real event again
                self.head_is_empty = False
        return seq

    def _remember_goal_event(self, event: ConversationStateUpdateEvent) -> None:
        # The event being appended already carries this state update.
        value = event.value if isinstance(event.value, dict) else None
        receipt = GoalReceipt(
            id=event.id, parent_id=event.parent_id, timestamp=event.timestamp
        )
        super().__setattr__("goal", value)
        super().__setattr__("goal_receipt", receipt if value is not None else None)

    def _recover_running_head(self, cursor: int | None) -> bool:
        if (
            cursor is None
            or self.head_is_empty
            or self.execution_status != ConversationExecutionStatus.RUNNING
            or self.goal is None
            or not self.goal.get("active")
            or self.goal.get("phase") != "running"
        ):
            return False
        head = self._uncommitted_head(cursor)
        return head is not None and self._advance_recovered_head(head)

    def _uncommitted_head(self, cursor: int) -> EventID | None:
        events = self._events
        start = events.index_after_seq(cursor)
        if len(events) - start > LEGACY_GOAL_STATUS_SCAN_LIMIT:
            return None
        head = None
        for i in range(start, len(events)):
            cursor += 1
            event = events[i]
            if events.get_seq(i) != cursor or (
                isinstance(event, ConversationErrorEvent)
                and event.code == UNREADABLE_EVENT_FILE_CODE
            ):
                return None
            if not isinstance(
                event, (ConversationStateUpdateEvent, ConversationErrorEvent)
            ):
                head = event.id
        return head

    def _advance_recovered_head(self, event_id: EventID) -> bool:
        leaf = self._resolve_active_leaf()
        if leaf is not None and not any(
            event.id == leaf for event in self._events.walk_back(event_id, until=leaf)
        ):
            return False
        self.leaf_event_id = event_id
        self.head_is_empty = False
        return True

    def _recover_ready_goal_head(
        self, cursor: int, event: ConversationStateUpdateEvent
    ) -> None:
        value = event.value
        if (
            not isinstance(value, dict)
            or value.get("phase") != "ready"
            or value.get("delivery") != "delivered"
            or not value.get("active")
            or event.parent_id is None
            or event.parent_id not in self._events
        ):
            return
        index = self._events.get_index(event.parent_id)
        prompt = self._events[index]
        if (
            self._uncommitted_head(cursor) == prompt.id
            and isinstance(prompt, MessageEvent)
            and prompt.sender == GOAL_LOOP_SENDER
            and self._advance_recovered_head(prompt.id)
        ):
            if self.execution_status in (_Status.FINISHED, _Status.STUCK):
                self.transition(_Status.IDLE, "recovered delivered goal prompt")

    def _recover_goal_state(self) -> bool:
        events = self._events
        cursor = self.goal_log_cursor
        end = len(events)
        latest = events.get_seq(end - 1) if end else -1
        if cursor == latest:
            return False
        uncommitted = 0 if cursor is None else events.index_after_seq(cursor)
        start = max(uncommitted, end - LEGACY_GOAL_STATUS_SCAN_LIMIT)
        try:
            expected_seq = latest
            for i in range(end - 1, start - 1, -1):
                if cursor is not None and events.get_seq(i) != expected_seq:
                    raise ValueError("A missing event may contain a goal receipt")
                expected_seq -= 1
                event = events[i]
                if (
                    isinstance(event, ConversationErrorEvent)
                    and event.code == UNREADABLE_EVENT_FILE_CODE
                ):
                    raise ValueError("An unreadable event may contain a goal receipt")
                if (
                    not isinstance(event, ConversationStateUpdateEvent)
                    or event.key != "goal"
                ):
                    continue
                if cursor is not None or self.goal is None or self.goal == event.value:
                    self._remember_goal_event(event)
                    if cursor is not None:
                        self._recover_ready_goal_head(cursor, event)
                break
            else:
                if cursor is not None and (
                    start > uncommitted or expected_seq > cursor
                ):
                    self.goal = None
                    self.goal_receipt = None
        except Exception:
            logger.warning("Could not recover goal status", exc_info=True)
            self.goal = None
            self.goal_receipt = None
        self.goal_log_cursor = latest
        return True

    @property
    def view(self) -> View:
        """Lazily-maintained ``View`` of the active branch (``path_to_root(leaf)``).

        Abandoned branches (from navigation/forking) are excluded. A linear
        append replays only the new tail — O(k), preserving the incremental
        optimization (#3053); a branch switch rebuilds once, O(n).
        ``enforce_properties`` runs only on rebuild (``rebuild_view()``).

        The returned view is read-only and is invalidated by ``rebuild_view()``;
        re-read ``state.view`` after any rebuild.
        """
        with self._view_lock:
            leaf = self._resolve_active_leaf()
            if leaf == self._view_branch_leaf:
                return self._view

            # Fast path: cached leaf is an ancestor of the new leaf (linear
            # append) → replay only the tail. Also covers first populate (cached
            # leaf None, cached view empty), avoiding the enforce_properties pass.
            try:
                tail: list[Event] = []
                cur_id: EventID | None = leaf
                while cur_id is not None and cur_id != self._view_branch_leaf:
                    idx = self._events.get_index(cur_id)
                    evt = self._events[idx]
                    tail.append(evt)
                    cur_id = self._events._effective_parent_id(idx, evt)
                if cur_id == self._view_branch_leaf:
                    for evt in reversed(tail):
                        self._view.append_event(evt)
                    self._view_branch_leaf = leaf
                    return self._view
            except Exception:
                logger.warning(
                    "Incremental view append failed for leaf %s; "
                    "rebuilding from the active branch.",
                    leaf,
                    exc_info=True,
                )

            # Diverged branch (navigation/fork), first populate, or recovery
            # from the failure above → full rebuild from the active branch.
            self._view = View.from_events(self._events.path_to_root(leaf))
            self._view_branch_leaf = leaf
            return self._view

    def enforced_view_snapshot(self) -> View:
        """Return an isolated view with incomplete tool-call batches removed."""
        with self._view_lock:
            events = list(self.view.events)
            return View.from_events(events)

    def rebuild_view(self) -> None:
        """Re-derive the cached view from the active branch, with full enforcement.

        Runs ``View.from_events`` over ``path_to_root(leaf)``. Called on cold
        load, fork, navigation, and error recovery. Invalidates any prior
        ``state.view`` reference. If ``View.from_events`` raises, the cache is
        left unchanged and the exception propagates.
        """
        with self._view_lock:
            leaf = self._resolve_active_leaf()
            branch = self._events.path_to_root(leaf)
            self._view = View.from_events(branch)
            self._view_branch_leaf = leaf

    @property
    def env_observation_persistence_dir(self) -> str | None:
        """Directory for persisting environment observation files."""
        if self.persistence_dir is None:
            return None
        return str(Path(self.persistence_dir) / "observations")

    def set_on_state_change(self, callback: ConversationCallbackType | None) -> None:
        """Set a callback to be called when state changes.

        Args:
            callback: A function that takes an Event (ConversationStateUpdateEvent)
                     or None to remove the callback
        """
        self._on_state_change = callback

    def set_write_guard(
        self,
        write_guard: Callable[[], AbstractContextManager[None]] | None,
    ) -> None:
        self._write_guard = write_guard
        self._events.set_write_guard(write_guard)

    # ===== Base snapshot helpers (same FileStore usage you had) =====
    def _save_base_state(self, fs: FileStore) -> None:
        """
        Persist base state snapshot (no events; events are file-backed).

        If a cipher is configured, secrets will be encrypted. Otherwise, they
        will be redacted (serialized as '**********').
        """
        context = {**cipher_context(self._cipher), "persist_goal_cursor": True}
        # Warn if secrets exist but no cipher is configured
        if not self._cipher and self.secret_registry.secret_sources:
            logger.warning(
                f"Saving conversation state without cipher - "
                f"{len(self.secret_registry.secret_sources)} secret(s) will be "
                "redacted and lost on restore. Consider providing a cipher to "
                "preserve secrets."
            )
        if self.goal_log_cursor is not None:
            super().__setattr__(
                "goal_log_cursor",
                self._events.get_seq(-1) if len(self._events) else -1,
            )
        payload = self.model_dump_json(exclude_none=True, context=context)
        if self._write_guard is None:
            fs.write(BASE_STATE, payload)
        else:
            with self._write_guard():
                fs.write(BASE_STATE, payload)

    # ===== Factory: open-or-create (no load/save methods needed) =====
    @classmethod
    def create(
        cls: type["ConversationState"],
        id: ConversationID,
        agent: AgentBase | None,
        workspace: BaseWorkspace,
        persistence_dir: str | None = None,
        max_iterations: int = 500,
        stuck_detection: bool = True,
        cipher: Cipher | None = None,
        tags: dict[str, str] | None = None,
        file_store: FileStore | None = None,
        max_budget_per_run: float | None = None,
    ) -> "ConversationState":
        """Create a new conversation state or resume from persistence.

        This factory method handles both new conversation creation and resumption
        from persisted state.

        **New conversation:**
        The provided Agent is used directly. Pydantic validation happens via the
        cls() constructor.

        **Restored conversation:**
        The provided Agent is validated against the persisted agent using
        agent.load(). Tools must match (they may have been used in conversation
        history), but all other configuration can be freely changed: LLM,
        agent_context, condenser, system prompts, etc.

        Args:
            id: Unique conversation identifier
            agent: The Agent to use (tools must match persisted on restore)
            workspace: Working directory for agent operations
            persistence_dir: Directory for persisting state and events when
                file_store is not provided. When file_store is provided, this
                value is still stored on the state and used for environment
                observation paths.
            max_iterations: Maximum iterations per run
            max_budget_per_run: Accumulated LLM cost limit. None preserves a
                resumed state's cap and leaves new conversations unbounded.
            stuck_detection: Whether to enable stuck detection
            cipher: Optional cipher for encrypting/decrypting secrets in
                    persisted state. If provided, secrets are encrypted when
                    saving and decrypted when loading. If not provided, secrets
                    are redacted (lost) on serialization.
            tags: Optional key-value tags for the conversation. Keys must be
                  lowercase alphanumeric, values up to 256 characters.
            file_store: Optional FileStore to use for state and EventLog
                persistence. If provided, this takes precedence over
                persistence_dir for state and EventLog storage.

        Returns:
            ConversationState ready for use

        Raises:
            ValueError: If conversation ID or tools mismatch on restore
            ValidationError: If agent or other fields fail Pydantic validation
        """
        if file_store is None:
            if persistence_dir:
                file_store = LocalFileStore(
                    persistence_dir, cache_limit_size=max_iterations
                )
            else:
                logger.warning(
                    "No persistence_dir provided; falling back to InMemoryFileStore. "
                    "EventLog data will not persist across requests."
                )
                file_store = InMemoryFileStore()

        try:
            base_text = file_store.read(BASE_STATE)
        except FileNotFoundError:
            base_text = None

        # ---- Resume path ----
        if base_text:
            # Use cipher context for decrypting secrets if provided
            context = cipher_context(cipher)
            state = cls.model_validate(json.loads(base_text), context=context)

            # Restore the conversation with the same id
            if state.id != id:
                raise ValueError(
                    f"Conversation ID mismatch: provided {id}, "
                    f"but persisted state has {state.id}"
                )

            # Attach event log early so we can read history for tool verification
            state._fs = file_store
            state._events = EventLog(file_store, dir_path=EVENTS_DIR)
            state._cipher = cipher
            goal_cursor = state.goal_log_cursor
            goal_recovered = state._recover_goal_state()
            head_recovered = state._recover_running_head(goal_cursor)
            head_repaired = state._repair_missing_leaf()

            # Cold-load: rebuild the cached view with full property
            # enforcement — persisted events may come from an older code
            # version or be corrupted.
            state.rebuild_view()

            # Commit runtime-provided values (may autosave)
            state._autosave_enabled = True
            if head_repaired or head_recovered or goal_recovered:
                state._save_base_state(file_store)
            # Agent: base_state.json is the single source of truth. When the
            # caller does not supply an agent (``agent is None``), keep the
            # persisted one untouched — this is what lets a persisted
            # switch_llm survive an idle-eviction reload. When a caller *does*
            # supply an agent (legacy behavior), verify tool compatibility and
            # let it override, so existing callers that reconfigure on resume
            # keep working.
            if agent is not None:
                agent.verify(state.agent, events=state._events)
                state.agent = agent
            state.workspace = workspace
            state.max_iterations = max_iterations
            if max_budget_per_run is not None:
                state.max_budget_per_run = max_budget_per_run

            # Note: stats are already deserialized from base_state.json above.
            # Do NOT reset stats here - this would lose accumulated metrics.

            logger.info("Resumed conversation %s from persistent storage", state.id)
            return state

        # ---- Fresh path ----
        if agent is None:
            raise ValueError(
                "agent is required when initializing a new ConversationState"
            )

        state = cls(
            id=id,
            agent=agent,
            workspace=workspace,
            persistence_dir=persistence_dir,
            max_iterations=max_iterations,
            max_budget_per_run=max_budget_per_run,
            stuck_detection=stuck_detection,
            tags=tags or {},
            ambient_plugin_skills=[],
            ambient_plugin_mcp_servers=[],
            goal_log_cursor=-1,
        )
        state._fs = file_store
        state._events = EventLog(file_store, dir_path=EVENTS_DIR)
        state._cipher = cipher
        state.stats = ConversationStats()

        state._save_base_state(file_store)  # initial snapshot
        state._autosave_enabled = True
        logger.info("Created new conversation %s", state.id)
        return state

    # ===== Auto-persist base on public field changes =====
    def __setattr__(self, name, value):
        # Only autosave when:
        # - autosave is enabled (set post-init)
        # - the attribute is a *public field* (not a PrivateAttr)
        # - we have a filestore to write to
        _sentinel = object()
        old = getattr(self, name, _sentinel)
        super().__setattr__(name, value)
        if name == "goal" and old != value:
            super().__setattr__("goal_receipt", None)

        is_field = name in self.__class__.model_fields
        autosave_enabled = self._autosave_enabled
        fs = self._fs

        if not (autosave_enabled and is_field and fs is not None):
            return

        if old is _sentinel or old != value:
            # Inside a context-manager block, defer the save until __exit__
            # so that multiple field mutations produce a single I/O write.
            if self._save_depth > 0:
                self._dirty = True
                self._save_failure_raised = False
            else:
                try:
                    self._save_base_state(fs)
                except Exception as e:
                    logger.exception("Auto-persist base_state failed", exc_info=True)
                    raise e

            # Call state change callback if set. leaf_event_id/head_is_empty are
            # skipped: they are internal HEAD bookkeeping (leaf_event_id changes
            # every event, so broadcasting it would ~double the persisted log) and
            # the HEAD is recoverable from the just-appended event.
            callback = self._on_state_change
            if (
                callback is not None
                and old is not _sentinel
                and name not in ("leaf_event_id", "head_is_empty", "goal_log_cursor")
            ):
                try:
                    # Create a ConversationStateUpdateEvent with the changed field
                    state_update_event = ConversationStateUpdateEvent(
                        key=name, value=value
                    )
                    callback(state_update_event)
                except Exception:
                    logger.exception(
                        f"State change callback failed for field {name}", exc_info=True
                    )

    def transition(self, to: ConversationExecutionStatus, reason: str) -> None:
        """Move ``execution_status`` to ``to``; the only way SDK code changes it.

        The move is checked against the status table, so a status the run
        loop can never produce (IDLE straight from ERROR, STUCK after FINISHED
        or PAUSED) fails loudly instead of being persisted. The assignment
        goes through the autosave hook, so it is persisted and published as a
        ``ConversationStateUpdateEvent`` like any other field change. Moving to
        the current status is a no-op.

        Args:
            to: The status to move to.
            reason: Short description of why, for the debug log and the error.

        Raises:
            InvalidExecutionStatusTransitionError: If the table does not allow
                moving from the current status to ``to``.
        """
        current = self.execution_status
        if to == current:
            return
        if to not in _ALLOWED_TRANSITIONS[current]:
            raise InvalidExecutionStatusTransitionError(current, to, reason)
        logger.debug(
            "Conversation %s execution_status %s -> %s: %s",
            self.id,
            current.value,
            to.value,
            reason,
        )
        self.execution_status = to  # status-write: the checked write

    def block_action(self, action_id: str, reason: str) -> None:
        """Persistently record a hook-blocked action."""
        self.blocked_actions = {**self.blocked_actions, action_id: reason}

    def pop_blocked_action(self, action_id: str) -> str | None:
        """Remove and return a hook-blocked action reason, if present."""
        if action_id not in self.blocked_actions:
            return None
        updated = dict(self.blocked_actions)
        reason = updated.pop(action_id)
        self.blocked_actions = updated
        return reason

    def block_message(self, message_id: str, reason: str) -> None:
        """Persistently record a hook-blocked user message."""
        self.blocked_messages = {**self.blocked_messages, message_id: reason}

    def pop_blocked_message(self, message_id: str) -> str | None:
        """Remove and return a hook-blocked message reason, if present."""
        if message_id not in self.blocked_messages:
            return None
        updated = dict(self.blocked_messages)
        reason = updated.pop(message_id)
        self.blocked_messages = updated
        return reason

    @staticmethod
    def get_unmatched_actions(events: Sequence[Event]) -> list[ActionEvent]:
        """Find executable actions with no known or possible recorded outcome."""
        completed_or_uncertain = {
            action_id
            for _, candidates in iter_tool_outcome_candidates(events)
            for action_id in candidates
        }
        return [
            event
            for event in events
            if isinstance(event, ActionEvent)
            and event.action is not None
            and event.id not in completed_or_uncertain
        ]

    # ===== FIFOLock delegation methods =====
    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        """
        Acquire the lock.

        Args:
            blocking: If True, block until lock is acquired. If False, return
                     immediately.
            timeout: Maximum time to wait for lock (ignored if blocking=False).
                    -1 means wait indefinitely.

        Returns:
            True if lock was acquired, False otherwise.
        """
        return self._lock.acquire(blocking=blocking, timeout=timeout)

    def release(self) -> None:
        """
        Release the lock.

        Raises:
            RuntimeError: If the current thread doesn't own the lock.
        """
        self._lock.release()

    def __enter__(self: Self) -> Self:
        """Context manager entry.

        Field mutations inside the ``with`` block are batched: the state
        is persisted at most once, on exit, instead of on every assignment.
        """
        self._lock.acquire()
        self._save_depth += 1
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Context manager exit — flushes any deferred save."""
        try:
            self._save_depth -= 1
            if exc_type is None:
                self._flush_deferred_save()
            else:
                try:
                    self._flush_deferred_save()
                except Exception:
                    # Never replace the exception that is already propagating.
                    logger.exception("Failed to persist conversation state")
        finally:
            self._lock.release()

    def _flush_deferred_save(self) -> None:
        if self._save_depth > 0 or not self._dirty:
            return
        # Cleared before the save: a change that save_soon() marks from another
        # thread while this one serializes stays pending for the next flush.
        self._dirty = False
        fs = self._fs
        if self._autosave_enabled and fs is not None:
            try:
                self._save_base_state(fs)
            except Exception:
                self._dirty = True
                # Raise once per batch of unsaved changes; later blocks that add
                # nothing just retry, so a full disk cannot wedge read-only users.
                if self._save_failure_raised:
                    logger.warning(
                        "Conversation state is still unsaved; will retry",
                        exc_info=True,
                    )
                    return
                self._save_failure_raised = True
                raise
            self._save_failure_raised = False

    def save_soon(self) -> None:
        """Persist a change made inside a field, without waiting for the lock.

        Assigning a field autosaves; changing a field's value in place (usage
        recorded in ``stats``) does not. With the lock free the state is saved
        now. Otherwise the change is marked pending and the lock holder's
        ``with`` block saves it on exit, so a caller that must not wait for a
        running step (``ask_agent``) never does.
        """
        self._dirty = True
        self._save_failure_raised = False
        if not self._lock.acquire(blocking=False):
            return
        try:
            self._flush_deferred_save()
        finally:
            self._lock.release()

    def locked(self) -> bool:
        """
        Return True if the lock is currently held by any thread.
        """
        return self._lock.locked()

    def owned(self) -> bool:
        """
        Return True if the lock is currently held by the calling thread.
        """
        return self._lock.owned()
