from openhands.sdk import LLM, Agent, Tool
from openhands.sdk.agent import ACPAgent
from openhands.sdk.utils.git_identity import (
    GitIdentity,
    apply_git_identity,
    identity_from_agent,
    inherit_git_identity,
)


IDENTITY = GitIdentity(name="Launch name", email="launch@example.test")


def _agent(*tools: Tool) -> Agent:
    return Agent(
        llm=LLM(model="gpt-4o", api_key="k", usage_id="t"),
        tools=list(tools),
    )


def test_applying_an_identity_sets_the_terminal_environment() -> None:
    agent = apply_git_identity(_agent(Tool(name="TerminalTool")), IDENTITY)

    assert agent.tools[0].params["env"] == {
        "GIT_AUTHOR_NAME": "Launch name",
        "GIT_COMMITTER_NAME": "Launch name",
        "GIT_AUTHOR_EMAIL": "launch@example.test",
        "GIT_COMMITTER_EMAIL": "launch@example.test",
    }


def test_a_profile_identity_wins_as_a_unit() -> None:
    profile_env = {"GIT_AUTHOR_NAME": "Profile author", "EDITOR": "vi"}
    agent = apply_git_identity(
        _agent(Tool(name="terminal", params={"env": profile_env})), IDENTITY
    )

    assert agent.tools[0].params["env"] == profile_env


def test_identity_from_agent_reads_a_profile_terminal_environment() -> None:
    agent = _agent(
        Tool(
            name="terminal",
            params={"env": {"GIT_AUTHOR_EMAIL": "profile@example.test"}},
        )
    )

    assert identity_from_agent(agent) == GitIdentity(email="profile@example.test")


def test_a_sub_agent_inherits_the_parent_terminal_identity() -> None:
    parent = apply_git_identity(_agent(Tool(name="terminal")), IDENTITY)
    sub_agent = inherit_git_identity(parent, _agent(Tool(name="terminal")))

    assert sub_agent.tools[0].params["env"] == IDENTITY.as_env()


def test_an_acp_sub_agent_inherits_the_identity_field() -> None:
    parent = apply_git_identity(ACPAgent(acp_command=["true"]), IDENTITY)

    sub_agent = inherit_git_identity(parent, ACPAgent(acp_command=["true"]))

    assert sub_agent.git_identity == IDENTITY


def test_a_regular_sub_agent_inherits_an_acp_parent_identity() -> None:
    parent = apply_git_identity(ACPAgent(acp_command=["true"]), IDENTITY)

    sub_agent = inherit_git_identity(parent, _agent(Tool(name="terminal")))

    assert sub_agent.tools[0].params["env"] == IDENTITY.as_env()
