"""Activation snapshots through real tools, compaction, and branch operations."""

import json
from contextlib import closing
from pathlib import Path

import pytest

from openhands.sdk import Agent, AgentContext, LocalConversation, Tool
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.event import MessageEvent, ObservationEvent
from openhands.sdk.event.conversation_state import ConversationStateUpdateEvent
from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.skills import KeywordTrigger, PathTrigger, Skill
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool.builtins.invoke_skill import (
    InvokeSkillAction,
    InvokeSkillExecutor,
    InvokeSkillObservation,
)
from openhands.tools.file_editor import FileEditorTool


def _text(text: str) -> Message:
    return Message(role="assistant", content=[TextContent(text=text)])


def _call(name: str, arguments: dict, call_id: str) -> Message:
    return Message(
        role="assistant",
        content=[],
        tool_calls=[
            MessageToolCall(
                id=call_id,
                name=name,
                arguments=json.dumps(arguments),
                origin="completion",
            )
        ],
    )


def _work_messages(path: Path, suffix: str) -> list[Message | Exception]:
    return [
        _call(
            "str_replace_editor",
            {"command": "view", "path": str(path)},
            f"read-{suffix}",
        ),
        _call("invoke_skill", {"name": "checklist"}, f"invoke-{suffix}"),
        _text("Work complete"),
    ]


def _conversation(tmp_path: Path) -> tuple[LocalConversation, str]:
    path = tmp_path / "src" / "pkg" / "module.py"
    path.parent.mkdir(parents=True)
    path.write_text("PUBLIC_VALUE = 7\n")
    llm = TestLLM.from_messages([_text("Ready"), *_work_messages(path, "first")])
    skills = [
        Skill(
            name="keyword",
            content="KEYWORD_GUIDANCE: use explicit names.",
            trigger=KeywordTrigger(keywords=["redis"]),
        ),
        Skill(
            name="path",
            content="PATH_GUIDANCE: preserve the public value.",
            trigger=PathTrigger(paths=["src/**/*.py"]),
        ),
        Skill(name="checklist", content="INVOKED_GUIDANCE: report exact paths."),
    ]
    conversation = LocalConversation(
        agent=Agent(
            llm=llm,
            tools=[Tool(name=FileEditorTool.name)],
            include_default_tools=["InvokeSkillTool", "FinishTool"],
            agent_context=AgentContext(
                skills=skills, load_project_skills=False, load_memory=False
            ),
            condenser=LLMSummarizingCondenser(
                llm=TestLLM.from_messages(
                    [_text("Summary: earlier work was completed.")],
                    usage_id="summary",
                ),
                max_size=16,
                keep_first=4,
            ),
        ),
        workspace=tmp_path,
        persistence_dir=tmp_path / "state",
        visualizer=None,
    )
    conversation.send_message("Initialize")
    conversation.run()
    for index in range(4):
        conversation.send_message(f"Earlier discussion {index}")
    cut = conversation.state.active_branch()[-1].id
    conversation.send_message("Apply redis conventions and inspect the file")
    conversation.run()
    assert _snapshot(conversation) == (["keyword"], ["path"], ["checklist"])
    return conversation, cut


def _snapshot(conversation: LocalConversation) -> tuple[list[str], ...]:
    state = conversation.state
    return (
        state.activated_knowledge_skills,
        state.activated_path_rules,
        state.invoked_skills,
    )


def test_compaction_rearms_forgotten_content_and_real_tools(tmp_path):
    conversation, _ = _conversation(tmp_path)
    with closing(conversation):
        for index in range(8):
            conversation.send_message(f"Recent discussion {index}")
        carriers = {
            event.id
            for event in conversation.state.view.events
            if isinstance(event, MessageEvent)
            and event.activated_skills
            or isinstance(event, ObservationEvent)
            and (
                event.extended_content
                or isinstance(event.observation, InvokeSkillObservation)
            )
        }
        conversation.condense()
        # Check snapshots before reading the view: appending the condensation
        # must reconcile them before a subsequent trigger can see stale state.
        assert _snapshot(conversation) == ([], [], [])
        assert not carriers.intersection(
            event.id for event in conversation.state.view.events
        )
        conversation.send_message("Apply redis conventions again")
        conversation.switch_llm(
            TestLLM.from_messages(
                _work_messages(tmp_path / "src" / "pkg" / "module.py", "again")
            )
        )
        conversation.run()
        assert _snapshot(conversation) == (["keyword"], ["path"], ["checklist"])
        observations = [
            event
            for event in conversation.state.view.events
            if isinstance(event, ObservationEvent)
        ]
        read = next(
            event for event in observations if event.tool_call_id == "read-again"
        )
        assert read.activated_path_rules == ["path"]
        assert any("PATH_GUIDANCE" in content.text for content in read.extended_content)


