"""The ``ask_user`` tool's name, and how its answers were once recorded.

Requests for the user's input, ``ask_user`` questions among them, and their
answers live in :mod:`openhands.sdk.event.user_input`.
"""

from typing import Final

from pydantic import Field, model_validator
from rich.text import Text

from openhands.sdk.event.base import Event
from openhands.sdk.event.types import EventID, SourceType


ASK_USER_TOOL_NAME: Final[str] = "ask_user"
"""Name of the tool registered by ``openhands.tools.ask_user``."""


class AskUserAnswerEvent(Event):
    """How a card answer was recorded before :class:`UserInputAnswerEvent`.

    Kept so conversations that hold one still load; nothing writes it now.
    """

    source: SourceType = "user"
    ask_id: EventID = Field(description="The `ask_user` call answered.")
    option_index: int | None = Field(
        default=None, ge=0, description="The option picked, counted from 0."
    )
    option_label: str | None = Field(
        default=None, description="The picked option's label, as it was shown."
    )
    text: str | None = Field(
        default=None, description="The user's own words, when they added any."
    )

    @model_validator(mode="after")
    def _option_or_text(self) -> "AskUserAnswerEvent":
        if self.option_index is None and not (self.text or "").strip():
            raise ValueError("An answer picks an option, gives text, or both.")
        return self

    @property
    def visualize(self) -> Text:
        picked = self.option_label or ""
        words = f" — {self.text}" if self.text else ""
        return Text(f"Answered: {picked}{words}".strip(), style="bold")
