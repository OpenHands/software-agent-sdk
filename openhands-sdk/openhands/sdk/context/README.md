---
title: Context
description: Skills and knowledge that agents can rely on during conversations. Provides repository context and structured knowledge.
---

# Context

Context provides skills and knowledge the agent can rely on during a conversation.

## Key Components

- **AgentContext**: Composes skills and runtime context; pass to Agent to condition behavior
- **Skill**: Embeds structured knowledge with different trigger types:
  - **trigger=None**: Activates for all conversations (repository-wide context)
  - **KeywordTrigger**: Activates when specific keywords appear in user messages
  - **TaskTrigger**: Activates based on task-specific conditions

## Quick Example

```python
from openhands.sdk.context import AgentContext, KeywordTrigger, Skill

agent_context = AgentContext(
    skills=[
        Skill(
            name="repo-guidelines",
            content="Repository-wide coding standards and best practices.",
            source="AGENTS.md",
            trigger=None,  # Always-active skill
        ),
        Skill(
            name="flarglebargle",
            content="If the user says flarglebargle, compliment them.",
            source="flarglebargle.md",
            trigger=KeywordTrigger(keywords=["flarglebargle"]),
        ),
    ],
    # current_datetime defaults to datetime.now() for time awareness
)
```

## Project skills

Repository skills use the AgentSkills format at
.agents/skills/{skill-name}/SKILL.md. Each SKILL.md has frontmatter with a
matching name and a short description, followed by the skill instructions.
load_project_skills(work_dir) discovers these skills in the workspace and Git
repository root; the workspace's copy takes precedence when names conflict.

Project skills are loaded lazily by LocalConversation when it first sends or
runs a message. OpenHands profile resolution enables this behavior. Standalone
SDK callers opt in on the agent context:

    from openhands.sdk.context import AgentContext

    agent_context = AgentContext(load_project_skills=True)

Skill descriptions are then advertised in the system prompt's available-skills
block. The agent loads full instructions through the invoke_skill tool. A task
prompt can name a relevant skill to make
the intended guidance explicit, for example:

> Use the implementation skill while fixing the parser bug, and verify the
> behavior against the repository's acceptance criteria.

The skill supplies context, not a mandatory workflow. The task and repository
instructions remain authoritative, and the agent chooses which guidance and
validation apply.
