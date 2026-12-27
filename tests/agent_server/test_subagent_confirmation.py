import asyncio
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from openhands.agent_server.event_service import EventService
from openhands.agent_server.models import SubAgentConfirmationResponseRequest
from openhands.sdk.errors import Invalid, NotFound
from openhands.sdk.event import (
    SubAgentConfirmationRequest,
    SubAgentConfirmationResolved,
)


class _FakeParentConversation:
    def __init__(self) -> None:
        self.events: list[object] = []
        self._lock = threading.Lock()

    def emit_external_event(self, event: object) -> None:
        with self._lock:
            self.events.append(event)


def _action(action_id: str, tool_name: str = "terminal") -> SimpleNamespace:
    action = SimpleNamespace(command=f"echo {action_id}")
    return SimpleNamespace(
        id=action_id,
        tool_name=tool_name,
        action=SimpleNamespace(
            model_dump=lambda mode="json": {"command": action.command}
        ),
        security_risk="HIGH",
    )


def _service(tmp_path: Path) -> tuple[EventService, _FakeParentConversation]:
    service = EventService(stored=MagicMock(), conversations_dir=tmp_path)
    parent = _FakeParentConversation()
    service._conversation = parent  # type: ignore[assignment]
    return service, parent


def _wait_for_events(
    parent: _FakeParentConversation, count: int, timeout: float = 5.0
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with parent._lock:
            if len(parent.events) >= count:
                return
        time.sleep(0.01)
    raise AssertionError(f"expected {count} events, got {len(parent.events)}")


def test_subagent_confirmation_request_and_resolved_round_trip():
    request = SubAgentConfirmationRequest(
        sub_conversation_id="sub-1",
        task_id="task_1",
        actions=[],
    )
    restored = SubAgentConfirmationRequest.model_validate_json(
        request.model_dump_json()
    )
    assert restored.sub_conversation_id == "sub-1"
    assert restored.task_id == "task_1"

    resolved = SubAgentConfirmationResolved(
        sub_conversation_id="sub-1",
        action_ids=["a1"],
        outcome="approved",
    )
    assert resolved.model_dump()["outcome"] == "approved"


def test_handler_emits_request_and_accepts_matching_answer(tmp_path):
    service, parent = _service(tmp_path)
    sub_id = uuid.uuid4()
    sub_conversation = SimpleNamespace(id=sub_id)
    pending = [_action("a1")]

    result: dict[str, object] = {}

    def run_handler() -> None:
        result["decision"] = service._handle_subagent_confirmation(
            "task_1", sub_conversation, pending, "bash-runner"
        )

    thread = threading.Thread(target=run_handler, daemon=True)
    thread.start()
    _wait_for_events(parent, 1)

    request_event = parent.events[0]
    assert isinstance(request_event, SubAgentConfirmationRequest)
    assert request_event.sub_conversation_id == str(sub_id)
    assert request_event.subagent_type == "bash-runner"
    assert request_event.actions[0].tool_name == "terminal"
    assert request_event.actions[0].arguments == {"command": "echo a1"}

    asyncio.run(
        service.respond_to_subagent_confirmation(
            str(sub_id),
            SubAgentConfirmationResponseRequest(action_ids=["a1"], accept=True),
        )
    )
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert result["decision"] is True
    _wait_for_events(parent, 2)
    resolved_event = parent.events[1]
    assert isinstance(resolved_event, SubAgentConfirmationResolved)
    assert resolved_event.outcome == "approved"
    assert resolved_event.action_ids == ["a1"]


def test_handler_rejects_stale_action_ids_and_keeps_waiting(tmp_path):
    service, parent = _service(tmp_path)
    sub_id = uuid.uuid4()
    sub_conversation = SimpleNamespace(id=sub_id)
    pending = [_action("a1")]

    result: dict[str, object] = {}

    def run_handler() -> None:
        result["decision"] = service._handle_subagent_confirmation(
            "task_1", sub_conversation, pending, "bash-runner"
        )

    thread = threading.Thread(target=run_handler, daemon=True)
    thread.start()
    _wait_for_events(parent, 1)

    with pytest.raises(Invalid, match="action_ids"):
        asyncio.run(
            service.respond_to_subagent_confirmation(
                str(sub_id),
                SubAgentConfirmationResponseRequest(action_ids=["stale"], accept=True),
            )
        )
    assert thread.is_alive()

    asyncio.run(
        service.respond_to_subagent_confirmation(
            str(sub_id),
            SubAgentConfirmationResponseRequest(action_ids=["a1"], accept=False),
        )
    )
    thread.join(timeout=5)
    assert result["decision"] is False


def test_unknown_request_is_not_found(tmp_path):
    service, _parent = _service(tmp_path)
    with pytest.raises(NotFound):
        asyncio.run(
            service.respond_to_subagent_confirmation(
                "missing",
                SubAgentConfirmationResponseRequest(action_ids=["a1"], accept=True),
            )
        )


def test_interrupt_resolves_pending_request_and_stops_waiting(tmp_path):
    service, parent = _service(tmp_path)
    sub_id = uuid.uuid4()
    sub_conversation = SimpleNamespace(id=sub_id)
    pending = [_action("a1")]

    result: dict[str, object] = {}

    def run_handler() -> None:
        result["decision"] = service._handle_subagent_confirmation(
            "task_1", sub_conversation, pending, "bash-runner"
        )

    thread = threading.Thread(target=run_handler, daemon=True)
    thread.start()
    _wait_for_events(parent, 1)

    service._reject_open_subagent_confirmations()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert result["decision"] is None
    _wait_for_events(parent, 2)
    resolved_event = parent.events[1]
    assert isinstance(resolved_event, SubAgentConfirmationResolved)
    assert resolved_event.outcome == "interrupted"
