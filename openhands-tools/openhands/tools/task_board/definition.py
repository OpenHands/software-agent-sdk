"""Read or change a shared task as the calling conversation."""

from collections.abc import Sequence
from typing import TYPE_CHECKING, ClassVar, Self
from uuid import UUID

from pydantic import Field, model_validator

from openhands.sdk.conversation.task_board import BoardChange
from openhands.sdk.tool.registry import register_tool
from openhands.sdk.tool.tool import Action, Observation, ToolAnnotations, ToolDefinition


if TYPE_CHECKING:
    from openhands.sdk.conversation.state import ConversationState


class TaskBoardAction(Action):
    root_id: UUID | None = Field(
        default=None, description="Root ID from a read. Required for changes."
    )
    change: BoardChange | None = Field(
        default=None, description="Omit to list tasks, or send one operation."
    )

    @model_validator(mode="after")
    def require_root_for_changes(self) -> Self:
        if self.change is not None and self.root_id is None:
            raise ValueError("Read the board first and supply its root_id")
        return self


class TaskBoardObservation(Observation):
    """The board or the result of a conditional change, as JSON."""


class TaskBoardTool(ToolDefinition[TaskBoardAction, TaskBoardObservation]):
    user_selectable: ClassVar[bool] = False

    @classmethod
    def create(cls, conv_state: "ConversationState", **params) -> Sequence[Self]:
        from openhands.tools.task_board.impl import TaskBoardExecutor

        if params:
            raise ValueError("TaskBoardTool takes no parameters")
        return [
            cls(
                description=(
                    "Read your team's board with {}. Write with root_id and change. "
                    "Use op=create with id, title and optional depends_on and "
                    "parallel_group. Other operations need id and current version. "
                    "Use claim with role, block with blocked={reason,by}, resume, "
                    "release, or complete with commit. If applied=false, check the "
                    "returned task. Only work after a successful claim. The lead "
                    "can release abandoned work. This tool does not run git."
                ),
                action_type=TaskBoardAction,
                observation_type=TaskBoardObservation,
                executor=TaskBoardExecutor(conv_state.id),
                annotations=ToolAnnotations(
                    readOnlyHint=False,
                    destructiveHint=False,
                    idempotentHint=False,
                    openWorldHint=False,
                ),
            )
        ]


register_tool(TaskBoardTool.name, TaskBoardTool)
