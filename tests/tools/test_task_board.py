"""The model chooses the operation, never the caller's identity or server."""

import json
from uuid import uuid4

import httpx
import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from openhands.sdk import LLM, Agent
from openhands.sdk.conversation.state import ConversationState
from openhands.sdk.utils.internal_credential import is_internal_credential
from openhands.sdk.workspace import LocalWorkspace
from openhands.tools.task_board import TaskBoardAction, TaskBoardTool
from openhands.tools.task_board.impl import TaskBoardExecutor


def test_board_tool_bound_to_current_conversation(tmp_path):
    state = ConversationState(
        id=uuid4(),
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="tool-test"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(tmp_path)),
    )
    (tool,) = TaskBoardTool.create(state)
    assert tool.name == "task_board"
    assert isinstance(tool.executor, TaskBoardExecutor)
    assert tool.executor.member == state.id
    with pytest.raises(ValueError):
        TaskBoardTool.create(state, member=uuid4())
    with pytest.raises(ValidationError):
        TaskBoardAction.model_validate(
            {"change": {"op": "create", "id": "x", "title": "X"}}
        )


def test_tool_schema_accepts_read_and_conditional_change():
    schema = TaskBoardAction.to_mcp_schema()
    validator = Draft202012Validator(schema)
    validator.validate({})
    validator.validate(
        {
            "root_id": str(uuid4()),
            "change": {"op": "claim", "id": "x", "role": "dev", "version": 1},
        }
    )


def test_read_and_claim_on_internal_server(monkeypatch):
    monkeypatch.setenv("OH_INTERNAL_SERVER_URL", "http://agent:8123/")
    member, root, winner = uuid4(), uuid4(), uuid4()
    command = {"op": "claim", "id": "parse", "role": "dev", "version": 1}

    def handle(request: httpx.Request):
        assert request.url.host == "agent"
        assert request.url.path == f"/api/conversations/{member}/task-board"
        assert is_internal_credential(request.headers["X-Session-API-Key"])
        if request.method == "GET":
            return httpx.Response(200, json={"root_id": str(root), "tasks": []})
        assert request.method == "POST"
        assert request.url.params["root_id"] == str(root)
        assert json.loads(request.content) == command
        return httpx.Response(
            200,
            json={
                "applied": False,
                "conflict": "stale",
                "task": {
                    "id": "parse",
                    "title": "Parse",
                    "version": 2,
                    "owner": str(winner),
                    "role": "dev",
                    "status": "in_progress",
                    "blocked": None,
                    "commit": None,
                },
            },
        )

    executor = TaskBoardExecutor(member, transport=httpx.MockTransport(handle))
    listing = executor(TaskBoardAction())
    assert not listing.is_error
    result = executor(
        TaskBoardAction.model_validate(
            {"root_id": json.loads(listing.text)["root_id"], "change": command}
        )
    )
    assert not result.is_error
    assert json.loads(result.text)["task"]["owner"] == str(winner)
    assert json.loads(result.text)["applied"] is False


@pytest.mark.parametrize("status", [200, 403, 404, 500, None])
def test_failure_never_reports_a_success_or_echoes_private_details(status):
    def handle(request: httpx.Request):
        if status is None:
            raise httpx.ReadTimeout("internal detail")
        return httpx.Response(status, json={"detail": "internal detail"})

    result = TaskBoardExecutor(uuid4(), transport=httpx.MockTransport(handle))(
        TaskBoardAction()
    )
    assert result.is_error
    assert "internal detail" not in result.text
