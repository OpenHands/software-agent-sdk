"""Task lifecycle manager.

This module implements the core task orchestration layer.
The TaskManager class is responsible for creating, resuming,
and running sub-agent tasks. In other words, it handles
everything related to task management.

The conversation linked to a completed task is persisted in
a temporary directory, ensuring the state can be restored
if the task is resumed for further work later.
"""

import shutil
import tempfile
import threading
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from enum import StrEnum
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from openhands.sdk import Agent
from openhands.sdk.conversation.event_store import EventLog
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.persistence_const import BASE_STATE
from openhands.sdk.conversation.response_utils import get_agent_final_response
from openhands.sdk.conversation.state import (
    ConversationExecutionStatus,
    ConversationState,
)
from openhands.sdk.conversation.types import TraceMetadataValue
from openhands.sdk.event import ActionEvent
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.hooks.config import HookConfig
from openhands.sdk.io import LocalFileStore
from openhands.sdk.logger import get_logger
from openhands.sdk.observability.laminar import detached_delegate_context
from openhands.sdk.security import ConfirmationPolicyBase
from openhands.sdk.subagent.registry import AgentFactory, get_agent_factory
from openhands.sdk.subagent.scope import (
    SubAgentScope,
    inherit_mcp_config,
    scope_delegation_tools,
)
from openhands.sdk.tool.execution_context import (
    ToolInvocation,
    get_current_tool_invocation,
)
from openhands.sdk.utils.pydantic_secrets import client_context
from openhands.tools.task.definition import TaskAction
from openhands.tools.task.recovery import PersistedTask, TaskStore


ConfirmationHandler = Callable[[str, list["ActionEvent"]], bool]


logger = get_logger(__name__)

_SUBAGENTS_DIR: Final[str] = "subagents"


class TaskStatus(StrEnum):
    """Represents the lifecycle states of a task."""

    RUNNING = "running"
    """The task is currently being processed by an agent."""

    COMPLETED = "completed"
    """The task completed successfully and returned a valid result or response."""

    ERROR = "error"
    """The task failed to complete due to an unhandled exception or system fault."""


