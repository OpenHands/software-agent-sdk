"""Task lifecycle manager.

This module implements the core task orchestration layer.
The TaskManager class is responsible for creating, resuming,
and running sub-agent tasks. In other words, it handles
everything related to task management.

The conversation linked to a completed task is persisted in
a temporary directory, ensuring the state can be restored
if the task is resumed for further work later.
"""

import asyncio
import json
import shutil
import tempfile
import threading
import uuid
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Final

from pydantic import BaseModel, ConfigDict, Field

from openhands.sdk import Agent
from openhands.sdk.agent.base import AgentBase
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.response_utils import get_agent_final_response
from openhands.sdk.conversation.state import (
    ConversationExecutionStatus,
    ConversationState,
)
from openhands.sdk.conversation.types import TraceMetadataValue
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.hooks.config import HookConfig
from openhands.sdk.logger import get_logger
from openhands.sdk.observability.laminar import detached_delegate_context
from openhands.sdk.security import ConfirmationPolicyBase
from openhands.sdk.subagent.registry import AgentFactory, get_agent_factory
from openhands.sdk.subagent.scope import (
    SubAgentScope,
    inherit_mcp_config,
    scope_delegation_tools,
)
from openhands.sdk.utils.pydantic_secrets import client_context


if TYPE_CHECKING:
    from openhands.sdk.event import ActionEvent

ConfirmationHandler = Callable[[str, list["ActionEvent"]], bool]


logger = get_logger(__name__)

_SUBAGENTS_DIR: Final[str] = "subagents"
_FORK_DEPTH: Final[str] = "task_fork_depth"


