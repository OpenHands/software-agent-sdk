from hashlib import sha256

from openhands.agent_server.event_service import EventService
from openhands.agent_server.exceptions import (
    ConversationAlreadyRunning,
    ServiceInactive,
)
from openhands.agent_server.goal_session import GoalRun
from openhands.sdk.conversation.goal.boundary import (
    at_iteration_limit,
    claim,
    goal_admission,
    made_progress,
    settled_branch,
)
from openhands.sdk.conversation.goal.remote import (
    AdmitGoal,
    GoalRequest,
    InspectGoal,
    RemoteBoundary,
    RunGoal,
    SendGoal,
)
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.errors import Conflict


def _token(*parts: object) -> str:
    return sha256(repr(parts).encode()).hexdigest()


def _apply(service: EventService, request: GoalRequest) -> RemoteBoundary | GoalRun:
    conversation = service.get_conversation()
    if service._closing:
        raise ServiceInactive()
    interrupts = service._explicit_interrupt_generation

    def current() -> bool:
        return (
            not service._closing
            and interrupts == service._explicit_interrupt_generation
        )

    with conversation.state as state:

        def read() -> RemoteBoundary:
            generation = _token(
                service.owner_instance_id,
                service._lease_generation,
                interrupts,
                conversation._goal_generation(),
            )
            return RemoteBoundary(
                revision=_token(generation, conversation._goal_revision()),
                generation=generation,
                start=len(state.events),
            )

        result = read()
        if not current():
            result.reason = "superseded"
        elif isinstance(request, InspectGoal):
            if request.generation != result.generation:
                result.reason = "superseded"
                return result
            branch = settled_branch(conversation, request.inspect_iteration_limit)
            if not isinstance(branch, tuple):
                result.reason = branch
            elif not made_progress(conversation, request.start):
                result.reason = "no_new_work"
            else:
                events, result.boundary = branch
                result.event_ids = tuple(event.id for event in events)
        elif (
            isinstance(request, (RunGoal, SendGoal))
            and request.revision is not None
            and request.revision != result.revision
        ):
            result.reason = "superseded"
        elif reason := goal_admission(conversation):
            result.reason = reason
        elif isinstance(request, AdmitGoal):
            if state.execution_status == ConversationExecutionStatus.PAUSED:
                result.resume_from = "paused"
            elif at_iteration_limit(conversation):
                result.resume_from = "iteration_limit"
            if request.claim_id is not None and not claim(
                conversation, request.claim_id
            ):
                result.reason = "reconciliation_required"
        elif isinstance(request, RunGoal):
            return GoalRun(conversation, conversation._goal_generation())
        else:
            sent, admitted = conversation._send_goal_message(
                request.feedback, resume=request.resume, is_current=current
            )
            result = read()
            result.delivery = sent
            if not admitted:
                result.reason = "superseded" if sent == "delivered" else sent
        return result


async def goal_boundary(service: EventService, request: GoalRequest) -> RemoteBoundary:
    async with service._run_lock:
        if service._active_gateway_runs or any(
            task and not task.done()
            for task in (service._run_task, service._goal_loop_task)
        ):
            result = RemoteBoundary(
                revision="", generation="", start=0, reason="running"
            )
        else:
            result = await service.run_state_op(_apply, service, request)
    if isinstance(result, GoalRun):
        try:
            await service.run(_goal=result)
        except ConversationAlreadyRunning:
            raise Conflict("Conversation already running.")
        return RemoteBoundary(revision="", generation="", start=0)
    if isinstance(request, RunGoal):
        raise Conflict("Goal run was superseded.")
    return result