@pytest.mark.parametrize("sliced", [False, True])
def test_fork_activation_snapshots_follow_the_copied_branch(tmp_path, sliced):
    conversation, cut = _conversation(tmp_path)
    with closing(conversation):
        with closing(conversation.fork(from_event_id=cut if sliced else None)) as child:
            expected = (
                ([], [], []) if sliced else (["keyword"], ["path"], ["checklist"])
            )
            assert _snapshot(child) == expected
            child.send_message("redis follow-up")
            message = next(
                event
                for event in reversed(child.state.active_branch())
                if isinstance(event, MessageEvent) and event.source == "user"
            )
            assert message.activated_skills == (["keyword"] if sliced else [])
        assert _snapshot(conversation) == (["keyword"], ["path"], ["checklist"])


def test_fork_between_activations_keeps_earlier_and_drops_later_skills(tmp_path):
    skills = [
        Skill(
            name="python-guide",
            content="PYTHON_GUIDANCE: prefer explicit types.",
            trigger=KeywordTrigger(keywords=["python"]),
        ),
        Skill(
            name="sql-guide",
            content="SQL_GUIDANCE: parameterize every query.",
            trigger=KeywordTrigger(keywords=["sql"]),
        ),
    ]
    with closing(
        LocalConversation(
            agent=Agent(
                llm=TestLLM.from_messages([]),
                tools=[],
                include_default_tools=[],
                agent_context=AgentContext(
                    skills=skills, load_project_skills=False, load_memory=False
                ),
            ),
            workspace=tmp_path,
            persistence_dir=tmp_path / "state",
            visualizer=None,
        )
    ) as source:
        source.send_message("Use python for the parser")
        assert source.state.activated_knowledge_skills == ["python-guide"]
        between_event_id = source.state.active_branch()[-1].id

        source.send_message("Write the sql migration")
        assert source.state.activated_knowledge_skills == ["python-guide", "sql-guide"]

        with closing(source.fork(from_event_id=between_event_id)) as child:
            assert child.state.activated_knowledge_skills == ["python-guide"]
            child.send_message("Review both python and sql changes")
            message = next(
                event
                for event in reversed(child.state.active_branch())
                if isinstance(event, MessageEvent) and event.source == "user"
            )
            assert message.activated_skills == ["sql-guide"]
            extended_text = "\n".join(
                content.text
                for content in message.extended_content
                if isinstance(content, TextContent)
            )
            assert "SQL_GUIDANCE" in extended_text
            assert "PYTHON_GUIDANCE" not in extended_text
            assert child.state.activated_knowledge_skills == [
                "python-guide",
                "sql-guide",
            ]

        assert source.state.activated_knowledge_skills == ["python-guide", "sql-guide"]


def test_navigation_removes_abandoned_activations_and_can_restore_them(tmp_path):
    conversation, cut = _conversation(tmp_path)
    with closing(conversation):
        leaf = conversation.state.active_branch()[-1].id
        conversation.navigate_to(cut)
        assert _snapshot(conversation) == ([], [], [])
        conversation.send_message("redis on a different branch")
        assert _snapshot(conversation) == (["keyword"], [], [])
        conversation.navigate_to(leaf)
        assert _snapshot(conversation) == (["keyword"], ["path"], ["checklist"])
        conversation.navigate_to(None)
        assert _snapshot(conversation) == ([], [], [])