class TaskForkConfig(BaseModel):
    prompt_cache_key: str
    max_iteration_per_run: int
    max_budget_per_run: float | None = None
    tool_schema: str
    agent: AgentBase | None = Field(default=None, exclude=True, repr=False)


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
    fork_config: TaskForkConfig | None = None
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
    ):
        self._parent_conversation: LocalConversation | None = None
        self._confirmation_handler = confirmation_handler
        self._sub_agent_scope = sub_agent_scope or SubAgentScope()

        self._tasks: dict[str, Task] = {}
        self._tasks_lock = threading.Lock()

        # Set once in _ensure_parent: uses the parent's subagents dir
        # when the parent persists, otherwise a temporary directory.
        self._persistence_dir: Path | None = None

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
        if self._parent_conversation is None:
            self._parent_conversation = conversation
            parent_persistence_dir = conversation.state.persistence_dir
            if parent_persistence_dir is not None:
                self._persistence_dir = Path(parent_persistence_dir) / _SUBAGENTS_DIR
                self._persistence_dir.mkdir(parents=True, exist_ok=True)
            else:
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
            if task.fork_config is not None:
                task.fork_config.agent = task.conversation.agent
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
        fork: bool = False,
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

        self._assert_can_delegate()
        if fork and resume:
            raise ValueError(
                "fork selects a new task; it cannot be combined with resume."
            )

        if resume:
            task = self._resume_task(
                resume=resume,
                subagent_type=subagent_type,
            )
        elif fork:
            task = self._create_fork_task(subagent_type, description)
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
        self._assert_can_delegate()
        with self._tasks_lock:
            if resume not in self._tasks:
                raise ValueError(
                    f"Task '{resume}' not found. "
                    f"Available tasks: {', '.join(sorted(self._tasks))}"
                )

            saved_task = self._tasks[resume]
            if saved_task.fork_config is not None:
                if subagent_type not in ("general-purpose", "default"):
                    raise ValueError("Resuming a forked task keeps its original agent.")
                return self._resume_fork_task(saved_task)

            factory = get_agent_factory(subagent_type)
            worker_agent = self._get_sub_agent_from_factory(factory)
            conversation_id = self._tasks[resume].conversation_id
            with detached_delegate_context() as link:
                conversation = LocalConversation(
                    agent=worker_agent,
                    secrets=self.parent_conversation.state.secret_registry.secret_sources,
                    workspace=self.parent_conversation.state.workspace.working_dir,
                    persistence_dir=self._persistence_dir,
                    conversation_id=conversation_id,
                    hook_config=factory.definition.hooks,
                    _parent_llm_call_context=(
                        self.parent_conversation.get_llm_call_context()
                    ),
                    mcp_tool_provider=self.parent_conversation._mcp_tool_provider,
                    _mcp_config_from_parent=True,
                    delete_on_close=True,
                    observability_metadata=self._delegate_observability_metadata(
                        task_id=resume, subagent_type=subagent_type, link=link
                    ),
                    observability_tags=["delegate"],
                )

            self._set_confirmation_policy(
                conversation,
                factory.definition.get_confirmation_policy(),
            )

            self._tasks[resume] = self._tasks[resume].model_copy(
                update={
                    "conversation": conversation,
                    "status": TaskStatus.RUNNING,
                }
            )

            return self._tasks[resume]

    def _resume_fork_task(self, saved: Task) -> Task:
        config = saved.fork_config
        assert config is not None
        parent = self.parent_conversation
        agent = (
            type(config.agent).model_validate(
                config.agent.model_dump(context=client_context("plaintext"))
            )
            if config.agent is not None
            else None
        )
        with detached_delegate_context() as link:
            conversation = LocalConversation(
                agent=agent,
                workspace=parent.workspace,
                persistence_dir=self._persistence_dir,
                conversation_id=saved.conversation_id,
                max_iteration_per_run=config.max_iteration_per_run,
                max_budget_per_run=config.max_budget_per_run,
                prompt_cache_key=config.prompt_cache_key,
                _parent_llm_call_context=parent.get_llm_call_context(),
                mcp_tool_provider=parent._mcp_tool_provider,
                _mcp_config_from_parent=True,
                _inherit_runtime=True,
                cipher=parent._cipher,
                profile_store_dir=parent._profile_store.base_dir,
                visualizer=self._sub_visualizer(None, saved.id),
                observability_metadata=self._delegate_observability_metadata(
                    saved.id, "general-purpose", link
                ),
                observability_tags=["delegate"],
            )
        task = saved.model_copy(
            update={"conversation": conversation, "status": TaskStatus.RUNNING}
        )
        self._tasks[task.id] = task
        return task

    def _assert_can_delegate(self) -> None:
        if self.parent_conversation.state.agent_state.get(_FORK_DEPTH, 0) >= 1:
            raise ValueError(
                "Forked tasks cannot start or resume nested sub-agent tasks."
            )

    @staticmethod
    def _tool_schema(conversation: LocalConversation) -> str:
        return json.dumps(
            [
                tool.to_openai_tool(add_security_risk_prediction=True)
                for tool in conversation.agent.tools_map.values()
            ],
            ensure_ascii=False,
        )

    def _create_fork_task(
        self,
        subagent_type: str,
        description: str | None,
        tool_call_id: str | None = None,
    ) -> Task:
        parent = self.parent_conversation
        self._assert_can_delegate()
        if subagent_type not in ("general-purpose", "default"):
            raise ValueError(
                "fork=True uses the parent agent, not a specialized subagent_type."
            )
        if not isinstance(parent.agent, Agent):
            raise ValueError("fork=True requires an OpenHands Agent; use a fresh task.")
        if parent.state.locked() and not parent.state.owned():
            raise ValueError(
                "Fork tasks must be prepared before threaded tool execution."
            )

        with parent.state:
            branch = parent.state.active_branch()
            pending = ConversationState.get_unmatched_actions(branch)
            while pending:
                cut = next(
                    i for i, event in enumerate(branch) if event.id == pending[0].id
                )
                branch = branch[:cut]
                pending = ConversationState.get_unmatched_actions(branch)
            if not branch:
                raise ValueError(
                    "Cannot fork a task without a closed conversation prefix."
                )
            key = parent.get_llm_call_context().prompt_cache_key
            assert key is not None
            config = TaskForkConfig(
                prompt_cache_key=key,
                max_iteration_per_run=parent.max_iteration_per_run,
                max_budget_per_run=parent.max_budget_per_run,
                tool_schema=self._tool_schema(parent),
            )
            with self._tasks_lock:
                task_id, conversation_id = self._generate_ids()
                with detached_delegate_context() as link:
                    if tool_call_id is not None:
                        link = {**link, "tool_call_id": tool_call_id}
                    try:
                        conversation = parent.fork(
                            conversation_id=conversation_id,
                            from_event_id=branch[-1].id,
                            prompt_cache_key=key,
                            persistence_dir=self._persistence_dir,
                            visualizer=self._sub_visualizer(description, task_id),
                            observability_metadata=self._delegate_observability_metadata(
                                task_id, "general-purpose", link
                            ),
                            observability_tags=["delegate"],
                            _inherit_runtime=True,
                        )
                    except BaseException:
                        assert self._persistence_dir is not None
                        shutil.rmtree(
                            self._persistence_dir / conversation_id.hex,
                            ignore_errors=True,
                        )
                        raise
                with conversation.state:
                    conversation.state.agent_state = {
                        **conversation.state.agent_state,
                        _FORK_DEPTH: 1,
                    }
                task = Task(
                    id=task_id,
                    conversation_id=conversation_id,
                    conversation=conversation,
                    status=TaskStatus.RUNNING,
                    fork_config=config,
                )
                config.agent = conversation.agent
                self._tasks[task_id] = task
                return task

    def _sub_visualizer(self, description: str | None, task_id: str):
        visualizer = self.parent_conversation._visualizer
        return (
            visualizer.create_sub_visualizer(description or task_id)
            if visualizer
            else None
        )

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
        self._assert_can_delegate()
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

        with detached_delegate_context() as link:
            return LocalConversation(
                agent=worker_agent,
                secrets=parent.state.secret_registry.secret_sources,
                workspace=parent.state.workspace.working_dir,
                visualizer=visualizer,
                persistence_dir=self._persistence_dir,
                conversation_id=conversation_id,
                max_iteration_per_run=max_iteration_per_run,
                max_budget_per_run=max_budget_per_run,
                hook_config=hook_config,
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

    def _run_task(
        self,
        task: Task,
        prompt: str,
        run_conversation: Callable[[Task, str], None] | None = None,
    ) -> Task:
        """Run a task synchronously."""
        if task.conversation is None:
            raise RuntimeError(f"Task '{task.id}' has no conversation to run.")
        parent = self.parent_conversation

        try:
            start = len(task.conversation.state.events)
            if run_conversation is not None:
                run_conversation(task, prompt)
            else:
                self._send_task_prompt(task.conversation, prompt)
                if task.fork_config is not None:
                    self._check_fork_schema(task)
                    asyncio.run(self._arun_until_finished(task.id, task.conversation))
                else:
                    self._run_until_finished(task.id, task.conversation)
            status = task.conversation.state.execution_status
            if status == ConversationExecutionStatus.FINISHED:
                events = task.conversation.state.events
                result = get_agent_final_response(
                    events[start:] if task.fork_config is not None else events
                )
                task.set_result(result)
                logger.info(f"Task '{task.id}' completed.")
            else:
                # Any non-FINISHED terminal status (run-limit, stuck, paused, ...)
                # is surfaced as an error, not an empty "completed"; the detail
                # keeps partial output so the parent can use/retry it.
                task.set_error(
                    self._run_stop_detail(
                        task.conversation,
                        status,
                        start if task.fork_config is not None else 0,
                    )
                )
                logger.warning(f"Task '{task.id}' stopped: status '{status.value}'.")
        except asyncio.CancelledError:
            task.set_error("Fork task was cancelled.")
        except Exception as e:
            task.set_error(str(e))
            logger.warning(f"Task {task.id} failed with error: {e}")
        finally:
            self._update_parent_metrics(parent, task)
            self._evict_task(task)

        return task

    def _send_task_prompt(self, conversation: LocalConversation, prompt: str) -> None:
        visualizer = self.parent_conversation._visualizer
        sender = getattr(visualizer, "_name", None) if visualizer is not None else None
        conversation.send_message(prompt, sender=sender)

    def _check_fork_schema(self, task: Task) -> None:
        assert task.conversation is not None and task.fork_config is not None
        if self._tool_schema(task.conversation) != task.fork_config.tool_schema:
            raise ValueError(
                "Fork would change the parent's tool schema; use a fresh task."
            )

    async def _arun_until_finished(
        self, task_id: str, conversation: LocalConversation
    ) -> None:
        await conversation.arun()
        while (
            conversation.state.execution_status
            == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        ):
            pending = ConversationState.get_unmatched_actions(
                conversation.state.active_branch()
            )
            if not pending:
                break
            if self._confirmation_handler is None:
                raise ValueError(
                    "Fork task requires confirmation but no handler is configured."
                )
            if self._confirmation_handler(task_id, pending):
                await conversation.arun()
            else:
                conversation.reject_pending_actions("User rejected the actions")
                await conversation.arun()

    @staticmethod
    def _run_stop_detail(
        conversation: LocalConversation,
        status: ConversationExecutionStatus,
        start: int = 0,
    ) -> str:
        """Why a sub-agent stopped without finishing (run-limit, stuck, paused, ...),
        plus any partial output so the parent isn't left with nothing to use."""
        errors = [
            e
            for e in conversation.state.events[start:]
            if isinstance(e, ConversationErrorEvent)
        ]
        reason = (
            errors[-1].detail
            if errors
            else f"Sub-agent stopped without finishing (status: {status.value})."
        )
        partial = get_agent_final_response(conversation.state.events[start:])
        return f"{reason}\nPartial result:\n{partial}" if partial else reason

    def _run_until_finished(
        self, task_id: str, conversation: LocalConversation
    ) -> None:
        """Run a sub-agent conversation to completion, handling confirmations."""
        conversation.run()
        while (
            conversation.state.execution_status
            == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        ):
            pending = ConversationState.get_unmatched_actions(conversation.state.events)
            if not pending:
                break

            if self._confirmation_handler is None or self._confirmation_handler(
                task_id, pending
            ):
                conversation.run()
            else:
                conversation.reject_pending_actions("User rejected the actions")
                conversation.run()

    def _set_confirmation_policy(
        self,
        conversation: LocalConversation,
        confirmation_policy: ConfirmationPolicyBase | None,
    ) -> None:
        """
        Apply permission_mode: explicit mode from definition
        or inherit the parent's policy when None.
        """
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
            self._parent_conversation is not None
            and self._parent_conversation.state.persistence_dir is not None
        )
        if (
            not parent_persists
            and self._persistence_dir is not None
            and self._persistence_dir.exists()
        ):
            shutil.rmtree(self._persistence_dir, ignore_errors=True)

        with self._tasks_lock:
            self._tasks.clear()
