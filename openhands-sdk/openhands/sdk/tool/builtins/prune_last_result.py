"""Opt-in built-in tool for pruning the latest tool observation."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Annotated, ClassVar, Self

from pydantic import Field
from rich.text import Text

from openhands.sdk.tool.tool import (
    Action,
    Observation,
    ToolAnnotations,
    ToolDefinition,
    ToolExecutor,
)
from openhands.sdk.utils.masking import SkipSecretMasking


if TYPE_CHECKING:
    from openhands.sdk.conversation.impl.local_conversation import LocalConversation
    from openhands.sdk.conversation.state import ConversationState
    from openhands.sdk.event.base import Event


PRUNE_LAST_RESULT_DESCRIPTION = (
    "Shorten only the last tool result from the previous batch. Use for "
    "bulky noise (e.g. grep hits in build artifacts). Save exact evidence "
    "you still need. In a batch, call this first, then your next task tool. "
    "Skip if unsure. Earlier results cannot be targeted."
)


class PruneLastResultAction(Action):
    """Action requesting replacement of the latest tool observation."""

    summary: str = Field(
        min_length=1,
        max_length=320,
        description=(
            "A concise one-line summary replacing the previous tool output. "
            "Keep key file paths, line numbers, errors, or findings."
        ),
    )

    @property
    def visualize(self) -> Text:
        text = Text()
        text.append("Prune last result: ", style="bold")
        text.append(self.summary.strip())
        return text


class PruneLastResultObservation(Observation):
    """Tool receipt carrying metadata to emit an ObservationPrunedEvent."""

    pruned_event_id: Annotated[str, SkipSecretMasking()] | None = None
    pruned_tool_name: str = ""
    pruned_tool_call_id: Annotated[str, SkipSecretMasking()] | None = None
    pruned_summary: str = ""

    def follow_up_events(self) -> Sequence[Event]:
        if (
            self.is_error
            or self.pruned_event_id is None
            or self.pruned_tool_call_id is None
            or not self.pruned_summary
        ):
            return ()
        from openhands.sdk.event.observation_pruned import ObservationPrunedEvent

        return (
            ObservationPrunedEvent(
                target_event_id=self.pruned_event_id,
                target_tool_name=self.pruned_tool_name,
                target_tool_call_id=self.pruned_tool_call_id,
                summary=self.pruned_summary,
            ),
        )


def _is_valid_one_line_summary(summary: str) -> bool:
    note = summary.strip()
    return bool(note) and len(note.splitlines()) == 1


def _is_unfinished_observation(obs: Observation) -> bool:
    # Terminal tools live in a separate package. Read only their status fields
    # from the public observation schema without importing the tools package.
    fields = obs.model_dump(
        include={"timeout": True, "exit_code": True, "metadata": {"exit_code"}}
    )
    metadata = fields.get("metadata")
    codes = (
        fields.get("exit_code"),
        metadata.get("exit_code") if isinstance(metadata, dict) else None,
    )
    return fields.get("timeout") is True or any(
        isinstance(code, int) and code < 0 for code in codes
    )


class PruneLastResultExecutor(
    ToolExecutor[PruneLastResultAction, PruneLastResultObservation]
):
    def __call__(
        self,
        action: PruneLastResultAction,
        conversation: LocalConversation | None = None,
    ) -> PruneLastResultObservation:
        if conversation is None or not _is_valid_one_line_summary(action.summary):
            return PruneLastResultObservation.from_text(
                "A conversation and a non-empty single-line summary are required.",
                is_error=True,
            )

        from openhands.sdk.event.observation_pruned import (
            PrunedObservation,
            previous_result,
        )
        from openhands.sdk.llm import TextContent

        note = action.summary.strip()
        view = conversation.state.view
        if conversation.agent_view is not view:
            return PruneLastResultObservation.from_text(
                "Cannot prune from a temporary context view.", is_error=True
            )
        match = previous_result(view.events)
        if match is None:
            return PruneLastResultObservation.from_text(
                "No matching completed result in the previous batch.", is_error=True
            )
        _, target, current = match
        # Workers see the same pending batch, even if tools execute sequentially.
        # A resumed action may be a fresh instance. Reject ambiguous copies.
        requests = [
            ae.action.summary.strip()
            for ae in current
            if isinstance(ae.action, PruneLastResultAction)
            and _is_valid_one_line_summary(ae.action.summary)
        ]
        if not requests or requests[0] != note or requests.count(note) != 1:
            return PruneLastResultObservation.from_text(
                "Missing, duplicate or ambiguous prune_last_result call.", is_error=True
            )

        obs = target.observation
        if obs.is_error or _is_unfinished_observation(obs):
            return PruneLastResultObservation.from_text(
                "Cannot prune an error, timed-out, or unfinished tool observation.",
                is_error=True,
            )
        if isinstance(obs, (PrunedObservation, PruneLastResultObservation)):
            return PruneLastResultObservation.from_text(
                "The latest tool observation is already pruned or not prunable.",
                is_error=True,
            )

        parts = obs.to_llm_content
        if not parts or not all(isinstance(p, TextContent) for p in parts):
            return PruneLastResultObservation.from_text(
                "Only text results can be pruned.", is_error=True
            )
        original_chars = sum(len(p.text) for p in parts if isinstance(p, TextContent))
        if len(f"[pruned] {note}") >= original_chars:
            return PruneLastResultObservation.from_text(
                "Summary would not shorten the last result.", is_error=True
            )

        return PruneLastResultObservation.from_text(
            text="Pruned.",
            pruned_event_id=target.id,
            pruned_tool_name=target.tool_name,
            pruned_tool_call_id=target.tool_call_id,
            pruned_summary=note,
        )


class PruneLastResultTool(
    ToolDefinition[PruneLastResultAction, PruneLastResultObservation]
):
    """Opt-in tool to replace the latest observation with a one-line summary."""

    user_selectable: ClassVar[bool] = False
    conversation_local: ClassVar[bool] = True

    @classmethod
    def create(
        cls,
        conv_state: ConversationState | None = None,  # noqa: ARG003
        **params,
    ) -> Sequence[Self]:
        if params:
            raise ValueError("PruneLastResultTool doesn't accept parameters")
        return [
            cls(
                description=PRUNE_LAST_RESULT_DESCRIPTION,
                action_type=PruneLastResultAction,
                observation_type=PruneLastResultObservation,
                executor=PruneLastResultExecutor(),
                annotations=ToolAnnotations(
                    title="prune_last_result",
                    readOnlyHint=False,
                    destructiveHint=False,
                    idempotentHint=False,
                    openWorldHint=False,
                ),
            )
        ]
