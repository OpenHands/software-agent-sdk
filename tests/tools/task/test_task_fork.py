"""Native TaskTool Fork workflows against a deterministic HTTP backend."""

import asyncio
import json
import re
import shlex
import sys
import threading
import uuid
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from typing import Any, Self

import pytest
from pydantic import SecretStr

from openhands.sdk import LLM, Agent, AgentContext, LocalConversation, Tool
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import ActionEvent, ObservationEvent
from openhands.sdk.hooks.config import HookConfig
from openhands.sdk.security.analyzer import SecurityAnalyzerBase
from openhands.sdk.security.confirmation_policy import ConfirmRisky
from openhands.sdk.security.risk import SecurityRisk
from openhands.sdk.subagent.registry import _reset_registry_for_tests, register_agent
from openhands.sdk.tool import (
    Action,
    Observation,
    ToolDefinition,
    ToolExecutor,
    register_tool,
)
from openhands.tools.task import TaskToolSet
from openhands.tools.task.definition import TaskAction, TaskObservation
from openhands.tools.workflow.impl import WorkflowContext


_closed: dict[str, threading.Event] = {}


class ForkProbeAction(Action):
    op: str


class ForkProbeObservation(Observation):
    pass


class ForkProbeExecutor(ToolExecutor):
    def __init__(self, session_id: str):
        self.closed = threading.Event()
        _closed[session_id] = self.closed

    def __call__(self, action, conversation=None):
        assert conversation is not None
        path = Path(conversation.workspace.working_dir) / "counter.txt"
        if action.op == "write":
            path.write_text(str(int(path.read_text()) + 1))
            return ForkProbeObservation.from_text("wrote once")
        return ForkProbeObservation.from_text("public fact: blue")

    def close(self):
        self.closed.set()


class ForkProbeTool(ToolDefinition[ForkProbeAction, ForkProbeObservation]):
    @classmethod
    def create(cls, conv_state, variable_schema=False) -> Sequence[Self]:
        return [
            cls(
                description=str(conv_state.id)
                if variable_schema
                else "Read or write a probe",
                action_type=ForkProbeAction,
                observation_type=ForkProbeObservation,
                executor=ForkProbeExecutor(str(conv_state.id)),
            )
        ]


class ForkWriteAnalyzer(SecurityAnalyzerBase):
    def security_risk(self, action: ActionEvent) -> SecurityRisk:
        return (
            SecurityRisk.HIGH
            if isinstance(action.action, ForkProbeAction)
            and action.action.op == "write"
            else SecurityRisk.LOW
        )


register_tool(ForkProbeTool.name, ForkProbeTool)


@dataclass
class NativeBackend:
    base_url: str = ""
    parent_id: str = ""
    requests: list[dict[str, Any]] = field(default_factory=list)
    responder: Any = None
    counts: dict[str, int] = field(default_factory=dict)

    def calls(self, session: str):
        return [
            request["body"]
            for request in self.requests
            if request["session"] == session
        ]


def _calls(*calls):
    return [(name, arguments) for name, arguments in calls]


