import asyncio
import contextvars
import sqlite3
import threading
import time
import traceback
from collections.abc import Awaitable, Callable, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, TypeVar, cast
from uuid import UUID, uuid4

from pydantic import ValidationError

from openhands.agent_server.bash_service import BashEventService
from openhands.agent_server.conversation_lease import (
    DEFAULT_LEASE_TTL_SECONDS,
    ConversationLease,
    ConversationOwnershipLostError,
)
from openhands.agent_server.exceptions import (
    CondensationUnavailable,
    ConversationAlreadyRunning,
    ConversationRunLimitExceeded,
    CredentialBindingActivationTooLate,
    GoalAlreadyRunning,
    ServiceInactive,
)
from openhands.agent_server.managed_llm_key import register_managed_llm_key_refresh
from openhands.agent_server.models import (
    ConfirmationResponseRequest,
    EventPage,
    EventSortOrder,
    StoredConversation,
)
from openhands.agent_server.persistence import trajectory_webhook
from openhands.agent_server.persistence.trajectory_ingress import (
    DELIVERY_GRACE_SECONDS,
    IngressOutbox,
)
from openhands.agent_server.persistence.trajectory_webhook import (
    IngressChannel,
    IngressReceipt,
)
from openhands.agent_server.pub_sub import PubSub, Subscriber
from openhands.agent_server.server_details_router import update_last_execution_time
from openhands.agent_server.title_executor import TitleExecutor
from openhands.agent_server.utils import utc_now
from openhands.sdk import LLM, AgentBase, Event, Message, TextContent, get_logger
from openhands.sdk.agent import ACPAgent
from openhands.sdk.agent.acp_agent import ACTIVITY_SIGNAL_INTERVAL
from openhands.sdk.agent.acp_file_credentials import (
    CODEX_AUTH_SECRET_NAME,
    is_valid_codex_auth,
)
from openhands.sdk.agent.stream_context import StreamProgress
from openhands.sdk.conversation.base import BaseConversation
from openhands.sdk.conversation.event_store import (
    UNREADABLE_EVENT_FILE_CODE,
    EventLog,
)
from openhands.sdk.conversation.events_list_base import EventsListBase
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.conversation.goal import (
    GoalAsked,
    GoalController,
    GoalDone,
    GoalOutcome,
    GoalStatus,
    GoalStatusName,
    GoalStep,
    GoalVerdict,
)
from openhands.sdk.conversation.goal.prompts import RESUME_PROMPT
from openhands.sdk.conversation.impl.local_conversation import (
    ACP_INFLIGHT_PROMPT_USER_MESSAGE_ID,
    ACP_SUPERSEDE_INFLIGHT_PROMPT,
    LocalConversation,
)
from openhands.sdk.conversation.persistence_const import BASE_STATE, EVENTS_DIR
from openhands.sdk.conversation.response_utils import get_agent_final_response
from openhands.sdk.conversation.secret_registry import SecretValue
from openhands.sdk.conversation.state import (
    ConversationExecutionStatus,
    ConversationState,
)
from openhands.sdk.conversation.title_utils import generate_conversation_title
from openhands.sdk.conversation.types import (
    GOAL_LOOP_SENDER,
    ConversationCallbackType,
)
from openhands.sdk.credential import (
    CredentialBindingError,
    CredentialNeedsReauthentication,
    HttpVersionedCredentialBinding,
    VersionedCredentialBinding,
)
from openhands.sdk.errors import Conflict, Unavailable
from openhands.sdk.event import (
    ActionEvent,
    AgentErrorEvent,
    ObservationEvent,
    ReactionEvent,
    StreamingDeltaEvent,
    UserRejectObservation,
)
from openhands.sdk.event.ask_user import (
    AskUserAnswerEvent,
    PendingAsk,
    find_pending_ask_back,
)
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.event.conversation_state import (
    FULL_STATE_KEY,
    ConversationStateUpdateEvent,
)
from openhands.sdk.event.error_classification import ErrorClassification, FailureKind
from openhands.sdk.event.llm_completion_log import LLMCompletionLogEvent
from openhands.sdk.event.llm_convertible import MessageEvent
from openhands.sdk.git.exceptions import GitCommandError, GitRepositoryError
from openhands.sdk.git.utils import run_git_command, validate_git_repository
from openhands.sdk.io import LocalFileStore
from openhands.sdk.llm.streaming import LLMStreamChunk
from openhands.sdk.mcp.config import MCPServer
from openhands.sdk.mcp.utils import MCPToolProvider
from openhands.sdk.observability.trajectory_capture import (
    Run,
    ShadowCapture,
    ShadowCheckpointError,
    current_ingress_reference,
    ingress_event_held,
    use_admission,
    use_ingress,
)
from openhands.sdk.observability.trajectory_journal import digest, encode
from openhands.sdk.security.analyzer import SecurityAnalyzerBase
from openhands.sdk.security.confirmation_policy import ConfirmationPolicyBase
from openhands.sdk.tool.registry import is_tool_available
from openhands.sdk.utils.async_utils import AsyncCallbackWrapper
from openhands.sdk.utils.cipher import Cipher
from openhands.sdk.utils.files import atomic_write_text
from openhands.sdk.utils.pydantic_secrets import cipher_context, client_context
from openhands.sdk.workspace import LocalWorkspace


LEASE_RENEW_INTERVAL_SECONDS = 15.0
# Bounds initial-state push so subscribe_to_events does not stall on a
# subscriber whose __call__ blocks (e.g. WS with a full TCP send buffer).
INITIAL_STATE_PUSH_TIMEOUT_SECONDS = 0.5
# How long a conversation start waits for MCP servers; slower servers' tools
# join the agent once they are ready.
MCP_STARTUP_BUDGET_SECONDS = 1.0
QUEUED_INPUT_DISPATCH_TIMEOUT_SECONDS = 1.0
_TITLE_CLOSE_GRACE_SECONDS = 1.0


logger = get_logger(__name__)
_TITLE_CLOSE_GRACE_SECONDS = 1.0

_T = TypeVar("_T")
_GIT_INIT_LOCK = threading.Lock()


def _without_skill_bodies(
    event: ConversationStateUpdateEvent,
) -> ConversationStateUpdateEvent:
    """Leave skill bodies, most of the agent's size, out of the agent that
    sockets and webhooks receive, as conversation responses do by default."""
    if event.key == FULL_STATE_KEY:
        agent = event.value.get("agent") or {}
    elif event.key == "agent":
        agent = event.value.model_dump(mode="json")
        event = event.model_copy(update={"value": agent})
    else:
        return event
    if agent.get("agent_context"):
        agent["agent_context"]["skills"] = []
    return event


class _RunPermit:
    """Ref-counted permit shared by the chained runs of one admission session."""

    __slots__ = ("semaphore", "refs")

    def __init__(self, semaphore: asyncio.Semaphore | None) -> None:
        self.semaphore = semaphore
        self.refs = 0


class RunSlot:
    """A run permit, shared across the chained runs of one admission session.

    A conversation admits work in *chains*: a run that re-arms for input
    stranded while it was wrapping up, every round of a ``/goal`` loop, and the
    replacement run after an internal ACP supersede interrupt. Allocating a
    fresh permit per run leaves a gap between the runs in which a competing
    request can claim the just-freed permit, so the chained run gets a spurious
    429 after its predecessor already yielded (or, for ACP, after the caller
    already killed the in-flight prompt). Sharing one permit across the chain
    closes that gap: the underlying semaphore token is returned only once every
    handle to the session permit has been released.
    """

    def __init__(self, permit: _RunPermit) -> None:
        self._permit: _RunPermit | None = permit
        permit.refs += 1

    @classmethod
    async def acquire(
        cls, semaphore: asyncio.Semaphore | None, *, wait: bool = False
    ) -> "RunSlot":
        if semaphore is not None:
            if not wait:
                # acquire() cannot suspend when capacity is available, so this
                # check-and-acquire is atomic on the server's event loop.
                if semaphore.locked():
                    raise ConversationRunLimitExceeded(
                        "Conversation run limit reached. Retry the request later."
                    )
            # ``wait=True`` is for a continuation whose message the caller was
            # already told was accepted (a re-armed run). It blocks for a token
            # instead of turning into a spurious 429 that would strand input.
            await semaphore.acquire()
        return cls(_RunPermit(semaphore))

    def share(self) -> "RunSlot":
        """Return another live handle to the same permit (no new token)."""
        permit = self._permit
        if permit is None:
            raise RuntimeError("run slot has already been released")
        return RunSlot(permit)

    @property
    def live_handles(self) -> int:
        """Number of handles currently holding this permit (0 once released)."""
        permit = self._permit
        return permit.refs if permit is not None else 0

    def release(self) -> bool:
        """Return this handle. True iff the underlying permit was returned."""
        permit = self._permit
        if permit is None:
            return False
        self._permit = None
        permit.refs -= 1
        if permit.refs <= 0 and permit.semaphore is not None:
            permit.semaphore.release()
            permit.semaphore = None
            return True
        return False

    def __enter__(self) -> "RunSlot":
        return self

    def __exit__(self, *_exc) -> None:
        self.release()


async def _pulse_execution_activity(stop: asyncio.Event) -> None:
    """Refresh the runtime idle timer every ``ACTIVITY_SIGNAL_INTERVAL`` while a
    run is in flight, same throttle as the ACP/stream activity signals below.

    Caller must set ``stop`` once the real work is done, not merely once an
    ``await`` on it returns (a shielded thread-pool worker can outlive that).
    """
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=ACTIVITY_SIGNAL_INTERVAL)
        except TimeoutError:
            update_last_execution_time()


def _log_emit_failure(event_kind: str, future: "asyncio.Future[None]") -> None:
    """Log an event emission that failed inside the executor thread."""
    if future.cancelled():
        return
    error = future.exception()
    if error is not None:
        logger.error(
            "Failed to emit %s from thread: %s", event_kind, error, exc_info=error
        )


def _without_agent_context_secret(
    agent: AgentBase,
    secret_name: str,
) -> AgentBase:
    context = agent.agent_context
    if context is None or not context.secrets or secret_name not in context.secrets:
        return agent
    secrets = dict(context.secrets)
    secrets.pop(secret_name, None)
    return agent.model_copy(
        update={"agent_context": context.model_copy(update={"secrets": secrets})}
    )


@dataclass
class _RunDispatch:
    ticket: Run
    generation: int
    started: asyncio.Future[bool]
    start_head: str | None = None
    task: asyncio.Task | None = None
    inputs: set[str] = field(default_factory=set)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    ended: bool = False

    def observe_input(self, event_id: str | None) -> None:
        if event_id is not None:
            self.inputs.add(event_id)
            self.changed.set()

    def finish(self) -> None:
        self.ended = True
        self.changed.set()


def _latest_user_input(events: EventLog, head: str) -> str | None:
    return next(
        (
            event.id
            for event in events.walk_back(head)
            if isinstance(event, MessageEvent) and event.source == "user"
        ),
        None,
    )


def _input_checksum(message: Message) -> str:
    return digest(encode(message.model_dump(mode="json", include={"role", "content"})))


class _SavedInputMoved(Exception):
    pass


