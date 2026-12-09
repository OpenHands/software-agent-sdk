import asyncio
import atexit
import contextlib
import copy
import json
import threading
import uuid
from collections.abc import Collection, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from datetime import UTC, datetime
from os import getenv
from pathlib import Path, PurePath
from typing import Any, Final, TypeGuard, cast

from openhands.sdk.agent.acp_agent import ACPAgent
from openhands.sdk.agent.base import AgentBase
from openhands.sdk.agent.stream_context import StreamProgressCallbackType
from openhands.sdk.context.condenser import CondenserBase, LLMSummarizingCondenser
from openhands.sdk.context.memory import load_memory
from openhands.sdk.context.prompts.prompt import render_template
from openhands.sdk.context.view import View
from openhands.sdk.conversation.base import BaseConversation
from openhands.sdk.conversation.cancellation import CancellationToken
from openhands.sdk.conversation.confirmation import (
    ConfirmationConflict,
    ConfirmationRecord,
    confirmation_actions_digest,
)
from openhands.sdk.conversation.event_store import ROOT_PARENT_ID, EventLog
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.conversation.secret_registry import SecretRegistry, SecretValue
from openhands.sdk.conversation.state import (
    ConversationExecutionStatus,
    ConversationState,
)
from openhands.sdk.conversation.stuck_detector import StuckDetector
from openhands.sdk.conversation.title_utils import generate_conversation_title
from openhands.sdk.conversation.types import (
    ConversationCallbackType,
    ConversationID,
    ConversationTokenCallbackType,
    StuckDetectionThresholds,
    TraceMetadataValue,
)
from openhands.sdk.conversation.visualizer import (
    ConversationVisualizerBase,
    DefaultConversationVisualizer,
)
from openhands.sdk.credential import CredentialBindingError
from openhands.sdk.errors import Invalid
from openhands.sdk.event import (
    ActionEvent,
    AgentErrorEvent,
    Condensation,
    CondensationRequest,
    ConfirmationDecision,
    ConfirmationDecisionEvent,
    ConversationStateUpdateEvent,
    Event,
    EventID,
    InterruptEvent,
    MessageEvent,
    ObservationBaseEvent,
    ObservationEvent,
    PauseEvent,
    ReactionEvent,
    UserRejectObservation,
)
from openhands.sdk.event.ask_user import (
    AskUserAnswerEvent,
    answer_message_text,
    find_pending_ask_back,
)
from openhands.sdk.event.confirmation import confirmation_decision_event_id
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.event.error_classification import AGENT_OUTCOME
from openhands.sdk.event.message_edit import message_text
from openhands.sdk.event.reaction import (
    check_reaction_emoji,
    find_reaction_target,
    reaction_target_text,
)
from openhands.sdk.hooks import (
    HookConfig,
    HookEventProcessor,
    HookMatcher,
    create_hook_callback,
)
from openhands.sdk.io import FileStore, LocalFileStore
from openhands.sdk.llm import (
    LLM,
    Message,
    ModelRouterSelection,
    ModelRouterStatus,
    RouterLLM,
    TextContent,
    content_to_str,
)
from openhands.sdk.llm.auth.openai import create_subscription_llm_from_config
from openhands.sdk.llm.call_context import LLMCallContext, llm_call_context_scope
from openhands.sdk.llm.exceptions import LLMAuthenticationError
from openhands.sdk.llm.llm_profile_store import LLMProfileStore
from openhands.sdk.llm.llm_registry import LLMRegistry
from openhands.sdk.logger import get_logger
from openhands.sdk.marketplace.registry import MarketplaceRegistry
from openhands.sdk.mcp.client import MCPClient
from openhands.sdk.mcp.config import (
    MCPServer,
    enabled_mcp_servers,
)
from openhands.sdk.mcp.exceptions import MCPError, MCPServerStartError
from openhands.sdk.mcp.tool import MCPToolDefinition
from openhands.sdk.mcp.utils import (
    DefaultMCPToolProvider,
    MCPToolProvider,
    ToolsChangedCallback,
    ToolsReconciledCallback,
    provider_supports_on_tools_reconciled,
)
from openhands.sdk.observability.laminar import (
    OPERATION_METADATA_KEY,
    observe,
    record_tool_result,
)
from openhands.sdk.observability.utils import extract_action_name
from openhands.sdk.plugin import (
    Plugin,
    PluginSource,
    ResolvedPluginSource,
    fetch_plugin_with_resolution,
    load_available_plugins,
)
from openhands.sdk.plugin.strict_fetch import expand_plugin_source
from openhands.sdk.secret import StaticSecret
from openhands.sdk.security.analyzer import SecurityAnalyzerBase
from openhands.sdk.security.confirmation_policy import (
    ConfirmationPolicyBase,
    ExplicitConfirm,
)
from openhands.sdk.skills import (
    Skill,
    load_available_skills,
    load_marketplace_standalone_skills,
    merge_skills_by_name,
)
from openhands.sdk.skills.utils import (
    expand_mcp_servers,
    expand_variable_references,
)
from openhands.sdk.subagent import (
    AgentDefinition,
    register_file_agents,
    register_plugin_agents,
)
from openhands.sdk.tool import ToolDefinition
from openhands.sdk.tool.builtins import InvokeSkillTool
from openhands.sdk.tool.client_tool import ClientToolSpec
from openhands.sdk.tool.schema import Action, Observation
from openhands.sdk.utils.cipher import Cipher
from openhands.sdk.utils.pydantic_secrets import client_context
from openhands.sdk.utils.redact import (
    redact_text_secrets,
    redact_url_credentials,
    redact_url_credentials_in_text,
)
from openhands.sdk.workspace import LocalWorkspace


logger = get_logger(__name__)

ACP_LAST_PROMPT_USER_MESSAGE_ID = "acp_last_prompt_user_message_id"
ACP_INFLIGHT_PROMPT_USER_MESSAGE_ID = "acp_inflight_prompt_user_message_id"
ACP_SUPERSEDE_INFLIGHT_PROMPT = "acp_supersede_inflight_prompt"
_RUNTIME_MCP_TIMEOUT_SECS = 30

ACP_STOP_HOOK_FEEDBACK_PREFIX = "[Stop hook feedback]"

ASK_AGENT_LLM_USAGE_ID: Final[str] = "ask-agent-llm"


def require_explicit_confirmation_support(agent: AgentBase) -> None:
    """Refuse an agent whose tool calls the conversation cannot gate.

    Raises:
        Invalid: ``agent`` does not support ``ExplicitConfirm``.
    """
    # Read from the agent's own class: a subclass may run tools elsewhere
    # (e.g. an overridden step), so it has to opt in itself.
    if not vars(type(agent)).get("supports_explicit_confirmation", False):
        raise Invalid(
            f"{type(agent).__name__} does not support explicit confirmation: "
            "its tool calls cannot be gated by the conversation"
        )


def _agent_already_surfaced_error(events: Sequence[Event], since: int = 0) -> bool:
    """Whether the agent's own step already emitted a typed ConversationErrorEvent.

    ACPAgent surfaces a detailed, classified ``ConversationErrorEvent``
    (``source="agent"``) from its step/init and then re-raises so the run loop
    tears down.  Without this guard the run loop's generic ``except`` would emit a
    second, less-informative event (``code=type(exc).__name__``, ``detail=str(exc)``)
    as the *latest* error — clobbering the agent's rich one in clients that show the
    most recent error.  Regular agents never self-emit (all their error events are
    ``source="environment"``), so only the ACP duplicate is suppressed.

    ``since`` should be the number of events that existed at the start of the current
    ``run()``/``arun()`` call.  Scoping the scan to events added *during this run*
    prevents a stale source="agent" event from a prior run from suppressing the error
    event for an unrelated exception in a subsequent run on the same conversation.
    """
    latest = _latest_conversation_error(events, since)
    return latest is not None and latest.source == "agent"


def _latest_conversation_error(
    events: Sequence[Event], since: int = 0
) -> ConversationErrorEvent | None:
    """Return the latest conversation error emitted during the current run."""
    for i in range(len(events) - 1, since - 1, -1):
        event = events[i]
        if isinstance(event, ConversationErrorEvent):
            return event
    return None


def _is_acp_prompt_message(event: Event) -> TypeGuard[MessageEvent]:
    if not isinstance(event, MessageEvent):
        return False
    if event.source == "user":
        return True
    if event.source != "environment" or event.llm_message.role != "user":
        return False
    return any(
        part.startswith(ACP_STOP_HOOK_FEEDBACK_PREFIX)
        for part in content_to_str(event.llm_message.content)
    )


def _copy_event_for_fork(event: Event, source: EventLog) -> Event:
    # Mirrors persisted event loading and skips runtime-only fields like executors.
    copied = Event.model_validate_json(event.model_dump_json(exclude_none=True))
    parent_id = copied.parent_id
    if parent_id is None or parent_id == ROOT_PARENT_ID or parent_id in source:
        return copied
    # The parent's file was lost from the source log: link the copy to the
    # event the source's own branch walk bridges to instead.
    bridged = source._effective_parent_id(source.get_index(event.id), event)
    return copied.model_copy(update={"parent_id": bridged})


def _hooks_not_in(hooks: HookConfig, existing: HookConfig) -> HookConfig:
    """Return the matchers of ``hooks`` that ``existing`` does not already hold."""

    def unseen(added: list[HookMatcher], present: list[HookMatcher]):
        return [matcher for matcher in added if matcher not in present]

    return HookConfig(
        pre_tool_use=unseen(hooks.pre_tool_use, existing.pre_tool_use),
        post_tool_use=unseen(hooks.post_tool_use, existing.post_tool_use),
        user_prompt_submit=unseen(
            hooks.user_prompt_submit, existing.user_prompt_submit
        ),
        session_start=unseen(hooks.session_start, existing.session_start),
        session_end=unseen(hooks.session_end, existing.session_end),
        stop=unseen(hooks.stop, existing.stop),
    )


def _same_llm_config(a: LLM, b: LLM) -> bool:
    """Return whether two LLMs serialize to the same config, secrets included."""
    if a is b:
        return True
    context = client_context("plaintext")
    return a.model_dump(mode="json", context=context) == b.model_dump(
        mode="json", context=context
    )