@pytest.fixture
def backend(monkeypatch):
    state = NativeBackend()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            session = self.headers["x-litellm-session-id"]
            state.requests.append(
                {
                    "session": session,
                    "body": body,
                    "root": self.headers.get("x-openhands-root-session-id"),
                    "ticket": self.headers.get("x-openhands-tag-ticket"),
                }
            )
            state.counts[session] = state.counts.get(session, 0) + 1
            response = state.responder(session, state.counts[session], body)
            message = {
                "role": "assistant",
                "content": response if isinstance(response, str) else None,
            }
            if isinstance(response, list):
                message["tool_calls"] = [
                    {
                        "id": f"call_{len(state.requests)}_{index}",
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(arguments)},
                    }
                    for index, (name, arguments) in enumerate(response)
                ]
            payload = json.dumps(
                {
                    "id": f"chatcmpl-{len(state.requests)}",
                    "object": "chat.completion",
                    "created": 0,
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "message": message,
                            "finish_reason": "tool_calls"
                            if isinstance(response, list)
                            else "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 32,
                        "completion_tokens": 4,
                        "total_tokens": 36,
                    },
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except OSError:
                pass

        def log_message(self, format, *args):
            pass

    class Server(ThreadingHTTPServer):
        def server_bind(self):
            TCPServer.server_bind(self)
            self.server_name = "localhost"
            self.server_port = self.server_address[1]

    server = Server(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    state.base_url = f"http://127.0.0.1:{server.server_port}/v1"
    monkeypatch.setenv(
        "OH_LLM_GATEWAY_ATTRIBUTION", json.dumps({state.base_url: ["ticket"]})
    )
    _reset_registry_for_tests()
    try:
        yield state
    finally:
        server.shutdown()
        worker.join()
        server.server_close()
        _reset_registry_for_tests()
        _closed.clear()


def _parent(
    backend, tmp_path, concurrency=1, variable_schema=False, hooks=None, mcp_config=None
):
    (tmp_path / "counter.txt").write_text("0")
    conversation = LocalConversation(
        agent=Agent(
            llm=LLM(
                model="openai/gpt-4o-mini",
                api_key=SecretStr("test-key"),
                base_url=backend.base_url,
                stream=False,
                num_retries=0,
                timeout=5,
            ),
            tools=[
                Tool(
                    name=ForkProbeTool.name, params={"variable_schema": variable_schema}
                ),
                Tool(name=TaskToolSet.name),
            ],
            agent_context=AgentContext(load_project_skills=False, load_memory=False),
            system_prompt="Complete the requested task using the available facts.",
            tool_concurrency_limit=concurrency,
            mcp_config=mcp_config or {},
        ),
        workspace=tmp_path,
        persistence_dir=tmp_path / "state",
        visualizer=None,
        hook_config=hooks,
        tags={"ticket": "FORK-42"},
        prompt_cache_key="shared-probe-affinity",
        max_iteration_per_run=10,
        max_budget_per_run=1.0,
    )
    backend.parent_id = str(conversation.id)
    conversation.send_message("Parent request")
    return conversation


def _observations(parent):
    return [
        event.observation
        for event in parent.state.events
        if isinstance(event, ObservationEvent)
        and isinstance(event.observation, TaskObservation)
    ]


def _standard_responder(backend, resume=False, nested=False):
    def respond(session, index, body):
        if session == backend.parent_id:
            if index == 1:
                return _calls((ForkProbeTool.name, {"op": "read"}))
            if index == 2:
                return _calls(
                    (ForkProbeTool.name, {"op": "write"}),
                    ("task", {"prompt": "Use the public fact", "fork": True}),
                )
            if index == 3 and resume:
                match = re.search(
                    r"Task ID: (task_[a-z0-9]+)", json.dumps(body["messages"])
                )
                assert match is not None
                task_id = match[1]
                return _calls(
                    ("task", {"prompt": "Continue this task", "resume": task_id})
                )
            return "parent done"
        if nested and index == 1:
            return _calls(("task", {"prompt": "Nested task"}))
        return "fork-only result"

    return respond


@pytest.mark.parametrize(
    "asynchronous,concurrency", [(False, 1), (False, 2), (True, 1), (True, 2)]
)
def test_native_fork_preserves_prefix_and_does_not_replay_siblings(
    backend, tmp_path, asynchronous, concurrency
):
    backend.responder = _standard_responder(backend)
    with closing(_parent(backend, tmp_path, concurrency)) as parent:
        if asynchronous:
            asyncio.run(parent.arun())
        else:
            parent.run()
        assert parent.state.execution_status == ConversationExecutionStatus.FINISHED
        assert (tmp_path / "counter.txt").read_text() == "1"
        observations = _observations(parent)
        assert len(observations) == 1 and not observations[0].is_error
        assert observations[0].text == "fork-only result"
        children = {request["session"] for request in backend.requests} - {
            backend.parent_id
        }
        assert len(children) == 1
        child = backend.calls(children.pop())
        source = backend.calls(backend.parent_id)[1]
        assert len(child) == 1
        assert child[0]["messages"][: len(source["messages"])] == source["messages"]
        assert child[0]["tools"] == source["tools"]
        assert child[0]["prompt_cache_key"] == source["prompt_cache_key"]
        assert all(
            request["root"] == backend.parent_id and request["ticket"] == "FORK-42"
            for request in backend.requests
        )


def test_native_fork_resume_keeps_agent_prefix_and_hooks(backend, tmp_path):
    backend.responder = _standard_responder(backend, resume=True)
    hook_file = tmp_path / "hooks.txt"
    hook_command = "echo invoked >> " + shlex.quote(str(hook_file))
    hooks = HookConfig.model_validate(
        {
            "hooks": {
                "UserPromptSubmit": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": hook_command,
                            }
                        ]
                    }
                ]
            }
        }
    )
    with closing(_parent(backend, tmp_path, hooks=hooks)) as parent:
        parent.run()
        assert len(_observations(parent)) == 2
        assert all(not observation.is_error for observation in _observations(parent))
        children = {request["session"] for request in backend.requests} - {
            backend.parent_id
        }
        assert len(children) == 1
        calls = backend.calls(children.pop())
        assert len(calls) == 2
        assert all(
            call["prompt_cache_key"] == "shared-probe-affinity" for call in calls
        )
        assert calls[0]["tools"] == calls[1]["tools"]
        assert "fork-only result" in json.dumps(calls[1]["messages"])
        assert hook_file.read_text().splitlines() == ["invoked"] * 3
        assert all(
            request["root"] == backend.parent_id and request["ticket"] == "FORK-42"
            for request in backend.requests
        )


