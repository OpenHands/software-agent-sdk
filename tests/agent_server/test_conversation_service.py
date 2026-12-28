import asyncio
import errno
import json
import socket
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from litellm.exceptions import APIConnectionError
from litellm.types.utils import ChatCompletionMessageToolCall, Function
from pydantic import SecretStr

from openhands.agent_server.conversation_lease import (
    LEASE_FILE_NAME,
    ConversationLease,
    ConversationOwnershipLostError,
)
from openhands.agent_server.conversation_router import conversation_router
from openhands.agent_server.conversation_service import (
    AutoTitleSubscriber,
    ConversationArchivedError,
    ConversationService,
    _compose_conversation_info,
    _ConversationRecord,
    _create_conversation_worktree,
    _get_worktree_start_point,
    _plan_conversation_worktree,
)
from openhands.agent_server.dependencies import get_conversation_service
from openhands.agent_server.event_router import event_router
from openhands.agent_server.event_service import EventService
from openhands.agent_server.exceptions import ServiceInactive, UnavailableAgentTool
from openhands.agent_server.models import (
    ConversationInfo,
    ConversationPage,
    ConversationSortOrder,
    StartConversationRequest,
    StoredConversation,
    UpdateConversationRequest,
)
from openhands.agent_server.title_executor import TitleExecutor
from openhands.agent_server.utils import safe_rmtree as _safe_rmtree
from openhands.sdk import LLM, Agent, AgentBase, Message, Tool
from openhands.sdk.agent.acp_agent import ACPAgent
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.request import ConversationWorktreeOptions
from openhands.sdk.conversation.state import (
    ConversationExecutionStatus,
    ConversationState,
)
from openhands.sdk.credential import CredentialSyncError
from openhands.sdk.critic.impl.api import APIBasedCritic
from openhands.sdk.event import ActionEvent, AgentErrorEvent, ObservationEvent
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.event.conversation_state import ConversationStateUpdateEvent
from openhands.sdk.event.llm_convertible import MessageEvent
from openhands.sdk.git.exceptions import GitCommandError
from openhands.sdk.git.utils import run_git_command
from openhands.sdk.llm import MessageToolCall, TextContent
from openhands.sdk.llm.call_context import LLMCallContext
from openhands.sdk.llm.llm_profile_store import LLMProfileStore
from openhands.sdk.mcp.config import dump_mcp_config
from openhands.sdk.secret import SecretSource, StaticSecret
from openhands.sdk.security.confirmation_policy import NeverConfirm
from openhands.sdk.security.risk import SecurityRisk
from openhands.sdk.settings import ACPAgentSettings
from openhands.sdk.subagent.registry import (
    _reset_registry_for_tests,
    get_agent_factory,
)
from openhands.sdk.subagent.schema import AgentDefinition
from openhands.sdk.utils.cipher import Cipher
from openhands.sdk.workspace import LocalWorkspace
from openhands.tools.terminal.definition import TerminalAction, TerminalObservation
from tests.agent_server.conftest import install_test_context


@pytest.mark.parametrize("missing_worktree", ["sibling", "owned"])
def test_worktree_creation_preserves_unmounted_sibling(tmp_path, missing_worktree):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    workspace = LocalWorkspace(working_dir=repo)
    root = tmp_path / "worktrees"
    sibling_id, conversation_id = uuid4(), uuid4()
    sibling_plan = _plan_conversation_worktree(workspace, sibling_id, root, None)
    owned_plan = _plan_conversation_worktree(workspace, conversation_id, root, None)
    assert sibling_plan is not None
    assert owned_plan is not None
    sibling = _create_conversation_worktree(sibling_plan)
    missing_root = Path(sibling.working_dir)
    if missing_worktree == "owned":
        owned = _create_conversation_worktree(owned_plan)
        missing_root = Path(owned.working_dir)
    hidden_root = tmp_path / "unmounted"
    missing_root.rename(hidden_root)

    created = _create_conversation_worktree(owned_plan)

    assert created is not None
    if missing_worktree == "sibling":
        hidden_root.rename(missing_root)
    assert run_git_command(
        ["git", "branch", "--show-current"], sibling.working_dir
    ) == (f"openhands/{sibling_id}")
    assert run_git_command(
        ["git", "branch", "--show-current"], created.working_dir
    ) == (f"openhands/{conversation_id}")


@pytest.fixture
def mock_event_service():
    """Create a mock EventService with stored conversation data."""
    service = AsyncMock(spec=EventService)
    return service


# The agent is no longer stored on meta.json (StoredConversation); it lives in
# base_state.json (ConversationState). Tests that need an agent to build a state
# use this helper instead of reading it back off StoredConversation.
def _sample_agent() -> Agent:
    return Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[])


@pytest.fixture
def sample_stored_conversation():
    """Create a sample StoredConversation for testing."""
    return StoredConversation(
        id=uuid4(),
        workspace=LocalWorkspace(working_dir="workspace/project"),
        confirmation_policy=NeverConfirm(),
        initial_message=None,
        metrics=None,
        created_at=datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
        updated_at=datetime(2025, 1, 1, 12, 30, 0, tzinfo=UTC),
    )


def test_conversation_info_takes_tags_from_the_metadata(sample_stored_conversation):
    """A tag PATCH saves ``meta.json`` before the state, which waits for its lock.

    Until the state catches up, the conversation still shows the new tags.
    """
    stored = sample_stored_conversation.model_copy(
        update={"tags": {"project": "p1", "resolved": "user"}}
    )
    state = ConversationState(
        id=stored.id,
        agent=_sample_agent(),
        workspace=stored.workspace,
        execution_status=ConversationExecutionStatus.RUNNING,
        confirmation_policy=stored.confirmation_policy,
        tags={"project": "p1"},
    )

    info = _compose_conversation_info(stored, state)

    assert info.tags == {"project": "p1", "resolved": "user"}


@pytest.mark.asyncio
async def test_meta_json_has_no_agent_and_reload_uses_base_state(tmp_path):
    """End-to-end single-source-of-truth guarantee.

    A newly started conversation must persist its agent to base_state.json and
    NOT to meta.json. A fresh ConversationService (simulating a server restart)
    must reload the agent from base_state.json.
    """
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    request = StartConversationRequest(
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
    )
    async with ConversationService(conversations_dir=conversations_dir) as service:
        info, _ = await service.start_conversation(request)
        conv_id = info.id

    conv_dir = conversations_dir / conv_id.hex
    meta = json.loads((conv_dir / "meta.json").read_text())
    base_state = json.loads((conv_dir / "base_state.json").read_text())
    # meta.json is agent-free; base_state.json owns the agent.
    assert "agent" not in meta
    assert base_state["agent"]["llm"]["model"] == "gpt-4o"

    # A fresh service (restart) reloads the agent from base_state.json.
    async with ConversationService(conversations_dir=conversations_dir) as service2:
        reloaded = await service2.get_conversation(conv_id)
        assert reloaded is not None
        assert reloaded.agent.llm.model == "gpt-4o"


@pytest.mark.asyncio
async def test_max_budget_per_run_update_survives_restart_and_fork(tmp_path):
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    request = StartConversationRequest(
        agent=_sample_agent(),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        max_budget_per_run=3.0,
    )
    async with ConversationService(conversations_dir=conversations_dir) as service:
        info, _ = await service.start_conversation(request)
        assert info.max_budget_per_run == 3.0
        await service.update_conversation(
            info.id, UpdateConversationRequest(max_budget_per_run=7.5)
        )
        conv_id = info.id

    async with ConversationService(conversations_dir=conversations_dir) as service2:
        reloaded = await service2.get_conversation(conv_id)
        assert reloaded is not None
        assert reloaded.max_budget_per_run == 7.5
        event_service = await service2.get_event_service(conv_id)
        assert event_service is not None
        assert event_service.get_conversation().max_budget_per_run == 7.5

        fork = await service2.fork_conversation(conv_id)
        assert fork is not None
        assert fork.max_budget_per_run == 7.5

        await service2.update_conversation(
            conv_id, UpdateConversationRequest(max_budget_per_run=None)
        )
        cleared = await service2.get_conversation(conv_id)
        assert cleared is not None
        assert cleared.max_budget_per_run is None
        assert event_service.get_conversation().max_budget_per_run is None


@pytest.mark.asyncio
async def test_max_budget_per_run_lives_only_in_base_state(tmp_path):
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    request = StartConversationRequest(
        agent=_sample_agent(),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        max_budget_per_run=3.0,
    )
    async with ConversationService(conversations_dir=conversations_dir) as service:
        info, _ = await service.start_conversation(request)
        await service.update_conversation(
            info.id, UpdateConversationRequest(max_budget_per_run=4.0)
        )
        conversation_dir = conversations_dir / info.id.hex
        base_state = json.loads((conversation_dir / "base_state.json").read_text())
        meta = json.loads((conversation_dir / "meta.json").read_text())
        assert base_state["max_budget_per_run"] == 4.0
        assert "max_budget_per_run" not in meta


@pytest.mark.asyncio
async def test_server_resolved_tool_modules_are_persisted(tmp_path):
    """A lightweight creator need not import the runtime's tool modules."""
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    request = StartConversationRequest(
        agent=Agent(
            llm=LLM(model="gpt-4o", usage_id="test-llm"),
            tools=[Tool(name="terminal")],
        ),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
    )

    async with ConversationService(conversations_dir=conversations_dir) as service:
        info, _ = await service.start_conversation(request)

    meta = json.loads((conversations_dir / info.id.hex / "meta.json").read_text())
    assert meta["tool_module_qualnames"]["terminal"] == (
        "openhands.tools.terminal.definition"
    )


def _encrypted_profile_subagent(tmp_path: Path, cipher: Cipher) -> AgentDefinition:
    """Save profile ``enc`` encrypted at rest and return a sub-agent that uses it."""
    profiles = tmp_path / "profiles"
    LLMProfileStore(base_dir=profiles, cipher=cipher).save(
        "enc",
        LLM(model="gpt-4o", api_key=SecretStr("sk-profile-secret"), usage_id="enc"),
        include_secrets=True,
    )
    return AgentDefinition(
        name="profile-subagent", model="enc", profile_store_dir=str(profiles)
    )


@pytest.fixture
def clean_agent_registry():
    _reset_registry_for_tests()
    yield
    _reset_registry_for_tests()


@pytest.mark.asyncio
async def test_start_conversation_registers_subagents_with_server_cipher(
    tmp_path, clean_agent_registry
):
    """A forwarded sub-agent definition decrypts its profile with the server key."""
    cipher = Cipher("server-secret-key")
    agent_def = _encrypted_profile_subagent(tmp_path, cipher)
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    request = StartConversationRequest(
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
        agent_definitions=[agent_def],
    )

    async with ConversationService(
        conversations_dir=tmp_path / "conversations", cipher=cipher
    ) as service:
        await service.start_conversation(request)
        sub_agent = get_agent_factory("profile-subagent").factory_func(
            LLM(model="gpt-4o", usage_id="parent")
        )

    assert isinstance(sub_agent.llm.api_key, SecretStr)
    assert sub_agent.llm.api_key.get_secret_value() == "sk-profile-secret"


@pytest.mark.asyncio
async def test_resumed_conversation_registers_subagents_with_server_cipher(
    tmp_path, clean_agent_registry
):
    """Definitions restored from meta.json decrypt their profile after a restart."""
    cipher = Cipher("server-secret-key")
    agent_def = _encrypted_profile_subagent(tmp_path, cipher)
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    conversations_dir = tmp_path / "conversations"
    request = StartConversationRequest(
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
        agent_definitions=[agent_def],
    )
    async with ConversationService(
        conversations_dir=conversations_dir, cipher=cipher
    ) as service:
        info, _ = await service.start_conversation(request)
    # A restarted server starts with an empty in-process registry.
    _reset_registry_for_tests()

    async with ConversationService(
        conversations_dir=conversations_dir, cipher=cipher
    ) as restarted:
        await restarted.get_event_service(info.id)
        sub_agent = get_agent_factory("profile-subagent").factory_func(
            LLM(model="gpt-4o", usage_id="parent")
        )

    assert isinstance(sub_agent.llm.api_key, SecretStr)
    assert sub_agent.llm.api_key.get_secret_value() == "sk-profile-secret"


@pytest.mark.asyncio
async def test_agent_tool_from_unimportable_module_rejects_create(tmp_path):
    """The create fails with a client error instead of every message failing."""
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    qualnames = {"qa_ghost_tool": "qa_ghost_tool_missing_module"}

    def request(tools: list[Tool]) -> StartConversationRequest:
        return StartConversationRequest(
            agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=tools),
            workspace=LocalWorkspace(working_dir=str(workspace_dir)),
            confirmation_policy=NeverConfirm(),
            tool_module_qualnames=qualnames,
        )

    async with ConversationService(conversations_dir=conversations_dir) as service:
        with pytest.raises(UnavailableAgentTool) as exc_info:
            await service.start_conversation(request([Tool(name="qa_ghost_tool")]))
        assert "'qa_ghost_tool'" in str(exc_info.value)
        assert "qa_ghost_tool_missing_module" in str(exc_info.value)
        assert not conversations_dir.exists() or not any(conversations_dir.iterdir())

        # An unimportable module whose tool the agent does not use stays a warning.
        info, is_new = await service.start_conversation(request([]))
        assert is_new and info.id is not None


_RESUME_TOOL_MODULE = """
from collections.abc import Sequence
from typing import ClassVar

from openhands.sdk.llm import ImageContent, TextContent
from openhands.sdk.tool import (
    Action, Observation, ToolDefinition, ToolExecutor, register_tool,
)


class QaResumeEchoAction(Action):
    text: str


class QaResumeEchoObservation(Observation):
    out: str

    @property
    def to_llm_content(self) -> Sequence[TextContent | ImageContent]:
        return [TextContent(text=self.out)]


class _Executor(ToolExecutor[QaResumeEchoAction, QaResumeEchoObservation]):
    def __call__(self, action, conversation=None):
        return QaResumeEchoObservation(out=action.text)


class QaResumeEchoTool(ToolDefinition[QaResumeEchoAction, QaResumeEchoObservation]):
    name: ClassVar[str] = "qa_resume_echo"

    @classmethod
    def create(cls, conv_state=None, **params):
        return [
            cls(
                description="Echo",
                action_type=QaResumeEchoAction,
                observation_type=QaResumeEchoObservation,
                executor=_Executor(),
            )
        ]


register_tool("qa_resume_echo", QaResumeEchoTool)
"""


def _unload_tool_module(monkeypatch, module: str, tool: str) -> None:
    """Leave the process as a restarted server without the module finds it.

    The module goes off ``sys.path`` and out of ``sys.modules``, and its tool
    is no longer registered. Each test imports its own module name, so a
    module is never executed twice in one process (its Action and Observation
    classes would then be defined twice, which breaks schema generation).
    """
    from openhands.sdk.tool import registry as tool_registry

    monkeypatch.undo()
    monkeypatch.delitem(sys.modules, module, raising=False)
    with tool_registry._LOCK:
        for reg in (
            tool_registry._REG,
            tool_registry._USABILITY_REG,
            tool_registry._TOOL_CLASSES,
        ):
            reg.pop(tool, None)


@pytest.mark.asyncio
async def test_resume_without_tool_module_drops_tool_instead_of_failing(
    tmp_path, monkeypatch
):
    """#6746: a tool module that is gone after a restart costs only its tool."""
    module_dir = tmp_path / "modules"
    module_dir.mkdir()
    (module_dir / "qa_resume_tools.py").write_text(_RESUME_TOOL_MODULE)
    monkeypatch.syspath_prepend(str(module_dir))
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    request = StartConversationRequest(
        agent=Agent(
            llm=LLM(model="gpt-4o", usage_id="test-llm"),
            tools=[Tool(name="qa_resume_echo"), Tool(name="terminal")],
        ),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
        tool_module_qualnames={"qa_resume_echo": "qa_resume_tools"},
        autotitle=False,
    )
    try:
        async with ConversationService(conversations_dir=conversations_dir) as svc:
            info, _ = await svc.start_conversation(request)
            event_service = await svc.get_event_service(info.id)
            assert event_service is not None
            await event_service.send_message(
                Message(role="user", content=[TextContent(text="hi")])
            )
            assert "qa_resume_echo" in event_service.get_conversation().agent.tools_map
    finally:
        _unload_tool_module(monkeypatch, "qa_resume_tools", "qa_resume_echo")

    async with ConversationService(conversations_dir=conversations_dir) as restarted:
        app = FastAPI()
        app.include_router(conversation_router, prefix="/api")
        app.include_router(event_router, prefix="/api")
        app.dependency_overrides[get_conversation_service] = lambda: restarted
        install_test_context(app, conversation_service=restarted)
        base = f"/api/conversations/{info.id}"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.get(base)).status_code == 200
            sent = await client.post(
                f"{base}/events",
                json={
                    "role": "user",
                    "content": [{"type": "text", "text": "still there?"}],
                    "run": False,
                },
            )
            assert sent.status_code == 200, sent.text
            search = await client.get(f"{base}/events/search")
            assert search.status_code == 200
            assert "still there?" in search.text

        event_service = await restarted.get_event_service(info.id)
        assert event_service is not None
        conversation = event_service.get_conversation()
        assert "qa_resume_echo" not in conversation.agent.tools_map
        assert "terminal" in conversation.agent.tools_map
        assert [t.name for t in conversation.state.agent.tools] == ["terminal"]


def _model_reply(*, text: str = "", tool_call: tuple[str, dict] | None = None):
    from litellm.types.utils import Choices, Message as LiteLLMMessage, ModelResponse

    calls = None
    if tool_call is not None:
        name, arguments = tool_call
        calls = [
            ChatCompletionMessageToolCall(
                id=f"call_{name}",
                type="function",
                function=Function(name=name, arguments=json.dumps(arguments)),
            )
        ]
    return ModelResponse(
        choices=[
            Choices(
                index=0,
                finish_reason="tool_calls" if calls else "stop",
                message=LiteLLMMessage(
                    role="assistant", content=text or None, tool_calls=calls
                ),
            )
        ],
        model="gpt-4o",
    )


@pytest.mark.asyncio
async def test_resume_continues_when_stored_tool_classes_are_gone(
    tmp_path, monkeypatch
):
    """The stored system prompt names a tool whose class no longer exists.

    A restarted server without the module cannot load the stored definitions
    of its tool (the system prompt's tool list, its actions and observations).
    The conversation must still take a message and run, offering the model
    only the tools the resumed agent has.
    """
    module_dir = tmp_path / "modules"
    module_dir.mkdir()
    (module_dir / "qa_gone_tools.py").write_text(
        _RESUME_TOOL_MODULE.replace("qa_resume_echo", "qa_gone_echo").replace(
            "QaResumeEcho", "QaGoneEcho"
        )
    )
    monkeypatch.syspath_prepend(str(module_dir))
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    request = StartConversationRequest(
        agent=Agent(
            llm=LLM(model="gpt-4o", usage_id="test-llm", api_key=SecretStr("k")),
            tools=[Tool(name="qa_gone_echo"), Tool(name="terminal")],
        ),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
        tool_module_qualnames={"qa_gone_echo": "qa_gone_tools"},
        autotitle=False,
    )
    replies = [
        _model_reply(
            tool_call=(
                "qa_gone_echo",
                {"text": "QA_BEFORE_RESTART", "security_risk": "LOW"},
            )
        ),
        _model_reply(text="echoed"),
    ]
    offered: list[list[str]] = []

    async def complete(*args, **kwargs):
        offered.append([t["function"]["name"] for t in kwargs.get("tools") or []])
        return replies.pop(0)

    try:
        with patch("openhands.sdk.llm.llm.litellm_acompletion", new=complete):
            async with ConversationService(conversations_dir=conversations_dir) as svc:
                info, _ = await svc.start_conversation(request)
                event_service = await svc.get_event_service(info.id)
                assert event_service is not None
                await event_service.send_message(
                    Message(role="user", content=[TextContent(text="echo")]),
                    run=True,
                )
                assert event_service._run_task is not None
                await asyncio.wait_for(event_service._run_task, timeout=30)
                events = list(event_service.get_conversation().state.events)
                assert any(
                    isinstance(e, ObservationEvent) and e.tool_name == "qa_gone_echo"
                    for e in events
                )
    finally:
        _unload_tool_module(monkeypatch, "qa_gone_tools", "qa_gone_echo")
    assert not replies
    assert "qa_gone_echo" in offered[0]

    # In a new process the module's classes do not exist either. This one
    # still defines them, so rename the stored kinds to ones nothing defines.
    event_files = sorted((conversations_dir / info.id.hex / "events").glob("*.json"))
    renamed = 0
    for path in event_files:
        text = path.read_text()
        if "QaGoneEcho" in text:
            path.write_text(text.replace("QaGoneEcho", "QaMissingEcho"))
            renamed += 1
    assert renamed >= 3  # the system prompt, the action, the observation

    replies.append(_model_reply(text="still here"))
    offered.clear()
    with patch("openhands.sdk.llm.llm.litellm_acompletion", new=complete):
        async with ConversationService(
            conversations_dir=conversations_dir
        ) as restarted:
            app = FastAPI()
            app.include_router(event_router, prefix="/api")
            app.dependency_overrides[get_conversation_service] = lambda: restarted
            install_test_context(app, conversation_service=restarted)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                sent = await client.post(
                    f"/api/conversations/{info.id}/events",
                    json={
                        "role": "user",
                        "content": [{"type": "text", "text": "still there?"}],
                        "run": True,
                    },
                )
            assert sent.status_code == 200, sent.text
            event_service = await restarted.get_event_service(info.id)
            assert event_service is not None
            if event_service._run_task is not None:
                await asyncio.wait_for(event_service._run_task, timeout=30)
            state = event_service.get_conversation().state
            assert state.execution_status == ConversationExecutionStatus.FINISHED
            assert any(
                isinstance(e, MessageEvent)
                and e.source == "agent"
                and TextContent(text="still here") in e.llm_message.content
                for e in state.events
            )

    assert not replies
    assert len(offered) == 1
    assert "qa_gone_echo" not in offered[0]
    assert "terminal" in offered[0]


def _create_running_terminal_action(tool_call_id: str = "call_1") -> ActionEvent:
    tool_call = MessageToolCall.from_chat_tool_call(
        ChatCompletionMessageToolCall(
            id=tool_call_id,
            type="function",
            function=Function(
                name="terminal",
                arguments='{"command": "sleep 30"}',
            ),
        )
    )
    return ActionEvent(
        thought=[TextContent(text="run sleep")],
        action=TerminalAction(command="sleep 30"),
        tool_name="terminal",
        tool_call_id=tool_call_id,
        tool_call=tool_call,
        llm_response_id="response_1",
        security_risk=SecurityRisk.LOW,
        summary="run sleep",
    )


def _adopt_saved_meta(mock_service: AsyncMock) -> None:
    """Make a mocked ``EventService.save_meta(stored)`` adopt ``stored`` the way
    the real one does once the write succeeds."""

    async def _save_meta(stored: StoredConversation | None = None) -> None:
        if stored is not None:
            mock_service.stored = stored

    mock_service.save_meta.side_effect = _save_meta


def _expire_conversation_lease(conversations_dir: Path, conversation_id) -> None:
    lease_path = conversations_dir / conversation_id.hex / LEASE_FILE_NAME
    payload = json.loads(lease_path.read_text())
    payload["expires_at"] = 0
    lease_path.write_text(json.dumps(payload))


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir()
    (repo_dir / "README.md").write_text("# test repo\n")
    run_git_command(["git", "init", "-b", "main"], repo_dir)
    run_git_command(["git", "add", "README.md"], repo_dir)
    run_git_command(
        [
            "git",
            "-c",
            "user.name=OpenHands Test",
            "-c",
            "user.email=openhands@example.com",
            "commit",
            "-m",
            "init",
        ],
        repo_dir,
    )


@pytest.fixture
def conversation_service(tmp_path):
    """Create a ConversationService instance for testing."""
    worktree_root = tmp_path / "conversation-worktrees"
    service = ConversationService(
        conversations_dir=tmp_path / "conversations",
        conversation_worktree_root=worktree_root,
    )
    # Initialize the _event_services dict to simulate an active service
    service._event_services = {}
    yield service


@pytest.fixture
async def persisted_conversation(tmp_path) -> tuple[Path, UUID]:
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    request = StartConversationRequest(
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
    )
    async with ConversationService(conversations_dir=conversations_dir) as service:
        conversation_info, _ = await service.start_conversation(request)
    return conversations_dir, conversation_info.id


