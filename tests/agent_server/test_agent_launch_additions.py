from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError

from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.event_service import EventService
from openhands.agent_server.models import StoredConversation
from openhands.sdk import LLM, Agent, AgentContext
from openhands.sdk.agent.acp_agent import ACPAgent
from openhands.sdk.conversation.request import (
    AgentLaunchAdditions,
    StartConversationRequest,
)
from openhands.sdk.conversation.state import (
    ConversationExecutionStatus,
    ConversationState,
)
from openhands.sdk.launch import LaunchRuntime, finalize
from openhands.sdk.launch.errors import AgentLaunchError
from openhands.sdk.profiles import OpenHandsAgentProfile
from openhands.sdk.skills import Skill
from openhands.sdk.tool.client_tool import ClientToolSpec
from openhands.sdk.workspace import LocalWorkspace
from tests.sdk.launch import fakes


_RUNTIME_SERVICES = """<RUNTIME_SERVICES>
* Automation: http://localhost:18001
</RUNTIME_SERVICES>"""
_CANVAS_UI = ClientToolSpec(
    name="canvas_ui_client",
    description="Control the Canvas UI.",
    parameters={"type": "object", "properties": {}},
)


def _agent(suffix: str | None = None) -> Agent:
    context = AgentContext(system_message_suffix=suffix) if suffix else None
    return Agent(
        llm=LLM(model="gpt-4o", usage_id="llm"), tools=[], agent_context=context
    )


def _mock_event_service(state: ConversationState) -> AsyncMock:
    event_service = AsyncMock(spec=EventService)
    event_service.get_state.return_value = state
    event_service.stored = MagicMock(
        launched_agent_profile=None,
        client_tools=[],
        title=None,
        metrics=None,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
        forked_from_conversation_id=None,
        forked_from_event_id=None,
        parent_conversation_id=None,
    )
    return event_service


def test_launch_additions_accept_context_and_forbid_unknown_fields():
    request = StartConversationRequest(
        agent_profile_id=uuid4(),
        workspace=LocalWorkspace(working_dir="/tmp"),
        agent_launch_additions=AgentLaunchAdditions(
            system_message_suffix_append=_RUNTIME_SERVICES,
            allowed_tool_types=["FinishTool", "InvokeSkillTool"],
            allowed_skill_names=["task-understanding"],
        ),
    )

    assert request.agent is None
    assert request.agent_launch_additions is not None
    assert (
        request.agent_launch_additions.system_message_suffix_append == _RUNTIME_SERVICES
    )
    assert request.agent_launch_additions.allowed_tool_types == [
        "FinishTool",
        "InvokeSkillTool",
    ]
    assert request.agent_launch_additions.allowed_skill_names == ["task-understanding"]
    assert request.model_dump(mode="json")["agent_launch_additions"][
        "allowed_tool_types"
    ] == ["FinishTool", "InvokeSkillTool"]
    assert request.model_dump(mode="json")["agent_launch_additions"][
        "allowed_skill_names"
    ] == ["task-understanding"]
    with pytest.raises(ValidationError, match="Extra inputs"):
        AgentLaunchAdditions.model_validate({"tools_append": []})
    with pytest.raises(ValidationError):
        AgentLaunchAdditions(allowed_tool_types=[])
    with pytest.raises(ValidationError):
        AgentLaunchAdditions(allowed_skill_names=[])


def test_launch_addition_uses_existing_acp_prompt_path():
    agent = ACPAgent(
        acp_command=["echo", "test"],
        agent_context=AgentContext(system_message_suffix="PROFILE_BASELINE"),
    )
    updated = finalize(
        agent,
        LaunchRuntime(),
        additions=AgentLaunchAdditions(system_message_suffix_append=_RUNTIME_SERVICES),
    ).agent

    assert updated.agent_context is not None
    suffix = updated.agent_context.to_acp_prompt_context()
    assert suffix is not None
    assert suffix.count("<RUNTIME_SERVICES>") == 1
    assert "PROFILE_BASELINE" in suffix


