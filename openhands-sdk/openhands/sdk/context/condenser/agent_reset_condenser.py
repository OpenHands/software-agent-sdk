"""Agent-controlled context reset.

Instead of a summarizer deciding, at a fixed threshold, what the agent will
remember, the agent decides. As its context fills up it gets advisory
``ContextWarningEvent``s. It saves what it wants to keep (for example to a notes
file, with its usual tools) and calls the ``condense`` tool, optionally with a
message to its future self. On the next step this condenser clears the earlier
active history: the fresh context holds the system prompt, a notice carrying the
agent's message verbatim, and any user input the agent has not answered yet. No
model writes a summary on this path.

If the provider still rejects a request as too long, an optional
``hard_condenser`` summarizes the old history as an emergency fallback, keeping
unanswered user input verbatim.
"""

from collections.abc import Callable, Sequence
from typing import Final

from pydantic import Field, field_validator

from openhands.sdk.context.condenser.base import (
    CondenserBase,
    NoCondensationAvailableException,
)
from openhands.sdk.context.condenser.llm_summarizing_condenser import (
    LLMSummarizingCondenser,
)
from openhands.sdk.context.condenser.utils import get_total_token_count
from openhands.sdk.context.view import View
from openhands.sdk.event import (
    ActionEvent,
    Condensation,
    CondensationSummaryEvent,
    ContextWarningEvent,
    LLMConvertibleEvent,
    MessageEvent,
    ObservationEvent,
    SystemPromptEvent,
)
from openhands.sdk.llm import LLM
from openhands.sdk.logger import get_logger
from openhands.sdk.tool.builtins.condense import CONDENSE_TOOL_NAME, CondenseAction


logger = get_logger(__name__)

DEFAULT_WARNING_THRESHOLDS: Final[tuple[float, ...]] = (0.75, 0.80, 0.85, 0.90)

AGENT_RESET_NOTICE: Final[str] = (
    "The agent triggered context condensation. Your earlier active history has "
    "been cleared; your notes and the stored conversation history remain "
    "available. Take a deep breath. Find and read your notes to regain your "
    "bearings, then continue the user's work. The user may not know what just "
    "happened. Consider whether a brief heads-up or a little joke would help; "
    "use your judgment."
)
MESSAGE_FROM_PAST_SELF_HEADER: Final[str] = "Message from your past self:"
HARD_RESET_NOTICE: Final[str] = (
    "The environment triggered emergency context condensation after the model "
    "provider rejected the context as too long. Earlier active history was "
    "replaced by the summary below. Your notes may be incomplete. Take a deep "
    "breath, read the summary and your notes, and check unfinished user requests "
    "before continuing. The user may not know this happened."
)


def agent_reset_notice(message_to_future_self: str | None) -> str:
    """The text that opens the fresh context after a ``condense`` call."""
    if message_to_future_self is None:
        return AGENT_RESET_NOTICE
    return (
        f"{AGENT_RESET_NOTICE}\n\n{MESSAGE_FROM_PAST_SELF_HEADER}\n"
        f"{message_to_future_self}"
    )


def validate_warning_thresholds(value: tuple[float, ...]) -> tuple[float, ...]:
    if any(not 0.0 < threshold <= 1.0 for threshold in value):
        raise ValueError("Warning thresholds must be in (0, 1].")
    if any(later <= earlier for earlier, later in zip(value, value[1:])):
        raise ValueError("Warning thresholds must be strictly ascending.")
    return value


def _is_user_message(event: LLMConvertibleEvent) -> bool:
    return isinstance(event, MessageEvent) and event.source == "user"


def _is_agent_response(event: LLMConvertibleEvent) -> bool:
    return isinstance(event, ActionEvent) or (
        isinstance(event, MessageEvent) and event.source == "agent"
    )


def _same_response(event: LLMConvertibleEvent, last: LLMConvertibleEvent) -> bool:
    return (
        isinstance(event, ActionEvent)
        and isinstance(last, ActionEvent)
        and event.llm_response_id == last.llm_response_id
    )