def test_partial_result_branch_forks_at_a_closed_prefix(backend, tmp_path):
    backend.responder = _standard_responder(backend)
    with closing(_parent(backend, tmp_path)) as parent:
        parent.run()
        write_result = next(
            event
            for event in parent.state.events
            if isinstance(event, ObservationEvent)
            and event.observation.text == "wrote once"
        )
        with closing(
            parent.fork(
                from_event_id=write_result.id, prompt_cache_key="shared-probe-affinity"
            )
        ) as partial:
            partial._ensure_agent_ready()
            action = TaskAction(prompt="Follow up", fork=True)
            with partial.agent.tools_map["task"].prepare(action, partial) as tool:
                observation = tool(action, partial)
            assert not observation.is_error
        assert (tmp_path / "counter.txt").read_text() == "1"
        source = backend.calls(backend.parent_id)[1]
        latest = backend.requests[-1]["body"]
        assert latest["messages"][: len(source["messages"])] == source["messages"]


@pytest.mark.parametrize(
    "arguments",
    [
        {"fork": True, "subagent_type": "code-explorer"},
        {"fork": True, "resume": "task_old"},
    ],
)
def test_invalid_fork_combinations_do_not_launch_a_child(backend, tmp_path, arguments):
    backend.responder = lambda session, index, body: (
        _calls(("task", {"prompt": "Task", **arguments}))
        if index == 1
        else "parent done"
    )
    with closing(_parent(backend, tmp_path)) as parent:
        parent.run()
        assert _observations(parent)[0].is_error
        assert {request["session"] for request in backend.requests} == {
            backend.parent_id
        }


def test_changed_tool_schema_is_rejected_before_child_llm_call(backend, tmp_path):
    backend.responder = _standard_responder(backend)
    with closing(_parent(backend, tmp_path, variable_schema=True)) as parent:
        parent.run()
        assert _observations(parent)[0].is_error
        assert "tool schema" in _observations(parent)[0].text
        assert {request["session"] for request in backend.requests} == {
            backend.parent_id
        }


def test_nested_task_and_workflow_delegation_are_blocked(backend, tmp_path):
    backend.responder = _standard_responder(backend, nested=True)
    with closing(_parent(backend, tmp_path)) as parent:
        parent.run()
        children = {request["session"] for request in backend.requests} - {
            backend.parent_id
        }
        assert len(children) == 1
        child_id = children.pop()
        assert "cannot start or resume nested" in json.dumps(
            backend.calls(child_id)[1]["messages"]
        )
        assert parent.state.persistence_dir is not None
        with closing(
            LocalConversation(
                agent=None,
                workspace=tmp_path,
                persistence_dir=Path(parent.state.persistence_dir) / "subagents",
                conversation_id=uuid.UUID(child_id),
                visualizer=None,
                cipher=parent._cipher,
            )
        ) as child:
            workflow = WorkflowContext(child, max_concurrency=1)
            try:
                with pytest.raises(ValueError, match="cannot start or resume nested"):
                    asyncio.run(workflow.run_agent("Another nested task"))
            finally:
                workflow.close()