@pytest.mark.asyncio
async def test_start_conversation_registers_and_injects_client_tools(
    conversation_service, tmp_path
):
    """client_tools specs are registered, injected into the agent, and persisted.

    Persistence on ``StoredConversation`` is what allows forks and server
    restarts to re-register the dynamic client tools.
    """
    from openhands.sdk.tool.client_tool import ClientToolSpec

    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    request = StartConversationRequest(
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
        client_tools=[
            ClientToolSpec(
                name="srv_show_dialog",
                description="Show a dialog",
                parameters={
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
            )
        ],
    )

    captured: dict[str, Any] = {}

    async def fake_start_event_service(stored: StoredConversation, **kwargs):
        agent = kwargs["launched"].agent
        captured["stored"] = stored
        captured["agent"] = agent
        service = AsyncMock(spec=EventService)
        service.stored = stored
        service.get_state.return_value = ConversationState(
            id=stored.id,
            agent=agent,
            workspace=stored.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=stored.confirmation_policy,
        )
        return service

    with patch.object(
        conversation_service,
        "_start_event_service",
        side_effect=fake_start_event_service,
    ):
        await conversation_service.start_conversation(request)

    stored = captured["stored"]
    agent = captured["agent"]
    # Injected into the agent's tool specs so _initialize() can resolve it
    assert "srv_show_dialog" in {t.name for t in agent.tools}
    # Persisted so forks / restarts can re-register the dynamic action type
    assert [s.name for s in stored.client_tools] == ["srv_show_dialog"]
    # The class is registered in the global tool registry
    from openhands.sdk.tool.registry import list_registered_tools

    assert "srv_show_dialog" in list_registered_tools()


@pytest.mark.asyncio
async def test_start_conversation_decrypts_encrypted_agent_settings_mcp_env(
    conversation_service, tmp_path
):
    cipher = Cipher("mcp-env-test-key")
    conversation_service.cipher = cipher
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    encrypted_llm_key = cipher.encrypt(SecretStr("sk-plaintext"))
    encrypted_mcp_token = cipher.encrypt(SecretStr("ghp-plaintext"))
    request = StartConversationRequest(
        agent_settings={
            "schema_version": 1,
            "agent_kind": "llm",
            "llm": {
                "model": "gpt-4o",
                "usage_id": "test-llm",
                "api_key": encrypted_llm_key,
            },
            "tools": [],
            "mcp_config": {
                "mcpServers": {
                    "github": {
                        "command": "npx",
                        "env": {
                            "GITHUB_PERSONAL_ACCESS_TOKEN": encrypted_mcp_token,
                        },
                    }
                }
            },
        },
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
        secrets_encrypted=True,
    )
    assert request.agent is None

    captured: dict[str, Any] = {}

    async def fake_start_event_service(stored: StoredConversation, **kwargs):
        agent = kwargs["launched"].agent
        captured["stored"] = stored
        captured["agent"] = agent
        service = AsyncMock(spec=EventService)
        service.stored = stored
        service.get_state.return_value = ConversationState(
            id=stored.id,
            agent=agent,
            workspace=stored.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=stored.confirmation_policy,
        )
        return service

    with patch.object(
        conversation_service,
        "_start_event_service",
        side_effect=fake_start_event_service,
    ):
        await conversation_service.start_conversation(request)

    agent = captured["agent"]
    assert isinstance(agent.llm.api_key, SecretStr)
    assert agent.llm.api_key.get_secret_value() == "sk-plaintext"
    assert (
        dump_mcp_config(agent.mcp_config)["github"]["env"][
            "GITHUB_PERSONAL_ACCESS_TOKEN"
        ]
        == "ghp-plaintext"
    )


@pytest.mark.asyncio
async def test_second_service_does_not_resume_active_running_conversation(tmp_path):
    """A second service should not attach to a live running conversation."""
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    request = StartConversationRequest(
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
    )

    async with ConversationService(conversations_dir=conversations_dir) as primary:
        conversation_info, _ = await primary.start_conversation(request)
        assert primary._event_services is not None

        primary_event_service = primary._event_services[conversation_info.id]
        primary_state = await primary_event_service.get_state()

        running_action = _create_running_terminal_action()
        primary_state.events.append(running_action)
        primary_state.execution_status = ConversationExecutionStatus.RUNNING

        async with ConversationService(
            conversations_dir=conversations_dir,
        ) as secondary:
            assert secondary._event_services is not None
            assert conversation_info.id not in secondary._event_services

            primary_state.events.append(
                ObservationEvent(
                    observation=TerminalObservation.from_text(
                        "done",
                        command="sleep 30",
                        exit_code=0,
                    ),
                    action_id=running_action.id,
                    tool_name="terminal",
                    tool_call_id=running_action.tool_call_id,
                )
            )

        events = primary_state.events[:]
        assert [type(event).__name__ for event in events] == [
            "ActionEvent",
            "ConversationStateUpdateEvent",
            "ObservationEvent",
        ]
        assert not any(isinstance(event, AgentErrorEvent) for event in events)


@pytest.mark.asyncio
async def test_stale_owner_cannot_append_after_lease_takeover(tmp_path):
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    request = StartConversationRequest(
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
    )

    async with ConversationService(conversations_dir=conversations_dir) as primary:
        conversation_info, _ = await primary.start_conversation(request)
        assert primary._event_services is not None
        primary_event_service = primary._event_services[conversation_info.id]
        primary_state = await primary_event_service.get_state()

        running_action = _create_running_terminal_action()
        primary_state.events.append(running_action)
        primary_state.execution_status = ConversationExecutionStatus.RUNNING
        _expire_conversation_lease(conversations_dir, conversation_info.id)

        async with ConversationService(
            conversations_dir=conversations_dir,
        ) as secondary:
            assert secondary._event_services is not None
            secondary_event_service = secondary._event_services[conversation_info.id]
            secondary_state = await secondary_event_service.get_state()

            assert any(
                isinstance(event, AgentErrorEvent)
                for event in secondary_state.events[:]
            )

            with pytest.raises(ConversationOwnershipLostError):
                primary_state.events.append(
                    ObservationEvent(
                        observation=TerminalObservation.from_text(
                            "late result",
                            command="sleep 30",
                            exit_code=0,
                        ),
                        action_id=running_action.id,
                        tool_name="terminal",
                        tool_call_id=running_action.tool_call_id,
                    )
                )

            with pytest.raises(ConversationOwnershipLostError):
                primary_state.execution_status = ConversationExecutionStatus.ERROR


@pytest.mark.asyncio
async def test_stale_owner_refused_update_leaves_no_trace(tmp_path):
    """A metadata update refused for lost ownership changes nothing visible."""
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    request = StartConversationRequest(
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
        tags={"env": "old"},
    )

    async with ConversationService(conversations_dir=conversations_dir) as primary:
        conversation_info, _ = await primary.start_conversation(request)
        conversation_id = conversation_info.id
        await primary.update_conversation(
            conversation_id, UpdateConversationRequest(title="Original")
        )
        _expire_conversation_lease(conversations_dir, conversation_id)
        meta_file = conversations_dir / conversation_id.hex / "meta.json"

        async with ConversationService(
            conversations_dir=conversations_dir,
        ) as secondary:
            await secondary.update_conversation(
                conversation_id, UpdateConversationRequest(title="New owner")
            )
            meta_before = meta_file.read_text()

            with pytest.raises(ConversationOwnershipLostError):
                await primary.update_conversation(
                    conversation_id,
                    UpdateConversationRequest(
                        title="Stale owner", tags={"env": "stale"}
                    ),
                )

            assert meta_file.read_text() == meta_before
            info = await primary.get_conversation(conversation_id)
            assert info is not None
            assert info.title == "Original"
            assert info.tags == {"env": "old"}
            assert primary._event_services is not None
            state = await primary._event_services[conversation_id].get_state()
            assert state.tags == {"env": "old"}


@pytest.mark.asyncio
async def test_event_services_use_centralized_lease_renewal(tmp_path):
    """Event services created by ConversationService should not spawn
    their own lease renewal tasks — renewal is handled centrally."""
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    request = StartConversationRequest(
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
    )

    async with ConversationService(conversations_dir=conversations_dir) as svc:
        info, _ = await svc.start_conversation(request)
        assert svc._event_services is not None
        es = svc._event_services[info.id]

        # Per-service renewal task should NOT be created
        assert es._lease_task is None
        assert es._external_lease_renewal is True

        # Centralized task should exist
        assert svc._lease_renewal_task is not None
        assert not svc._lease_renewal_task.done()

    # After __aexit__, centralized task should be cleaned up
    assert svc._lease_renewal_task is None


@pytest.mark.asyncio
async def test_centralized_lease_renewal_invokes_renew(tmp_path):
    """The centralized loop calls renew_lease() on every active service."""
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    request = StartConversationRequest(
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
    )

    with patch(
        "openhands.agent_server.conversation_service.LEASE_RENEW_INTERVAL_SECONDS",
        0.05,
    ):
        async with ConversationService(conversations_dir=conversations_dir) as svc:
            info1, _ = await svc.start_conversation(request)
            info2, _ = await svc.start_conversation(request)
            assert svc._event_services is not None
            es1 = svc._event_services[info1.id]
            es2 = svc._event_services[info2.id]

            renew_calls: dict[str, int] = {"es1": 0, "es2": 0}
            original_renew1 = es1.renew_lease
            original_renew2 = es2.renew_lease

            def counting_renew1():
                renew_calls["es1"] += 1
                original_renew1()

            def counting_renew2():
                renew_calls["es2"] += 1
                original_renew2()

            es1.renew_lease = counting_renew1  # type: ignore[method-assign]
            es2.renew_lease = counting_renew2  # type: ignore[method-assign]

            # Wait for at least 2 renewal cycles
            await asyncio.sleep(0.15)

            assert renew_calls["es1"] >= 1, "renew_lease not called on es1"
            assert renew_calls["es2"] >= 1, "renew_lease not called on es2"


@pytest.mark.asyncio
async def test_event_services_share_dedicated_run_executor(tmp_path):
    """Event services created by ConversationService should share a single
    dedicated thread pool for conversation.run() calls."""
    from concurrent.futures import ThreadPoolExecutor

    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    request = StartConversationRequest(
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
    )

    async with ConversationService(
        conversations_dir=conversations_dir, max_concurrent_runs=5
    ) as svc:
        info, _ = await svc.start_conversation(request)
        assert svc._event_services is not None
        es = svc._event_services[info.id]

        # A dedicated executor should exist on the service
        assert svc._run_executor is not None
        assert isinstance(svc._run_executor, ThreadPoolExecutor)
        assert svc._run_executor._max_workers == 5

        # EventService should share the same executor instance
        assert es._run_executor is svc._run_executor

    # After __aexit__, executor should be shut down
    assert svc._run_executor is None


@pytest.mark.asyncio
async def test_prepare_for_sandbox_pause_drains_active_services(tmp_path):
    service = ConversationService(conversations_dir=tmp_path / "conversations")
    await service.__aenter__()
    first_id = uuid4()
    second_id = uuid4()
    first = AsyncMock(spec=EventService)
    second = AsyncMock(spec=EventService)
    second.__aexit__.side_effect = [
        CredentialSyncError("broker unavailable"),
        None,
    ]
    assert service._event_services is not None
    service._event_services = {first_id: first, second_id: second}
    service._credential_bindings = {first_id: {"CODEX_AUTH_JSON": MagicMock()}}

    with pytest.raises(CredentialSyncError, match="broker unavailable"):
        await service.prepare_for_sandbox_pause()

    assert service._event_services == {second_id: second}
    assert service._credential_bindings

    await service.prepare_for_sandbox_pause()

    assert service._event_services == {}
    assert service._credential_bindings == {}
    first.__aexit__.assert_awaited_once_with(None, None, None)
    assert second.__aexit__.await_count == 2
    await service.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_conversation_lifecycle_serializes_only_matching_ids(tmp_path):
    service = ConversationService(conversations_dir=tmp_path / "conversations")
    first_id = uuid4()
    second_id = uuid4()
    same_id_entered = asyncio.Event()
    other_id_entered = asyncio.Event()

    async def enter_lifecycle(conversation_id: UUID, entered: asyncio.Event):
        async with service._conversation_lifecycle(conversation_id):
            entered.set()

    async with service._conversation_lifecycle(first_id):
        same_id_task = asyncio.create_task(enter_lifecycle(first_id, same_id_entered))
        other_id_task = asyncio.create_task(
            enter_lifecycle(second_id, other_id_entered)
        )
        await asyncio.wait_for(other_id_entered.wait(), timeout=1)
        assert not same_id_entered.is_set()

    await asyncio.gather(same_id_task, other_id_task)
    assert same_id_entered.is_set()


@pytest.mark.asyncio
async def test_conversation_read_completes_while_another_conversation_starts(
    tmp_path,
):
    """A conversation-scoped read must not queue behind an unrelated start.

    Lifecycle work once ran under a single process-wide lock, so any request
    that resolved an ``EventService`` waited for a start, fork, delete or
    eviction happening elsewhere in the process — for an unrelated
    conversation. Drive the public API rather than the lock helper so the
    guarantee is checked where callers actually hit it.
    """
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    def request() -> StartConversationRequest:
        return StartConversationRequest(
            agent=_sample_agent(),
            workspace=LocalWorkspace(working_dir=str(workspace_dir)),
            confirmation_policy=NeverConfirm(),
        )

    async with ConversationService(conversations_dir=conversations_dir) as service:
        live, _ = await service.start_conversation(request())

        start_entered = asyncio.Event()
        release_start = asyncio.Event()
        start_event_service = service._start_event_service

        async def blocking_start(stored: StoredConversation, **kwargs) -> EventService:
            # Wedge the *other* conversation inside its own lifecycle section.
            if stored.id != live.id:
                start_entered.set()
                await release_start.wait()
            return await start_event_service(stored, **kwargs)

        with patch.object(service, "_start_event_service", side_effect=blocking_start):
            starting = asyncio.create_task(service.start_conversation(request()))
            await asyncio.wait_for(start_entered.wait(), timeout=5)
            try:
                assert (
                    await asyncio.wait_for(
                        service.get_event_service(live.id), timeout=5
                    )
                    is not None
                )
            finally:
                release_start.set()
                await asyncio.wait_for(starting, timeout=5)


@pytest.mark.asyncio
async def test_prepare_for_sandbox_pause_blocks_new_hydration(
    persisted_conversation,
):
    conversations_dir, conversation_id = persisted_conversation
    service = ConversationService(conversations_dir=conversations_dir)
    await service.__aenter__()
    existing_id = uuid4()
    existing = AsyncMock(spec=EventService)
    close_entered = asyncio.Event()
    finish_close = asyncio.Event()
    hydration_entered = asyncio.Event()
    record = service._conversation_records[conversation_id]
    hydrated = AsyncMock(spec=EventService)
    hydrated.stored = record.stored

    async def close(*_args):
        close_entered.set()
        await finish_close.wait()

    async def hydrate(*_args, **_kwargs):
        hydration_entered.set()
        assert service._event_services is not None
        service._event_services[conversation_id] = hydrated
        return hydrated

    existing.__aexit__.side_effect = close
    assert service._event_services is not None
    service._event_services[existing_id] = existing

    try:
        with patch.object(service, "_start_event_service", side_effect=hydrate):
            pause_task = asyncio.create_task(service.prepare_for_sandbox_pause())
            await asyncio.wait_for(close_entered.wait(), timeout=1)
            hydration_task = asyncio.create_task(
                service.get_event_service(conversation_id)
            )
            await asyncio.sleep(0)
            assert not hydration_entered.is_set()

            finish_close.set()
            await asyncio.wait_for(pause_task, timeout=1)
            # The pause must have closed the pre-existing service. A hydration
            # that resumed the moment the pause released the lifecycle gate may
            # already have added its own service, so assert on the closed one
            # rather than on the dict being empty.
            assert existing_id not in service._event_services
            assert await asyncio.wait_for(hydration_task, timeout=1) is hydrated
            assert service._event_services[conversation_id] is hydrated
    finally:
        finish_close.set()
        await service.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_prepare_for_sandbox_pause_closes_services_concurrently(tmp_path):
    service = ConversationService(conversations_dir=tmp_path / "conversations")
    await service.__aenter__()
    first = AsyncMock(spec=EventService)
    second = AsyncMock(spec=EventService)
    all_started = asyncio.Event()
    started = 0

    async def close(*_args):
        nonlocal started
        started += 1
        if started == 2:
            all_started.set()
        await asyncio.wait_for(all_started.wait(), timeout=1)

    first.__aexit__.side_effect = close
    second.__aexit__.side_effect = close
    assert service._event_services is not None
    service._event_services = {uuid4(): first, uuid4(): second}

    await service.prepare_for_sandbox_pause()

    assert service._event_services == {}
    first.__aexit__.assert_awaited_once_with(None, None, None)
    second.__aexit__.assert_awaited_once_with(None, None, None)
    await service.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_shutdown_retains_credential_close_failure_for_retry(tmp_path):
    service = ConversationService(conversations_dir=tmp_path / "conversations")
    await service.__aenter__()
    conversation_id = uuid4()
    runtime = AsyncMock(spec=EventService)
    runtime.__aexit__.side_effect = [
        CredentialSyncError("broker unavailable"),
        None,
    ]
    record = MagicMock()
    binding = MagicMock()
    assert service._event_services is not None
    service._event_services[conversation_id] = runtime
    service._conversation_records[conversation_id] = record
    service._credential_bindings[conversation_id] = {"CODEX_AUTH_JSON": binding}

    with pytest.raises(CredentialSyncError, match="broker unavailable"):
        await service.__aexit__(None, None, None)

    assert service._event_services == {conversation_id: runtime}
    assert service._conversation_records == {conversation_id: record}
    assert service._credential_bindings == {
        conversation_id: {"CODEX_AUTH_JSON": binding}
    }
    assert service._run_executor is None
    assert service._lease_renewal_task is not None
    assert not service._lease_renewal_task.done()

    await service.__aexit__(None, None, None)

    assert runtime.__aexit__.await_count == 2
    assert service._event_services is None
    assert service._conversation_records == {}
    assert service._credential_bindings == {}


@pytest.mark.asyncio
async def test_shutdown_prioritizes_credential_failure_across_runtimes(tmp_path):
    service = ConversationService(conversations_dir=tmp_path / "conversations")
    await service.__aenter__()
    first_id = uuid4()
    second_id = uuid4()
    first = AsyncMock(spec=EventService)
    second = AsyncMock(spec=EventService)
    first.__aexit__.side_effect = OSError("save failed")
    second.__aexit__.side_effect = CredentialSyncError("broker unavailable")
    assert service._event_services is not None
    service._event_services = {first_id: first, second_id: second}
    service._conversation_records = {
        first_id: MagicMock(),
        second_id: MagicMock(),
    }

    with pytest.raises(CredentialSyncError, match="broker unavailable"):
        await service.__aexit__(None, None, None)

    assert service._event_services == {first_id: first, second_id: second}

    first.__aexit__.side_effect = None
    second.__aexit__.side_effect = None
    await service.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_restart_resumes_conversations_after_non_graceful_shutdown(tmp_path):
    """Reproduces the crash-recovery bug: after a non-graceful shutdown the lease
    file is left on disk pointing at a still-future expires_at. A fresh server
    started before the TTL elapses must still pick up the conversation rather
    than skipping it for up to the full TTL window.
    """
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    request = StartConversationRequest(
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
    )

    async with ConversationService(conversations_dir=conversations_dir) as primary:
        conversation_info, _ = await primary.start_conversation(request)
        conversation_id = conversation_info.id

    # Simulate a non-graceful shutdown: forge a lease pointing at a PID
    # that is guaranteed not to be running, with a far-future expires_at.
    # A clean exit would have removed the lease via release(); a crash
    # leaves it behind, which is what we are reproducing here.
    lease_path = conversations_dir / conversation_id.hex / LEASE_FILE_NAME
    forged_payload = {
        "owner_instance_id": "ghost-instance-from-crashed-server",
        "generation": 1,
        "expires_at": time.time() + 3600.0,
        "owner_host": socket.gethostname(),
        "owner_pid": 2**31 - 1,
    }
    lease_path.write_text(json.dumps(forged_payload))

    async with ConversationService(conversations_dir=conversations_dir) as restarted:
        assert restarted._event_services is not None
        assert conversation_id not in restarted._event_services
        restarted_event_service = await restarted.get_event_service(conversation_id)
        assert restarted_event_service is not None, (
            "Lazy hydration failed to pick up an existing conversation whose "
            "lease was left orphaned by a non-graceful shutdown."
        )


@pytest.mark.asyncio
async def test_startup_and_search_do_not_hydrate_idle_conversation(tmp_path):
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    request = StartConversationRequest(
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
    )
    async with ConversationService(conversations_dir=conversations_dir) as primary:
        conversation_info, _ = await primary.start_conversation(request)

    restarted = ConversationService(conversations_dir=conversations_dir)
    with patch.object(
        restarted,
        "_start_event_service",
        side_effect=AssertionError("idle conversation should remain unloaded"),
    ):
        async with restarted:
            assert restarted._event_services == {}
            assert conversation_info.id in restarted._conversation_records

            page = await restarted.search_conversations()
            assert [item.id for item in page.items] == [conversation_info.id]
            assert await restarted.count_conversations() == 1
            assert restarted._event_services == {}


@pytest.mark.asyncio
async def test_concurrent_access_hydrates_conversation_once(tmp_path):
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    request = StartConversationRequest(
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
    )
    async with ConversationService(conversations_dir=conversations_dir) as primary:
        conversation_info, _ = await primary.start_conversation(request)

    async with ConversationService(conversations_dir=conversations_dir) as restarted:
        with patch.object(
            restarted,
            "_start_event_service",
            wraps=restarted._start_event_service,
        ) as start_event_service:
            services = await asyncio.gather(
                *[restarted.get_event_service(conversation_info.id) for _ in range(5)]
            )

        assert start_event_service.await_count == 1
        assert services[0] is not None
        assert all(service is services[0] for service in services)


@pytest.mark.asyncio
async def test_status_filters_refresh_unloaded_shared_state(persisted_conversation):
    conversations_dir, conversation_id = persisted_conversation

    async with ConversationService(conversations_dir=conversations_dir) as primary:
        primary_runtime = await primary.get_event_service(conversation_id)
        assert primary_runtime is not None

        async with ConversationService(conversations_dir=conversations_dir) as observer:
            assert observer._event_services == {}
            assert (
                observer._conversation_records[conversation_id].execution_status
                == ConversationExecutionStatus.IDLE
            )

            primary_state = await primary_runtime.get_state()
            primary_state.execution_status = ConversationExecutionStatus.RUNNING
            assert (
                await observer.count_conversations(
                    execution_status=ConversationExecutionStatus.RUNNING
                )
                == 1
            )

            primary_state.execution_status = ConversationExecutionStatus.PAUSED
            page = await observer.search_conversations(
                execution_status=ConversationExecutionStatus.PAUSED
            )
            assert [item.id for item in page.items] == [conversation_id]
            assert observer._event_services == {}


@pytest.mark.asyncio
async def test_finished_status_refresh_invalidates_cached_info(persisted_conversation):
    """A persisted status change invalidates the observer's cached row.

    The observer caches a ``ConversationInfo`` for an IDLE snapshot. After the
    owner finishes the conversation, a filtered search must serve the refreshed
    ``FINISHED`` status rather than the stale cached ``IDLE`` row.
    """
    conversations_dir, conversation_id = persisted_conversation

    async with ConversationService(conversations_dir=conversations_dir) as primary:
        primary_runtime = await primary.get_event_service(conversation_id)
        assert primary_runtime is not None

        async with ConversationService(conversations_dir=conversations_dir) as observer:
            # Populate the observer's catalog entry + cached_info from the IDLE
            # snapshot (unfiltered search does not refresh statuses).
            initial = await observer.search_conversations()
            assert [item.id for item in initial.items] == [conversation_id]
            record = observer._conversation_records[conversation_id]
            assert record.cached_info is not None
            assert record.execution_status == ConversationExecutionStatus.IDLE
            cold_info = await observer.get_conversation(conversation_id)
            assert cold_info is not None and cold_info.run_active is None

            # Primary finishes the conversation behind the observer's back.
            primary_state = await primary_runtime.get_state()
            primary_state.execution_status = ConversationExecutionStatus.FINISHED

            # The observer's filtered search refreshes statuses; it must not
            # serve the stale cached IDLE ConversationInfo.
            page = await observer.search_conversations(
                execution_status=ConversationExecutionStatus.FINISHED
            )
            assert [item.id for item in page.items] == [conversation_id]
            assert (
                page.items[0].execution_status == ConversationExecutionStatus.FINISHED
            )

            # An unfiltered search must also surface the refreshed status rather
            # than the stale cached IDLE row (which would otherwise persist
            # forever for a finished conversation).
            unfiltered = await observer.search_conversations()
            assert [item.id for item in unfiltered.items] == [conversation_id]
            assert (
                unfiltered.items[0].execution_status
                == ConversationExecutionStatus.FINISHED
            )
            assert observer._event_services == {}


@pytest.mark.asyncio
async def test_search_refreshes_cached_info_on_metadata_only_update(
    persisted_conversation,
):
    """Metadata-only updates (meta.json) invalidate the cached row.

    ``cached_info`` embeds ``StoredConversation`` metadata (title, metrics) but
    is keyed by ``base_state.json`` alone. A live conversation changing only
    ``stored`` metadata — e.g. auto-title — must not be served the stale row.
    """
    conversations_dir, conversation_id = persisted_conversation

    async with ConversationService(conversations_dir=conversations_dir) as service:
        runtime = await service.get_event_service(conversation_id)
        assert runtime is not None

        # Populate the cached ConversationInfo from the untitled snapshot.
        initial = await service.search_conversations()
        assert [item.id for item in initial.items] == [conversation_id]
        assert initial.items[0].title is None
        record = service._conversation_records[conversation_id]
        assert record.cached_info is not None

        # Change only stored metadata; base_state.json is untouched.
        runtime.stored = runtime.stored.model_copy(update={"title": "Generated Title"})
        await runtime.save_meta()

        page = await service.search_conversations()
        assert [item.id for item in page.items] == [conversation_id]
        assert page.items[0].title == "Generated Title"
        assert service._event_services is not None
        assert set(service._event_services) == {conversation_id}


@pytest.mark.asyncio
async def test_search_refreshes_cached_info_on_a_tags_only_update(
    persisted_conversation,
):
    """New tags in meta.json show on a cached row before the state is saved."""
    conversations_dir, conversation_id = persisted_conversation

    async with ConversationService(conversations_dir=conversations_dir) as service:
        runtime = await service.get_event_service(conversation_id)
        assert runtime is not None

        initial = await service.search_conversations()
        assert initial.items[0].tags == {}
        assert service._conversation_records[conversation_id].cached_info is not None

        # Change only the tags in meta.json; base_state.json is untouched.
        runtime.stored = runtime.stored.model_copy(
            update={"tags": {"resolved": "user"}}
        )
        await runtime.save_meta()

        page = await service.search_conversations()
        assert page.items[0].tags == {"resolved": "user"}


@pytest.mark.asyncio
async def test_waiting_hydration_cannot_restore_deleted_conversation(
    persisted_conversation,
):
    conversations_dir, conversation_id = persisted_conversation

    async with ConversationService(conversations_dir=conversations_dir) as service:
        record = service._conversation_records[conversation_id]
        state = ConversationState(
            id=conversation_id,
            agent=_sample_agent(),
            workspace=record.stored.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=record.stored.confirmation_policy,
        )
        deleting_runtime = AsyncMock(spec=EventService)
        deleting_runtime.is_open.return_value = True
        deleting_runtime.stored = record.stored
        deleting_runtime.get_state.return_value = state
        deleting_runtime.conversation_dir = conversations_dir / conversation_id.hex

        replacement_runtime = AsyncMock(spec=EventService)
        replacement_runtime.stored = record.stored

        async def publish_replacement(
            _stored: StoredConversation, *, agent: AgentBase | None = None
        ) -> EventService:
            assert service._event_services is not None
            service._event_services[conversation_id] = replacement_runtime
            service._conversation_records[conversation_id] = record
            return replacement_runtime

        with (
            patch.object(
                service,
                "_start_event_service",
                side_effect=publish_replacement,
            ) as start_event_service,
            patch("openhands.agent_server.conversation_service.safe_rmtree"),
        ):
            conversation_lock = service._get_conversation_lock(conversation_id)
            await conversation_lock.acquire()
            try:
                getter_task = asyncio.create_task(
                    service.get_event_service(conversation_id)
                )
                await asyncio.sleep(0)
                assert service._event_services is not None
                service._event_services[conversation_id] = deleting_runtime
                delete_task = asyncio.create_task(
                    service.delete_conversation(conversation_id)
                )
                await asyncio.sleep(0)
            finally:
                conversation_lock.release()

            getter_result, deleted = await asyncio.gather(getter_task, delete_task)

        assert getter_result is deleting_runtime
        assert deleted is True
        start_event_service.assert_not_awaited()
        assert service._event_services is not None
        assert conversation_id not in service._event_services
        assert conversation_id not in service._conversation_records


@pytest.mark.asyncio
async def test_shutdown_closes_runtime_from_in_flight_hydration(
    persisted_conversation,
):
    conversations_dir, conversation_id = persisted_conversation
    service = ConversationService(conversations_dir=conversations_dir)
    await service.__aenter__()
    record = service._conversation_records[conversation_id]
    state = ConversationState(
        id=conversation_id,
        agent=_sample_agent(),
        workspace=record.stored.workspace,
        execution_status=ConversationExecutionStatus.IDLE,
        confirmation_policy=record.stored.confirmation_policy,
    )
    startup_entered = asyncio.Event()
    finish_startup = asyncio.Event()
    runtime = AsyncMock(spec=EventService)
    runtime.stored = record.stored
    runtime.get_state.return_value = state

    async def blocking_start() -> None:
        startup_entered.set()
        await finish_startup.wait()

    async def close_on_exit(*_args) -> None:
        await runtime.close()

    runtime.start.side_effect = blocking_start
    runtime.__aexit__.side_effect = close_on_exit

    try:
        with patch(
            "openhands.agent_server.conversation_service.EventService",
            return_value=runtime,
        ):
            hydration_task = asyncio.create_task(
                service.get_event_service(conversation_id)
            )
            await asyncio.wait_for(startup_entered.wait(), timeout=1)
            shutdown_task = asyncio.create_task(service.__aexit__(None, None, None))
            await asyncio.sleep(0)
            finish_startup.set()
            hydrated_runtime, _ = await asyncio.wait_for(
                asyncio.gather(hydration_task, shutdown_task), timeout=1
            )
    finally:
        finish_startup.set()
        if service._event_services is not None:
            await service.__aexit__(None, None, None)

    assert hydrated_runtime is runtime
    assert service._event_services is None
    assert service._conversation_records == {}
    runtime.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_fork_rejects_id_of_unloaded_persisted_conversation(tmp_path):
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    request = StartConversationRequest(
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
    )
    async with ConversationService(conversations_dir=conversations_dir) as primary:
        source, _ = await primary.start_conversation(request)
        target, _ = await primary.start_conversation(request)

    target_meta = conversations_dir / target.id.hex / "meta.json"
    original_meta = target_meta.read_text()
    async with ConversationService(conversations_dir=conversations_dir) as restarted:
        assert restarted._event_services == {}
        with pytest.raises(ValueError, match="already exists"):
            await restarted.fork_conversation(source.id, fork_id=target.id)

    assert target_meta.read_text() == original_meta


class TestConversationServiceSearchConversations:
    """Test cases for ConversationService.search_conversations method."""

    @pytest.mark.asyncio
    async def test_search_conversations_inactive_service(self, conversation_service):
        """Test that search_conversations raises ValueError when service is inactive."""
        conversation_service._event_services = None

        with pytest.raises(ServiceInactive):
            await conversation_service.search_conversations()

    @pytest.mark.asyncio
    async def test_search_conversations_empty_result(self, conversation_service):
        """Test search_conversations with no conversations."""
        result = await conversation_service.search_conversations()

        assert isinstance(result, ConversationPage)
        assert result.items == []
        assert result.next_page_id is None

    @pytest.mark.asyncio
    async def test_search_conversations_basic(
        self, conversation_service, sample_stored_conversation
    ):
        """Test basic search_conversations functionality."""
        # Create mock event service
        mock_service = AsyncMock(spec=EventService)
        mock_service.stored = sample_stored_conversation
        mock_state = ConversationState(
            id=sample_stored_conversation.id,
            agent=_sample_agent(),
            workspace=sample_stored_conversation.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=sample_stored_conversation.confirmation_policy,
        )
        mock_service.get_state.return_value = mock_state

        conversation_id = sample_stored_conversation.id
        conversation_service._event_services[conversation_id] = mock_service

        result = await conversation_service.search_conversations()

        assert len(result.items) == 1
        assert result.items[0].id == conversation_id
        assert result.items[0].execution_status == ConversationExecutionStatus.IDLE
        assert result.next_page_id is None

    @pytest.mark.asyncio
    async def test_archive_filter_is_independent_from_runtime(
        self, conversation_service, sample_stored_conversation
    ):
        conversation_id = sample_stored_conversation.id
        state = ConversationState(
            id=conversation_id,
            agent=_sample_agent(),
            workspace=sample_stored_conversation.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=sample_stored_conversation.confirmation_policy,
        )
        directory = conversation_service.conversations_dir / conversation_id.hex
        directory.mkdir(parents=True)
        (directory / "meta.json").write_text(
            sample_stored_conversation.model_dump_json()
        )
        (directory / "base_state.json").write_text(state.model_dump_json())

        mock_service = AsyncMock(spec=EventService)
        mock_service.stored = sample_stored_conversation
        mock_service.get_state.return_value = state
        conversation_service._event_services[conversation_id] = mock_service
        await conversation_service._reconcile_active_records()
        conversation_service._event_services.pop(conversation_id)

        archived = await conversation_service.set_conversation_archived(
            conversation_id, archived=True
        )
        assert archived is not None
        assert archived.archived_at is not None
        assert conversation_id not in conversation_service._event_services
        assert (await conversation_service.search_conversations()).items == []
        assert [
            item.id
            for item in (
                await conversation_service.search_conversations(archived=True)
            ).items
        ] == [conversation_id]
        assert await conversation_service.count_conversations() == 0
        assert await conversation_service.count_conversations(archived=True) == 1
        assert (
            await conversation_service.count_conversations(
                ConversationExecutionStatus.IDLE, archived=True
            )
            == 1
        )

        restored = await conversation_service.set_conversation_archived(
            conversation_id, archived=False
        )
        assert restored is not None
        assert restored.archived_at is None
        assert conversation_id not in conversation_service._event_services
        assert [
            item.id
            for item in (await conversation_service.search_conversations()).items
        ] == [conversation_id]
        assert await conversation_service.count_conversations() == 1
        assert await conversation_service.count_conversations(archived=True) == 0

    @pytest.mark.asyncio
    async def test_archive_keeps_metadata_replaced_by_live_service(
        self, conversation_service, sample_stored_conversation
    ):
        conversation_id = sample_stored_conversation.id
        state = ConversationState(
            id=conversation_id,
            agent=_sample_agent(),
            workspace=sample_stored_conversation.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=sample_stored_conversation.confirmation_policy,
        )
        directory = conversation_service.conversations_dir / conversation_id.hex
        directory.mkdir(parents=True)
        (directory / "base_state.json").write_text(state.model_dump_json())
        live_service = AsyncMock(spec=EventService)
        live_service.stored = sample_stored_conversation
        live_service.get_state.return_value = state
        live_service.is_open.return_value = True
        conversation_service._event_services[conversation_id] = live_service
        await conversation_service._reconcile_active_records()
        # e.g. switch_acp_model or credential scrubbing replace the live copy
        # without syncing the catalog record.
        live_service.stored = sample_stored_conversation.model_copy(
            update={"title": "Live title"}
        )

        archived = await conversation_service.set_conversation_archived(
            conversation_id, archived=True
        )

        assert archived is not None and archived.title == "Live title"
        assert live_service.stored.title == "Live title"
        assert live_service.stored.archived_at is not None
        live_service.close.assert_awaited_once()
        persisted = json.loads((directory / "meta.json").read_text())
        assert persisted["title"] == "Live title"

    @pytest.mark.asyncio
    async def test_archived_conversation_is_still_deletable(
        self, conversation_service, sample_stored_conversation
    ):
        """``DELETE`` must reach archived conversations, not 400 on them."""
        conversation_id = sample_stored_conversation.id
        state = ConversationState(
            id=conversation_id,
            agent=_sample_agent(),
            workspace=sample_stored_conversation.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=sample_stored_conversation.confirmation_policy,
        )
        directory = conversation_service.conversations_dir / conversation_id.hex
        directory.mkdir(parents=True)
        (directory / "meta.json").write_text(
            sample_stored_conversation.model_dump_json()
        )
        (directory / "base_state.json").write_text(state.model_dump_json())

        mock_service = AsyncMock(spec=EventService)
        mock_service.stored = sample_stored_conversation
        mock_service.get_state.return_value = state
        mock_service.conversation_dir = directory
        mock_service.is_open.return_value = False
        conversation_service._event_services[conversation_id] = mock_service
        await conversation_service._reconcile_active_records()
        conversation_service._event_services.pop(conversation_id)

        archived = await conversation_service.set_conversation_archived(
            conversation_id, archived=True
        )
        assert archived is not None and archived.archived_at is not None

        assert await conversation_service.delete_conversation(conversation_id) is True
        assert conversation_id not in conversation_service._conversation_records
        assert not directory.exists()

    @pytest.mark.asyncio
    async def test_start_on_archived_conversation_raises_instead_of_succeeding(
        self, conversation_service, sample_stored_conversation, tmp_path
    ):
        """Resuming an archived id must fail, not return 200 for a dead runtime.

        Before this guard, ``_start_conversation`` composed the record into a
        ``ConversationInfo`` and reported success while leaving the archived
        conversation unstarted.
        """
        conversation_id = sample_stored_conversation.id
        state = ConversationState(
            id=conversation_id,
            agent=_sample_agent(),
            workspace=sample_stored_conversation.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=sample_stored_conversation.confirmation_policy,
        )
        directory = conversation_service.conversations_dir / conversation_id.hex
        directory.mkdir(parents=True)
        (directory / "meta.json").write_text(
            sample_stored_conversation.model_dump_json()
        )
        (directory / "base_state.json").write_text(state.model_dump_json())

        mock_service = AsyncMock(spec=EventService)
        mock_service.stored = sample_stored_conversation
        mock_service.get_state.return_value = state
        mock_service.is_open.return_value = False
        conversation_service._event_services[conversation_id] = mock_service
        await conversation_service._reconcile_active_records()
        conversation_service._event_services.pop(conversation_id)

        assert (
            await conversation_service.set_conversation_archived(
                conversation_id, archived=True
            )
            is not None
        )

        workspace_dir = tmp_path / "resume-workspace"
        workspace_dir.mkdir()
        request = StartConversationRequest(
            agent=_sample_agent(),
            workspace=LocalWorkspace(working_dir=str(workspace_dir)),
            confirmation_policy=NeverConfirm(),
            conversation_id=conversation_id,
        )

        with pytest.raises(ConversationArchivedError):
            await conversation_service.start_conversation(request)

        # The failed start must not leave a runtime behind.
        assert conversation_id not in conversation_service._event_services
        assert len(conversation_service._conversation_records) == 1

    @pytest.mark.asyncio
    async def test_archived_history_remains_readable(
        self, conversation_service, sample_stored_conversation, tmp_path
    ):
        """Archiving releases the runtime but must not hide event history."""
        conversation_id = sample_stored_conversation.id
        state = ConversationState(
            id=conversation_id,
            agent=_sample_agent(),
            workspace=sample_stored_conversation.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=sample_stored_conversation.confirmation_policy,
        )
        directory = conversation_service.conversations_dir / conversation_id.hex
        directory.mkdir(parents=True)
        (directory / "meta.json").write_text(
            sample_stored_conversation.model_dump_json()
        )
        (directory / "base_state.json").write_text(state.model_dump_json())

        mock_service = AsyncMock(spec=EventService)
        mock_service.stored = sample_stored_conversation
        mock_service.get_state.return_value = state
        mock_service.is_open.return_value = False
        conversation_service._event_services[conversation_id] = mock_service
        await conversation_service._reconcile_active_records()
        conversation_service._event_services.pop(conversation_id)

        assert (
            await conversation_service.set_conversation_archived(
                conversation_id, archived=True
            )
            is not None
        )

        assert await conversation_service.is_conversation_archived(conversation_id)
        # No runtime is handed out for an archived conversation...
        assert await conversation_service.get_event_service(conversation_id) is None
        # ...but the persisted log is still openable for reads.
        persisted = await conversation_service.get_persisted_event_service(
            conversation_id
        )
        assert persisted is not None

    @pytest.mark.asyncio
    async def test_is_conversation_archived_is_false_for_unknown_id(
        self, conversation_service
    ):
        assert not await conversation_service.is_conversation_archived(uuid4())

    @pytest.mark.asyncio
    async def test_search_conversations_with_critic_redacts_api_key(
        self, conversation_service
    ):
        """ConversationInfo should serialize critic secrets without rejecting them."""
        agent = Agent(
            llm=LLM(model="gpt-4o", api_key=SecretStr("llm-secret")),
            tools=[],
            critic=APIBasedCritic(
                api_key=SecretStr("critic-secret"),
                server_url="https://critic.example.com",
                model_name="critic",
            ),
        )
        stored_conv = StoredConversation(
            id=uuid4(),
            workspace=LocalWorkspace(working_dir="workspace/project"),
            confirmation_policy=NeverConfirm(),
            initial_message=None,
            metrics=None,
            created_at=datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
            updated_at=datetime(2025, 1, 1, 12, 30, 0, tzinfo=UTC),
        )

        mock_service = AsyncMock(spec=EventService)
        mock_service.stored = stored_conv
        mock_service.get_state.return_value = ConversationState(
            id=stored_conv.id,
            agent=agent,
            workspace=stored_conv.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=stored_conv.confirmation_policy,
        )
        conversation_service._event_services[stored_conv.id] = mock_service

        result = await conversation_service.search_conversations()

        info = result.items[0]
        assert isinstance(info.agent.critic, APIBasedCritic)
        assert info.agent.critic.api_key is None

        payload = info.model_dump(mode="json")
        assert payload["agent"]["llm"]["api_key"] is None
        assert payload["agent"]["critic"]["api_key"] is None
        assert "llm-secret" not in str(payload)
        assert "critic-secret" not in str(payload)
        assert "critic-secret" not in str(info)

    @pytest.mark.asyncio
    async def test_search_conversations_status_filter(self, conversation_service):
        """Test filtering conversations by status."""
        # Create multiple conversations with different statuses
        conversations = []
        for i, status in enumerate(
            [
                ConversationExecutionStatus.IDLE,
                ConversationExecutionStatus.RUNNING,
                ConversationExecutionStatus.FINISHED,
            ]
        ):
            stored_conv = StoredConversation(
                id=uuid4(),
                workspace=LocalWorkspace(working_dir="workspace/project"),
                confirmation_policy=NeverConfirm(),
                initial_message=None,
                metrics=None,
                created_at=datetime(2025, 1, 1, 12, i, 0, tzinfo=UTC),
                updated_at=datetime(2025, 1, 1, 12, i + 30, 0, tzinfo=UTC),
            )

            mock_service = AsyncMock(spec=EventService)
            mock_service.stored = stored_conv
            mock_state = ConversationState(
                id=stored_conv.id,
                agent=_sample_agent(),
                workspace=stored_conv.workspace,
                execution_status=status,
                confirmation_policy=stored_conv.confirmation_policy,
            )
            mock_service.get_state.return_value = mock_state

            conversation_service._event_services[stored_conv.id] = mock_service
            conversations.append((stored_conv.id, status))

        # Test filtering by IDLE status
        result = await conversation_service.search_conversations(
            execution_status=ConversationExecutionStatus.IDLE
        )
        assert len(result.items) == 1
        assert result.items[0].execution_status == ConversationExecutionStatus.IDLE

        # Test filtering by RUNNING status
        result = await conversation_service.search_conversations(
            execution_status=ConversationExecutionStatus.RUNNING
        )
        assert len(result.items) == 1
        assert result.items[0].execution_status == ConversationExecutionStatus.RUNNING

        # Test filtering by non-existent status
        result = await conversation_service.search_conversations(
            execution_status=ConversationExecutionStatus.ERROR
        )
        assert len(result.items) == 0

    @pytest.mark.asyncio
    async def test_search_conversations_sorting(self, conversation_service):
        """Test sorting conversations by different criteria."""
        # Create conversations with different timestamps
        conversations = []

        for i in range(3):
            stored_conv = StoredConversation(
                id=uuid4(),
                workspace=LocalWorkspace(working_dir="workspace/project"),
                confirmation_policy=NeverConfirm(),
                initial_message=None,
                metrics=None,
                created_at=datetime(
                    2025, 1, i + 1, 12, 0, 0, tzinfo=UTC
                ),  # Different days
                updated_at=datetime(2025, 1, i + 1, 12, 30, 0, tzinfo=UTC),
            )

            mock_service = AsyncMock(spec=EventService)
            mock_service.stored = stored_conv
            mock_state = ConversationState(
                id=stored_conv.id,
                agent=_sample_agent(),
                workspace=stored_conv.workspace,
                execution_status=ConversationExecutionStatus.IDLE,
                confirmation_policy=stored_conv.confirmation_policy,
            )
            mock_service.get_state.return_value = mock_state

            conversation_service._event_services[stored_conv.id] = mock_service
            conversations.append(stored_conv)

        # Test CREATED_AT (ascending)
        result = await conversation_service.search_conversations(
            sort_order=ConversationSortOrder.CREATED_AT
        )
        assert len(result.items) == 3
        assert (
            result.items[0].created_at
            < result.items[1].created_at
            < result.items[2].created_at
        )

        # Test CREATED_AT_DESC (descending) - default
        result = await conversation_service.search_conversations(
            sort_order=ConversationSortOrder.CREATED_AT_DESC
        )
        assert len(result.items) == 3
        assert (
            result.items[0].created_at
            > result.items[1].created_at
            > result.items[2].created_at
        )

        # Test UPDATED_AT (ascending)
        result = await conversation_service.search_conversations(
            sort_order=ConversationSortOrder.UPDATED_AT
        )
        assert len(result.items) == 3
        assert (
            result.items[0].updated_at
            < result.items[1].updated_at
            < result.items[2].updated_at
        )

        # Test UPDATED_AT_DESC (descending)
        result = await conversation_service.search_conversations(
            sort_order=ConversationSortOrder.UPDATED_AT_DESC
        )
        assert len(result.items) == 3
        assert (
            result.items[0].updated_at
            > result.items[1].updated_at
            > result.items[2].updated_at
        )

    @pytest.mark.asyncio
    async def test_search_conversations_pagination(self, conversation_service):
        """Test pagination functionality."""
        # Create 5 conversations
        conversation_ids = []
        for i in range(5):
            stored_conv = StoredConversation(
                id=uuid4(),
                workspace=LocalWorkspace(working_dir="workspace/project"),
                confirmation_policy=NeverConfirm(),
                initial_message=None,
                metrics=None,
                created_at=datetime(2025, 1, 1, 12, i, 0, tzinfo=UTC),
                updated_at=datetime(2025, 1, 1, 12, i + 30, 0, tzinfo=UTC),
            )

            mock_service = AsyncMock(spec=EventService)
            mock_service.stored = stored_conv
            mock_state = ConversationState(
                id=stored_conv.id,
                agent=_sample_agent(),
                workspace=stored_conv.workspace,
                execution_status=ConversationExecutionStatus.IDLE,
                confirmation_policy=stored_conv.confirmation_policy,
            )
            mock_service.get_state.return_value = mock_state

            conversation_service._event_services[stored_conv.id] = mock_service
            conversation_ids.append(stored_conv.id)

        # Test first page with limit 2
        result = await conversation_service.search_conversations(limit=2)
        assert len(result.items) == 2
        assert result.next_page_id is not None

        # Test second page using next_page_id
        result = await conversation_service.search_conversations(
            page_id=result.next_page_id, limit=2
        )
        assert len(result.items) == 2
        assert result.next_page_id is not None

        # Test last page
        result = await conversation_service.search_conversations(
            page_id=result.next_page_id, limit=2
        )
        assert len(result.items) == 1  # Only one item left
        assert result.next_page_id is None

    @pytest.mark.asyncio
    async def test_search_conversations_combined_filter_and_sort(
        self, conversation_service
    ):
        """Test combining status filtering with sorting."""
        # Create conversations with mixed statuses and timestamps
        conversations_data = [
            (
                ConversationExecutionStatus.IDLE,
                datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
            ),
            (
                ConversationExecutionStatus.RUNNING,
                datetime(2025, 1, 2, 12, 0, 0, tzinfo=UTC),
            ),
            (
                ConversationExecutionStatus.IDLE,
                datetime(2025, 1, 3, 12, 0, 0, tzinfo=UTC),
            ),
            (
                ConversationExecutionStatus.FINISHED,
                datetime(2025, 1, 4, 12, 0, 0, tzinfo=UTC),
            ),
        ]

        for status, created_at in conversations_data:
            stored_conv = StoredConversation(
                id=uuid4(),
                workspace=LocalWorkspace(working_dir="workspace/project"),
                confirmation_policy=NeverConfirm(),
                initial_message=None,
                metrics=None,
                created_at=created_at,
                updated_at=created_at,
            )

            mock_service = AsyncMock(spec=EventService)
            mock_service.stored = stored_conv
            mock_state = ConversationState(
                id=stored_conv.id,
                agent=_sample_agent(),
                workspace=stored_conv.workspace,
                execution_status=status,
                confirmation_policy=stored_conv.confirmation_policy,
            )
            mock_service.get_state.return_value = mock_state

            conversation_service._event_services[stored_conv.id] = mock_service

        # Filter by IDLE status and sort by CREATED_AT_DESC
        result = await conversation_service.search_conversations(
            execution_status=ConversationExecutionStatus.IDLE,
            sort_order=ConversationSortOrder.CREATED_AT_DESC,
        )

        assert len(result.items) == 2  # Two IDLE conversations
        # Should be sorted by created_at descending (newest first)
        assert result.items[0].created_at > result.items[1].created_at

    @pytest.mark.asyncio
    async def test_search_conversations_invalid_page_id(
        self, conversation_service, sample_stored_conversation
    ):
        """Test search_conversations with invalid page_id."""
        mock_service = AsyncMock(spec=EventService)
        mock_service.stored = sample_stored_conversation
        mock_state = ConversationState(
            id=sample_stored_conversation.id,
            agent=_sample_agent(),
            workspace=sample_stored_conversation.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=sample_stored_conversation.confirmation_policy,
        )
        mock_service.get_state.return_value = mock_state

        conversation_service._event_services[sample_stored_conversation.id] = (
            mock_service
        )

        # Use a non-existent page_id
        invalid_page_id = uuid4().hex
        result = await conversation_service.search_conversations(
            page_id=invalid_page_id
        )

        # Should return all items since page_id doesn't match any conversation
        assert len(result.items) == 1
        assert result.next_page_id is None


class TestConversationServiceCountConversations:
    """Test cases for ConversationService.count_conversations method."""

    @pytest.mark.asyncio
    async def test_count_conversations_inactive_service(self, conversation_service):
        """Test that count_conversations raises ValueError when service is inactive."""
        conversation_service._event_services = None

        with pytest.raises(ServiceInactive):
            await conversation_service.count_conversations()

    @pytest.mark.asyncio
    async def test_count_conversations_empty_result(self, conversation_service):
        """Test count_conversations with no conversations."""
        result = await conversation_service.count_conversations()
        assert result == 0

    @pytest.mark.asyncio
    async def test_count_conversations_basic(
        self, conversation_service, sample_stored_conversation
    ):
        """Test basic count_conversations functionality."""
        # Create mock event service
        mock_service = AsyncMock(spec=EventService)
        mock_service.stored = sample_stored_conversation
        mock_state = ConversationState(
            id=sample_stored_conversation.id,
            agent=_sample_agent(),
            workspace=sample_stored_conversation.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=sample_stored_conversation.confirmation_policy,
        )
        mock_service.get_state.return_value = mock_state

        conversation_id = sample_stored_conversation.id
        conversation_service._event_services[conversation_id] = mock_service

        result = await conversation_service.count_conversations()
        assert result == 1

    @pytest.mark.asyncio
    async def test_count_conversations_status_filter(self, conversation_service):
        """Test counting conversations with status filter."""
        # Create multiple conversations with different statuses
        statuses = [
            ConversationExecutionStatus.IDLE,
            ConversationExecutionStatus.RUNNING,
            ConversationExecutionStatus.FINISHED,
            ConversationExecutionStatus.IDLE,  # Another IDLE one
        ]

        for i, status in enumerate(statuses):
            stored_conv = StoredConversation(
                id=uuid4(),
                workspace=LocalWorkspace(working_dir="workspace/project"),
                confirmation_policy=NeverConfirm(),
                initial_message=None,
                metrics=None,
                created_at=datetime(2025, 1, 1, 12, i, 0, tzinfo=UTC),
                updated_at=datetime(2025, 1, 1, 12, i + 30, 0, tzinfo=UTC),
            )

            mock_service = AsyncMock(spec=EventService)
            mock_service.stored = stored_conv
            mock_state = ConversationState(
                id=stored_conv.id,
                agent=_sample_agent(),
                workspace=stored_conv.workspace,
                execution_status=status,
                confirmation_policy=stored_conv.confirmation_policy,
            )
            mock_service.get_state.return_value = mock_state

            conversation_service._event_services[stored_conv.id] = mock_service

        # Test counting all conversations
        result = await conversation_service.count_conversations()
        assert result == 4

        # Test counting by IDLE status (should be 2)
        result = await conversation_service.count_conversations(
            execution_status=ConversationExecutionStatus.IDLE
        )
        assert result == 2

        # Test counting by RUNNING status (should be 1)
        result = await conversation_service.count_conversations(
            execution_status=ConversationExecutionStatus.RUNNING
        )
        assert result == 1

        # Test counting by non-existent status (should be 0)
        result = await conversation_service.count_conversations(
            execution_status=ConversationExecutionStatus.ERROR
        )
        assert result == 0

    @pytest.mark.asyncio
    async def test_count_conversations_includes_regular_and_acp(
        self, conversation_service
    ):
        legacy_conversation = StoredConversation(
            id=uuid4(),
            workspace=LocalWorkspace(working_dir="workspace/project"),
            confirmation_policy=NeverConfirm(),
            initial_message=None,
            metrics=None,
            created_at=datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
            updated_at=datetime(2025, 1, 1, 12, 30, 0, tzinfo=UTC),
        )
        acp_conversation = StoredConversation(
            id=uuid4(),
            workspace=LocalWorkspace(working_dir="workspace/project"),
            confirmation_policy=NeverConfirm(),
            initial_message=None,
            metrics=None,
            created_at=datetime(2025, 1, 1, 13, 0, 0, tzinfo=UTC),
            updated_at=datetime(2025, 1, 1, 13, 30, 0, tzinfo=UTC),
        )

        for stored_conv in (legacy_conversation, acp_conversation):
            mock_service = AsyncMock(spec=EventService)
            mock_service.stored = stored_conv
            mock_service.get_state.return_value = ConversationState(
                id=stored_conv.id,
                agent=_sample_agent(),
                workspace=stored_conv.workspace,
                execution_status=ConversationExecutionStatus.IDLE,
                confirmation_policy=stored_conv.confirmation_policy,
            )
            conversation_service._event_services[stored_conv.id] = mock_service

        assert await conversation_service.count_conversations() == 2


class TestConversationServiceStartConversation:
    """Test cases for ConversationService.start_conversation method."""

    @pytest.mark.asyncio
    async def test_start_conversation_with_secrets(self, conversation_service):
        """Test that secrets are passed to new conversations when starting."""
        # Create test secrets
        test_secrets: dict[str, SecretSource] = {
            "api_key": StaticSecret(value=SecretStr("secret-api-key-123")),
            "database_url": StaticSecret(
                value=SecretStr("postgresql://user:pass@host:5432/db")
            ),
        }

        # Create a start conversation request with secrets
        with tempfile.TemporaryDirectory() as temp_dir:
            request = StartConversationRequest(
                agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
                workspace=LocalWorkspace(working_dir=temp_dir),
                confirmation_policy=NeverConfirm(),
                secrets=test_secrets,
            )

            # Mock the EventService constructor and start method
            with patch(
                "openhands.agent_server.conversation_service.EventService"
            ) as mock_event_service_class:
                mock_event_service = AsyncMock(spec=EventService)
                mock_event_service_class.return_value = mock_event_service

                # Mock the state that would be returned
                mock_state = ConversationState(
                    id=uuid4(),
                    agent=request.agent,
                    workspace=request.workspace,
                    execution_status=ConversationExecutionStatus.IDLE,
                    confirmation_policy=request.confirmation_policy,
                )
                mock_event_service.get_state.return_value = mock_state
                mock_event_service.stored = StoredConversation(
                    id=mock_state.id,
                    **request.model_dump(mode="json", context={"expose_secrets": True}),
                    created_at=datetime.now(UTC),
                    updated_at=datetime.now(UTC),
                )

                # Start the conversation
                result, _ = await conversation_service.start_conversation(request)

                # Verify EventService was created with the correct parameters
                mock_event_service_class.assert_called_once()
                call_args = mock_event_service_class.call_args
                stored_conversation = call_args.kwargs["stored"]

                # Verify that secrets were passed to the stored conversation
                assert stored_conversation.secrets == test_secrets
                assert "api_key" in stored_conversation.secrets
                assert "database_url" in stored_conversation.secrets
                assert (
                    stored_conversation.secrets["api_key"].get_value()
                    == "secret-api-key-123"
                )
                assert (
                    stored_conversation.secrets["database_url"].get_value()
                    == "postgresql://user:pass@host:5432/db"
                )

                # Verify the conversation was started
                mock_event_service.start.assert_called_once()

                # Verify the result
                assert result.id == mock_state.id
                assert result.execution_status == ConversationExecutionStatus.IDLE

    @pytest.mark.asyncio
    async def test_start_conversation_without_secrets(self, conversation_service):
        """Test that conversations can be started without secrets."""
        # Create a start conversation request without secrets
        with tempfile.TemporaryDirectory() as temp_dir:
            request = StartConversationRequest(
                agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
                workspace=LocalWorkspace(working_dir=temp_dir),
                confirmation_policy=NeverConfirm(),
            )

            # Mock the EventService constructor and start method
            with patch(
                "openhands.agent_server.conversation_service.EventService"
            ) as mock_event_service_class:
                mock_event_service = AsyncMock(spec=EventService)
                mock_event_service_class.return_value = mock_event_service

                # Mock the state that would be returned
                mock_state = ConversationState(
                    id=uuid4(),
                    agent=request.agent,
                    workspace=request.workspace,
                    execution_status=ConversationExecutionStatus.IDLE,
                    confirmation_policy=request.confirmation_policy,
                )
                mock_event_service.get_state.return_value = mock_state
                mock_event_service.stored = StoredConversation(
                    id=mock_state.id,
                    **request.model_dump(mode="json", context={"expose_secrets": True}),
                    created_at=datetime.now(UTC),
                    updated_at=datetime.now(UTC),
                )

                # Start the conversation
                result, _ = await conversation_service.start_conversation(request)

                # Verify EventService was created with the correct parameters
                mock_event_service_class.assert_called_once()
                call_args = mock_event_service_class.call_args
                stored_conversation = call_args.kwargs["stored"]

                # Verify that secrets is an empty dict (default)
                assert stored_conversation.secrets == {}

                # Verify the conversation was started
                mock_event_service.start.assert_called_once()

                # Verify the result
                assert result.id == mock_state.id
                assert result.execution_status == ConversationExecutionStatus.IDLE

    @pytest.mark.asyncio
    async def test_start_conversation_with_worktree_uses_git_worktree(
        self, conversation_service, tmp_path
    ):
        repo_dir = tmp_path / "repo"
        _init_git_repo(repo_dir)
        conversation_id = uuid4()

        request = StartConversationRequest(
            conversation_id=conversation_id,
            agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
            workspace=LocalWorkspace(working_dir=repo_dir),
            confirmation_policy=NeverConfirm(),
            worktree=True,
        )

        captured: dict[str, Any] = {}

        def _event_service_factory(**kwargs):
            stored = kwargs["stored"]
            agent = cast(AgentBase, kwargs.get("agent"))
            captured["stored"] = stored
            captured["agent"] = agent
            mock_event_service = AsyncMock(spec=EventService)
            mock_event_service.stored = stored
            mock_event_service.get_state.return_value = ConversationState(
                id=stored.id,
                agent=agent or _sample_agent(),
                workspace=stored.workspace,
                execution_status=ConversationExecutionStatus.IDLE,
                confirmation_policy=stored.confirmation_policy,
            )
            return mock_event_service

        worktree_root = conversation_service.conversation_worktree_root
        with patch(
            "openhands.agent_server.conversation_service.EventService",
            side_effect=_event_service_factory,
        ):
            result, _ = await conversation_service.start_conversation(request)

        stored = captured["stored"]
        expected_worktree = worktree_root / str(conversation_id) / repo_dir.name
        expected_branch = f"openhands/{conversation_id}"

        assert stored.worktree is True
        assert stored.workspace.working_dir == str(expected_worktree)
        assert result.workspace.working_dir == str(expected_worktree)
        assert (expected_worktree / ".git").exists()
        assert (
            run_git_command(
                ["git", "--no-pager", "branch", "--show-current"],
                expected_worktree,
            )
            == expected_branch
        )
        agent = captured["agent"]
        assert agent.agent_context is not None
        suffix = agent.agent_context.system_message_suffix
        assert suffix is not None
        assert str(repo_dir.resolve()) in suffix
        assert str(expected_worktree) in suffix
        assert expected_branch in suffix
        assert "Do all file and git work inside this worktree" in suffix

    @pytest.mark.asyncio
    async def test_start_conversation_runs_worktree_git_off_the_event_loop(
        self, conversation_service, tmp_path
    ):
        repo_dir = tmp_path / "repo"
        _init_git_repo(repo_dir)
        request = StartConversationRequest(
            agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
            workspace=LocalWorkspace(working_dir=repo_dir),
            confirmation_policy=NeverConfirm(),
            worktree=True,
        )
        loop_thread = threading.get_ident()
        threads: dict[str, int] = {}

        def _recording(name, fn):
            def wrapper(*args, **kwargs):
                threads[name] = threading.get_ident()
                return fn(*args, **kwargs)

            return wrapper

        def _event_service_factory(**kwargs):
            stored = kwargs["stored"]
            mock_event_service = AsyncMock(spec=EventService)
            mock_event_service.stored = stored
            mock_event_service.get_state.return_value = ConversationState(
                id=stored.id,
                agent=cast(AgentBase, kwargs.get("agent")) or _sample_agent(),
                workspace=stored.workspace,
                execution_status=ConversationExecutionStatus.IDLE,
                confirmation_policy=stored.confirmation_policy,
            )
            return mock_event_service

        module = "openhands.agent_server.conversation_service"
        with (
            patch(f"{module}.EventService", side_effect=_event_service_factory),
            patch(
                f"{module}._plan_conversation_worktree",
                _recording("plan", _plan_conversation_worktree),
            ),
            patch(
                f"{module}._create_conversation_worktree",
                _recording("create", _create_conversation_worktree),
            ),
        ):
            await conversation_service.start_conversation(request)

        assert set(threads) == {"plan", "create"}
        assert loop_thread not in threads.values()

    @pytest.mark.asyncio
    async def test_start_conversation_with_worktree_preserves_relative_workspace(
        self, conversation_service, tmp_path
    ):
        repo_dir = tmp_path / "repo"
        _init_git_repo(repo_dir)
        workspace_dir = repo_dir / "src" / "pkg"
        workspace_dir.mkdir(parents=True)
        conversation_id = uuid4()

        request = StartConversationRequest(
            conversation_id=conversation_id,
            agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
            workspace=LocalWorkspace(working_dir=workspace_dir),
            confirmation_policy=NeverConfirm(),
            worktree=True,
        )

        captured: dict[str, Any] = {}

        def _event_service_factory(**kwargs):
            stored = kwargs["stored"]
            agent = cast(AgentBase, kwargs.get("agent"))
            captured["stored"] = stored
            captured["agent"] = agent
            mock_event_service = AsyncMock(spec=EventService)
            mock_event_service.stored = stored
            mock_event_service.get_state.return_value = ConversationState(
                id=stored.id,
                agent=agent or _sample_agent(),
                workspace=stored.workspace,
                execution_status=ConversationExecutionStatus.IDLE,
                confirmation_policy=stored.confirmation_policy,
            )
            return mock_event_service

        worktree_root = conversation_service.conversation_worktree_root
        with patch(
            "openhands.agent_server.conversation_service.EventService",
            side_effect=_event_service_factory,
        ):
            result, _ = await conversation_service.start_conversation(request)

        stored = captured["stored"]
        expected_worktree = worktree_root / str(conversation_id) / repo_dir.name
        expected_workspace = expected_worktree / "src" / "pkg"

        assert stored.worktree is True
        assert stored.workspace.working_dir == str(expected_workspace)
        assert result.workspace.working_dir == str(expected_workspace)
        assert (expected_worktree / ".git").exists()

    @pytest.mark.asyncio
    async def test_start_conversation_with_worktree_ignores_non_git_workspace(
        self, conversation_service, tmp_path
    ):
        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()
        conversation_id = uuid4()
        worktree_root = conversation_service.conversation_worktree_root

        request = StartConversationRequest(
            conversation_id=conversation_id,
            agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
            workspace=LocalWorkspace(working_dir=workspace_dir),
            confirmation_policy=NeverConfirm(),
            worktree=True,
        )

        captured: dict[str, Any] = {}

        def _event_service_factory(**kwargs):
            stored = kwargs["stored"]
            agent = cast(AgentBase, kwargs.get("agent"))
            captured["stored"] = stored
            captured["agent"] = agent
            mock_event_service = AsyncMock(spec=EventService)
            mock_event_service.stored = stored
            mock_event_service.get_state.return_value = ConversationState(
                id=stored.id,
                agent=agent or _sample_agent(),
                workspace=stored.workspace,
                execution_status=ConversationExecutionStatus.IDLE,
                confirmation_policy=stored.confirmation_policy,
            )
            return mock_event_service

        with patch(
            "openhands.agent_server.conversation_service.EventService",
            side_effect=_event_service_factory,
        ):
            result, _ = await conversation_service.start_conversation(request)

        stored = captured["stored"]

        agent = captured["agent"]
        assert stored.worktree is True
        assert stored.workspace.working_dir == str(workspace_dir)
        assert result.workspace.working_dir == str(workspace_dir)
        assert agent.agent_context is None
        assert not (worktree_root / str(conversation_id)).exists()

    def test_get_worktree_start_point_prefers_origin_default_branch(self, tmp_path):
        """With an ``origin`` remote, fetch first and return ``origin/<default>``.

        Local ``main``/``master`` should not influence the choice when a remote
        default branch is available.
        """
        upstream = tmp_path / "upstream.git"
        run_git_command(["git", "init", "--bare", "-b", "trunk", str(upstream)])

        repo_dir = tmp_path / "repo"
        _init_git_repo(repo_dir)
        # Rename the local default to "trunk" and publish it so origin/HEAD
        # resolves to origin/trunk (not main/master).
        run_git_command(["git", "branch", "-m", "main", "trunk"], repo_dir)
        run_git_command(
            ["git", "remote", "add", "origin", str(upstream)],
            repo_dir,
        )
        run_git_command(["git", "push", "-u", "origin", "trunk"], repo_dir)
        run_git_command(
            ["git", "remote", "set-head", "origin", "trunk"],
            repo_dir,
        )
        # Create a local "main" branch that we expect to be IGNORED in favor of
        # the remote default, so this test fails if we silently fall through.
        run_git_command(["git", "branch", "main"], repo_dir)

        # Add a new upstream commit; the start point must reflect this commit,
        # proving we fetched before resolving.
        clone_dir = tmp_path / "publisher"
        run_git_command(
            ["git", "clone", str(upstream), str(clone_dir)],
        )
        (clone_dir / "remote.txt").write_text("remote\n")
        run_git_command(["git", "add", "remote.txt"], clone_dir)
        run_git_command(
            [
                "git",
                "-c",
                "user.name=OpenHands Test",
                "-c",
                "user.email=openhands@example.com",
                "commit",
                "-m",
                "remote update",
            ],
            clone_dir,
        )
        run_git_command(["git", "push", "origin", "trunk"], clone_dir)
        remote_tip = run_git_command(
            ["git", "--no-pager", "rev-parse", "trunk"], clone_dir
        )

        start_point = _get_worktree_start_point(repo_dir)

        assert start_point == "origin/trunk"
        resolved = run_git_command(
            ["git", "--no-pager", "rev-parse", start_point], repo_dir
        )
        assert resolved == remote_tip

    def test_get_worktree_start_point_falls_back_to_local_main(self, tmp_path):
        """No ``origin`` remote → fall back to local ``main``."""
        repo_dir = tmp_path / "repo"
        _init_git_repo(repo_dir)  # creates local "main"
        # Move HEAD off main so we prove main is selected by policy, not because
        # it happens to be the current branch.
        run_git_command(["git", "checkout", "-b", "feature/x"], repo_dir)

        assert _get_worktree_start_point(repo_dir) == "main"

    def test_get_worktree_start_point_falls_back_to_master(self, tmp_path):
        """No remote and no local ``main`` → fall back to local ``master``."""
        repo_dir = tmp_path / "repo"
        _init_git_repo(repo_dir)
        run_git_command(["git", "branch", "-m", "main", "master"], repo_dir)
        # Detach so neither main nor master is the current branch.
        run_git_command(["git", "checkout", "--detach"], repo_dir)

        assert _get_worktree_start_point(repo_dir) == "master"

    @pytest.mark.parametrize(
        ("options", "expected_ref", "guidance"),
        [
            (ConversationWorktreeOptions(), "main", "main/master branch"),
            (
                ConversationWorktreeOptions(base="head"),
                "feature/x",
                "current HEAD",
            ),
            (
                ConversationWorktreeOptions(
                    base="ref", ref="release", branch_prefix="me/"
                ),
                "release",
                "`release`",
            ),
        ],
    )
    def test_worktree_options_pick_the_branch_point_and_name(
        self, tmp_path, options, expected_ref, guidance
    ):
        repo_dir = tmp_path / "repo"
        _init_git_repo(repo_dir)

        def commit(message: str) -> None:
            run_git_command(
                [
                    "git",
                    "-c",
                    "user.name=OpenHands Test",
                    "-c",
                    "user.email=openhands@example.com",
                    "commit",
                    "--allow-empty",
                    "-m",
                    message,
                ],
                repo_dir,
            )

        # Three distinct tips: main, release (a ref) and the checked-out HEAD.
        run_git_command(["git", "checkout", "-b", "release"], repo_dir)
        commit("release")
        run_git_command(["git", "checkout", "-b", "feature/x", "main"], repo_dir)
        commit("feature")
        conversation_id = uuid4()
        plan = _plan_conversation_worktree(
            LocalWorkspace(working_dir=repo_dir),
            conversation_id,
            tmp_path / "worktrees",
            options,
        )
        assert plan is not None

        workspace = _create_conversation_worktree(plan)

        def tip(ref: str, cwd: Path) -> str:
            return run_git_command(["git", "--no-pager", "rev-parse", ref], cwd)

        assert tip("HEAD", Path(workspace.working_dir)) == tip(expected_ref, repo_dir)
        assert plan.branch == f"{options.branch_prefix}{conversation_id}"
        assert guidance in plan.guidance

    @pytest.mark.asyncio
    async def test_start_conversation_rejects_missing_worktree_ref(
        self, conversation_service, tmp_path
    ):
        repo_dir = tmp_path / "repo"
        _init_git_repo(repo_dir)
        conversation_id = uuid4()
        request = StartConversationRequest(
            conversation_id=conversation_id,
            agent=_sample_agent(),
            workspace=LocalWorkspace(working_dir=repo_dir),
            worktree=True,
            worktree_options=ConversationWorktreeOptions(
                base="ref", ref="missing-branch"
            ),
        )

        with pytest.raises(GitCommandError, match="missing-branch"):
            await conversation_service.start_conversation(request)

        assert not (
            conversation_service.conversation_worktree_root / str(conversation_id)
        ).exists()
        assert not (
            conversation_service.conversations_dir / conversation_id.hex
        ).exists()

    def test_get_worktree_start_point_tolerates_fetch_failure(self, tmp_path):
        """If ``git fetch origin`` fails, fall back to cached refs.

        Simulate an unreachable remote by pointing ``origin`` at a non-existent
        path; we still expect to resolve to ``origin/<default>`` using cached
        refs that were set up before the remote URL was broken.
        """
        upstream = tmp_path / "upstream.git"
        run_git_command(["git", "init", "--bare", "-b", "main", str(upstream)])

        repo_dir = tmp_path / "repo"
        _init_git_repo(repo_dir)
        run_git_command(
            ["git", "remote", "add", "origin", str(upstream)],
            repo_dir,
        )
        run_git_command(["git", "push", "-u", "origin", "main"], repo_dir)
        run_git_command(
            ["git", "remote", "set-head", "origin", "main"],
            repo_dir,
        )
        # Break the remote URL so fetch fails, but origin/HEAD is still cached.
        run_git_command(
            ["git", "remote", "set-url", "origin", str(tmp_path / "does-not-exist")],
            repo_dir,
        )

        assert _get_worktree_start_point(repo_dir) == "origin/main"

    @pytest.mark.asyncio
    async def test_start_conversation_with_custom_id(self, conversation_service):
        """Test that conversations can be started with a custom conversation_id."""
        custom_id = uuid4()

        # Create a start conversation request with custom conversation_id
        with tempfile.TemporaryDirectory() as temp_dir:
            request = StartConversationRequest(
                agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
                workspace=LocalWorkspace(working_dir=temp_dir),
                confirmation_policy=NeverConfirm(),
                conversation_id=custom_id,
            )

            result, is_new = await conversation_service.start_conversation(request)
            assert result.id == custom_id
            assert is_new

    @pytest.mark.asyncio
    async def test_start_conversation_with_duplicate_id(self, conversation_service):
        """Test duplicate conversation ids are detected."""
        custom_id = uuid4()

        # Create a start conversation request with custom conversation_id
        with tempfile.TemporaryDirectory() as temp_dir:
            request = StartConversationRequest(
                agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
                workspace=LocalWorkspace(working_dir=temp_dir),
                confirmation_policy=NeverConfirm(),
                conversation_id=custom_id,
            )

            result, is_new = await conversation_service.start_conversation(request)
            assert result.id == custom_id
            assert is_new

            duplicate_request = StartConversationRequest(
                agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
                workspace=LocalWorkspace(working_dir=temp_dir),
                confirmation_policy=NeverConfirm(),
                conversation_id=custom_id,
            )

            result, is_new = await conversation_service.start_conversation(
                duplicate_request
            )
            assert result.id == custom_id
            assert not is_new

    @pytest.mark.asyncio
    async def test_concurrent_start_conversation_same_id_starts_event_service_once(
        self, conversation_service, tmp_path
    ):
        """Two concurrent creates for one id must not both create.

        The pre-lock existence check awaits before it acts, so a concurrent
        create can commit in between. Both callers then observe "new" and the
        loser starts a second EventService for an existing id, re-running the
        initial message. The re-check under the lifecycle lock closes that
        window.
        """
        custom_id = uuid4()
        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()

        def make_request():
            return StartConversationRequest(
                agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
                workspace=LocalWorkspace(working_dir=str(workspace_dir)),
                confirmation_policy=NeverConfirm(),
                conversation_id=custom_id,
            )

        results = await asyncio.gather(
            conversation_service.start_conversation(make_request()),
            conversation_service.start_conversation(make_request()),
        )

        assert [r.id for r, _ in results] == [custom_id, custom_id]
        # Exactly one caller created the conversation; the other reused it.
        assert sorted(is_new for _, is_new in results) == [False, True]
        # The decisive check: one EventService, so the initial message would
        # have been delivered once rather than twice.
        assert list(conversation_service._event_services) == [custom_id]

    @pytest.mark.asyncio
    async def test_concurrent_fork_same_id_forks_once(
        self, conversation_service, tmp_path
    ):
        """Concurrent forks onto one id must not both fork.

        Losers must be rejected before ``fork()`` writes into the shared
        persistence directory; otherwise they reopen the winner's directory
        and fail on its already-persisted events instead of the duplicate id.
        """
        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()

        source, _ = await conversation_service.start_conversation(
            StartConversationRequest(
                agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
                workspace=LocalWorkspace(working_dir=str(workspace_dir)),
                confirmation_policy=NeverConfirm(),
            )
        )
        source_service = await conversation_service.get_event_service(source.id)
        assert source_service is not None
        await source_service.send_message(
            Message(role="user", content=[TextContent(text="hi")]), run=False
        )

        fork_id = uuid4()
        real_fork = LocalConversation.fork
        fork_calls = 0

        def fork_after_winner_commits(self, **kwargs):
            # Force the harmful interleave: a later fork() call only runs once
            # the winner is registered, as a slow loser's would.
            nonlocal fork_calls
            fork_calls += 1
            if fork_calls > 1:
                deadline = time.monotonic() + 5
                while (
                    fork_id not in conversation_service._conversation_records
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.01)
            return real_fork(self, **kwargs)

        async def fork():
            return await conversation_service.fork_conversation(
                source.id, fork_id=fork_id
            )

        with patch.object(LocalConversation, "fork", fork_after_winner_commits):
            results = await asyncio.gather(fork(), fork(), return_exceptions=True)
        successes = [r for r in results if not isinstance(r, BaseException)]
        failures = [r for r in results if isinstance(r, BaseException)]

        assert len(successes) == 1
        assert successes[0].id == fork_id
        assert [str(f) for f in failures] == [
            f"Conversation with id {fork_id} already exists"
        ]

    @pytest.mark.asyncio
    async def test_start_conversation_reuse_checks_is_open(self, conversation_service):
        """Test that conversation reuse checks if event service is open."""
        custom_id = uuid4()

        # Create a mock event service that exists but is not open
        mock_event_service = AsyncMock(spec=EventService)
        mock_event_service.is_open.return_value = False
        mock_event_service.stored = StoredConversation(
            id=custom_id,
            workspace=LocalWorkspace(working_dir="workspace/project"),
            confirmation_policy=NeverConfirm(),
            initial_message=None,
            metrics=None,
            created_at=datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
            updated_at=datetime(2025, 1, 1, 12, 30, 0, tzinfo=UTC),
        )
        conversation_service._event_services[custom_id] = mock_event_service

        with tempfile.TemporaryDirectory() as temp_dir:
            request = StartConversationRequest(
                agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
                workspace=LocalWorkspace(working_dir=temp_dir),
                confirmation_policy=NeverConfirm(),
                conversation_id=custom_id,
            )

            # Mock the _start_event_service method to avoid actual startup
            with patch.object(
                conversation_service, "_start_event_service"
            ) as mock_start:
                mock_new_service = AsyncMock(spec=EventService)
                mock_new_service.stored = StoredConversation(
                    id=custom_id,
                    workspace=request.workspace,
                    confirmation_policy=request.confirmation_policy,
                    initial_message=request.initial_message,
                    metrics=None,
                    created_at=datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
                    updated_at=datetime(2025, 1, 1, 12, 30, 0, tzinfo=UTC),
                )
                mock_state = ConversationState(
                    id=custom_id,
                    agent=request.agent,
                    workspace=request.workspace,
                    execution_status=ConversationExecutionStatus.IDLE,
                    confirmation_policy=request.confirmation_policy,
                )
                mock_new_service.get_state.return_value = mock_state
                mock_start.return_value = mock_new_service

                result, is_new = await conversation_service.start_conversation(request)

                # Should create a new conversation since existing one is not open
                assert result.id == custom_id
                assert is_new
                mock_start.assert_called_once()

    @pytest.mark.asyncio
    async def test_start_conversation_reuse_when_open(self, conversation_service):
        """Test that conversation is reused when event service is open."""
        custom_id = uuid4()

        # Create a mock event service that exists and is open
        mock_event_service = AsyncMock(spec=EventService)
        mock_event_service.is_open.return_value = True
        mock_event_service.stored = StoredConversation(
            id=custom_id,
            workspace=LocalWorkspace(working_dir="workspace/project"),
            confirmation_policy=NeverConfirm(),
            initial_message=None,
            metrics=None,
            created_at=datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
            updated_at=datetime(2025, 1, 1, 12, 30, 0, tzinfo=UTC),
        )
        mock_state = ConversationState(
            id=custom_id,
            agent=_sample_agent(),
            workspace=mock_event_service.stored.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=mock_event_service.stored.confirmation_policy,
        )
        mock_event_service.get_state.return_value = mock_state
        conversation_service._event_services[custom_id] = mock_event_service

        with tempfile.TemporaryDirectory() as temp_dir:
            request = StartConversationRequest(
                agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
                workspace=LocalWorkspace(working_dir=temp_dir),
                confirmation_policy=NeverConfirm(),
                conversation_id=custom_id,
            )

            # Mock the _start_event_service method to ensure it's not called
            with patch.object(
                conversation_service, "_start_event_service"
            ) as mock_start:
                result, is_new = await conversation_service.start_conversation(request)

                # Should reuse existing conversation since it's open
                assert result.id == custom_id
                assert not is_new
                mock_start.assert_not_called()

    @pytest.mark.asyncio
    async def test_start_conversation_returns_existing_acp_conversation(
        self, conversation_service
    ):
        custom_id = uuid4()
        acp_agent = ACPAgent(acp_command=["echo", "test"])
        stored = StoredConversation(
            id=custom_id,
            workspace=LocalWorkspace(working_dir="workspace/project"),
            confirmation_policy=NeverConfirm(),
            initial_message=None,
            metrics=None,
            created_at=datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
            updated_at=datetime(2025, 1, 1, 12, 30, 0, tzinfo=UTC),
        )
        mock_event_service = AsyncMock(spec=EventService)
        mock_event_service.is_open.return_value = True
        mock_event_service.stored = stored
        # The agent lives on base_state.json / the live conversation now.
        mock_event_service._conversation = MagicMock()
        mock_event_service._conversation.agent = acp_agent
        mock_event_service.get_state.return_value = ConversationState(
            id=stored.id,
            agent=acp_agent,
            workspace=stored.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=stored.confirmation_policy,
        )
        conversation_service._event_services[custom_id] = mock_event_service

        with tempfile.TemporaryDirectory() as temp_dir:
            request = StartConversationRequest(
                agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
                workspace=LocalWorkspace(working_dir=temp_dir),
                confirmation_policy=NeverConfirm(),
                conversation_id=custom_id,
            )

            # Reattaching by conversation_id returns the stored conversation contract
            # so callers can resume ACP conversations through the unified endpoint
            # even if the new request carries a regular Agent config.
            with patch.object(
                conversation_service, "_start_event_service"
            ) as mock_start:
                (
                    conversation_info,
                    is_new,
                ) = await conversation_service.start_conversation(request)

                assert is_new is False
                assert isinstance(conversation_info, ConversationInfo)
                assert conversation_info.agent.kind == "ACPAgent"
                mock_start.assert_not_called()

    @pytest.mark.asyncio
    async def test_start_event_service_failure_cleanup(self, conversation_service):
        """Test that event service is cleaned up when startup fails."""
        with tempfile.TemporaryDirectory() as temp_dir:
            stored = StoredConversation(
                id=uuid4(),
                workspace=LocalWorkspace(working_dir=temp_dir),
                confirmation_policy=NeverConfirm(),
                initial_message=None,
                metrics=None,
                created_at=datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
                updated_at=datetime(2025, 1, 1, 12, 30, 0, tzinfo=UTC),
            )

            # Mock EventService to simulate startup failure
            with patch(
                "openhands.agent_server.conversation_service.EventService"
            ) as mock_event_service_class:
                mock_event_service = AsyncMock()
                mock_event_service.start.side_effect = Exception("Startup failed")
                mock_event_service.close = AsyncMock()
                mock_event_service_class.return_value = mock_event_service

                # Attempt to start event service should fail and clean up
                with pytest.raises(Exception, match="Startup failed"):
                    await conversation_service._start_event_service(stored)

                # Verify cleanup was called
                mock_event_service.close.assert_called_once()

                # Verify event service was not stored
                assert stored.id not in conversation_service._event_services

    @pytest.mark.asyncio
    async def test_start_event_service_success_stores_service(
        self, conversation_service
    ):
        """Test that event service is stored only after successful startup."""
        with tempfile.TemporaryDirectory() as temp_dir:
            stored = StoredConversation(
                id=uuid4(),
                workspace=LocalWorkspace(working_dir=temp_dir),
                confirmation_policy=NeverConfirm(),
                initial_message=None,
                metrics=None,
                created_at=datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
                updated_at=datetime(2025, 1, 1, 12, 30, 0, tzinfo=UTC),
            )

            # Mock EventService to simulate successful startup
            with patch(
                "openhands.agent_server.conversation_service.EventService"
            ) as mock_event_service_class:
                mock_event_service = AsyncMock()
                mock_event_service.start = AsyncMock()  # Successful startup
                # Sync methods must not be AsyncMock (would return unawaited
                # coroutines); mark_subscription_baseline is called sync.
                mock_event_service.mark_subscription_baseline = MagicMock()
                mock_event_service_class.return_value = mock_event_service

                # Start event service should succeed
                result = await conversation_service._start_event_service(stored)

                # Verify startup was called
                mock_event_service.start.assert_called_once()

                # Verify event service was stored after successful startup
                assert stored.id in conversation_service._event_services
                assert (
                    conversation_service._event_services[stored.id]
                    == mock_event_service
                )
                assert result == mock_event_service


class TestConversationServiceUpdateConversation:
    """Test cases for ConversationService.update_conversation method."""

    @pytest.mark.asyncio
    async def test_update_conversation_success(
        self, conversation_service, sample_stored_conversation
    ):
        """Test successful update of conversation title."""
        # Create mock event service
        mock_service = AsyncMock(spec=EventService)
        mock_service.stored = sample_stored_conversation
        _adopt_saved_meta(mock_service)
        mock_state = ConversationState(
            id=sample_stored_conversation.id,
            agent=_sample_agent(),
            workspace=sample_stored_conversation.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=sample_stored_conversation.confirmation_policy,
        )
        mock_service.get_state.return_value = mock_state

        conversation_id = sample_stored_conversation.id
        conversation_service._event_services[conversation_id] = mock_service

        # Update the title
        new_title = "My Updated Conversation Title"
        request = UpdateConversationRequest(title=new_title)
        result = await conversation_service.update_conversation(
            conversation_id, request
        )

        # Verify update was successful
        assert result is True
        assert mock_service.stored.title == new_title
        mock_service.save_meta.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_conversation_strips_whitespace(
        self, conversation_service, sample_stored_conversation
    ):
        """Test that update_conversation strips leading/trailing whitespace."""
        mock_service = AsyncMock(spec=EventService)
        mock_service.stored = sample_stored_conversation
        _adopt_saved_meta(mock_service)
        mock_state = ConversationState(
            id=sample_stored_conversation.id,
            agent=_sample_agent(),
            workspace=sample_stored_conversation.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=sample_stored_conversation.confirmation_policy,
        )
        mock_service.get_state.return_value = mock_state

        conversation_id = sample_stored_conversation.id
        conversation_service._event_services[conversation_id] = mock_service

        # Update with title that has whitespace
        new_title = "   Whitespace Test   "
        request = UpdateConversationRequest(title=new_title)
        result = await conversation_service.update_conversation(
            conversation_id, request
        )

        # Verify whitespace was stripped
        assert result is True
        assert mock_service.stored.title == "Whitespace Test"
        mock_service.save_meta.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_conversation_tags_uses_state_lock(
        self, conversation_service, sample_stored_conversation
    ):
        """Test that tag updates hold the ConversationState lock."""
        mock_service = AsyncMock(spec=EventService)
        mock_service.run_state_op.side_effect = asyncio.to_thread
        mock_service.stored = sample_stored_conversation
        _adopt_saved_meta(mock_service)
        mock_state = ConversationState(
            id=sample_stored_conversation.id,
            agent=_sample_agent(),
            workspace=sample_stored_conversation.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=sample_stored_conversation.confirmation_policy,
        )
        acquire_spy = MagicMock(wraps=mock_state._lock.acquire)
        release_spy = MagicMock(wraps=mock_state._lock.release)
        mock_state._lock.acquire = acquire_spy
        mock_state._lock.release = release_spy
        mock_service.get_state.return_value = mock_state

        conversation_id = sample_stored_conversation.id
        conversation_service._event_services[conversation_id] = mock_service

        request = UpdateConversationRequest(tags={"env": "prod"})
        result = await conversation_service.update_conversation(
            conversation_id, request
        )

        assert result is True
        assert mock_service.stored.tags == {"env": "prod"}
        assert mock_state.tags == {"env": "prod"}
        assert acquire_spy.call_count >= 2
        assert release_spy.call_count == acquire_spy.call_count

    @pytest.mark.asyncio
    async def test_update_conversation_tags_wait_does_not_block_event_loop(
        self, conversation_service, sample_stored_conversation
    ):
        """Waiting on the state lock must not stall unrelated async work."""
        mock_service = AsyncMock(spec=EventService)
        mock_service.run_state_op.side_effect = asyncio.to_thread
        mock_service.stored = sample_stored_conversation
        _adopt_saved_meta(mock_service)
        state = ConversationState(
            id=sample_stored_conversation.id,
            agent=_sample_agent(),
            workspace=sample_stored_conversation.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=sample_stored_conversation.confirmation_policy,
        )
        mock_service.get_state.return_value = state

        conversation_id = sample_stored_conversation.id
        conversation_service._event_services[conversation_id] = mock_service

        lock_acquired = threading.Event()
        release_lock = threading.Event()
        timings: dict[str, float] = {}

        def hold_state_lock() -> None:
            with state:
                timings["lock_start"] = time.monotonic()
                lock_acquired.set()
                release_lock.wait(timeout=1.0)
                timings["lock_end"] = time.monotonic()

        holder = threading.Thread(target=hold_state_lock, daemon=True)
        holder.start()
        assert lock_acquired.wait(timeout=1.0)

        async def heartbeat() -> None:
            await asyncio.sleep(0.05)
            timings["heartbeat"] = time.monotonic()

        async def release_after_delay() -> None:
            await asyncio.sleep(0.2)
            release_lock.set()

        with patch.object(
            conversation_service, "_notify_conversation_webhooks", new=AsyncMock()
        ):
            await asyncio.wait_for(
                asyncio.gather(
                    conversation_service.update_conversation(
                        conversation_id,
                        UpdateConversationRequest(tags={"env": "prod"}),
                    ),
                    heartbeat(),
                    release_after_delay(),
                ),
                timeout=1.0,
            )

        holder.join(timeout=1.0)
        assert not holder.is_alive()
        assert mock_service.stored.tags == {"env": "prod"}
        assert state.tags == {"env": "prod"}
        assert timings["heartbeat"] < timings["lock_end"], (
            "update_conversation blocked the async loop while waiting for the "
            "state lock"
        )

    @pytest.mark.asyncio
    async def test_update_conversation_tags_wait_leaves_default_executor_free(
        self, conversation_service, sample_stored_conversation
    ):
        """A run holds the state lock across whole tool steps. A tag PATCH
        waiting on it must not park a default-executor thread: event reads of
        every conversation need that pool."""
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        state_executor = ThreadPoolExecutor(max_workers=1)
        mock_service = AsyncMock(spec=EventService)
        mock_service.run_state_op.side_effect = partial(
            loop.run_in_executor, state_executor
        )
        mock_service.stored = sample_stored_conversation
        _adopt_saved_meta(mock_service)
        state = ConversationState(
            id=sample_stored_conversation.id,
            agent=_sample_agent(),
            workspace=sample_stored_conversation.workspace,
            execution_status=ConversationExecutionStatus.RUNNING,
            confirmation_policy=sample_stored_conversation.confirmation_policy,
        )
        mock_service.get_state.return_value = state
        conversation_id = sample_stored_conversation.id
        conversation_service._event_services[conversation_id] = mock_service
        held, release = threading.Event(), threading.Event()

        def hold_state_lock() -> None:
            with state:
                held.set()
                release.wait()

        holder = threading.Thread(target=hold_state_lock)
        holder.start()
        assert held.wait(timeout=1.0)
        with patch.object(
            conversation_service, "_notify_conversation_webhooks", new=AsyncMock()
        ):
            update = asyncio.create_task(
                conversation_service.update_conversation(
                    conversation_id, UpdateConversationRequest(tags={"env": "prod"})
                )
            )
            try:
                await asyncio.sleep(0.05)
                free = await asyncio.wait_for(
                    loop.run_in_executor(None, lambda: "free"), timeout=2
                )
                assert free == "free"
            finally:
                release.set()
                holder.join()
            assert await asyncio.wait_for(update, timeout=2)
        state_executor.shutdown()
        assert state.tags == {"env": "prod"}

    @pytest.mark.asyncio
    async def test_update_conversation_not_found(self, conversation_service):
        """Test updating a non-existent conversation returns False."""
        non_existent_id = uuid4()
        request = UpdateConversationRequest(title="New Title")
        result = await conversation_service.update_conversation(
            non_existent_id, request
        )

        assert result is False

    @pytest.mark.asyncio
    async def test_update_conversation_inactive_service(self, conversation_service):
        """Test that update_conversation raises ValueError when service is inactive."""
        conversation_service._event_services = None

        request = UpdateConversationRequest(title="New Title")
        with pytest.raises(ServiceInactive):
            await conversation_service.update_conversation(uuid4(), request)

    @pytest.mark.asyncio
    async def test_update_conversation_notifies_webhooks(
        self, conversation_service, sample_stored_conversation
    ):
        """Test that updating a conversation triggers webhook notifications."""
        # Create mock event service
        mock_service = AsyncMock(spec=EventService)
        mock_service.run_state_op.side_effect = asyncio.to_thread
        mock_service.stored = sample_stored_conversation
        _adopt_saved_meta(mock_service)
        mock_state = ConversationState(
            id=sample_stored_conversation.id,
            agent=_sample_agent(),
            workspace=sample_stored_conversation.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=sample_stored_conversation.confirmation_policy,
        )
        mock_service.get_state.return_value = mock_state

        conversation_id = sample_stored_conversation.id
        conversation_service._event_services[conversation_id] = mock_service

        # Mock webhook notification
        with patch.object(
            conversation_service, "_notify_conversation_webhooks", new=AsyncMock()
        ) as mock_notify:
            new_title = "Updated Title for Webhook Test"
            request = UpdateConversationRequest(title=new_title)
            result = await conversation_service.update_conversation(
                conversation_id, request
            )

            # Verify webhook was called
            assert result is True
            mock_notify.assert_called_once()
            # Verify the conversation info passed to webhook has the updated title
            call_args = mock_notify.call_args[0]
            conversation_info = call_args[0]
            assert conversation_info.title == new_title
            assert isinstance(conversation_info, ConversationInfo)

    @pytest.mark.asyncio
    async def test_update_acp_conversation_notifies_webhooks_with_acp_shape(
        self, conversation_service
    ):
        acp_agent = ACPAgent(acp_command=["echo", "test"])
        stored_conversation = StoredConversation(
            id=uuid4(),
            workspace=LocalWorkspace(working_dir="workspace/project"),
            confirmation_policy=NeverConfirm(),
            initial_message=None,
            metrics=None,
            created_at=datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
            updated_at=datetime(2025, 1, 1, 12, 30, 0, tzinfo=UTC),
        )
        mock_service = AsyncMock(spec=EventService)
        mock_service.run_state_op.side_effect = asyncio.to_thread
        mock_service.stored = stored_conversation
        _adopt_saved_meta(mock_service)
        mock_state = ConversationState(
            id=stored_conversation.id,
            agent=acp_agent,
            workspace=stored_conversation.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=stored_conversation.confirmation_policy,
        )
        mock_service.get_state.return_value = mock_state

        conversation_id = stored_conversation.id
        conversation_service._event_services[conversation_id] = mock_service

        with patch.object(
            conversation_service, "_notify_conversation_webhooks", new=AsyncMock()
        ) as mock_notify:
            result = await conversation_service.update_conversation(
                conversation_id, UpdateConversationRequest(title="ACP Title")
            )

            assert result is True
            mock_notify.assert_called_once()
            conversation_info = mock_notify.call_args[0][0]
            assert isinstance(conversation_info, ConversationInfo)
            assert conversation_info.agent.kind == "ACPAgent"

    @pytest.mark.asyncio
    async def test_update_conversation_persists_changes(
        self, conversation_service, sample_stored_conversation
    ):
        """Test that title changes are persisted to disk."""
        mock_service = AsyncMock(spec=EventService)
        mock_service.stored = sample_stored_conversation
        _adopt_saved_meta(mock_service)
        mock_state = ConversationState(
            id=sample_stored_conversation.id,
            agent=_sample_agent(),
            workspace=sample_stored_conversation.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=sample_stored_conversation.confirmation_policy,
        )
        mock_service.get_state.return_value = mock_state

        conversation_id = sample_stored_conversation.id
        conversation_service._event_services[conversation_id] = mock_service

        # Initial title should be None
        assert mock_service.stored.title is None

        # Update the title
        new_title = "Persisted Title"
        request = UpdateConversationRequest(title=new_title)
        await conversation_service.update_conversation(conversation_id, request)

        # Verify save_meta was called to persist changes
        mock_service.save_meta.assert_called_once()
        # Verify the stored conversation has the new title
        assert mock_service.stored.title == new_title

    @pytest.mark.asyncio
    async def test_update_conversation_multiple_times(
        self, conversation_service, sample_stored_conversation
    ):
        """Test updating the same conversation multiple times."""
        mock_service = AsyncMock(spec=EventService)
        mock_service.stored = sample_stored_conversation
        _adopt_saved_meta(mock_service)
        mock_state = ConversationState(
            id=sample_stored_conversation.id,
            agent=_sample_agent(),
            workspace=sample_stored_conversation.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=sample_stored_conversation.confirmation_policy,
        )
        mock_service.get_state.return_value = mock_state

        conversation_id = sample_stored_conversation.id
        conversation_service._event_services[conversation_id] = mock_service

        # First update
        request1 = UpdateConversationRequest(title="First Title")
        result1 = await conversation_service.update_conversation(
            conversation_id, request1
        )
        assert result1 is True
        assert mock_service.stored.title == "First Title"

        # Second update
        request2 = UpdateConversationRequest(title="Second Title")
        result2 = await conversation_service.update_conversation(
            conversation_id, request2
        )
        assert result2 is True
        assert mock_service.stored.title == "Second Title"

        # Third update
        request3 = UpdateConversationRequest(title="Third Title")
        result3 = await conversation_service.update_conversation(
            conversation_id, request3
        )
        assert result3 is True
        assert mock_service.stored.title == "Third Title"

        # Verify save_meta was called three times
        assert mock_service.save_meta.call_count == 3

    @pytest.mark.asyncio
    async def test_update_conversation_sets_updated_at(
        self, conversation_service, sample_stored_conversation
    ):
        """Test that update_conversation advances updated_at.

        Renaming a conversation is a meaningful change; the timestamp must
        reflect when it happened rather than staying at the value set at
        conversation creation time.
        """
        mock_service = AsyncMock(spec=EventService)
        mock_service.stored = sample_stored_conversation
        _adopt_saved_meta(mock_service)
        mock_state = ConversationState(
            id=sample_stored_conversation.id,
            agent=_sample_agent(),
            workspace=sample_stored_conversation.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=sample_stored_conversation.confirmation_policy,
        )
        mock_service.get_state.return_value = mock_state

        conversation_id = sample_stored_conversation.id
        conversation_service._event_services[conversation_id] = mock_service

        original_updated_at = mock_service.stored.updated_at

        request = UpdateConversationRequest(title="New Title")
        await conversation_service.update_conversation(conversation_id, request)

        assert mock_service.stored.updated_at > original_updated_at


class TestConversationServiceDeleteConversation:
    """Test cases for ConversationService.delete_conversation method."""

    @pytest.mark.asyncio
    async def test_delete_conversation_inactive_service(self, conversation_service):
        """Test that delete_conversation raises ValueError when service is inactive."""
        conversation_service._event_services = None

        with pytest.raises(ServiceInactive):
            await conversation_service.delete_conversation(uuid4())

    @pytest.mark.asyncio
    async def test_delete_conversation_not_found(self, conversation_service):
        """Test delete_conversation with non-existent conversation ID."""
        result = await conversation_service.delete_conversation(uuid4())
        assert result is False

    @pytest.mark.asyncio
    async def test_missing_conversations_do_not_accumulate_locks(
        self, conversation_service
    ):
        for _ in range(100):
            conversation_id = uuid4()
            assert await conversation_service.get_event_service(conversation_id) is None
            assert (
                await conversation_service.resume_conversation(conversation_id) is False
            )
            assert (
                await conversation_service.delete_conversation(conversation_id) is False
            )

        assert len(conversation_service._conversation_locks) == 0

    @pytest.mark.asyncio
    async def test_delete_conversation_success(self, conversation_service):
        """Test successful conversation deletion."""
        conversation_id = uuid4()

        # Create mock event service
        mock_service = AsyncMock(spec=EventService)
        mock_service.conversation_dir = "/tmp/test_conversation"
        mock_service.stored = StoredConversation(
            id=conversation_id,
            workspace=LocalWorkspace(working_dir="/tmp/test_workspace"),
            confirmation_policy=NeverConfirm(),
            initial_message=None,
            metrics=None,
            created_at=datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
            updated_at=datetime(2025, 1, 1, 12, 30, 0, tzinfo=UTC),
        )
        mock_state = ConversationState(
            id=conversation_id,
            agent=_sample_agent(),
            workspace=mock_service.stored.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=mock_service.stored.confirmation_policy,
        )
        mock_service.get_state.return_value = mock_state

        # Add to service
        conversation_service._event_services[conversation_id] = mock_service

        # Mock the directory removal to avoid actual filesystem operations
        with patch(
            "openhands.agent_server.conversation_service.safe_rmtree"
        ) as mock_rmtree:
            mock_rmtree.return_value = True

            result = await conversation_service.delete_conversation(conversation_id)

            assert result is True
            assert conversation_id not in conversation_service._event_services

            # Verify event service was closed
            mock_service.close.assert_called_once()

            # Verify directories were removed
            assert mock_rmtree.call_count == 1
            mock_rmtree.assert_any_call(
                "/tmp/test_conversation",
                "conversation directory for " + str(conversation_id),
            )

    @pytest.mark.asyncio
    async def test_delete_conversation_notifies_webhooks_with_deleting_status(
        self, conversation_service, sample_stored_conversation
    ):
        """Test that deleting a conversation triggers webhook notifications.

        Verifies that the webhook receives a conversation info with execution_status
        set to 'deleting' when delete_conversation is called.
        """
        # Create mock event service
        mock_service = AsyncMock(spec=EventService)
        mock_service.conversation_dir = "/tmp/test_conversation"
        mock_service.stored = sample_stored_conversation
        mock_state = ConversationState(
            id=sample_stored_conversation.id,
            agent=_sample_agent(),
            workspace=sample_stored_conversation.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=sample_stored_conversation.confirmation_policy,
        )
        mock_service.get_state.return_value = mock_state

        conversation_id = sample_stored_conversation.id
        conversation_service._event_services[conversation_id] = mock_service

        # Mock webhook notification
        with patch.object(
            conversation_service, "_notify_conversation_webhooks", new=AsyncMock()
        ) as mock_notify:
            # Mock the directory removal
            with patch(
                "openhands.agent_server.conversation_service.safe_rmtree"
            ) as mock_rmtree:
                mock_rmtree.return_value = True

                result = await conversation_service.delete_conversation(conversation_id)

                # Verify deletion succeeded
                assert result is True
                assert conversation_id not in conversation_service._event_services

                # Verify webhook was called
                mock_notify.assert_called_once()

                # Verify the conversation info passed to webhook has 'deleting' status
                call_args = mock_notify.call_args[0]
                conversation_info = call_args[0]
                assert (
                    conversation_info.execution_status
                    == ConversationExecutionStatus.DELETING
                )
                assert isinstance(conversation_info, ConversationInfo)

                # Verify event service was closed
                mock_service.close.assert_called_once()

                # Verify directories were removed
                assert mock_rmtree.call_count == 1

    @pytest.mark.asyncio
    async def test_delete_conversation_webhook_failure(self, conversation_service):
        """Test delete_conversation continues when webhook notification fails."""
        conversation_id = uuid4()

        # Create mock event service
        mock_service = AsyncMock(spec=EventService)
        mock_service.conversation_dir = "/tmp/test_conversation"
        mock_service.stored = StoredConversation(
            id=conversation_id,
            workspace=LocalWorkspace(working_dir="/tmp/test_workspace"),
            confirmation_policy=NeverConfirm(),
            initial_message=None,
            metrics=None,
            created_at=datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
            updated_at=datetime(2025, 1, 1, 12, 30, 0, tzinfo=UTC),
        )

        # Make get_state raise an exception to simulate webhook failure
        mock_service.get_state.side_effect = Exception("Webhook notification failed")

        # Add to service
        conversation_service._event_services[conversation_id] = mock_service

        # Mock the directory removal
        with patch(
            "openhands.agent_server.conversation_service.safe_rmtree"
        ) as mock_rmtree:
            mock_rmtree.return_value = True

            result = await conversation_service.delete_conversation(conversation_id)

            # Should still succeed despite webhook failure
            assert result is True
            assert conversation_id not in conversation_service._event_services

            # Verify event service was still closed
            mock_service.close.assert_called_once()

            # Verify directories were still removed
            assert mock_rmtree.call_count == 1

    @pytest.mark.asyncio
    async def test_delete_conversation_close_failure(self, conversation_service):
        """Test delete_conversation continues when event service close fails."""
        conversation_id = uuid4()

        # Create mock event service
        mock_service = AsyncMock(spec=EventService)
        mock_service.conversation_dir = "/tmp/test_conversation"
        mock_service.stored = StoredConversation(
            id=conversation_id,
            workspace=LocalWorkspace(working_dir="/tmp/test_workspace"),
            confirmation_policy=NeverConfirm(),
            initial_message=None,
            metrics=None,
            created_at=datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
            updated_at=datetime(2025, 1, 1, 12, 30, 0, tzinfo=UTC),
        )
        mock_state = ConversationState(
            id=conversation_id,
            agent=_sample_agent(),
            workspace=mock_service.stored.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=mock_service.stored.confirmation_policy,
        )
        mock_service.get_state.return_value = mock_state

        # Make close raise an exception
        mock_service.close.side_effect = Exception("Close failed")

        # Add to service
        conversation_service._event_services[conversation_id] = mock_service

        # Mock the directory removal
        with patch(
            "openhands.agent_server.conversation_service.safe_rmtree"
        ) as mock_rmtree:
            mock_rmtree.return_value = True

            result = await conversation_service.delete_conversation(conversation_id)

            # Should still succeed despite close failure
            assert result is True
            assert conversation_id not in conversation_service._event_services

            # Verify directories were still removed
            assert mock_rmtree.call_count == 1

    @pytest.mark.asyncio
    async def test_delete_conversation_retains_retryable_credential_close(
        self, conversation_service, tmp_path
    ):
        conversation_id = uuid4()
        conversation_dir = tmp_path / conversation_id.hex
        conversation_dir.mkdir()
        mock_service = AsyncMock(spec=EventService)
        mock_service.conversation_dir = conversation_dir
        mock_service.stored = StoredConversation(
            id=conversation_id,
            workspace=LocalWorkspace(working_dir=tmp_path / "workspace"),
            confirmation_policy=NeverConfirm(),
        )
        mock_service.get_state.return_value = ConversationState(
            id=conversation_id,
            agent=_sample_agent(),
            workspace=mock_service.stored.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=mock_service.stored.confirmation_policy,
        )
        mock_service.close.side_effect = CredentialSyncError("broker unavailable")
        binding = MagicMock()
        conversation_service._event_services[conversation_id] = mock_service
        conversation_service._conversation_records[conversation_id] = MagicMock()
        conversation_service._credential_bindings[conversation_id] = {
            "CODEX_AUTH_JSON": binding
        }

        with (
            patch(
                "openhands.agent_server.conversation_service.safe_rmtree"
            ) as mock_rmtree,
            pytest.raises(CredentialSyncError, match="broker unavailable"),
        ):
            await conversation_service.delete_conversation(conversation_id)

        assert conversation_service._event_services[conversation_id] is mock_service
        assert conversation_id in conversation_service._conversation_records
        assert conversation_service._credential_bindings[conversation_id] == {
            "CODEX_AUTH_JSON": binding
        }
        assert conversation_dir.exists()
        mock_rmtree.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_conversation_directory_removal_failure(
        self, conversation_service
    ):
        """Test delete_conversation succeeds even when directory removal fails."""
        conversation_id = uuid4()

        # Create mock event service
        mock_service = AsyncMock(spec=EventService)
        mock_service.conversation_dir = "/tmp/test_conversation"
        mock_service.stored = StoredConversation(
            id=conversation_id,
            workspace=LocalWorkspace(working_dir="/tmp/test_workspace"),
            confirmation_policy=NeverConfirm(),
            initial_message=None,
            metrics=None,
            created_at=datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
            updated_at=datetime(2025, 1, 1, 12, 30, 0, tzinfo=UTC),
        )
        mock_state = ConversationState(
            id=conversation_id,
            agent=_sample_agent(),
            workspace=mock_service.stored.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=mock_service.stored.confirmation_policy,
        )
        mock_service.get_state.return_value = mock_state

        # Add to service
        conversation_service._event_services[conversation_id] = mock_service

        # Mock directory removal to fail (simulating permission errors)
        with patch(
            "openhands.agent_server.conversation_service.safe_rmtree"
        ) as mock_rmtree:
            mock_rmtree.return_value = False  # Simulate removal failure

            result = await conversation_service.delete_conversation(conversation_id)

            # Should still succeed - conversation is removed from tracking
            assert result is True
            assert conversation_id not in conversation_service._event_services

            # Verify event service was closed
            mock_service.close.assert_called_once()

            # Verify removal was attempted
            assert mock_rmtree.call_count == 1


def _no_space(*_args, **_kwargs):
    raise OSError(errno.ENOSPC, "No space left on device")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "write",
    [(ConversationLease, "_write_payload"), (EventService, "save_meta")],
    ids=["lease", "meta"],
)
async def test_delete_unloaded_conversation_when_storage_is_full(
    persisted_conversation, tmp_path, monkeypatch, write
):
    conversations_dir, conversation_id = persisted_conversation
    async with ConversationService(conversations_dir=conversations_dir) as service:
        monkeypatch.setattr(*write, _no_space)
        notify = AsyncMock()
        monkeypatch.setattr(service, "_notify_conversation_webhooks", notify)

        assert await service.delete_conversation(conversation_id) is True

        assert await service.get_conversation(conversation_id) is None
        (info,) = notify.call_args.args
        assert info.id == conversation_id
        assert info.execution_status == ConversationExecutionStatus.DELETING
    assert not (conversations_dir / conversation_id.hex).exists()
    assert (tmp_path / "workspace").is_dir()


