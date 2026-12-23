"""What in a conversation waits on the user, and the user's answers.

A request for the user's input is a :class:`UserInputRequest` (see
:mod:`openhands.sdk.user_input`). The agent's ``ask_user`` call is one: the
call itself holds the question, and it must stay in the log anyway, paired
with its result, for the model's history to be valid. So no other event
records it; :func:`request_from_ask_user` reads the request from the call.

A request is *pending* until a message of the user's own comes after it.
Because that is read from the event log, a restart cannot lose a request or
leave it half-answered: an answer saves a :class:`UserInputAnswerEvent` and
then the message the agent reads, and only that message closes the request,
so a process that dies between the two leaves it pending and the answer can
be sent again.

The user answers either way:

- on the card, which a client sends to
  ``POST /api/conversations/{id}/user_input/{request_id}/answer``. That
  records a :class:`UserInputAnswerEvent` and a user message, built by
  :func:`answer_message_text`, which starts the agent's next turn;
- by writing in the chat. That is an ordinary message; it closes the request
  as answered in words.

Messages relayed from other conversations carry a ``sender`` and do not close
a request: only the user can answer it. A ``/goal`` loop stops when the agent
asks, rather than sending its next round over the question.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from pydantic import Field
from rich.text import Text

from openhands.sdk.event.ask_user import ASK_USER_TOOL_NAME
from openhands.sdk.event.base import Event
from openhands.sdk.event.llm_convertible import (
    ActionEvent,
    MessageEvent,
    ObservationEvent,
)
from openhands.sdk.event.types import EventID, SourceType
from openhands.sdk.user_input import (
    AnswerValue,
    AskedByAgent,
    ChoiceInput,
    Form,
    FormRequest,
    Option,
    SecretInput,
    TextInput,
    UserInputAnswer,
    UserInputRequest,
)


ANSWER_HEADER_PREFIX: Final[str] = "[Answer to your question"
"""Opening of the message an answer becomes, so clients can recognise it."""

ASK_USER_CHOICE: Final[str] = "choice"
"""The field of an ``ask_user`` request that holds the picked option."""

ASK_USER_WORDS: Final[str] = "words"
"""The field of an ``ask_user`` request for the user's own words."""


class UserInputAnswerEvent(Event):
    """The user answered a pending request on its card.

    It is recorded just before the user message that carries the answer to
    the agent, so clients can show the card as answered. The LLM never sees
    this event; it reads that message.
    """

    source: SourceType = "user"
    request_id: EventID = Field(description="The request answered.")
    answer: UserInputAnswer

    @property
    def visualize(self) -> Text:
        content = self.answer.content or {}
        shown = ", ".join(f"{v}" for v in content.values())
        return Text(f"Answered ({self.answer.action}) {shown}".strip(), style="bold")


@dataclass(frozen=True)
class PendingUserInput:
    """A request the user has not answered yet."""

    request_id: EventID
    request: UserInputRequest
    asked_at: str
    """The timestamp of the event that asked."""

    @property
    def message(self) -> str:
        return self.request.request.message

    @property
    def form(self) -> Form | None:
        request = self.request.request
        return request.form if isinstance(request, FormRequest) else None

    @property
    def choice(self) -> ChoiceInput | None:
        """The form's pick-one field, when it has exactly one."""
        if self.form is None:
            return None
        choices = [
            f for f in self.form.properties.values() if isinstance(f, ChoiceInput)
        ]
        return choices[0] if len(choices) == 1 else None


def is_from_user(event: Event) -> bool:
    """Whether an event is the user's own message, the only thing that closes
    a request.

    Messages relayed from another conversation carry a ``sender``; the user's
    own messages have none. A :class:`UserInputAnswerEvent` does not close the
    request by itself: the message saved right after it does.
    """
    return (
        isinstance(event, MessageEvent)
        and event.source == "user"
        and event.sender is None
    )


