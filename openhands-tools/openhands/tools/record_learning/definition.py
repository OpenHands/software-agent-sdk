"""Opt-in recording of one learning. The host owns the destination."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from inspect import iscoroutine
from threading import Lock
from typing import TYPE_CHECKING, ClassVar, Self

from pydantic import ConfigDict, Field

from openhands.sdk.tool import (
    Action,
    Observation,
    ToolAnnotations,
    ToolCallContext,
    ToolDefinition,
    ToolExecutor,
    current_tool_call,
    register_tool,
)


if TYPE_CHECKING:
    from openhands.sdk import LocalConversation
    from openhands.sdk.conversation.state import ConversationState


class RecordLearningAction(Action):
    """Record a short project learning. Never include credentials."""

    model_config = ConfigDict(hide_input_in_errors=True)
    note: str = Field(description="Project finding (daily log limit: 4096 characters).")

    @property
    def single_line(self) -> str:
        return " ".join(self.note.strip().splitlines())


class RecordLearningObservation(Observation):
    """A receipt or a rejection, without the submitted text."""


type LearningWriter = Callable[[RecordLearningAction, ToolCallContext], str | None]


# Key by live instance, not conversation UUID: restores can share a UUID.
# The context manager holds the instance alive until it removes the binding.
_WRITERS: dict[LocalConversation, LearningWriter] = {}
_WRITER_LOCK = Lock()


@contextmanager
def bind_learning_writer(
    conversation: LocalConversation, writer: LearningWriter
) -> Iterator[None]:
    """Bind one synchronous, thread-safe writer for this conversation across threads.

    Writers must only append. Keep the binding open until all workers finish.
    Already admitted calls may finish after cancellation. A writer returns a
    public receipt or None.
    The host owns redaction of extension fields, event history and tracing.
    """
    with _WRITER_LOCK:
        if conversation in _WRITERS:
            raise ValueError("This conversation already has a learning writer")
        _WRITERS[conversation] = writer
    try:
        yield
    finally:
        with _WRITER_LOCK:
            del _WRITERS[conversation]


class RecordLearningExecutor(
    ToolExecutor[RecordLearningAction, RecordLearningObservation]
):
    def __call__(
        self,
        action: RecordLearningAction,
        conversation: LocalConversation | None = None,
    ) -> RecordLearningObservation:
        context = current_tool_call()
        rejected = RecordLearningObservation.from_text(
            "Learning rejected.", is_error=True
        )
        if (
            conversation is None
            or context is None
            or context.conversation_id != conversation.id
        ):
            return rejected
        with _WRITER_LOCK:
            writer = _WRITERS.get(conversation)
        if writer is None:
            return RecordLearningObservation.from_text(
                "Learning writer unavailable.", is_error=True
            )
        try:
            mask = conversation.state.secret_registry.mask_secrets_in_output
            if mask(action.note) != action.note:
                return rejected
            line = action.single_line
            if line != action.note and mask(line) != line:
                return rejected
            receipt = writer(action, context)
            if iscoroutine(receipt):
                receipt.close()
            if not isinstance(receipt, str) or not receipt.strip():
                return rejected
        except Exception:
            # Storage and policy errors can contain the private note or path.
            return RecordLearningObservation.from_text(
                "Learning could not be saved.", is_error=True
            )
        return RecordLearningObservation.from_text(f"Saved: {receipt}")


class RecordLearningTool(
    ToolDefinition[RecordLearningAction, RecordLearningObservation]
):
    """Select explicitly and bind a writer around conversation.run()."""

    action_schema: ClassVar[type[RecordLearningAction]] = RecordLearningAction

    @classmethod
    def create(
        cls,
        conv_state: ConversationState | None = None,  # noqa: ARG003
        **params,
    ) -> Sequence[Self]:
        if params:
            raise ValueError("Bind the writer locally with bind_learning_writer()")
        return [
            cls(
                description=(
                    "Record a concise, reusable finding from this task. "
                    "Never include credentials. Only a saved receipt confirms "
                    "success. Future sessions may not automatically load this note."
                ),
                annotations=ToolAnnotations(
                    readOnlyHint=False,
                    destructiveHint=False,
                    idempotentHint=False,
                    openWorldHint=True,  # A host may bind remote storage.
                ),
                action_type=cls.action_schema,
                observation_type=RecordLearningObservation,
                executor=RecordLearningExecutor(),
            )
        ]


register_tool(RecordLearningTool.name, RecordLearningTool)