@pytest.mark.asyncio
async def test_delete_loaded_conversation_when_storage_is_full(
    persisted_conversation, monkeypatch
):
    conversations_dir, conversation_id = persisted_conversation
    close = EventService.close

    async def close_then_fail(self):
        await close(self)
        _no_space()

    async with ConversationService(conversations_dir=conversations_dir) as service:
        assert await service.get_event_service(conversation_id) is not None
        monkeypatch.setattr(ConversationLease, "_write_payload", _no_space)
        monkeypatch.setattr(EventService, "save_meta", _no_space)
        monkeypatch.setattr(EventService, "close", close_then_fail)
        monkeypatch.setattr(
            service, "_notify_conversation_webhooks", AsyncMock(side_effect=_no_space)
        )

        assert await service.delete_conversation(conversation_id) is True

        assert await service.get_conversation(conversation_id) is None
    assert not (conversations_dir / conversation_id.hex).exists()


@pytest.mark.asyncio
async def test_full_storage_delete_keeps_conversation_leased_by_another_instance(
    persisted_conversation, monkeypatch
):
    conversations_dir, conversation_id = persisted_conversation
    conversation_dir = conversations_dir / conversation_id.hex
    ConversationLease(
        conversation_dir=conversation_dir, owner_instance_id="other-instance"
    ).claim()

    async with ConversationService(conversations_dir=conversations_dir) as service:
        monkeypatch.setattr(ConversationLease, "claim", _no_space)

        assert await service.delete_conversation(conversation_id) is False

        assert await service.get_conversation(conversation_id) is not None
    assert conversation_dir.is_dir()