@pytest.mark.parametrize("legacy", [False, True])
def test_cold_load_reconstructs_snapshots_without_rendering_rules(tmp_path, legacy):
    conversation, _ = _conversation(tmp_path)
    conversation_id = conversation.id
    assert conversation.state.persistence_dir is not None
    state_dir = Path(conversation.state.persistence_dir)
    conversation.close()
    if legacy:
        for path in (state_dir / "events").glob("*.json"):
            event = json.loads(path.read_text())
            if event.get("kind") == "ObservationEvent":
                event.pop("activated_path_rules", None)
                path.write_text(json.dumps(event))
    with closing(
        LocalConversation(
            agent=None,
            conversation_id=conversation_id,
            workspace=tmp_path,
            persistence_dir=tmp_path / "state",
            visualizer=None,
        )
    ) as loaded:
        assert _snapshot(loaded) == (
            ["keyword"],
            [] if legacy else ["path"],
            ["checklist"],
        )
        observation = next(
            event
            for event in loaded.state.view.events
            if isinstance(event, ObservationEvent)
            and event.tool_call_id == "read-first"
        )
        assert any(
            "PATH_GUIDANCE" in content.text for content in observation.extended_content
        )


def test_failed_skill_invocation_is_not_reported_as_visible_content(tmp_path):
    conversation, _ = _conversation(tmp_path)
    with closing(conversation):
        conversation.switch_llm(
            TestLLM.from_messages(
                [_call("invoke_skill", {"name": "missing"}, "missing"), _text("Done")]
            )
        )
        conversation.send_message("Try an unknown skill")
        conversation.run()
        assert conversation.state.invoked_skills == ["checklist"]


def test_rebuilding_does_not_rerender_or_rematch_a_changed_skill_catalog(tmp_path):
    conversation, _ = _conversation(tmp_path)
    with closing(conversation):
        assert conversation.agent.agent_context is not None
        conversation.agent.agent_context.skills.append(
            Skill(
                name="new-rule",
                content="This rule was never injected.",
                trigger=PathTrigger(paths=["src/**/*.py"]),
            )
        )
        with conversation.state:
            conversation.state.rebuild_view()
        assert conversation.state.activated_path_rules == ["path"]


def test_direct_invocation_from_activation_callback_is_not_overwritten(tmp_path):
    invocations = []

    def on_event(event):
        if (
            isinstance(event, ConversationStateUpdateEvent)
            and event.key == "activated_knowledge_skills"
        ):
            observation = InvokeSkillExecutor()(
                InvokeSkillAction(name="checklist"), conversation
            )
            assert not observation.is_error
            invocations.append(observation.skill_name)

    with closing(
        LocalConversation(
            agent=Agent(
                llm=TestLLM.from_messages([]),
                tools=[],
                include_default_tools=[],
                agent_context=AgentContext(
                    skills=[
                        Skill(
                            name="keyword",
                            content="Keyword instructions.",
                            trigger=KeywordTrigger(keywords=["redis"]),
                        ),
                        Skill(name="checklist", content="Checklist instructions."),
                    ],
                    load_project_skills=False,
                    load_memory=False,
                ),
            ),
            workspace=tmp_path,
            persistence_dir=tmp_path / "state",
            visualizer=None,
        )
    ) as conversation:
        conversation.state.set_on_state_change(on_event)
        conversation.send_message("redis conventions")
        assert invocations == ["checklist"]
        assert conversation.state.invoked_skills == ["checklist"]


def test_navigation_from_activation_callback_cannot_restore_stale_snapshots(tmp_path):
    conversation, cut = _conversation(tmp_path)
    navigated = []

    def on_event(event):
        if (
            isinstance(event, ConversationStateUpdateEvent)
            and event.key == "activated_knowledge_skills"
            and "late-keyword" in event.value
        ):
            conversation.navigate_to(cut)
            navigated.append(cut)

    with closing(conversation):
        assert conversation.agent.agent_context is not None
        conversation.agent.agent_context.skills.append(
            Skill(
                name="late-keyword",
                content="Later keyword instructions.",
                trigger=KeywordTrigger(keywords=["later-guidance"]),
            )
        )
        conversation.state.set_on_state_change(on_event)
        conversation.send_message("later-guidance")
        assert navigated == [cut]
        assert _snapshot(conversation) == ([], [], [])