def test_fork_preserves_analyzer_and_requires_real_confirmation(backend, tmp_path):
    def respond(session, index, body):
        if session == backend.parent_id:
            return (
                _calls(("task", {"prompt": "Write a probe", "fork": True}))
                if index == 1
                else "parent done"
            )
        return _calls((ForkProbeTool.name, {"op": "write", "security_risk": "LOW"}))

    backend.responder = respond
    with closing(_parent(backend, tmp_path)) as parent:
        parent.set_confirmation_policy(
            ConfirmRisky(threshold=SecurityRisk.HIGH, confirm_unknown=False)
        )
        parent.set_security_analyzer(ForkWriteAnalyzer())
        parent.run()
        assert _observations(parent)[0].is_error
        assert "requires confirmation" in _observations(parent)[0].text
        assert (tmp_path / "counter.txt").read_text() == "0"


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [False, True])
async def test_cancelling_parent_stops_fork_request_and_closes_child(
    backend, tmp_path, resume
):
    started, release = threading.Event(), threading.Event()

    def respond(session, index, body):
        if session == backend.parent_id:
            if resume and index == 2:
                match = re.search(
                    r"Task ID: (task_[a-z0-9]+)", json.dumps(body["messages"])
                )
                assert match is not None
                return _calls(("task", {"prompt": "Wait again", "resume": match[1]}))
            return _calls(("task", {"prompt": "Wait", "fork": True}))
        if resume and index == 1:
            return "first fork run"
        started.set()
        release.wait(timeout=5)
        return _calls((ForkProbeTool.name, {"op": "write"}))

    backend.responder = respond
    with closing(_parent(backend, tmp_path)) as parent:
        running = asyncio.create_task(parent.arun())
        try:
            assert await asyncio.to_thread(started.wait, 5)
            child_id = backend.requests[-1]["session"]
            parent.interrupt()
            await asyncio.wait_for(running, 3)
            assert await asyncio.to_thread(_closed[child_id].wait, 3)
            assert parent.state.execution_status == ConversationExecutionStatus.PAUSED
            assert (tmp_path / "counter.txt").read_text() == "0"
        finally:
            release.set()
            if not running.done():
                parent.interrupt()
                await running


@pytest.mark.asyncio
async def test_fork_resume_keeps_original_model_and_ignores_default_preset(
    backend, tmp_path
):
    def factory(llm):
        raise AssertionError("Fork must not instantiate the general-purpose preset")

    register_agent("general-purpose", factory, "Restricted default preset")
    backend.responder = _standard_responder(backend)
    with closing(_parent(backend, tmp_path)) as parent:
        await parent.arun()
        task_id = _observations(parent)[0].task_id
        parent.switch_llm(
            LLM(
                model="openai/gpt-4o",
                api_key=SecretStr("changed-key"),
                base_url=backend.base_url,
                stream=False,
                num_retries=0,
            )
        )
        result = await parent.agent.tools_map["task"].acall(
            TaskAction(prompt="Resume", resume=task_id), parent
        )
        assert not result.is_error
        assert backend.requests[-1]["body"]["model"] == "gpt-4o-mini"


def test_fork_mcp_schema_and_parent_connection_survive_child_close(backend, tmp_path):
    def respond(session, index, body):
        if session != backend.parent_id:
            return "fork-only result"
        if index < 3:
            return _standard_responder(backend)(session, index, body)
        if index == 3:
            name = next(
                tool["function"]["name"]
                for tool in body["tools"]
                if "echo_probe" in tool["function"]["name"]
            )
            return _calls((name, {"text": "after-fork"}))
        return "parent done"

    backend.responder = respond
    mcp_config = {
        "probe": {
            "command": sys.executable,
            "env": {"MCP_TOKEN": "public-test-token"},
            "args": [str(Path(__file__).with_name("mcp_echo_server.py")), "echo_probe"],
        }
    }
    with closing(_parent(backend, tmp_path, mcp_config=mcp_config)) as parent:
        parent.run()
        assert not _observations(parent)[0].is_error
        child = next(
            request["body"]
            for request in backend.requests
            if request["session"] != backend.parent_id
        )
        assert child["tools"] == backend.calls(backend.parent_id)[1]["tools"]
    assert "echo_probe:after-fork:token=public-test-token" in json.dumps(
        backend.requests[-1]["body"]["messages"]
    )