@pytest.mark.asyncio
async def test_delete_does_not_skip_loading_on_other_os_errors(
    persisted_conversation, monkeypatch
):
    conversations_dir, conversation_id = persisted_conversation

    def io_error(*_args, **_kwargs):
        raise OSError(errno.EIO, "Input/output error")

    async with ConversationService(conversations_dir=conversations_dir) as service:
        monkeypatch.setattr(ConversationLease, "_write_payload", io_error)

        with pytest.raises(OSError) as raised:
            await service.delete_conversation(conversation_id)

        assert raised.value.errno == errno.EIO
    assert (conversations_dir / conversation_id.hex).is_dir()


class TestSafeRmtree:
    """Test cases for the _safe_rmtree helper function."""

    def test_safe_rmtree_nonexistent_path(self):
        """Test _safe_rmtree with non-existent path."""
        result = _safe_rmtree("/nonexistent/path", "test directory")
        assert result is True

    def test_safe_rmtree_empty_path(self):
        """Test _safe_rmtree with empty path."""
        result = _safe_rmtree("", "test directory")
        assert result is True

        result = _safe_rmtree(None, "test directory")
        assert result is True

    def test_safe_rmtree_success(self):
        """Test successful directory removal."""
        with tempfile.TemporaryDirectory() as temp_dir:
            test_dir = Path(temp_dir) / "test_subdir"
            test_dir.mkdir()

            # Create a test file
            test_file = test_dir / "test.txt"
            test_file.write_text("test content")

            result = _safe_rmtree(str(test_dir), "test directory")
            assert result is True
            assert not test_dir.exists()

    def test_safe_rmtree_permission_error(self):
        """Test _safe_rmtree handles permission errors gracefully."""
        with patch("shutil.rmtree") as mock_rmtree:
            mock_rmtree.side_effect = PermissionError("Permission denied")

            with patch("os.path.exists", return_value=True):
                result = _safe_rmtree("/test/path", "test directory")
                assert result is False

    def test_safe_rmtree_os_error(self):
        """Test _safe_rmtree handles OS errors gracefully."""
        with patch("shutil.rmtree") as mock_rmtree:
            mock_rmtree.side_effect = OSError("OS error")

            with patch("os.path.exists", return_value=True):
                result = _safe_rmtree("/test/path", "test directory")
                assert result is False

    def test_safe_rmtree_unexpected_error(self):
        """Test _safe_rmtree handles unexpected errors gracefully."""
        with patch("shutil.rmtree") as mock_rmtree:
            mock_rmtree.side_effect = ValueError("Unexpected error")

            with patch("os.path.exists", return_value=True):
                result = _safe_rmtree("/test/path", "test directory")
                assert result is False

    def test_safe_rmtree_readonly_file_handling(self):
        """Test _safe_rmtree handles read-only files."""
        with tempfile.TemporaryDirectory() as temp_dir:
            test_dir = Path(temp_dir) / "test_subdir"
            test_dir.mkdir()

            # Create a test file and make it read-only
            test_file = test_dir / "readonly.txt"
            test_file.write_text("readonly content")
            test_file.chmod(0o444)  # Read-only

            result = _safe_rmtree(str(test_dir), "test directory")
            assert result is True
            assert not test_dir.exists()


