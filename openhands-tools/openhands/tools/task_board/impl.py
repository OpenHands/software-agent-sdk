"""Dispatch board operations to this agent-server only."""

from typing import TYPE_CHECKING
from uuid import UUID

import httpx

from openhands.sdk.conversation.task_board import BoardChangeResult, TaskBoard
from openhands.sdk.tool.tool import ToolExecutor
from openhands.sdk.utils.internal_credential import internal_credential_headers
from openhands.tools.child_conversation.impl import internal_server_url
from openhands.tools.task_board.definition import TaskBoardAction, TaskBoardObservation


if TYPE_CHECKING:
    from openhands.sdk.conversation.impl.local_conversation import LocalConversation


class TaskBoardExecutor(ToolExecutor[TaskBoardAction, TaskBoardObservation]):
    def __init__(self, member: UUID, transport: httpx.BaseTransport | None = None):
        self.member = member
        self.transport = transport

    def __call__(
        self,
        action: TaskBoardAction,
        conversation: "LocalConversation | None" = None,  # noqa: ARG002
    ) -> TaskBoardObservation:
        url = f"{internal_server_url()}/api/conversations/{self.member}/task-board"
        params = {"root_id": str(action.root_id)} if action.root_id else {}
        try:
            with httpx.Client(
                headers=internal_credential_headers(),
                transport=self.transport,
                timeout=15,
                trust_env=False,
            ) as client:
                if action.change is None:
                    response = client.get(url, params=params)
                else:
                    response = client.post(
                        url, params=params, json=action.change.model_dump(mode="json")
                    )
                response.raise_for_status()
                model = TaskBoard if action.change is None else BoardChangeResult
                result = model.model_validate_json(response.content)
        except httpx.HTTPStatusError as exc:
            return TaskBoardObservation.from_text(
                text=f"Task board request failed (HTTP {exc.response.status_code}). "
                "Check the root ID, task and dependencies.",
                is_error=True,
            )
        except (httpx.HTTPError, ValueError):
            return TaskBoardObservation.from_text(
                text="Could not verify the result. Read the board before retrying.",
                is_error=True,
            )
        return TaskBoardObservation.from_text(text=result.model_dump_json())
