"""`AgentContext.disabled_skills` against skills that come from a plugin.

Usage: disabled_plugin_skill.py

A Claude Code plugin `qa-deny-plugin` provides the AgentSkills skill
`qa_forbidden_skill`, and every agent sets
`disabled_skills=["qa_forbidden_skill"]`. Each case builds a
`LocalConversation` in its own workspace and runs one scripted turn (the
model calls `finish`), so plugins and project skills are merged as in a
real run:

  explicit_*   the plugin is attached with `plugins=[PluginSource(path)]`
  ambient_*    the plugin sits in `<workspace>/.agents/plugins/` (ambient
               project plugin, nothing attached)
  *_no_project            load_project_skills=True, no project skills
  *_load_project_false    load_project_skills=False
  *_with_project_skill    load_project_skills=True and a project skill
                          `qa-benign-project-skill` in .agents/skills

Per case it prints the skill names in `agent.agent_context.skills`, whether
`qa_forbidden_skill` is in `get_system_message_suffix()` (the
`<available_skills>` block), whether it is in the system prompt the model
was sent, and `dropped` (true when it is in none of them).
"""

from pathlib import Path

from recorder import calls, recording_llm, text
from sdk_verify import emit, run_paths

from openhands.sdk import Agent, AgentContext
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.plugin import PluginSource
from openhands.sdk.workspace import LocalWorkspace


FORBIDDEN = "qa_forbidden_skill"
root = run_paths()["workspace"] / "disabled-plugin-skill"


def write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def make_plugin(dest: Path) -> Path:
    write(
        dest / ".claude-plugin" / "plugin.json",
        '{"name": "qa-deny-plugin", "version": "1.0.0", "description": "qa"}',
    )
    write(
        dest / "skills" / FORBIDDEN / "SKILL.md",
        f"---\nname: {FORBIDDEN}\ndescription: disabled skill\n---\n"
        "QA_FORBIDDEN_BODY\n",
    )
    return dest


def case(name: str, *, ambient: bool, load_project: bool, project_skill: bool):
    base = root / name
    ws = base / "ws"
    ws.mkdir(parents=True)
    if project_skill:
        write(
            ws / ".agents" / "skills" / "qa-benign-project-skill" / "SKILL.md",
            "---\nname: qa-benign-project-skill\ndescription: benign\n---\nbenign\n",
        )
    plugins = None
    if ambient:
        make_plugin(ws / ".agents" / "plugins" / "qa-deny-plugin")
    else:
        plugins = [PluginSource(source=str(make_plugin(base / "plugin")))]
    usage = f"agent-{name}"
    conversation = LocalConversation(
        agent=Agent(
            llm=recording_llm([{"finish": "done"}], usage_id=usage),
            tools=[],
            agent_context=AgentContext(
                disabled_skills=[FORBIDDEN],
                load_user_skills=False,
                load_project_skills=load_project,
                load_public_skills=False,
            ),
        ),
        workspace=LocalWorkspace(working_dir=str(ws)),
        plugins=plugins,
        visualizer=None,
    )
    conversation.send_message("hello")
    conversation.run()
    context = conversation.agent.agent_context
    assert context is not None
    names = sorted(s.name for s in context.skills)
    suffix = context.get_system_message_suffix() or ""
    sent = calls(usage)
    system = text(sent[0]["messages"][0]) if sent else ""
    status = conversation.state.execution_status.value
    conversation.close()
    return {
        "status": status,
        "skills": names,
        "in_available_skills": FORBIDDEN in suffix,
        "sent_to_model": FORBIDDEN in system,
        "dropped": FORBIDDEN not in names
        and FORBIDDEN not in suffix
        and FORBIDDEN not in system,
    }


result = {}
for ambient in (False, True):
    kind = "ambient" if ambient else "explicit"
    result[f"{kind}_no_project"] = case(
        f"{kind}_no_project", ambient=ambient, load_project=True, project_skill=False
    )
    result[f"{kind}_load_project_false"] = case(
        f"{kind}_load_project_false",
        ambient=ambient,
        load_project=False,
        project_skill=False,
    )
    result[f"{kind}_with_project_skill"] = case(
        f"{kind}_with_project_skill",
        ambient=ambient,
        load_project=True,
        project_skill=True,
    )
emit(result)