class TestAutoTitle:
    """Tests for AutoTitleSubscriber."""

    _GENERATE_TITLE_PATH = (
        "openhands.agent_server.conversation_service.generate_title_from_message"
    )
    _TITLE_WITH_LLM_PATH = (
        "openhands.sdk.conversation.title_utils.generate_title_with_llm"
    )

    def _make_service(
        self,
        title: str | None = None,
        title_llm_profile: str | None = None,
        prompt: str | None = None,
        llm_model: str = "gpt-4o",
        llm_usage_id: str = "test-llm",
    ) -> AsyncMock:
        agent = Agent(llm=LLM(model=llm_model, usage_id=llm_usage_id), tools=[])
        stored = StoredConversation(
            id=uuid4(),
            workspace=LocalWorkspace(working_dir="workspace/project"),
            confirmation_policy=NeverConfirm(),
            initial_message=None,
            metrics=None,
            title=title,
            title_llm_profile=title_llm_profile,
            prompt=prompt,
        )
        service = AsyncMock(spec=EventService)
        service.stored = stored
        service._closing = False
        service._auto_title_task = None
        service._title_executor = None
        service.schedule_auto_title.side_effect = partial(
            EventService.schedule_auto_title, service
        )
        service._run_title.side_effect = partial(EventService._run_title, service)
        _adopt_saved_meta(service)

        mock_conversation = MagicMock()
        mock_conversation.agent.llm = agent.llm
        service._conversation = mock_conversation
        return service

    def _user_message_event(self, text: str = "Fix the login bug") -> MessageEvent:
        from openhands.sdk.llm.message import TextContent

        return MessageEvent(
            id="evt-1",
            source="user",
            llm_message=Message(role="user", content=[TextContent(text=text)]),
        )

    @staticmethod
    def _profile_store() -> MagicMock:
        """A store double; the subscriber binds it to the service's cipher."""
        store = MagicMock(spec=LLMProfileStore)
        store.with_cipher.return_value = store
        return store

    @staticmethod
    async def _drain_title_task(
        predicate=lambda: True, max_iterations: int = 50, step: float = 0.02
    ) -> None:
        """Yield to the event loop until the background title task completes.

        `AutoTitleSubscriber` schedules generation via `run_in_executor`, so a
        single `await asyncio.sleep(0)` is not enough to let the executor
        thread finish. Poll with a short sleep until `predicate()` becomes
        truthy or the timeout elapses.
        """
        for _ in range(max_iterations):
            await asyncio.sleep(step)
            if predicate():
                return

    @pytest.mark.asyncio
    async def test_autotitle_sets_title_on_first_user_message(self):
        """Title is generated and saved when the first user message arrives."""
        service = self._make_service()

        with patch(self._GENERATE_TITLE_PATH, return_value="✨ Generated Title"):
            subscriber = AutoTitleSubscriber(service=service)
            await subscriber(self._user_message_event())
            await self._drain_title_task(lambda: service.stored.title is not None)

        assert service.stored.title == "✨ Generated Title"
        service.save_meta.assert_called_once()

    @pytest.mark.asyncio
    async def test_autotitle_claims_first_message_before_loading_profile(self):
        service = self._make_service()
        subscriber = AutoTitleSubscriber(service=service)
        profile_started = asyncio.Event()
        release_profile = asyncio.Event()

        async def load_profile(_load):
            profile_started.set()
            await release_profile.wait()

        with (
            patch(
                "openhands.agent_server.conversation_service.run_store",
                side_effect=load_profile,
            ) as load,
            patch(self._GENERATE_TITLE_PATH, return_value="First Title") as generate,
        ):
            try:
                await asyncio.wait_for(
                    subscriber(self._user_message_event("First")), timeout=2
                )
                await asyncio.wait_for(profile_started.wait(), timeout=2)
                await asyncio.wait_for(
                    subscriber(self._user_message_event("Second")), timeout=2
                )
            finally:
                release_profile.set()
                await self._drain_title_task(lambda: service.stored.title is not None)
            load.assert_awaited_once()
            generate.assert_called_once()
            assert generate.call_args.args[0] == "First"

    @pytest.mark.asyncio
    async def test_autotitle_preserves_manual_title_set_during_generation(self):
        service = self._make_service()
        subscriber = AutoTitleSubscriber(service=service)
        loop = asyncio.get_running_loop()
        title_started = asyncio.Event()
        release_title = threading.Event()

        def generate_title(*_args, **_kwargs):
            loop.call_soon_threadsafe(title_started.set)
            assert release_title.wait(5)
            return "Generated Title"

        with patch(self._GENERATE_TITLE_PATH, side_effect=generate_title):
            await subscriber(self._user_message_event())
            try:
                await asyncio.wait_for(title_started.wait(), timeout=2)
                await service.save_meta(
                    service.stored.model_copy(update={"title": "Manual Title"})
                )
            finally:
                release_title.set()
                await self._drain_title_task(lambda: service._auto_title_task is None)

        service.save_meta.assert_awaited_once()
        assert service.stored.title == "Manual Title"

    @pytest.mark.asyncio
    async def test_hung_titles_allow_explicit_fallback_and_idle_eviction(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            "openhands.agent_server.title_executor.process_cpu_count", lambda: 4
        )
        monkeypatch.setattr(
            "openhands.agent_server.event_service._TITLE_CLOSE_GRACE_SECONDS", 0.01
        )
        loop = asyncio.get_running_loop()
        saturated = asyncio.Event()
        drained = asyncio.Event()
        release_titles = threading.Event()
        worker_count = 8
        started = 0
        finished = 0

        def title_provider(message, *_args, **_kwargs):
            if not message.startswith("Hung title"):
                return f"Generated: {message}"

            def note_start():
                nonlocal started
                started += 1
                if started == worker_count:
                    saturated.set()

            def note_finish():
                nonlocal finished
                finished += 1
                if finished == worker_count:
                    drained.set()

            loop.call_soon_threadsafe(note_start)
            assert release_titles.wait(30)
            loop.call_soon_threadsafe(note_finish)
            return f"Generated: {message}"

        request = StartConversationRequest(
            agent=_sample_agent(),
            workspace=LocalWorkspace(working_dir=tmp_path / "workspace"),
        )

        async def send(text, *, autotitle=True):
            info, _ = await conversation_service.start_conversation(
                request.model_copy(update={"autotitle": autotitle})
            )
            events = await conversation_service.get_event_service(info.id)
            assert events is not None
            await events.send_message(
                Message(role="user", content=[TextContent(text=text)]), run=False
            )
            return events

        async with ConversationService(
            conversations_dir=tmp_path / "conversations"
        ) as conversation_service:
            with patch(
                self._GENERATE_TITLE_PATH, side_effect=title_provider
            ) as generate:
                try:
                    hung = [await send(f"Hung title {i}") for i in range(worker_count)]
                    await asyncio.wait_for(saturated.wait(), timeout=3)

                    waiting = hung + [
                        await send(f"Waiting title {i}") for i in range(5)
                    ]

                    explicit = await send("Explicit fallback", autotitle=False)
                    title = await asyncio.wait_for(
                        conversation_service.generate_conversation_title(
                            explicit.stored.id, max_length=8
                        ),
                        timeout=2,
                    )
                    assert title == "Expli..."
                    assert started == worker_count

                    await asyncio.wait_for(
                        conversation_service._evict_idle_conversations(0), timeout=3
                    )
                    assert all(not events.is_open() for events in waiting)
                    assert all(events.stored.title is None for events in waiting)
                finally:
                    release_titles.set()

                await asyncio.wait_for(drained.wait(), timeout=3)
                healthy = await send("Healthy title")
                await self._drain_title_task(lambda: healthy.stored.title is not None)
                assert healthy.stored.title == "Generated: Healthy title"
                assert generate.call_count == worker_count + 1

    @pytest.mark.asyncio
    async def test_explicit_title_preserves_fallback_policy_without_outer_deadline(
        self, tmp_path
    ):
        from litellm.types.utils import (
            Choices,
            Message as LiteLLMMessage,
            ModelResponse,
        )

        from openhands.sdk.llm.fallback_strategy import FallbackStrategy

        profile_dir = tmp_path / "fallback-profiles"
        fallback_llm = LLM(
            model="gpt-4o-mini", api_key=SecretStr("test"), timeout=900, num_retries=1
        )
        LLMProfileStore(profile_dir).save("backup", fallback_llm, include_secrets=True)
        llm = LLM(
            model="gpt-4o",
            api_key=SecretStr("test"),
            timeout=600,
            num_retries=1,
            fallback_strategy=FallbackStrategy(
                fallback_llms=["backup"], profile_store_dir=profile_dir
            ),
        )
        request = StartConversationRequest(
            agent=_sample_agent(),
            workspace=LocalWorkspace(working_dir=tmp_path / "workspace"),
            autotitle=False,
        )
        completion = ModelResponse(
            model=fallback_llm.model,
            choices=[
                Choices(
                    index=0,
                    finish_reason="stop",
                    message=LiteLLMMessage(role="assistant", content="Explicit title"),
                )
            ],
        )
        error = APIConnectionError(
            message="down", llm_provider="openai", model=llm.model
        )
        async with ConversationService(
            conversations_dir=tmp_path / "conversations"
        ) as service:
            info, _ = await service.start_conversation(request)
            events = await service.get_event_service(info.id)
            assert events is not None
            await events.send_message(self._user_message_event().llm_message, run=False)
            with (
                patch(
                    "openhands.sdk.llm.llm.litellm_completion",
                    side_effect=[error, completion],
                ) as provider,
                patch(
                    "openhands.agent_server.event_service.asyncio.wait",
                    wraps=asyncio.wait,
                ) as wait,
            ):
                assert await service.generate_conversation_title(info.id, llm=llm) == (
                    "Explicit title"
                )

            assert [
                (call.kwargs["model"], call.kwargs["timeout"])
                for call in provider.call_args_list
            ] == [("gpt-4o", 600), ("gpt-4o-mini", 900)]
            wait.assert_not_called()

    @pytest.mark.parametrize(
        ("timeout", "num_retries", "attempts"),
        [(None, 3, 3), (180, 5, 5), (3, 1, 1), (3, 0, 1)],
    )
    async def test_autotitle_preserves_provider_timeout_and_retries(
        self, timeout, num_retries, attempts
    ):
        service = self._make_service()
        llm = LLM(
            model="gpt-4o",
            api_key=SecretStr("test"),
            timeout=timeout,
            num_retries=num_retries,
            retry_min_wait=0,
            retry_multiplier=0,
        )
        service._conversation.agent.llm = llm
        service._conversation.get_llm_call_context.return_value = LLMCallContext()
        error = APIConnectionError(
            message="down", llm_provider="openai", model=llm.model
        )

        with patch(
            "openhands.sdk.llm.llm.litellm_completion", side_effect=error
        ) as call:
            await AutoTitleSubscriber(service=service)(self._user_message_event())
            await self._drain_title_task(lambda: service.stored.title is not None)

        assert call.call_count == attempts
        for attempt in call.call_args_list:
            assert attempt.kwargs["timeout"] == timeout
            assert attempt.kwargs["api_key"] == "test"
        assert service.stored.title == "Fix the login bug"
        assert llm.timeout == timeout
        assert llm.num_retries == num_retries

    @pytest.mark.asyncio
    async def test_autotitle_passes_custom_prompt_to_title_generation(self):
        service = self._make_service(prompt="Use {conversation_content} as the title.")

        with patch(
            self._GENERATE_TITLE_PATH, return_value="Fix the login bug"
        ) as mock_generate_title:
            subscriber = AutoTitleSubscriber(service=service)
            await subscriber(self._user_message_event())
            await self._drain_title_task(lambda: service.stored.title is not None)

        assert mock_generate_title.call_args.kwargs["prompt"] == (
            "Use {conversation_content} as the title."
        )

    async def test_autotitle_refused_save_leaves_title_unset(self):
        """A title whose save is refused (lost ownership) never becomes visible."""
        service = self._make_service()
        service.save_meta.side_effect = ConversationOwnershipLostError(
            conversation_dir=Path("conv"), owner_instance_id="stale", generation=1
        )

        with patch(self._GENERATE_TITLE_PATH, return_value="Refused Title"):
            subscriber = AutoTitleSubscriber(service=service)
            await subscriber(self._user_message_event())
            await self._drain_title_task(lambda: service.save_meta.called)

        service.save_meta.assert_called_once()
        assert service.stored.title is None

    @pytest.mark.asyncio
    async def test_autotitle_skips_non_user_events(self):
        """Non-user events do not trigger title generation.

        Covers ConversationStateUpdateEvent and assistant MessageEvents.
        """
        service = self._make_service()
        subscriber = AutoTitleSubscriber(service=service)

        # ConversationStateUpdateEvent should be ignored
        await subscriber(
            ConversationStateUpdateEvent(key="execution_status", value="IDLE")
        )
        # Assistant MessageEvent should be ignored
        await subscriber(
            MessageEvent(
                id="evt-2", source="agent", llm_message=Message(role="assistant")
            )
        )

        await asyncio.sleep(0)
        assert service.stored.title is None

    @pytest.mark.asyncio
    async def test_autotitle_skips_when_title_already_set(self):
        """No LLM call is made when the conversation already has a title."""
        service = self._make_service(title="Existing Title")
        subscriber = AutoTitleSubscriber(service=service)

        with patch(self._GENERATE_TITLE_PATH) as mock_generate_title:
            await subscriber(self._user_message_event())
            await asyncio.sleep(0)
            mock_generate_title.assert_not_called()

        assert service.stored.title == "Existing Title"

    @pytest.mark.asyncio
    async def test_autotitle_handles_generate_title_failure(self):
        """A failed title generation is logged as a warning and not re-raised."""
        service = self._make_service()

        with patch(
            self._GENERATE_TITLE_PATH, side_effect=Exception("LLM unavailable")
        ) as generate:
            subscriber = AutoTitleSubscriber(service=service)
            await subscriber(self._user_message_event())
            await self._drain_title_task(lambda: service._auto_title_task is None)
            generate.assert_called_once()

        # Title remains unset; save_meta was never called
        assert service.stored.title is None
        service.save_meta.assert_not_called()

    @pytest.mark.asyncio
    async def test_autotitle_surfaces_llm_error_to_ui(self):
        """When the title LLM call fails, the error is surfaced to the UI via
        the EventService error-event helper (issue #16686) — while auto-titling
        stays non-fatal and falls back to truncation."""
        service = self._make_service()

        # Let the real title utils run; only the LLM call fails, so the error
        # is swallowed into a fallback title and reported through on_error.
        with patch(
            "openhands.sdk.llm.llm.LLM.completion",
            side_effect=Exception("model does not exist"),
        ):
            subscriber = AutoTitleSubscriber(service=service)
            await subscriber(self._user_message_event())
            await self._drain_title_task(
                lambda: service._publish_error_event_sync.called
            )

        service._publish_error_event_sync.assert_called_once()
        (exc,) = service._publish_error_event_sync.call_args.args
        assert str(exc) == "model does not exist"

    @pytest.mark.asyncio
    async def test_autotitle_skips_empty_message(self):
        """No title generation if the user message has no text content."""
        service = self._make_service()
        event = MessageEvent(
            id="evt-1", source="user", llm_message=Message(role="user")
        )

        with patch(self._GENERATE_TITLE_PATH) as mock_generate_title:
            subscriber = AutoTitleSubscriber(service=service)
            await subscriber(event)
            await asyncio.sleep(0)
            mock_generate_title.assert_not_called()

        assert service.stored.title is None

    @pytest.mark.asyncio
    async def test_autotitle_uses_llm_profile_when_configured(self):
        """Profile LLM takes precedence over agent.llm when configured."""
        service = self._make_service(title_llm_profile="cheap-model")
        mock_llm = LLM(model="gpt-3.5-turbo", usage_id="title-llm")

        profile_store = self._profile_store()

        with (
            patch(
                self._GENERATE_TITLE_PATH, return_value="✨ Profile LLM Title"
            ) as mock_generate_title,
        ):
            mock_store_instance = profile_store
            mock_store_instance.load.return_value = mock_llm

            subscriber = AutoTitleSubscriber(
                service=service, llm_profile_store=profile_store
            )
            await subscriber(self._user_message_event())
            await self._drain_title_task(lambda: service.stored.title is not None)

            profile_store.with_cipher.assert_called_once_with(service.cipher)
            mock_store_instance.load.assert_called_once_with("cheap-model")
            # Profile-loaded LLM wins over agent.llm
            assert mock_generate_title.called
            assert mock_generate_title.call_args.args[1].usage_id == mock_llm.usage_id

        assert service.stored.title == "✨ Profile LLM Title"
        service.save_meta.assert_called_once()

    @pytest.mark.asyncio
    async def test_autotitle_falls_back_to_agent_llm_when_profile_not_found(self):
        """Missing profile → fall back to agent.llm (non-breaking behavior)."""
        service = self._make_service(title_llm_profile="nonexistent-profile")
        agent_llm = service._conversation.agent.llm

        profile_store = self._profile_store()

        with (
            patch(
                self._GENERATE_TITLE_PATH, return_value="✨ Agent LLM Title"
            ) as mock_generate_title,
        ):
            mock_store_instance = profile_store
            mock_store_instance.load.side_effect = FileNotFoundError(
                "Profile 'nonexistent-profile' not found"
            )

            subscriber = AutoTitleSubscriber(
                service=service, llm_profile_store=profile_store
            )
            await subscriber(self._user_message_event())
            await self._drain_title_task(lambda: service.stored.title is not None)

            # Failed profile load → falls back to agent.llm
            assert mock_generate_title.called
            assert mock_generate_title.call_args.args[1].usage_id == agent_llm.usage_id

        assert service.stored.title == "✨ Agent LLM Title"
        service.save_meta.assert_called_once()

    @pytest.mark.asyncio
    async def test_autotitle_no_profile_uses_agent_llm(self):
        """No profile configured → use agent.llm (preserves existing behavior)."""
        service = self._make_service(title_llm_profile=None)
        agent_llm = service._conversation.agent.llm

        with patch(
            self._GENERATE_TITLE_PATH, return_value="✨ Agent LLM Title"
        ) as mock_generate_title:
            subscriber = AutoTitleSubscriber(service=service)
            await subscriber(self._user_message_event())
            await self._drain_title_task(lambda: service.stored.title is not None)

            # No profile → agent.llm is used (backwards compatible)
            assert mock_generate_title.called
            assert mock_generate_title.call_args.args[1].usage_id == agent_llm.usage_id

        assert service.stored.title == "✨ Agent LLM Title"
        service.save_meta.assert_called_once()

    @pytest.mark.asyncio
    async def test_autotitle_handles_profile_load_value_error(self):
        """Profile load ValueError → fall back to agent.llm."""
        service = self._make_service(title_llm_profile="corrupted-profile")
        agent_llm = service._conversation.agent.llm

        profile_store = self._profile_store()

        with (
            patch(
                self._GENERATE_TITLE_PATH, return_value="✨ Agent LLM Title"
            ) as mock_generate_title,
        ):
            mock_store_instance = profile_store
            mock_store_instance.load.side_effect = ValueError("Invalid profile format")

            subscriber = AutoTitleSubscriber(
                service=service, llm_profile_store=profile_store
            )
            await subscriber(self._user_message_event())
            await self._drain_title_task(lambda: service.stored.title is not None)

            assert mock_generate_title.called
            assert mock_generate_title.call_args.args[1].usage_id == agent_llm.usage_id

        assert service.stored.title == "✨ Agent LLM Title"
        service.save_meta.assert_called_once()

    @pytest.mark.asyncio
    async def test_autotitle_falls_back_for_acp_managed_llm(self):
        """ACP-managed agents with no title profile → truncation fallback."""
        service = self._make_service(llm_usage_id="acp-managed")
        subscriber = AutoTitleSubscriber(service=service)

        await subscriber(self._user_message_event("Fix the login bug"))
        await self._drain_title_task(lambda: service.stored.title is not None)

        assert service.stored.title == "Fix the login bug"
        service.save_meta.assert_called_once()

    @pytest.mark.asyncio
    async def test_autotitle_skips_llm_for_settings_built_acp_agent(self):
        service = self._make_service()
        acp_agent = ACPAgentSettings(acp_model="claude-opus-4-7").create_agent()
        service._conversation.agent.llm = acp_agent.llm

        with patch(self._TITLE_WITH_LLM_PATH) as mock_llm_title:
            subscriber = AutoTitleSubscriber(service=service)
            await subscriber(self._user_message_event("Fix the login bug"))
            await self._drain_title_task(lambda: service.stored.title is not None)

        mock_llm_title.assert_not_called()
        assert service.stored.title == "Fix the login bug"

    @pytest.mark.asyncio
    async def test_autotitle_uses_title_profile_for_settings_built_acp_agent(self):
        service = self._make_service(title_llm_profile="cheap-model")
        service._conversation.agent.llm = ACPAgentSettings().create_agent().llm
        profile_llm = LLM(model="gpt-3.5-turbo", usage_id="title-llm")

        profile_store = self._profile_store()

        with (
            patch(
                self._TITLE_WITH_LLM_PATH, return_value="Profile Title"
            ) as mock_llm_title,
        ):
            profile_store.load.return_value = profile_llm
            subscriber = AutoTitleSubscriber(
                service=service, llm_profile_store=profile_store
            )
            await subscriber(self._user_message_event())
            await self._drain_title_task(lambda: service.stored.title is not None)

        assert mock_llm_title.call_args.args[1].usage_id == profile_llm.usage_id
        assert service.stored.title == "Profile Title"

    @pytest.mark.asyncio
    async def test_autotitle_uses_dedicated_executor_not_default_pool(self):
        """Blocked auto-title LLM calls must not starve asyncio's default pool."""
        started = threading.Event()
        release = threading.Event()
        worker_threads: list[str] = []

        def slow_title(*_args, **_kwargs) -> str:
            worker_threads.append(threading.current_thread().name)
            started.set()
            release.wait(timeout=5.0)
            return "Slow Title"

        service = self._make_service()
        executor = TitleExecutor(max_workers=1)
        service._title_executor = executor
        service._title_jobs = {}
        try:
            with patch(self._TITLE_WITH_LLM_PATH, side_effect=slow_title):
                subscriber = AutoTitleSubscriber(service=service)
                await subscriber(self._user_message_event())
                assert await asyncio.to_thread(started.wait, 2.0)

                # Default pool remains responsive while auto-title is blocked.
                result = await asyncio.wait_for(
                    asyncio.to_thread(lambda: "default-pool-ok"), timeout=1.0
                )
                assert result == "default-pool-ok"
                assert worker_threads and worker_threads[0].startswith(
                    "conversation-title"
                )

                release.set()
                await self._drain_title_task(lambda: service.stored.title is not None)
                assert service.stored.title == "Slow Title"
        finally:
            release.set()
            executor.shutdown(wait=True)

    @pytest.mark.asyncio
    async def test_autotitle_integration_routes_through_profile_store(
        self, tmp_path, monkeypatch, request
    ):
        """End-to-end: profile on disk → LLMProfileStore.load → title LLM call.

        Exercises the real wiring from AutoTitleSubscriber through LLMProfileStore
        to LLM.generate. Only the generic dispatch boundary (LLM.generate) is mocked,
        so this catches regressions in profile loading, LLM passthrough, and the
        agent-server → SDK integration — the unit tests above only exercise
        AutoTitleSubscriber in isolation.
        """
        from litellm.types.utils import (
            Choices,
            Message as LiteLLMMessage,
            ModelResponse,
            Usage,
        )

        from openhands.sdk.llm import LLMResponse, MetricsSnapshot
        from openhands.sdk.llm.llm_profile_store import LLMProfileStore

        # Persist a real LLM profile to disk with a distinctive usage_id so we
        # can tell the title LLM apart from the agent's LLM in the assertion.
        profile_dir = tmp_path / "profiles"
        title_llm_on_disk = LLM(
            usage_id="title-llm",
            model="claude-haiku-4-5",
            api_key=SecretStr("title-key"),
        )
        LLMProfileStore(base_dir=profile_dir).save(
            "title-fast", title_llm_on_disk, include_secrets=True
        )

        service = self._make_service(title_llm_profile="title-fast")

        calls: list[str] = []

        def fake_generate(self_llm, _messages, **_kwargs):
            calls.append(self_llm.usage_id)
            msg = LiteLLMMessage(content="✨ Generated", role="assistant")
            choice = Choices(finish_reason="stop", index=0, message=msg)
            raw = ModelResponse(
                id="resp-1",
                choices=[choice],
                created=0,
                model=self_llm.model,
                object="chat.completion",
                usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            )
            return LLMResponse(
                message=Message.from_llm_chat_message(choice["message"]),
                metrics=MetricsSnapshot(
                    model_name=self_llm.model,
                    accumulated_cost=0.0,
                    max_budget_per_task=None,
                    accumulated_token_usage=None,
                ),
                raw_response=raw,
            )

        with patch(
            "openhands.sdk.llm.llm.LLM.generate",
            autospec=True,
            side_effect=fake_generate,
        ):
            # The real _load_title_llm code path, reading the on-disk
            # profile under `{tmp_path}/profiles`.
            subscriber = AutoTitleSubscriber(
                service=service,
                llm_profile_store=LLMProfileStore(base_dir=profile_dir),
            )
            await subscriber(self._user_message_event("Fix the login bug"))
            # Wait for the background executor task to complete. The production
            # code uses run_in_executor, so sleep(0) is not enough.
            for _ in range(50):
                await asyncio.sleep(0.02)
                if service.stored.title is not None:
                    break

        # The profile's LLM (usage_id="title-llm") was called — not agent.llm
        # (usage_id="test-llm"). This is the regression-sensitive assertion.
        assert calls == ["title-llm"], (
            f"Expected only the title profile LLM to be called, got: {calls}"
        )
        assert service.stored.title == "✨ Generated"
        service.save_meta.assert_called_once()

    @pytest.mark.asyncio
    async def test_autotitle_decrypts_cipher_encrypted_title_profile(
        self, tmp_path, monkeypatch, request
    ):
        """Regression for #3164: a cipher-encrypted title-LLM profile must be
        decrypted on load so the title LLM sees the plaintext API key, not
        Fernet ciphertext.
        """
        from litellm.types.utils import (
            Choices,
            Message as LiteLLMMessage,
            ModelResponse,
            Usage,
        )

        from openhands.sdk.llm import LLMResponse, MetricsSnapshot
        from openhands.sdk.llm.llm_profile_store import LLMProfileStore
        from openhands.sdk.utils.cipher import Cipher

        cipher = Cipher("title-cipher-test-key")

        profile_dir = tmp_path / "profiles"
        LLMProfileStore(base_dir=profile_dir, cipher=cipher).save(
            "title-encrypted",
            LLM(
                usage_id="title-llm",
                model="claude-haiku-4-5",
                api_key=SecretStr("plaintext-title-key"),
            ),
            include_secrets=True,
        )

        service = self._make_service(title_llm_profile="title-encrypted")
        # Inject the cipher; AutoTitleSubscriber reads it via service.cipher.
        service.cipher = cipher

        seen_keys: list[str] = []

        def fake_generate(self_llm, _messages, **_kwargs):
            seen_keys.append(
                self_llm.api_key.get_secret_value() if self_llm.api_key else ""
            )
            msg = LiteLLMMessage(content="✨ Generated", role="assistant")
            choice = Choices(finish_reason="stop", index=0, message=msg)
            raw = ModelResponse(
                id="resp-1",
                choices=[choice],
                created=0,
                model=self_llm.model,
                object="chat.completion",
                usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            )
            return LLMResponse(
                message=Message.from_llm_chat_message(choice["message"]),
                metrics=MetricsSnapshot(
                    model_name=self_llm.model,
                    accumulated_cost=0.0,
                    max_budget_per_task=None,
                    accumulated_token_usage=None,
                ),
                raw_response=raw,
            )

        with patch(
            "openhands.sdk.llm.llm.LLM.generate",
            autospec=True,
            side_effect=fake_generate,
        ):
            # The real _load_title_llm code path, reading the on-disk
            # profile under `{tmp_path}/profiles`.
            subscriber = AutoTitleSubscriber(
                service=service,
                llm_profile_store=LLMProfileStore(base_dir=profile_dir),
            )
            await subscriber(self._user_message_event("Fix the login bug"))
            for _ in range(50):
                await asyncio.sleep(0.02)
                if service.stored.title is not None:
                    break

        assert seen_keys == ["plaintext-title-key"], (
            f"Expected title LLM to receive decrypted key, got: {seen_keys}"
        )