@dataclass
class EventService:
    """
    Event service for a conversation running locally, analogous to a conversation
    in the SDK. Async mostly for forward compatibility
    """

    stored: StoredConversation
    conversations_dir: Path
    # Agent for a NEW conversation. meta.json (``stored``) no longer carries the
    # agent — base_state.json is its single source of truth — so the creating
    # caller passes it here. On resume this is ``None`` and the agent is loaded
    # from base_state.json.
    agent: AgentBase | None = None
    # Budget for a new conversation; base_state.json owns it from then on.
    initial_max_budget_per_run: float | None = field(default=None, kw_only=True)
    cipher: Cipher | None = None
    mcp_tool_provider: MCPToolProvider | None = None
    credential_bindings: dict[str, VersionedCredentialBinding] = field(
        default_factory=dict
    )
    bash_event_service: BashEventService | None = field(default=None, init=False)
    owner_instance_id: str = field(default_factory=lambda: uuid4().hex)
    lease_ttl_seconds: float = DEFAULT_LEASE_TTL_SECONDS
    trajectory_webhook: tuple[str, dict[str, str]] | None = field(
        default=None, kw_only=True
    )
    trajectory_delivery_interrupted: bool = field(default=False, init=False)
    _trajectory_upload: asyncio.Task | None = field(default=None, init=False)
    _trajectory_idle: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    _trajectory_dirty: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    _trajectory_cloud_disabled: asyncio.Event = field(
        default_factory=asyncio.Event, init=False
    )
    _trajectory_keepalive_until: float = field(default=0, init=False)
    _trajectory_ingress: IngressOutbox | None = field(default=None, init=False)
    _trajectory_receipt_task: asyncio.Task | None = field(default=None, init=False)
    _trajectory_receipt_dirty: asyncio.Event = field(
        default_factory=asyncio.Event, init=False
    )
    _input_dispatch_watch: set[str] = field(default_factory=set, init=False)
    _input_run_write_lock: threading.RLock = field(
        default_factory=threading.RLock, init=False
    )
    _trajectory_input_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock, init=False
    )
    _conversation: LocalConversation | None = field(default=None, init=False)
    _persisted_events: EventLog | None = field(default=None, init=False)
    _pub_sub: PubSub[Event] = field(
        default_factory=lambda: PubSub[Event](max_subscribers=50), init=False
    )
    # Its own fan-out, not the event bus: frames are not events, and only the
    # session socket consumes them.
    _stream_pub_sub: PubSub[StreamProgress] = field(
        default_factory=lambda: PubSub[StreamProgress](max_subscribers=50), init=False
    )
    _run_task: asyncio.Task | None = field(default=None, init=False)
    _run_dispatch: _RunDispatch | None = field(default=None, init=False)
    _run_worker: asyncio.Future[None] | None = field(default=None, init=False)
    # Set when a send_message(run=True) is rejected because a run is still
    # wrapping up; consumed by _run_and_publish to re-run the stranded message.
    _rerun_requested: bool = field(default=False, init=False)
    # Set only for the internal ACP interrupt/restart path triggered by a new
    # send_message(run=True). Explicit user pause/interrupt clears it so user
    # stop intent wins over an earlier automatic restart request.
    _acp_internal_rerun_requested: bool = field(default=False, init=False)
    # Incremented for explicit user pause/interrupt requests. Internal ACP
    # supersede restarts compare this generation after their interrupt drains
    # so a later Stop/Pause cannot be overwritten by an automatic restart.
    _explicit_interrupt_generation: int = field(default=0, init=False)
    _closing: bool = field(default=False, init=False)
    _run_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)
    _gateway_run_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)
    _model_update_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False
    )
    _active_gateway_runs: int = field(default=0, init=False)
    _callback_wrapper: AsyncCallbackWrapper | None = field(default=None, init=False)
    _lease: ConversationLease | None = field(default=None, init=False)
    _lease_generation: int | None = field(default=None, init=False)
    _lease_task: asyncio.Task | None = field(default=None, init=False)
    _external_lease_renewal: bool = field(default=False, init=False)
    _run_executor: ThreadPoolExecutor | None = field(default=None, init=False)
    _title_executor: TitleExecutor | None = field(default=None, init=False)
    _auto_title_task: asyncio.Task[None] | None = field(default=None, init=False)
    _title_jobs: dict[asyncio.Future[Any], Future[Any]] = field(
        default_factory=dict, init=False
    )
    # Runs calls that may block on this conversation's state lock, which a run
    # holds across whole tool steps. On the shared default executor those
    # waiters starve lock-free work server-wide (other conversations' event
    # reads); here they only queue behind their own conversation.
    _state_executor: ThreadPoolExecutor | None = field(default=None, init=False)
    _title_jobs: dict[asyncio.Future[Any], Future[Any]] = field(
        default_factory=dict, init=False
    )
    _run_semaphore: asyncio.Semaphore | None = field(default=None, init=False)
    # Permit for this conversation's current admission session. Held for the
    # whole chain of runs (initial run, any re-arm for stranded input, ACP
    # supersede restart, every /goal round) so a chained run cannot be refused in
    # the gap where a predecessor yields its permit. Released once the chain
    # ends (see _maybe_end_run_session).
    _run_session_slot: RunSlot | None = field(default=None, init=False)
    # Count of in-flight continuations that must keep the session permit alive
    # even though no run task is currently active (a live /goal loop, or the
    # ACP supersede window between interrupting the old prompt and starting the
    # replacement run).
    _run_session_pins: int = field(default=0, init=False)
    # Background task for a /goal loop that is running inside this conversation.
    _goal_loop_task: asyncio.Task | None = field(default=None, init=False)
    _goal_loop_outcome: GoalOutcome | None = field(default=None, init=False)
    # Monotonic clock of the last activity, used for idle eviction.
    _last_active_monotonic: float = field(default_factory=time.monotonic, init=False)
    # Monotonic clock of the last throttled streaming heartbeat.
    _last_stream_activity_signal: float = field(default=float("-inf"), init=False)
    # Keeps the in-flight run's idle-timer heartbeat task (_pulse_execution_
    # activity) referenced so asyncio cannot garbage-collect it mid-run.
    _run_heartbeat_task: asyncio.Task | None = field(default=None, init=False)
    # Subscribers attached at startup; later ones (e.g. websockets) are external.
    _internal_subscriber_ids: set[UUID] = field(default_factory=set, init=False)

    @property
    def conversation_dir(self):
        return self.conversations_dir / self.stored.id.hex

    @property
    def trajectory_ingress_enabled(self) -> bool:
        conversation = self._conversation
        return (
            self.trajectory_webhook is not None
            and isinstance(conversation, LocalConversation)
            and conversation._trajectory is not None
        )

    async def run_state_op[R](self, fn: Callable[..., R], *args: Any) -> R:
        """Run ``fn``, which acquires the state lock, off the event loop."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._state_executor, fn, *args)

    async def run_model_update[R](self, fn: Callable[..., R], *args: Any) -> R:
        """Serialize model changes even when the request is cancelled."""

        def update() -> R:
            with self._model_update_lock:
                return fn(*args)

        return await self.run_state_op(update)

    async def load_meta(self):
        meta_file = self.conversation_dir / "meta.json"
        self.stored = StoredConversation.model_validate_json(
            meta_file.read_text(),
            context=cipher_context(self.cipher),
        )

    async def save_meta(self, stored: StoredConversation | None = None) -> None:
        """Persist ``stored`` (default: the current metadata) to ``meta.json``.

        A new ``stored`` becomes ``self.stored`` only after the write succeeds,
        so a refused write (e.g. lost lease ownership) leaves no visible change.
        """
        new_stored = self.stored if stored is None else stored
        with self._write_guard():
            meta_file = self.conversation_dir / "meta.json"
            atomic_write_text(
                meta_file,
                new_stored.model_dump_json(context=cipher_context(self.cipher)),
            )
        self.stored = new_stored

    def _without_stored_secret(self, secret_name: str) -> StoredConversation:
        # meta.json (StoredConversation) no longer carries the agent, so there is
        # no agent_context secret to scrub here — only the stored secrets map.
        # The agent's own secret scrub happens on base_state.json (see
        # _scrub_persisted_credentials).
        secrets = dict(self.stored.secrets)
        secrets.pop(secret_name, None)
        return self.stored.model_copy(update={"secrets": secrets})

    async def _scrub_persisted_credentials(
        self,
        credential_bindings: Mapping[str, VersionedCredentialBinding] | None = None,
    ) -> None:
        bindings = (
            self.credential_bindings
            if credential_bindings is None
            else credential_bindings
        )
        if not bindings:
            return

        required_bindings = {
            name
            for name, binding in bindings.items()
            if isinstance(binding, HttpVersionedCredentialBinding)
        }
        if required_bindings:
            # Scrubbed durable credentials must never become a fallback again.
            self.stored = self.stored.model_copy(
                update={
                    "required_runtime_credential_bindings": (
                        self.stored.required_runtime_credential_bindings
                        | required_bindings
                    )
                }
            )

        context = cipher_context(self.cipher)
        base_state_file = self.conversation_dir / BASE_STATE
        meta_file = self.conversation_dir / "meta.json"
        legacy_auth_file = self.conversation_dir / "acp" / "codex" / "auth.json"
        codex_binding = bindings.get(CODEX_AUTH_SECRET_NAME)
        if codex_binding is not None and legacy_auth_file.exists():
            resolved = await codex_binding.load()
            if not is_valid_codex_auth(resolved.value):
                raise CredentialNeedsReauthentication(
                    "ChatGPT authentication is invalid. Please sign in again."
                )
        for secret_name in bindings:
            self.stored = self._without_stored_secret(secret_name)

        if (
            not base_state_file.exists()
            and not meta_file.exists()
            and not legacy_auth_file.exists()
        ):
            return

        with self._write_guard():
            if base_state_file.exists():
                state = ConversationState.model_validate_json(
                    base_state_file.read_text(),
                    context=context,
                )
                sources = dict(state.secret_registry.secret_sources)
                for secret_name in bindings:
                    sources.pop(secret_name, None)
                    state.agent = _without_agent_context_secret(
                        state.agent,
                        secret_name,
                    )
                state.secret_registry = state.secret_registry.model_copy(
                    update={"secret_sources": sources}
                )
                atomic_write_text(
                    base_state_file,
                    state.model_dump_json(exclude_none=True, context=context),
                )

            if meta_file.exists():
                atomic_write_text(
                    meta_file,
                    self.stored.model_dump_json(context=context),
                )
            if codex_binding is not None:
                legacy_auth_file.unlink(missing_ok=True)

    async def activate_credential_binding(
        self,
        secret_name: str,
        binding: VersionedCredentialBinding,
    ) -> None:
        existing = self.credential_bindings.get(secret_name)
        if isinstance(existing, HttpVersionedCredentialBinding) and isinstance(
            binding, HttpVersionedCredentialBinding
        ):
            if existing.url != binding.url:
                raise CredentialBindingActivationTooLate
            await self._scrub_persisted_credentials(
                {**self.credential_bindings, secret_name: binding}
            )
            existing.reauthorize(binding)
            return
        if existing is not None:
            raise CredentialBindingActivationTooLate

        conversation = self._conversation
        if conversation is None:
            raise CredentialBindingActivationTooLate

        state = conversation._state
        with state:
            if not isinstance(conversation.agent, ACPAgent):
                raise CredentialBindingActivationTooLate
            agent = cast(
                ACPAgent,
                _without_agent_context_secret(conversation.agent, secret_name),
            )
            try:
                agent.activate_file_credential_binding(secret_name, binding)
            except RuntimeError as exc:
                raise CredentialBindingActivationTooLate from exc

            self.credential_bindings[secret_name] = binding
            sources = dict(state.secret_registry.secret_sources)
            sources.pop(secret_name, None)
            state.secret_registry = state.secret_registry.model_copy(
                update={"secret_sources": sources}
            )
            state.agent = agent
            conversation.agent = agent
            self.stored = self._without_stored_secret(secret_name)
        await self._scrub_persisted_credentials()

    async def apply_resume_secrets(
        self,
        secrets: dict[str, SecretValue],
    ) -> None:
        conversation = self._conversation
        if conversation is None:
            raise ServiceInactive()
        secrets = {
            name: value
            for name, value in secrets.items()
            if name not in self.credential_bindings
        }
        if not secrets:
            return

        def _update() -> None:
            state = conversation._state
            with state:
                registry = state.secret_registry.model_copy(
                    update={
                        "secret_sources": dict(state.secret_registry.secret_sources)
                    }
                )
                registry.update_secrets(secrets)
                state.secret_registry = registry
                agent = conversation.agent
                if isinstance(agent, ACPAgent):
                    agent.restart_for_updated_credentials(secrets)

        await self.run_state_op(contextvars.copy_context().run, _update)
        await self.save_meta(
            self.stored.model_copy(
                update={"secrets": {**self.stored.secrets, **secrets}}
            )
        )

    def _write_guard(self):
        if self._lease is None or self._lease_generation is None:
            return nullcontext()
        return self._lease.guarded_write(self._lease_generation)

    def renew_lease(self) -> None:
        """Renew this service's conversation lease.

        Called by a centralized renewal loop (when ``_external_lease_renewal``
        is True) or by the per-service ``_renew_lease_loop`` background task.
        """
        if self._lease is None or self._lease_generation is None:
            return
        try:
            self._lease.renew(self._lease_generation)
        except ConversationOwnershipLostError:
            logger.warning(
                "Conversation lease lost while renewing: %s",
                self.stored.id,
            )
        except Exception:
            logger.exception(
                "Failed to renew conversation lease for %s",
                self.stored.id,
            )

    async def _renew_lease_loop(self) -> None:
        if self._lease is None or self._lease_generation is None:
            return
        try:
            while True:
                await asyncio.sleep(LEASE_RENEW_INTERVAL_SECONDS)
                self.renew_lease()
        except asyncio.CancelledError:
            raise

    def get_conversation(self):
        if not self._conversation:
            raise ServiceInactive()
        return self._conversation

    @classmethod
    def for_persisted_events(
        cls, stored: StoredConversation, conversations_dir: Path
    ) -> "EventService":
        """Open append-only history without starting a conversation runtime."""
        service = cls(stored=stored, conversations_dir=conversations_dir)
        conversation_dir = conversations_dir / stored.id.hex
        service._persisted_events = EventLog(
            LocalFileStore(str(conversation_dir)), dir_path=EVENTS_DIR
        )
        return service

    def _events_for_read(self) -> EventLog:
        if self._persisted_events is not None:
            return self._persisted_events
        if self._conversation is None:
            raise ServiceInactive()
        return self._conversation._state.events

    def _get_event_sync(self, event_id: str) -> Event | None:
        """Private sync function to get a single event.

        Reads directly from the EventLog without acquiring the state lock.
        EventLog reads are safe without the FIFOLock because events are
        append-only and immutable once written. Returns None for an unknown id.
        """
        events = self._events_for_read()
        try:
            index = events.get_index(event_id)
        except KeyError:
            return None
        return events[index]

    async def get_event(self, event_id: str) -> Event | None:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._get_event_sync, event_id)

    def _event_matches_filters(
        self,
        event: Event,
        kind: str | None,
        source: str | None,
        body: str | None,
        timestamp_gte_str: str | None,
        timestamp_lt_str: str | None,
    ) -> bool:
        """Return True if ``event`` matches all of the provided filters."""
        if kind is not None:
            # Accept the bare class name (the wire ``kind`` value, as the route
            # docs and the TypeScript client use) or the fully-qualified path.
            cls = type(event)
            if kind != cls.__name__ and kind != f"{cls.__module__}.{cls.__name__}":
                return False
        if source is not None and event.source != source:
            return False
        if timestamp_gte_str is not None and event.timestamp < timestamp_gte_str:
            return False
        if timestamp_lt_str is not None and event.timestamp >= timestamp_lt_str:
            return False
        # ``body`` is the most expensive filter (deserializes message content),
        # so evaluate it last.
        if body is not None and not self._event_matches_body(event, body):
            return False
        return True

    def _get_searchable_event(self, events: EventsListBase, index: int) -> Event | None:
        try:
            event = events[index]
        except (FileNotFoundError, UnicodeDecodeError, ValidationError) as exc:
            logger.warning(
                "Skipping unreadable event at index %d for conversation %s (%s)",
                index,
                self.stored.id,
                type(exc).__name__,
            )
            return None
        if (
            isinstance(event, ConversationErrorEvent)
            and event.code == UNREADABLE_EVENT_FILE_CODE
        ):
            return None  # the log's stand-in for a damaged file
        return event

    def _search_events_sync(
        self,
        page_id: str | None = None,
        limit: int = 100,
        kind: str | None = None,
        source: str | None = None,
        body: str | None = None,
        sort_order: EventSortOrder = EventSortOrder.TIMESTAMP,
        timestamp__gte: datetime | None = None,
        timestamp__lt: datetime | None = None,
    ) -> EventPage:
        """Private sync function to search events.

        Reads directly from the EventLog without acquiring the state lock.
        EventLog reads are safe without the FIFOLock because events are
        append-only and immutable once written.

        Performance:
            Events are appended in chronological order and never reordered,
            so the on-disk index order matches the timestamp sort order.
            We exploit that by iterating the underlying ``Sequence`` lazily
            by index (forward for TIMESTAMP, backward for TIMESTAMP_DESC),
            stopping as soon as we have ``limit + 1`` filter matches.

            This turns ``search_events`` from O(N) disk reads + O(N log N)
            sort into O(limit + skipped) reads with no sort, which is the
            difference between "loads instantly" and "blocks for seconds"
            for long conversations.
        """
        events = self._events_for_read()
        total = len(events)

        # Convert datetime to ISO string for comparison (ISO strings are comparable)
        timestamp_gte_str = timestamp__gte.isoformat() if timestamp__gte else None
        timestamp_lt_str = timestamp__lt.isoformat() if timestamp__lt else None

        reverse = sort_order == EventSortOrder.TIMESTAMP_DESC

        # Resolve page_id to a starting index. Prefer the EventLog's O(1)
        # id-to-index map; fall back to a linear scan for plain sequences
        # (e.g. in tests). An unknown page_id falls back to the natural
        # start of the iteration order, matching prior behavior.
        start_index: int | None = None
        if page_id:
            get_index = getattr(events, "get_index", None)
            if get_index is not None:
                try:
                    start_index = get_index(page_id)
                except KeyError:
                    start_index = None
            else:
                for i in range(total):
                    event = self._get_searchable_event(events, i)
                    if event is not None and event.id == page_id:
                        start_index = i
                        break
        if start_index is None:
            start_index = total - 1 if reverse else 0

        if reverse:
            indices: range = range(start_index, -1, -1)
        else:
            indices = range(start_index, total)

        items: list[Event] = []
        next_page_id: str | None = None
        for i in indices:
            event = self._get_searchable_event(events, i)
            if event is None:
                continue
            if not self._event_matches_filters(
                event, kind, source, body, timestamp_gte_str, timestamp_lt_str
            ):
                continue
            if len(items) >= limit:
                next_page_id = event.id
                break
            items.append(event)

        return EventPage(items=items, next_page_id=next_page_id)

    def _scan_sync(
        self, take: Callable[[Iterator[Event]], _T], newest_first: bool
    ) -> _T:
        events = self._events_for_read()
        total = len(events)
        indices = range(total - 1, -1, -1) if newest_first else range(total)
        return take(
            event
            for i in indices
            if (event := self._get_searchable_event(events, i)) is not None
        )

    async def scan_events(
        self,
        take: Callable[[Iterator[Event]], _T],
        *,
        newest_first: bool = True,
    ) -> _T:
        """``take`` applied to the event log, read lazily in log order.

        Unlike :meth:`search_events`, whose page keeps reading until it has
        ``limit + 1`` matches, the read ends when ``take`` stops iterating, so
        a caller that wants the latest match reads only back to it.
        """
        return await asyncio.to_thread(self._scan_sync, take, newest_first)

    async def search_events(
        self,
        page_id: str | None = None,
        limit: int = 100,
        kind: str | None = None,
        source: str | None = None,
        body: str | None = None,
        sort_order: EventSortOrder = EventSortOrder.TIMESTAMP,
        timestamp__gte: datetime | None = None,
        timestamp__lt: datetime | None = None,
    ) -> EventPage:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None,
            self._search_events_sync,
            page_id,
            limit,
            kind,
            source,
            body,
            sort_order,
            timestamp__gte,
            timestamp__lt,
        )

    def _count_events_sync(
        self,
        kind: str | None = None,
        source: str | None = None,
        body: str | None = None,
        timestamp__gte: datetime | None = None,
        timestamp__lt: datetime | None = None,
    ) -> int:
        """Private sync function to count events.

        Reads directly from the EventLog without acquiring the state lock.
        EventLog reads are safe without the FIFOLock because events are
        append-only and immutable once written.
        """
        events = self._events_for_read()

        # Fast path: with no filters, the count is just the sequence length
        # and we can avoid reading any event payloads from disk.
        if (
            kind is None
            and source is None
            and body is None
            and timestamp__gte is None
            and timestamp__lt is None
        ):
            return len(events)

        # Convert datetime to ISO string for comparison (ISO strings are comparable)
        timestamp_gte_str = timestamp__gte.isoformat() if timestamp__gte else None
        timestamp_lt_str = timestamp__lt.isoformat() if timestamp__lt else None

        count = 0
        for i in range(len(events)):
            event = self._get_searchable_event(events, i)
            if event is None:
                continue
            if self._event_matches_filters(
                event, kind, source, body, timestamp_gte_str, timestamp_lt_str
            ):
                count += 1
        return count

    async def count_events(
        self,
        kind: str | None = None,
        source: str | None = None,
        body: str | None = None,
        timestamp__gte: datetime | None = None,
        timestamp__lt: datetime | None = None,
    ) -> int:
        """Count events matching the given filters."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None,
            self._count_events_sync,
            kind,
            source,
            body,
            timestamp__gte,
            timestamp__lt,
        )

    def _get_execution_status_sync(self) -> ConversationExecutionStatus:
        if not self._conversation:
            raise ServiceInactive()
        with self._conversation._state as state:
            return state.execution_status

    async def _get_execution_status(self) -> ConversationExecutionStatus:
        return await self.run_state_op(self._get_execution_status_sync)

    def _mark_error_status_sync(self) -> None:
        """Force the conversation into ERROR status (idempotent backstop).

        Called when a run task raised before the conversation could set its own
        ERROR status — e.g. an exception in ``init_state``, which executes
        outside ``run()``/``arun()``'s try-block (via ``_ensure_agent_ready()``).
        Without this, the run's finally would publish a stale non-error status
        (IDLE/RUNNING) and the failure would look like a clean stop. No-op once
        the status is already ERROR. Best-effort: never raises (the caller is an
        error handler).
        """
        if not self._conversation:
            return
        with self._conversation._state as state:
            if state.execution_status != ConversationExecutionStatus.ERROR:
                state.transition(
                    ConversationExecutionStatus.ERROR, "run failed outside the run loop"
                )

    def _publish_error_event_sync(self, exc: BaseException) -> None:
        """Emit a ConversationErrorEvent so the UI sees the failure detail.

        For LLM/runtime failures that would otherwise only reach the logs — the
        run-loop backstop and auto-title generation (issue #16686). Best-effort:
        never raises (the caller is an error handler).
        """
        if not self._conversation:
            return
        try:
            error_event = ConversationErrorEvent(
                source="environment",
                code=type(exc).__name__,
                detail=str(exc),
            )
            with self._conversation._state:
                self._conversation._on_event(error_event)
        except Exception:
            logger.exception("Failed to publish backstop ConversationErrorEvent")

    def _create_state_update_event_sync(self) -> ConversationStateUpdateEvent:
        if not self._conversation:
            raise ServiceInactive()
        state = self._conversation._state
        with state:
            event = ConversationStateUpdateEvent.from_conversation_state(state)
        return _without_skill_bodies(event)

    def _create_initial_state_sync(
        self,
    ) -> tuple[ConversationStateUpdateEvent, int]:
        if not self._conversation:
            raise ServiceInactive()
        state = self._conversation._state
        with state:
            return self._create_state_update_event_sync(), len(state.events)

    async def _create_state_update_event(self) -> ConversationStateUpdateEvent:
        return await self.run_state_op(self._create_state_update_event_sync)

    def _event_matches_body(self, event: Event, body: str) -> bool:
        """Check if event's message content matches body filter (case-insensitive)."""
        # Import here to avoid circular imports
        from openhands.sdk.event.llm_convertible.message import MessageEvent
        from openhands.sdk.llm.message import content_to_str

        # Only check MessageEvent instances for body content
        if not isinstance(event, MessageEvent):
            return False

        # Extract text content from the message
        text_parts = content_to_str(event.llm_message.content)

        # Also check extended content if present
        if event.extended_content:
            extended_text_parts = content_to_str(event.extended_content)
            text_parts.extend(extended_text_parts)

        # Also check reasoning content if present
        if event.reasoning_content:
            text_parts.append(event.reasoning_content)

        # Combine all text content and perform case-insensitive substring match
        full_text = " ".join(text_parts).lower()
        return body.lower() in full_text

    async def batch_get_events(self, event_ids: list[str]) -> list[Event | None]:
        """Given a list of ids, get events (Or none for any which were not found)"""
        results = await asyncio.gather(
            *[self.get_event(event_id) for event_id in event_ids]
        )
        return results

    async def reserve_run_slot(self) -> RunSlot | None:
        """Claim run capacity before saving input that must not outlive a 429.

        Returns ``None`` when this conversation already holds a run permit or
        still has a run task wrapping up: ``run()`` then reuses that permit or
        re-arms, so no fresh capacity is needed. Pass the returned slot to
        ``send_message(..., run_slot=...)`` and release it afterwards.

        Raises:
            ConversationRunLimitExceeded: If all server run slots are occupied.
        """
        task = self._run_task
        if self._run_session_slot is not None or (task is not None and not task.done()):
            return None
        return await RunSlot.acquire(self._run_semaphore)

    async def send_message(
        self,
        message: Message,
        run: bool = False,
        _from_goal_loop: bool = False,
        *,
        run_slot: RunSlot | None = None,
        sender: str | None = None,
        keep_goal_loop: bool = False,
        ingress_channel: IngressChannel | None = None,
        request_id: str | None = None,
    ) -> str | None:
        """Append a message and, with ``run``, start a run to handle it.

        ``sender`` is recorded on the saved event; see
        :data:`openhands.sdk.conversation.types.CONVERSATION_SENDER_PREFIX`.

        ``keep_goal_loop`` leaves an active ``/goal`` loop running, for
        messages the server delivers rather than the user writes.
        """
        conversation = self._conversation
        if conversation is None or self._closing:
            raise ServiceInactive()
        forwarded_ref = current_ingress_reference()
        if forwarded_ref is not None and not self.trajectory_ingress_enabled:
            raise Unavailable("Conversation trajectory ingress is unavailable")
        # A normal user message supersedes any active /goal loop in this
        # conversation. The goal loop's own messages pass _from_goal_loop=True.
        stop_goal = not (_from_goal_loop or keep_goal_loop)
        explicit_interrupt_generation = self._explicit_interrupt_generation
        if _from_goal_loop and sender is None:
            sender = GOAL_LOOP_SENDER
        send_message = (
            partial(conversation.send_message, sender=sender)
            if sender is not None
            else conversation.send_message
        )
        capture = (
            conversation._trajectory
            if isinstance(conversation, LocalConversation)
            else None
        )
        if capture is not None and (
            forwarded_ref is not None
            or (ingress_channel is not None and self.trajectory_webhook is not None)
        ):
            assert isinstance(conversation, LocalConversation)
            reference = forwarded_ref or request_id or uuid4().hex
            return await self._receive_trajectory_input(
                conversation,
                capture,
                reference,
                message,
                sender,
                run=run,
                run_slot=run_slot,
                interrupt_generation=explicit_interrupt_generation,
                channel=ingress_channel,
                forwarded=forwarded_ref is not None,
                stop_goal=stop_goal,
            )
        if stop_goal:
            await self.stop_goal_loop()
        if capture is None:
            await self.run_state_op(send_message, message)
        else:

            def save_input() -> None:
                with conversation._state, capture._write_lock:
                    if self._closing:
                        raise ServiceInactive()
                    send_message(message)
                    capture.checkpoint(self._write_guard)

            await self.run_state_op(contextvars.copy_context().run, save_input)
        if run:
            await self._run_message(explicit_interrupt_generation, run_slot)
        return None

    async def _run_message(
        self,
        explicit_interrupt_generation: int,
        run_slot: RunSlot | None,
        *,
        input_id: str | None = None,
        on_admitted: Callable[[Run, bool], None] | None = None,
    ) -> bool | None:
        if self._explicit_interrupt_generation != explicit_interrupt_generation:
            return False
        run = (
            partial(self._run, input_id=input_id, on_admitted=on_admitted)
            if on_admitted is not None
            else self.run
        )
        (
            did_mark_acp_prompt_superseded,
            active_acp_prompt_has_latest_message,
        ) = await self._mark_running_acp_prompt_superseded()
        if did_mark_acp_prompt_superseded:
            # Pin the session permit *before* killing the in-flight prompt.
            # The interrupt below makes that run yield its permit on the way
            # out; if the replacement run then had to acquire a fresh one it
            # could be refused (429) after we already destroyed the
            # conversation's working run. The pin keeps the permit the
            # outgoing run holds alive across the supersede window.
            self._pin_run_session()
            self._acp_internal_rerun_requested = True
            try:
                await self.interrupt(internal_acp_rerun=True)
                if self._explicit_interrupt_generation != explicit_interrupt_generation:
                    return False
                dispatched = await run(
                    acp_internal_rerun_generation=explicit_interrupt_generation,
                    run_slot=run_slot,
                )
                self._acp_internal_rerun_requested = False
                return dispatched
            except ConversationAlreadyRunning:
                # If a run is still wrapping up (its wait_for_pending
                # tail), the message we just appended won't be picked up
                # by it, so record explicit run intent for
                # _run_and_publish to honor once that task clears. Tracking
                # the request — rather than inferring it later from an IDLE
                # status — is what keeps a deliberate run=False append, or an
                # IDLE reached via another path, from triggering an unwanted
                # run.
                if not active_acp_prompt_has_latest_message:
                    self._rerun_requested = True
                    self._acp_internal_rerun_requested = True
                if input_id is not None and on_admitted is not None:
                    return await self._await_trajectory_dispatch(
                        explicit_interrupt_generation, input_id, on_admitted
                    )
                return True
            except ValueError:
                # ServiceInactive is terminal and must not re-arm.
                return False
            finally:
                self._unpin_run_session()
        else:
            try:
                dispatched = await run(
                    acp_internal_rerun_generation=explicit_interrupt_generation,
                    run_slot=run_slot,
                )
                self._acp_internal_rerun_requested = False
                return dispatched
            except ConversationRunLimitExceeded as exc:
                # Nothing was interrupted here, so a capacity refusal is a
                # clean backpressure signal. The message is already saved,
                # so tell the caller to retry /run without resending.
                raise ConversationRunLimitExceeded(
                    "Message saved, but the conversation run limit was "
                    "reached. Retry POST /api/conversations/"
                    f"{self.stored.id}/run without resending the message."
                ) from exc
            except ConversationAlreadyRunning:
                if not active_acp_prompt_has_latest_message:
                    self._rerun_requested = True
                if input_id is not None and on_admitted is not None:
                    return await self._await_trajectory_dispatch(
                        explicit_interrupt_generation, input_id, on_admitted
                    )
                return True
            except ValueError:
                return False

    async def _await_trajectory_dispatch(
        self,
        interrupt_generation: int,
        event_id: str,
        on_admitted: Callable[[Run, bool], None],
    ) -> bool:
        try:
            async with asyncio.timeout(QUEUED_INPUT_DISPATCH_TIMEOUT_SECONDS):
                while self._explicit_interrupt_generation == interrupt_generation:
                    current = self._run_dispatch
                    if current is None:
                        break
                    if current.generation == interrupt_generation:
                        if event_id in current.inputs:
                            await self.run_state_op(on_admitted, current.ticket, True)
                            return True
                        if not current.ended:
                            current.changed.clear()
                            await current.changed.wait()
                            continue
                    task = current.task
                    if task is None:
                        break
                    await asyncio.wait({task})
                    if self._run_dispatch is current:
                        break
        except TimeoutError:
            pass
        if self._explicit_interrupt_generation != interrupt_generation:
            return False
        raise Unavailable("Trajectory input run disposition is unresolved")

    async def _receive_trajectory_input(
        self,
        conversation: LocalConversation,
        capture: ShadowCapture,
        reference: str,
        message: Message,
        sender: str | None,
        *,
        run: bool,
        run_slot: RunSlot | None,
        interrupt_generation: int,
        channel: IngressChannel | None,
        forwarded: bool,
        stop_goal: bool,
    ) -> str:
        event_id = str(UUID(reference))
        outbox = self._trajectory_ingress
        if outbox is None:
            raise Unavailable("Trajectory ingress checkpoint is unavailable")
        receipt = IngressReceipt(
            reference=reference,
            kind="input",
            channel=channel or "agent_server_api",
            input_sha256=_input_checksum(message),
            run_requested=run,
            forwarded=forwarded,
        )
        local_only = forwarded and channel is None
        async with self._trajectory_input_lock:
            try:
                if not capture.checkpoint_available:
                    await self.run_state_op(
                        self._prepare_trajectory_checkpoint, capture
                    )
                await self.run_state_op(
                    partial(
                        outbox.record,
                        capture.capture_id,
                        receipt,
                        "requested",
                        local=local_only,
                    )
                )
                if run:
                    self._input_dispatch_watch.add(event_id)
                if stop_goal and await self.get_event(event_id) is None:
                    await self.stop_goal_loop()
                async with self._run_lock:
                    saved, newly_accepted, newly_saved = await self.run_state_op(
                        self._save_trajectory_input,
                        conversation,
                        capture,
                        receipt,
                        event_id,
                        message,
                        sender,
                        local_only,
                    )
                    if newly_accepted and self._callback_wrapper is not None:
                        self._callback_wrapper(saved)
                    disposition = (
                        await self.run_state_op(
                            self._claim_input_run,
                            capture.capture_id,
                            receipt,
                            event_id,
                            newly_saved,
                        )
                        if run
                        else None
                    )
                if disposition is not None:
                    await self._dispatch_trajectory_input(
                        conversation,
                        capture,
                        receipt,
                        event_id,
                        interrupt_generation,
                        run_slot,
                        local_only,
                        disposition,
                        newly_saved,
                    )
            finally:
                self._start_trajectory_receipts()
        return saved.id

    def _input_run_path(self, event_id: str) -> Path:
        return self.conversation_dir / f".trajectory-input-run-{event_id}"

    def _save_input_run(self, event_id: str, status: str) -> None:
        try:
            with self._input_run_write_lock, self._write_guard():
                atomic_write_text(self._input_run_path(event_id), status)
        except OSError as error:
            raise Unavailable(
                "Trajectory input run disposition is unavailable"
            ) from error

    def _record_native_input(self, run_id: str, event_id: str) -> None:
        try:
            if str(UUID(event_id)) != event_id:
                return
        except ValueError:
            return
        try:
            with self._input_run_write_lock:
                stored = self._input_run_path(event_id).read_text()
                if stored in {"pending", "ready", "capacity_refused"} or stored == (
                    f"attempt:{run_id}"
                ):
                    self._save_input_run(event_id, f"seen:{run_id}")
        except FileNotFoundError:
            return
        except (OSError, ValueError, Unavailable, ConversationOwnershipLostError):
            logger.warning("Trajectory input observation could not be persisted")

    def _unresolved_input_dispatches(self, capture_id: str) -> set[str]:
        outbox = self._trajectory_ingress
        assert outbox is not None
        pending = set()
        for event_id in outbox.unresolved_input_runs(capture_id):
            with suppress(ValueError):
                if str(UUID(event_id)) == event_id:
                    pending.add(event_id)
        return pending

    def _claim_input_run(
        self, capture_id: str, receipt: IngressReceipt, event_id: str, newly_saved: bool
    ) -> str:
        outbox = self._trajectory_ingress
        assert outbox is not None
        if outbox.has_completed(receipt.reference):
            return "completed"
        try:
            stored = self._input_run_path(event_id).read_text()
        except FileNotFoundError:
            stored = "new"
        except (OSError, ValueError) as error:
            raise Unavailable(
                "Trajectory input run disposition is unavailable"
            ) from error
        if stored in {"new", "ready", "pending", "capacity_refused"} and (
            outbox.stopped_after_request(receipt.reference)
        ):
            self._save_input_run(event_id, "not_dispatched")
            return "not_dispatched"
        unadmitted = stored == "pending" and (
            newly_saved or not outbox.has_admissions(capture_id)
        )
        if stored not in {"new", "ready", "capacity_refused"} and not unadmitted:
            return (
                "ambiguous"
                if stored in {"claimed", "completed", "resolved"}
                else stored
            )
        if stored in {"new", "capacity_refused"}:
            self._save_input_run(event_id, "ready")
        return "claimed"

    def _unresolved_input_conflict(self) -> Conflict:
        return Conflict(
            "Trajectory input run disposition is unresolved. Review the conversation "
            f"and resume with POST /api/conversations/{self.stored.id}/run.",
            extra={"trajectory_run_unresolved": True},
        )

    @staticmethod
    def _input_run_reached_outcome(
        conversation: LocalConversation,
        capture: ShadowCapture,
        event_id: str,
        run_id: str,
        resumed: bool = False,
    ) -> bool:
        journal = capture.journal
        if journal is None:
            return False
        start = journal.get_record(f"run_start:{run_id}")
        if start is None:
            return False
        start_head = start.data.get("branch_head")
        acp = isinstance(conversation.agent, ACPAgent)
        observed = None
        if start_head != event_id or (resumed and acp):
            observed = journal.get_record(f"input_dispatch:{run_id}:{event_id}")
            if (
                observed is None
                or observed.run_id != run_id
                or observed.data.get("event_id") != event_id
            ):
                return False
        end = journal.get_record(f"run_end:{run_id}")
        if end is None or end.data.get("status") not in {
            ConversationExecutionStatus.FINISHED,
            ConversationExecutionStatus.STUCK,
            ConversationExecutionStatus.WAITING_FOR_CONFIRMATION,
        }:
            return False
        if observed is not None and not (
            start.sequence < observed.sequence < end.sequence
        ):
            return False
        head = end.data.get("branch_head")
        if not isinstance(head, str):
            return False
        with conversation._state as state:
            if event_id not in state.events or head not in state.events:
                return False
            if not acp and start_head != event_id:
                if isinstance(start_head, str) and start_head in state.events:
                    if (
                        state.events.get_index(event_id)
                        <= state.events.get_index(start_head)
                        and _latest_user_input(state.events, start_head) != event_id
                    ):
                        return False
                elif start_head is None:
                    saved = journal.get_record(f"event:{event_id}")
                    if saved is None or saved.sequence <= start.sequence:
                        return False
                else:
                    return False
            return any(
                event.id == event_id
                for event in state.events.walk_back(head, until=event_id)
            )

    async def _dispatch_trajectory_input(
        self,
        conversation: LocalConversation,
        capture: ShadowCapture,
        receipt: IngressReceipt,
        event_id: str,
        interrupt_generation: int,
        run_slot: RunSlot | None,
        local_only: bool,
        disposition: str,
        newly_saved: bool,
    ) -> None:
        if disposition == "completed":
            self._input_dispatch_watch.discard(event_id)
            return
        if disposition == "not_dispatched":
            raise Unavailable("Trajectory input run was not dispatched")
        outbox = self._trajectory_ingress
        assert outbox is not None

        def admitted(run: Run, seen: bool) -> None:
            with self._input_run_write_lock:
                if seen:
                    with suppress(FileNotFoundError):
                        stored = self._input_run_path(event_id).read_text()
                        if stored.startswith("resume:"):
                            raise self._unresolved_input_conflict()
                        if stored == "resolved":
                            return
                phase = "seen" if seen else "attempt"
                self._save_input_run(event_id, f"{phase}:{run.run_id}")

        try:
            if disposition == "claimed":
                try:
                    if newly_saved:
                        dispatched = await self._run_message(
                            interrupt_generation,
                            run_slot,
                            input_id=event_id,
                            on_admitted=admitted,
                        )
                    else:
                        try:
                            dispatched = await self._run(
                                acp_internal_rerun_generation=interrupt_generation,
                                run_slot=run_slot,
                                input_id=event_id,
                                on_admitted=admitted,
                                recover_saved_input=True,
                            )
                        except ConversationAlreadyRunning:
                            dispatched = await self._await_trajectory_dispatch(
                                interrupt_generation, event_id, admitted
                            )
                except ConversationRunLimitExceeded:
                    await self.run_state_op(
                        self._save_input_run, event_id, "capacity_refused"
                    )
                    raise
                if dispatched is not True:
                    await self.run_state_op(
                        self._save_input_run, event_id, "not_dispatched"
                    )
                    raise Unavailable("Trajectory input run was not dispatched")
            else:
                phase, _, run_id = disposition.partition(":")
                active = self._run_dispatch
                matches_active = (
                    active is not None
                    and event_id in active.inputs
                    and active.generation == interrupt_generation
                    and self._explicit_interrupt_generation == interrupt_generation
                    and (phase == "pending" or active.ticket.run_id == run_id)
                    and phase != "resume"
                    and not active.ended
                )
                if matches_active:
                    assert active is not None
                    await self.run_state_op(admitted, active.ticket, True)
                elif phase not in {
                    "attempt",
                    "seen",
                    "resume",
                } or not await self.run_state_op(
                    self._input_run_reached_outcome,
                    conversation,
                    capture,
                    event_id,
                    run_id,
                    phase == "resume",
                ):
                    if phase in {"attempt", "seen", "resume"} or (
                        active is None or active.ended
                    ):
                        raise self._unresolved_input_conflict()
                    raise Unavailable("Trajectory input run disposition is unresolved")

            if disposition.startswith("resume:"):
                completed = await self.run_state_op(
                    outbox.complete_resumed_input, capture.capture_id, event_id
                )
                if not completed and not outbox.has_completed(receipt.reference):
                    raise Unavailable("Trajectory input run disposition is unavailable")
            else:
                await self.run_state_op(
                    partial(
                        outbox.record,
                        capture.capture_id,
                        receipt,
                        "completed",
                        event_id=event_id,
                        local=local_only,
                    )
                )
            self._input_dispatch_watch.discard(event_id)
            # Older senders require this marker on replay.
            try:
                await self.run_state_op(self._save_input_run, event_id, "resolved")
            except Unavailable:
                logger.warning(
                    "Trajectory input rollback marker could not be persisted"
                )
        except (OSError, ValueError, sqlite3.Error) as error:
            raise Unavailable(
                "Trajectory input run disposition is unavailable"
            ) from error

    def _native_input_at_start(
        self,
        conversation: LocalConversation,
        head: str | None,
        explicit: bool = False,
    ) -> tuple[int, str | None]:
        with conversation._state as state:
            if head is None or head not in state.events:
                return len(state.events) - 1, None
            index = state.events.get_index(head)
            if (
                explicit or self._input_dispatch_watch
            ) and state.execution_status != ConversationExecutionStatus.FINISHED:
                if head in self._input_dispatch_watch:
                    return index, head
                latest = _latest_user_input(state.events, head)
                if explicit or latest in self._input_dispatch_watch:
                    return index, latest
            return index, None

    @staticmethod
    def _matches_requested_input(
        conversation: LocalConversation,
        capture: ShadowCapture,
        event_id: str,
        input_sha256: str,
    ) -> bool:
        journal = capture.journal
        if journal is None:
            return False
        recorded = journal.get_record(f"event:{event_id}")
        if (
            recorded is None
            or recorded.kind != "event"
            or recorded.data.get("event_kind") != "MessageEvent"
            or recorded.data.get("ingress_ref") != UUID(event_id).hex
            or recorded.data.get("event_id") != event_id
        ):
            return False
        with conversation._state as state:
            if event_id not in state.events:
                return False
            saved = state.events[state.events.get_index(event_id)]
            return (
                isinstance(saved, MessageEvent)
                and saved.source == "user"
                and _input_checksum(saved.llm_message) == input_sha256
            )

    def _record_resumed_input(
        self,
        conversation: LocalConversation,
        capture: ShadowCapture,
        run_id: str,
        event_id: str,
    ) -> tuple[bool, str | None]:
        outbox = self._trajectory_ingress
        assert outbox is not None
        request = outbox.resumable_input(capture.capture_id, event_id)
        if request is None:
            return False, None
        accepted, input_sha256 = request
        if not accepted and not self._matches_requested_input(
            conversation, capture, event_id, input_sha256
        ):
            return False, None
        stored = "new"
        with suppress(FileNotFoundError):
            stored = self._input_run_path(event_id).read_text()
        phase, _, previous_run = stored.partition(":")
        if phase not in {"attempt", "seen", "resume"} or not (
            self._input_run_reached_outcome(
                conversation, capture, event_id, previous_run, phase == "resume"
            )
        ):
            self._save_input_run(event_id, f"resume:{run_id}")
        return True, None if accepted else input_sha256

    def _complete_resumed_input(
        self,
        conversation: LocalConversation,
        capture: ShadowCapture,
        run_id: str,
        event_id: str,
        input_sha256: str | None,
    ) -> bool:
        outbox = self._trajectory_ingress
        if (
            outbox is None
            or not capture.checkpoint_available
            or not self._input_run_reached_outcome(
                conversation, capture, event_id, run_id, resumed=True
            )
        ):
            return False
        self._checkpoint_trajectory_input(capture)
        if not capture.checkpoint_available or not outbox.complete_resumed_input(
            capture.capture_id, event_id, input_sha256
        ):
            return False
        try:
            self._save_input_run(event_id, "resolved")
        except Unavailable:
            logger.warning("Trajectory input rollback marker could not be persisted")
        return True

    def _prepare_trajectory_checkpoint(self, capture: ShadowCapture) -> None:
        outbox = self._trajectory_ingress
        if not capture.has_checkpoint_target or outbox is None:
            raise Unavailable("Trajectory checkpoint is unavailable")
        outbox.record_capture_gap(capture.capture_id)
        capture.mark_checkpoint_gap()

    def _checkpoint_trajectory_input(self, capture: ShadowCapture) -> None:
        if not capture.checkpoint_available:
            self._prepare_trajectory_checkpoint(capture)
            if not capture.checkpoint_available:
                return
        try:
            capture.checkpoint(self._write_guard, require_durable=True)
        except ShadowCheckpointError as error:
            if capture.checkpoint_available:
                raise Unavailable(
                    "Trajectory input checkpoint is unavailable"
                ) from error
            self._prepare_trajectory_checkpoint(capture)

    def _save_trajectory_input(
        self,
        conversation: LocalConversation,
        capture: ShadowCapture,
        receipt: IngressReceipt,
        event_id: str,
        message: Message,
        sender: str | None,
        local_only: bool,
    ) -> tuple[MessageEvent, bool, bool]:
        outbox = self._trajectory_ingress
        assert outbox is not None
        with conversation._state, capture._write_lock:
            if self._closing:
                raise ServiceInactive()
            events = conversation._state.events
            already_saved = event_id in events
            if not already_saved:
                task = self._run_task
                if receipt.run_requested:
                    disposition = (
                        "pending" if task is not None and not task.done() else "ready"
                    )
                    self._save_input_run(event_id, disposition)
                with use_ingress(receipt.reference, hold_event_id=event_id):
                    conversation.send_message(
                        message, sender=sender, message_event_id=event_id
                    )
            saved = events[events.get_index(event_id)]
            if (
                not isinstance(saved, MessageEvent)
                or saved.source != "user"
                or saved.llm_message != message
                or saved.sender != sender
            ):
                raise Conflict("Trajectory ingress reference conflicts")
            if already_saved:
                conversation._restore_saved_user_message(saved)
                if (
                    capture.checkpoint_available
                    and capture.journal is not None
                    and not capture.journal.contains(f"event:{event_id}")
                ):
                    with use_ingress(receipt.reference):
                        capture.witness_event(saved)
                        capture.append_event(saved)
            self._checkpoint_trajectory_input(capture)
        accepted = outbox.record(
            capture.capture_id,
            receipt,
            "accepted",
            event_id=saved.id,
            local=local_only,
        )
        return saved, accepted, not already_saved

    async def run_saved_message_when_free(self) -> None:
        """Run for a message already saved, waiting for a free run slot.

        For server deliveries that :meth:`send_message` saved but could not run
        because every slot was taken (``ConversationRunLimitExceeded``): the
        sender was told nothing and nobody would retry, so this waits for
        capacity instead. A run that started meanwhile takes the message or is
        re-armed for it.
        """
        if not self._conversation:
            raise ServiceInactive()
        with await RunSlot.acquire(self._run_semaphore, wait=True) as run_slot:
            try:
                await self.run(run_slot=run_slot)
            except ConversationAlreadyRunning:
                self._rerun_requested = True

    def _mark_running_acp_prompt_superseded_sync(self) -> tuple[bool, bool]:
        """Mark the currently running ACP prompt superseded if needed.

        The tuple is ``(did_mark_superseded, active_prompt_has_latest_message)``.
        If the running ACP prompt has already advanced to the newly appended
        user message, interrupting it would cancel the replacement prompt and
        strand that message behind the persisted cursor.
        """
        if not self._conversation:
            return (False, False)
        if self._run_task is None or self._run_task.done():
            return (False, False)
        if not isinstance(self._conversation.agent, ACPAgent):
            return (False, False)
        with self._conversation._state as state:
            if state.execution_status != ConversationExecutionStatus.RUNNING:
                return (False, False)
            inflight_prompt_user_message_id = state.agent_state.get(
                ACP_INFLIGHT_PROMPT_USER_MESSAGE_ID
            )
            last_user_message_id = state.last_user_message_id
            if inflight_prompt_user_message_id is None or last_user_message_id is None:
                return (False, False)
            active_prompt_has_latest_message = (
                inflight_prompt_user_message_id == last_user_message_id
            )
            if active_prompt_has_latest_message:
                return (False, True)
            state.agent_state = {
                **state.agent_state,
                ACP_SUPERSEDE_INFLIGHT_PROMPT: True,
            }
            return (True, False)

    async def _mark_running_acp_prompt_superseded(self) -> tuple[bool, bool]:
        return await self.run_state_op(self._mark_running_acp_prompt_superseded_sync)

    async def subscribe_to_events(self, subscriber: Subscriber[Event]) -> UUID:
        subscriber_id = self._pub_sub.subscribe(subscriber)
        try:
            # Send current state to the new subscriber immediately.
            # The snapshot is created in a worker thread so waiting on the
            # conversation's synchronous FIFOLock cannot block the server event loop.
            log_length: int | None = None
            if self._conversation:
                state_update_event, log_length = await self.run_state_op(
                    self._create_initial_state_sync
                )
            else:
                state_update_event = ConversationStateUpdateEvent(
                    key="execution_status",
                    value=ConversationExecutionStatus.IDLE,
                )

            push = (
                subscriber.on_initial_state(state_update_event, log_length)
                if isinstance(subscriber, Subscriber)
                else subscriber(state_update_event)
            )
            try:
                await asyncio.wait_for(push, timeout=INITIAL_STATE_PUSH_TIMEOUT_SECONDS)
            except TimeoutError:
                # Subscriber stays registered; only the initial-state push is
                # dropped. Subsequent publishes go through pub_sub and may
                # still block there if the subscriber remains wedged.
                logger.warning(
                    f"Initial state push to subscriber {subscriber_id} timed "
                    f"out after {INITIAL_STATE_PUSH_TIMEOUT_SECONDS}s."
                )
            # Non-timeout errors propagate to caller (e.g. webhook failures).
        except BaseException:
            self._pub_sub.unsubscribe(subscriber_id)
            raise

        return subscriber_id

    async def unsubscribe_from_events(self, subscriber_id: UUID) -> bool:
        return self._pub_sub.unsubscribe(subscriber_id)

    async def subscribe_to_stream_progress(
        self, subscriber: Subscriber[StreamProgress]
    ) -> UUID:
        """Register for stream-progress frames.

        No initial push, unlike :meth:`subscribe_to_events`: a client that
        connects mid-stream gets the real text with the durable event.
        """
        return self._stream_pub_sub.subscribe(subscriber)

    async def unsubscribe_from_stream_progress(self, subscriber_id: UUID) -> bool:
        return self._stream_pub_sub.unsubscribe(subscriber_id)

    def _emit_event_from_thread(self, event: Event) -> None:
        """Helper to safely emit events from non-async contexts (e.g., callbacks).

        This schedules event emission in the main event loop, making it safe to call
        from callbacks that may run in different threads. Events are emitted through
        the conversation's normal event flow to ensure they are persisted.

        The event is re-stamped once the lock is held: it is appended only
        after the step holding the lock appends its own events, and search
        and ``resend_mode=since`` rely on log order being timestamp order.
        """
        main_loop = self._main_loop
        conversation = self._conversation
        if main_loop and main_loop.is_running() and conversation:
            # Wrap _on_event with lock acquisition to ensure thread-safe access
            # to conversation state and event log during concurrent operations
            def locked_on_event():
                with conversation._state:
                    conversation._on_event(
                        event.model_copy(
                            update={"timestamp": datetime.now().isoformat()}
                        )
                    )

            # Run the locked callback in an executor to ensure the event is
            # both persisted and sent to WebSocket subscribers. The future
            # needs a done-callback: otherwise it is collected with an unread
            # exception, so a dropped stats or LLM-log event leaves no signal
            # beyond a GC-time warning.
            future = main_loop.run_in_executor(self._state_executor, locked_on_event)
            # Attach from the loop thread. This helper is called from foreign
            # threads, and `add_done_callback` on an already-done future uses
            # plain `call_soon`, which neither is thread-safe nor wakes an idle
            # loop -- the report could then sit unfired, which is the failure
            # this callback exists to prevent.
            main_loop.call_soon_threadsafe(
                future.add_done_callback,
                partial(_log_emit_failure, type(event).__name__),
            )

    def _drop_unimportable_module_tools(self, conversation: LocalConversation) -> None:
        """Drop resumed-agent tools whose ``tool_module_qualnames`` module is gone.

        On resume the server only warns when such a module fails to import
        ("Tool will not be available"); left in the agent, the tool would make
        every message fail with ``KeyError`` when the agent is built (#6746).
        """
        module_tools = self.stored.tool_module_qualnames
        agent = conversation.agent
        missing = {
            tool.name
            for tool in agent.tools
            if tool.name in module_tools
            and not is_tool_available(tool.name, check_usable=False)
        }
        if not missing:
            return
        logger.warning(
            "Conversation %s continues without tools whose modules could not "
            "be imported: %s",
            self.stored.id,
            ", ".join(f"'{name}' ({module_tools[name]})" for name in sorted(missing)),
        )
        agent = agent.model_copy(
            update={"tools": [t for t in agent.tools if t.name not in missing]}
        )
        # Keep the live and persisted agent the same object, as the SDK does.
        with conversation._state:
            conversation._state.agent = agent
            conversation.agent = agent

    def _setup_llm_log_streaming(self, conversation: LocalConversation) -> None:
        """Configure LLM log callbacks to stream logs via events.

        Set on the conversation's registry, so it covers every LLM session of
        the conversation, including those opened by a later ``switch_llm`` /
        ``switch_profile``. Only LLMs with ``log_completions_to_file`` on
        produce logs.
        """

        def log_callback(
            filename: str, log_data: str, usage_id: str, model_name: str
        ) -> None:
            """Callback to emit LLM completion logs as events."""
            try:
                event = LLMCompletionLogEvent(
                    filename=filename,
                    log_data=log_data,
                    model_name=model_name,
                    usage_id=usage_id,
                )
                self._emit_event_from_thread(event)
            except Exception:
                logger.exception("Failed to emit LLM completion log event")

        conversation.llm_registry.set_log_completions_callback(log_callback)

    def _setup_acp_activity_heartbeat(self, agent: AgentBase) -> None:
        """Wire ACP activity heartbeat to the idle timer.

        ACP agents delegate to an external subprocess (e.g. gemini-cli,
        claude-agent-acp).  Tool calls run inside that subprocess and never
        hit the agent-server's HTTP endpoints, so update_last_execution_time()
        is never called during conn.prompt().  Without a heartbeat the
        runtime-api sees growing idle_time and kills the pod (~20 min).

        This method checks if the agent is an ACPAgent and, if so, injects a
        callback that resets the idle timer whenever the ACP bridge receives
        a streaming update (throttled to every 30 s by the bridge).
        """
        from openhands.sdk.agent import ACPAgent

        if isinstance(agent, ACPAgent):
            agent._on_activity = update_last_execution_time

    def _signal_stream_activity(self) -> None:
        """Refresh the runtime idle timer while a completion streams.

        Deltas are never persisted, so the durable-event path that calls
        update_last_execution_time() is silent for the length of a stream.
        Signalled from the producer so it survives deltas leaving the shared
        bus; throttled like the ACP bridge's _maybe_signal_activity.
        """
        now = time.monotonic()
        if now - self._last_stream_activity_signal < ACTIVITY_SIGNAL_INTERVAL:
            return
        self._last_stream_activity_signal = now
        update_last_execution_time()

    @staticmethod
    def _state_change_callback(
        conversation: LocalConversation,
    ) -> ConversationCallbackType:
        """Publish state changes, re-wiring the managed-key hook on a new agent.

        ``switch_llm`` / ``switch_profile`` (REST endpoints and the agent's
        switch tools) install a new LLM object without the refresh hook that
        ``start()`` registered (#5890).
        """

        def callback(event: Event) -> None:
            if isinstance(event, ConversationStateUpdateEvent) and event.key == "agent":
                register_managed_llm_key_refresh(conversation._state.agent)
            conversation._on_event(event)

        return callback

    def _setup_stats_streaming(self, conversation: LocalConversation) -> None:
        """Configure stats update callbacks to stream stats changes via events.

        Set on the conversation's registry, so it keeps firing for the LLM a
        later ``switch_llm`` / ``switch_profile`` installs.
        """

        def stats_callback() -> None:
            """Callback to emit stats updates.

            Invoked synchronously by ``Telemetry.on_response`` (regular
            Agent path) and ``ACPAgent._record_usage`` (ACP path) — both
            run inside ``LocalConversation.run()``'s ``with self._state:``
            block, so the caller already owns the conversation state lock.

            DO NOT re-acquire the state lock here (``with state:``). It
            looks safe — ``FIFOLock`` documents itself as reentrant — but
            on the ACP code path it deadlocks (silently) before the rest
            of ``step()`` can emit the assistant's FinishAction +
            ObservationEvent, leaving every conversation hung in
            ``running`` status forever. ``_emit_event_from_thread`` below
            already acquires the lock on the executor thread before
            persisting the event; that's the only place serialization
            needs the lock anyway.
            """
            # Publish only the stats field to avoid sending entire state
            if not self._conversation:
                return
            event = ConversationStateUpdateEvent(
                key="stats", value=self._conversation._state.stats
            )
            self._emit_event_from_thread(event)

        conversation.llm_registry.set_stats_update_callback(stats_callback)

    @staticmethod
    def _prepare_workspace_dir(working_dir: Path) -> None:
        """Create the workspace and make it a git repo if it isn't already one.

        The /api/git/changes endpoint expects a real repository to compute
        changes against; without this, agent-created files never appear in
        the Changes tab. We only run `git init` (no commit) — empty repos
        are handled by `get_valid_ref()` via GIT_EMPTY_TREE_HASH, and
        untracked files surface through `git ls-files --others`.
        """
        working_dir.mkdir(parents=True, exist_ok=True)
        try:
            validate_git_repository(working_dir)
            return  # already a repo
        except GitRepositoryError:
            logger.debug(
                "Workspace %s is not a git repository; running `git init`",
                working_dir,
            )

        try:
            # Conversations starting on the same new directory would otherwise
            # race on .git/config.lock; a repeated `git init` is harmless.
            with _GIT_INIT_LOCK:
                run_git_command(["git", "init"], working_dir)
        except GitCommandError as e:
            # Don't block conversation startup if git is missing or init
            # fails — the git router is defensive and will return [] anyway.
            logger.warning(
                "Failed to initialize git repository at %s: %s", working_dir, e
            )

    async def start(self):
        # Store the main event loop for cross-thread communication
        self._main_loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
        # Created here, not lazily: _emit_event_from_thread submits to it from
        # foreign threads.
        self._state_executor = ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="conversation-state"
        )

        # self.stored contains an Agent configuration we can instantiate
        self.conversation_dir.mkdir(parents=True, exist_ok=True)
        # lease_ttl_seconds=0 disables leasing for single-instance deployments
        # where shared-storage stale leases would otherwise block pod restarts.
        if self.lease_ttl_seconds > 0:
            self._lease = ConversationLease(
                conversation_dir=self.conversation_dir,
                owner_instance_id=self.owner_instance_id,
                ttl_seconds=self.lease_ttl_seconds,
            )
            lease_claim = self._lease.claim()
            self._lease_generation = lease_claim.generation
        await self._scrub_persisted_credentials()
        workspace = self.stored.workspace
        assert isinstance(workspace, LocalWorkspace)
        await asyncio.to_thread(
            self._prepare_workspace_dir, Path(workspace.working_dir)
        )
        # base_state.json is the single source of truth for the agent. On resume
        # (base_state exists) pass ``agent=None`` so LocalConversation keeps the
        # persisted agent. On a new conversation the creating caller supplied the
        # agent via ``self.agent``; deep-copy it (expose_secrets) so the running
        # agent is independent of the caller's object.
        base_state_exists = await asyncio.to_thread(
            (self.conversation_dir / BASE_STATE).exists
        )
        if base_state_exists:
            agent: AgentBase | None = None
        else:
            if self.agent is None:
                raise ValueError(
                    "Cannot start a new conversation without an agent: no "
                    "base_state.json to resume and no agent was provided."
                )
            agent_cls = type(self.agent)
            agent = agent_cls.model_validate(
                self.agent.model_dump(context=client_context("plaintext")),
            )

        # Create LocalConversation with plugins and hook_config.
        # Plugins are loaded lazily on first run()/send_message() call.
        # Hook execution semantics: OpenHands runs hooks sequentially with early-exit
        # on block (PreToolUse), unlike Claude Code's parallel execution model.

        # Create and store callback wrapper to allow flushing pending events
        publish = AsyncCallbackWrapper(
            self._publish_to_subscribers, loop=asyncio.get_running_loop()
        )
        self._callback_wrapper = publish

        def publish_event(event: Event) -> None:
            if not ingress_event_held(event.id):
                publish(event)

        # Token streaming is wired only for agents that can actually emit token
        # callbacks (SDK LLM agents with stream=True, or ACP agents). For a NEW
        # conversation the agent is known here, so decide now. On RESUME the
        # agent is loaded from base_state.json during construction, so defer the
        # decision until after (see the post-construction block below).
        def _agent_can_stream(a: AgentBase) -> bool:
            return isinstance(a, ACPAgent) or any(
                llm.stream for llm in a.get_all_llms()
            )

        streaming_enabled = _agent_can_stream(agent) if agent is not None else True
        streaming_decided = agent is not None

        def _publish_stream_delta(
            content: str | None = None,
            reasoning_content: str | None = None,
        ) -> None:
            # Published directly to _pub_sub (not via _callback_wrapper) so
            # deltas reach subscribers but are NOT persisted to
            # ConversationState.events. See StreamingDeltaEvent docstring.
            if not self._main_loop or not self._main_loop.is_running():
                return
            # Use `is not None` rather than truthiness: some providers
            # emit legitimate empty-string chunks at stream boundaries
            # (e.g. after a tool call) that we still want to forward.
            if content is None and reasoning_content is None:
                return
            event = StreamingDeltaEvent(
                content=content,
                reasoning_content=reasoning_content,
            )
            self._signal_stream_activity()
            with suppress(RuntimeError):  # main loop already closed during teardown
                asyncio.run_coroutine_threadsafe(self._pub_sub(event), self._main_loop)

        def _publish_stream_progress(frame: StreamProgress) -> None:
            # Same cross-thread hop as _publish_stream_delta: called from the
            # run thread, or the ACP portal thread.
            if not self._main_loop or not self._main_loop.is_running():
                return
            with suppress(RuntimeError):  # main loop already closed during teardown
                asyncio.run_coroutine_threadsafe(
                    self._stream_pub_sub(frame), self._main_loop
                )

        def _token_streaming_callback(chunk: LLMStreamChunk | str) -> None:
            if isinstance(chunk, str):
                _publish_stream_delta(content=chunk)
                return

            for choice in chunk.choices or ():
                delta = choice.delta
                if delta is None:
                    continue
                content = getattr(delta, "content", None)
                reasoning = getattr(delta, "reasoning_content", None)
                _publish_stream_delta(
                    content=content if isinstance(content, str) else None,
                    reasoning_content=reasoning if isinstance(reasoning, str) else None,
                )

        # Off-loop: resuming replays every persisted event on the active branch
        # (read + validate), which scales with conversation length and would
        # otherwise freeze the whole server while it runs.
        conversation = await asyncio.to_thread(
            LocalConversation,
            agent=agent,
            workspace=workspace,
            plugins=self.stored.plugins,
            persistence_dir=str(self.conversations_dir),
            conversation_id=self.stored.id,
            callbacks=[publish_event],
            token_callbacks=([_token_streaming_callback] if streaming_enabled else []),
            stream_callbacks=[_publish_stream_progress],
            max_iteration_per_run=self.stored.max_iterations,
            max_budget_per_run=self.initial_max_budget_per_run,
            stuck_detection=self.stored.stuck_detection,
            visualizer=None,
            secrets=self.stored.secrets,
            cipher=self.cipher,
            hook_config=self.stored.hook_config,
            tags=self.stored.tags,
            user_id=self.stored.user_id,
            observability_metadata=self.stored.observability_metadata,
            observability_tags=self.stored.observability_tags,
            observability_span_name=self.stored.observability_span_name,
            observability_parent_span_context=self.stored.observability_parent_span_context,
            mcp_tool_provider=self.mcp_tool_provider,
            mcp_startup_budget=MCP_STARTUP_BUDGET_SECONDS,
        )

        conversation.set_confirmation_policy(self.stored.confirmation_policy)
        conversation.set_security_analyzer(self.stored.security_analyzer)
        if agent is None:
            self._drop_unimportable_module_tools(conversation)
        # On resume the agent was unknown at construction time (loaded from
        # base_state.json), so decide token streaming now and disable it when the
        # resolved agent can't emit token callbacks.
        if not streaming_decided:
            streaming_enabled = _agent_can_stream(conversation.agent)
            logger.debug(
                "Token streaming: %s",
                "enabled" if streaming_enabled else "disabled (no LLM has stream=True)",
            )
            if not streaming_enabled:
                conversation.set_token_callbacks(None)
        self._conversation = conversation
        if (capture := conversation._trajectory) is not None:
            self._trajectory_idle.set()
            if self.trajectory_webhook is not None:
                loop = asyncio.get_running_loop()

                def wake_publisher() -> None:
                    with suppress(RuntimeError):
                        loop.call_soon_threadsafe(self._wake_trajectory_upload, capture)

                capture.on_write = wake_publisher
            if base_state_exists:
                self._start_trajectory_upload(capture)
        if isinstance(conversation.agent, ACPAgent):
            for secret_name, binding in self.credential_bindings.items():
                conversation.agent.activate_file_credential_binding(
                    secret_name,
                    binding,
                )
        native_write_guard = (
            partial(self._lease.guarded_write, self._lease_generation)
            if self._lease is not None and self._lease_generation is not None
            else None
        )
        self._conversation._state.set_write_guard(native_write_guard)
        if capture is not None and self.trajectory_webhook is not None:
            try:
                self._trajectory_ingress = await asyncio.to_thread(
                    IngressOutbox,
                    self.conversation_dir,
                    native_write_guard or nullcontext,
                )
            except (OSError, ValueError) as error:
                raise Unavailable(
                    "Trajectory ingress checkpoint is unavailable"
                ) from error
            if base_state_exists:
                self._input_dispatch_watch = await self.run_state_op(
                    self._unresolved_input_dispatches, capture.capture_id
                )
            if self._trajectory_ingress.has_capture_gap(capture.capture_id):
                await self.run_state_op(capture.mark_checkpoint_gap)
            self._start_trajectory_receipts()

        # Inert unless the deployment opted in (OH_LLM_API_KEY_REFRESH_URL plus
        # OH_LLM_API_KEY_REFRESH_BASE_URLS); see #5189.
        register_managed_llm_key_refresh(self._conversation.agent)

        if not self._external_lease_renewal:
            self._lease_task = asyncio.create_task(self._renew_lease_loop())

        # Register state change callback to automatically publish updates
        self._conversation._state.set_on_state_change(
            self._state_change_callback(self._conversation)
        )

        # Setup LLM log streaming for remote execution
        self._setup_llm_log_streaming(self._conversation)

        # Setup stats streaming for remote execution
        self._setup_stats_streaming(self._conversation)

        # Wire ACP activity heartbeat so ACP tool calls (which run inside
        # the subprocess and never hit HTTP endpoints) still reset the
        # agent-server's idle timer and prevent runtime-api from killing
        # the pod during long conn.prompt() calls.
        self._setup_acp_activity_heartbeat(self._conversation.agent)

        await self.run_state_op(self._recover_stale_running_status)

        # Likewise, no goal loop survives a reload: a last goal status that is
        # still active was left by a shutdown or crash mid-loop (close() skips
        # the status on purpose). Record it as interrupted so it reads as
        # stopped and stays resumable.
        await self.run_state_op(self._reconcile_stale_goal_status)

        # Publish initial state update
        await self._publish_state_update()

    def _recover_stale_running_status(self) -> None:
        conversation = self.get_conversation()
        state = conversation.state
        with state:
            if state.execution_status != ConversationExecutionStatus.RUNNING:
                return

            # HEAD may lag the latest action or sibling result after a crash.
            parent_id = next(
                (
                    event.id
                    for event in reversed(state.events)
                    if not isinstance(
                        event, (ConversationStateUpdateEvent, ConversationErrorEvent)
                    )
                ),
                None,
            )
            branch = state.events.path_to_root(parent_id) if parent_id else []
            actions = [event for event in branch if isinstance(event, ActionEvent)]
            if actions:
                batch_id = actions[-1].llm_response_id
                action_ids = {action.id for action in actions}
                # Replayed observations can reference a replaced action ID.
                dangling_calls = {
                    (event.tool_call_id, event.tool_name)
                    for event in branch
                    if isinstance(event, (ObservationEvent, UserRejectObservation))
                    and event.action_id not in action_ids
                }
                interrupted = [
                    action
                    for action in ConversationState.get_unmatched_actions(branch)
                    if action.llm_response_id == batch_id
                    and (action.tool_call_id, action.tool_name) not in dangling_calls
                ]
                for action in interrupted:
                    error_event = AgentErrorEvent(
                        parent_id=parent_id,
                        action_id=action.id,
                        tool_name=action.tool_name,
                        tool_call_id=action.tool_call_id,
                        error=(
                            "A restart occurred before the tool result was recorded. "
                            "This may indicate a fatal memory error or system crash."
                        ),
                        classification=ErrorClassification(
                            kind=FailureKind.INTERNAL, retryable=False
                        ),
                        recovery_reason="server_restart",
                    )
                    conversation._on_event(error_event)
                    parent_id = error_event.id
                if interrupted:
                    # Each repaired pair must enter the view together.
                    state.rebuild_view()

            state.transition(
                ConversationExecutionStatus.ERROR, "stale running status on load"
            )

    def _pin_run_session(self) -> None:
        """Keep the session permit alive across a run-free continuation.

        A /goal loop and the ACP supersede window both have moments with no run
        task active but definite intent to run again. Pinning covers those gaps
        so the permit they were admitted under is not returned and re-claimed by
        a competing request, which would turn the continuation's own ``run()``
        into a spurious 429.
        """
        self._run_session_pins += 1

    def _unpin_run_session(self) -> None:
        if self._run_session_pins > 0:
            self._run_session_pins -= 1
        self._maybe_end_run_session()

    def _maybe_end_run_session(self) -> None:
        """Return the session permit once no chain run or pin still needs it."""
        owner = self._run_session_slot
        if owner is None:
            return
        if self._run_session_pins > 0:
            return
        task = self._run_task
        if task is not None and not task.done():
            # The run body calling this from its own ``finally`` is not a
            # successor. Treating it as one deferred the release to the task's
            # done callback, i.e. until after ``wait_for_pending`` and the
            # final state publish. A conversation that is already terminal
            # (its status is readable over REST) therefore still occupied a run
            # slot, and a competing request was refused with a spurious
            # ConversationRunLimitExceeded.
            try:
                current = asyncio.current_task()
            except RuntimeError:  # no running loop (sync caller)
                current = None
            if task is not current:
                return
            # A re-arm for input parked while this run was wrapping up must
            # keep the permit: the caller was already told its message was
            # accepted, so a refusal here would strand it.
            if self._rerun_requested or self._acp_internal_rerun_requested:
                return
        self._run_session_slot = None
        owner.release()

    def _start_trajectory_receipts(self) -> None:
        outbox, webhook = self._trajectory_ingress, self.trajectory_webhook
        if self._closing or outbox is None or webhook is None:
            return
        self._trajectory_receipt_dirty.set()
        if (
            self._trajectory_receipt_task is None
            or self._trajectory_receipt_task.done()
        ):
            self._trajectory_keepalive_until = time.monotonic() + DELIVERY_GRACE_SECONDS
            self._trajectory_receipt_task = asyncio.create_task(
                outbox.publish(
                    str(self.stored.id),
                    webhook,
                    self._trajectory_receipt_dirty,
                    self._trajectory_cloud_disabled,
                )
            )

    def _wake_trajectory_upload(self, capture: ShadowCapture) -> None:
        if not self._closing:
            self._start_trajectory_upload(capture)

    def _start_trajectory_upload(self, capture: ShadowCapture) -> None:
        self._trajectory_dirty.set()
        if (
            capture.writer_failed
            or self.trajectory_webhook is None
            or self._trajectory_cloud_disabled.is_set()
            or (
                self._trajectory_upload is not None
                and not self._trajectory_upload.done()
            )
        ):
            return
        base_url, headers = self.trajectory_webhook
        self._trajectory_keepalive_until = time.monotonic() + DELIVERY_GRACE_SECONDS
        self._trajectory_upload = asyncio.create_task(
            self._publish_trajectory(capture, base_url, headers)
        )

    async def _publish_trajectory(
        self, capture: ShadowCapture, base_url: str, headers: dict[str, str]
    ) -> bool:
        try:
            return await trajectory_webhook.publish(
                capture,
                base_url,
                headers,
                self._trajectory_idle,
                self._trajectory_dirty,
                self._trajectory_cloud_disabled,
            )
        except Exception as error:
            logger.warning(
                "Cloud trajectory uploader stopped (%s)", type(error).__name__
            )
            return False

    async def run(
        self,
        acp_internal_rerun_generation: int | None = None,
        *,
        run_slot: RunSlot | None = None,
        wait_for_capacity: bool = False,
        external_request: bool = False,
    ) -> None:
        """Run the conversation asynchronously in the background.

        This method starts the conversation run in a background task and returns
        immediately.  When possible, the conversation is driven via its native
        ``arun()`` coroutine so LLM I/O does not tie up a thread-pool worker.
        For conversations that do not expose ``arun()`` (e.g., custom
        subclasses) or whose agent only implements sync ``step()`` (no
        ``astep()`` override), the synchronous ``run()`` is executed
        in the thread pool as before.

        Raises:
            ServiceInactive: If the service is inactive.
            ValueError: If the conversation is already running.
            ConversationRunLimitExceeded: If all server run slots are occupied.
        """
        await self._run(
            acp_internal_rerun_generation,
            run_slot=run_slot,
            wait_for_capacity=wait_for_capacity,
            external_request=external_request,
        )

    async def _run(
        self,
        acp_internal_rerun_generation: int | None = None,
        *,
        run_slot: RunSlot | None = None,
        wait_for_capacity: bool = False,
        external_request: bool = False,
        input_id: str | None = None,
        on_admitted: Callable[[Run, bool], None] | None = None,
        recover_saved_input: bool = False,
    ) -> bool:
        if not self._conversation or self._closing:
            raise ServiceInactive()
        request_generation = self._explicit_interrupt_generation

        # Use lock to make check-and-set atomic, preventing race conditions
        async with self._run_lock:
            # A stale internal ACP rerun is dropped before any refusal: an
            # explicit stop that landed while we waited on _run_lock must win,
            # and a refusal would make the caller re-arm the rerun.
            if (
                acp_internal_rerun_generation is not None
                and self._explicit_interrupt_generation != acp_internal_rerun_generation
            ):
                return False
            # _run_task first: a live run holds the state lock across its step
            # (a tool call can last minutes), so reading execution status would
            # block this request behind it instead of answering at once.
            if self._run_task is not None and not self._run_task.done():
                raise ConversationAlreadyRunning()
            status = await self._get_execution_status()
            if status == ConversationExecutionStatus.RUNNING:
                raise ConversationAlreadyRunning()
            if recover_saved_input and (
                status != ConversationExecutionStatus.IDLE
                or not isinstance(self._conversation, LocalConversation)
                or await self.run_state_op(self._conversation._trajectory_head)
                != input_id
            ):
                raise self._unresolved_input_conflict()
            if (
                on_admitted is not None
                and status == ConversationExecutionStatus.FINISHED
            ):
                raise Unavailable("Trajectory input run disposition is unresolved")
            if self._closing:
                raise ServiceInactive()
            # Re-check: the status read above can yield to a late stop too.
            if (
                acp_internal_rerun_generation is not None
                and self._explicit_interrupt_generation != acp_internal_rerun_generation
            ):
                return False

            # Capture conversation reference for the closure
            conversation = self._conversation

            # Start run in background
            loop = asyncio.get_running_loop()

            # A run may belong to a chain (re-arm for stranded input, ACP
            # supersede restart, one round of a /goal loop). Chained runs reuse
            # this conversation's session permit instead of acquiring a fresh
            # one, so they cannot be refused in the gap where a predecessor
            # yields its permit and a competitor claims it. Only the first run
            # of a chain acquires capacity; the permit is returned once the
            # whole chain (plus any pin, e.g. a live /goal loop) is done.
            owner = self._run_session_slot
            new_owner = owner is None
            if owner is None:
                owner = (
                    run_slot.share()
                    if run_slot is not None
                    else await RunSlot.acquire(
                        self._run_semaphore, wait=wait_for_capacity
                    )
                )
            elif run_slot is not None:
                # A reservation offered on top of an already-held session is
                # redundant; return it so it is not leaked.
                run_slot.release()
            if (
                self._closing
                or self._explicit_interrupt_generation != request_generation
            ):
                if new_owner:
                    owner.release()
                return False
            if new_owner:
                self._run_session_slot = owner
            slot = owner.share()

            worker: asyncio.Future | None = None
            heartbeat_stop: asyncio.Event | None = None

            def settle(done: asyncio.Future | None = None) -> None:
                # Cancellation of the asyncio waiter does not stop a sync thread.
                if done is worker and worker is not None and not worker.cancelled():
                    # Retrieve errors even if the waiter was cancelled.
                    worker.exception()
                if done is not None and done is self._run_worker:
                    self._run_worker = None
                if worker is not None and not worker.done():
                    # A sync worker is still executing; its own done callback
                    # releases this handle once the thread actually exits.
                    return
                slot.release()
                self._maybe_end_run_session()

            run_generation = self._explicit_interrupt_generation
            direct_run = None
            capture = (
                conversation._trajectory
                if isinstance(conversation, LocalConversation)
                else None
            )
            outbox = self._trajectory_ingress
            if external_request and capture is not None and outbox is not None:
                direct_run = IngressReceipt(
                    reference=uuid4().hex,
                    kind="run",
                    channel="agent_server_api",
                    run_requested=True,
                )

            async def cancel_before_dispatch() -> None:
                if (
                    direct_run is not None
                    and capture is not None
                    and outbox is not None
                ):
                    try:
                        await self.run_state_op(
                            partial(
                                outbox.record,
                                capture.capture_id,
                                direct_run,
                                "cancelled",
                                run_id=direct_run.reference,
                            )
                        )
                    except (Conflict, Unavailable):
                        logger.warning(
                            "Trajectory run cancellation could not be recorded"
                        )

            def admit_run() -> Run | None:
                if capture is None:
                    return None
                if outbox is not None and not capture.checkpoint_available:
                    self._prepare_trajectory_checkpoint(capture)
                if direct_run is not None and outbox is not None:
                    outbox.record(
                        capture.capture_id,
                        direct_run,
                        "requested",
                        run_id=direct_run.reference,
                    )
                run_id = direct_run.reference if direct_run else uuid4().hex
                if on_admitted is not None:
                    on_admitted(Run(capture, run_id), False)
                ticket = capture.admit(run_id)
                if outbox is not None:
                    if ticket is None:
                        raise Unavailable("Trajectory run checkpoint is unavailable")
                    self._checkpoint_trajectory_input(capture)
                    if direct_run is not None:
                        outbox.record(
                            capture.capture_id,
                            direct_run,
                            "accepted",
                            run_id=direct_run.reference,
                        )
                    outbox.admit(capture.capture_id, ticket.run_id, capture.origin)
                return ticket

            try:
                if (
                    self._closing
                    or self._explicit_interrupt_generation != run_generation
                ):
                    settle()
                    return False
                admission = (
                    await self.run_state_op(admit_run) if capture is not None else None
                )
                if (
                    self._closing
                    or self._explicit_interrupt_generation != run_generation
                ):
                    await cancel_before_dispatch()
                    self._start_trajectory_receipts()
                    settle()
                    return False
                self._start_trajectory_receipts()
            except BaseException:
                self._start_trajectory_receipts()
                settle()
                raise

            dispatch = (
                _RunDispatch(admission, run_generation, loop.create_future())
                if outbox is not None and admission is not None
                else None
            )
            self._run_dispatch = dispatch
            resumed_input: str | None = None
            resumed_input_sha256: str | None = None
            native_start_index: int | None = None
            native_start_input: str | None = None

            def persist_observed_input(run_id: str, event_id: str) -> None:
                loop.run_in_executor(
                    self._state_executor,
                    self._record_native_input,
                    run_id,
                    event_id,
                )

            def mark_dispatch(started: bool, head: str | None = None) -> None:
                if dispatch is not None and not dispatch.started.done():
                    dispatch.start_head = head
                    dispatch.observe_input(head)
                    dispatch.started.set_result(started)
                    if (
                        head is not None
                        and head != input_id
                        and head in self._input_dispatch_watch
                    ):
                        persist_observed_input(dispatch.ticket.run_id, head)

            def observe_input(event_id: str) -> None:
                if dispatch is not None and event_id not in dispatch.inputs:
                    dispatch.observe_input(event_id)
                    persist_observed_input(dispatch.ticket.run_id, event_id)

            def start_dispatch(head: str | None) -> None:
                nonlocal resumed_input, resumed_input_sha256
                nonlocal native_start_index, native_start_input
                if recover_saved_input and head != input_id:
                    loop.call_soon_threadsafe(mark_dispatch, False)
                    raise _SavedInputMoved()
                if isinstance(conversation, LocalConversation):
                    native_start_index, native_start_input = (
                        self._native_input_at_start(
                            conversation, head, direct_run is not None
                        )
                    )
                if (
                    direct_run is not None
                    and capture is not None
                    and isinstance(conversation, LocalConversation)
                    and native_start_input is not None
                ):
                    try:
                        resumed, resumed_input_sha256 = self._record_resumed_input(
                            conversation,
                            capture,
                            direct_run.reference,
                            native_start_input,
                        )
                        resumed_input = native_start_input if resumed else None
                    except (
                        Unavailable,
                        OSError,
                        ValueError,
                        sqlite3.Error,
                        ConversationOwnershipLostError,
                    ):
                        logger.warning("Resumed trajectory input could not be recorded")
                    native_start_input = resumed_input
                if head in self._input_dispatch_watch and head != native_start_input:
                    head = None
                loop.call_soon_threadsafe(mark_dispatch, True, head)

            ticket = admission
            if admission is not None and dispatch is not None:
                scheduled_observations: set[str] = set()

                def schedule_input_observation(event_id: str) -> None:
                    if (
                        event_id not in self._input_dispatch_watch
                        and event_id != resumed_input
                    ) or event_id in scheduled_observations:
                        return
                    if (
                        native_start_index is not None
                        and event_id != native_start_input
                        and isinstance(conversation, LocalConversation)
                        and not isinstance(conversation.agent, ACPAgent)
                    ):
                        # The native model call observes older messages as context.
                        with conversation._state as state:
                            if state.events.get_index(event_id) <= native_start_index:
                                return
                    scheduled_observations.add(event_id)
                    admission.capture.append(
                        "input_dispatch",
                        {"event_id": event_id},
                        record_id=f"input_dispatch:{admission.run_id}:{event_id}",
                    )
                    loop.call_soon_threadsafe(observe_input, event_id)

                ticket = replace(
                    admission,
                    on_start=start_dispatch,
                    on_input=schedule_input_observation,
                )

            def run_sync() -> None:
                if dispatch is not None and (
                    self._closing
                    or self._explicit_interrupt_generation != run_generation
                ):
                    return
                with use_admission(ticket):
                    conversation.run()

            async def _run_and_publish():
                nonlocal worker, heartbeat_stop
                dispatched = False
                try:
                    # Prefer the native async path when available so the event
                    # loop is free during LLM I/O.  Fall back to thread-pool
                    # execution for backward compatibility.
                    #
                    # All guards are required:
                    #  • iscoroutinefunction – filters out non-async objects
                    #    (e.g. MagicMock in tests).
                    #  • conversation override – BaseConversation's default
                    #    ``arun()`` delegates to sync ``run()``, so we require an
                    #    *actual* override to avoid running a sync-only subclass
                    #    on the event loop.
                    #  • agent override – ``LocalConversation`` always overrides
                    #    ``arun()``, but an agent without an ``astep()`` override
                    #    runs sync ``step()`` in a worker thread; route it
                    #    through sync ``run()`` instead.
                    arun = getattr(conversation, "arun", None)
                    has_native_arun = (
                        arun is not None
                        and asyncio.iscoroutinefunction(arun)
                        and type(conversation).arun is not BaseConversation.arun
                        and type(conversation.agent).astep is not AgentBase.astep
                    )
                    if self._explicit_interrupt_generation != run_generation:
                        return
                    if admission is not None and self.trajectory_webhook is not None:
                        self._trajectory_idle.clear()
                        self._start_trajectory_upload(admission.capture)

                    # A Task/Delegate dispatch blocks on a child conversation
                    # without emitting a durable event or touching this
                    # process's HTTP endpoints, so idle_time would otherwise
                    # climb for the whole wait (#5384). Pulse it instead for
                    # the life of the run.
                    heartbeat_stop = asyncio.Event()
                    self._run_heartbeat_task = asyncio.create_task(
                        _pulse_execution_activity(heartbeat_stop)
                    )
                    dispatched = True
                    if has_native_arun:
                        try:
                            with use_admission(ticket):
                                await conversation.arun()
                        finally:
                            if dispatch is not None:
                                dispatch.finish()
                            # CAVEAT: on interrupt(), the CancelledError that
                            # stops arun() stops the heartbeat here too, but
                            # Task/Delegate have no real interrupt() (default
                            # is a no-op), so their dispatch thread can keep
                            # running after this. Fixing that needs a real
                            # Task/Delegate interrupt() -- out of scope here.
                            # On normal completion this is exact: every
                            # dispatched tool call has already finished.
                            heartbeat_stop.set()
                    else:
                        worker = loop.run_in_executor(self._run_executor, run_sync)
                        self._run_worker = worker
                        worker.add_done_callback(settle)
                        # Tied to the worker future itself (not the shielded
                        # await below) so a cancellation of this coroutine
                        # can't stop the heartbeat while the worker is still
                        # running, mirroring settle() above. Bound to a local
                        # so the closure can't observe heartbeat_stop being
                        # reset to None elsewhere.
                        stop = heartbeat_stop
                        worker.add_done_callback(lambda _f: stop.set())
                        try:
                            await asyncio.shield(worker)
                        finally:
                            if dispatch is not None:
                                dispatch.finish()
                    if (
                        direct_run is not None
                        and capture is not None
                        and isinstance(conversation, LocalConversation)
                        and resumed_input is not None
                        and self._explicit_interrupt_generation == run_generation
                    ):
                        try:
                            completed = await self.run_state_op(
                                self._complete_resumed_input,
                                conversation,
                                capture,
                                direct_run.reference,
                                resumed_input,
                                resumed_input_sha256,
                            )
                            if completed:
                                self._input_dispatch_watch.discard(resumed_input)
                                self._start_trajectory_receipts()
                        except (
                            Conflict,
                            Unavailable,
                            OSError,
                            ValueError,
                            sqlite3.Error,
                            ConversationOwnershipLostError,
                        ):
                            logger.warning(
                                "Resumed trajectory input completion was not recorded"
                            )
                except _SavedInputMoved:
                    pass
                except Exception as exc:
                    # Log the traceback as plain text, not via exc_info: the
                    # default Rich console handler takes seconds to render a
                    # chained LLM error on this loop, stalling every request,
                    # socket and run meanwhile (#5633).
                    logger.error(
                        "Error during conversation run\n%s",
                        "".join(traceback.format_exception(exc)).rstrip(),
                    )
                    # Backstop: a run that raised before reaching its own error
                    # handling (e.g. an ACP cold-start failure in init_state,
                    # which runs outside run()/arun()'s try-block) can leave the
                    # status at IDLE/RUNNING. Force ERROR so the finally's
                    # _publish_state_update() surfaces the failure instead of a
                    # misleading non-error state.
                    #
                    # Also surface the detail to the UI (issue #16686). A
                    # ConversationRunError means run()/arun() already emitted its
                    # own event, so skip it there to avoid duplicating the error.
                    if not isinstance(exc, ConversationRunError):
                        await self.run_state_op(self._publish_error_event_sync, exc)
                    await self.run_state_op(self._mark_error_status_sync)
                finally:
                    if dispatch is not None:
                        dispatch.finish()
                    # Backstop for exit paths that skip both branches above
                    # (e.g. an exception before dispatch). Only force it when
                    # no thread-pool worker is still actually running -- the
                    # branches' own stop-setting already covers the rest.
                    if heartbeat_stop is not None and (worker is None or worker.done()):
                        heartbeat_stop.set()
                    settle()
                    self._trajectory_idle.set()
                    if not dispatched:
                        await cancel_before_dispatch()
                        self._start_trajectory_receipts()
                    # Wait for all pending events to be published via
                    # AsyncCallbackWrapper before publishing the final state update.
                    # This prevents a race condition where the conversation status
                    # becomes FINISHED before agent events (MessageEvent, ActionEvent,
                    # etc.) are published to WebSocket subscribers.
                    if self._callback_wrapper:
                        await loop.run_in_executor(
                            None, self._callback_wrapper.wait_for_pending, 30.0
                        )

                    # Clear task reference and publish state update
                    self._run_task = None
                    await self._publish_state_update()

                    # Re-arm a run for input stranded while this task was
                    # wrapping up. A send_message(run=True) that arrived during
                    # the wait_for_pending() tail above had its run() rejected
                    # with ConversationAlreadyRunning and suppressed, setting
                    # _rerun_requested. Honor it while the conversation is IDLE
                    # (pending input) or internally ACP-interrupted PAUSED (the
                    # old task finished its interrupt before the replacement run
                    # could start). Explicit user pause/interrupt clears the
                    # internal ACP flag, so user stop intent wins over an older
                    # automatic restart request. If the run loop was still alive
                    # it already absorbed the message and we are FINISHED here,
                    # so the guard avoids a redundant run. A deliberate
                    # run=False append, or an IDLE reached via another path,
                    # never sets the flag.
                    rerun_requested = self._rerun_requested
                    acp_internal_rerun_requested = self._acp_internal_rerun_requested
                    rerun_generation = self._explicit_interrupt_generation
                    self._rerun_requested = False
                    self._acp_internal_rerun_requested = False
                    if rerun_requested:
                        status = await self._get_execution_status()
                        rerun_generation_still_valid = (
                            self._explicit_interrupt_generation == rerun_generation
                        )
                        acp_internal_rerun_still_valid = (
                            acp_internal_rerun_requested
                            and rerun_generation_still_valid
                        )
                        should_restart = rerun_generation_still_valid and (
                            status == ConversationExecutionStatus.IDLE
                            or (
                                acp_internal_rerun_still_valid
                                and status == ConversationExecutionStatus.PAUSED
                                and isinstance(conversation.agent, ACPAgent)
                            )
                        )
                        if should_restart:
                            # This re-arm reuses the session permit the run that
                            # is ending here already holds, so it cannot be
                            # refused for capacity even if a competing request
                            # claims a freshly-freed permit elsewhere. That is
                            # what makes blindly parking the request safe: the
                            # parked input is always picked up by this call.
                            try:
                                await self.run(
                                    acp_internal_rerun_generation=rerun_generation
                                    if acp_internal_rerun_still_valid
                                    else None,
                                    # The message this re-arm picks up was
                                    # already accepted (200), so waiting for a
                                    # token beats a 429 that would strand it.
                                    wait_for_capacity=True,
                                )
                            except ConversationAlreadyRunning:
                                self._rerun_requested = True
                                self._acp_internal_rerun_requested = (
                                    acp_internal_rerun_requested
                                )

            # Create task but don't await it - runs in background
            self._run_task = asyncio.create_task(_run_and_publish())
            # Finally, release even if the task is cancelled before its
            # coroutine enters its own try/finally.
            self._run_task.add_done_callback(settle)
            if dispatch is not None:
                dispatch.task = self._run_task

                def finish_dispatch(_task: asyncio.Task) -> None:
                    dispatch.finish()
                    mark_dispatch(False)

                self._run_task.add_done_callback(finish_dispatch)
        if input_id is not None and on_admitted is not None and dispatch is not None:
            if not await asyncio.shield(dispatch.started):
                if (
                    recover_saved_input
                    and self._explicit_interrupt_generation == run_generation
                ):
                    raise self._unresolved_input_conflict()
                return False
            if input_id == dispatch.start_head:
                return True
            return await self._await_trajectory_dispatch(
                run_generation, input_id, on_admitted
            )
        return True

    # ``timeout`` bounds only the wait for the run task, not the status read
    # after it, which a caller-side ``asyncio.timeout`` would also cut off.
    async def wait_for_run_completion(
        self,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> ConversationExecutionStatus:
        """Wait for the active run task without cancelling it on timeout."""
        run_task = self._run_task
        if run_task is not None:
            done, _ = await asyncio.wait({run_task}, timeout=timeout)
            if not done:
                raise TimeoutError("Conversation run timed out")
        return await self._get_execution_status()

    async def start_goal_loop(
        self,
        objective: str,
        *,
        judge_llm: LLM | None = None,
        max_iterations: int = 10,
    ) -> None:
        """Start a ``/goal`` loop inside this conversation.

        Sends the objective, runs the agent, and judges completion after each
        run, re-prompting until the goal is done or ``max_iterations`` is
        reached. All work stays in this conversation's event history and stream,
        exactly like a normal run; this does not create another conversation.

        Args:
            objective: The goal to pursue and audit against.
            judge_llm: LLM that grades completion. Defaults to the agent's LLM.
            max_iterations: Hard cap on audit rounds before giving up.

        Raises:
            ServiceInactive: If the service is inactive.
            ValueError: If a goal loop is already running, no judge LLM is
                available, or the objective is empty.
        """
        if not self._conversation or self._closing:
            raise ServiceInactive()
        if judge_llm is None:
            judge_llm = getattr(self._conversation.agent, "llm", None)
        if judge_llm is None:
            raise ValueError("no_judge_llm")
        # GoalController validates the objective/max_iterations (raises ValueError).
        controller = GoalController(objective, judge_llm, max_iterations=max_iterations)
        # Under _run_lock, atomically refuse a concurrent goal loop or active
        # conversation run; otherwise /goal could judge an unrelated transcript.
        async with self._run_lock:
            if self._closing:
                raise ServiceInactive()
            if self._goal_loop_task is not None and not self._goal_loop_task.done():
                raise GoalAlreadyRunning()
            # _run_task first: a live run holds the state lock across its step,
            # so reading execution status would block behind it.
            if (self._run_task is not None and not self._run_task.done()) or (
                await self._get_execution_status()
                == ConversationExecutionStatus.RUNNING
            ):
                raise ConversationAlreadyRunning()
            # Re-check after the await above: close() runs without _run_lock, so
            # it may have begun teardown meanwhile (mirrors run()'s post-status
            # _closing re-check) -- avoid spawning a task close() won't cancel.
            if self._closing:
                raise ServiceInactive()
            self._goal_loop_outcome = None
            await self._schedule_goal_loop(controller)

    async def _schedule_goal_loop(
        self, controller: GoalController, *, resume: bool = False
    ) -> None:
        conversation = self.get_conversation()

        def _require_answered() -> None:
            with conversation._state:
                if find_pending_ask_back(conversation._state.walk_back()) is not None:
                    raise ValueError("pending_ask")

        await self.run_state_op(_require_answered)
        if self._closing:
            raise ServiceInactive()
        # Reserve capacity before spawning the loop so a full server refuses
        # /goal with 429 up front (matching /run), rather than admitting the
        # request and failing mid-loop.
        slot = await RunSlot.acquire(self._run_semaphore)
        if self._run_session_slot is None:
            self._run_session_slot = slot
        else:
            slot.release()
        # Hold the session permit for the loop's whole lifetime. Every round's
        # run() reuses it (no fresh acquire), so a competitor cannot steal the
        # permit during the judge call between rounds and turn the next round
        # into a spurious 429.
        self._pin_run_session()
        self._goal_loop_task = asyncio.create_task(
            self._run_goal_loop(controller, resume=resume)
        )

    async def _run_goal_loop(
        self,
        controller: GoalController,
        *,
        resume: bool = False,
    ) -> None:
        """Drive one active ``/goal`` loop inside this conversation.

        Reuses the SDK's transport-agnostic ``GoalController`` for decisions;
        this method owns only I/O: sending messages, awaiting each run, judging
        off the event loop, and publishing goal-status updates.
        """
        conversation = self._conversation
        if conversation is None:
            return

        def _snapshot_and_judge() -> GoalStep:
            # Snapshot events under the conversation lock, then judge (an LLM
            # call) with the lock released -- both on this worker thread.
            with conversation._state:
                events = list(conversation._state.events)
                head = conversation._state.leaf_event_id
            return controller.on_run_finished(
                events, trajectory=conversation._trajectory, event_id=head
            )

        def _user(text: str) -> Message:
            return Message(role="user", content=[TextContent(text=text)])

        async def _emit_status(
            *,
            active: bool,
            status: GoalStatusName,
            verdict: GoalVerdict | None = None,
        ) -> None:
            # Persist + publish a goal-status update so a UI can render a chip.
            # ConversationStateUpdateEvent is not LLM-convertible, so it never
            # enters the agent's or the judge's context.
            event = ConversationStateUpdateEvent(
                key="goal",
                value=GoalStatus(
                    active=active,
                    status=status,
                    iteration=controller.iteration,
                    max_iterations=controller.max_iterations,
                    objective=controller.objective,
                    verdict=verdict,
                ).model_dump(),
            )

            def _persist() -> None:
                with conversation._state:
                    conversation._on_event(event)

            await self.run_state_op(_persist)

        try:
            await _emit_status(active=True, status="running")
            nudge = RESUME_PROMPT if resume else controller.start()
            await self.send_message(_user(nudge), run=False, _from_goal_loop=True)
            while True:
                try:
                    await self.run()
                except ConversationAlreadyRunning:
                    pass
                run_task = self._run_task
                if run_task is not None:
                    await asyncio.wait({run_task})
                status = await self._get_execution_status()
                if status in (
                    ConversationExecutionStatus.PAUSED,
                    ConversationExecutionStatus.ERROR,
                ):
                    logger.info("Goal loop halted early: status=%s", status)
                    await _emit_status(active=False, status="interrupted")
                    return
                if status == ConversationExecutionStatus.STUCK:
                    # The stuck detector is a heuristic that often fires during
                    # legitimate iteration (re-running a test, retrying an edit).
                    # The goal loop already has an authoritative judge that
                    # audits completion each round, so a STUCK run is not a
                    # reason to halt the whole goal -- proceed to the judge and
                    # let it decide continue-vs-stop (sending a followup nudge
                    # that breaks the agent out of any genuine loop). Only
                    # PAUSED/ERROR (real stop signals) terminate the goal.
                    logger.info("Goal loop continuing past stuck run")
                step = await self.run_state_op(_snapshot_and_judge)
                if isinstance(step, GoalAsked):
                    # The agent asked the user (ask_user). A followup would
                    # land over the question, so stop here, resumable; the
                    # user answers, then resumes the goal.
                    logger.info("Goal loop stopped on a question for the user")
                    await _emit_status(active=False, status="interrupted")
                    return
                if isinstance(step, GoalDone):
                    self._goal_loop_outcome = step.outcome
                    await _emit_status(
                        active=False,
                        status=step.outcome.status,
                        verdict=step.outcome.verdict,
                    )
                    logger.info(
                        "Goal %s after %d round(s)",
                        step.outcome.status,
                        step.outcome.iterations,
                    )
                    return
                # Carry the round's verdict so a UI can show per-round judge
                # feedback (score + what's missing), not just the final one.
                await _emit_status(active=True, status="running", verdict=step.verdict)
                await self.send_message(
                    _user(step.followup), run=False, _from_goal_loop=True
                )
        except asyncio.CancelledError:
            logger.info("Goal loop cancelled")
            # Explicit stop or user interjection: record a resumable
            # interrupted status, except during service teardown.
            if not self._closing:
                with suppress(Exception):
                    await _emit_status(active=False, status="interrupted")
            raise
        except Exception:
            logger.exception("Goal loop failed")
            # An unexpected failure (judge LLM error, controller bug, ...) leaves
            # the loop dead: record an interrupted status (resumable) so the UI
            # doesn't show it running. Skip during close(), like the cancel path.
            if not self._closing:
                with suppress(Exception):
                    await _emit_status(active=False, status="interrupted")
        finally:
            self._goal_loop_task = None
            # Release the permit held for the loop's whole lifetime. The
            # reservation made in _schedule_goal_loop (or the permit inherited
            # from a round's run) is returned here.
            self._unpin_run_session()

    async def stop_goal_loop(self) -> bool:
        """Cancel the active ``/goal`` loop inside this conversation.

        Returns True if a loop was active. Unlike ``interrupt()``, this targets
        the background goal loop itself and records an ``interrupted`` status so
        :meth:`resume_goal_loop` can continue it later.
        """
        task = self._goal_loop_task
        if task is None or task.done():
            return False
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        return True

    def _last_goal_loop_status(self) -> dict | None:
        """Return the most recent goal-status payload, or None if there is none."""
        conversation = self._conversation
        if conversation is None:
            return None
        with conversation._state:
            events = conversation._state.events
            # Walk back lazily: the latest goal status is usually near the end,
            # so this avoids reading the whole log from disk.
            for i in range(len(events) - 1, -1, -1):
                event = events[i]
                if (
                    isinstance(event, ConversationStateUpdateEvent)
                    and event.key == "goal"
                ):
                    return event.value if isinstance(event.value, dict) else None
        return None

    def _reconcile_stale_goal_status(self) -> None:
        """Mark a goal status persisted as active, but with no loop, interrupted."""
        conversation = self._conversation
        try:
            last = self._last_goal_loop_status()
            if conversation is None or last is None or not last.get("active"):
                return
            stale = GoalStatus.model_validate(last)
        except Exception:
            # Best effort: an unreadable log must not keep the conversation
            # from loading.
            logger.warning("Could not check the last goal status", exc_info=True)
            return
        event = ConversationStateUpdateEvent(
            key="goal",
            value=stale.model_copy(
                update={"active": False, "status": "interrupted", "verdict": None}
            ).model_dump(),
        )
        with conversation._state:
            conversation._on_event(event)

    async def resume_goal_loop(
        self, *, judge_llm: LLM | None = None, max_iterations: int | None = None
    ) -> None:
        """Resume the last interrupted ``/goal`` loop in this conversation.

        Reconstructs the loop from the last persisted goal-status event and
        continues from the iteration it had reached. This works within a session
        and across a server restart because goal-status events are persisted.

        Raises:
            ServiceInactive: If the service is inactive.
            ValueError: If a goal loop is already running, no judge LLM is
                available, there is no resumable goal loop because none was
                started or it already completed/capped, or an ask_user
                question still awaits the user's answer.
        """
        if not self._conversation or self._closing:
            raise ServiceInactive()
        last = await self.run_state_op(self._last_goal_loop_status)
        if last is None or last.get("status") in ("complete", "capped"):
            raise ValueError("no_resumable_goal")
        if judge_llm is None:
            judge_llm = getattr(self._conversation.agent, "llm", None)
        if judge_llm is None:
            raise ValueError("no_judge_llm")
        controller = GoalController(
            last["objective"],
            judge_llm,
            max_iterations=max_iterations or int(last["max_iterations"]),
        )
        # Every resume runs at least one more audit round, so keep one round
        # in hand: a status persisted with the count already at the cap (by
        # an older server, or a lower max_iterations override) must not let
        # the resumed loop report more rounds than max_iterations.
        controller.iteration = min(
            int(last["iteration"]), controller.max_iterations - 1
        )
        # Same busy guard as start_goal_loop: refuse a goal loop or active run.
        async with self._run_lock:
            if self._closing:
                raise ServiceInactive()
            if self._goal_loop_task is not None and not self._goal_loop_task.done():
                raise GoalAlreadyRunning()
            if (self._run_task is not None and not self._run_task.done()) or (
                await self._get_execution_status()
                == ConversationExecutionStatus.RUNNING
            ):
                raise ConversationAlreadyRunning()
            if self._closing:  # see start_goal_loop: close() may have begun teardown
                raise ServiceInactive()
            self._goal_loop_outcome = None
            await self._schedule_goal_loop(controller, resume=True)

    async def respond_to_confirmation(self, request: ConfirmationResponseRequest):
        if request.accept:
            try:
                await self.run()
            except ConversationAlreadyRunning:
                # A no-op success.
                logger.debug("Confirmation accepted but conversation already running")
        else:
            await self.reject_pending_actions(request.reason)

    async def react(
        self,
        emoji: str,
        target_event_id: str | None = None,
        *,
        removed: bool = False,
    ) -> ReactionEvent:
        """Record the user's reaction on a message; it does not run the agent.

        Raises:
            ValueError: The emoji is not allowed or there is no such message.
        """
        if not self._conversation:
            raise ServiceInactive()
        conversation = self._conversation
        return await self.run_state_op(
            partial(conversation.react, emoji, target_event_id, removed=removed)
        )

    async def answer_ask(
        self,
        ask_id: str,
        option_index: int | None = None,
        text: str | None = None,
        *,
        sender: str | None = None,
    ) -> AskUserAnswerEvent:
        """Record the user's answer to a pending ``ask_user`` question and run.

        ``sender`` is recorded on the message that carries the answer: a
        project's coordinator, when the user answered there, on its card
        (see :func:`~openhands.agent_server.project_wake.pass_on_answer`).
        The answer is the user's either way.

        Raises:
            ValueError: The question is not pending, or the answer is invalid.
        """
        if not self._conversation:
            raise ServiceInactive()
        answer, message = await self.run_state_op(
            self._conversation.answer_ask, ask_id, option_index, text
        )
        await self.send_message(
            message,
            run=True,
            sender=sender,
            keep_goal_loop=sender is not None,
        )
        return answer

    def pending_ask(self, before: str | None = None) -> PendingAsk | None:
        """The agent's unanswered ``ask_user`` question, from the event log.

        With ``before``, the question that was pending just before that event
        (the user's message or answer that closed it). Reads the log back
        from the end only as far as the question or the user's latest message,
        without the state lock, as :meth:`_get_agent_final_response_sync` does.
        """
        if not self._conversation:
            raise ServiceInactive()
        state = self._conversation._state
        if before is None:
            return find_pending_ask_back(state.walk_back())
        walk = state.walk_back(until=before)
        if not any(event.id == before for event in walk):
            return None  # not on the active branch
        events = state.events.walk_back(before)
        next(events)  # ``before`` itself
        return find_pending_ask_back(events)

    async def reject_pending_actions(self, reason: str):
        """Reject all pending actions and publish updated state."""
        if not self._conversation:
            raise ServiceInactive()
        await self.run_state_op(self._conversation.reject_pending_actions, reason)

    async def _record_trajectory_stop(self, conversation: LocalConversation) -> None:
        outbox = self._trajectory_ingress
        if outbox is not None and (capture := conversation._trajectory) is not None:
            try:
                await asyncio.to_thread(outbox.record_stop, capture.capture_id)
            except Unavailable:
                logger.warning("Trajectory stop could not be persisted")

    async def pause(self):
        if self._conversation:
            self._explicit_interrupt_generation += 1
            self._rerun_requested = False
            self._acp_internal_rerun_requested = False
            await self._record_trajectory_stop(self._conversation)
            await self.run_state_op(self._conversation.pause)
            # Publish state update after pause to ensure stats are updated
            await self._publish_state_update()

    async def interrupt(self, *, internal_acp_rerun: bool = False):
        """Immediately cancel an in-flight async LLM call.

        Delegates to :meth:`LocalConversation.interrupt` which cancels the
        ``arun()`` task.  If no async run is in progress the call falls
        back to :meth:`pause`.
        """
        if self._conversation:
            if not internal_acp_rerun:
                self._explicit_interrupt_generation += 1
                self._rerun_requested = False
                self._acp_internal_rerun_requested = False
                await self._record_trajectory_stop(self._conversation)
            self._conversation.interrupt()
            # Wait for the run task to finish so we can publish the final
            # state update (PAUSED + InterruptEvent) cleanly. The shield keeps
            # the 5s timeout from force-cancelling a cleanup that still needs
            # to drain its ACP prompt/cancel handshake.
            if self._run_task is not None and not self._run_task.done():
                with suppress(Exception):
                    await asyncio.wait_for(asyncio.shield(self._run_task), timeout=5.0)
                # Only clear _run_task if it actually finished; if
                # wait_for timed out the task may still be running and
                # clearing prematurely would allow a second run() to
                # start while the first is still in progress.
                if self._run_task is not None and self._run_task.done():
                    self._run_task = None
            await self._publish_state_update()

    async def add_model_router_route(
        self,
        profile_name: str,
        *,
        route_name: str | None = None,
        base_route_name: str = "default",
    ) -> None:
        """Add a saved LLM profile as a conversation model-router route."""
        if not self._conversation:
            raise ValueError("inactive_service")
        await self.run_model_update(
            partial(
                self._conversation.add_model_router_route,
                profile_name,
                route_name=route_name,
                base_route_name=base_route_name,
            ),
        )
        await self._publish_state_update()

    async def add_mcp_servers(self, servers: dict[str, MCPServer]) -> None:
        """Add modern MCP servers to the conversation."""
        if not self._conversation:
            raise ServiceInactive()
        await self.run_state_op(self._conversation.add_mcp_servers, servers)
        await self._publish_state_update()

    async def update_secrets(self, secrets: dict[str, SecretValue]):
        """Update secrets in the conversation."""
        if not self._conversation:
            raise ServiceInactive()
        if CODEX_AUTH_SECRET_NAME in self.credential_bindings:
            secrets = dict(secrets)
            secrets.pop(CODEX_AUTH_SECRET_NAME, None)

        stored = self.stored
        profile = stored.launched_agent_profile
        if profile is not None and profile.secret_refs is not None and secrets:
            next_secret_refs = list(profile.secret_refs)
            known_secret_refs = set(next_secret_refs)
            for name in secrets:
                if name not in known_secret_refs:
                    next_secret_refs.append(name)
                    known_secret_refs.add(name)
            if next_secret_refs != profile.secret_refs:
                stored = stored.model_copy(
                    update={
                        "launched_agent_profile": profile.model_copy(
                            update={"secret_refs": next_secret_refs}
                        )
                    }
                )

        await self.run_state_op(self._conversation.update_secrets, secrets)
        if stored is not self.stored:
            await self.save_meta(stored)

    async def set_confirmation_policy(self, policy: ConfirmationPolicyBase):
        """Set the confirmation policy for the conversation."""
        if not self._conversation:
            raise ServiceInactive()
        await self.run_state_op(self._conversation.set_confirmation_policy, policy)

    async def set_max_budget_per_run(self, max_budget_per_run: float | None) -> None:
        """Set the conversation's cost ceiling, taking effect from its next step.

        The value lives in the conversation state (base_state.json). Writing it
        takes the state lock, hence the executor; connected clients receive it
        as a state update.
        """
        conversation = self._conversation
        if conversation is None:
            raise ServiceInactive()
        await self.run_state_op(
            setattr, conversation, "max_budget_per_run", max_budget_per_run
        )

    async def set_security_analyzer(
        self, security_analyzer: SecurityAnalyzerBase | None
    ):
        """Set the security analyzer for the conversation."""
        if not self._conversation:
            raise ServiceInactive()
        await self.run_state_op(
            self._conversation.set_security_analyzer, security_analyzer
        )

    async def load_plugin(self, plugin_ref: str) -> None:
        """Load a marketplace plugin into the active conversation."""
        if self._conversation is None:
            raise ServiceInactive()
        await self.run_state_op(self._conversation.load_plugin, plugin_ref)

    async def switch_acp_model(self, model: str) -> None:
        """Switch the model on an ACP conversation.

        For a conversation that has already started, runs the (blocking)
        protocol-level ``session/set_model`` round-trip in a worker thread; for
        one not yet run, the SDK defers the switch (persist-only). Either way the
        switched model is persisted as the authoritative value in
        ``base_state.json``: ``LocalConversation.switch_acp_model`` sets
        ``state.agent`` to an agent copy carrying the new ``acp_model``, which the
        autosave path writes to base_state. On resume the agent is rebuilt from
        base_state (the single source of truth), so no ``meta.json`` mirror is
        needed.
        """
        if self._conversation is None:
            # Inactive, as in the other event-service methods (the
            # conversation router maps it to 400). The SDK no longer raises for
            # a created-but-not-yet-run conversation, so a pre-first-run switch
            # is a normal 200 deferral, not an error.
            raise ServiceInactive()
        await self.run_state_op(self._conversation.switch_acp_model, model)

    async def switch_acp_effort(self, effort: str) -> None:
        """Switch the reasoning effort on an ACP conversation.

        Same lifecycle as :meth:`switch_acp_model`: a live switch runs in a
        worker thread, a not-yet-run conversation only persists the value.
        """
        if self._conversation is None:
            raise ServiceInactive()
        await self.run_state_op(self._conversation.switch_acp_effort, effort)

    async def close_connections(self, code: int, reason: str) -> None:
        """Close the client sockets subscribed to this conversation."""
        await self._pub_sub.close_connections(code, reason)

    def begin_trajectory_shutdown(self) -> None:
        if isinstance(self._conversation, LocalConversation):
            self._conversation._begin_trajectory_shutdown()

    async def close(self):
        self._closing = True
        self.begin_trajectory_shutdown()
        capture = (
            self._conversation._trajectory
            if isinstance(self._conversation, LocalConversation)
            else None
        )
        if capture is not None:
            await asyncio.to_thread(capture.checkpoint, self._write_guard)
        if self._auto_title_task is not None:
            self._auto_title_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._auto_title_task
            self._auto_title_task = None
        if self.bash_event_service is not None:
            await self.bash_event_service.close()
        self._explicit_interrupt_generation += 1
        self._rerun_requested = False
        self._acp_internal_rerun_requested = False
        # Drop any pin held by a supersede window that is being torn down, then
        # return this conversation's session permit; close() cancels the runs
        # that would otherwise have done so, and a leaked permit would shrink
        # server capacity permanently.
        self._run_session_pins = 0

        # Cancel any in-progress /goal loop first so it cannot start a new run
        # while we drain the current one below.
        if self._goal_loop_task is not None and not self._goal_loop_task.done():
            self._goal_loop_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._goal_loop_task
        self._goal_loop_task = None

        if self._lease_task is not None:
            self._lease_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._lease_task
            self._lease_task = None

        # Drain in-flight run before teardown so MCP close doesn't race
        # with a tool call mid-step.
        run_task = self._run_task
        if run_task is not None and not run_task.done():
            if self._conversation is not None:
                try:
                    if capture is None:
                        await self.run_state_op(self._conversation.pause)
                    else:
                        await asyncio.wait_for(
                            self.run_state_op(self._conversation.pause), timeout=2
                        )
                except Exception as exc:
                    if capture is not None:
                        await asyncio.to_thread(capture.mark_incomplete, exc)
                    logger.warning(
                        "Failed to pause conversation during close", exc_info=True
                    )
            # Cancel the run task so arun()'s CancelledError handler can
            # transition to PAUSED cleanly.  For the legacy thread-pool
            # path the underlying thread keeps running but the wrapper
            # task still settles, unblocking the wait below.
            run_task.cancel()
            try:
                if capture is None:
                    await asyncio.wait_for(run_task, timeout=10.0)
                else:
                    done, _ = await asyncio.wait({run_task}, timeout=10.0)
                    if not done:
                        raise TimeoutError("trajectory shutdown budget expired")
                    run_task.result()
            except asyncio.CancelledError:
                pass  # Expected after cancel()
            except Exception as exc:
                if capture is not None:
                    await asyncio.to_thread(capture.mark_incomplete, exc)
                logger.warning("Run task did not exit cleanly during close: %s", exc)
            self._run_task = None

        worker = self._run_worker
        if capture is not None and worker is not None and not worker.done():
            done, _ = await asyncio.wait({worker}, timeout=2)
            if not done:
                await asyncio.to_thread(
                    capture.mark_incomplete,
                    TimeoutError("Conversation worker is still running"),
                )

        # The run(s) above have yielded their chain handles; return the session
        # permit now that teardown has dropped any pin.
        self._maybe_end_run_session()

        try:
            await self._pub_sub.close()
            await self._stream_pub_sub.close()
            await self._drain_title_jobs()
            if self._conversation:
                await self.run_state_op(self._conversation.close)
                self._conversation = None
        finally:
            receipt_task = self._trajectory_receipt_task
            if receipt_task is not None:
                self.trajectory_delivery_interrupted |= not receipt_task.done()
                receipt_task.cancel()
                await asyncio.gather(receipt_task, return_exceptions=True)
                self._trajectory_receipt_task = None
            try:
                writer_failed = capture is not None and capture.writer_failed
                if capture is not None and not writer_failed:
                    self._trajectory_idle.set()
                    self._start_trajectory_upload(capture)
                if self._trajectory_upload is not None:
                    if writer_failed:
                        self._trajectory_upload.cancel()
                        await asyncio.gather(
                            self._trajectory_upload, return_exceptions=True
                        )
                    else:
                        self._trajectory_idle.set()
                        try:
                            unsent = await asyncio.wait_for(self._trajectory_upload, 5)
                        except TimeoutError:
                            self.trajectory_delivery_interrupted = True
                        else:
                            self.trajectory_delivery_interrupted |= unsent
            finally:
                self._trajectory_upload = None
                if self._state_executor is not None:
                    self._state_executor.shutdown(wait=False)
                    self._state_executor = None
                self.credential_bindings = {}

                lease, generation = self._lease, self._lease_generation
                self._lease_generation = None
                self._lease = None
                if lease is not None and generation is not None:
                    if capture is not None and capture.writer_failed:
                        release = await asyncio.to_thread(
                            lease.hold_for_cleanup, generation
                        )
                        if release is not None:
                            capture.after_close(release)
                    else:
                        lease.release(generation)

    async def generate_title(
        self,
        llm: "LLM | None" = None,
        max_length: int = 50,
    ) -> str:
        """Generate a title for the conversation.

        Resolves the provided LLM via the conversation's registry if a usage_id is
        present, registering it if needed. Then delegates to LocalConversation in an
        executor to avoid blocking the event loop.
        """
        conversation = self._conversation
        if conversation is None:
            raise ServiceInactive()

        resolved_llm = llm
        if llm is not None:
            usage_id = llm.usage_id
            try:
                resolved_llm = conversation.llm_registry.get(usage_id)
            except KeyError:
                conversation.llm_registry.add(llm)
                resolved_llm = llm

        title = await self._run_title(
            partial(conversation.generate_title, resolved_llm, max_length),
        )
        if title is not None:
            return title

        def fallback() -> str:
            with conversation._state:
                return generate_conversation_title(
                    conversation._state.active_branch(), max_length=max_length
                )

        return await self.run_state_op(fallback)

    def schedule_auto_title(
        self, generate: Callable[[], Awaitable[str | None]]
    ) -> None:
        if (
            self._closing
            or self.stored.title is not None
            or self._auto_title_task is not None
        ):
            return

        async def generate_and_save() -> None:
            try:
                title = await generate()
                if title and not self._closing and self.stored.title is None:
                    await self.save_meta(
                        self.stored.model_copy(
                            update={"title": title, "updated_at": utc_now()}
                        )
                    )
            except Exception:
                logger.warning(
                    "Auto-title generation failed for conversation %s",
                    self.stored.id,
                    exc_info=True,
                )
            finally:
                self._auto_title_task = None

        self._auto_title_task = asyncio.create_task(generate_and_save())

    async def _run_title[R](
        self,
        generate: Callable[[], R],
        *,
        allow_queue: bool = False,
    ) -> R | None:
        if self._closing:
            raise ServiceInactive()
        if self._title_executor is None:
            return await asyncio.get_running_loop().run_in_executor(None, generate)

        def run() -> R:
            if self._closing:
                raise ServiceInactive()
            return generate()

        worker = await self._title_executor.try_submit(run, allow_queue=allow_queue)
        if worker is None:
            return None
        future = asyncio.wrap_future(worker)
        self._title_jobs[future] = worker

        def forget(result: asyncio.Future[R]) -> None:
            self._title_jobs.pop(result, None)
            if not result.cancelled():
                result.exception()

        future.add_done_callback(forget)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            worker.cancel()
            raise

    async def _drain_title_jobs(self) -> None:
        running = [
            future for future, worker in self._title_jobs.items() if not worker.cancel()
        ]
        if running:
            _, pending = await asyncio.wait(running, timeout=_TITLE_CLOSE_GRACE_SECONDS)
            for future in pending:
                future.cancel()
            if (
                pending
                and self._conversation is not None
                and (capture := self._conversation._trajectory) is not None
            ):
                await asyncio.to_thread(
                    capture.append,
                    "capture_gap",
                    {
                        "gap_id": uuid4().hex,
                        "kind": "title_generation",
                        "error_type": "TimeoutError",
                    },
                )

    async def ask_agent(self, question: str) -> str:
        """Ask the agent a simple question without affecting conversation state.

        Delegates to LocalConversation in an executor to avoid blocking the event loop.
        """
        if not self._conversation:
            raise ServiceInactive()

        return await self.run_state_op(self._conversation.ask_agent, question)

    async def condense(self) -> None:
        """Force condensation of the conversation history.

        Delegates to LocalConversation in an executor to avoid blocking the event loop.
        """
        if not self._conversation:
            raise ServiceInactive()

        # A missing or request-ignoring condenser is the caller's agent
        # configuration, not a server fault: report it as such instead of
        # letting LocalConversation's ValueError surface as a 500.
        condenser = self._conversation.agent.condenser
        if condenser is None:
            raise CondensationUnavailable(
                "Cannot condense conversation: No condenser configured"
            )
        if not condenser.handles_condensation_requests():
            raise CondensationUnavailable(
                f"Cannot condense conversation: Condenser "
                f"{type(condenser).__name__} does not handle condensation requests"
            )

        return await self.run_state_op(self._conversation.condense)

    async def navigate_to(self, event_id: str | None) -> None:
        """Move the conversation HEAD to an existing event (in-place re-root).

        Delegates to LocalConversation in an executor to avoid blocking the event loop.

        Raises:
            ValueError: If ``event_id`` is not ``None`` and not in the conversation.
        """
        if not self._conversation:
            raise ServiceInactive()

        return await self.run_state_op(self._conversation.navigate_to, event_id)

    def _get_agent_final_response_sync(self) -> str:
        """Extract the agent's final response from the active branch.

        Only the active branch counts: after ``navigate`` moves HEAD back, an
        answer on the abandoned branch is not the conversation's response.
        Reads directly from the EventLog without acquiring the state lock.
        EventLog reads are safe without the FIFOLock because events are
        append-only and immutable once written.
        """
        if not self._conversation:
            raise ServiceInactive()
        return get_agent_final_response(self._conversation._state.active_branch())

    async def get_agent_final_response(self) -> str:
        """Extract the agent's final response from the conversation events.

        Returns the text from the last FinishAction or agent MessageEvent,
        or empty string if no final response is found.
        """
        if not self._conversation:
            raise ServiceInactive()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._get_agent_final_response_sync)

    async def get_state(self) -> ConversationState:
        if not self._conversation:
            raise ServiceInactive()
        return self._conversation._state

    async def _publish_to_subscribers(self, event: Event) -> None:
        if isinstance(event, ConversationStateUpdateEvent):
            event = _without_skill_bodies(event)
        await self._pub_sub(event)

    async def _publish_state_update(self):
        """Publish a ConversationStateUpdateEvent with the current state."""
        if not self._conversation:
            return

        state_update_event = await self._create_state_update_event()
        # Note: _pub_sub iterates through subscribers sequentially. If any subscriber
        # is slow, it will delay subsequent subscribers. For high-throughput scenarios,
        # consider using asyncio.gather() for concurrent notification in the future.
        await self._pub_sub(state_update_event)

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        save_error: BaseException | None = None
        try:
            await self.save_meta()
        except ConversationOwnershipLostError:
            logger.info(
                "Skipping meta save after ownership loss for conversation %s",
                self.stored.id,
            )
        except BaseException as exc:
            save_error = exc
        close_error: BaseException | None = None
        try:
            await self.close()
        except BaseException as exc:
            close_error = exc
        if isinstance(close_error, CredentialBindingError):
            raise close_error
        if save_error is not None:
            if close_error is not None:
                logger.warning(
                    "Event service close also failed after meta save failure",
                    exc_info=(
                        type(close_error),
                        close_error,
                        close_error.__traceback__,
                    ),
                )
            raise save_error
        if close_error is not None:
            raise close_error

    def is_open(self) -> bool:
        return bool(self._conversation)

    def touch(self) -> None:
        """Record activity so idle-eviction defers this conversation."""
        self._last_active_monotonic = time.monotonic()

    def idle_seconds(self) -> float:
        """Seconds since the last recorded activity."""
        return time.monotonic() - self._last_active_monotonic

    async def subscribe_internal(self, subscriber: Subscriber[Event]) -> UUID:
        """:meth:`subscribe_to_events` for the server's own subscriber, which
        does not keep the conversation from idle eviction."""
        subscriber_id = await self.subscribe_to_events(subscriber)
        self._internal_subscriber_ids.add(subscriber_id)
        return subscriber_id

    def mark_subscription_baseline(self) -> None:
        """Snapshot the current (internal) subscribers; later ones are external."""
        self._internal_subscriber_ids = self._pub_sub.subscriber_ids()

    def has_external_subscribers(self) -> bool:
        """True if a non-internal subscriber (e.g. a websocket) is attached."""
        return bool(self._pub_sub.subscriber_ids() - self._internal_subscriber_ids)

    def is_idle_evictable(self) -> bool:
        """Check for active work and external subscribers before idle eviction."""
        run_active = self._run_task is not None and not self._run_task.done()
        goal_active = (
            self._goal_loop_task is not None and not self._goal_loop_task.done()
        )
        delivery_active = time.monotonic() < self._trajectory_keepalive_until and any(
            task is not None and not task.done()
            for task in (self._trajectory_upload, self._trajectory_receipt_task)
        )
        if (
            self._closing
            or run_active
            or goal_active
            or delivery_active
            or self._rerun_requested
            or self._acp_internal_rerun_requested
            or self._trajectory_input_lock.locked()
            or self.has_external_subscribers()
            # Eviction closes the scoped bash service, which kills running
            # commands before their final output is written.
            or (
                self.bash_event_service is not None
                and self.bash_event_service.has_running_commands()
            )
        ):
            return False
        return True
