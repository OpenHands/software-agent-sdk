"""The ``condense`` tool: the agent decides when to start a fresh context.

The tool is attached only when the agent's condenser is an
``AgentResetCondenser``. Calling it does not clear anything by itself: it
records the agent's request (and its optional message to its future self) as an
ordinary action/observation pair. On the agent's next step the condenser turns
that pair into a ``Condensation``, so the reset is replayed from the event log
like any other condensation and survives a restart between the two steps.
"""

from collections.abc import Sequence
from typing import TYPE_CHECKING, ClassVar, Final, Self

from pydantic import Field
from rich.text import Text

from openhands.sdk.tool.tool import (
    Action,
    Observation,
    ToolAnnotations,
    ToolDefinition,
    ToolExecutor,
)


if TYPE_CHECKING:
    from openhands.sdk.conversation.impl.local_conversation import LocalConversation
    from openhands.sdk.conversation.state import ConversationState


CONDENSE_TOOL_NAME: Final[str] = "condense"
MESSAGE_TO_FUTURE_SELF_MAX_LENGTH: Final[int] = 16_384


class CondenseAction(Action):
    """Request a fresh active context."""

    message_to_future_self: str | None = Field(
        default=None,
        max_length=MESSAGE_TO_FUTURE_SELF_MAX_LENGTH,
        description=(
            "Optional message to your future self, kept verbatim in the fresh "
            "context. Up to 16,384 characters."
        ),
    )

    @property
    def visualize(self) -> Text:
        content = Text()
        content.append("Condense context", style="bold magenta")
        if self.message_to_future_self is not None:
            content.append("\nMessage to future self:\n", style="bold")
            content.append(self.message_to_future_self)
        return content


class CondenseObservation(Observation):
    """Result of a ``condense`` call.

    A successful result is never shown to the model: the reset that follows it
    forgets the call and its result, and carries the message in its notice.
    """

    @property
    def visualize(self) -> Text:
        content = Text()
        content.append(self.text, style="red" if self.is_error else "magenta")
        return content


CONDENSE_DESCRIPTION = """Start a fresh context window, keeping a message to your future self.

You decide when to condense. Context warnings tell you how full the window is, but they never condense for you.

Before calling this tool, save anything you want to recover (progress, decisions, next steps, where things are) with your usual tools, for example in a notes file. This tool does not write notes.

When the call succeeds, your earlier active history is cleared before your next turn. You keep the system prompt, a notice that you condensed, your message_to_future_self exactly as written, and any user messages you have not answered yet. The full conversation remains stored, and your files are untouched.

Make this the only tool call in your response; otherwise nothing is cleared."""  # noqa: E501

CONDENSE_ACCEPTED = (
    "Context condensation accepted. Your active history will be cleared before "
    "your next turn; your message to your future self will be kept."
)
CONDENSE_NOT_SOLE = (
    "Call condense as the only tool in a response. No history was cleared; "
    "finish your other tool calls first, then call condense again."
)
CONDENSE_UNAVAILABLE = (
    "Context condensation is not available: this agent does not use "
    "AgentResetCondenser. No history was cleared."
)


def _is_sole_call(action: CondenseAction, conversation: "LocalConversation") -> bool:
    """Whether ``action`` is the only tool call of the response that made it.

    The agent records every action of a response before running any of them, so
    the response's actions are all in the log by now.
    """
    from openhands.sdk.event import ActionEvent

    events = conversation.state.events
    for index in range(len(events) - 1, -1, -1):
        event = events[index]
        if (
            isinstance(event, ActionEvent)
            and event.tool_name == CONDENSE_TOOL_NAME
            and event.action is not None
            and event.action == action
        ):
            response_id = event.llm_response_id
            siblings = 0
            for other in events:
                if (
                    isinstance(other, ActionEvent)
                    and other.llm_response_id == response_id
                ):
                    siblings += 1
            return siblings == 1
    return False


class CondenseExecutor(ToolExecutor):
    def __call__(
        self,
        action: CondenseAction,
        conversation: "LocalConversation | None" = None,
    ) -> CondenseObservation:
        from openhands.sdk.context.condenser.agent_reset_condenser import (
            AgentResetCondenser,
        )

        if conversation is None or not isinstance(
            conversation.agent.condenser, AgentResetCondenser
        ):
            return CondenseObservation.from_text(CONDENSE_UNAVAILABLE, is_error=True)
        if not _is_sole_call(action, conversation):
            return CondenseObservation.from_text(CONDENSE_NOT_SOLE, is_error=True)
        return CondenseObservation.from_text(CONDENSE_ACCEPTED)


class CondenseTool(ToolDefinition[CondenseAction, CondenseObservation]):
    """Let the agent clear its active context when it is ready.

    Attached automatically when the agent uses ``AgentResetCondenser``.
    """

    user_selectable: ClassVar[bool] = False

    @classmethod
    def create(
        cls,
        conv_state: "ConversationState | None" = None,  # noqa: ARG003
        **params,
    ) -> Sequence[Self]:
        if params:
            raise ValueError("CondenseTool doesn't accept parameters")
        return [
            cls(
                description=CONDENSE_DESCRIPTION,
                action_type=CondenseAction,
                observation_type=CondenseObservation,
                executor=CondenseExecutor(),
                annotations=ToolAnnotations(
                    title="condense",
                    readOnlyHint=True,
                    destructiveHint=False,
                    idempotentHint=False,
                    openWorldHint=False,
                ),
            )
        ]