class TestACPActivityHeartbeatWiring:
    """Tests for _setup_acp_activity_heartbeat in EventService."""

    def test_acp_agent_gets_on_activity_wired(self):
        """_setup_acp_activity_heartbeat should set _on_activity on ACPAgent."""
        from openhands.agent_server.event_service import EventService
        from openhands.agent_server.server_details_router import (
            update_last_execution_time,
        )

        service = AsyncMock(spec=EventService)
        # Call the real method
        agent = ACPAgent(acp_command=["echo", "test"])
        assert agent._on_activity is None

        EventService._setup_acp_activity_heartbeat(service, agent)

        assert agent._on_activity is update_last_execution_time

    def test_non_acp_agent_unchanged(self):
        """_setup_acp_activity_heartbeat is a no-op for non-ACP agents."""
        from openhands.agent_server.event_service import EventService

        service = AsyncMock(spec=EventService)
        agent = Agent(llm=LLM(model="test-model"))

        # Should not raise and should not set any attribute
        EventService._setup_acp_activity_heartbeat(service, agent)
        assert not hasattr(agent, "_on_activity")


@pytest.mark.asyncio
async def test_refresh_persisted_conversation_adds_and_removes_record(
    tmp_path, sample_stored_conversation
):
    conversations_dir = tmp_path / "conversations"
    async with ConversationService(conversations_dir=conversations_dir) as service:
        assert (await service.search_conversations()).items == []

        conversation_dir = conversations_dir / sample_stored_conversation.id.hex
        conversation_dir.mkdir(parents=True)
        (conversation_dir / "meta.json").write_text(
            sample_stored_conversation.model_dump_json()
        )
        state = ConversationState(
            id=sample_stored_conversation.id,
            agent=_sample_agent(),
            workspace=sample_stored_conversation.workspace,
            persistence_dir=str(conversations_dir),
        )
        (conversation_dir / "base_state.json").write_text(state.model_dump_json())

        await service.refresh_persisted_conversation(sample_stored_conversation.id)
        info = await service.get_conversation(sample_stored_conversation.id)
        page = await service.search_conversations()
        (conversation_dir / "meta.json").unlink()
        await service.refresh_persisted_conversation(sample_stored_conversation.id)
        removed = await service.get_conversation(sample_stored_conversation.id)

    assert info is not None
    assert info.id == sample_stored_conversation.id
    assert [item.id for item in page.items] == [sample_stored_conversation.id]
    assert removed is None