class Task(BaseModel):
    """Represents a task."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    id: str = Field(description="Unique identifier of the task.")
    status: TaskStatus = Field(description="Task status.")
    conversation_id: uuid.UUID = Field(
        description="Conversation ID. Used to identify the conversation."
    )
    result: str | None = Field(default=None, description="Result of the task.")
    error: str | None = Field(default=None, description="Error if task failed.")
    conversation: LocalConversation | None = Field(
        default=None,
        exclude=True,
        description="Conversation state of the task.",
    )

    def set_result(self, result: str) -> None:
        """Set task as successful."""
        self.result = result
        self.error = None
        self.status = TaskStatus.COMPLETED

    def set_error(self, error: str) -> None:
        """Set task as failed with an error."""
        self.error = error
        self.result = None
        self.status = TaskStatus.ERROR


class TaskManager:
    """Manage sub-agent tasks."""

    def __init__(
        self,
        confirmation_handler: ConfirmationHandler | None = None,
        sub_agent_scope: SubAgentScope | None = None,
        *,
        parent_state: ConversationState | None = None,
    ):
        self._parent_conversation: LocalConversation | None = None
        self._confirmation_handler = confirmation_handler
        self._sub_agent_scope = sub_agent_scope or SubAgentScope()

        self._tasks: dict[str, Task] = {}
        self._tasks_lock = threading.Lock()
        self._parent_state = parent_state
        self._task_store: TaskStore | None = None
        self._records: dict[str, PersistedTask] = {}

        # Use the parent's subagents dir when it persists, otherwise a
        # temporary directory created when the parent is attached.
        self._persistence_dir: Path | None = None
        if parent_state is not None and parent_state.persistence_dir is not None:
            self._restore_persistence(parent_state)

    def _write_guard(self) -> AbstractContextManager[None]:
        guard = (
            self._parent_state._write_guard if self._parent_state is not None else None
        )
        return guard() if guard is not None else nullcontext()

    def _restore_persistence(self, state: ConversationState) -> None:
        assert state.persistence_dir is not None
        self._persistence_dir = Path(state.persistence_dir) / _SUBAGENTS_DIR
        self._task_store = TaskStore(
            LocalFileStore(str(self._persistence_dir)),
            parent_conversation_id=state.id,
            write_guard=self._write_guard,
        )
        for record in self._task_store.load_all():
            self._records[record.task_id] = record
            self._tasks[record.task_id] = Task(
                id=record.task_id,
                conversation_id=record.conversation_id,
                status=TaskStatus(record.status),
                result=record.result,
                error=record.error,
            )

    def _current_invocation(self) -> ToolInvocation | None:
        invocation = get_current_tool_invocation()
        if invocation is None:
            return None
        events = self.parent_conversation.state.events
        event = events[events.get_index(invocation.action_id)]
        # A workflow may use this manager inside a different outer tool call.
        return (
            invocation
            if isinstance(event, ActionEvent) and isinstance(event.action, TaskAction)
            else None
        )

    def attach_parent(self, conversation: LocalConversation) -> None:
        """Attach the parent conversation used to create sub-agent tasks.

        Idempotent: if a parent conversation is already attached, subsequent
        calls with the same conversation have no effect. Calls with a different
        conversation are also ignored, but log a warning to surface potential
        programming errors where two subsystems try to register different parents.
        """
        if (
            self._parent_conversation is not None
            and self._parent_conversation is not conversation
        ):
            logger.warning(
                "attach_parent called with a different conversation; ignoring."
            )
        self._ensure_parent(conversation)

    def _ensure_parent(self, conversation: LocalConversation) -> None:
        with self._tasks_lock:
            if self._parent_conversation is None:
                self._parent_conversation = conversation
                self._parent_state = conversation.state
                if conversation.state.persistence_dir is not None:
                    self._restore_persistence(conversation.state)
                elif self._persistence_dir is None:
                    self._persistence_dir = Path(
                        tempfile.mkdtemp(prefix="openhands_tasks_")
                    )

    @property
    def parent_conversation(self) -> LocalConversation:
        if self._parent_conversation is None:
            raise RuntimeError(
                "Parent conversation not set. This should be set automatically "
                "on the first call to the executor."
            )
        return self._parent_conversation

    def _generate_ids(self) -> tuple[str, uuid.UUID]:
        """Generate a unique task ID, and a conversation ID."""
        task_number = len(self._tasks) + 1
        task_id = f"task_{task_number:08x}"
        uuid_ = uuid.uuid4()
        return task_id, uuid_

    def _evict_task(self, task: Task) -> None:
        if task.conversation:
            task.conversation.pause()
            task.conversation.close()
        with self._tasks_lock:
            self._tasks[task.id] = task.model_copy(update={"conversation": None})

    def start_task(
        self,
        prompt: str,
        subagent_type: str = "default",
        resume: str | None = None,
        description: str | None = None,
        conversation: LocalConversation | None = None,
    ) -> Task:
        """Start a blocking sub-agent task.

        Args:
            prompt: The task description for the sub-agent.
            subagent_type: Type of agent to use.
            resume: Task ID to resume (continues existing conversation).
            description: Short label for the task.
            conversation: Parent conversation (set on first call).

        Returns:
            TaskState with the final result.
        """
        if conversation:
            self._ensure_parent(conversation)

        if resume:
            task = self._resume_task(
                resume=resume,
                subagent_type=subagent_type,
            )
        else:
            task = self._create_task(
                subagent_type=subagent_type,
                description=description,
            )

        return self._run_task(
            task=task,
            prompt=prompt,
        )

    def _resume_task(self, resume: str, subagent_type: str) -> Task:
        """Resume a sub-agent task."""
        with self._tasks_lock:
            if resume not in self._tasks:
                raise ValueError(
                    f"Task '{resume}' not found. "
                    f"Available tasks: {', '.join(sorted(self._tasks))}"
                )

            factory = get_agent_factory(subagent_type)
            worker_agent = self._get_sub_agent_from_factory(factory)
            if self._tasks[resume].conversation is not None:
                raise ValueError(f"Task '{resume}' already has a live execution")
            conversation_id = self._tasks[resume].conversation_id
            if self._task_store is not None:
                record = next(
                    r for r in self._task_store.load_all() if r.task_id == resume
                )
                if record.status == "running":
                    raise ValueError(f"Task '{resume}' is still running")
                assert self._persistence_dir is not None
                child_dir = self._persistence_dir / conversation_id.hex
                if not (child_dir / BASE_STATE).is_file():
                    raise ValueError(f"Persisted child state for '{resume}' is missing")
                watermark = len(EventLog(LocalFileStore(str(child_dir))))
                # Claim the new revision before constructing a second runtime.
                self._records[resume] = self._task_store.save(
                    record.model_copy(
                        update={
                            "status": "running",
                            "result": None,
                            "error": None,
                            "invocation": self._current_invocation(),
                            "start_event_count": watermark,
                            "subagent_type": subagent_type,
                        }
                    ),
                    expected_revision=record.revision,
                )

            parent = self.parent_conversation
            try:
                with self._write_guard(), detached_delegate_context() as link:
                    conversation = LocalConversation(
                        agent=worker_agent,
                        secrets=parent.state.secret_registry.secret_sources,
                        workspace=parent.state.workspace.working_dir,
                        persistence_dir=self._persistence_dir,
                        conversation_id=conversation_id,
                        max_iteration_per_run=(
                            factory.definition.max_iteration_per_run
                            or parent.max_iteration_per_run
                        ),
                        max_budget_per_run=(
                            factory.definition.max_budget_per_run
                            or parent.max_budget_per_run
                        ),
                        hook_config=factory.definition.hooks,
                        _enable_turn_pickup=False,
                        _parent_llm_call_context=parent.get_llm_call_context(),
                        mcp_tool_provider=parent._mcp_tool_provider,
                        _mcp_config_from_parent=True,
                        delete_on_close=True,
                        prompt_cache_key=str(parent.state.id),
                        observability_metadata=self._delegate_observability_metadata(
                            task_id=resume, subagent_type=subagent_type, link=link
                        ),
                        observability_tags=["delegate"],
                    )
                conversation._state.set_write_guard(self._write_guard)
            except Exception as exc:
                if self._task_store is not None:
                    record = self._records[resume]
                    self._records[resume] = self._task_store.save(
                        record.model_copy(
                            update={"status": "error", "error": str(exc)}
                        ),
                        expected_revision=record.revision,
                    )
                raise

            self._set_confirmation_policy(
                conversation,
                factory.definition.get_confirmation_policy(),
            )

            self._tasks[resume] = self._tasks[resume].model_copy(
                update={
                    "conversation": conversation,
                    "status": TaskStatus.RUNNING,
                    "result": None,
                    "error": None,
                }
            )

            return self._tasks[resume]

    def _create_task(
        self,
        subagent_type: str,
        description: str | None,
    ) -> Task:
        """Create a fresh task.

        The iteration limit is resolved with the following precedence:
        1. ``factory.definition.max_iteration_per_run`` (from the agent definition)
        2. The parent conversation's ``max_iteration_per_run``
        """
        factory = get_agent_factory(subagent_type)
        worker_agent = self._get_sub_agent_from_factory(factory)

        effective_max_iter = (
            factory.definition.max_iteration_per_run
            if factory.definition.max_iteration_per_run
            else self.parent_conversation.max_iteration_per_run
        )
        # Sub-agent budget: definition value, else inherit the parent's.
        effective_max_budget = (
            factory.definition.max_budget_per_run
            or self.parent_conversation.max_budget_per_run
        )

        with self._tasks_lock:
            task_id, conversation_id = self._generate_ids()
            if self._task_store is not None:
                record = self._task_store.reserve(
                    conversation_id=conversation_id,
                    subagent_type=subagent_type,
                    invocation=self._current_invocation(),
                )
                task_id = record.task_id
                self._records[task_id] = record

            try:
                sub_conversation = self._get_conversation(
                    description=description,
                    max_iteration_per_run=effective_max_iter,
                    max_budget_per_run=effective_max_budget,
                    task_id=task_id,
                    subagent_type=subagent_type,
                    worker_agent=worker_agent,
                    conversation_id=conversation_id,
                    hook_config=factory.definition.hooks,
                )
            except Exception as exc:
                if self._task_store is not None:
                    record = self._records[task_id]
                    self._records[task_id] = self._task_store.save(
                        record.model_copy(
                            update={"status": "error", "error": str(exc)}
                        ),
                        expected_revision=record.revision,
                    )
                raise

            self._set_confirmation_policy(
                sub_conversation,
                factory.definition.get_confirmation_policy(),
            )

            self._tasks[task_id] = Task(
                id=task_id,
                conversation_id=conversation_id,
                conversation=sub_conversation,
                status=TaskStatus.RUNNING,
            )
            return self._tasks[task_id]

    def _get_conversation(
        self,
        description: str | None,
        max_iteration_per_run: int,
        task_id: str,
        subagent_type: str,
        conversation_id: uuid.UUID,
        worker_agent: Agent,
        hook_config: HookConfig | None = None,
        max_budget_per_run: float | None = None,
    ) -> LocalConversation:
        parent = self.parent_conversation
        parent_visualizer = parent._visualizer

        visualizer = None
        if parent_visualizer is not None:
            label = description or task_id
            visualizer = parent_visualizer.create_sub_visualizer(label)

        with self._write_guard(), detached_delegate_context() as link:
            conversation = LocalConversation(
                agent=worker_agent,
                secrets=parent.state.secret_registry.secret_sources,
                workspace=parent.state.workspace.working_dir,
                visualizer=visualizer,
                persistence_dir=self._persistence_dir,
                conversation_id=conversation_id,
                max_iteration_per_run=max_iteration_per_run,
                max_budget_per_run=max_budget_per_run,
                hook_config=hook_config,
                _enable_turn_pickup=False,
                _parent_llm_call_context=parent.get_llm_call_context(),
                mcp_tool_provider=parent._mcp_tool_provider,
                _mcp_config_from_parent=True,
                delete_on_close=True,
                prompt_cache_key=str(parent.state.id),
                observability_metadata=self._delegate_observability_metadata(
                    task_id=task_id, subagent_type=subagent_type, link=link
                ),
                observability_tags=["delegate"],
            )
        conversation._state.set_write_guard(self._write_guard)
        return conversation

    def _delegate_observability_metadata(
        self,
        task_id: str,
        subagent_type: str,
        link: dict[str, TraceMetadataValue],
    ) -> dict[str, TraceMetadataValue]:
        """Trace metadata identifying a delegate conversation to its task.

        ``link`` is the parent-trace linkage yielded by
        ``detached_delegate_context`` (``delegate.parent_trace_id``/
        ``delegate.parent_span_id``/``tool_call_id``, best-effort).
        """
        return {
            "is_delegate": True,
            "task_id": task_id,
            "subagent_type": subagent_type,
            "parent_session_id": str(self.parent_conversation.state.id),
            **link,
        }

    def _get_sub_agent(self, subagent_type: str) -> Agent:
        """Return the subagent assigned to the task.

        Raises:
            ValueError: If the subagent type is invalid.
        """
        factory = get_agent_factory(subagent_type)
        return self._get_sub_agent_from_factory(factory)

    def _get_sub_agent_from_factory(self, factory: "AgentFactory") -> Agent:
        """Create a sub-agent from an AgentFactory."""
        parent = self.parent_conversation
        parent_llm = parent.agent.llm

        llm_updates: dict = {"stream": False}
        sub_agent_llm = parent_llm.model_copy(update=llm_updates)
        # Reset metrics such that the sub-agent has its own
        # Metrics object
        sub_agent_llm.reset_metrics()

        sub_agent = factory.factory_func(sub_agent_llm)

        if self._sub_agent_scope.restricts and not isinstance(sub_agent, Agent):
            raise ValueError(
                f"Agent '{factory.definition.name}' runs as "
                f"{type(sub_agent).__name__}, whose tools cannot be checked."
            )
        missing = self._sub_agent_scope.missing_from(parent.agent, sub_agent)
        if missing:
            raise ValueError(
                f"Agent '{factory.definition.name}' uses {', '.join(missing)}, "
                "which this agent does not have."
            )

        # ensuring that the sub-agent LLM has stream deactivated
        sub_agent = inherit_mcp_config(parent.agent, sub_agent).model_copy(
            update={
                "llm": sub_agent.llm.model_copy(update={"stream": False}),
                "tools": scope_delegation_tools(sub_agent.tools, self._sub_agent_scope),
            }
        )
        return sub_agent

    def _run_task(self, task: Task, prompt: str) -> Task:
        """Run a task synchronously."""
        if task.conversation is None:
            raise RuntimeError(f"Task '{task.id}' has no conversation to run.")
        # Get parent name for sender info
        parent_name = None
        parent = self.parent_conversation
        if hasattr(parent, "_visualizer") and parent._visualizer is not None:
            parent_name = getattr(parent._visualizer, "_name", None)

        try:
            task.conversation.send_message(prompt, sender=parent_name)
            rejected = self._run_until_finished(task.id, task.conversation)
            status = task.conversation.state.execution_status
            if status == ConversationExecutionStatus.FINISHED:
                result = get_agent_final_response(task.conversation.state.events)
                if rejected:
                    # Say so: the sub-agent's own summary may not.
                    note = (
                        f"Note: {rejected} sub-agent action(s) needed "
                        "confirmation and were rejected without running."
                    )
                    result = f"{result}\n\n{note}" if result else note
                task.set_result(result)
                logger.info(f"Task '{task.id}' completed.")
            else:
                # Any non-FINISHED terminal status (run-limit, stuck, paused, ...)
                # is surfaced as an error, not an empty "completed"; the detail
                # keeps partial output so the parent can use/retry it.
                task.set_error(self._run_stop_detail(task.conversation, status))
                logger.warning(f"Task '{task.id}' stopped: status '{status.value}'.")
        except Exception as e:
            task.set_error(str(e))
            logger.warning(f"Task {task.id} failed with error: {e}")
        finally:
            try:
                if self._task_store is not None:
                    with self._tasks_lock:
                        record = self._records[task.id]
                        self._records[task.id] = self._task_store.save(
                            record.model_copy(
                                update={
                                    "status": task.status.value,
                                    "result": task.result,
                                    "error": task.error,
                                }
                            ),
                            expected_revision=record.revision,
                        )
                self._update_parent_metrics(parent, task)
            finally:
                self._evict_task(task)

        return task

    @staticmethod
    def _run_stop_detail(
        conversation: LocalConversation,
        status: ConversationExecutionStatus,
    ) -> str:
        """Why a sub-agent stopped without finishing (run-limit, stuck, paused, ...),
        plus any partial output so the parent isn't left with nothing to use."""
        errors = [
            e
            for e in conversation.state.events
            if isinstance(e, ConversationErrorEvent)
        ]
        reason = (
            errors[-1].detail
            if errors
            else f"Sub-agent stopped without finishing (status: {status.value})."
        )
        partial = get_agent_final_response(conversation.state.events)
        return f"{reason}\nPartial result:\n{partial}" if partial else reason

    def _run_until_finished(self, task_id: str, conversation: LocalConversation) -> int:
        """Run a sub-agent conversation to completion, handling confirmations.

        Returns how many actions failed closed (no confirmation handler).
        """
        fail_closed = 0
        conversation.run()
        while (
            conversation.state.execution_status
            == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        ):
            pending = ConversationState.get_unmatched_actions(conversation.state.events)
            if not pending:
                break

            if self._confirmation_handler is None:
                fail_closed += len(pending)
                conversation.reject_pending_actions(
                    "Action requires interactive confirmation, which is "
                    "unavailable during sub-agent delegation."
                )
                conversation.run()
            elif self._confirmation_handler(task_id, pending):
                conversation.run()
            else:
                conversation.reject_pending_actions("User rejected the actions")
                conversation.run()
        return fail_closed

    def _set_confirmation_policy(
        self,
        conversation: LocalConversation,
        confirmation_policy: ConfirmationPolicyBase | None,
    ) -> None:
        """
        Apply permission_mode: explicit mode from definition
        or inherit the parent's policy when None, plus inherit security_analyzer.
        """
        # A fresh copy, not the parent's instance: analyzers keep
        # per-conversation state (ToolShield's action history), and sub-agents
        # may run in parallel threads.
        analyzer = self.parent_conversation.state.security_analyzer
        if analyzer is not None:
            analyzer = type(analyzer).model_validate(
                analyzer.model_dump(context=client_context("plaintext"))
            )
        conversation.set_security_analyzer(analyzer)
        if confirmation_policy is None:
            conversation.set_confirmation_policy(
                self.parent_conversation.state.confirmation_policy
            )
        else:
            conversation.set_confirmation_policy(confirmation_policy)

    def _update_parent_metrics(self, parent: LocalConversation, task: Task) -> None:
        """
        Sync sub-agent metrics into parent before eviction destroys the conversation.
        Replace (not merge) because sub-agent metrics are cumulative across resumes.
        """
        if task.conversation is not None:
            parent.conversation_stats.usage_to_metrics[f"task:{task.id}"] = (
                task.conversation.conversation_stats.get_combined_metrics()
            )

    def close(self) -> None:
        """Clean up temporary directory (if used) and remove all created tasks."""
        # Only clean up when using a temp dir (parent had no persistence).
        # When the parent persists, subagent data lives under its directory.
        parent_persists = (
            self._parent_state is not None
            and self._parent_state.persistence_dir is not None
        )
        if (
            not parent_persists
            and self._persistence_dir is not None
            and self._persistence_dir.exists()
        ):
            shutil.rmtree(self._persistence_dir, ignore_errors=True)

        with self._tasks_lock:
            self._tasks.clear()