def _unanswered_user_messages(
    events: Sequence[LLMConvertibleEvent],
) -> list[LLMConvertibleEvent]:
    """User messages that no response of the agent has seen and answered.

    That is input after the agent's last response (a callback can add some
    between the actions of that response), plus input the last response's
    request missed: a message sent while the model generates is logged before
    the response that never saw it. Reads back only to the response before.
    """
    pending: list[LLMConvertibleEvent] = []
    earlier: list[LLMConvertibleEvent] = []
    last: ActionEvent | MessageEvent | None = None
    for event in reversed(events):
        if _is_user_message(event):
            (pending if last is None else earlier).append(event)
        elif isinstance(event, (ActionEvent, MessageEvent)) and _is_agent_response(
            event
        ):
            if last is None:
                last = event
            elif _same_response(event, last):
                pending.extend(earlier)
                earlier.clear()
            else:
                break
    if last is not None:
        unseen = set(last.unseen_user_message_ids)
        pending.extend(event for event in earlier if event.id in unseen)
    pending.reverse()
    return pending


def _last_index(
    events: Sequence[LLMConvertibleEvent],
    match: Callable[[LLMConvertibleEvent], bool],
    stop: Callable[[LLMConvertibleEvent], bool],
    end: int | None = None,
) -> int | None:
    """Index of the last event before ``end`` that matches.

    Reads back only until a ``stop`` event, so a step never walks the history.
    """
    start = len(events) if end is None else end
    for index in range(start - 1, -1, -1):
        if match(events[index]):
            return index
        if stop(events[index]):
            return None
    return None


def _agent_reset(view: View) -> Condensation | None:
    """The condensation a successful ``condense`` call asks for, if one is due.

    The call and its result are forgotten too, so the reset happens once; the
    message to the future self lives on in the notice. Retaining the call itself
    would keep a thinking block whose signature is bound to the history being
    removed, which Anthropic rejects.
    """
    events = view.events
    observation_index = _last_index(
        events,
        lambda event: (
            isinstance(event, ObservationEvent)
            and event.tool_name == CONDENSE_TOOL_NAME
        ),
        stop=lambda event: not _is_user_message(event),
    )
    if observation_index is None:
        return None
    observation = events[observation_index]
    assert isinstance(observation, ObservationEvent)
    if observation.observation.is_error:
        return None
    action_index = _last_index(
        events,
        lambda event: event.id == observation.action_id,
        stop=_is_agent_response,
        end=observation_index,
    )
    if action_index is None:
        return None
    action = events[action_index]
    if not isinstance(action, ActionEvent) or not isinstance(
        action.action, CondenseAction
    ):
        return None

    before = events[:action_index]
    system = [event for event in before if isinstance(event, SystemPromptEvent)]
    unanswered = _unanswered_user_messages(before)
    kept = {event.id for event in (*system, *unanswered)}
    kept.update(
        event.id
        for event in events[action_index + 1 : observation_index]
        if _is_user_message(event)
    )
    kept.update(event.id for event in events[observation_index + 1 :])
    return Condensation(
        forgotten_event_ids={event.id for event in events if event.id not in kept},
        summary=agent_reset_notice(action.action.message_to_future_self),
        summary_offset=len(system) + len(unanswered),
        llm_response_id=action.llm_response_id,
    )


