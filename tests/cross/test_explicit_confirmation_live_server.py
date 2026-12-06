"""Explicit confirmation over a real agent server and the HTTP SDK client."""

import threading
import time
from collections.abc import Generator
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from openhands.sdk import LLM, Agent, Conversation
from openhands.sdk.conversation import RemoteConversation
from openhands.sdk.security.confirmation_policy import ExplicitConfirm, NeverConfirm
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import Tool
from openhands.sdk.workspace import RemoteWorkspace
from tests.cross.conftest import live_server_env
from tests.sdk.conversation.explicit_confirmation_fixture import (
    MARKER_ENV,
    TOOL_NAME,
    text,
    tool_calls,
)


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[dict]:
    monkeypatch.setenv(MARKER_ENV, str(tmp_path / "marker"))
    scripted = TestLLM.from_messages([tool_calls("a", "b"), text()])

    def complete(self, messages, tools=None, **kwargs):
        if not tools:  # side calls such as title generation
            return TestLLM.from_messages([text("title")]).completion(messages)
        return scripted.completion(messages, tools, **kwargs)

    async def acomplete(self, messages, tools=None, **kwargs):
        return complete(self, messages, tools, **kwargs)

    monkeypatch.setattr(LLM, "completion", complete)
    monkeypatch.setattr(LLM, "acompletion", acomplete)
    with live_server_env(tmp_path, monkeypatch) as env:
        env["marker"] = tmp_path / "marker"
        yield env


def _marks(marker: Path) -> list[str]:
    return marker.read_text().splitlines() if marker.exists() else []


def _waiting_conversation(server: dict) -> RemoteConversation:
    conversation = Conversation(
        agent=Agent(
            llm=LLM(model="gpt-4o-mini", api_key=SecretStr("test")),
            tools=[Tool(name=TOOL_NAME)],
        ),
        workspace=RemoteWorkspace(
            host=server["host"], working_dir=str(server["workspace_path"])
        ),
        visualizer=None,
    )
    assert isinstance(conversation, RemoteConversation)
    conversation.set_confirmation_policy(ExplicitConfirm())
    conversation.send_message("go")
    conversation.run()
    return conversation


def _wait_for_status(client: httpx.Client, path: str, status: str) -> dict:
    deadline = time.monotonic() + 30
    while True:
        info = client.get(path).json()
        if info["execution_status"] == status:
            return info
        assert time.monotonic() < deadline, info["execution_status"]
        time.sleep(0.05)


def test_explicit_confirmation_over_http(server):
    conversation = _waiting_conversation(server)
    path = f"/api/conversations/{conversation.id}"
    respond = f"{path}/events/respond_to_confirmation"
    try:
        with httpx.Client(base_url=server["host"], timeout=30) as client:
            info = _wait_for_status(client, path, "waiting_for_confirmation")
            [request] = info["confirmation_records"]
            assert request["decision"] is None
            assert request["tool_call_ids"] == ["call_a", "call_b"]
            request_id = request["request_id"]

            # Legacy and non-matching entry points cannot decide or bypass.
            for body in (
                {"accept": True},
                {"accept": False},
                {"accept": True, "request_id": "call_a"},
            ):
                assert client.post(respond, json=body).status_code == 409
            policy = NeverConfirm().model_dump(mode="json")
            response = client.post(
                f"{path}/confirmation_policy", json={"policy": policy}
            )
            assert response.status_code == 409
            response = client.post(f"{path}/run")
            assert response.status_code < 300
            _wait_for_status(client, path, "waiting_for_confirmation")
            assert _marks(server["marker"]) == []

            # Opposing decisions race; exactly one decision commits.
            barrier = threading.Barrier(6)
            results: list[tuple[bool, int, dict]] = []

            def decide(accept: bool) -> None:
                barrier.wait()
                r = client.post(
                    respond, json={"accept": accept, "request_id": request_id}
                )
                results.append((accept, r.status_code, r.json()))

            threads = [
                threading.Thread(target=decide, args=(i % 2 == 0,)) for i in range(6)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            winners = {accept for accept, status, _ in results if status == 200}
            assert len(winners) == 1
            approved = winners.pop()
            assert [s for a, s, _ in results if a != approved] == [409, 409, 409]
            decision_ids = {
                b["record"]["decision_id"] for _, s, b in results if s == 200
            }
            assert len(decision_ids) == 1

            # The winning decision alone must finish the batch: no retry is
            # sent until it has, so a retry cannot stand in for a dropped
            # wake-up (the /run above may still be winding down).
            if approved:
                _wait_for_status(client, path, "finished")
                assert _marks(server["marker"]) == ["a", "b"]
            else:
                assert _marks(server["marker"]) == []

            # Retrying the committed decision returns the same record and,
            # once the batch is spent, starts nothing.
            retry = client.post(
                respond, json={"accept": approved, "request_id": request_id}
            )
            assert retry.status_code == 200
            assert retry.json()["record"]["decision_id"] in decision_ids
            time.sleep(0.5)
            assert _marks(server["marker"]) == (["a", "b"] if approved else [])
            if approved:
                assert client.get(path).json()["execution_status"] == "finished"
            info = client.get(path).json()
            assert info["confirmation_records"][-1]["decision"] == (
                "approved" if approved else "rejected"
            )
    finally:
        conversation.close()


def test_remote_conversation_decides_by_request_id(server):
    conversation = _waiting_conversation(server)
    try:
        request = conversation.state.current_confirmation
        assert request is not None and request.pending
        with pytest.raises(httpx.HTTPStatusError) as exc:
            conversation.reject_pending_actions()
        assert exc.value.response.status_code == 409

        record = conversation.decide_confirmation(request.request_id, approve=False)

        assert record.decision == "rejected"
        assert record.request_id == request.request_id
        assert conversation.decide_confirmation(request.request_id, False) == record
        with pytest.raises(httpx.HTTPStatusError) as exc:
            conversation.decide_confirmation(request.request_id, approve=True)
        assert exc.value.response.status_code == 409
        assert _marks(server["marker"]) == []
    finally:
        conversation.close()
