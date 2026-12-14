"""Condensation of a conversation's event log.

Condensation is a process on events: a condenser reads the conversation's
view of the event log and, when the history is too long, appends a
``Condensation`` event to that log. It does not need anything from the agent's
reasoning step, so it lives here, next to ``ConversationState``, and the run
loop calls it between agent steps.

The agent only *configures* condensation: ``agent.condenser`` picks the
condenser, and ``agent.llm`` is the model whose context window the condenser
measures against. ``Agent.step()`` builds its
LLM messages from ``state.view``, which already reflects every
``Condensation`` in the log.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from openhands.sdk.context.view import View
from openhands.sdk.event.condenser import Condensation, CondensationRequest
from openhands.sdk.llm.exceptions import (
    LLMContextWindowExceedError,
    LLMMalformedConversationHistoryError,
)
from openhands.sdk.logger import get_logger


if TYPE_CHECKING:
    from openhands.sdk.agent.base import AgentBase
    from openhands.sdk.context.condenser import CondenserBase
    from openhands.sdk.conversation.state import ConversationState
    from openhands.sdk.conversation.types import ConversationCallbackType


logger = get_logger(__name__)

# Errors from the agent's LLM call that condensation can recover from.
RECOVERABLE_BY_CONDENSATION = (
    LLMContextWindowExceedError,
    LLMMalformedConversationHistoryError,
)


def _active_condenser(agent: AgentBase) -> CondenserBase | None:
    if not agent.supports_condenser:
        return None
    return agent.condenser


def _ready_to_condense(state: ConversationState) -> bool:
    """Whether the next agent step would sample the LLM on the current view.

    Mirrors the checks ``Agent.step()`` makes before its LLM call: a step that
    runs pending (confirmed) actions or stops on a hook-blocked user message
    doesn't read the history, so it must not be condensed first. Condensing
    around unmatched actions would also separate their results from their calls.
    """
    last_user_message_id = state.last_user_message_id
    if (
        last_user_message_id is not None
        and last_user_message_id in state.blocked_messages
    ):
        return False
    return not state.get_unmatched_actions(state.active_branch())


def _emit(
    result: View | Condensation,
    view: View,
    condenser: CondenserBase,
    on_event: ConversationCallbackType,
) -> bool:
    if isinstance(result, Condensation):
        on_event(result)
        return True
    if result is not view:
        # The event log is the source of truth for what the agent sees. A
        # condenser that rewrites history has to say so with a Condensation
        # event; a different View returned here is not persisted anywhere.
        logger.warning(
            "%s.condense() returned a new View instead of a Condensation; "
            "the agent reads state.view, so return a Condensation to change "
            "the history it sees.",
            type(condenser).__name__,
        )
    return False


def condense_if_needed(
    state: ConversationState,
    agent: AgentBase,
    on_event: ConversationCallbackType,
) -> bool:
    """Let the condenser look at the event log before the next agent step.

    Returns ``True`` when a ``Condensation`` was appended. The run loop treats
    that as the whole step, exactly as ``Agent.step()`` used to return early
    after emitting it.
    """
    condenser = _active_condenser(agent)
    if condenser is None or not _ready_to_condense(state):
        return False
    # Resolve the routed context window before the condenser picks a token
    # target, so a routed model's real limit drives the first condensation.
    agent.llm.resolve_runtime_metadata()
    view = state.view
    return _emit(
        condenser.condense(view, agent_llm=agent.llm), view, condenser, on_event
    )


async def acondense_if_needed(
    state: ConversationState,
    agent: AgentBase,
    on_event: ConversationCallbackType,
) -> bool:
    """Async variant of :func:`condense_if_needed`."""
    condenser = _active_condenser(agent)
    if condenser is None or not _ready_to_condense(state):
        return False
    await agent.llm.aresolve_runtime_metadata()
    view = state.view
    result = await condenser.acondense(view, agent_llm=agent.llm)
    return _emit(result, view, condenser, on_event)


def request_condensation(
    error: Exception,
    state: ConversationState,
    agent: AgentBase,
    on_event: ConversationCallbackType,
) -> bool:
    """Turn a context-window or malformed-history error into a request.

    Appends a ``CondensationRequest`` and returns ``True`` when the condenser
    can handle it; the next :func:`condense_if_needed` then condenses. Returns
    ``False`` (after logging why) when nothing can recover, and the caller
    re-raises the error.
    """
    condenser = _active_condenser(agent)
    handles = condenser is not None and condenser.handles_condensation_requests()

    if isinstance(error, LLMMalformedConversationHistoryError):
        # The provider rejected the history as structurally invalid (for
        # example, broken tool_use/tool_result pairing). Route this into
        # condensation recovery, but keep the logs distinct from true
        # context-window exhaustion so upstream event-stream bugs stay visible.
        if not handles:
            logger.warning(
                "LLM raised malformed conversation history error but no "
                "condenser can handle condensation requests. This usually "
                "indicates an upstream event-stream or resume bug: "
                f"{error}"
            )
            return False
        logger.warning(
            "LLM raised malformed conversation history error, "
            "triggering condensation retry with condensed history: "
            f"{error}"
        )
        # The incremental view may itself be the source of the malformed
        # history. Re-derive it with full enforcement so the condenser works
        # on a clean view.
        state.rebuild_view()
        on_event(CondensationRequest())
        return True

    if isinstance(error, LLMContextWindowExceedError):
        if not handles:
            log_context_window_exceeded_warning(agent)
            return False
        logger.warning(
            "LLM raised context window exceeded error, triggering condensation"
        )
        on_event(CondensationRequest())
        return True

    return False


def log_context_window_exceeded_warning(agent: AgentBase) -> None:
    """Log a helpful warning when the context window is exceeded unrecoverably."""
    condenser = agent.condenser
    if condenser is None:
        situation = (
            "The LLM's context window has been exceeded, but no condenser is "
            "configured."
        )
        config = f"  • Condenser: None\n  • LLM Model: {agent.llm.model}"
        advice = (
            "To prevent this error, configure a condenser to automatically "
            "summarize\n"
            "conversation history when it gets too long."
        )
    else:
        condenser_type = type(condenser).__name__
        handles_requests = condenser.handles_condensation_requests()
        condenser_config = condenser.model_dump(exclude={"llm"}, exclude_none=True)
        condenser_llm_obj = condenser.get_llm()
        condenser_llm = (
            condenser_llm_obj.model if condenser_llm_obj is not None else "N/A"
        )

        situation = "The LLM's context window has been exceeded."
        config = (
            f"  • Condenser Type: {condenser_type}\n"
            f"  • Handles Condensation Requests: {handles_requests}\n"
            f"  • Condenser LLM: {condenser_llm}\n"
            f"  • Agent LLM Model: {agent.llm.model}\n"
            f"  • Condenser Config: {json.dumps(condenser_config, indent=4)}"
        )
        advice = (
            "Your condenser is configured but does not handle condensation "
            "requests\n"
            "(handles_condensation_requests() returned False).\n"
            "\n"
            "To fix this:\n"
            "  1. Use LLMSummarizingCondenser which handles condensation "
            "requests, OR\n"
            "  2. Implement handles_condensation_requests() in your custom "
            "condenser"
        )

    logger.warning(
        "\n"
        "=" * 80 + "\n"
        "⚠️  CONTEXT WINDOW EXCEEDED ERROR\n"
        "=" * 80 + "\n"
        "\n"
        f"{situation}\n"
        "\n"
        "Current configuration:\n"
        f"{config}\n"
        "\n"
        f"{advice}\n"
        "\n"
        "Example configuration:\n"
        "\n"
        "  from openhands.sdk import Agent, LLM\n"
        "  from openhands.sdk.context.condenser import "
        "LLMSummarizingCondenser\n"
        "\n"
        "  agent = Agent(\n"
        "      llm=LLM(model='your-model'),\n"
        "      condenser=LLMSummarizingCondenser(\n"
        "          llm=LLM(model='your-model'),\n"
        "          max_size=240,\n"
        "          keep_first=2\n"
        "      )\n"
        "  )\n"
        "\n"
        "For more information, see: "
        "https://docs.openhands.dev/sdk/guides/context-condenser\n"
        "=" * 80
    )