class AgentResetCondenser(CondenserBase):
    """Let the agent clear its own context when it is ready.

    Selecting this condenser attaches the ``condense`` tool to the agent and
    turns on advisory context warnings. Ordinary steps leave the view unchanged:
    nothing is summarized or dropped until the agent calls ``condense``, or,
    with ``hard_condenser`` set, until the provider rejects the context as too
    long.
    """

    warning_thresholds: tuple[float, ...] = Field(
        default=DEFAULT_WARNING_THRESHOLDS,
        description=(
            "Fractions of the model's input-token limit at which the agent gets "
            "an advisory context warning, once per threshold per context window."
        ),
    )
    hard_condenser: LLMSummarizingCondenser | None = Field(
        default=None,
        description=(
            "Emergency fallback used only when the provider rejects the context "
            "as too long (or as malformed history), or when the host forces a "
            "condensation. Only its LLM and hard_context_reset_* settings are "
            "used. Without it, such errors end the run with history intact."
        ),
    )

    @field_validator("warning_thresholds")
    @classmethod
    def _validate_thresholds(cls, value: tuple[float, ...]) -> tuple[float, ...]:
        return validate_warning_thresholds(value)

    def handles_condensation_requests(self) -> bool:
        return self.hard_condenser is not None

    def get_llm(self) -> LLM | None:
        return self.hard_condenser.llm if self.hard_condenser is not None else None

    def condense(self, view: View, agent_llm: LLM | None = None) -> View | Condensation:
        reset = _agent_reset(view)
        if reset is not None:
            return reset
        if self.hard_condenser is None or not view.unhandled_condensation_request:
            return view
        system, eligible = self._emergency_split(view)
        condensation = self.hard_condenser.hard_context_reset(
            View(events=[*system, *eligible]), agent_llm=agent_llm
        )
        return self._emergency_condensation(condensation, len(system))

    async def acondense(
        self, view: View, agent_llm: LLM | None = None
    ) -> View | Condensation:
        reset = _agent_reset(view)
        if reset is not None:
            return reset
        if self.hard_condenser is None or not view.unhandled_condensation_request:
            return view
        system, eligible = self._emergency_split(view)
        condensation = await self.hard_condenser.ahard_context_reset(
            View(events=[*system, *eligible]), agent_llm=agent_llm
        )
        return self._emergency_condensation(condensation, len(system))

    @staticmethod
    def _emergency_split(
        view: View,
    ) -> tuple[list[LLMConvertibleEvent], list[LLMConvertibleEvent]]:
        """Split the view into the system prompt and the history to summarize.

        Unanswered user input stays out of both, so it is kept verbatim after
        the summary.
        """
        unanswered_ids = {e.id for e in _unanswered_user_messages(view.events)}
        system: list[LLMConvertibleEvent] = [
            e for e in view.events if isinstance(e, SystemPromptEvent)
        ]
        eligible = [
            event
            for event in view.events
            if not isinstance(event, SystemPromptEvent)
            and event.id not in unanswered_ids
        ]
        # Summarizing only an earlier summary frees nothing; the provider would
        # reject the next request again and every retry would be a paid call.
        if all(isinstance(event, CondensationSummaryEvent) for event in eligible):
            raise NoCondensationAvailableException(
                "The context is still too long after emergency condensation and "
                "there is no older history left to summarize. History is intact."
            )
        return system, eligible

    @staticmethod
    def _emergency_condensation(
        condensation: Condensation | None, summary_offset: int
    ) -> Condensation:
        if condensation is None or not (condensation.summary or "").strip():
            raise NoCondensationAvailableException(
                "Emergency condensation did not produce a usable summary. "
                "History is intact."
            )
        return condensation.model_copy(
            update={
                "summary": f"{HARD_RESET_NOTICE}\n\n{condensation.summary}",
                "summary_offset": summary_offset,
            }
        )

    def context_warning(self, view: View, llm: LLM) -> ContextWarningEvent | None:
        """A warning for the highest threshold newly crossed in this window.

        Warnings already in the view (the current context window) are not
        repeated; a reset forgets them, so the next window starts fresh.
        """
        limit = llm.effective_max_input_tokens
        if not limit:
            return None
        tokens = get_total_token_count(view.events, llm)
        crossed = [t for t in self.warning_thresholds if tokens >= t * limit]
        if not crossed:
            return None
        warned = max(
            (e.threshold for e in view.events if isinstance(e, ContextWarningEvent)),
            default=0.0,
        )
        if crossed[-1] <= warned:
            return None
        return ContextWarningEvent(
            threshold=crossed[-1], input_tokens=tokens, input_limit=limit
        )