def test_inherited_iteration_limit_does_not_return_parent_answer(backend, tmp_path):
    def respond(session, index, body):
        if session == backend.parent_id:
            return (
                "old parent answer"
                if index == 1
                else _calls(("task", {"prompt": "Several steps", "fork": True}))
            )
        return _calls((ForkProbeTool.name, {"op": "read"}))

    backend.responder = respond
    with closing(_parent(backend, tmp_path)) as parent:
        parent.run()
        parent.max_iteration_per_run = 1
        parent.send_message("Delegate now")
        parent.run()
        observation = _observations(parent)[0]
        assert observation.is_error
        assert "maximum iterations" in observation.text.lower()
        assert "old parent answer" not in observation.text
        assert (
            len(
                [
                    request
                    for request in backend.requests
                    if request["session"] != backend.parent_id
                ]
            )
            == 1
        )


def test_blocked_fork_prompt_does_not_return_parent_answer(backend, tmp_path):
    def respond(session, index, body):
        assert session == backend.parent_id
        if index == 1:
            return "old parent answer"
        if index == 2:
            return _calls(("task", {"prompt": "Block subtask", "fork": True}))
        return "parent done"

    backend.responder = respond
    script = (
        "import json,sys; data=json.load(sys.stdin); "
        "sys.exit(2 if data.get('message') == 'Block subtask' else 0)"
    )
    hooks = HookConfig.model_validate(
        {
            "hooks": {
                "UserPromptSubmit": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": shlex.quote(sys.executable)
                                + " -c "
                                + shlex.quote(script),
                            }
                        ]
                    }
                ]
            }
        }
    )
    with closing(_parent(backend, tmp_path, hooks=hooks)) as parent:
        parent.run()
        parent.send_message("Delegate now")
        parent.run()
        observation = _observations(parent)[0]
        assert not observation.is_error
        assert observation.text == "Task completed with no result."
        assert {request["session"] for request in backend.requests} == {
            backend.parent_id
        }


def test_failed_preparation_removes_only_its_child_directory(
    backend, tmp_path, monkeypatch
):
    backend.responder = _standard_responder(backend)
    original = LocalConversation.fork
    failed_ids = []

    def fail_after_fork(parent, **kwargs):
        child = original(parent, **kwargs)
        failed_ids.append(child.id)
        child._ensure_agent_ready()
        child.close()
        raise RuntimeError("Preparation failed after persistence was created")

    with closing(_parent(backend, tmp_path)) as parent:
        monkeypatch.setattr(LocalConversation, "fork", fail_after_fork)
        parent.run()
        observation = _observations(parent)[0]
        assert observation.is_error
        assert "Preparation failed" in observation.text
        assert len(failed_ids) == 1
        assert _closed[str(failed_ids[0])].is_set()
        assert parent.state.persistence_dir is not None
        state_dir = Path(parent.state.persistence_dir)
        assert not (state_dir / "subagents" / failed_ids[0].hex).exists()
        assert (state_dir / "base_state.json").exists()
        assert {request["session"] for request in backend.requests} == {
            backend.parent_id
        }


def test_parallel_forks_share_closed_prefix_with_independent_sessions(
    backend, tmp_path
):
    children_ready = threading.Barrier(2)

    def respond(session, index, body):
        if session != backend.parent_id:
            children_ready.wait(timeout=5)
            return "independent child result"
        if index == 1:
            return _calls((ForkProbeTool.name, {"op": "read"}))
        if index == 2:
            return _calls(
                ("task", {"prompt": "First task", "fork": True}),
                ("task", {"prompt": "Second task", "fork": True}),
            )
        return "parent done"

    backend.responder = respond
    with closing(_parent(backend, tmp_path, concurrency=2)) as parent:
        parent.run()
        observations = _observations(parent)
        assert len(observations) == 2
        assert len({observation.task_id for observation in observations}) == 2
        assert all(not observation.is_error for observation in observations)
        children = {request["session"] for request in backend.requests} - {
            backend.parent_id
        }
        assert len(children) == 2
        source = backend.calls(backend.parent_id)[1]
        for session in children:
            calls = backend.calls(session)
            assert len(calls) == 1
            assert calls[0]["messages"][: len(source["messages"])] == source["messages"]
            assert calls[0]["tools"] == source["tools"]
            assert calls[0]["prompt_cache_key"] == source["prompt_cache_key"]
            assert _closed[session].is_set()