@pytest.mark.parametrize("profile_launch", [False, True])
@pytest.mark.asyncio
async def test_launch_additions_apply_after_agent_resolution(
    profile_launch, tmp_path, server_stores
):
    profile = OpenHandsAgentProfile(
        name="p",
        llm_profile_ref="default",
        tools=[],
        system_message_suffix="PROFILE_BASELINE",
    )
    raw_agent = _agent("PROFILE_BASELINE")
    additions = AgentLaunchAdditions(
        system_message_suffix_append=f"  {_RUNTIME_SERVICES}  ",
        skills=[
            Skill(
                name="task-understanding",
                content="# Task Understanding",
                is_agentskills_format=True,
            )
        ],
        allowed_tool_types=["FinishTool", "InvokeSkillTool"],
        allowed_skill_names=["task-understanding"],
    )
    request = (
        StartConversationRequest(
            agent_profile_id=profile.id,
            workspace=LocalWorkspace(working_dir=str(tmp_path)),
            agent_launch_additions=additions,
            client_tools=[_CANVAS_UI],
        )
        if profile_launch
        else StartConversationRequest(
            agent=raw_agent,
            workspace=LocalWorkspace(working_dir=str(tmp_path)),
            agent_launch_additions=additions,
            client_tools=[_CANVAS_UI],
        )
    )
    state = ConversationState(
        id=uuid4(),
        agent=raw_agent,
        workspace=request.workspace,
        execution_status=ConversationExecutionStatus.IDLE,
    )
    captured: dict[str, Any] = {}
    service = ConversationService(conversations_dir=tmp_path, stores=server_stores)
    service._event_services = {}

    async def capture_start(stored, **kwargs):
        captured["stored"] = stored
        captured["agent"] = kwargs["launched"].agent
        return _mock_event_service(state)

    with (
        patch(
            "openhands.agent_server.conversation_service.server_launch_stores",
            return_value=fakes.stores(
                profile, skills=[Skill(name="profile-extra", content="# Extra")]
            ),
        ),
        patch.object(
            service,
            "_start_event_service",
            new_callable=AsyncMock,
            side_effect=capture_start,
        ),
    ):
        await service.start_conversation(request)

    stored = captured["stored"]
    agent = captured["agent"]
    assert agent.agent_context is not None
    suffix = agent.agent_context.system_message_suffix
    assert suffix == f"PROFILE_BASELINE\n\n{_RUNTIME_SERVICES}"
    assert [tool.name for tool in agent.tools] == ["canvas_ui_client"]
    assert agent.llm.model == "gpt-4o"
    assert agent.allowed_tool_types == frozenset({"FinishTool", "InvokeSkillTool"})
    assert agent.agent_context.allowed_skill_names == frozenset({"task-understanding"})
    assert [skill.name for skill in agent.agent_context.skills] == [
        "task-understanding"
    ]
    assert stored.agent_launch_additions is None
    assert stored.client_tools == [_CANVAS_UI]
    assert stored.tool_module_qualnames == {}
    assert (stored.launched_agent_profile is not None) is profile_launch

    restored_agent = type(agent).model_validate(agent.model_dump(mode="json"))
    assert restored_agent.agent_context is not None
    restored_suffix = restored_agent.agent_context.system_message_suffix
    assert restored_suffix is not None
    assert restored_suffix.count("<RUNTIME_SERVICES>") == 1
    assert [tool.name for tool in restored_agent.tools] == ["canvas_ui_client"]
    assert restored_agent.allowed_tool_types == frozenset(
        {"FinishTool", "InvokeSkillTool"}
    )
    assert restored_agent.agent_context.allowed_skill_names == frozenset(
        {"task-understanding"}
    )
    restored = StoredConversation.model_validate(stored.model_dump(mode="json"))
    assert restored.client_tools == [_CANVAS_UI]


def _skill(name: str, content: str | None = None) -> Skill:
    return Skill(name=name, content=content or f"# {name}")


def _agent_with(skills: list[Skill], disabled: list[str] | None = None) -> Agent:
    return Agent(
        llm=LLM(model="gpt-4o", usage_id="llm"),
        tools=[],
        agent_context=AgentContext(skills=skills, disabled_skills=disabled or []),
    )


def _launched_skills(agent: Agent, skills: list[Skill]) -> dict[str, str]:
    launched = finalize(
        agent, LaunchRuntime(), additions=AgentLaunchAdditions(skills=skills)
    ).agent
    assert launched.agent_context is not None
    return {skill.name: skill.content for skill in launched.agent_context.skills}


class TestLaunchSkills:
    def test_adds_skills_the_resolved_agent_lacks(self):
        skills = _launched_skills(_agent_with([_skill("github")]), [_skill("docker")])
        assert sorted(skills) == ["docker", "github"]

    def test_the_resolved_agent_wins_a_name_collision(self):
        skills = _launched_skills(
            _agent_with([_skill("github")]), [_skill("github", "# addition")]
        )
        assert skills == {"github": "# github"}

    def test_the_profile_deny_list_still_wins(self):
        skills = _launched_skills(
            _agent_with([], disabled=["docker"]),
            [_skill("docker"), _skill("code-review")],
        )
        assert sorted(skills) == ["code-review"]

    def test_repeated_additions_keep_the_first_skill(self):
        launched = finalize(
            _agent_with([]),
            LaunchRuntime(),
            additions=AgentLaunchAdditions(
                skills=[_skill("docker"), _skill("docker", "duplicate")]
            ),
        ).agent

        restored = Agent.model_validate(launched.model_dump(mode="json"))
        assert restored.agent_context is not None
        assert [(s.name, s.content) for s in restored.agent_context.skills] == [
            ("docker", "# docker")
        ]

    def test_no_additions_leaves_the_skills_untouched(self):
        assert sorted(_launched_skills(_agent_with([_skill("github")]), [])) == [
            "github"
        ]

    def test_an_agent_without_a_context_still_receives_them(self):
        agent = Agent(llm=LLM(model="gpt-4o", usage_id="llm"), tools=[])
        assert sorted(_launched_skills(agent, [_skill("docker")])) == ["docker"]

    def test_the_field_defaults_to_none(self):
        assert AgentLaunchAdditions().skills is None
        assert AgentLaunchAdditions().allowed_tool_types is None
        assert AgentLaunchAdditions().allowed_skill_names is None

    def test_unused_skills_are_omitted_from_existing_launch_payloads(self):
        additions = AgentLaunchAdditions(system_message_suffix_append=_RUNTIME_SERVICES)

        assert "skills" not in additions.model_dump(mode="json")
        assert "skills" not in additions.model_dump()
        assert "allowed_tool_types" not in additions.model_dump(mode="json")
        assert "allowed_tool_types" not in additions.model_dump()
        assert "allowed_skill_names" not in additions.model_dump(mode="json")
        assert "allowed_skill_names" not in additions.model_dump()


def test_tool_allowlist_rejects_agents_that_manage_their_own_tools():
    agent = ACPAgent(acp_command=["echo", "test"])

    with pytest.raises(AgentLaunchError, match="Tool type allowlists are unsupported"):
        finalize(
            agent,
            LaunchRuntime(),
            additions=AgentLaunchAdditions(allowed_tool_types=["FinishTool"]),
        )
    with pytest.raises(AgentLaunchError, match="Skill name allowlists are unsupported"):
        finalize(
            agent,
            LaunchRuntime(),
            additions=AgentLaunchAdditions(allowed_skill_names=["task-understanding"]),
        )