class LocalConversation(BaseConversation):
    agent: AgentBase
    workspace: LocalWorkspace
    _state: ConversationState
    _visualizer: ConversationVisualizerBase | None
    _on_event: ConversationCallbackType
    _on_token: ConversationTokenCallbackType | None
    _on_stream: StreamProgressCallbackType | None
    max_iteration_per_run: int
    _stuck_detector: StuckDetector | None
    llm_registry: LLMRegistry
    _cleanup_initiated: bool
    _cleanup_complete: bool
    _hook_processor: HookEventProcessor | None
    delete_on_close: bool = True
    _arun_task: asyncio.Task[None] | None
    _cancel_token: CancellationToken | None
    # True while run()/arun() executes an agent step while holding the state
    # lock. A state-mutating tool (e.g. switch_llm) runs on a worker thread, so
    # it must skip re-acquiring the lock the run loop holds while blocked
    # awaiting that tool (#3485).
    _step_holds_state_lock: bool
    # Plugin lazy loading state
    _plugin_specs: list[PluginSource] | None
    _resolved_plugins: list[ResolvedPluginSource] | None
    _plugins_loaded: bool
    _pending_hook_config: HookConfig | None  # Hook config to combine with plugin hooks
    _mcp_tool_provider: MCPToolProvider
    _mcp_startup_budget: float | None
    _late_mcp_lock: threading.Lock
    _late_mcp_ready: list[threading.Event]
    _mcp_config_from_parent: bool
    _llm_call_context: LLMCallContext

    def __init__(
        self,
        agent: AgentBase | None,
        workspace: str | Path | LocalWorkspace,
        plugins: list[PluginSource] | None = None,
        persistence_dir: str | Path | None = None,
        conversation_id: ConversationID | None = None,
        callbacks: list[ConversationCallbackType] | None = None,
        token_callbacks: list[ConversationTokenCallbackType] | None = None,
        hook_config: HookConfig | None = None,
        max_iteration_per_run: int = 500,
        stuck_detection: bool = True,
        stuck_detection_thresholds: (
            StuckDetectionThresholds | Mapping[str, int] | None
        ) = None,
        visualizer: (
            type[ConversationVisualizerBase] | ConversationVisualizerBase | None
        ) = DefaultConversationVisualizer,
        secrets: Mapping[str, SecretValue] | None = None,
        delete_on_close: bool = True,
        cipher: Cipher | None = None,
        tags: dict[str, str] | None = None,
        user_id: str | None = None,
        client_tools: list[ClientToolSpec] | None = None,
        observability_metadata: dict[str, TraceMetadataValue] | None = None,
        observability_tags: list[str] | None = None,
        # Appended at the end to avoid shifting the position of any existing
        # positional argument.
        max_budget_per_run: float | None = None,
        observability_span_name: str = "conversation",
        observability_parent_span_context: str | None = None,
        prompt_cache_key: str | None = None,
        file_store: FileStore | None = None,
        mcp_tool_provider: MCPToolProvider | None = None,
        profile_store_dir: str | Path | None = None,
        stream_callbacks: list[StreamProgressCallbackType] | None = None,
        mcp_startup_budget: float | None = None,
        managed_confirmation: bool = False,
        _parent_llm_call_context: LLMCallContext | None = None,
        _mcp_config_from_parent: bool = False,
        **_: object,
    ):
        """Initialize the conversation.

        Args:
            agent: The agent to use for the conversation.
            workspace: Working directory for agent operations and tool execution.
                Can be a string path, Path object, or LocalWorkspace instance.
            plugins: Optional list of plugins to load. Each plugin is specified
                with a source (github:owner/repo, git URL, or local path),
                optional ref (branch/tag/commit), and optional repo_path for
                monorepos. Plugins are loaded in order with these merge
                semantics: skills override by name (last wins), MCP config
                override by key (last wins), hooks concatenate (all run).
            persistence_dir: Directory for persisting conversation state and events.
                Can be a string path or Path object. When file_store is provided,
                this value is still used to derive environment observation paths.
            conversation_id: Optional ID for the conversation. If provided, will
                      be used to identify the conversation. The user might want to
                      suffix their persistent filestore with this ID.
            callbacks: Optional list of callback functions to handle events
            token_callbacks: Optional list of callbacks invoked for streaming deltas
            stream_callbacks: Optional list of callbacks invoked with the
                stream-progress frames minted by ``StreamContext``.
            mcp_startup_budget: Seconds agent startup waits for MCP servers.
                Tools of servers still starting after that are added when they
                are ready, and the agent's first step waits for them. None (the
                default) waits for every server at startup.
            hook_config: Optional hook configuration to auto-wire session hooks.
                If plugins are loaded, their hooks are combined with this config.
            max_iteration_per_run: Maximum number of iterations per run
            max_budget_per_run: Accumulated LLM cost limit. On resume, None keeps
                the persisted cap; a number replaces it. Assign None to the
                conversation's max_budget_per_run property to clear a saved cap.
            visualizer: Visualization configuration. Can be:
                       - ConversationVisualizerBase subclass: Class to instantiate
                         (default: ConversationVisualizer)
                       - ConversationVisualizerBase instance: Use custom visualizer
                       - None: No visualization
            stuck_detection: Whether to enable stuck detection
            stuck_detection_thresholds: Optional configuration for stuck detection
                      thresholds. Can be a StuckDetectionThresholds instance or
                      a dict with keys: 'action_observation', 'action_error',
                      'monologue', 'alternating_pattern'. Values are integers
                      representing the number of repetitions before triggering.
            cipher: Optional cipher for encrypting/decrypting secrets in persisted
                   state. If provided, secrets are encrypted when saving and
                   decrypted when loading. If not provided, secrets are redacted
                   (lost) on serialization.
            tags: Optional key-value tags for the conversation. Keys must be
                  lowercase alphanumeric, values up to 256 characters.
            user_id: Optional user ID to associate with observability traces
            client_tools: Optional list of client-defined tool specs. Each spec
                  is registered and injected into the agent so it can call the
                  tool; the executor returns an acknowledgment and the real
                  execution is expected to be handled by a callback/consumer
                  (e.g. a frontend) observing the emitted ActionEvent.
            observability_metadata: Optional trace metadata for observability backends.
            observability_tags: Optional root span tags for observability backends.
            observability_span_name: Optional child span name for observability
                  backends. The root span remains named "conversation".
            prompt_cache_key: Override for the prompt-cache shard key. Defaults
                to the conversation's own ID. Sub-conversations set this to
                the parent's ID to share the same cache shard.
            file_store: Optional FileStore to use for conversation state and EventLog
                persistence. If provided, this takes precedence over persistence_dir
                for state and EventLog storage.
            _parent_llm_call_context: Runtime LLM context inherited by an internal
                child conversation. Conversation-local identity is always replaced.
            _mcp_config_from_parent: The agent's ``mcp_config`` is the resolved
                config of a delegating parent. It is used as-is: no plugin MCP
                servers are merged into it and no ``${VAR}`` is expanded again.
            profile_store_dir: Optional directory containing saved LLM profiles.
                Defaults to ``~/.openhands/profiles``.
        """
        super().__init__()  # Initialize with span tracking
        # Mark cleanup as initiated as early as possible to avoid races or partially
        # initialized instances during interpreter shutdown.
        self._cleanup_initiated = False
        self._late_mcp_lock = threading.Lock()
        self._late_mcp_ready = []
        self._cleanup_complete = False
        self._arun_task = None
        self._cancel_token = None
        # Counts pause() calls; run()/arun() compare it with the value they saw
        # when called (see _start_running).
        self._pause_requests = 0
        self._step_holds_state_lock = False
        # Set by the deployment, never read from persisted state.
        self._managed_confirmation = managed_confirmation
        # decision_id -> digest of the actions, for human decisions this
        # instance committed. Under managed confirmation only these count.
        self._decided_here: dict[str, str] = {}

        # Store plugin specs for lazy loading (no IO in constructor)
        # Plugins will be loaded on first run() or send_message() call
        self._plugin_specs = plugins
        self._resolved_plugins = None
        self._plugins_loaded = False
        self._pending_hook_config = hook_config  # Will be combined with plugin hooks
        self._agent_ready = False  # Agent initialized lazily after plugins loaded
        self._mcp_tool_provider = mcp_tool_provider or DefaultMCPToolProvider()
        self._mcp_startup_budget = mcp_startup_budget
        self._mcp_config_from_parent = _mcp_config_from_parent

        # Create-or-resume: factory inspects BASE_STATE to decide
        desired_id = conversation_id or uuid.uuid4()
        self._emit_native_tool_outcome_fields = str(desired_id) in {
            entry.strip()
            for entry in getenv(
                "OPENHANDS_NATIVE_TOOL_OUTCOME_COMPATIBLE_IDS", ""
            ).split(",")
        }
        # The registry owns this conversation's LLM sessions (usage metrics and
        # telemetry per usage_id); the call context carries them to every LLM
        # call. Agent LLMs are registered later, in _ensure_agent_ready().
        self.llm_registry = LLMRegistry()

        # Resolve client-defined tools, then register them and inject the matching
        # Tool specs into the agent so the agent can call them. Execution is
        # deferred to a consumer of the emitted ActionEvent (e.g. a frontend); the
        # executor only acks. Specs come either from the caller (`client_tools`)
        # or, when resuming a persisted conversation without re-supplying them,
        # from the persisted agent's tool specs — mirroring the server resume
        # path so a fresh process can re-register the dynamic tools.
        # Client tools are injected into the caller-supplied agent. When
        # ``agent`` is None the agent is resumed from base_state.json (which
        # already carries its persisted tool specs), so there is nothing to
        # inject here — but the ``ClientTool`` classes still need re-registering
        # from those persisted specs (done below, after the agent is loaded).
        resolved_client_tools = list(client_tools or [])
        if agent is None and resolved_client_tools:
            # On resume the client tools are recovered from the persisted agent
            # (see below), so caller-supplied ``client_tools`` cannot be injected
            # into a caller-supplied agent — warn rather than drop them silently.
            logger.warning(
                "client_tools were passed with agent=None (resume); the "
                "caller-supplied specs are not re-injected — the conversation's "
                "client tools are recovered from the persisted agent in "
                "base_state.json instead, so they remain executable."
            )
        if (
            agent is not None
            and not resolved_client_tools
            and persistence_dir is not None
        ):
            resolved_client_tools = self._recover_persisted_client_tools(
                persistence_dir, desired_id
            )
        if agent is not None and resolved_client_tools:
            from openhands.sdk.tool.client_tool import register_client_tools

            client_tool_specs = register_client_tools(resolved_client_tools)
            existing_names = {t.name for t in agent.tools}
            new_tools = [
                ts for ts in client_tool_specs if ts.name not in existing_names
            ]
            if new_tools:
                agent = agent.model_copy(update={"tools": [*agent.tools, *new_tools]})
        if isinstance(workspace, (str, Path)):
            # LocalWorkspace accepts both str and Path via BeforeValidator
            workspace = LocalWorkspace(working_dir=workspace)
        assert isinstance(workspace, LocalWorkspace), (
            "workspace must be a LocalWorkspace instance"
        )
        self.workspace = workspace
        ws_path = Path(self.workspace.working_dir)
        if not ws_path.exists():
            ws_path.mkdir(parents=True, exist_ok=True)
        self._state = ConversationState.create(
            id=desired_id,
            agent=agent,
            workspace=self.workspace,
            persistence_dir=self.get_persistence_dir(persistence_dir, desired_id)
            if persistence_dir
            else None,
            file_store=file_store,
            max_iterations=max_iteration_per_run,
            max_budget_per_run=max_budget_per_run,
            stuck_detection=stuck_detection,
            cipher=cipher,
            tags=tags,
        )
        # Use the restored state on resume. Delegated conversations inherit
        # the root's tags, even when they load a different LLM profile.
        parent_context = _parent_llm_call_context or LLMCallContext(
            tags=tuple(sorted(self._state.tags.items())),
        )
        self._llm_call_context = parent_context.for_conversation(
            str(self._state.id),
            prompt_cache_key=prompt_cache_key,
            sessions=self.llm_registry.sessions,
        )
        # base_state.json is the source of truth for the agent. On resume with
        # ``agent=None`` the state holds the persisted agent; adopt it here so
        # ``self.agent`` and ``self._state.agent`` are the same object.
        if agent is None:
            agent = self._state.agent
            # The persisted agent carries client-tool ``Tool`` specs, but in a
            # fresh process the ``ClientTool`` *classes* are absent from the
            # global registry. Re-register them from the persisted specs so
            # client tools stay executable on this resume path (the agent-server
            # also does this via ``stored.client_tools``; this covers direct SDK
            # ``LocalConversation(agent=None)`` resume). ``register_client_tools``
            # is idempotent, so a double-register is harmless.
            from openhands.sdk.tool.client_tool import (
                extract_client_tool_specs,
                register_client_tools,
            )

            recovered_specs = extract_client_tool_specs(agent.tools)
            if recovered_specs:
                register_client_tools(recovered_specs)
        else:
            with self._state:
                self._state.ambient_plugin_skills = []
                self._state.ambient_plugin_mcp_servers = []
        self.agent = agent

        # Default callback: persist every event to state
        def _default_callback(e):
            # This callback runs while holding the conversation state's lock
            # (see BaseConversation.compose_callbacks usage inside `with self._state:`
            # regions), so updating state here is thread-safe.
            # Single chokepoint: stamps parent_id (catching any event a hook
            # swapped in downstream of _tree_stamping) and advances HEAD.
            self._state.append_event(e)

        def _track_last_user_message(e):
            # Track user MessageEvent IDs here so hook callbacks (which may
            # synthesize or alter user messages) are captured in one place.
            # This runs after the caller-supplied callbacks: setting the field
            # can emit a ConversationStateUpdateEvent through on_state_change
            # (the agent server wires it to this chain), and that update must
            # reach subscribers after the message that caused it.
            if isinstance(e, MessageEvent) and e.source == "user":
                # Track the latest real user message ID for hook-blocked checks.
                # Stop-hook feedback is emitted with source="environment".
                self._state.last_user_message_id = e.id

        # The user's reactions that arrived while tool calls were waiting
        # for their results. They join the log once every call is answered:
        # nothing may sit between a tool call and its result. In memory only.
        self._pending_reactions: list[ReactionEvent] = []

        def _flush_pending_reactions(e):
            if not self._pending_reactions or not isinstance(e, ObservationBaseEvent):
                return
            if self._state.waiting_actions():
                return
            pending, self._pending_reactions = self._pending_reactions, []
            for reaction in pending:
                # Restamped: the log's order is also its timestamp order.
                self._on_event(
                    reaction.model_copy(
                        update={"timestamp": datetime.now().isoformat()}
                    )
                )

        callback_list = list(callbacks) if callbacks else []
        # _default_callback (persist) runs before the caller-supplied callbacks
        # (e.g. a PubSub publish), so no subscriber is told about an event that
        # is not on disk yet. compose_callbacks' plain for-loop has no
        # try/except, so if persist raises here, the callbacks after it in the
        # list never run. The visualizer is prepended below and so still renders
        # ahead of persist — that is local terminal output, not an announcement
        # a client can act on.
        composed_list = (
            [_default_callback]
            + callback_list
            + [_track_last_user_message, _flush_pending_reactions]
        )
        # Handle visualization configuration
        if isinstance(visualizer, ConversationVisualizerBase):
            # Use custom visualizer instance
            self._visualizer = visualizer
            # Initialize the visualizer with conversation state
            self._visualizer.initialize(self._state)
            composed_list = [self._visualizer.on_event] + composed_list
            # visualizer should happen first for visibility
        elif isinstance(visualizer, type) and issubclass(
            visualizer, ConversationVisualizerBase
        ):
            # Instantiate the visualizer class with appropriate parameters
            self._visualizer = visualizer()
            # Initialize with state
            self._visualizer.initialize(self._state)
            composed_list = [self._visualizer.on_event] + composed_list
            # visualizer should happen first for visibility
        else:
            # No visualization (visualizer is None)
            self._visualizer = None

        # Compose the base callback chain (visualizer -> default -> user callbacks)
        base_callback = BaseConversation.compose_callbacks(composed_list)
        self._base_callback = base_callback  # Store for _ensure_plugins_loaded

        # Defer all hook setup to _ensure_plugins_loaded() for consistency
        # This runs on first run()/send_message() call and handles both
        # explicit hooks and plugin hooks in one place
        self._hook_processor = None
        self._on_event = self._tree_stamping(self._rules_injecting(base_callback))
        self._on_token = (
            BaseConversation.compose_callbacks(token_callbacks)
            if token_callbacks
            else None
        )
        self._on_stream = (
            cast(
                StreamProgressCallbackType,
                BaseConversation.compose_callbacks(stream_callbacks),  # type: ignore[arg-type]
            )
            if stream_callbacks
            else None
        )

        self.max_iteration_per_run = max_iteration_per_run

        # Initialize stuck detector
        if stuck_detection:
            # Convert dict to StuckDetectionThresholds if needed
            if isinstance(stuck_detection_thresholds, Mapping):
                threshold_config = StuckDetectionThresholds(
                    **stuck_detection_thresholds
                )
            else:
                threshold_config = stuck_detection_thresholds
            self._stuck_detector = StuckDetector(
                self._state,
                thresholds=threshold_config,
            )
        else:
            self._stuck_detector = None

        # Agent initialization is deferred to _ensure_agent_ready() for lazy loading
        # This ensures plugins are loaded before agent initialization
        self._profile_store = LLMProfileStore(profile_store_dir)
        self._cipher = cipher

        # Seed agent_context.secrets into the registry for every agent (regular
        # and ACP), covering callers that skip create_request() — canvas /
        # TypeScript, or the server-side agent_settings -> create_agent fold.
        # Idempotent with the create_request() lift; lower priority than
        # request.secrets (below). On resume, fill-if-absent so a persisted
        # value is never downgraded (or lost to redacted/no-cipher serialization).
        if self.agent is not None and self.agent.agent_context is not None:
            ctx_secrets = self.agent.agent_context.secrets
            if ctx_secrets:
                existing_sources = self._state.secret_registry.secret_sources
                fill_secrets: dict[str, SecretValue] = {}
                for name, secret in ctx_secrets.items():
                    existing = existing_sources.get(name)
                    # Refill only when absent, or when a StaticSecret lost its
                    # value to redacted/no-cipher serialization (value is None).
                    # Other SecretSource types (e.g. LookupSecret) are left as-is
                    # even with a None value — that is their resolved state, not
                    # a stale placeholder to overwrite.
                    if existing is None or (
                        isinstance(existing, StaticSecret) and existing.value is None
                    ):
                        fill_secrets[name] = secret
                if fill_secrets:
                    self.update_secrets(fill_secrets)

        # Higher priority: request.secrets overwrites duplicate keys from above.
        if secrets:
            secret_values: dict[str, SecretValue] = {k: v for k, v in secrets.items()}
            self.update_secrets(secret_values)

        self._recover_explicit_confirmation()

        atexit.register(self.close)
        self._start_observability_span(
            str(desired_id),
            span_name=observability_span_name,
            user_id=user_id,
            metadata=observability_metadata,
            tags=observability_tags,
            conversation_tags=tags,
            parent_span_context=observability_parent_span_context,
        )
        self.delete_on_close = delete_on_close

    def _project_native_tool_outcome(self, event: Event) -> Event:
        if (
            isinstance(event, AgentErrorEvent)
            and not self._emit_native_tool_outcome_fields
        ):
            return event._with_legacy_tool_outcome_shape()
        return event

    def _tree_stamping(
        self, inner: ConversationCallbackType
    ) -> ConversationCallbackType:
        """Wrap a callback so in-flight subscribers see a lineage-bearing event.

        Convenience only: the authoritative stamp is
        ``ConversationState.append_event``, which re-stamps anything a hook swaps
        in downstream. HEAD advances at the append site, not here.
        """

        def wrapped(event: Event) -> None:
            inner(
                self._state._stamp_parent_id(self._project_native_tool_outcome(event))
            )

        return cast(ConversationCallbackType, wrapped)

    def _rules_injecting(
        self, inner: ConversationCallbackType
    ) -> ConversationCallbackType:
        """Wrap a callback so path rules are injected on file-touch, mirroring
        the skill injection in :meth:`send_message`. Runs under the state lock
        (see the run loop), so mutating the dedup set is safe."""

        def wrapped(event: Event) -> None:
            inner(self._maybe_inject_path_rules(event))

        return cast(ConversationCallbackType, wrapped)

    def _maybe_inject_path_rules(self, event: Event) -> Event:
        """Return ``event`` with matching path-rule content, or unchanged.

        Only ``ObservationEvent``s carrying a file path are considered. Matching
        rules already injected in this conversation are skipped via
        ``state.activated_path_rules``.
        """
        if not isinstance(event, ObservationEvent):
            return event

        if (agent_context := self.agent.agent_context) is None:
            return event

        if (file_path := self._touched_rule_path(event)) is None:
            return event

        result = agent_context.get_tool_use_suffix(
            file_path=file_path,
            skip_skill_names=self._state.activated_path_rules,
        )
        if result is None:
            return event

        content, activated_rule_names = result
        self._state.activated_path_rules.extend(activated_rule_names)
        return event.model_copy(
            update={"extended_content": list(event.extended_content) + [content]}
        )

    def _touched_rule_path(self, event: ObservationEvent) -> str | None:
        """Return the workspace-relative POSIX path a tool observation touched.

        Correlates the observation to its ``ActionEvent`` and reads the action's
        ``path`` field generically (no dependency on the tools package). Returns
        None when the action has no file ``path`` or the path is outside the
        workspace.
        """
        action_event: Event | None = None
        with contextlib.suppress(KeyError):
            idx = self._state.events.get_index(event.action_id)
            action_event = self._state.events[idx]
        if not isinstance(action_event, ActionEvent) or action_event.action is None:
            return None
        # Read the field directly rather than model_dump(): avoids copying large
        # edit payloads (file_text/old_str/new_str) just to read the path.
        raw_path = getattr(action_event.action, "path", None)
        if not isinstance(raw_path, str) or not raw_path:
            return None

        # Use the native path flavour so Windows drive paths (e.g. ``D:\\...``) are
        # recognized as absolute; emit a POSIX string for glob matching.
        raw = PurePath(raw_path)
        if not raw.is_absolute():
            return raw.as_posix()
        root = PurePath(self.workspace.working_dir)
        with contextlib.suppress(ValueError):
            return raw.relative_to(root).as_posix()
        # Fall back to filesystem resolution so a symlinked workspace root (e.g.
        # macOS /tmp -> /private/tmp) still matches; strict=False keeps a
        # not-yet-created leaf.
        with contextlib.suppress(ValueError, OSError):
            resolved = Path(raw_path).resolve()
            resolved_root = Path(self.workspace.working_dir).resolve()
            return resolved.relative_to(resolved_root).as_posix()
        return None  # touched a file outside the workspace; rules are repo-scoped

    def _recover_persisted_client_tools(
        self,
        persistence_base_dir: str | Path,
        conversation_id: ConversationID,
    ) -> list[ClientToolSpec]:
        """Recover client tool specs from a persisted conversation's base state.

        When a persisted conversation is resumed in a fresh process, the dynamic
        client tools are absent from the global registry and the caller may not
        re-supply ``client_tools``. Without recovery, the persisted agent's
        client tools would appear "removed" and resume would fail. We read the
        persisted agent tool specs and pull out the embedded ``ClientToolSpec``s
        so they can be re-registered and re-injected. Returns an empty list when
        there is no persisted state yet (fresh conversation).
        """
        from pydantic import ValidationError

        from openhands.sdk.conversation.persistence_const import BASE_STATE
        from openhands.sdk.tool.client_tool import extract_client_tool_specs
        from openhands.sdk.tool.spec import Tool

        base_path = (
            Path(self.get_persistence_dir(persistence_base_dir, conversation_id))
            / BASE_STATE
        )
        try:
            data = json.loads(base_path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return []
        raw_tools = (data.get("agent") or {}).get("tools") or []
        tools: list[Tool] = []
        for raw_tool in raw_tools:
            try:
                tools.append(Tool.model_validate(raw_tool))
            except ValidationError:
                continue
        return extract_client_tool_specs(tools)

    @property
    def id(self) -> ConversationID:
        """Get the unique ID of the conversation."""
        return self._state.id

    @property
    def state(self) -> ConversationState:
        """Get the conversation state.

        It returns a protocol that has a subset of ConversationState methods
        and properties. We will have the ability to access the same properties
        of ConversationState on a remote conversation object.
        But we won't be able to access methods that mutate the state.
        """
        return self._state

    @property
    def max_budget_per_run(self) -> float | None:
        """The persisted accumulated-cost limit; None means unbounded."""
        return self._state.max_budget_per_run

    @max_budget_per_run.setter
    def max_budget_per_run(self, value: float | None) -> None:
        with self._state:
            self._state.max_budget_per_run = value

    @property
    def conversation_stats(self):
        return self._state.stats

    def _latest_acp_prompt_message_id(self) -> str | None:
        """Id of the most recent ACP prompt message, or None if there is none."""
        acp_prompt_messages = [
            event
            for event in self._state.active_branch()
            if _is_acp_prompt_message(event)
        ]
        return acp_prompt_messages[-1].id if acp_prompt_messages else None

    def _budget_exceeded_detail(self) -> str | None:
        """Error detail if the run has hit its cost budget, else None.

        Bounds total spend across all of the run's LLMs (agent, condenser, ...),
        complementing the iteration cap which only bounds step count.
        """
        max_budget = self.max_budget_per_run
        if max_budget is None:
            return None
        spent = self.conversation_stats.get_combined_metrics().accumulated_cost
        if spent < max_budget:
            return None
        return (
            f"Agent reached maximum budget limit "
            f"(${max_budget:.4f}); accumulated cost ${spent:.4f}."
        )

    def _emit_run_limit_error(self, code: str, detail: str) -> None:
        """Mark the run failed with a run-limit ConversationErrorEvent."""
        logger.error(detail)
        self._state.transition(ConversationExecutionStatus.ERROR, code)
        self._on_event(
            ConversationErrorEvent(source="environment", code=code, detail=detail)
        )

    def _emit_auto_load_error(self, code: str, detail: str) -> None:
        """Tell the user an auto-loaded marketplace or plugin was skipped.

        Auto-load failures do not stop the conversation, but a dropped
        marketplace silently loses its agents and hooks, so surface the
        failure as a non-fatal ConversationErrorEvent (the run status is
        left untouched).
        """
        self._on_event(
            ConversationErrorEvent(
                source="environment",
                code=code,
                detail=redact_url_credentials_in_text(detail),
            )
        )

    def _check_stuck_or_nudge(self) -> bool:
        """Nudge once on a repeating action-error streak, else apply is_stuck().

        Returns True if STUCK was set and the run loop should stop.
        """
        if not self._stuck_detector:
            return False

        nudge = self._stuck_detector.get_action_error_nudge()
        if nudge is not None:
            self._on_event(
                MessageEvent(
                    source="environment",
                    llm_message=Message(role="user", content=[TextContent(text=nudge)]),
                )
            )
            return False

        if self._stuck_detector.is_stuck():
            logger.warning("Stuck pattern detected.")
            self._state.transition(
                ConversationExecutionStatus.STUCK, "stuck pattern detected"
            )
            return True

        return False

    def _resume_if_stuck(self) -> None:
        """Give a STUCK conversation a fresh stuck-detection window on resume.

        Caller holds the state lock, before the status is reset to RUNNING.
        """
        if (
            self._stuck_detector is not None
            and self._state.execution_status == ConversationExecutionStatus.STUCK
        ):
            self._stuck_detector.mark_resumed()

    def _start_running(self, pause_requests_at_call: int) -> bool:
        """Move the conversation to RUNNING as :meth:`run`/:meth:`arun` starts.

        Caller holds the state lock, after the agent is ready.
        ``pause_requests_at_call`` is ``self._pause_requests`` as the run was
        called. Returns ``False``, changing nothing, when a :meth:`pause` (or
        :meth:`interrupt` falling back to it) came after that: a stop that lands
        while the agent is being made ready (plugins, MCP servers, an ACP
        subprocess) stops this run instead of being taken for a resume, whatever
        status it found (``IDLE``, already ``PAUSED``, ``ERROR``, ``STUCK``,
        ``WAITING_FOR_CONFIRMATION``); the run loop returns before the first step,
        so pending actions are not confirmed.
        """
        if self._pause_requests != pause_requests_at_call:
            logger.info("Pause requested while the run was starting; not starting")
            return False
        self._resume_if_stuck()
        status = self._state.execution_status
        if status in [
            ConversationExecutionStatus.IDLE,
            ConversationExecutionStatus.PAUSED,
            ConversationExecutionStatus.ERROR,
            ConversationExecutionStatus.STUCK,
        ]:
            self._state.transition(ConversationExecutionStatus.RUNNING, "run started")
        return True

    def _pause_interrupted_startup(self) -> None:
        """Pause after :meth:`interrupt` cancelled :meth:`arun` during startup.

        Like :meth:`pause`, only an ``IDLE`` or ``RUNNING`` conversation moves to
        ``PAUSED``; any other status is left as it was, as when a pause lands
        during startup (see :meth:`_start_running`).
        """
        with self._state:
            if self._state.execution_status in (
                ConversationExecutionStatus.IDLE,
                ConversationExecutionStatus.RUNNING,
            ):
                self._state.transition(
                    ConversationExecutionStatus.PAUSED, "run interrupted"
                )
                self._on_event(InterruptEvent())

    @property
    def stuck_detector(self) -> StuckDetector | None:
        """Get the stuck detector instance if enabled."""
        return self._stuck_detector

    @property
    def cancel_token(self) -> CancellationToken | None:
        """Active cancellation token for the current run, or ``None``.

        Tools that want cooperative cancellation can check this during
        execution::

            if conversation and conversation.cancel_token:
                if conversation.cancel_token.is_cancelled:
                    return Observation(output="Cancelled")
        """
        return self._cancel_token

    @property
    def resolved_plugins(self) -> list[ResolvedPluginSource] | None:
        """Get the resolved plugin sources after plugins are loaded.

        Returns None if plugins haven't been loaded yet, or if no plugins
        were specified. Use this for persistence to ensure conversation
        resume uses the exact same plugin versions.
        """
        return self._resolved_plugins

    def fork(
        self,
        *,
        conversation_id: ConversationID | None = None,
        agent: AgentBase | None = None,
        title: str | None = None,
        tags: dict[str, str] | None = None,
        reset_metrics: bool = True,
        from_event_id: EventID | None = None,
    ) -> "LocalConversation":
        """Deep-copy this conversation with a new ID.

        Events are copied so the source remains immutable. The fork starts
        in ``execution_status='idle'``; calling ``run()`` resumes from the
        copied state — meaning the agent has full event memory of the source.

        Args:
            conversation_id: ID for the forked conversation (auto-generated
                if ``None``).
            agent: Agent for the fork. Defaults to a deep-copy of the
                source agent.
            title: Accepted for signature compatibility with
                ``RemoteConversation.fork()`` but ignored: ``LocalConversation``
                has no title field (titles live on ``StoredConversation`` in
                the agent-server layer).
            tags: Optional tags for the forked conversation.
            reset_metrics: If ``True`` (default), cost/token stats start
                fresh on the fork.
            from_event_id: If set, copy only the branch up to this event
                (``path_to_root``) and set the fork's HEAD there. If ``None``
                (default), copy the whole log and keep the source's HEAD.

        Returns:
            A new ``LocalConversation`` that shares the same event history
            but has its own identity and independent state going forward.

        Raises:
            ValueError: If ``from_event_id`` is not an event in this conversation.
        """
        del title  # no local title storage; see docstring
        fork_id = conversation_id or uuid.uuid4()
        # Always deep-copy the agent (supplied or source) so the fork owns
        # its own object graph. Required because __init__ binds
        # per-conversation call context on the LLM (#2917, #3443): a
        # shared/aliased agent would clobber the source conversation's
        # context. Round-trip via JSON avoids thread-lock pickling issues
        # with model_copy(deep=True).
        source_agent = agent if agent is not None else self.agent
        agent_cls = type(source_agent)
        fork_agent = agent_cls.model_validate(
            source_agent.model_dump(context=client_context("plaintext")),
        )

        # Hold the state lock while reading mutable state from the source
        # conversation to avoid torn reads if run() is executing concurrently.
        with self._state:
            # Validate before constructing the fork so an unknown branch point
            # does not leave an orphaned persistence directory behind.
            if from_event_id is not None and from_event_id not in self._state.events:
                raise ValueError(f"Unknown from_event_id: {from_event_id}")
            if self._state.explicit_confirmation:
                require_explicit_confirmation_support(fork_agent)

            # Determine persistence_dir for the fork.
            # Pass the *base* directory only — __init__ calls
            # get_persistence_dir() which appends the conversation ID hex,
            # so we must not do that here.
            source_persistence = self._state.persistence_dir
            fork_persistence: str | None = None
            if source_persistence is not None:
                source_path = Path(source_persistence)
                fork_persistence = str(source_path.parent)

            # Build the fork conversation (empty – no events yet)
            fork_conv = LocalConversation(
                agent=fork_agent,
                workspace=self.workspace,
                plugins=self._plugin_specs,
                persistence_dir=fork_persistence,
                conversation_id=fork_id,
                max_iteration_per_run=self.max_iteration_per_run,
                max_budget_per_run=self.max_budget_per_run,
                stuck_detection=self._stuck_detector is not None,
                visualizer=type(self._visualizer) if self._visualizer else None,
                delete_on_close=self.delete_on_close,
                tags=tags,
                # Same cipher as the source, so the fork's base_state.json keeps
                # secrets encrypted rather than redacted (#5465).
                cipher=self._cipher,
                managed_confirmation=self._managed_confirmation,
            )

            # Explicit confirmation carries over before any event is copied, but
            # no decision does: copied tool calls still waiting get a fresh
            # request in the fork.
            if self._state.explicit_confirmation:
                fork_conv._state.security_analyzer = self._state.security_analyzer
                fork_conv._state.confirmation_policy = self._state.confirmation_policy

            # Branch slice copies path_to_root(event) (root-first, re-rootable);
            # a full fork copies the whole log and inherits the source's HEAD.
            if from_event_id is not None:
                source_events: list[Event] = self._state.events.path_to_root(
                    from_event_id
                )
                fork_leaf: EventID | None = from_event_id
            else:
                source_events = list(self._state.events)
                fork_leaf = self._state.leaf_event_id

            for event in source_events:
                copied = fork_conv._project_native_tool_outcome(
                    _copy_event_for_fork(event, self._state.events)
                )
                fork_conv._state.events.append(copied)
            fork_conv._state.leaf_event_id = fork_leaf
            # A full fork inherits the source's empty-HEAD state; a branch slice
            # roots HEAD at a real event (from_event_id), so it is never empty.
            fork_conv._state.head_is_empty = (
                self._state.head_is_empty if from_event_id is None else False
            )
            if agent is None:
                fork_conv._state.ambient_plugin_skills = copy.copy(
                    self._state.ambient_plugin_skills
                )
                fork_conv._state.ambient_plugin_mcp_servers = copy.copy(
                    self._state.ambient_plugin_mcp_servers
                )
                fork_conv._state.runtime_mcp_servers = list(
                    self._state.runtime_mcp_servers
                )
            # Full rebuild: the copied events may need property enforcement
            # (same posture as cold load).
            fork_conv._state.rebuild_view()

            # Copy runtime state that accumulated during the source
            # conversation. activated_knowledge_skills is list[str] – strings
            # are immutable so a shallow list copy is sufficient.
            # agent_state can hold arbitrary mutable values, so deep-copy it.
            fork_conv._state.activated_knowledge_skills = list(
                self._state.activated_knowledge_skills
            )
            fork_conv._state.activated_path_rules = list(
                self._state.activated_path_rules
            )
            fork_conv._state.agent_state = copy.deepcopy(self._state.agent_state)
            # Conversation secrets (``secrets=`` / update_secrets) live in the
            # registry, not the agent. Assigning the field (rather than
            # mutating the registry) autosaves them, encrypted with the cipher.
            source_secrets = self._state.secret_registry.secret_sources
            fork_conv._state.secret_registry = SecretRegistry(
                secret_sources={
                    **fork_conv._state.secret_registry.secret_sources,
                    **{
                        name: source.model_copy(deep=True)
                        for name, source in source_secrets.items()
                    },
                }
            )

            # Reset or copy metrics
            if not reset_metrics:
                fork_conv._state.stats = self._state.stats.model_copy(deep=True)

            event_count = len(source_events)

        logger.info(
            f"Forked conversation {self.id} → {fork_id} "
            f"({event_count} events copied, "
            f"reset_metrics={reset_metrics}, "
            f"from_event_id={from_event_id})"
        )
        return fork_conv

    def navigate_to(self, event_id: EventID | None) -> None:
        """Move the conversation HEAD within this conversation (no new fork).

        Re-roots the active branch: the agent's next context becomes
        ``path_to_root(event_id)``. All branches stay on disk — appending after
        navigating creates a sibling; abandoned events stay in the log but drop
        out of ``state.view``.

        Args:
            event_id: Event to make the new HEAD, or ``None`` for the empty tree.

        Raises:
            ValueError: If ``event_id`` is not ``None`` and not in this
                conversation.
        """
        with self._state:
            if event_id is not None and event_id not in self._state.events:
                raise ValueError(f"Unknown event_id: {event_id}")
            if self._state.explicit_confirmation and any(
                not r.retired for r in self._state.confirmation_records
            ):
                # A deliberate HEAD move retires every decision in the same
                # write, so moving back can neither revive an old approval nor
                # replay an old rejection: waiting calls that never started
                # are asked again; started ones stay settled as unknown.
                self._state.retire_confirmation_records(event_id)
            self._state.leaf_event_id = event_id  # autosaves base_state.json
            # Mark an explicit empty HEAD so it is not misread as a legacy/unset
            # leaf (which would resolve back to the last event). See
            # ConversationState._resolve_active_leaf.
            self._state.head_is_empty = event_id is None
            self._state.rebuild_view()

    def _ensure_plugins_loaded(self) -> None:
        """Lazy load plugins and set up hooks on first use.

        This method is called automatically before run() and send_message().
        It handles both plugin loading and hook initialization in one place
        for consistency.

        The method:
        1. Fetches plugins from their sources (network IO for remote sources)
        2. Resolves refs to commit SHAs for deterministic resume
        3. Loads plugin contents (skills, MCP config, hooks)
        4. Merges plugin contents into the agent
        5. Sets up hook processor with combined hooks (explicit + plugin)
        6. Runs session_start hooks
        """
        if self._plugins_loaded:
            return

        all_plugin_hooks: list[HookConfig] = []
        all_plugin_agents: list[AgentDefinition] = []
        # Names of explicitly-attached plugins (populated in the loop below). Used
        # to keep explicit attach authoritative over ambient installed/local
        # plugins (and to avoid double-registering their hooks/agents).
        explicit_plugin_names: set[str] = set()

        merged_context = self.agent.agent_context
        merged_mcp = dict(self.agent.mcp_config) if self.agent.mcp_config else {}

        # Discover ambient plugins up front (they are merged further below).
        # ``None`` means discovery failed: then the previous contributions are
        # kept and their record is left as is, so a transient failure does not
        # strip a still-enabled plugin from the resumed conversation.
        try:
            ambient_plugins: dict[str, Plugin] | None = load_available_plugins(
                work_dir=self.workspace.working_dir,
                include_user=True,
                include_project=True,
                strict=bool(
                    self._state.ambient_plugin_skills
                    or self._state.ambient_plugin_mcp_servers
                ),
            )
        except Exception:
            logger.warning(
                "Failed to load ambient (installed/local) plugins; "
                "keeping previous contributions",
                exc_info=True,
            )
            ambient_plugins = None

        # Drop what ambient plugins contributed at the last load: ambient
        # discovery only adds, so without this a plugin disabled or removed
        # since then would keep its skills and MCP servers on resume.
        stale_skills, stale_servers = (
            self._previous_ambient_contributions()
            if ambient_plugins is not None
            else (set(), set())
        )
        ambient_contributions_dropped = False
        if merged_context is not None and stale_skills:
            kept = [s for s in merged_context.skills if s.name not in stale_skills]
            if len(kept) != len(merged_context.skills):
                merged_context = merged_context.model_copy(update={"skills": kept})
                ambient_contributions_dropped = True
        for server_name in stale_servers & merged_mcp.keys():
            del merged_mcp[server_name]
            ambient_contributions_dropped = True
        ambient_skill_names: set[str] = set()
        ambient_server_names: set[str] = set()

        # Track whether we have plugins or MCP config to process
        has_mcp_config = bool(merged_mcp)
        marketplace_skills_loaded = False

        plugins_to_load: list[tuple[PluginSource, bool]] = []
        if merged_context is not None and merged_context.registered_marketplaces:
            registrations = [
                registration.model_copy(
                    update={
                        "source": self._expand_plugin_source(registration.source),
                        "ref": self._expand_plugin_source_ref(registration.ref)
                        if registration.ref
                        else None,
                    }
                )
                for registration in merged_context.registered_marketplaces
            ]
            registry = MarketplaceRegistry(registrations)
            marketplace_skills: list[Skill] = []
            for registration in registry.get_auto_load_registrations():
                try:
                    marketplace, marketplace_path = registry.get_marketplace(
                        registration.name
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to load marketplace '%s'; continuing without it",
                        registration.name,
                        exc_info=True,
                    )
                    self._emit_auto_load_error(
                        "MarketplaceLoadError",
                        f"Marketplace '{registration.name}' "
                        f"({redact_url_credentials(registration.source)}) could "
                        "not be loaded, so its plugin skills, agents and hooks "
                        f"are unavailable: {exc}",
                    )
                    continue
                for entry in marketplace.plugins:
                    if not registration.auto_loads_plugin(entry.name):
                        continue
                    try:
                        source, ref, repo_path = marketplace.resolve_plugin_source(
                            entry
                        )
                        plugin_source = PluginSource(
                            source=source, ref=ref, repo_path=repo_path
                        )
                    except ValueError:
                        logger.warning(
                            "Failed to load plugin '%s' from marketplace '%s'; "
                            "continuing without it",
                            entry.name,
                            registration.name,
                            exc_info=True,
                        )
                        continue
                    plugins_to_load.append((plugin_source, True))
                # Standalone skills. Merged below as low precedence; plugins
                # loaded afterwards override same-named skills, matching the
                # catalog.
                marketplace_skills.extend(
                    load_marketplace_standalone_skills(
                        marketplace, marketplace_path, registration
                    )
                )
            if marketplace_skills:
                merged_context = merged_context.model_copy(
                    update={
                        "skills": merge_skills_by_name(
                            merged_context.skills, marketplace_skills
                        )
                    }
                )
                marketplace_skills_loaded = True

        if self._plugin_specs:
            plugins_to_load.extend((spec, False) for spec in self._plugin_specs)

        # Load plugins if specified or registered for auto-load
        if plugins_to_load:
            logger.info(f"Loading {len(plugins_to_load)} plugin(s)...")
            self._resolved_plugins = []

            for spec, auto_loaded in plugins_to_load:
                if auto_loaded:
                    fetch_source = spec.source
                    fetch_ref = spec.ref
                else:
                    fetch_source = self._expand_plugin_source(spec.source)
                    fetch_ref = (
                        self._expand_plugin_source_ref(spec.ref)
                        if spec.ref
                        else spec.ref
                    )

                try:
                    path, resolved_ref = fetch_plugin_with_resolution(
                        source=fetch_source,
                        ref=fetch_ref,
                        repo_path=spec.repo_path,
                    )
                    plugin = Plugin.load(path)
                except Exception as exc:
                    # Attaching a plugin that cannot load is an error, but an
                    # auto-loaded one must not prevent the conversation from
                    # starting.
                    if not auto_loaded:
                        raise
                    logger.warning(
                        "Failed to load plugin '%s'; continuing without it",
                        redact_url_credentials(spec.source),
                        exc_info=True,
                    )
                    self._emit_auto_load_error(
                        "PluginLoadError",
                        f"Plugin {redact_url_credentials(spec.source)} could not "
                        "be loaded, so its skills, agents and hooks are "
                        f"unavailable: {exc}",
                    )
                    continue

                # Store resolved ref for persistence. Build this from the
                # ORIGINAL spec (not the expanded values) so the persisted
                # record keeps the ${VAR} placeholder rather than the raw
                # secret. from_plugin_source() additionally redacts any inline
                # credentials. Resume re-fetches via the resolved commit SHA.
                resolved = ResolvedPluginSource.from_plugin_source(spec, resolved_ref)
                self._resolved_plugins.append(resolved)
                logger.debug(
                    f"Loaded plugin '{plugin.manifest.name}'"
                    + (f" @ {resolved_ref[:8]}" if resolved_ref else "")
                )
                explicit_plugin_names.add(plugin.name)

                # Merge plugin contents
                merged_context = plugin.add_skills_to(merged_context)
                merged_mcp = plugin.add_mcp_config_to(merged_mcp)
                has_mcp_config = has_mcp_config or bool(merged_mcp)

                # Collect hooks
                if plugin.hooks and not plugin.hooks.is_empty():
                    all_plugin_hooks.append(plugin.hooks)

                # Collect agent definitions
                if plugin.agents:
                    all_plugin_agents.extend(plugin.agents)

            logger.info(
                f"Loaded {len(self._resolved_plugins)} plugin(s) via Conversation"
            )

        # Ambient plugins: enabled installed plugins plus local user/project
        # plugins, mirroring how installed/local skills already auto-load. These
        # are additive to the explicit plugins above, de-duplicated by plugin
        # name. Explicit attach wins: an ambient plugin whose name was already
        # attached above is skipped (this also avoids double-registering its
        # hooks/agents). Best-effort — a failure here must not prevent the
        # conversation from starting.
        #
        # Ambient plugins have no pinned commit SHA, so (unlike explicit attach)
        # they are intentionally NOT recorded in self._resolved_plugins. On
        # resume they are re-discovered from disk / current enabled state, just
        # like project skills. Automation/sandbox runs lack the user's installed
        # and home directories, so discovery naturally yields nothing there.
        ambient_plugins_loaded = False
        for plugin in (ambient_plugins or {}).values():
            if plugin.name in explicit_plugin_names:
                logger.debug(
                    f"Skipping ambient plugin '{plugin.name}' "
                    "(explicitly attached to this conversation)"
                )
                continue

            merged_context = plugin.add_skills_to(merged_context)
            merged_mcp = plugin.add_mcp_config_to(merged_mcp)
            has_mcp_config = has_mcp_config or bool(merged_mcp)
            ambient_skill_names.update(s.name for s in plugin.get_all_skills())
            ambient_server_names.update(plugin.mcp_config)

            if plugin.hooks and not plugin.hooks.is_empty():
                all_plugin_hooks.append(plugin.hooks)
            if plugin.agents:
                all_plugin_agents.extend(plugin.agents)

            ambient_plugins_loaded = True
            logger.debug(f"Loaded ambient plugin '{plugin.name}'")

        # Resolve project skills from the workspace. AgentContext can't do this
        # itself (the workspace path is unknown at validation time), so it is done
        # here, where the path is known. Project skills take precedence over
        # same-named skills already on the context.
        project_skills_loaded = False
        if merged_context is not None and merged_context.load_project_skills:
            # Best-effort: a failure to load project skills must not prevent the
            # conversation from starting. (load_available_skills already guards
            # the project source internally; this is belt-and-suspenders.)
            try:
                project_skills = load_available_skills(
                    work_dir=self.workspace.working_dir,
                    include_user=False,
                    include_project=True,
                    include_public=False,
                )
            except Exception:
                logger.warning(
                    "Failed to load project skills; continuing without them",
                    exc_info=True,
                )
                project_skills = {}
            if project_skills:
                # Project skills are authoritative over same-named context skills.
                merged_skills = merge_skills_by_name(
                    project_skills.values(), merged_context.skills
                )
                # Honor the context deny-list here too: model_copy below bypasses
                # AgentContext's validator, and a project skill can match a
                # disabled name (absent name => harmless no-op).
                if merged_context.disabled_skills:
                    disabled = set(merged_context.disabled_skills)
                    merged_skills = [s for s in merged_skills if s.name not in disabled]
                merged_context = merged_context.model_copy(
                    update={"skills": merged_skills}
                )
                project_skills_loaded = True

        # Resolve persistent memory from disk. Like project skills, AgentContext
        # cannot do this itself (the workspace path is unknown at validation
        # time).
        memory_loaded = False
        if merged_context is not None and merged_context.load_memory:
            # Best-effort: a failure to read memory must not prevent startup.
            try:
                memory_context = load_memory(self.workspace.working_dir)
            except Exception:
                logger.warning(
                    "Failed to load memory; continuing without it",
                    exc_info=True,
                )
                memory_context = None
            if memory_context:
                merged_context = merged_context.model_copy(
                    update={"memory_context": memory_context}
                )
                memory_loaded = True

        # Expand MCP config variables with per-conversation secrets
        # This handles ${VAR} and ${VAR:-default} placeholders:
        # - Variables referencing secrets injected via API are expanded to secret values
        # - Variables with defaults that don't have secrets fall back to their defaults
        # - This is the ONLY place where defaults are applied (plugin loading preserves
        #   placeholders with expand_defaults=False to avoid double-expansion)
        # Agent Plugins servers are left literal (see expand_mcp_servers).
        if self._mcp_config_from_parent:
            merged_mcp = dict(self.agent.mcp_config)
        elif merged_mcp:
            # Pass the registry's lookup method as a callback - secrets are retrieved
            # lazily, one at a time, only when actually referenced in the config
            merged_mcp = expand_mcp_servers(
                merged_mcp, self._state.secret_registry.get_secret_value
            )
            logger.debug("Expanded MCP config variables")

        # Update agent with merged content only if something changed.
        # Skip update otherwise to avoid unnecessary agent state mutations.
        if (
            plugins_to_load
            or has_mcp_config
            or project_skills_loaded
            or ambient_plugins_loaded
            or ambient_contributions_dropped
            or marketplace_skills_loaded
            or memory_loaded
        ):
            self.agent = self.agent.model_copy(
                update={
                    "agent_context": merged_context,
                    "mcp_config": merged_mcp,
                }
            )

            # Also update the agent in _state so API responses reflect loaded plugins
            with self._state:
                self._state.agent = self.agent

        # Record this load's ambient contributions for the next resume.
        recorded_skills = sorted(ambient_skill_names)
        recorded_servers = sorted(ambient_server_names)
        if ambient_plugins is not None and (
            self._state.ambient_plugin_skills != recorded_skills
            or self._state.ambient_plugin_mcp_servers != recorded_servers
        ):
            with self._state:
                self._state.ambient_plugin_skills = recorded_skills
                self._state.ambient_plugin_mcp_servers = recorded_servers

        # Register file-based agents defined in plugins
        if all_plugin_agents:
            register_plugin_agents(
                agents=all_plugin_agents,
                work_dir=self.workspace.working_dir,
                cipher=self._cipher,
            )

        # Combine explicit hook_config with plugin hooks
        # Explicit hooks run first (before plugin hooks)
        final_hook_config = self._pending_hook_config
        if all_plugin_hooks:
            plugin_hooks = HookConfig.merge(all_plugin_hooks)
            if plugin_hooks is not None:
                if final_hook_config is not None:
                    final_hook_config = HookConfig.merge(
                        [final_hook_config, plugin_hooks]
                    )
                else:
                    final_hook_config = plugin_hooks

        # Set up hook processor with the combined config
        if final_hook_config is not None:
            # Store final hook_config in state for observability
            self._state.hook_config = final_hook_config
            hook_persistence_dir = (
                str(Path(self._state.persistence_dir).parent)
                if self._state.persistence_dir is not None
                else None
            )

            self._hook_processor, raw_on_event = create_hook_callback(
                hook_config=final_hook_config,
                working_dir=str(self.workspace.working_dir),
                session_id=str(self._state.id),
                original_callback=self._base_callback,
                # Resolve lazily: switch_llm()/switch_profile() rebind self.agent,
                # so agent hooks must read the current LLM at execution time.
                llm_getter=lambda: self.agent.llm,
                llm_call_context=self._llm_call_context,
                persistence_dir=hook_persistence_dir,
                visualizer=self._visualizer,
                conversation_stats=self._state.stats,
            )
            self._on_event = self._tree_stamping(self._rules_injecting(raw_on_event))
            self._hook_processor.set_conversation_state(self._state)
            self._hook_processor.run_session_start()

        self._plugins_loaded = True

    def _previous_ambient_contributions(self) -> tuple[set[str], set[str]]:
        # Legacy conversations have no ownership record. Matching names alone
        # cannot distinguish their caller-supplied content from plugin content.
        return (
            set(self._state.ambient_plugin_skills or []),
            set(self._state.ambient_plugin_mcp_servers or []),
        )

    def _expand_plugin_source(self, source: str) -> str:
        # As strict fetch does: a value in a URL's user info is percent-encoded.
        return expand_plugin_source(
            source, self._state.secret_registry.get_secret_value
        )

    def _expand_plugin_source_ref(self, value: str) -> str:
        return expand_variable_references(
            value,
            get_secret=self._state.secret_registry.get_secret_value,
            check_env=False,
            support_unbraced=False,
            expand_defaults=False,
        )

    def _marketplace_registry_from_context(self) -> MarketplaceRegistry:
        agent_context = self.agent.agent_context
        if agent_context is None:
            raise ValueError(
                "No agent context available. Configure agent_context with "
                "registered_marketplaces to use load_plugin()."
            )
        registrations = agent_context.registered_marketplaces
        if not registrations:
            raise ValueError(
                "No marketplaces registered. Configure registered_marketplaces "
                "in AgentContext to use load_plugin()."
            )
        return MarketplaceRegistry(
            [
                registration.model_copy(
                    update={
                        "source": self._expand_plugin_source(registration.source),
                        "ref": self._expand_plugin_source_ref(registration.ref)
                        if registration.ref
                        else None,
                    }
                )
                for registration in registrations
            ]
        )

    def _merge_runtime_plugin_hooks(self, plugin_hooks: HookConfig) -> None:
        existing_config = self._state.hook_config
        if existing_config is not None:
            # Loading the same plugin again must not run its hooks twice, so
            # keep only the matchers the live config does not already hold.
            plugin_hooks = _hooks_not_in(plugin_hooks, existing_config)
            if plugin_hooks.is_empty():
                return
        merged_config = (
            HookConfig.merge([existing_config, plugin_hooks])
            if existing_config is not None
            else plugin_hooks
        )
        if merged_config is None:
            return

        hook_persistence_dir = (
            str(Path(self._state.persistence_dir).parent)
            if self._state.persistence_dir is not None
            else None
        )
        previous_processor = self._hook_processor
        if previous_processor is not None:
            previous_processor.run_session_end()

        self._state.hook_config = merged_config
        self._pending_hook_config = merged_config
        self._hook_processor, raw_on_event = create_hook_callback(
            hook_config=merged_config,
            working_dir=str(self.workspace.working_dir),
            session_id=str(self._state.id),
            original_callback=self._base_callback,
            llm_getter=lambda: self.agent.llm,
            llm_call_context=self._llm_call_context,
            persistence_dir=hook_persistence_dir,
            visualizer=self._visualizer,
            conversation_stats=self._state.stats,
        )
        self._on_event = self._tree_stamping(self._rules_injecting(raw_on_event))
        self._hook_processor.set_conversation_state(self._state)
        self._hook_processor.run_session_start()

    def _runtime_mcp_tools(
        self,
        mcp_config: dict[str, MCPServer],
        *,
        on_tools_changed: ToolsChangedCallback | None = None,
        on_tools_reconciled: ToolsReconciledCallback | None = None,
        startup_budget: float | None = None,
        runtime_added: Collection[str] = (),
    ) -> list[ToolDefinition]:
        # Servers the user switched off stay in the settings map but must not
        # be connected to. Filter before the emptiness check so an all-disabled
        # config is a plain no-op rather than a zero-server MCP client.
        mcp_config = enabled_mcp_servers(mcp_config)
        if not mcp_config:
            return []
        create_kwargs: dict[str, Any] = {"on_tools_changed": on_tools_changed}
        if provider_supports_on_tools_reconciled(self._mcp_tool_provider):
            create_kwargs["on_tools_reconciled"] = on_tools_reconciled
        elif on_tools_reconciled is not None:
            logger.debug(
                "%s does not accept on_tools_reconciled; dynamic MCP tool "
                "removals/updates won't reach the agent for this provider",
                type(self._mcp_tool_provider).__name__,
            )
        # One connection per server, so a server that fails or never answers
        # costs only its own tools. They start side by side: startup takes as
        # long as the slowest server, not all of them in a row.
        # Servers added at runtime were named `{server}_{tool}` when added; the
        # others follow the startup rule "prefix only when there are several",
        # counted without the runtime additions, so no name changes on reopen.
        prefix_configured = len(mcp_config.keys() - set(runtime_added)) > 1
        pool = ThreadPoolExecutor(
            max_workers=len(mcp_config), thread_name_prefix="mcp-startup"
        )
        started = {
            name: pool.submit(
                self._start_runtime_mcp_server,
                name,
                server,
                create_kwargs,
                prefix_configured or name in runtime_added,
            )
            for name, server in mcp_config.items()
        }
        pool.shutdown(wait=False)
        _, still_starting = wait(started.values(), timeout=startup_budget)
        tools: list[ToolDefinition] = []
        for name, future in started.items():
            if future in still_starting:
                logger.info(
                    "MCP server %s is still starting; its tools will be added "
                    "when it is ready",
                    name,
                )
                ready = threading.Event()
                self._late_mcp_ready.append(ready)
                future.add_done_callback(
                    lambda done, name=name, ready=ready: self._add_late_mcp_tools(
                        name, done, ready
                    )
                )
                continue
            try:
                tools.extend(future.result())
            except Exception as exc:
                logger.warning(
                    "MCP server startup failed for %s; continuing without its "
                    "tools: %s",
                    name,
                    exc,
                )
        return tools

    def _start_runtime_mcp_server(
        self,
        name: str,
        server: MCPServer,
        create_kwargs: dict[str, Any],
        prefixed: bool,
    ) -> list[MCPToolDefinition]:
        # A multi-server config has always named its tools `{server}_{tool}`;
        # keep that, also for tools the server adds or changes later.
        def named(tools: Sequence[MCPToolDefinition]) -> list[MCPToolDefinition]:
            if not prefixed:
                return list(tools)
            return [tool.with_server_prefix(name) for tool in tools]

        create_kwargs = dict(create_kwargs)
        on_changed = create_kwargs.get("on_tools_changed")
        if on_changed is not None:
            create_kwargs["on_tools_changed"] = lambda tools: on_changed(named(tools))
        on_reconciled = create_kwargs.get("on_tools_reconciled")
        if on_reconciled is not None:
            create_kwargs["on_tools_reconciled"] = lambda client, tools: on_reconciled(
                client, named(tools)
            )
        client = self._mcp_tool_provider.create_tools(
            {name: server}, _RUNTIME_MCP_TIMEOUT_SECS, **create_kwargs
        )
        return named(client.tools)

    def _add_late_mcp_tools(
        self,
        name: str,
        started: Future[list[MCPToolDefinition]],
        ready: threading.Event,
    ) -> None:
        """Register a server that finished starting after the startup budget."""
        try:
            try:
                tools = started.result()
            except Exception as exc:
                logger.warning(
                    "MCP server startup failed for %s; continuing without its "
                    "tools: %s",
                    name,
                    exc,
                )
                return
            # Under the lock, close() either sees these tools in the agent or
            # this method sees the conversation closing; nothing is left running.
            with self._late_mcp_lock:
                if self._cleanup_initiated:
                    self._close_runtime_tools(tools)
                    return
                try:
                    self.agent._on_mcp_tools_changed(tools)
                except Exception as exc:
                    logger.warning("Could not add MCP tools of %s: %s", name, exc)
                    self._close_runtime_tools(tools)
                    return
            logger.info("MCP server %s is ready; added %d tools", name, len(tools))
        finally:
            ready.set()

    def _wait_for_late_mcp_tools(self) -> None:
        """Let servers that missed the startup budget join before the agent's
        first step, so its first LLM call already has their tools."""
        for ready in self._late_mcp_ready:
            ready.wait(_RUNTIME_MCP_TIMEOUT_SECS)

    def _on_mcp_tools_reconciled(
        self,
        client: MCPClient,
        tools: Sequence[MCPToolDefinition],
    ) -> None:
        self.agent._on_mcp_tools_reconciled(client, tools)

    def _runtime_mcp_tools_for_agent(self) -> list[ToolDefinition]:
        if not self.agent.supports_openhands_tools or not self.agent.mcp_config:
            return []
        return self._runtime_mcp_tools(
            self.agent.mcp_config,
            on_tools_changed=lambda tools: self.agent._on_mcp_tools_changed(tools),
            on_tools_reconciled=self._on_mcp_tools_reconciled,
            startup_budget=self._mcp_startup_budget,
            runtime_added=self._state.runtime_mcp_servers,
        )

    def _runtime_mcp_create_kwargs(self) -> dict[str, Any]:
        create_kwargs: dict[str, Any] = {
            "on_tools_changed": lambda tools: self.agent._on_mcp_tools_changed(tools)
        }
        if provider_supports_on_tools_reconciled(self._mcp_tool_provider):
            create_kwargs["on_tools_reconciled"] = self._on_mcp_tools_reconciled
        return create_kwargs

    def add_mcp_servers(self, servers: Mapping[str, MCPServer]) -> None:
        """Add modern MCP servers to this conversation without legacy session reuse.

        Raises:
            ValueError: The servers cannot be added (SSE transport, a name the
                agent already has, or an agent without OpenHands MCP support).
            MCPServerStartError: A server failed to start; nothing is added and
                the servers already started are closed. ``server_name`` names
                it and the original error is the ``__cause__``.
        """
        if not self.agent.supports_openhands_mcp:
            raise ValueError("Runtime MCP additions require an OpenHands agent")
        mcp_config = expand_mcp_servers(
            dict(servers), self._state.secret_registry.get_secret_value
        )
        for name, server in mcp_config.items():
            if server.effective_transport == "sse":
                raise ValueError(
                    f"Runtime MCP additions do not support SSE transport: {name}"
                )

        with self._state:
            duplicates = mcp_config.keys() & self.agent.mcp_config.keys()
            if duplicates:
                raise ValueError(f"MCP server already exists: {sorted(duplicates)}")
            agent_ready = self._agent_ready
            # Before its first message a conversation names an added server like
            # a configured one; once started, the model may have seen the
            # existing names, so the addition is named `{server}_{tool}`.
            started = agent_ready or len(self._state.events) > 0

        runtime_tools: list[ToolDefinition] = []
        if agent_ready:
            create_kwargs = self._runtime_mcp_create_kwargs()
            for name, server in enabled_mcp_servers(mcp_config).items():
                try:
                    runtime_tools.extend(
                        self._start_runtime_mcp_server(
                            name, server, create_kwargs, prefixed=True
                        )
                    )
                except Exception as exc:
                    self._close_runtime_tools(runtime_tools)
                    raise MCPServerStartError(
                        name,
                        f"Could not start MCP server {name}: "
                        f"{self._mcp_start_failure_reason(exc)}",
                    ) from exc

        with self._state:
            duplicates = mcp_config.keys() & self.agent.mcp_config.keys()
            if duplicates:
                self._close_runtime_tools(runtime_tools)
                raise ValueError(f"MCP server already exists: {sorted(duplicates)}")
            updated_agent = self.agent.model_copy(
                update={"mcp_config": {**self.agent.mcp_config, **mcp_config}}
            )
            try:
                updated_agent.add_runtime_tools(runtime_tools)
            except Exception:
                self._close_runtime_tools(runtime_tools)
                raise
            self.agent = self._state.agent = updated_agent
            if started:
                self._state.runtime_mcp_servers = [
                    *self._state.runtime_mcp_servers,
                    *mcp_config,
                ]

    def _mcp_start_failure_reason(self, exc: Exception) -> str:
        """One line saying why a server did not start, without its secrets."""
        # The client's bare "MCP Connection Failure" hides the cause, e.g. a
        # missing executable; report the cause instead.
        cause = exc.__cause__ if type(exc) is MCPError else None
        lines = str(cause or exc).strip().splitlines()
        text = lines[0] if lines else type(exc).__name__
        return redact_text_secrets(
            self._state.secret_registry.mask_secrets_in_output(text)
        )

    def _runtime_skill_tools_for_agent(self) -> list[ToolDefinition]:
        agent_context = self.agent.agent_context
        has_invocable_skills = bool(
            agent_context
            and any(
                skill.is_agentskills_format and not skill.disable_model_invocation
                for skill in agent_context.skills
            )
        )
        if has_invocable_skills and InvokeSkillTool.name not in self.agent.tools_map:
            return list(InvokeSkillTool.create(self._state))
        return []

    def _close_runtime_tools(self, tools: Sequence[ToolDefinition]) -> None:
        for tool in tools:
            try:
                tool.as_executable().executor.close()
            except NotImplementedError:
                continue
            except Exception as exc:
                logger.warning(
                    "Error closing runtime tool executor for tool '%s': %s",
                    tool.name,
                    exc,
                )

    def load_plugin(self, plugin_ref: str) -> None:
        """Load a plugin from the conversation's registered marketplaces."""
        self._ensure_plugins_loaded()
        spec = self._marketplace_registry_from_context().resolve_plugin(plugin_ref)

        fetch_source = self._expand_plugin_source(spec.source)
        fetch_ref = self._expand_plugin_source_ref(spec.ref) if spec.ref else spec.ref
        path, resolved_ref = fetch_plugin_with_resolution(
            source=fetch_source,
            ref=fetch_ref,
            repo_path=spec.repo_path,
        )
        plugin = Plugin.load(path)
        logger.info(
            f"Loaded plugin '{plugin.manifest.name}'"
            + (f" @ {resolved_ref[:8]}" if resolved_ref else "")
        )

        get_secret = self._state.secret_registry.get_secret_value
        runtime_plugin_mcp: dict[str, MCPServer] = {}
        if plugin.mcp_config:
            runtime_plugin_mcp = expand_mcp_servers(plugin.mcp_config, get_secret)
        merged_context = plugin.add_skills_to(self.agent.agent_context)
        merged_mcp = plugin.add_mcp_config_to(
            dict(self.agent.mcp_config) if self.agent.mcp_config else {}
        )
        if merged_mcp:
            merged_mcp = expand_mcp_servers(merged_mcp, get_secret)
        runtime_mcp_tools = (
            self._runtime_mcp_tools(
                runtime_plugin_mcp,
                on_tools_changed=lambda tools: self.agent._on_mcp_tools_changed(tools),
                on_tools_reconciled=self._on_mcp_tools_reconciled,
            )
            if self._agent_ready
            else []
        )

        with self._state:
            self.agent = self.agent.model_copy(
                update={
                    "agent_context": merged_context,
                    "mcp_config": merged_mcp,
                }
            )

            if plugin.agents:
                register_plugin_agents(
                    agents=plugin.agents,
                    work_dir=self.workspace.working_dir,
                    cipher=self._cipher,
                )
            if plugin.hooks and not plugin.hooks.is_empty():
                self._merge_runtime_plugin_hooks(plugin.hooks)

            resolved = ResolvedPluginSource.from_plugin_source(spec, resolved_ref)
            if self._resolved_plugins is None:
                self._resolved_plugins = []
            self._resolved_plugins.append(resolved)

            self._state.agent = self.agent
            if self._agent_ready:
                runtime_tools = [
                    *runtime_mcp_tools,
                    *self._runtime_skill_tools_for_agent(),
                ]
                try:
                    self.agent.add_runtime_tools(runtime_tools)
                except Exception:
                    self._close_runtime_tools(runtime_mcp_tools)
                    raise

    def _register_file_based_agents(self) -> None:
        """Discover and register file-based agents into the agent registry.

        Agents are loaded from Markdown definition files and registered via
        `register_agent_if_absent`, so they never overwrite agents that were
        already registered programmatically or by plugins.

        Registration order (highest to lowest priority):
          1. Programmatic `register_agent()` calls (already in the registry)
          2. Plugin agents (registered during plugin loading, i.e.,
                in _ensure_plugins_loaded())
          3. Project-level file agents (`{project}/.agents/agents/*.md`,
                then `{project}/.openhands/agents/*.md`)
          4. User-level file agents (`~/.agents/agents/*.md`,
                then `~/.openhands/agents/*.md`)
        """
        # register project-level and then user-level file-based agents
        register_file_agents(self.workspace.working_dir, cipher=self._cipher)

    def _ensure_agent_ready(self) -> None:
        """Ensure the agent is fully initialized with plugins and agents loaded.

        Performs one-time lazy initialization on the first `send_message()`
        or `run()` call.  The steps executed (in order) are:

        1. Load plugins (merges skills, MCP config, and hooks).
        2. Register file-based agents into the agent registry.
        3. Initialize the agent with complete plugin config and hooks.
        4. Register LLMs in the LLM registry.

        This preserves the design principle that constructors should not perform
        I/O or error-prone operations, while eliminating double initialization.

        Thread-safe: uses a double-checked lock on the conversation state to
        prevent concurrent initialization.
        """
        # Fast path: if already initialized, skip lock acquisition entirely.
        # This is crucial for concurrent send_message() calls during run(),
        # which holds the state lock during agent.step(). Without this check,
        # send_message() would block waiting for the lock even though no
        # initialization is needed.
        if self._agent_ready:
            return

        with self._state:
            # Re-check after acquiring lock in case another thread initialized
            if self._agent_ready:
                return

            # Load plugins first (merges skills, MCP config, hooks)
            self._ensure_plugins_loaded()

            # register file-based agents
            self._register_file_based_agents()

            runtime_mcp_tools: list[ToolDefinition] = []
            try:
                if self.agent.supports_openhands_tools:
                    self.agent._initialize(self._state)
                    runtime_mcp_tools = self._runtime_mcp_tools_for_agent()
                    self.agent.add_runtime_tools(runtime_mcp_tools)

                self.agent.init_state(
                    self._state,
                    on_event=self._on_event,
                )

                # Deliver any SessionStart additional_context now that
                # init_state() has emitted the SystemPromptEvent, so the system
                # prompt stays first in the LLM request. The hook processor
                # collected it earlier during _ensure_plugins_loaded().
                if self._hook_processor is not None:
                    self._hook_processor.inject_pending_additional_context()
            except Exception:
                self._close_runtime_tools(runtime_mcp_tools)
                raise

            # Register LLMs in the registry (still holding lock).
            # `registered` is updated after each add so that duplicate usage_ids
            # within the same batch are silently skipped (first-write-wins),
            # preventing a ValueError when e.g. agent and condenser LLMs were
            # both serialised with usage_id="default".
            self.llm_registry.subscribe(self._state.stats.register_llm)
            registered = set(self.llm_registry.list_usage_ids())
            for llm in list(self.agent.get_all_llms()):
                if llm.usage_id not in registered:
                    self.llm_registry.add(llm)
                    registered.add(llm.usage_id)

            self._agent_ready = True

    def _should_initialize_agent_on_send_message(self) -> bool:
        """Return whether send_message() should eagerly initialize the agent.

        ACPAgent startup is substantially heavier than regular agent
        initialization because it launches and handshakes with an external ACP
        subprocess. Deferring that work to run() keeps send_message() fast and
        avoids HTTP client read timeouts on the remote conversation endpoint.
        """
        return not isinstance(self.agent, ACPAgent)

    def get_llm_call_context(self) -> LLMCallContext:
        """Return the immutable LLM call context owned by this conversation.

        The ``prompt_cache_key`` uses the override supplied at construction
        (for sub-agent cache-shard sharing) or defaults to the conversation's
        own ID.  ``session_id`` is always the conversation's ID.
        """
        return self._llm_call_context

    def _condenser_for_switched_llm(
        self,
        current_llm: LLM,
        new_llm: LLM,
    ) -> CondenserBase | None:
        condenser = self.agent.condenser
        if not isinstance(condenser, LLMSummarizingCondenser):
            return condenser

        current_config = current_llm.model_dump(
            mode="json",
            context=client_context("plaintext"),
            exclude={"usage_id"},
        )
        condenser_config = condenser.llm.model_dump(
            mode="json",
            context=client_context("plaintext"),
            exclude={"usage_id"},
        )
        if condenser_config != current_config:
            return condenser

        condenser_llm = new_llm.model_copy(
            update={"usage_id": condenser.llm.usage_id},
        )
        return condenser.model_copy(update={"llm": condenser_llm})

    def _reject_llm_switch_on_acp(self) -> None:
        # The ACP subprocess owns its model; swapping OpenHands' LLM would only
        # overwrite the acp-managed placeholder without changing what runs.
        if isinstance(self.agent, ACPAgent):
            raise ValueError(
                "switch_llm and switch_profile are not supported for ACP "
                "conversations; use switch_acp_model instead."
            )

    def _register_agent_llms(self, agent: AgentBase) -> None:
        registered = set(self.llm_registry.list_usage_ids())
        for llm in agent.get_all_llms():
            if llm.usage_id in registered:
                continue
            self.llm_registry.add(llm)
            registered.add(llm.usage_id)

    def _replace_agent_llm(self, new_llm: LLM) -> None:
        # Tool-triggered switches may run on a worker while the run loop holds
        # the state lock awaiting that tool; re-acquiring would deadlock (#3485).
        skip_lock = self._step_holds_state_lock and not self._state.owned()
        lock = contextlib.nullcontext() if skip_lock else self._state
        with lock:
            update: dict[str, object] = {"llm": new_llm}
            update["condenser"] = self._condenser_for_switched_llm(
                self.agent.llm,
                new_llm,
            )
            self.agent = self.agent.model_copy(update=update)
            self._register_agent_llms(self.agent)
            self._state.agent = self.agent
            self.llm_registry.remove(ASK_AGENT_LLM_USAGE_ID)

    def _add_model_router_route_llm(
        self,
        route_name: str,
        llm: LLM,
        *,
        base_route_name: str = "default",
    ) -> ModelRouterStatus:
        self._reject_llm_switch_on_acp()
        if llm.usage_id == "default" and route_name != "default":
            llm = llm.model_copy(update={"usage_id": route_name})
        llm = create_subscription_llm_from_config(llm) if type(llm) is LLM else llm

        current_llm = self.agent.llm
        if isinstance(current_llm, RouterLLM):
            updated_llm = current_llm.with_route(route_name, llm)
        else:
            router = RouterLLM(llms_for_routing={base_route_name: current_llm})
            updated_llm = router.with_route(route_name, llm)
        self._replace_agent_llm(updated_llm)
        return updated_llm.status()

    def add_model_router_route(
        self,
        profile_name: str,
        *,
        route_name: str | None = None,
        base_route_name: str = "default",
    ) -> ModelRouterStatus:
        """Add a saved LLM profile as a model-router route."""
        resolved_route_name = route_name or profile_name
        usage_id = f"profile:{profile_name}"
        try:
            llm = self.llm_registry.get(usage_id)
        except KeyError:
            loaded = self._profile_store.load(profile_name, cipher=self._cipher)
            llm = loaded.model_copy(update={"usage_id": usage_id})
        return self._add_model_router_route_llm(
            resolved_route_name,
            llm,
            base_route_name=base_route_name,
        )

    def update_model_router_selection(self, selection: ModelRouterSelection) -> None:
        """Update route selection for a RouterLLM-backed conversation."""
        self._reject_llm_switch_on_acp()
        if not isinstance(self.agent.llm, RouterLLM):
            raise ValueError("Current agent LLM is not a RouterLLM.")
        self._replace_agent_llm(self.agent.llm.with_selection(selection))

    def switch_routed_llm(self, route_name: str) -> None:
        """Switch a RouterLLM-backed conversation to a manual route."""
        self.update_model_router_selection(
            ModelRouterSelection(mode="manual", manual_route_name=route_name)
        )

    def resume_auto_llm_routing(self) -> None:
        """Return a RouterLLM-backed conversation to automatic routing."""
        self.update_model_router_selection(ModelRouterSelection(mode="auto"))

    def switch_llm(self, llm: LLM) -> None:
        """Swap the agent's LLM to the given object.

        The caller owns ``llm.usage_id``; it is the registry key. If an
        entry with that key already exists and has the same config, the
        cached LLM is reused. If its config differs (e.g. ``default``, which
        agent initialization registers, posted with another model), the
        passed ``llm`` replaces the entry. Usage keeps accumulating in the
        session the registry holds for that ``usage_id``.

        Args:
            llm: LLM to install on the agent.

        Raises:
            ValueError: If the conversation's agent is an :class:`ACPAgent`.
        """
        self._reject_llm_switch_on_acp()
        usage_id = llm.usage_id
        try:
            registered = self.llm_registry.get(usage_id)
        except KeyError:
            registered = None
        if registered is not None and _same_llm_config(registered, llm):
            new_llm = registered
        else:
            new_llm = create_subscription_llm_from_config(llm)
            if registered is not None:
                self.llm_registry.remove(usage_id)
            self.llm_registry.add(new_llm)
        self._replace_agent_llm(new_llm)

    def switch_profile(self, profile_name: str) -> None:
        """Switch the agent's LLM to a profile loaded from disk.

        Loads the profile from :class:`LLMProfileStore` (cached in the
        registry under ``profile:{profile_name}`` after first load) and
        delegates the swap to :meth:`switch_llm`.

        Args:
            profile_name: Name of a profile previously saved via LLMProfileStore.

        Raises:
            FileNotFoundError: If the profile does not exist.
            ValueError: If the profile is corrupted or invalid, or the
                conversation's agent is an :class:`ACPAgent`.
        """
        self._reject_llm_switch_on_acp()
        usage_id = f"profile:{profile_name}"
        try:
            cached = self.llm_registry.get(usage_id)
        except KeyError:
            loaded = self._profile_store.load(profile_name, cipher=self._cipher)
            cached = loaded.model_copy(update={"usage_id": usage_id})
        self.switch_llm(cached)

    def get_or_create_profile_llm(self, profile_name: str, usage_id: str) -> LLM:
        """Return a saved profile LLM registered for this conversation.

        Unlike :meth:`switch_profile`, this does not replace the active agent
        model. It is intended for auxiliary one-off model calls from tools while
        still routing token and cost accounting through ``llm_registry`` and
        ``ConversationStats``.
        """
        try:
            return self.llm_registry.get(usage_id)
        except KeyError:
            loaded = self._profile_store.load(profile_name, cipher=self._cipher)
            llm = loaded.model_copy(update={"usage_id": usage_id})
            llm = create_subscription_llm_from_config(llm)
            self.llm_registry.add(llm)
            return llm

    def switch_acp_model(self, model: str) -> None:
        """Switch the model on an ACP conversation.

        Unlike :meth:`switch_llm`, which swaps OpenHands' own LLM object, this
        targets the model the ACP subprocess runs. ``switch_llm`` would not
        affect an ACP conversation, since the subprocess owns its own model.

        Behaves differently depending on whether a live session exists yet:

        * **Live session** (after the first ``run()``): issues a protocol-level
          ``session/set_model`` call so the new model applies to subsequent
          turns of the *same* session, preserving conversation context.
        * **No live session yet** (created but not yet run): there is nothing to
          switch live, so the new value is only persisted. Session creation on
          the first ``run()`` then honors it — ``_maybe_set_session_model``
          issues a one-shot ``set_session_model`` for every built-in provider
          (codex, gemini, and claude-code) — so the first turn runs on the
          switched model rather than silently using the construction-time one.

        Args:
            model: Provider-specific model id to switch to.

        Raises:
            ValueError: If the conversation's agent is not an :class:`ACPAgent`,
                if ``model`` is empty or whitespace-only (live or not), or
                (for a live switch) the provider does not support runtime
                model switching, or the ACP server rejects the switch.
            TimeoutError: If a live switch's ``session/set_model`` round-trip
                exceeds ``acp_prompt_timeout`` seconds.
        """
        if not isinstance(self.agent, ACPAgent):
            raise ValueError(
                "switch_acp_model is only supported for ACP conversations."
            )
        # Check here, not only in set_acp_model: the pre-run path below skips
        # that call and would persist a blank model unchecked.
        if not model or not model.strip():
            raise ValueError("model must be a non-empty string")
        with self._state:
            # With a live session, perform the protocol switch first; if it
            # fails we leave the persisted state untouched. Without one (pre
            # first run()), there is nothing to switch live — skip the call and
            # just persist; session creation applies the value (see docstring).
            live = self.agent.has_live_acp_session
            if live:
                self.agent.set_acp_model(model)
            new_agent = self._replace_acp_agent({"acp_model": model}, live=live)
            # Keep the persisted hints in sync with the switch. The live agent's
            # PrivateAttrs already reflect it and win on warm reads, but cold
            # list reads after a process restart fall back to ``agent_state`` —
            # which would otherwise still name the pre-switch model until the
            # next resume. Write unconditionally: a successful switch is
            # authoritative even for an older/custom server that reported no
            # ``models`` at init (so the key may not exist yet). A model switch
            # can also change which efforts the session offers.
            hints: dict[str, object] = {
                "acp_current_model_id": new_agent.current_model_id if live else model
            }
            if live:
                hints["acp_current_effort"] = new_agent.current_effort
                hints["acp_available_efforts"] = [
                    option.model_dump() for option in new_agent.available_efforts
                ]
            self._state.agent_state = {**self._state.agent_state, **hints}

    def switch_acp_effort(self, effort: str) -> None:
        """Switch the reasoning effort of an ACP conversation.

        Mirrors :meth:`switch_acp_model`: with a live session the effort applies
        to subsequent turns of the same session; before the first ``run()`` it
        is only persisted, and session creation applies it.

        Raises:
            ValueError: If the conversation's agent is not an :class:`ACPAgent`,
                if ``effort`` is empty, or (for a live switch) the current model
                does not offer it or the ACP server rejects it.
            TimeoutError: If a live switch exceeds ``acp_prompt_timeout`` seconds.
        """
        if not isinstance(self.agent, ACPAgent):
            raise ValueError(
                "switch_acp_effort is only supported for ACP conversations."
            )
        if not effort or not effort.strip():
            raise ValueError("effort must be a non-empty string")
        with self._state:
            live = self.agent.has_live_acp_session
            if live:
                self.agent.set_acp_effort(effort)
            new_agent = self._replace_acp_agent({"acp_effort": effort}, live=live)
            self._state.agent_state = {
                **self._state.agent_state,
                "acp_current_effort": new_agent.current_effort if live else effort,
            }

    def _replace_acp_agent(self, update: dict[str, object], *, live: bool) -> ACPAgent:
        """Persist a switched ACP field by swapping in an agent copy.

        The ACP fields are frozen, so we replace the agent with a copy carrying
        the new value. This matters on two counts an in-place mutation missed:
          1. A fresh object identity makes the autosave path actually write
             base_state.json (re-assigning the same object is a no-op because
             old == new).
          2. model_post_init / _start_acp_server derive the sentinel model and
             the resumed session settings from these fields on reload, so they
             must hold the switched value, not the construction-time one.

        model_copy is shallow, so a live copy shares the ACP runtime
        (_conn/_executor/_process) with the old agent. Disarm the old agent's
        finalizer before dropping it: otherwise ACPAgent.__del__ -> close() on
        the discarded agent would tear down the session the copy now owns,
        leaving the next turn pointing at a dead connection. Pre-session there
        is no runtime to hand off, so release_runtime is unnecessary (the
        discarded agent's close() is already a no-op).
        """
        old_agent = self.agent
        assert isinstance(old_agent, ACPAgent)
        new_agent = old_agent.model_copy(update=update)
        if live:
            new_agent._register_atexit_cleanup(replace=True)
            new_agent._bind_file_credential_masking()
            old_agent.release_runtime()
        # ``self.agent`` is the live reference used by subsequent ``step()``
        # calls; ``self._state.agent`` is what the autosave path serializes to
        # base_state.json. Update both so they agree on the switched value.
        self.agent = new_agent
        self._state.agent = new_agent
        return new_agent

    @observe(name="conversation.send_message")
    def send_message(self, message: str | Message, sender: str | None = None) -> None:
        """Send a message to the agent.

        Args:
            message: Either a string (which will be converted to a user message)
                    or a Message object
            sender: Optional identifier of the sender. Can be used to track
                   message origin in multi-agent scenarios. For example, when
                   one agent delegates to another, the sender can be set to
                   identify which agent is sending the message.
        """
        # ACPAgent startup can take much longer than a normal send_message()
        # round-trip because it launches and initializes a subprocess-backed
        # session. Defer that work to run() so enqueueing the user message
        # remains fast for remote callers.
        if self._should_initialize_agent_on_send_message():
            self._ensure_agent_ready()

        if isinstance(message, str):
            message = Message(role="user", content=[TextContent(text=message)])

        assert message.role == "user", (
            "Only user messages are allowed to be sent to the agent."
        )
        with self._state:
            if self._state.execution_status in (
                ConversationExecutionStatus.FINISHED,
                ConversationExecutionStatus.STUCK,
            ):
                self._state.transition(
                    ConversationExecutionStatus.IDLE,
                    "new user message after the run ended",
                )  # new message resets terminal states

            activated_skill_names: list[str] = []
            extended_content: list[TextContent] = []

            # Handle per-turn user message (i.e., knowledge agent trigger)
            if self.agent.agent_context:
                ctx = self.agent.agent_context.get_user_message_suffix(
                    user_message=message,
                    # We skip skills that were already activated
                    skip_skill_names=self._state.activated_knowledge_skills,
                )
                # TODO(calvin): we need to update
                # self._state.activated_knowledge_skills
                # so condenser can work
                if ctx:
                    content, activated_skill_names = ctx
                    logger.debug(
                        f"Got augmented user message content: {content}, "
                        f"activated skills: {activated_skill_names}"
                    )
                    extended_content.append(content)
                    self._state.activated_knowledge_skills.extend(activated_skill_names)

            user_msg_event = MessageEvent(
                source="user",
                llm_message=message,
                activated_skills=activated_skill_names,
                extended_content=extended_content,
                sender=sender,
            )
            self._on_event(user_msg_event)

    def react(
        self,
        emoji: str,
        target_event_id: EventID | None = None,
        *,
        removed: bool = False,
    ) -> ReactionEvent:
        """Record the user's emoji reaction on a message, or remove it.

        Without ``target_event_id`` it reacts to the agent's latest message.
        The agent reacts through the ``react``/``unreact`` tools instead.
        A reaction does not wake the agent; it sees it on its next turn, with
        the end of the message's text. While tool calls wait for their results
        (a pending confirmation, a pause) the reaction is held back, and joins
        the events once every call is answered.

        Returns:
            The reaction as stored, with its ``parent_id``. A reaction held back
            has no ``parent_id`` yet: it gets one when it joins the events.

        Raises:
            ValueError: The emoji is not allowed, or there is no such message.
        """
        checked = check_reaction_emoji(emoji)
        with self._state:
            # The user may react to a message the agent no longer sees, so
            # this walks the active branch back from the end, only as far as
            # the message (or the agent's latest one), never the whole log.
            target = find_reaction_target(
                self._state.walk_back(until=target_event_id),
                target_event_id,
                source="user",
            )
            ending, clipped = reaction_target_text(
                message_text(self._state.walk_back(until=target.id), target)
            )
            event = ReactionEvent(
                source="user",
                target_event_id=target.id,
                emoji=checked,
                removed=removed,
                target_text_ending=ending,
                target_text_clipped=clipped,
            )
            if self._state.waiting_actions():
                self._pending_reactions.append(event)
            else:
                # Stamp here, as the log will, so the caller gets the event as
                # stored rather than the unstamped original.
                event = cast(ReactionEvent, self._state._stamp_parent_id(event))
                self._on_event(event)
        return event

    def answer_ask(
        self,
        ask_id: EventID,
        option_index: int | None = None,
        text: str | None = None,
    ) -> tuple[AskUserAnswerEvent, Message]:
        """Record the user's answer to the agent's pending ``ask_user`` question.

        Saves an :class:`AskUserAnswerEvent` (what a client shows on the card)
        and returns it with the message that carries the answer to the agent.
        The caller sends that message (``send_message``) and runs the agent;
        that message is what closes the question, so until it is saved the
        question stays pending and an answer can be sent again. Writing in
        the chat instead needs none of this: any message of the user's closes
        the question.

        Raises:
            ValueError: ``ask_id`` is not the pending question, the option does
                not exist, or the answer has neither an option nor text.
        """
        with self._state:
            pending = find_pending_ask_back(self._state.walk_back())
            if pending is None or pending.ask_id != ask_id:
                raise ValueError("That question is not waiting for an answer.")
            if option_index is not None and not (
                0 <= option_index < len(pending.option_labels)
            ):
                raise ValueError(
                    f"The question has {len(pending.option_labels)} options; "
                    f"there is no option {option_index}."
                )
            words = (text or "").strip() or None
            event = AskUserAnswerEvent(
                ask_id=ask_id,
                option_index=option_index,
                option_label=(
                    None
                    if option_index is None
                    else pending.option_labels[option_index]
                ),
                text=words,
            )
            event = cast(AskUserAnswerEvent, self._state._stamp_parent_id(event))
            self._on_event(event)
        message = Message(
            role="user",
            content=[
                TextContent(text=answer_message_text(pending, option_index, words))
            ],
        )
        return event, message

    def _on_event_with_state_lock(self, event: Event) -> None:
        """Emit an event while holding the conversation state lock."""
        with self._state:
            self._on_event(event)

    @contextlib.asynccontextmanager
    async def _released_state_lock_during_io(self):
        """Release the run loop's state lock across an awaited LLM network call.

        ``arun()`` holds the state lock across the whole step; releasing it for
        just the network wait keeps ``send_message()`` and state snapshots
        responsive. No-op unless this thread holds the lock, so direct ``astep``
        calls are unaffected. Deadlock-safe: ``arun`` is the only holder across
        an ``await``; every other holder takes it only briefly.

        The state's deferred-save depth is released with the lock, so a change
        made by another thread meanwhile (e.g. ``pause()``) is written to
        ``base_state.json`` at once instead of at the end of the step.
        """
        state = self._state
        lock = state._lock
        if not lock.owned():
            yield
            return
        held_flag = self._step_holds_state_lock
        # Only changed under the lock, so stash it here and restore it below.
        save_depth = state._save_depth
        state._save_depth = 0
        depth = lock.release_all()
        # Keep the flag honest while released so a concurrent switch_llm (on the
        # event-loop thread) takes the now-free lock instead of racing mutators.
        self._step_holds_state_lock = False
        try:
            yield
        finally:
            lock.reacquire(depth)
            state._save_depth = save_depth
            self._step_holds_state_lock = held_flag

    @observe(name="conversation.run")
    def run(self) -> None:
        """Runs the conversation until the agent finishes.

        In confirmation mode:
        - First call: creates actions but doesn't execute them, stops and waits
        - Second call: executes pending actions (implicit confirmation)

        In normal mode:
        - Creates and executes actions immediately

        Can be paused between steps

        Reaching the iteration limit or getting stuck does not raise: the run
        returns with ``state.execution_status`` set to ``ERROR`` or ``STUCK``.
        ``RemoteConversation.run()`` raises ``ConversationRunError`` instead.

        Raises:
            ConversationRunError: If an error is raised during the run, such
                as an LLM error.
        """
        with llm_call_context_scope(self._llm_call_context):
            self._run()

    def _run_approved(self, request_id: str) -> None:
        """Run for the ``ExplicitConfirm`` approval ``request_id`` only.

        Starts, and takes its first step, only while that approval still
        authorizes exactly the waiting calls (see :meth:`_admit_explicit_step`);
        otherwise it returns without doing any work.
        """
        with llm_call_context_scope(self._llm_call_context):
            self._run(approved_request_id=request_id)

    def _run(self, approved_request_id: str | None = None) -> None:
        """Implement :meth:`run` inside the active LLM context scope."""
        pause_requests_at_call = self._pause_requests
        # Ensure agent is fully initialized (loads plugins and initializes agent)
        self._ensure_agent_ready()
        self._wait_for_late_mcp_tools()
        self._cancel_token = CancellationToken()

        with self._state:
            started = (
                approved_request_id is None
                or self._approval_dispatchable(approved_request_id)
            ) and self._start_running(pause_requests_at_call)

        iteration = 0
        _run_start_event_count = len(self._state.events)
        try:
            while True:
                logger.debug(f"Conversation run iteration {iteration}")
                with self._state:
                    # Pause attempts to acquire the state lock
                    # Before value can be modified step can be taken
                    # Ensure step conditions are checked when lock is already acquired
                    if not started or self._state.execution_status in [
                        ConversationExecutionStatus.PAUSED,
                        ConversationExecutionStatus.STUCK,
                    ]:
                        break

                    # Handle stop hooks on FINISHED
                    if (
                        self._state.execution_status
                        == ConversationExecutionStatus.FINISHED
                    ):
                        if find_pending_ask_back(self._state.walk_back()) is not None:
                            break
                        if self._hook_processor is not None:
                            should_stop, feedback = self._hook_processor.run_stop(
                                reason="agent_finished"
                            )
                            if not should_stop:
                                logger.info("Stop hook denied agent stopping")
                                if feedback:
                                    prefixed = (
                                        f"{ACP_STOP_HOOK_FEEDBACK_PREFIX} {feedback}"
                                    )
                                    feedback_msg = MessageEvent(
                                        source="environment",
                                        llm_message=Message(
                                            role="user",
                                            content=[TextContent(text=prefixed)],
                                        ),
                                    )
                                    self._on_event(feedback_msg)
                                self._state.transition(
                                    ConversationExecutionStatus.RUNNING,
                                    "stop hook denied stopping",
                                )
                                continue
                        # No hooks or hooks allowed stopping
                        break

                    # Check for stuck patterns if enabled
                    if self._check_stuck_or_nudge():
                        continue

                    if (
                        self._state.explicit_confirmation
                        and not self._admit_explicit_step(approved_request_id)
                    ):
                        break
                    approved_request_id = None

                    # clear the flag before calling agent.step() (user approved)
                    if (
                        self._state.execution_status
                        == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
                    ):
                        self._state.transition(
                            ConversationExecutionStatus.RUNNING,
                            "pending actions confirmed",
                        )

                    # Mark the step as holding the state lock so state-mutating
                    # tools (e.g. switch_llm) running on worker threads skip
                    # re-acquiring it instead of deadlocking (#3485).
                    self._step_holds_state_lock = True
                    try:
                        self.agent.step(
                            self, on_event=self._on_event, on_token=self._on_token
                        )
                    finally:
                        self._step_holds_state_lock = False
                    iteration += 1

                    # A step that ends in ERROR without raising (an ACP prompt
                    # that went idle past acp_prompt_timeout) ends the run, as
                    # in arun(). Looping would send the same prompt again until
                    # stuck detection or max_iteration_per_run (#6645).
                    if (
                        self._state.execution_status
                        == ConversationExecutionStatus.ERROR
                    ):
                        break

                    # Check for non-finished terminal conditions
                    # Note: We intentionally do NOT check for FINISHED status here.
                    # This allows concurrent user messages to be processed:
                    # 1. Agent finishes and sets status to FINISHED
                    # 2. User sends message concurrently via send_message()
                    # 3. send_message() waits for FIFO lock, then sets status to IDLE
                    # 4. Run loop continues to next iteration and processes the message
                    # 5. Without this design, concurrent messages would be lost
                    if (
                        self.state.execution_status
                        == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
                    ):
                        if self._state.explicit_confirmation:
                            self._admit_explicit_step()
                        break

                    budget_detail = self._budget_exceeded_detail()
                    if budget_detail and (
                        self._state.execution_status
                        != ConversationExecutionStatus.FINISHED
                    ):
                        self._emit_run_limit_error("MaxBudgetReached", budget_detail)
                        break

                    if iteration >= self.max_iteration_per_run:
                        # If the agent finished on this final iteration,
                        # preserve the FINISHED status rather than
                        # overwriting it with ERROR.
                        if (
                            self._state.execution_status
                            == ConversationExecutionStatus.FINISHED
                        ):
                            break
                        error_msg = (
                            f"Agent reached maximum iterations limit "
                            f"({self.max_iteration_per_run})."
                        )
                        logger.error(error_msg)
                        self._state.transition(
                            ConversationExecutionStatus.ERROR,
                            "maximum iterations reached",
                        )
                        self._on_event(
                            ConversationErrorEvent(
                                source="environment",
                                code="MaxIterationsReached",
                                detail=error_msg,
                            )
                        )
                        break
        except LLMAuthenticationError as e:
            with self._state:
                self._state.transition(
                    ConversationExecutionStatus.ERROR, "LLM authentication failed"
                )
                self._on_event(
                    ConversationErrorEvent(
                        source="environment",
                        code="LLMAuthenticationError",
                        detail=(
                            "Your LLM API key appears to be invalid or has expired."
                        ),
                    )
                )
            raise ConversationRunError(
                self._state.id, e, persistence_dir=self._state.persistence_dir
            ) from e
        except Exception as e:
            with self._state:
                self._state.transition(
                    ConversationExecutionStatus.ERROR,
                    f"run failed with {type(e).__name__}",
                )

                # Add an error event — unless the agent already surfaced a typed,
                # detailed one for this failure (e.g. ACPAgent._emit_turn_error),
                # which a generic str(e) duplicate would otherwise clobber.
                if not _agent_already_surfaced_error(
                    self._state.events, _run_start_event_count
                ):
                    self._on_event(
                        ConversationErrorEvent(
                            source="environment",
                            code=e.__class__.__name__,
                            detail=str(e),
                        )
                    )

            # Re-raise with conversation id and persistence dir for better UX
            raise ConversationRunError(
                self._state.id,
                e,
                persistence_dir=self._state.persistence_dir,
                conversation_error=_latest_conversation_error(
                    self._state.events, _run_start_event_count
                ),
            ) from e
        finally:
            self._cancel_token = None

    @observe(name="conversation.arun")
    async def arun(self) -> None:
        """Async variant of :meth:`run`.

        Uses ``agent.astep()`` for non-blocking LLM I/O while keeping the
        same control-flow semantics (confirmation mode, stuck detection,
        stop hooks, iteration cap).

        The running task is tracked in ``_arun_task`` so that
        :meth:`interrupt` can cancel it mid-LLM-call.  On
        ``CancelledError`` the conversation transitions to ``PAUSED``
        and emits an :class:`InterruptEvent`.

        A fresh :class:`CancellationToken` is created per run so that
        ``interrupt()`` can signal in-flight tool calls to abort.  After
        ``CancelledError`` any ``ActionEvent`` without a matching
        observation is patched with a synthetic ``AgentErrorEvent`` so
        the LLM conversation history stays consistent.
        """
        with llm_call_context_scope(self._llm_call_context):
            await self._arun()

    async def _arun_approved(self, request_id: str) -> None:
        """Async variant of :meth:`_run_approved`."""
        with llm_call_context_scope(self._llm_call_context):
            await self._arun(approved_request_id=request_id)

    async def _arun(self, approved_request_id: str | None = None) -> None:
        """Implement :meth:`arun` inside the active LLM context scope."""
        self._arun_task = asyncio.current_task()
        self._cancel_token = CancellationToken()
        pause_requests_at_call = self._pause_requests
        # Off-load lazy init to a worker thread: init_state may block the loop
        # (an ACP agent resolves credentials via a synchronous LookupSecret
        # httpx.get). When the agent-server runs arun() on its event loop and
        # that lookup points back at the same single-process server, doing it
        # inline freezes the loop so the lookup can never be served — a
        # self-deadlock that ReadTimeouts after 30s (agent-canvas#1072).
        # _ensure_agent_ready is thread-safe and already runs off-loop in run().
        try:
            await asyncio.to_thread(self._ensure_agent_ready)
            await asyncio.to_thread(self._wait_for_late_mcp_tools)
        except asyncio.CancelledError:
            # interrupt() landed while the agent was starting (or waiting for
            # late MCP servers), before the run loop's handler below is in
            # place. Stop like that handler does (not re-raised); no action is
            # in flight yet. The worker thread finishes the startup on its own
            # and holds the state lock meanwhile, so wait for the lock off the
            # loop too.
            logger.info("arun() interrupted while the agent was starting")
            self._arun_task = None
            await asyncio.to_thread(self._pause_interrupted_startup)
            return

        with self._state:
            if isinstance(self.agent, ACPAgent) and self._state.execution_status in (
                ConversationExecutionStatus.FINISHED,
                ConversationExecutionStatus.IDLE,
            ):
                updated_agent_state = dict(self._state.agent_state)
                inflight_prompt_user_message_id = updated_agent_state.get(
                    ACP_INFLIGHT_PROMPT_USER_MESSAGE_ID
                )
                if inflight_prompt_user_message_id is not None:
                    updated_agent_state[ACP_LAST_PROMPT_USER_MESSAGE_ID] = (
                        inflight_prompt_user_message_id
                    )
                    updated_agent_state.pop(ACP_INFLIGHT_PROMPT_USER_MESSAGE_ID, None)
                    self._state.agent_state = updated_agent_state

            started = (
                approved_request_id is None
                or self._approval_dispatchable(approved_request_id)
            ) and self._start_running(pause_requests_at_call)
            last_acp_prompt_user_message_id = self._state.agent_state.get(
                ACP_LAST_PROMPT_USER_MESSAGE_ID
            )

        iteration = 0
        _run_start_event_count = len(self._state.events)
        try:
            while True:
                logger.debug(f"Conversation arun iteration {iteration}")
                acp_step_user_message_id: str | None = None
                acp_step_user_message: MessageEvent | None = None
                with self._state:
                    if not started or self._state.execution_status in [
                        ConversationExecutionStatus.PAUSED,
                        ConversationExecutionStatus.STUCK,
                    ]:
                        break

                    if (
                        self._state.execution_status
                        == ConversationExecutionStatus.FINISHED
                    ):
                        if find_pending_ask_back(self._state.walk_back()) is not None:
                            break
                        if self._hook_processor is not None:
                            should_stop, feedback = self._hook_processor.run_stop(
                                reason="agent_finished"
                            )
                            if not should_stop:
                                logger.info("Stop hook denied agent stopping")
                                if feedback:
                                    prefixed = (
                                        f"{ACP_STOP_HOOK_FEEDBACK_PREFIX} {feedback}"
                                    )
                                    feedback_msg = MessageEvent(
                                        source="environment",
                                        llm_message=Message(
                                            role="user",
                                            content=[TextContent(text=prefixed)],
                                        ),
                                    )
                                    self._on_event(feedback_msg)
                                self._state.transition(
                                    ConversationExecutionStatus.RUNNING,
                                    "stop hook denied stopping",
                                )
                                continue
                        break

                    if self._check_stuck_or_nudge():
                        continue

                    if (
                        self._state.explicit_confirmation
                        and not self._admit_explicit_step(approved_request_id)
                    ):
                        break
                    approved_request_id = None

                    if (
                        self._state.execution_status
                        == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
                    ):
                        self._state.transition(
                            ConversationExecutionStatus.RUNNING,
                            "pending actions confirmed",
                        )

                    if isinstance(self.agent, ACPAgent):
                        # Re-scan prompt messages under the lock each time we need
                        # the latest tail; the list is usually tiny, and correctness
                        # is more important than caching stale prompt snapshots.

                        acp_prompt_messages = [
                            event
                            for event in self._state.active_branch()
                            if _is_acp_prompt_message(event)
                        ]
                        if last_acp_prompt_user_message_id is None:
                            acp_step_user_message = (
                                acp_prompt_messages[0] if acp_prompt_messages else None
                            )
                        else:
                            last_prompt_index = next(
                                (
                                    index
                                    for index, event in enumerate(acp_prompt_messages)
                                    if event.id == last_acp_prompt_user_message_id
                                ),
                                None,
                            )
                            if last_prompt_index is None:
                                logger.info(
                                    "ACP prompt cursor %s no longer exists; "
                                    "restarting from first available prompt",
                                    last_acp_prompt_user_message_id,
                                )
                                acp_step_user_message = (
                                    acp_prompt_messages[0]
                                    if acp_prompt_messages
                                    else None
                                )
                            else:
                                acp_step_user_message = (
                                    acp_prompt_messages[last_prompt_index + 1]
                                    if last_prompt_index + 1 < len(acp_prompt_messages)
                                    else None
                                )
                        acp_step_user_message_id = (
                            acp_step_user_message.id
                            if acp_step_user_message is not None
                            else None
                        )
                    else:
                        # The state lock is held across this await. Mutations
                        # performed inside astep() (including native async
                        # Agent.astep / ACPAgent.astep that mutate on the
                        # event-loop thread) are intentional and part of this
                        # critical section. The invariant is only that no
                        # *unrelated* state mutator may run concurrently while
                        # the lock is held: because FIFOLock is thread- (not
                        # task-) reentrant, any unrelated state-mutating
                        # coroutine awaited on this event-loop thread would
                        # silently re-enter the lock and corrupt history. Such
                        # unrelated mutators must be dispatched via
                        # run_in_executor onto a worker thread.
                        # Mark the step as holding the state lock so
                        # state-mutating tools (e.g. switch_llm) running on
                        # worker threads skip re-acquiring it instead of
                        # deadlocking while this await holds it (#3485).
                        self._step_holds_state_lock = True
                        last_user_message_id = self._state.last_user_message_id
                        try:
                            await self.agent.astep(
                                self,
                                on_event=self._on_event,
                                on_token=self._on_token,
                            )
                        finally:
                            self._step_holds_state_lock = False
                        iteration += 1

                        # astep releases the state lock for the LLM call, so a
                        # message can land mid-step with status still RUNNING and
                        # go unrecorded; without this rescan the loop would break
                        # (or hang behind a stale pending confirmation) with it
                        # unread (agent-canvas#1900). Mirrors the ACP branch's
                        # rescan below. step_finished is captured before this
                        # rescan can flip status back to RUNNING, so the budget
                        # carve-out below still sees the step's real outcome.
                        step_finished = (
                            self._state.execution_status
                            == ConversationExecutionStatus.FINISHED
                        )
                        step_awaiting_confirmation = (
                            self._state.execution_status
                            == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
                        )
                        new_message_arrived = (
                            self._state.last_user_message_id != last_user_message_id
                        )
                        if new_message_arrived and (
                            step_finished or step_awaiting_confirmation
                        ):
                            if step_awaiting_confirmation:
                                # Reject up front, regardless of whether we
                                # continue running or go IDLE below: astep()
                                # executes any pending action it finds as an
                                # implicit confirmation, so leaving it
                                # unmatched would let it run on the very next
                                # call, silently overriding the new message.
                                logger.info(
                                    "User message arrived while awaiting "
                                    "confirmation; rejecting the pending action"
                                )
                                self._supersede_waiting_actions(
                                    "Superseded by a new user message"
                                )
                            if iteration >= self.max_iteration_per_run:
                                logger.info(
                                    "User message arrived during final iteration; "
                                    "leaving conversation idle for a follow-up run"
                                )
                                self._state.transition(
                                    ConversationExecutionStatus.IDLE,
                                    "user message arrived on the final iteration",
                                )
                                break
                            if not step_awaiting_confirmation:
                                logger.info(
                                    "User message arrived during step; continuing run"
                                )
                            self._state.transition(
                                ConversationExecutionStatus.RUNNING,
                                "user message arrived during the step",
                            )

                        if (
                            self.state.execution_status
                            == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
                        ):
                            if self._state.explicit_confirmation:
                                self._admit_explicit_step()
                            break

                        budget_detail = self._budget_exceeded_detail()
                        if budget_detail and not step_finished:
                            self._emit_run_limit_error(
                                "MaxBudgetReached", budget_detail
                            )
                            break

                        if iteration >= self.max_iteration_per_run:
                            if (
                                self._state.execution_status
                                == ConversationExecutionStatus.FINISHED
                            ):
                                break
                            error_msg = (
                                f"Agent reached maximum iterations limit "
                                f"({self.max_iteration_per_run})."
                            )
                            logger.error(error_msg)
                            self._state.transition(
                                ConversationExecutionStatus.ERROR,
                                "maximum iterations reached",
                            )
                            self._on_event(
                                ConversationErrorEvent(
                                    source="environment",
                                    code="MaxIterationsReached",
                                    detail=error_msg,
                                )
                            )
                            break

                        continue

                # ACP prompt round-trips can run for minutes. Keep the state
                # lock free while awaiting them so incoming user messages can
                # be persisted immediately; event callbacks take the lock only
                # for each individual mutation.
                if acp_step_user_message is None:
                    with self._state:
                        latest_acp_prompt_message_id = (
                            self._latest_acp_prompt_message_id()
                        )
                        acp_prompt_message_changed = (
                            latest_acp_prompt_message_id is not None
                            and latest_acp_prompt_message_id
                            != last_acp_prompt_user_message_id
                        )
                        if acp_prompt_message_changed:
                            if iteration >= self.max_iteration_per_run:
                                logger.info(
                                    "User message arrived before ACP finish; "
                                    "leaving conversation idle for a follow-up run"
                                )
                                self._state.transition(
                                    ConversationExecutionStatus.IDLE,
                                    "user message arrived on the final iteration",
                                )
                                break
                            logger.info(
                                "User message arrived before ACP finish; continuing run"
                            )
                            self._state.transition(
                                ConversationExecutionStatus.RUNNING,
                                "user message arrived during the step",
                            )
                            continue
                        self._state.transition(
                            ConversationExecutionStatus.FINISHED,
                            "no ACP prompt left to send",
                        )
                    break

                acp_step_start_event_count = 0
                with self._state:
                    if self._state.execution_status in (
                        ConversationExecutionStatus.PAUSED,
                        ConversationExecutionStatus.STUCK,
                    ):
                        break
                    acp_step_start_event_count = len(self._state.events)
                    if acp_step_user_message_id is not None:
                        self._state.agent_state = {
                            **self._state.agent_state,
                            ACP_INFLIGHT_PROMPT_USER_MESSAGE_ID: (
                                acp_step_user_message_id
                            ),
                        }

                await self.agent.astep(
                    self,
                    on_event=self._on_event_with_state_lock,
                    on_token=self._on_token,
                    prompt_message=acp_step_user_message,
                )
                with self._state:
                    iteration += 1
                    pause_requested_during_acp_step = any(
                        isinstance(event, PauseEvent)
                        for event in self._state.events[acp_step_start_event_count:]
                    )
                    updated_agent_state = dict(self._state.agent_state)
                    if (
                        updated_agent_state.get(ACP_INFLIGHT_PROMPT_USER_MESSAGE_ID)
                        == acp_step_user_message_id
                    ):
                        updated_agent_state.pop(
                            ACP_INFLIGHT_PROMPT_USER_MESSAGE_ID, None
                        )
                    updated_agent_state.pop(ACP_SUPERSEDE_INFLIGHT_PROMPT, None)
                    if (
                        acp_step_user_message_id is not None
                        and self._state.execution_status
                        not in (
                            ConversationExecutionStatus.ERROR,
                            ConversationExecutionStatus.STUCK,
                            ConversationExecutionStatus.PAUSED,
                        )
                    ):
                        last_acp_prompt_user_message_id = acp_step_user_message_id
                        updated_agent_state[ACP_LAST_PROMPT_USER_MESSAGE_ID] = (
                            acp_step_user_message_id
                        )
                    self._state.agent_state = updated_agent_state

                    if self._state.execution_status in (
                        ConversationExecutionStatus.ERROR,
                        ConversationExecutionStatus.STUCK,
                    ):
                        break
                    if pause_requested_during_acp_step:
                        self._state.transition(
                            ConversationExecutionStatus.PAUSED,
                            "pause requested during the ACP step",
                        )
                        break

                    latest_acp_prompt_message_id = self._latest_acp_prompt_message_id()
                    acp_prompt_message_changed = (
                        latest_acp_prompt_message_id is not None
                        and latest_acp_prompt_message_id
                        != last_acp_prompt_user_message_id
                    )
                    if acp_prompt_message_changed and self._state.execution_status in (
                        ConversationExecutionStatus.FINISHED,
                        ConversationExecutionStatus.IDLE,
                    ):
                        if iteration >= self.max_iteration_per_run:
                            logger.info(
                                "User message arrived during final ACP iteration; "
                                "leaving conversation idle for a follow-up run"
                            )
                            self._state.transition(
                                ConversationExecutionStatus.IDLE,
                                "user message arrived on the final iteration",
                            )
                            break
                        logger.info(
                            "User message arrived during ACP step; continuing run"
                        )
                        self._state.transition(
                            ConversationExecutionStatus.RUNNING,
                            "user message arrived during the step",
                        )

                    if (
                        self.state.execution_status
                        == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
                    ):
                        break

                    budget_detail = self._budget_exceeded_detail()
                    if budget_detail and (
                        self._state.execution_status
                        != ConversationExecutionStatus.FINISHED
                    ):
                        self._emit_run_limit_error("MaxBudgetReached", budget_detail)
                        break

                    if iteration >= self.max_iteration_per_run:
                        if (
                            self._state.execution_status
                            == ConversationExecutionStatus.FINISHED
                        ):
                            break
                        error_msg = (
                            f"Agent reached maximum iterations limit "
                            f"({self.max_iteration_per_run})."
                        )
                        logger.error(error_msg)
                        self._state.transition(
                            ConversationExecutionStatus.ERROR,
                            "maximum iterations reached",
                        )
                        self._on_event(
                            ConversationErrorEvent(
                                source="environment",
                                code="MaxIterationsReached",
                                detail=error_msg,
                            )
                        )
                        break
        except asyncio.CancelledError:
            # CancelledError is intentionally NOT re-raised.  ``interrupt()``
            # uses ``asyncio.Task.cancel()`` to break out of ``arun()`` and
            # expects the task to terminate cleanly.  Re-raising would
            # propagate the cancellation to EventService/caller which would
            # surface it as an unexpected error.  Instead we transition to
            # PAUSED so the conversation can be resumed later.
            logger.info("arun() interrupted via task cancellation")
            with self._state:
                updated_agent_state = dict(self._state.agent_state)
                inflight_prompt_user_message_id = updated_agent_state.pop(
                    ACP_INFLIGHT_PROMPT_USER_MESSAGE_ID, None
                )
                superseded_by_new_message = bool(
                    updated_agent_state.pop(ACP_SUPERSEDE_INFLIGHT_PROMPT, False)
                )
                completed_cancelled_prompt = (
                    self._state.execution_status == ConversationExecutionStatus.FINISHED
                )
                if (
                    superseded_by_new_message or completed_cancelled_prompt
                ) and inflight_prompt_user_message_id is not None:
                    updated_agent_state[ACP_LAST_PROMPT_USER_MESSAGE_ID] = (
                        inflight_prompt_user_message_id
                    )
                self._state.agent_state = updated_agent_state

                # Emit synthetic error observations for any ActionEvents
                # that were in-flight when the interrupt landed.  Without
                # these the LLM history would contain tool-call requests
                # with no tool-result, which causes provider errors on
                # the next completion call.
                self._emit_orphaned_action_errors()

                self._state.transition(
                    ConversationExecutionStatus.PAUSED, "run interrupted"
                )
                self._on_event(InterruptEvent())
        except LLMAuthenticationError as e:
            with self._state:
                self._state.transition(
                    ConversationExecutionStatus.ERROR, "LLM authentication failed"
                )
                self._on_event(
                    ConversationErrorEvent(
                        source="environment",
                        code="LLMAuthenticationError",
                        detail=(
                            "Your LLM API key appears to be invalid or has expired."
                        ),
                    )
                )
            raise ConversationRunError(
                self._state.id, e, persistence_dir=self._state.persistence_dir
            ) from e
        except Exception as e:
            with self._state:
                updated_agent_state = dict(self._state.agent_state)
                updated_agent_state.pop(ACP_INFLIGHT_PROMPT_USER_MESSAGE_ID, None)
                updated_agent_state.pop(ACP_SUPERSEDE_INFLIGHT_PROMPT, None)
                self._state.agent_state = updated_agent_state
                self._state.transition(
                    ConversationExecutionStatus.ERROR,
                    f"run failed with {type(e).__name__}",
                )
                # Skip the generic event if the agent already surfaced a typed,
                # detailed one for this failure (see _agent_already_surfaced_error).
                if not _agent_already_surfaced_error(
                    self._state.events, _run_start_event_count
                ):
                    self._on_event(
                        ConversationErrorEvent(
                            source="environment",
                            code=e.__class__.__name__,
                            detail=str(e),
                        )
                    )
            raise ConversationRunError(
                self._state.id,
                e,
                persistence_dir=self._state.persistence_dir,
                conversation_error=_latest_conversation_error(
                    self._state.events, _run_start_event_count
                ),
            ) from e
        finally:
            # A cancelled token must stay observable: interrupted tool calls run
            # in worker threads that can outlive arun() and still poll it. A
            # fresh token is created on the next run().
            if self._cancel_token is not None and not self._cancel_token.is_cancelled:
                self._cancel_token = None
            self._arun_task = None

    def set_confirmation_policy(self, policy: ConfirmationPolicyBase) -> None:
        """Set the confirmation policy and store it in conversation state.

        Raises:
            ConfirmationConflict: The conversation uses ``ExplicitConfirm`` and
                ``policy`` differs from it; explicit mode cannot be changed.
            Invalid: ``policy`` is ``ExplicitConfirm`` and the agent does not
                support explicit confirmation.
        """
        with self._state:
            if self._state.explicit_confirmation:
                if policy != self._state.confirmation_policy:
                    raise ConfirmationConflict(
                        "conflict",
                        "Explicit confirmation mode cannot be changed or disabled",
                    )
                return
            if isinstance(policy, ExplicitConfirm):
                require_explicit_confirmation_support(self.agent)
            self._state.confirmation_policy = policy
        logger.info(f"Confirmation policy set to: {policy}")

    @property
    def managed_confirmation(self) -> bool:
        """Whether only decisions this process committed authorize dispatch."""
        return self._managed_confirmation

    @property
    def on_stream(self) -> StreamProgressCallbackType | None:
        """Sink for stream-progress frames, or ``None`` if nothing consumes them.

        Read by the agent rather than passed to ``step``: a new ``step``
        parameter would break every third-party ``AgentBase`` subclass.
        """
        return self._on_stream

    def set_token_callbacks(
        self, token_callbacks: list[ConversationTokenCallbackType] | None
    ) -> None:
        """Replace the token-streaming callbacks after construction.

        On resume the agent is unknown at construction time (it is loaded from
        ``base_state.json``), so a caller may only learn whether the resolved
        agent can emit token deltas afterwards. Use this to enable or disable
        token streaming at that point. Passing ``None`` or an empty list
        disables it.
        """
        self._on_token = (
            BaseConversation.compose_callbacks(token_callbacks)
            if token_callbacks
            else None
        )

    def reject_pending_actions(self, reason: str = "User rejected the action") -> None:
        """Reject all pending actions from the agent.

        This is a non-invasive method to reject actions between run() calls.
        Also clears the agent_waiting_for_confirmation flag.

        Raises:
            ConfirmationConflict: The conversation uses ``ExplicitConfirm``;
                use :meth:`decide_confirmation` with the request id instead.
        """
        if self._state.explicit_confirmation:
            raise ConfirmationConflict(
                "decision_required",
                "Explicit confirmation mode requires decide_confirmation() "
                "with the pending request id",
            )
        pending_actions = ConversationState.get_unmatched_actions(
            self._state.active_branch()
        )

        with self._state:
            # Always clear the agent_waiting_for_confirmation flag
            if (
                self._state.execution_status
                == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
            ):
                self._state.transition(
                    ConversationExecutionStatus.IDLE, "pending actions rejected"
                )

            if not pending_actions:
                logger.warning("No pending actions to reject")
                return

            for action_event in pending_actions:
                # Create rejection observation
                rejection_event = UserRejectObservation(
                    action_id=action_event.id,
                    tool_name=action_event.tool_name,
                    tool_call_id=action_event.tool_call_id,
                    rejection_reason=reason,
                )
                record_tool_result(
                    self,
                    name=extract_action_name(action_event),
                    tool_call_id=action_event.tool_call_id,
                    tool_input=action_event.action,
                    tool_output=rejection_event.to_llm_message(),
                )
                self._on_event(rejection_event)
                logger.info(f"Rejected pending action: {action_event} - {reason}")

    def decide_confirmation(
        self,
        request_id: str,
        approve: bool,
        reason: str | None = None,
        *,
        client_decision_id: uuid.UUID | None = None,
        actions_digest: str | None = None,
    ) -> ConfirmationRecord:
        """Approve or reject the pending explicit-confirmation request.

        The decision is committed to the persisted state before anything is
        published. Repeating the decision for the same request returns the
        committed record. A rejection answers each action with a
        ``UserRejectObservation``; an approval runs nothing by itself, the
        next ``run()`` dispatches exactly the approved actions.

        ``client_decision_id`` is committed in the same write as the first
        accepted decision. A repeated decision returns the record as
        committed: its original id, or none, whatever the retry supplied.

        ``actions_digest`` is the digest a trusted caller attested with the
        decision. When given, and always under managed confirmation, it must
        equal the request's ``actions_digest``, which must still be the
        digest of the exact waiting actions. A request whose actions no
        longer match is re-issued. Under managed confirmation only a decision
        this process committed is ever repeated.

        Raises:
            ConfirmationConflict: Explicit mode is off or the request needs no
                decision (``not_pending``); the request is unknown, superseded,
                no longer bound to the active branch, decided by an earlier
                process under managed confirmation, or attested for other
                actions (``stale``); or it already has the opposite decision
                (``conflict``).
        """
        decision: ConfirmationDecision = "approved" if approve else "rejected"
        with self._state:
            state = self._state
            if not state.explicit_confirmation:
                raise ConfirmationConflict(
                    "not_pending", "Explicit confirmation mode is not enabled"
                )
            record = next(
                (r for r in state.confirmation_records if r.request_id == request_id),
                None,
            )
            if record is None or record.decision == "superseded":
                raise ConfirmationConflict(
                    "stale", "Unknown, expired or superseded confirmation request"
                )
            if self._unproven(record):
                raise ConfirmationConflict(
                    "stale", "Confirmation request was re-issued; decide the new one"
                )
            attested = self._managed_confirmation or actions_digest is not None
            if attested and actions_digest != record.actions_digest:
                if (
                    record.actions_digest is None
                    and record.pending
                    and record == state.current_confirmation
                ):
                    self._reissue_confirmation(record)
                raise ConfirmationConflict(
                    "stale", "Decision was not attested for these actions"
                )
            if record.decision == decision:
                # Reconcile a publication a crash may have cut short; this
                # never changes the record or authorizes another batch.
                self._publish_confirmation_decision(record, reason)
                return record
            if record.decision is not None:
                raise ConfirmationConflict(
                    "conflict", f"Confirmation request was already {record.decision}"
                )
            if not record.requires_confirmation:
                raise ConfirmationConflict(
                    "not_pending", "Confirmation request needs no decision"
                )
            if (
                record.retired
                or record != state.current_confirmation
                or not self._confirmation_is_bound(record)
            ):
                raise ConfirmationConflict(
                    "stale",
                    "Confirmation request no longer matches the pending actions",
                )
            digest = confirmation_actions_digest(self._unanswered_actions(record))
            if attested and digest != record.actions_digest:
                self._reissue_confirmation(record)
                raise ConfirmationConflict(
                    "stale", "Pending actions changed; the request was re-issued"
                )
            record = self._decided(record, decision)
            if client_decision_id is not None:
                record = record.model_copy(
                    update={"client_decision_id": str(client_decision_id)}
                )
            state.commit_confirmation_record(record)
            assert record.decision_id is not None
            self._decided_here[record.decision_id] = digest
            self._publish_confirmation_decision(record, reason)
            if (
                not approve
                and state.execution_status
                == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
            ):
                state.transition(
                    ConversationExecutionStatus.IDLE, "pending actions rejected"
                )
            return record

    def begin_tool_dispatch(
        self, action_events: Sequence[ActionEvent], *, pending: bool
    ) -> None:
        """Persist that a batch is about to run, before any tool runs.

        No-op unless explicit confirmation is on. A ``pending`` batch (tool
        calls from an earlier step) must exactly match the current approved
        record; a fresh batch the policy let through gets a record of its own.
        Caller holds the state lock.

        Raises:
            ConfirmationConflict: A pending batch is not approved for dispatch.
        """
        state = self._state
        if not state.explicit_confirmation:
            return
        if not pending:
            self._mint_confirmation(
                action_events, requires_confirmation=False, dispatch_started=True
            )
            return
        current = state.current_confirmation
        if (
            current is None
            or not self._authorizes(current, action_events)
            or current.action_ids != [ae.id for ae in action_events]
            or not self._confirmation_is_bound(current)
        ):
            raise ConfirmationConflict(
                "decision_required", "Pending actions are not approved for dispatch"
            )
        state.commit_confirmation_record(
            current.model_copy(
                update={
                    "dispatch_started": True,
                    "dispatch_head_event_id": state.leaf_event_id,
                }
            )
        )

    def _approval_dispatchable(self, request_id: str) -> bool:
        """Whether ``request_id`` is the approval that may still dispatch."""
        approval = self._undispatched_approval()
        return approval is not None and approval.request_id == request_id

    def _undispatched_approval(self) -> ConfirmationRecord | None:
        """The approved request whose batch provably has not started.

        ``begin_tool_dispatch`` persists ``dispatch_started`` before the first
        tool of a batch runs, so an approved current record that still
        authorizes dispatch and covers exactly the calls waiting on the active
        branch means none of them started. Anything else returns ``None``.
        """
        with self._state:
            current = self._state.current_confirmation
            if (
                not self._state.explicit_confirmation
                or current is None
                or current.decision != "approved"
                or not self._authorizes(current)
                or not self._confirmation_is_bound(current)
            ):
                return None
            return current

    def _admit_explicit_step(self, approved_request_id: str | None = None) -> bool:
        """Whether the run loop may take a step in explicit confirmation mode.

        Waiting tool calls run only under an approved record bound to them.
        Otherwise the current request keeps waiting, or a fresh one is minted
        for exactly the waiting calls (after a fork, a HEAD move, or a request
        that no longer matches). A run started for ``approved_request_id``
        takes no step at all unless that approval is still the one that
        authorizes the waiting calls: it may have been spent or retired
        between scheduling and this check. Caller holds the state lock.
        """
        state = self._state
        if approved_request_id is not None and not self._approval_dispatchable(
            approved_request_id
        ):
            if self._admit_explicit_step() and state.execution_status in (
                ConversationExecutionStatus.RUNNING,
                ConversationExecutionStatus.WAITING_FOR_CONFIRMATION,
            ):
                state.transition(
                    ConversationExecutionStatus.IDLE, "approval no longer applies"
                )
            return False
        self._settle_explicit_records()
        waiting = state.waiting_actions()
        if not waiting:
            return True
        current = state.current_confirmation
        if current is not None and self._confirmation_is_bound(current):
            if self._authorizes(current):
                return True
            if current.pending:
                self._await_confirmation()
                return False
        if current is not None and current.pending:
            self._supersede_confirmation(current)
        self._mint_confirmation(waiting, requires_confirmation=True)
        self._await_confirmation()
        return False

    def _settle_explicit_records(self) -> None:
        """Answer waiting calls whose fate a record already fixed.

        A waiting call whose exact action event belongs to a batch of this
        conversation whose dispatch started is answered as having an unknown
        outcome and never run again, retired or not and wherever HEAD has
        moved: the record's own HEAD may have fallen off the branch (a rewind
        onto an earlier call of the batch, or past an event after it). Calls
        of a batch that was rejected, or superseded by a newer message, are
        rejected only while that record is on the active branch and not
        retired. Results already recorded are kept.
        """
        state = self._state
        waiting = {ae.id for ae in state.waiting_actions()}
        for record in list(state.confirmation_records):
            if waiting.isdisjoint(record.action_ids):
                continue
            if record.dispatch_started:
                if record.conversation_id == state.id:
                    self._emit_unknown_outcomes(record)
            elif (
                record.decision == "rejected" or record.superseded_reason
            ) and self._on_branch(record):
                self._publish_confirmation_decision(record)

    def _recover_explicit_confirmation(self) -> None:
        """Finish publishing committed decisions after a reopen."""
        with self._state:
            state = self._state
            if not state.explicit_confirmation:
                return
            require_explicit_confirmation_support(state.agent)
            self._advance_lagging_head()
            for record in state.confirmation_records:
                if record.decision is not None:
                    self._publish_confirmation_decision(record)
            self._settle_explicit_records()
            current = state.current_confirmation
            if (
                self._managed_confirmation
                and current is not None
                and not current.dispatch_started
                and state.waiting_actions()
                and self._confirmation_is_bound(current)
            ):
                # Persisted records are not trusted under managed
                # confirmation: calls that did not start need a new request.
                self._reissue_confirmation(current)
            if (
                state.execution_status
                == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
                and not state.waiting_actions()
            ):
                state.transition(
                    ConversationExecutionStatus.IDLE, "no tool call is waiting"
                )

    def _advance_lagging_head(self) -> None:
        """Re-attach results appended after the last saved HEAD.

        HEAD is saved when the state lock is released, so a process that
        stops mid-step leaves the step's events after HEAD. If the saved HEAD
        is still where the current batch's dispatch started (no deliberate
        move since), HEAD moves to the newest tree event after it, provided
        every tree event after it lies on that one chain back to the saved
        HEAD. ``ConversationStateUpdateEvent``s (which the agent server
        persists for state changes such as the dispatch record) are not tree
        nodes: they are skipped and never become HEAD. Only the tail after
        HEAD is read.
        """
        state = self._state
        current = state.current_confirmation
        leaf = state.leaf_event_id
        if (
            current is None
            or current.retired
            or not current.dispatch_started
            or leaf is None
            or leaf != current.dispatch_head_event_id
        ):
            return
        tree_tail: dict[EventID, Event] = {}
        newest: EventID | None = None
        for index in range(len(state.events) - 1, -1, -1):
            event = state.events[index]
            if event.id == leaf:
                break
            if isinstance(event, ConversationStateUpdateEvent):
                continue
            newest = newest or event.id
            tree_tail[event.id] = event
        else:
            return
        if newest is None:
            return
        chain = 0
        cursor: EventID | None = newest
        while cursor != leaf:
            event = tree_tail.get(cursor) if cursor is not None else None
            if event is None:
                return
            cursor = event.parent_id
            chain += 1
        if chain == len(tree_tail):
            state.leaf_event_id = newest
            state.rebuild_view()

    def _on_branch(self, record: ConfirmationRecord) -> bool:
        """Whether ``record`` belongs to this conversation's active branch."""
        state = self._state
        return record.conversation_id == state.id and any(
            event.id == record.head_event_id
            for event in state.walk_back(until=record.head_event_id)
        )

    def _confirmation_is_bound(self, record: ConfirmationRecord) -> bool:
        """Whether ``record`` covers exactly the calls waiting on this branch."""
        waiting = self._state.waiting_actions()
        return [ae.id for ae in waiting] == record.action_ids and self._on_branch(
            record
        )

    @staticmethod
    def _decided(
        record: ConfirmationRecord, decision: ConfirmationDecision
    ) -> ConfirmationRecord:
        return record.model_copy(
            update={
                "decision": decision,
                "decision_id": uuid.uuid4().hex,
                "decided_at": datetime.now(UTC).isoformat(),
            }
        )

    def _mint_confirmation(
        self,
        action_events: Sequence[ActionEvent],
        *,
        requires_confirmation: bool,
        dispatch_started: bool = False,
    ) -> ConfirmationRecord:
        head = self._state._resolve_active_leaf()
        assert head is not None, "tool calls are on the active branch"
        record = ConfirmationRecord(
            request_id=uuid.uuid4().hex,
            conversation_id=self._state.id,
            head_event_id=head,
            action_ids=[ae.id for ae in action_events],
            tool_call_ids=[ae.tool_call_id for ae in action_events],
            requires_confirmation=requires_confirmation,
            dispatch_started=dispatch_started,
            dispatch_head_event_id=head if dispatch_started else None,
            actions_digest=confirmation_actions_digest(action_events),
        )
        self._state.commit_confirmation_record(record)
        return record

    def _supersede_confirmation(
        self, record: ConfirmationRecord, reason: str | None = None
    ) -> None:
        """Abandon a pending request.

        With ``reason`` the supersession is terminal: the reason is committed
        with the decision, so its calls are answered (now, or on reopen after
        a crash) instead of being presented again. Without it, a branch
        change only invalidated the request and its calls are asked again.
        """
        record = self._decided(record, "superseded").model_copy(
            update={"superseded_reason": reason}
        )
        self._state.commit_confirmation_record(record)
        self._publish_confirmation_decision(record)

    def _supersede_waiting_actions(self, reason: str) -> None:
        """Answer the waiting tool calls without a human decision."""
        if not self._state.explicit_confirmation:
            self.reject_pending_actions(reason)
            return
        self._admit_explicit_step()
        current = self._state.current_confirmation
        if current is not None and current.pending:
            self._supersede_confirmation(current, reason)
        self._state.transition(
            ConversationExecutionStatus.IDLE, "pending actions superseded"
        )

    def _await_confirmation(self) -> None:
        self._state.transition(
            ConversationExecutionStatus.WAITING_FOR_CONFIRMATION,
            "explicit confirmation required",
        )

    def _publish_confirmation_decision(
        self, record: ConfirmationRecord, reason: str | None = None
    ) -> None:
        """Publish what follows a committed decision; safe to repeat.

        Under managed confirmation a human decision this process did not
        commit is neither published nor acted on.
        """
        assert record.decision is not None and record.decision_id is not None
        assert record.decided_at is not None
        if self._unproven(record):
            return
        event_id = confirmation_decision_event_id(record.decision_id)
        if event_id not in self._state.events:
            self._on_event(
                ConfirmationDecisionEvent(
                    id=event_id,
                    source="environment" if record.decision == "superseded" else "user",
                    request_id=record.request_id,
                    decision_id=record.decision_id,
                    decision=record.decision,
                    action_ids=list(record.action_ids),
                    tool_call_ids=list(record.tool_call_ids),
                    decided_at=record.decided_at,
                    client_decision_id=record.client_decision_id,
                )
            )
        # A retired rejection or supersession stays on record but answers
        # nothing on the branch HEAD moved to; those calls get a fresh request.
        # (Calls whose dispatch started are settled as unknown outcomes.)
        if record.retired:
            return
        if record.decision == "rejected":
            for action_event in self._unanswered_actions(record):
                self._emit_rejection(action_event, reason or "User rejected the action")
        elif record.superseded_reason:
            for action_event in self._unanswered_actions(record):
                # The observation keeps the legacy rejection_source ("user",
                # as when a message supersedes a legacy pending call); the
                # ConfirmationDecisionEvent above records the supersession.
                self._emit_rejection(action_event, record.superseded_reason)

    def _authorizes(
        self,
        record: ConfirmationRecord,
        action_events: Sequence[ActionEvent] | None = None,
    ) -> bool:
        """Whether ``record`` authorizes dispatching its calls.

        Under managed confirmation only an approval this process committed
        does, for ``action_events`` (the calls about to run) when given.
        """
        if not record.authorizes_dispatch:
            return False
        if not self._managed_confirmation:
            return True
        return record.decision == "approved" and self._decided_here_for(
            record, action_events
        )

    def _unproven(self, record: ConfirmationRecord) -> bool:
        """A human decision managed confirmation does not trust."""
        return (
            self._managed_confirmation
            and record.decision in ("approved", "rejected")
            and not self._decided_here_for(record)
        )

    def _decided_here_for(
        self,
        record: ConfirmationRecord,
        action_events: Sequence[ActionEvent] | None = None,
    ) -> bool:
        """Whether this process committed ``record``'s decision on these actions.

        The digest is taken from ``action_events``, or from the action events
        the record names, never from the record itself.
        """
        committed = self._decided_here.get(record.decision_id or "")
        if committed is None:
            return False
        if action_events is None:
            action_events = self._recorded_actions(record)
            if action_events is None:
                return False
        return committed == confirmation_actions_digest(action_events)

    def _reissue_confirmation(self, record: ConfirmationRecord) -> None:
        """Replace ``record`` with a new request for the waiting calls."""
        if record.pending:
            self._supersede_confirmation(record)
        self._mint_confirmation(
            self._state.waiting_actions(), requires_confirmation=True
        )

    def _recorded_actions(self, record: ConfirmationRecord) -> list[ActionEvent] | None:
        events = self._state.events
        found: list[ActionEvent] = []
        for action_id in record.action_ids:
            try:
                event = events[events.get_index(action_id)]
            except KeyError:
                return None
            if not isinstance(event, ActionEvent):
                return None
            found.append(event)
        return found

    def _unanswered_actions(self, record: ConfirmationRecord) -> list[ActionEvent]:
        waiting = {ae.id: ae for ae in self._state.waiting_actions()}
        return [waiting[i] for i in record.action_ids if i in waiting]

    def _emit_unknown_outcomes(self, record: ConfirmationRecord) -> None:
        """Answer ``record``'s calls still waiting on the active branch.

        Each error is appended at HEAD and paired by tool-call id; results
        recorded on another branch are neither reused nor answered again.
        """
        for action_event in self._unanswered_actions(record):
            logger.warning(
                "Tool call %s was already dispatched; its outcome is unknown "
                "and it is not run again",
                action_event.id,
            )
            self._on_event(
                AgentErrorEvent(
                    error=(
                        "Tool call outcome unknown: it was already dispatched "
                        "once and is not run again."
                    ),
                    tool_name=action_event.tool_name,
                    tool_call_id=action_event.tool_call_id,
                    classification=AGENT_OUTCOME,
                )
            )

    def _emit_rejection(self, action_event: ActionEvent, reason: str) -> None:
        rejection_event = UserRejectObservation(
            action_id=action_event.id,
            tool_name=action_event.tool_name,
            tool_call_id=action_event.tool_call_id,
            rejection_reason=reason,
        )
        record_tool_result(
            self,
            name=extract_action_name(action_event),
            tool_call_id=action_event.tool_call_id,
            tool_input=action_event.action,
            tool_output=rejection_event.to_llm_message(),
        )
        self._on_event(rejection_event)

    def _emit_orphaned_action_errors(self) -> None:
        """Emit ``AgentErrorEvent`` for actions that have no observation.

        After an interrupt, tool calls that were in-flight may have their
        ``ActionEvent`` already in the history but no corresponding
        ``ObservationEvent``.  LLM providers reject conversation
        histories with orphaned tool-call requests, so we backfill
        them with a synthetic error.

        Must be called while holding ``self._state``.
        """
        orphans = ConversationState.get_unmatched_actions(self._state.active_branch())
        for ae in orphans:
            logger.info(
                "Emitting synthetic error for orphaned action %s (%s)",
                ae.id,
                ae.tool_name,
            )
            self._on_event(
                AgentErrorEvent(
                    error=(
                        "Tool call interrupted before completion. "
                        "The conversation was paused."
                    ),
                    cancelled=True,
                    tool_name=ae.tool_name,
                    tool_call_id=ae.tool_call_id,
                    classification=AGENT_OUTCOME,
                    action_id=ae.id,
                )
            )

    def pause(self) -> None:
        """Pause agent execution.

        This method can be called from any thread to request that the agent
        pause execution. The pause will take effect at the next iteration
        of the run loop (between agent steps).

        Note: If called during an LLM completion, the pause will not take
        effect until the current LLM call completes.
        """
        with self._state:
            # Counted under the lock, before the early return: a pause on an
            # already-PAUSED conversation while run()/arun() is starting must still
            # stop that run, and _start_running() reads the count under the same
            # lock, so the pause cannot land between that read and RUNNING.
            self._pause_requests += 1
            if self._state.execution_status == ConversationExecutionStatus.PAUSED:
                return

            # Only pause when running or idle
            if (
                self._state.execution_status == ConversationExecutionStatus.IDLE
                or self._state.execution_status == ConversationExecutionStatus.RUNNING
            ):
                self._state.transition(
                    ConversationExecutionStatus.PAUSED, "pause requested"
                )
                pause_event = PauseEvent()
                self._on_event(pause_event)
                logger.info("Agent execution pause requested")

    def interrupt(self) -> None:
        """Immediately cancel an in-flight ``arun()``, including mid-LLM-call.

        If an async run is in progress the underlying ``asyncio.Task`` is
        cancelled; ``arun()`` catches the resulting ``CancelledError``, sets
        execution status to ``PAUSED``, and emits an
        :class:`~openhands.sdk.event.InterruptEvent`.

        The cancellation token is set *before* cancelling the task so
        that :class:`ParallelToolExecutor` can skip pending tool calls
        and individual tools can check for early exit.

        If no async task is tracked (e.g. the synchronous ``run()`` is active)
        the call falls back to :meth:`pause`.

        This method is safe to call from signal handlers and from other
        threads (the cancellation is scheduled on the task's event loop).
        """
        # Set the cancellation token first so thread-pool workers see it
        # before the asyncio task is cancelled.
        token = self._cancel_token
        if token is not None:
            token.cancel()

        task = self._arun_task
        if task is not None and not task.done():
            # Marshal cancellation onto the task's event loop so this is
            # safe to call from any thread (e.g. signal handlers, the
            # agent-server's HTTP thread).
            loop = task.get_loop()
            loop.call_soon_threadsafe(task.cancel)
            logger.info("interrupt(): cancelled in-flight arun() task")
        else:
            self.pause()

    def update_secrets(self, secrets: Mapping[str, SecretValue]) -> None:
        """Add secrets to the conversation's secret registry.

        Secrets are stored in the conversation's secret_registry which:
        1. Provides environment variable injection during command execution
        2. Is read by the agent when building its system prompt (dynamic_context)

        The agent pulls secrets from the registry via get_dynamic_context() during
        init_state(), ensuring secret names and descriptions appear in the prompt.

        Args:
            secrets: Dictionary mapping secret keys to values or no-arg callables.
                     SecretValue = str | Callable[[], str]. Callables are invoked lazily
                     when a command references the secret key.
        """
        with self._state:
            self._state.secret_registry.update_secrets(secrets)
        logger.info(f"Added {len(secrets)} secrets to conversation")

    def set_security_analyzer(self, analyzer: SecurityAnalyzerBase | None) -> None:
        """Set the security analyzer for the conversation.

        Raises:
            ConfirmationConflict: The conversation uses ``ExplicitConfirm`` and
                ``analyzer`` differs from the current one.
        """
        with self._state:
            if (
                self._state.explicit_confirmation
                and analyzer != self._state.security_analyzer
            ):
                raise ConfirmationConflict(
                    "conflict",
                    "The security analyzer cannot be changed in explicit "
                    "confirmation mode",
                )
            self._state.security_analyzer = analyzer

    def close(self) -> None:
        """Close the conversation and clean up all tool executors."""
        if self._cleanup_complete:
            return
        first_attempt = not self._cleanup_initiated
        if first_attempt:
            with self._late_mcp_lock:
                self._cleanup_initiated = True

            # Best-effort: hand the accumulated LLM cost to the workspace so it
            # can be included in the automation completion callback. State is
            # in-process here, so unlike RemoteConversation there is no cache to
            # consult and no fetch that could block against a dead server.
            try:
                cost = self._state.stats.get_combined_metrics().accumulated_cost
                self.workspace.register_cost(cost)
            except Exception as e:
                logger.debug(f"Could not register accumulated cost: {e}")

            logger.debug("Closing conversation and cleaning up tool executors")
            hook_processor = self._hook_processor
            if hook_processor is not None:
                hook_processor.run_session_end()
            try:
                self._end_observability_span()
            except AttributeError:
                pass
        # Clean up agent resources (e.g., ACPAgent subprocess)
        agent_error: Exception | None = None
        try:
            self.agent.close()
        except Exception as e:
            logger.warning(f"Error closing agent: {e}")
            agent_error = e
        # Always close tool executors — they hold runtime resources
        # (subprocesses, connections, etc.) that must be released regardless
        # of whether the conversation data is preserved (delete_on_close).
        if first_attempt:
            with contextlib.suppress(AttributeError, RuntimeError):
                for tool in self.agent.tools_map.values():
                    with contextlib.suppress(NotImplementedError):
                        try:
                            executable_tool = tool.as_executable()
                            executable_tool.executor.close()
                        except Exception as e:
                            logger.warning(
                                f"Error closing executor for tool '{tool.name}': {e}"
                            )
        if isinstance(agent_error, CredentialBindingError):
            raise agent_error
        self._cleanup_complete = True
        atexit.unregister(self.close)

    @observe(
        name="conversation.ask_agent",
        metadata={OPERATION_METADATA_KEY: "ask_agent"},
    )
    def ask_agent(self, question: str) -> str:
        """Ask the agent a simple, stateless question and get a direct LLM response.

        This bypasses the normal conversation flow and does **not** modify, persist,
        or become part of the conversation state. The request is not remembered by
        the main agent, no events are recorded, and execution status is untouched.
        Only the usage of the call is kept: it is counted in the conversation's
        stats under ``ask-agent-llm`` and saved with them.
        It is also thread-safe and may be called while `conversation.run()` is
        executing in another thread.

        Args:
            question: A simple string question to ask the agent

        Returns:
            A string response from the agent
        """
        # Ensure agent is initialized (needs tools_map)
        self._ensure_agent_ready()

        # Try agent-specific override first (e.g. ACPAgent uses fork_session)
        agent_response = self.agent.ask_agent(question)
        if agent_response is not None:
            return agent_response

        # Import here to avoid circular imports
        from openhands.sdk.agent.utils import prepare_llm_messages

        template_dir = (
            Path(__file__).parent.parent.parent / "context" / "prompts" / "templates"
        )

        question_text = render_template(
            str(template_dir), "ask_agent_template.j2", question=question
        )

        # Create a user message with the context-aware question
        user_message = Message(
            role="user",
            content=[TextContent(text=question_text)],
        )

        messages = prepare_llm_messages(
            self.state.enforced_view_snapshot(), additional_messages=[user_message]
        )

        # Get or create the specialized ask-agent LLM
        try:
            question_llm = self.llm_registry.get(ASK_AGENT_LLM_USAGE_ID)
        except KeyError:
            # stream=False: the reply is consumed whole with no on_token
            # callback, which a streaming LLM requires.
            question_llm = self.agent.llm.model_copy(
                update={
                    "usage_id": ASK_AGENT_LLM_USAGE_ID,
                    "stream": False,
                },
            )
            self.llm_registry.add(question_llm)

        # Tool schemas are part of the cached prefix even for a text-only question.
        response = question_llm.generate(
            messages=messages,
            tools=list(self.agent.tools_map.values()),
            add_security_risk_prediction=True,
            store=False,
            call_context=self._llm_call_context,
        )
        # The call recorded its usage inside ``state.stats``; nothing else
        # changes here that would save it.
        self._state.save_soon()

        message = response.message

        # Extract the text content from the LLMResponse message
        if message.content and len(message.content) > 0:
            # Look for the first TextContent in the response
            for content in response.message.content:
                if isinstance(content, TextContent):
                    return content.text

        raise Exception("Failed to generate summary")

    @observe(
        name="conversation.generate_title",
        ignore_inputs=["llm"],
        metadata={OPERATION_METADATA_KEY: "title_generation"},
    )
    def generate_title(self, llm: LLM | None = None, max_length: int = 50) -> str:
        """Generate a title for the conversation based on the first user message.

        If an explicit LLM is provided, it takes precedence. Otherwise the
        agent's LLM is used. If neither is available, the title falls back to
        simple message truncation.

        Args:
            llm: Optional LLM to use for title generation. Takes precedence
                 over the agent's LLM when provided.
            max_length: Maximum length of the generated title.

        Returns:
            A generated title for the conversation.

        Raises:
            ValueError: If no user messages are found in the conversation.
        """
        effective_llm = llm if llm is not None else self.agent.llm
        return generate_conversation_title(
            events=self._state.active_branch(),
            llm=effective_llm,
            max_length=max_length,
            call_context=self._llm_call_context,
        )

    def condense(self) -> None:
        """Synchronously force condense the conversation history.

        If the agent is currently running, `condense()` will wait for the
        ongoing step to finish before proceeding.

        Raises ValueError if no compatible condenser exists.
        """
        with llm_call_context_scope(self._llm_call_context):
            self._condense()

    def _condense(self) -> None:
        """Implement :meth:`condense` inside the active LLM context scope."""

        # Check if condenser is configured and handles condensation requests
        if (
            self.agent.condenser is None
            or not self.agent.condenser.handles_condensation_requests()
        ):
            condenser_info = (
                "No condenser configured"
                if self.agent.condenser is None
                else (
                    f"Condenser {type(self.agent.condenser).__name__} does not handle "
                    "condensation requests"
                )
            )
            raise ValueError(
                f"Cannot condense conversation: {condenser_info}. "
                "To enable manual condensation, configure an "
                "LLMSummarizingCondenser:\n\n"
                "from openhands.sdk.context.condenser import LLMSummarizingCondenser\n"
                "agent = Agent(\n"
                "    llm=your_llm,\n"
                "    condenser=LLMSummarizingCondenser(\n"
                "        llm=your_llm,\n"
                "        max_size=120,\n"
                "        keep_first=4\n"
                "    )\n"
                ")"
            )

        # Call the condenser directly: an agent step would first run any actions
        # still awaiting confirmation.
        with self._state:
            self._on_event(CondensationRequest())
            view = self._state.view
            # Only condense history before the actions awaiting confirmation, cut at
            # a safe boundary, so their eventual results still follow their calls.
            pending_ids = {
                action.id
                for action in ConversationState.get_unmatched_actions(
                    self._state.active_branch()
                )
            }
            first_pending = next(
                (i for i, e in enumerate(view.events) if e.id in pending_ids), None
            )
            if first_pending is not None:
                cut = max(i for i in view.manipulation_indices if i <= first_pending)
                view = View(
                    events=view.events[:cut], unhandled_condensation_request=True
                )
            # Match Agent._step: resolve the routed context window before the
            # condenser picks a token target.
            self.agent.llm.resolve_runtime_metadata()
            condensation = self.agent.condenser.condense(view, agent_llm=self.agent.llm)
            if isinstance(condensation, Condensation):
                self._on_event(condensation)

        logger.info("Condensation request processed")

    def rerun_actions(
        self,
        rerun_log_path: str | Path | None = None,
    ) -> bool:
        """Re-execute all actions from the conversation's event history.

        This method iterates through all ActionEvents in the conversation and
        re-executes them using their original action parameters. Execution
        stops immediately if any tool call fails.

        WARNING: This is an advanced feature intended for specific use cases
        such as reproducing environment state from a saved conversation. Many
        tool operations are NOT idempotent:

        - File operations may fail if files already exist or were deleted
        - Terminal commands may have different effects on changed state
        - API calls may have side effects or return different results
        - Browser state may differ from the original session

        Use this method only when you understand that:
        1. Results may differ from the original conversation
        2. Some actions may fail due to changed environment state
        3. The workspace should typically be reset before rerunning

        Args:
            rerun_log_path: Optional directory path to save a rerun event log.
                If provided, events will be written incrementally to disk using
                EventLog, avoiding memory buildup for large conversations.

        Returns:
            True if all actions executed successfully, False if any action failed.

        Raises:
            KeyError: If a tool from the original conversation is not available.
                This is a configuration error (different from execution failure).
        """
        if self._state.explicit_confirmation:
            raise ConfirmationConflict(
                "decision_required",
                "rerun_actions() is unavailable in explicit confirmation mode",
            )
        # Ensure agent is initialized (loads plugins and initializes tools)
        self._ensure_agent_ready()

        # Set up rerun log if path provided
        rerun_log: EventLog | None = None
        if rerun_log_path is not None:
            log_dir = Path(rerun_log_path)
            log_dir.mkdir(parents=True, exist_ok=True)
            file_store = LocalFileStore(str(log_dir))
            rerun_log = EventLog(file_store, dir_path="events")

        action_count = 0

        for event in self._state.events:
            if not isinstance(event, ActionEvent):
                continue
            if event.action is None:
                # Skip actions that failed validation during original run
                continue

            action_count += 1
            tool_name = event.tool_name

            # Get the tool from the agent's tools_map
            tool = self.agent.tools_map.get(tool_name)
            if tool is None:
                available_tools = list(self.agent.tools_map.keys())
                raise KeyError(
                    f"Tool '{tool_name}' not found during rerun. "
                    f"Available tools: {available_tools}. "
                    f"Ensure the agent is configured with the same tools as the "
                    f"original conversation."
                )

            if not tool.executor:
                logger.warning(
                    f"Skipping action {action_count}: "
                    f"tool '{tool_name}' has no executor"
                )
                continue

            # Execute the tool with the original action
            try:
                logger.info(f"Rerunning action {action_count}: {tool_name}")
                observation = tool(event.action, self)

                # Log the action and observation incrementally
                if rerun_log is not None:
                    # Append action event (copy from original)
                    rerun_log.append(event)
                    # Append observation event
                    obs_event = ObservationEvent(
                        source="environment",
                        tool_name=tool_name,
                        tool_call_id=event.tool_call_id,
                        observation=observation,
                        action_id=event.id,
                    )
                    rerun_log.append(obs_event)
                    for follow_up in observation.follow_up_events():
                        rerun_log.append(follow_up)
            except Exception as e:
                logger.error(
                    f"Action {action_count} ({tool_name}) failed during rerun: {e}"
                )
                # Log is already written incrementally, just return failure
                return False

        logger.info(f"Rerun complete: {action_count} actions processed successfully")
        return True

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
        # Ensure agent is initialized (loads plugins and initializes tools)
        self._ensure_agent_ready()

        # Get the tool from the agent's tools_map
        tool = self.agent.tools_map.get(tool_name)
        if tool is None:
            available_tools = list(self.agent.tools_map.keys())
            raise KeyError(
                f"Tool '{tool_name}' not found. Available tools: {available_tools}"
            )

        # Execute the tool
        if not tool.executor:
            raise NotImplementedError(f"Tool '{tool_name}' has no executor")
        return tool(action, self)

    def __del__(self) -> None:
        """Ensure cleanup happens when conversation is destroyed."""
        try:
            self.close()
        except Exception as e:
            logger.warning(f"Error during conversation cleanup: {e}", exc_info=True)
