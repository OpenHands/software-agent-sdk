"""Task tool executor.

This module contains the TaskExecutor class,
which serves as a bridge between the tool interface
and the TaskManager. It translates a TaskAction into
a blocking sub-agent execution and returns a
TaskObservation containing either the task result or an error.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Generator
from contextlib import contextmanager

from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.logger import get_logger
from openhands.sdk.tool.tool import ToolExecutor
from openhands.tools.task.definition import TaskAction, TaskObservation
from openhands.tools.task.manager import Task, TaskManager, TaskStatus


logger = get_logger(__name__)


class TaskExecutor(ToolExecutor):
    """Executor for the Task tool (blocking only)."""

    def __init__(
        self,
        manager: TaskManager,
        prepared_task: Task | None = None,
        preparation_error: str | None = None,
    ):
        self._manager = manager
        self._prepared_task = prepared_task
        self._preparation_error = preparation_error
        self._run_lock = threading.Lock()
        self._started = False
        self._cancel_requested = False
        self._running_task: asyncio.Task | None = None

    @contextmanager
    def prepare(
        self,
        action: TaskAction,
        conversation: LocalConversation | None,
        tool_call_id: str | None,
    ) -> Generator[TaskExecutor]:
        if not action.fork and not action.resume:
            yield self
            return
        task: Task | None = None
        try:
            if action.fork and action.resume:
                raise ValueError(
                    "fork selects a new task; it cannot be combined with resume."
                )
            if conversation is not None:
                self._manager.attach_parent(conversation)
            if action.resume:
                with self._manager._tasks_lock:
                    saved = self._manager._tasks.get(action.resume)
                if saved is not None and saved.fork_config is not None:
                    task = self._manager._resume_task(
                        action.resume, action.subagent_type
                    )
            else:
                task = self._manager._create_fork_task(
                    action.subagent_type, action.description, tool_call_id
                )
        except Exception as exc:
            yield TaskExecutor(self._manager, preparation_error=str(exc))
            return
        if task is None:
            yield self
            return
        prepared = TaskExecutor(self._manager, prepared_task=task)
        try:
            yield prepared
        finally:
            with prepared._run_lock:
                prepared._cancel_requested = True
                started = prepared._started
                running = prepared._running_task
                if running is not None:
                    running.get_loop().call_soon_threadsafe(running.cancel)
            if not started:
                task.set_error("Fork task was cancelled before execution.")
                self._manager._evict_task(task)

    async def _arun_prepared(self, task: Task, prompt: str) -> None:
        with self._run_lock:
            self._running_task = asyncio.current_task()
            cancelled = self._cancel_requested
        try:
            if cancelled:
                raise asyncio.CancelledError
            assert task.conversation is not None
            self._manager._send_task_prompt(task.conversation, prompt)
            self._manager._check_fork_schema(task)
            await self._manager._arun_until_finished(task.id, task.conversation)
        finally:
            with self._run_lock:
                self._running_task = None

    def _run_prepared(self, task: Task, prompt: str) -> None:
        asyncio.run(self._arun_prepared(task, prompt))

    def __call__(
        self,
        action: TaskAction,
        conversation: LocalConversation | None = None,
    ) -> TaskObservation:
        try:
            if self._preparation_error is not None:
                raise ValueError(self._preparation_error)
            if self._prepared_task is not None:
                with self._run_lock:
                    self._started = True
                    cancelled = self._cancel_requested
                if cancelled:
                    raise ValueError("Fork task was cancelled before execution.")
                task = self._manager._run_task(
                    self._prepared_task, action.prompt, self._run_prepared
                )
            else:
                task = self._manager.start_task(
                    prompt=action.prompt,
                    subagent_type=action.subagent_type,
                    description=action.description,
                    resume=action.resume,
                    conversation=conversation,
                    fork=action.fork,
                )
            match task.status:
                case TaskStatus.COMPLETED:
                    return TaskObservation.from_text(
                        text=task.result or "Task completed with no result.",
                        task_id=task.id,
                        subagent=action.subagent_type,
                        status=task.status,
                    )
                case TaskStatus.ERROR:
                    return TaskObservation.from_text(
                        text=task.error or "Task failed.",
                        task_id=task.id,
                        subagent=action.subagent_type,
                        status=task.status,
                        is_error=True,
                    )
                case _:
                    # this should never happen
                    raise RuntimeError(f"Unknown task status: {task.status}")
        except Exception as e:
            logger.error(f"Task execution failed: {e}", exc_info=True)
            return TaskObservation.from_text(
                text=f"Failed to execute task: {str(e)}",
                task_id="unknown",
                subagent=action.subagent_type,
                status="error",
                is_error=True,
            )

    def close(self) -> None:
        self._manager.close()