def request_from_ask_user(action_event: ActionEvent) -> UserInputRequest | None:
    """The request an ``ask_user`` call makes, whether or not it is answered.

    The options become a pick-one field whose values are their labels, with
    each consequence as the option's description; the user's own words are an
    optional text field beside it.
    """
    if action_event.tool_name != ASK_USER_TOOL_NAME or action_event.action is None:
        return None
    # The action type lives in openhands-tools; read its fields as data.
    data = action_event.action.model_dump()
    question = data.get("question")
    raw_options = data.get("options") or []
    if not isinstance(question, str) or not question.strip() or not raw_options:
        return None
    options = [
        Option(
            const=str(o["label"]),
            title=str(o["label"]),
            description=o.get("consequence") or None,
        )
        for o in raw_options
    ]
    recommended = data.get("recommended")
    if not isinstance(recommended, int) or not 0 <= recommended < len(options):
        recommended = None
    for_conversation = data.get("for_conversation")
    try:
        choice = ChoiceInput(
            options=options,
            recommended=None if recommended is None else options[recommended].const,
        )
    except ValueError:
        return None  # an older call with two options of the same label
    return UserInputRequest(
        asked_by=AskedByAgent(tool=ASK_USER_TOOL_NAME),
        action_id=action_event.id,
        request=FormRequest(
            message=question,
            form=Form(
                properties={
                    ASK_USER_CHOICE: choice,
                    ASK_USER_WORDS: TextInput(
                        title="Or in your own words", multiline=True
                    ),
                }
            ),
        ),
        for_conversation=for_conversation
        if isinstance(for_conversation, str) and for_conversation.strip()
        else None,
    )


def pending_from_action(action_event: ActionEvent) -> PendingUserInput | None:
    """The request an agent's call makes, as if it were still pending."""
    request = request_from_ask_user(action_event)
    if request is None:
        return None
    return PendingUserInput(
        request_id=action_event.id,
        request=request,
        asked_at=action_event.timestamp,
    )


def find_pending_user_input(events: Sequence[Event]) -> PendingUserInput | None:
    """The latest request waiting on the user, unless the user answered it.

    Args:
        events: The conversation's events, oldest first (its active branch).
    """
    return find_pending_user_input_back(reversed(events))


def find_pending_user_input_back(
    events_newest_first: Iterable[Event],
) -> PendingUserInput | None:
    """:func:`find_pending_user_input` over the events newest first, in one pass.

    It stops at the user's latest message or at the request, so a caller that
    walks the log back lazily (``state.walk_back()``) reads only that far.
    """
    asked_action_id: EventID | None = None
    # The message saved after a card's answer closes the request, also when
    # the server delivers it for a project's coordinator, whose card the user
    # answered: that message carries the coordinator as its ``sender``.
    message_after = False
    for event in events_newest_first:
        if asked_action_id is not None:
            # The question's call comes before its observation.
            if isinstance(event, ActionEvent) and event.id == asked_action_id:
                return pending_from_action(event)
            continue
        if is_from_user(event):
            return None
        if isinstance(event, MessageEvent) and event.source == "user":
            message_after = True
        elif isinstance(event, UserInputAnswerEvent) and message_after:
            return None
        if (
            isinstance(event, ObservationEvent)
            and event.tool_name == ASK_USER_TOOL_NAME
            and not event.observation.is_error
        ):
            asked_action_id = event.action_id
    return None


def answer_message_text(pending: PendingUserInput, answer: UserInputAnswer) -> str:
    """The message the agent reads for an answer given on the card."""
    lines = [f'{ANSWER_HEADER_PREFIX}: "{pending.message}"]']
    if answer.action == "decline":
        lines.append("The user skipped this question: decide yourself and go on.")
    elif answer.action == "cancel":
        lines.append("The user closed the question without answering.")
    elif pending.form is not None:
        lines += _content_lines(pending.form, answer.content or {})
    return "\n".join(lines)


def _content_lines(form: Form, content: Mapping[str, AnswerValue]) -> list[str]:
    lines: list[str] = []
    for key, field in form.properties.items():
        value = content.get(key)
        if value is None or value == "":
            continue
        if isinstance(field, ChoiceInput):
            values = [o.const for o in field.options]
            option = field.options[values.index(str(value))]
            lines.append(f"Option {values.index(option.const) + 1}: {option.title}")
        elif isinstance(field, SecretInput):
            lines.append(f"Saved the secret as {value}.")
        elif key == ASK_USER_WORDS:
            lines.append(str(value).strip())
        else:
            lines.append(f"{field.title or key}: {value}")
    return lines