def _branch_events(conversation) -> list:
    """Log events excluding async ``ConversationStateUpdateEvent`` artifacts.

    Those state-sync artifacts are appended to the log asynchronously
    (``EventService._emit_event_from_thread``), so their position in
    ``_state.events`` relative to the synchronous message appends is racy.
    Filtering them keeps positional indexing and length invariants deterministic
    for the fork/navigate assertions below.
    """
    return [
        e
        for e in conversation._state.events
        if not isinstance(e, ConversationStateUpdateEvent)
    ]


class TestConversationTreeForkAndNavigate:
    """Service-level coverage for fork-from-event lineage and navigation."""

    async def _start_with_events(self, svc, workspace_dir, texts):
        """Start a conversation and append ``texts`` as user messages (no run)."""
        from openhands.sdk.testing import TestLLM
        from tests.agent_server.stress.scripts import (
            start_conversation_with_test_llm,
        )

        parent_llm = TestLLM(
            usage_id="test-llm",
            model="openai/gpt-4o",
            api_key=SecretStr("unused"),
        )
        info = await start_conversation_with_test_llm(
            svc,
            parent_llm=parent_llm,
            workspace_dir=str(workspace_dir),
            usage_id="test-llm",
            initial_text=texts[0],
        )
        event_service = await svc.get_event_service(info.id)
        assert event_service is not None
        for text in texts[1:]:
            await event_service.send_message(
                Message(role="user", content=[TextContent(text=text)]),
                run=False,
            )
        events = _branch_events(event_service.get_conversation())
        return info, event_service, events

    @pytest.mark.asyncio
    async def test_fork_from_event_slices_branch_and_records_lineage(self, tmp_path):
        """fork(from_event_id) copies only the branch and stamps lineage."""
        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()
        async with ConversationService(
            conversations_dir=tmp_path / "conversations"
        ) as svc:
            info, source_service, events = await self._start_with_events(
                svc, workspace_dir, ["first", "second", "third"]
            )
            branch_point = next(e for e in events if isinstance(e, MessageEvent))
            expected_branch_ids = [
                e.id
                for e in source_service.get_conversation()._state.events.path_to_root(
                    branch_point.id
                )
            ]

            fork_info = await svc.fork_conversation(
                info.id, from_event_id=branch_point.id
            )

            assert fork_info is not None
            assert fork_info.forked_from_conversation_id == info.id
            assert fork_info.forked_from_event_id == branch_point.id
            assert fork_info.leaf_event_id == branch_point.id
            # forked_from_conversation_id must JSON-serialize in the same (dashed)
            # shape as ``id`` so clients can correlate the two over the wire.
            dumped = fork_info.model_dump(mode="json")
            assert dumped["forked_from_conversation_id"] == str(info.id)

            fork_service = await svc.get_event_service(fork_info.id)
            assert fork_service is not None
            fork_events = _branch_events(fork_service.get_conversation())
            # Only path_to_root(branch_point) was copied — the active branch up
            # to and including the branch point, not the whole log.
            assert [e.id for e in fork_events] == expected_branch_ids
            assert len(fork_events) < len(events)

            # Source is untouched by the fork.
            src_events = _branch_events(source_service.get_conversation())
            assert len(src_events) == len(events)

    @pytest.mark.asyncio
    async def test_whole_conversation_fork_has_no_branch_point(self, tmp_path):
        """fork() without from_event_id copies everything; lineage event is None."""
        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()
        async with ConversationService(
            conversations_dir=tmp_path / "conversations"
        ) as svc:
            info, _, events = await self._start_with_events(
                svc, workspace_dir, ["first", "second"]
            )

            fork_info = await svc.fork_conversation(info.id)

            assert fork_info is not None
            assert fork_info.forked_from_conversation_id == info.id
            assert fork_info.forked_from_event_id is None
            fork_service = await svc.get_event_service(fork_info.id)
            assert fork_service is not None
            fork_events = _branch_events(fork_service.get_conversation())
            assert len(fork_events) == len(events)

    @pytest.mark.asyncio
    async def test_fork_unknown_event_raises_without_leaking_dir(self, tmp_path):
        """fork(from_event_id) with an unknown id raises and leaves no orphan dir."""
        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()
        conversations_dir = tmp_path / "conversations"
        async with ConversationService(conversations_dir=conversations_dir) as svc:
            info, _, _ = await self._start_with_events(svc, workspace_dir, ["first"])
            before = {p.name for p in conversations_dir.iterdir()}
            with pytest.raises(ValueError, match="from_event_id"):
                await svc.fork_conversation(info.id, from_event_id="evt-missing")
            # Validation must fail-fast before any fork dir is written to disk.
            assert {p.name for p in conversations_dir.iterdir()} == before

    @pytest.mark.asyncio
    async def test_cipher_backed_fork_resumes_with_credentials(self, tmp_path):
        """A cipher-backed fork survives a restart with its secrets (#5465)."""
        conversations_dir = tmp_path / "conversations"
        cipher = Cipher("fork-resume-test-key")
        request = StartConversationRequest(
            agent=Agent(
                llm=LLM(
                    model="gpt-4o",
                    api_key=SecretStr("sk-fork-test"),
                    usage_id="test-llm",
                ),
                tools=[],
            ),
            workspace=LocalWorkspace(working_dir=tmp_path / "workspace"),
        )

        async with ConversationService(
            conversations_dir=conversations_dir, cipher=cipher
        ) as svc:
            info, _ = await svc.start_conversation(request)
            source_service = await svc.get_event_service(info.id)
            assert source_service is not None
            source_service.get_conversation().update_secrets({"MY_TOKEN": "tok-123"})

            fork_info = await svc.fork_conversation(info.id)
            assert fork_info is not None

        async with ConversationService(
            conversations_dir=conversations_dir, cipher=cipher
        ) as restarted:
            # Resume path: the restarted server loads the fork from its
            # persisted base_state.json with agent=None.
            fork_service = await restarted.get_event_service(fork_info.id)
            assert fork_service is not None
            fork_conversation = fork_service.get_conversation()
            api_key = fork_conversation.agent.llm.api_key
            assert isinstance(api_key, SecretStr)
            assert api_key.get_secret_value() == "sk-fork-test"
            assert (
                fork_conversation.state.secret_registry.get_secret_value("MY_TOKEN")
                == "tok-123"
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "navigate_to_none", [False, True], ids=["to_event", "to_empty_tree"]
    )
    async def test_navigate_moves_head_in_place(self, tmp_path, navigate_to_none):
        """navigate moves HEAD (to an event or empty tree), pruning no events."""
        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()
        async with ConversationService(
            conversations_dir=tmp_path / "conversations"
        ) as svc:
            info, event_service, events = await self._start_with_events(
                svc, workspace_dir, ["first", "second", "third"]
            )
            target = None if navigate_to_none else events[0].id

            nav_info = await svc.navigate_conversation(info.id, event_id=target)

            assert nav_info is not None
            assert nav_info.leaf_event_id == target
            # All branches stay on disk — nothing is pruned.
            assert len(_branch_events(event_service.get_conversation())) == len(events)

    @pytest.mark.asyncio
    async def test_navigate_unknown_event_raises(self, tmp_path):
        """navigate to an unknown event raises ValueError."""
        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()
        async with ConversationService(
            conversations_dir=tmp_path / "conversations"
        ) as svc:
            info, _, _ = await self._start_with_events(svc, workspace_dir, ["first"])
            with pytest.raises(ValueError, match="event_id"):
                await svc.navigate_conversation(info.id, event_id="evt-missing")

    @pytest.mark.asyncio
    async def test_navigate_missing_conversation_returns_none(self, tmp_path):
        """navigate on an unknown conversation returns None (router maps to 404)."""
        async with ConversationService(
            conversations_dir=tmp_path / "conversations"
        ) as svc:
            assert await svc.navigate_conversation(uuid4(), event_id=None) is None

    @pytest.mark.asyncio
    async def test_lineage_and_navigated_head_persist_across_restart(self, tmp_path):
        """Fork lineage (meta.json) and a navigated HEAD (base_state.json) survive
        a server restart — navigate deliberately skips save_meta and relies on the
        conversation state's own autosave."""
        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()
        conversations_dir = tmp_path / "conversations"

        async with ConversationService(conversations_dir=conversations_dir) as svc:
            info, _, events = await self._start_with_events(
                svc, workspace_dir, ["first", "second", "third"]
            )
            src_id = info.id
            branch_point = events[1].id
            target_leaf = events[0].id

            fork_info = await svc.fork_conversation(src_id, from_event_id=branch_point)
            assert fork_info is not None
            fork_id = fork_info.id
            await svc.navigate_conversation(src_id, event_id=target_leaf)

        # Fresh service over the same dir = a process restart.
        async with ConversationService(conversations_dir=conversations_dir) as svc2:
            reloaded_src = await svc2.get_conversation(src_id)
            reloaded_fork = await svc2.get_conversation(fork_id)

            assert reloaded_src is not None
            assert reloaded_src.leaf_event_id == target_leaf
            assert reloaded_fork is not None
            assert reloaded_fork.forked_from_conversation_id == src_id
            assert reloaded_fork.forked_from_event_id == branch_point


