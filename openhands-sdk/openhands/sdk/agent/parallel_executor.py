"""Parallel tool execution for agent.

This module provides utilities for executing multiple tool calls concurrently
with a configurable per-agent concurrency limit and resource-level locking.

Resource locking (via ``ResourceLockManager``) ensures that tools operating on
the same shared state (files, terminal session, browser, …) are serialized,
while tools touching *different* resources can run concurrently.

.. warning:: Thread safety of individual tools

   When ``tool_concurrency_limit > 1``, multiple tools run in parallel
   threads sharing the same ``conversation`` object. The executor uses
   ``ResourceLockManager`` to serialize access to shared resources, but
   tools must correctly implement ``declared_resources()`` for this
   to be effective.
"""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Lock
from typing import TYPE_CHECKING
from uuid import uuid4

from openhands.sdk.conversation.cancellation import CancellationToken
from openhands.sdk.conversation.resource_lock_manager import ResourceLockManager
from openhands.sdk.event.error_classification import (
    AGENT_OUTCOME,
    ErrorClassification,
    FailureKind,
)
from openhands.sdk.event.llm_convertible import AgentErrorEvent, ObservationEvent
from openhands.sdk.event.tool_outcomes import tool_outcome_status
from openhands.sdk.logger import get_logger
from openhands.sdk.observability.laminar import record_tool_result
from openhands.sdk.observability.trajectory_capture import (
    active_capture,
    bind_tool_execution,
)
from openhands.sdk.observability.utils import extract_action_name


if TYPE_CHECKING:
    from openhands.sdk.event.base import Event
    from openhands.sdk.event.llm_convertible import ActionEvent
    from openhands.sdk.tool.tool import DeclaredResources, ToolDefinition

logger = get_logger(__name__)

#: Unexpected internal failure - should surface as a diagnostic, not an outcome.
_INTERNAL = ErrorClassification(kind=FailureKind.INTERNAL, retryable=False)


class _ToolBatchCancelled(asyncio.CancelledError):
    def __init__(self, results_by_id: dict[str, list[Event]]) -> None:
        super().__init__()
        self.results_by_id = results_by_id


