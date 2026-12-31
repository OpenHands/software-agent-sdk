from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Self

from pydantic import ConfigDict, Field

from openhands.sdk.tool import (
    Action,
    MemoryRecordingTool,
    Observation,
    ToolExecutor,
    current_tool_call,
    register_tool,
)
from openhands.sdk.utils.redact import (
    redact_text_secrets,
    redact_url_credentials_in_text,
)
from openhands.tools.record_daily_note.impl import save_note


if TYPE_CHECKING:
    from openhands.sdk import LocalConversation
    from openhands.sdk.conversation.state import ConversationState


class RecordDailyNoteAction(Action):
    model_config = ConfigDict(hide_input_in_errors=True)
    note: str = Field(min_length=1, max_length=4096, description="One project finding.")


class RecordDailyNoteObservation(Observation):
    pass


class RecordDailyNoteExecutor(
    ToolExecutor[RecordDailyNoteAction, RecordDailyNoteObservation]
):
    def __call__(
        self,
        action: RecordDailyNoteAction,
        conversation: LocalConversation | None = None,
    ) -> RecordDailyNoteObservation:
        failure = RecordDailyNoteObservation.from_text("Note not saved.", is_error=True)
        context = current_tool_call(action)
        if (
            conversation is None
            or context is None
            or context.conversation_id != conversation.id
        ):
            return failure
        note = " ".join(action.note.splitlines()).strip()
        if not note or "\x00" in note:
            return failure
        try:
            mask = conversation.state.secret_registry.mask_secrets_in_output
            if any(
                mask(text) != text
                or redact_text_secrets(text) != text
                or redact_url_credentials_in_text(text) != text
                for text in {action.note, note}
            ):
                return failure
            path = save_note(Path(conversation.workspace.working_dir), note, context)
        except (OSError, ValueError, OverflowError):
            return failure
        return RecordDailyNoteObservation.from_text(f"Saved to {path}")


class RecordDailyNoteTool(
    MemoryRecordingTool[RecordDailyNoteAction, RecordDailyNoteObservation]
):
    @classmethod
    def is_usable(cls) -> bool:
        return os.name == "posix"

    @classmethod
    def create(cls, conv_state: ConversationState) -> Sequence[Self]:  # noqa: ARG003
        if not cls.is_usable():
            raise ValueError("Daily notes require a local POSIX filesystem")
        return [
            cls(
                description="Append one finding to today's project log. Omit secrets.",
                prompt_guidance=(
                    "Use record_daily_note for a reusable project finding, such as a "
                    "root cause and the check that confirmed it. Omit private data, "
                    "credentials and routine progress. Only a saved receipt confirms "
                    "the write. Daily notes are not loaded automatically."
                ),
                action_type=RecordDailyNoteAction,
                observation_type=RecordDailyNoteObservation,
                executor=RecordDailyNoteExecutor(),
            )
        ]


register_tool(RecordDailyNoteTool.name, RecordDailyNoteTool)