class TestConversationSearchScaling:
    """Status-filtered search/count must not full-scan conversation state.

    Regression coverage for #3142, where both called ``get_state()`` on every
    catalog entry to read one enum field per conversation.
    """

    @staticmethod
    def _seed(conversations_dir: Path, count: int, workspace_dir: Path) -> list[UUID]:
        """Write ``count`` idle conversations straight to disk."""
        conversations_dir.mkdir(parents=True, exist_ok=True)
        ids = []
        for i in range(count):
            conversation_id = uuid4()
            target = conversations_dir / conversation_id.hex
            target.mkdir()
            stored = StoredConversation(
                id=conversation_id,
                workspace=LocalWorkspace(working_dir=str(workspace_dir)),
                confirmation_policy=NeverConfirm(),
            )
            stored.created_at = datetime(2026, 1, 1, tzinfo=UTC).replace(microsecond=i)
            stored.updated_at = stored.created_at
            (target / "meta.json").write_text(stored.model_dump_json())
            state = ConversationState(
                id=conversation_id,
                agent=_sample_agent(),
                workspace=stored.workspace,
                persistence_dir=str(target),
            )
            (target / "base_state.json").write_text(state.model_dump_json())
            ids.append(conversation_id)
        return ids

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("filename", "payload", "expected_title"),
        [
            ("meta.json", '{"truncated":', None),
            ("meta.json", '{"title":"Recoverable title"}', "Recoverable title"),
            ("base_state.json", '{"truncated":', "Fork from earlier message"),
        ],
    )
    async def test_broken_conversation_can_be_listed_and_deleted(
        self, tmp_path, filename, payload, expected_title
    ):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        conversations_dir = tmp_path / "conversations"
        healthy, damaged = self._seed(conversations_dir, 2, workspace)
        broken_dir = conversations_dir / damaged.hex
        if filename == "base_state.json":
            metadata_path = broken_dir / "meta.json"
            metadata = json.loads(metadata_path.read_text())
            metadata["title"] = "Fork from earlier message"
            metadata_path.write_text(json.dumps(metadata))
        (broken_dir / filename).write_text(payload)

        async with ConversationService(conversations_dir=conversations_dir) as svc:
            page = await svc.search_conversations(limit=1)
            broken = page.broken_items[0]
            assert broken.id == damaged
            assert broken.reason == ("metadata" if filename == "meta.json" else "state")
            assert broken.title == expected_title
            assert page.next_page_id == healthy.hex
            assert [
                item.id
                for item in (
                    await svc.search_conversations(page_id=page.next_page_id)
                ).items
            ] == [healthy]
            assert await svc.batch_get_conversations([damaged, healthy]) == [
                None,
                await svc.get_conversation(healthy),
            ]
            assert await svc.delete_conversation(damaged)
            assert not broken_dir.exists()
            assert workspace.exists()
            assert (conversations_dir / healthy.hex).exists()
            remaining = await svc.search_conversations()
            assert [item.id for item in remaining.items] == [healthy]
            assert not remaining.broken_items

    @pytest.mark.asyncio
    async def test_search_rechecks_a_state_file_after_it_changes(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        conversations_dir = tmp_path / "conversations"
        (conversation_id,) = self._seed(conversations_dir, 1, workspace)
        state_path = conversations_dir / conversation_id.hex / "base_state.json"
        original_state = state_path.read_text()

        async with ConversationService(conversations_dir=conversations_dir) as svc:
            assert [item.id for item in (await svc.search_conversations()).items] == [
                conversation_id
            ]

            state_path.write_text('{"execution_status":"idle","agent":null}')
            page = await svc.search_conversations()
            assert [item.id for item in page.broken_items] == [conversation_id]
            assert not page.items

            state_path.write_text(original_state)
            page = await svc.search_conversations()
            assert [item.id for item in page.items] == [conversation_id]
            assert not page.broken_items

    @pytest.mark.asyncio
    async def test_filtered_search_loads_state_only_for_the_page(self, tmp_path):
        """A filtered page loads full state for page items, not the whole catalog."""
        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()
        conversations_dir = tmp_path / "conversations"
        self._seed(conversations_dir, 40, workspace_dir)

        async with ConversationService(conversations_dir=conversations_dir) as svc:
            assert len(svc._conversation_records) == 40
            real_load = svc._load_persisted_state_sync
            loaded: list[UUID] = []

            def _tracking_load(conversation_id: UUID):
                loaded.append(conversation_id)
                return real_load(conversation_id)

            with patch.object(
                svc, "_load_persisted_state_sync", side_effect=_tracking_load
            ):
                page = await svc.search_conversations(
                    limit=5, execution_status=ConversationExecutionStatus.IDLE
                )

            assert len(page.items) == 5
            assert page.next_page_id is not None
            # Before the fix: 40, one full state load per conversation.
            assert len(loaded) == 5, (
                f"expected 5 full state loads (the page), got {len(loaded)}"
            )

    @pytest.mark.asyncio
    async def test_filtered_count_loads_no_state(self, tmp_path):
        """Counting by status must not load any full conversation state."""
        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()
        conversations_dir = tmp_path / "conversations"
        self._seed(conversations_dir, 25, workspace_dir)

        async with ConversationService(conversations_dir=conversations_dir) as svc:
            with patch.object(
                svc, "_load_persisted_state_sync", side_effect=AssertionError
            ):
                idle = await svc.count_conversations(
                    execution_status=ConversationExecutionStatus.IDLE
                )
                running = await svc.count_conversations(
                    execution_status=ConversationExecutionStatus.RUNNING
                )
                total = await svc.count_conversations()

            assert idle == 25
            assert running == 0
            assert total == 25

    @pytest.mark.asyncio
    async def test_status_index_picks_up_on_disk_changes(self, tmp_path):
        """The cached status is invalidated when base_state.json changes."""
        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()
        conversations_dir = tmp_path / "conversations"
        ids = self._seed(conversations_dir, 3, workspace_dir)

        async with ConversationService(conversations_dir=conversations_dir) as svc:
            assert (
                await svc.count_conversations(
                    execution_status=ConversationExecutionStatus.FINISHED
                )
                == 0
            )

            # Simulate another process finishing one conversation.
            base_state = conversations_dir / ids[0].hex / "base_state.json"
            payload = json.loads(base_state.read_text())
            payload["execution_status"] = ConversationExecutionStatus.FINISHED.value
            # Change the size too, so the test does not rely on mtime
            # granularity.
            payload["max_iterations"] = 1234567
            base_state.write_text(json.dumps(payload))

            assert (
                await svc.count_conversations(
                    execution_status=ConversationExecutionStatus.FINISHED
                )
                == 1
            )
            page = await svc.search_conversations(
                execution_status=ConversationExecutionStatus.FINISHED
            )
            assert [item.id for item in page.items] == [ids[0]]
            assert (
                await svc.count_conversations(
                    execution_status=ConversationExecutionStatus.IDLE
                )
                == 2
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "corrupt_payload",
        [
            pytest.param('{"execution_status": "idl', id="truncated"),
            pytest.param('{"execution_status": "no-such-status"}', id="bad-enum"),
            pytest.param("[]", id="non-object"),
        ],
    )
    async def test_status_index_keeps_cached_status_for_corrupt_state(
        self, tmp_path, corrupt_payload
    ):
        """A corrupt base_state.json must not break status-filtered listing."""
        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()
        conversations_dir = tmp_path / "conversations"
        ids = self._seed(conversations_dir, 2, workspace_dir)

        async with ConversationService(conversations_dir=conversations_dir) as svc:
            idle = ConversationExecutionStatus.IDLE
            assert await svc.count_conversations(execution_status=idle) == 2

            base_state = conversations_dir / ids[0].hex / "base_state.json"
            base_state.write_text(corrupt_payload)

            assert await svc.count_conversations(execution_status=idle) == 2

    @pytest.mark.asyncio
    async def test_live_conversation_status_is_read_from_memory(self, tmp_path):
        """A live conversation answers the filter from its in-memory state."""
        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()
        conversations_dir = tmp_path / "conversations"
        self._seed(conversations_dir, 5, workspace_dir)

        request = StartConversationRequest(
            agent=Agent(llm=LLM(model="gpt-4o", usage_id="live-llm"), tools=[]),
            workspace=LocalWorkspace(working_dir=str(workspace_dir)),
            confirmation_policy=NeverConfirm(),
        )
        async with ConversationService(conversations_dir=conversations_dir) as svc:
            live, _ = await svc.start_conversation(request)
            assert svc._event_services is not None
            event_service = svc._event_services[live.id]

            # Flip the live state without touching disk.
            state = await event_service.get_state()
            with state:
                state.execution_status = ConversationExecutionStatus.RUNNING

            assert (
                await svc.count_conversations(
                    execution_status=ConversationExecutionStatus.RUNNING
                )
                == 1
            )
            page = await svc.search_conversations(
                execution_status=ConversationExecutionStatus.RUNNING
            )
            assert [item.id for item in page.items] == [live.id]
            assert (
                await svc.count_conversations(
                    execution_status=ConversationExecutionStatus.IDLE
                )
                == 5
            )

    @pytest.mark.asyncio
    async def test_filtered_search_sees_records_replaced_during_refresh(self, tmp_path):
        """Filtered search must refresh before it snapshots the catalog.

        A conversation going live during the refresh replaces its record with
        authoritative in-memory state. Snapshotting first would filter on the
        superseded object and drop the conversation from the page.
        """
        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()
        conversations_dir = tmp_path / "conversations"
        self._seed(conversations_dir, 3, workspace_dir)

        async with ConversationService(conversations_dir=conversations_dir) as svc:
            target = next(iter(svc._conversation_records))
            real_refresh = svc._refresh_execution_statuses

            async def refresh_then_replace():
                await real_refresh()
                # Stands in for _start_event_service swapping in a fresh record
                # while the refresh awaited.
                old = svc._conversation_records[target]
                svc._conversation_records[target] = _ConversationRecord(
                    stored=old.stored,
                    execution_status=ConversationExecutionStatus.RUNNING,
                )

            with patch.object(svc, "_refresh_execution_statuses", refresh_then_replace):
                page = await svc.search_conversations(
                    execution_status=ConversationExecutionStatus.RUNNING
                )

            assert [item.id for item in page.items] == [target]


@pytest.mark.asyncio
async def test_search_composes_conversation_info_off_event_loop(persisted_conversation):
    """Regression: composing ConversationInfo during a list/search must not run
    on the event-loop thread.

    The heavy Pydantic construction in ``_compose_conversation_info`` (with its
    large nested object graphs) used to execute synchronously on the single
    asyncio event-loop thread. Under load this caused long blocking GC pauses,
    stalling every request (async and executor-backed alike) — the wedge seen in
    production. Offloading it to a worker thread keeps GC/allocation off the loop.

    This test loads a persisted (idle) conversation through ``search_conversations``
    and asserts the composition ran on a thread other than the event loop.
    """
    import threading
    from unittest.mock import patch as _patch

    conversations_dir, conversation_id = persisted_conversation
    original_compose = _compose_conversation_info

    loop_ident = threading.get_ident()
    found = {}

    def spy(stored, state, children):
        found["thread_ident"] = threading.get_ident()
        return original_compose(stored, state, children)

    async with ConversationService(conversations_dir=conversations_dir) as restarted:
        assert restarted._event_services == {}
        with _patch(
            "openhands.agent_server.conversation_service._compose_conversation_info",
            side_effect=spy,
        ) as comp:
            page = await restarted.search_conversations()
            assert [item.id for item in page.items] == [conversation_id]
            assert comp.call_count >= 1

    # Prove the composition executed off the event loop.
    assert found.get("thread_ident") is not None
    assert found["thread_ident"] != loop_ident


@pytest.mark.asyncio
async def test_search_reuses_persisted_conversation_info_until_state_changes(
    persisted_conversation,
):
    """Repeated sidebar polls should not reparse unchanged base_state.json."""
    conversations_dir, conversation_id = persisted_conversation
    async with ConversationService(conversations_dir=conversations_dir) as service:
        real_load = service._load_persisted_state_sync
        with patch.object(
            service, "_load_persisted_state_sync", wraps=real_load
        ) as load:
            first = await service.search_conversations()
            second = await service.search_conversations()

        assert [item.id for item in first.items] == [conversation_id]
        assert [item.id for item in second.items] == [conversation_id]
        assert load.call_count == 1


@pytest.mark.asyncio
async def test_search_invalidates_cached_info_when_state_file_changes(
    persisted_conversation,
):
    conversations_dir, conversation_id = persisted_conversation
    async with ConversationService(conversations_dir=conversations_dir) as service:
        first = await service.search_conversations()
        base_state = conversations_dir / conversation_id.hex / "base_state.json"
        payload = json.loads(base_state.read_text())
        payload["execution_status"] = ConversationExecutionStatus.FINISHED.value
        # Change size as well as mtime so the signature changes on every FS.
        payload["max_iterations"] = 1234567
        base_state.write_text(json.dumps(payload))

        second = await service.search_conversations()

    assert first.items[0].execution_status != ConversationExecutionStatus.FINISHED
    assert second.items[0].execution_status == ConversationExecutionStatus.FINISHED


@pytest.mark.asyncio
async def test_search_live_conversation_does_not_wait_for_state_lock(tmp_path):
    """Sidebar listing must not block behind a live agent's long step lock."""
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    request = StartConversationRequest(
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
    )

    async with ConversationService(conversations_dir=conversations_dir) as service:
        conversation_info, _ = await service.start_conversation(request)
        event_services = service._event_services
        assert event_services is not None
        live_state = await event_services[conversation_info.id].get_state()

        # Hold the same FIFOLock that LocalConversation.arun() holds across a
        # native OpenHands agent step. The old listing path composed from the
        # live state and blocked until this lock was released.
        acquired = threading.Event()
        release = threading.Event()

        def hold_state_lock():
            with live_state:
                acquired.set()
                assert release.wait(timeout=5)

        holder = threading.Thread(target=hold_state_lock)
        holder.start()
        assert acquired.wait(timeout=2)
        try:
            page = await asyncio.wait_for(service.search_conversations(), timeout=1)
        finally:
            release.set()
            holder.join(timeout=2)

    assert [item.id for item in page.items] == [conversation_info.id]


@pytest.mark.asyncio
async def test_refresh_persisted_conversation_updates_metadata_without_state_change(
    persisted_conversation,
):
    conversations_dir, conversation_id = persisted_conversation
    directory = conversations_dir / conversation_id.hex
    async with ConversationService(conversations_dir=conversations_dir) as service:
        initial = await service.search_conversations()
        assert initial.items[0].title is None
        state_before = (directory / "base_state.json").read_bytes()
        metadata = json.loads((directory / "meta.json").read_text())
        metadata["title"] = "Generated externally"
        (directory / "meta.json").write_text(json.dumps(metadata))

        await service.refresh_persisted_conversation(conversation_id)
        info = await service.get_conversation(conversation_id)
        assert info is not None
        assert info.title == "Generated externally"
        assert (await service.search_conversations()).items[0].title == info.title
        assert (directory / "base_state.json").read_bytes() == state_before


@pytest.mark.asyncio
async def test_refresh_persisted_conversation_preserves_live_metadata(
    persisted_conversation,
):
    conversations_dir, conversation_id = persisted_conversation
    async with ConversationService(conversations_dir=conversations_dir) as service:
        runtime = await service.get_event_service(conversation_id)
        assert runtime is not None
        runtime.stored = runtime.stored.model_copy(update={"title": "Live title"})
        metadata_path = conversations_dir / conversation_id.hex / "meta.json"
        metadata = json.loads(metadata_path.read_text())
        metadata["title"] = "Stale disk title"
        metadata_path.write_text(json.dumps(metadata))

        await service.refresh_persisted_conversation(conversation_id)
        info = await service.get_conversation(conversation_id)
        assert info is not None
        assert info.title == "Live title"
        assert (await service.search_conversations()).items[0].title == "Live title"
        assert await service.get_event_service(conversation_id) is runtime


@pytest.mark.asyncio
async def test_refresh_persisted_conversation_only_decrypts_requested_record(
    persisted_conversation,
):
    conversations_dir, conversation_id = persisted_conversation
    reads = []

    def cipher_for(cid):
        reads.append(cid)
        return Cipher("catalog-test-key")

    async with ConversationService(
        conversations_dir=conversations_dir,
        runtime_cipher_resolver=cipher_for,
    ) as service:
        unrelated = uuid4()
        directory = conversations_dir / unrelated.hex
        directory.mkdir()
        (directory / "meta.json").write_bytes(
            (conversations_dir / conversation_id.hex / "meta.json").read_bytes()
        )
        reads.clear()
        assert (await service.search_conversations()).items
        assert reads == [conversation_id]

        reads.clear()
        await service.refresh_persisted_conversation(conversation_id)
        assert reads == [conversation_id]
        assert await service.get_conversation(conversation_id) is not None
        assert reads == [conversation_id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enable_browser", "usable", "tools", "expected"),
    [
        (
            True,
            True,
            None,
            ["terminal", "file_editor", "task_tracker", "browser_tool_set"],
        ),
        (True, False, None, ["terminal", "file_editor", "task_tracker"]),
        (False, True, None, ["terminal", "file_editor", "task_tracker"]),
        (True, True, [{"name": "terminal"}], ["terminal"]),
        (
            True,
            True,
            [{"name": "browser_tool_set"}, {"name": "terminal"}],
            ["browser_tool_set", "terminal"],
        ),
        (
            True,
            False,
            [{"name": "terminal"}, {"name": "browser_tool_set"}],
            ["terminal"],
        ),
        (
            False,
            True,
            [{"name": "terminal"}, {"name": "browser_tool_set"}],
            ["terminal"],
        ),
    ],
)
async def test_settings_launch_resolves_tools_for_this_server(
    conversation_service, tmp_path, enable_browser, usable, tools, expected
):
    conversation_service.enable_browser = enable_browser
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    request = StartConversationRequest(
        agent_settings={
            "agent_kind": "openhands",
            "llm": {"model": "gpt-4o", "usage_id": "test-llm"},
            "tools": tools,
        },
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
    )
    captured: dict[str, Any] = {}

    async def fake_start_event_service(stored: StoredConversation, **kwargs):
        agent = kwargs["launched"].agent
        captured["agent"] = agent
        service = AsyncMock(spec=EventService)
        service.stored = stored
        service.get_state.return_value = ConversationState(
            id=stored.id,
            agent=agent,
            workspace=stored.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=stored.confirmation_policy,
        )
        return service

    with (
        patch(
            "openhands.agent_server.launch.is_tool_usable",
            return_value=usable,
        ),
        patch.object(
            conversation_service,
            "_start_event_service",
            side_effect=fake_start_event_service,
        ),
    ):
        await conversation_service.start_conversation(request)

    assert [t.name for t in captured["agent"].tools] == expected


async def test_explicit_agent_wins_over_agent_settings(conversation_service, tmp_path):
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    request = StartConversationRequest(
        agent=Agent(
            llm=LLM(model="gpt-4o", usage_id="test-llm"),
            tools=[Tool(name="terminal")],
        ),
        agent_settings={
            "agent_kind": "openhands",
            "llm": {"model": "gpt-4o", "usage_id": "test-llm"},
            "tools": [{"name": "file_editor"}],
        },
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
    )
    captured: dict[str, Any] = {}

    async def fake_start_event_service(stored: StoredConversation, **kwargs):
        agent = kwargs["launched"].agent
        captured["agent"] = agent
        service = AsyncMock(spec=EventService)
        service.stored = stored
        service.get_state.return_value = ConversationState(
            id=stored.id,
            agent=agent,
            workspace=stored.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=stored.confirmation_policy,
        )
        return service

    with patch.object(
        conversation_service,
        "_start_event_service",
        side_effect=fake_start_event_service,
    ):
        await conversation_service.start_conversation(request)

    assert [t.name for t in captured["agent"].tools] == ["terminal"]


@pytest.mark.asyncio
async def test_settings_launch_builds_the_agent_once(conversation_service, tmp_path):
    from openhands.sdk.settings import OpenHandsAgentSettings

    conversation_service.enable_browser = True
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    request = StartConversationRequest(
        agent_settings={
            "agent_kind": "openhands",
            "llm": {"model": "gpt-4o", "usage_id": "test-llm"},
        },
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
    )
    captured: dict[str, Any] = {}

    async def fake_start_event_service(stored: StoredConversation, **kwargs):
        agent = kwargs["launched"].agent
        captured["agent"] = agent
        service = AsyncMock(spec=EventService)
        service.stored = stored
        service.get_state.return_value = ConversationState(
            id=stored.id,
            agent=agent,
            workspace=stored.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=stored.confirmation_policy,
        )
        return service

    with (
        patch("openhands.agent_server.launch.is_tool_usable", return_value=True),
        patch.object(
            OpenHandsAgentSettings,
            "create_agent",
            autospec=True,
            side_effect=OpenHandsAgentSettings.create_agent,
        ) as create_agent,
        patch.object(
            conversation_service,
            "_start_event_service",
            side_effect=fake_start_event_service,
        ),
    ):
        await conversation_service.start_conversation(request)

    create_agent.assert_called_once()
    assert "browser_tool_set" in [t.name for t in captured["agent"].tools]


@pytest.mark.asyncio
async def test_acp_startup_failure_yields_one_typed_error_event(tmp_path):
    """ACPAgent.init_state emits a typed ConversationErrorEvent before
    re-raising, so the run-loop backstop must not add a generic duplicate."""
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    request = StartConversationRequest(
        agent=ACPAgent(acp_command=["definitely-missing-acp-cli"]),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
    )
    async with ConversationService(
        conversations_dir=tmp_path / "conversations"
    ) as service:
        info, _ = await service.start_conversation(request)
        event_service = await service.get_event_service(info.id)
        assert event_service is not None
        await event_service.send_message(
            Message(role="user", content=[TextContent(text="hi")]), run=True
        )
        assert event_service._run_task is not None
        await event_service._run_task

        state = event_service.get_conversation().state
        errors = [
            (event.code, event.source)
            for event in state.events
            if isinstance(event, ConversationErrorEvent)
        ]
        assert errors == [("ACPSpawnError", "agent")]
        assert state.execution_status == ConversationExecutionStatus.ERROR