class ParallelToolExecutor:
    """Executes a batch of tool calls concurrently with resource locking.

    Each instance has its own thread pool, concurrency limit, and
    ``ResourceLockManager``, so nested execution (e.g., subagents) cannot
    deadlock the parent.
    """

    def __init__(
        self,
        max_workers: int = 1,
        lock_manager: ResourceLockManager | None = None,
    ) -> None:
        self._max_workers = max_workers
        self._lock_manager = lock_manager or ResourceLockManager()

    def execute_batch(
        self,
        action_events: Sequence[ActionEvent],
        tool_runner: Callable[[ActionEvent], list[Event]],
        tools: dict[str, ToolDefinition] | None = None,
        cancel_token: CancellationToken | None = None,
        span_owner: object | None = None,
        *,
        on_execution: Callable[[str, str], None] | None = None,
    ) -> list[list[Event]]:
        """Execute a batch of action events concurrently.

        Args:
            action_events: Sequence of ActionEvent objects to execute.
            tool_runner: A callable that takes an ActionEvent and returns
                        a list of Event objects produced by the execution.
            tools: Optional mapping of tool name to ToolDefinition used
                   to derive resource keys for locking. When *None*,
                   locking is skipped (backward-compatible).
            cancel_token: If set and cancelled, pending tool calls are
                          skipped and return a synthetic error event.
            span_owner: Object carrying the conversation root span for
                        synthetic cancellation results.

        Returns:
            List of event lists in the same order as the input action_events.
        """
        if not action_events:
            return []

        def _resolve(ae: ActionEvent) -> ToolDefinition | None:
            return tools.get(ae.tool_name) if tools else None

        if len(action_events) == 1 or self._max_workers == 1:
            return [
                self._run_safe(
                    action,
                    tool_runner,
                    _resolve(action),
                    cancel_token,
                    span_owner,
                    on_execution=on_execution,
                )
                for action in action_events
            ]

        with ThreadPoolExecutor(max_workers=self._max_workers) as executor:
            # submit() itself propagates no contextvars; a fresh copy per task
            # because one Context cannot be entered by two threads.
            futures = [
                executor.submit(
                    contextvars.copy_context().run,
                    self._run_safe,
                    action,
                    tool_runner,
                    _resolve(action),
                    cancel_token,
                    span_owner,
                    on_execution=on_execution,
                )
                for action in action_events
            ]

        return [future.result() for future in futures]

    async def aexecute_batch(
        self,
        action_events: Sequence[ActionEvent],
        tool_runner: Callable[[ActionEvent], list[Event]],
        tools: dict[str, ToolDefinition] | None = None,
        cancel_token: CancellationToken | None = None,
        span_owner: object | None = None,
        *,
        on_execution: Callable[[str, str], None] | None = None,
    ) -> list[list[Event]]:
        """Execute a batch asynchronously and retain completed results on interrupt."""
        if not action_events:
            return []

        completed: dict[str, list[Event]] = {}
        completed_lock = Lock()
        interrupted = False
        submitted: list[
            tuple[ActionEvent, Future[list[Event]], ToolDefinition | None]
        ] = []
        serial = len(action_events) == 1 or self._max_workers == 1
        # Default-pool workers can be waiting on the state lock held by arun().
        pool = ThreadPoolExecutor(
            max_workers=1 if serial else self._max_workers,
            thread_name_prefix="aexecute_seq" if serial else "aexecute_batch",
        )

        def record_result(action: ActionEvent, events: list[Event]) -> bool:
            with completed_lock:
                # The token is signalled before the task receives cancellation.
                accepted = not interrupted and (
                    cancel_token is None or not cancel_token.is_cancelled
                )
                if accepted:
                    completed[action.id] = events
                return accepted

        def submit(action: ActionEvent) -> asyncio.Future[list[Event]]:
            tool = tools.get(action.tool_name) if tools else None
            ctx = contextvars.copy_context()

            def run() -> list[Event]:
                return ctx.run(
                    self._run_safe,
                    action,
                    tool_runner,
                    tool,
                    cancel_token,
                    span_owner,
                    on_result=record_result,
                    on_execution=on_execution,
                )

            future = pool.submit(run)
            submitted.append((action, future, tool))
            return asyncio.wrap_future(future)

        try:
            if serial:
                return [await submit(action) for action in action_events]
            return list(
                await asyncio.gather(*(submit(action) for action in action_events))
            )
        except asyncio.CancelledError as exc:
            with completed_lock:
                interrupted = True
            if (capture := active_capture()) is not None:
                pending = [a.id for a in action_events if a.id not in completed]
                started = {
                    action.id
                    for action, future, _ in submitted
                    if future.running() or (future.done() and not future.cancelled())
                }
                capture.append(
                    "tool_batch_interrupted",
                    {
                        "interrupt_id": uuid4().hex,
                        "pending_action_ids": pending,
                        "uncertain_action_ids": [a for a in pending if a in started],
                    },
                )
            raise _ToolBatchCancelled(completed) from exc
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
            if interrupted:
                for _, future, tool in submitted:
                    if (
                        future.running()
                        and tool is not None
                        and tool.executor is not None
                    ):
                        try:
                            tool.executor.interrupt()
                        except Exception:
                            logger.debug(
                                "executor.interrupt() failed for '%s'",
                                tool.name,
                                exc_info=True,
                            )

    @staticmethod
    def _cancelled_error(
        action: ActionEvent, span_owner: object | None = None
    ) -> list[Event]:
        """Return a synthetic error for a tool call skipped due to cancellation."""
        error = AgentErrorEvent(
            error="Tool call cancelled by interrupt.",
            cancelled=True,
            tool_name=action.tool_name,
            tool_call_id=action.tool_call_id,
            classification=AGENT_OUTCOME,
            action_id=action.id,
        )
        record_tool_result(
            span_owner if span_owner is not None else action,
            name=extract_action_name(action),
            tool_call_id=action.tool_call_id,
            tool_input=action.action,
            tool_output=error.to_llm_message(),
        )
        return [error]

    def _run_safe(
        self,
        action: ActionEvent,
        tool_runner: Callable[[ActionEvent], list[Event]],
        tool: ToolDefinition | None = None,
        cancel_token: CancellationToken | None = None,
        span_owner: object | None = None,
        *,
        on_result: Callable[[ActionEvent, list[Event]], bool] | None = None,
        on_execution: Callable[[str, str], None] | None = None,
    ) -> list[Event]:
        """Run tool_runner with resource locking.

        Converts exceptions to ``AgentErrorEvent``.
        If *cancel_token* is set before the tool begins, the call is
        skipped and a synthetic error is returned.

        Locking strategy:

        - ``declared=False`` → ``tool:<name>`` mutex.
        - ``declared=True``, empty keys → no locking.
        - ``declared=True``, keys present → lock those resources.
        """
        capture = active_capture()
        execution_id: str | None = None
        cancelled = cancel_token is not None and cancel_token.is_cancelled
        if cancelled:
            logger.info(
                "Skipping tool '%s' -- cancelled before execution",
                action.tool_name,
            )
            results = self._cancelled_error(action, span_owner)
        else:
            execute = tool_runner
            if capture is not None:

                def execute_with_start(action: ActionEvent) -> list[Event]:
                    nonlocal execution_id
                    execution_id = uuid4().hex
                    capture.append(
                        "tool_start",
                        {"action_id": action.id, "execution_id": execution_id},
                    )
                    if on_execution is not None:
                        on_execution(action.id, execution_id)
                    with bind_tool_execution(action.action, action.id, execution_id):
                        return tool_runner(action)

                execute = execute_with_start
            results = self._run_locked(action, execute, tool, cancel_token)
            if results is None:
                cancelled = True
                results = self._cancelled_error(action, span_owner)
        late = on_result is not None and not on_result(action, results)
        if capture is not None and not (late and cancelled):
            for result in results:
                if isinstance(result, (AgentErrorEvent, ObservationEvent)):
                    status = tool_outcome_status(result)
                    capture.append_tool_result(
                        action.id, status, result, execution_id=execution_id, late=late
                    )
        return results

    def _run_locked(
        self,
        action: ActionEvent,
        tool_runner: Callable[[ActionEvent], list[Event]],
        tool: ToolDefinition | None,
        cancel_token: CancellationToken | None = None,
    ) -> list[Event] | None:
        try:
            if tool is None:
                return tool_runner(action)

            resources = self._extract_declared_resources(action, tool)
            lock_keys = self._resolve_lock_keys(resources, tool)
            if not lock_keys:
                return tool_runner(action)
            with self._lock_manager.lock(*lock_keys):
                if cancel_token is not None and cancel_token.is_cancelled:
                    return None
                return tool_runner(action)

        except ValueError as e:
            logger.info(f"Tool error in '{action.tool_name}': {e}")
            return [
                AgentErrorEvent(
                    error=f"Error executing tool '{action.tool_name}': {e}",
                    action_id=action.id,
                    tool_name=action.tool_name,
                    tool_call_id=action.tool_call_id,
                    classification=AGENT_OUTCOME,
                )
            ]
        except Exception as e:
            logger.error(
                f"Unexpected error in tool '{action.tool_name}': {e}",
                exc_info=True,
            )
            return [
                AgentErrorEvent(
                    error=f"Error executing tool '{action.tool_name}': {e}",
                    action_id=action.id,
                    tool_name=action.tool_name,
                    tool_call_id=action.tool_call_id,
                    classification=_INTERNAL,
                )
            ]

    @staticmethod
    def _extract_declared_resources(
        action: ActionEvent,
        tool: ToolDefinition,
    ) -> DeclaredResources | None:
        """Call ``tool.declared_resources()`` if the action is parsed."""
        parsed_action = action.action
        return tool.declared_resources(parsed_action) if parsed_action else None

    @staticmethod
    def _resolve_lock_keys(
        resources: DeclaredResources | None,
        tool: ToolDefinition,
    ) -> list[str]:
        """Turn declared resources into lock keys.

        Returns an empty list when no locking is needed.
        """
        if resources is None or not resources.declared:
            return [f"tool:{tool.name}"]
        return list(resources.keys)
