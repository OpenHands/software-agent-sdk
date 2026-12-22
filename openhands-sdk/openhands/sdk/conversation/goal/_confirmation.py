from collections.abc import Sequence
from contextlib import nullcontext

from openhands.sdk.conversation.base import ConversationStateProtocol
from openhands.sdk.conversation.impl.remote_conversation import RemoteState
from openhands.sdk.conversation.state import (
    ConversationExecutionStatus,
    ConversationState,
)
from openhands.sdk.event import Event
from openhands.sdk.security.confirmation_policy import (
    ConfirmationPolicyBase,
    NeverConfirm,
)


def _require_confirmation_off(state: ConversationStateProtocol) -> dict | None:
    info = None
    if isinstance(state, RemoteState):
        info = state.refresh_from_server()
        policy = ConfirmationPolicyBase.model_validate(info["confirmation_policy"])
        status = ConversationExecutionStatus(info["execution_status"])
    else:
        with state if isinstance(state, ConversationState) else nullcontext():
            policy = state.confirmation_policy
            status = state.execution_status
    if not isinstance(policy, NeverConfirm):
        raise ValueError("Turn off confirmation to run a goal.")
    if status == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION:
        raise ValueError("Resolve pending tool approvals before running a goal.")
    return info


def _require_no_pending_actions(events: Sequence[Event]) -> None:
    if ConversationState.get_unmatched_actions(events):
        raise ValueError(
            "Resolve pending tool calls before running a goal. Check for prior "
            "effects before using reject_pending_actions() to discard pending calls."
        )
