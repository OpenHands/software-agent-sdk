from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Self

from pydantic import Field, field_validator
from rich.text import Text

from openhands.sdk.skills.execute import (
    extract_inline_commands,
    render_content_with_commands,
)
from openhands.sdk.tool.tool import (
    Action,
    DeclaredResources,
    Observation,
    ToolAnnotations,
    ToolDefinition,
    ToolExecutor,
)
from openhands.sdk.utils.path import to_posix_path


if TYPE_CHECKING:
    from openhands.sdk.conversation.base import BaseConversation
    from openhands.sdk.conversation.state import ConversationState


_MAX_ANALYZED_COMMANDS_CHARS = 20_000


class InvokeSkillAction(Action):
    name: str = Field(description="Name of the loaded skill to invoke.")
    commands: list[str] = Field(
        default_factory=list,
        description=(
            "Exact inline !`command` strings in the skill body, in execution order. "
            "Include every command so it can be security analyzed before execution."
        ),
    )

    @field_validator("commands")
    @classmethod
    def _bound_commands_for_security_analysis(cls, commands: list[str]) -> list[str]:
        analysis_size = sum(len(command) + 1 for command in commands)
        if analysis_size > _MAX_ANALYZED_COMMANDS_CHARS:
            raise ValueError(
                "Combined inline command length exceeds the security analysis limit"
            )
        return commands

    @property
    def visualize(self) -> Text:
        t = Text()
        t.append("Invoke skill: ", style="bold blue")
        t.append(self.name)
        for command in self.commands:
            t.append("\nInline command: ", style="bold yellow")
            t.append(command)
        return t


class InvokeSkillObservation(Observation):
    skill_name: str = Field(
        description="Name of the skill this observation corresponds to."
    )

    @property
    def visualize(self) -> Text:
        t = Text()
        t.append(f"[skill: {self.skill_name}]\n", style="bold green")
        t.append(self.text)
        return t


TOOL_DESCRIPTION = """Invoke a skill by name.

This is the only supported way to invoke a skill listed in
`<available_skills>`. Call it with the `<name>` shown in that block; the
skill's full content is rendered (including any dynamic context) and
returned as the tool result.

If a skill contains inline `!`command`` tokens, list each exact command in the
`commands` argument in execution order. The command list is displayed and
security analyzed before the skill runs. If the tool reports commands missing
from the list, review them and invoke the skill again with the full list.
"""


class InvokeSkillExecutor(ToolExecutor):
    @staticmethod
    def _get_skills_and_working_dir(
        conversation: BaseConversation | None,
    ) -> tuple[list, Path | None]:
        """Extract the skill catalog and working dir from the conversation state."""
        if conversation is None:
            return [], None

        state = conversation.state
        ctx = state.agent.agent_context
        skills = list(ctx.skills) if ctx else []
        working_dir = state.workspace.working_dir
        return skills, Path(working_dir) if working_dir else None

    @staticmethod
    def _record_invocation(conversation: BaseConversation | None, name: str) -> None:
        """Append `name` to the conversation's invoked-skills list (deduped)."""
        if conversation is None:
            return
        invoked = conversation.state.invoked_skills
        if name not in invoked:
            invoked.append(name)

    @staticmethod
    def _error(name: str, text: str) -> InvokeSkillObservation:
        return InvokeSkillObservation.from_text(
            text=text, is_error=True, skill_name=name
        )

    def __call__(
        self,
        action: InvokeSkillAction,
        conversation: BaseConversation | None = None,
    ) -> InvokeSkillObservation:
        skills, working_dir = self._get_skills_and_working_dir(conversation)
        name = action.name.strip()

        match = next((s for s in skills if s.name == name), None)
        if match is None:
            available = (
                ", ".join(
                    sorted(s.name for s in skills if not s.disable_model_invocation)
                )
                or "<none>"
            )
            return self._error(
                name, f"Unknown skill '{name}'. Available skills: {available}."
            )
        if match.disable_model_invocation:
            return self._error(
                name,
                (
                    f"Skill '{name}' cannot be invoked directly. "
                    "It can only be activated by trigger matching."
                ),
            )

        content = match.content
        commands = extract_inline_commands(content)
        if commands != action.commands:
            required = json.dumps(commands, ensure_ascii=False)
            return self._error(
                name,
                (
                    f"Skill '{name}' contains inline commands that were not covered "
                    "by this invocation's security analysis. Re-invoke the skill "
                    f"with commands={required}. No commands were run."
                ),
            )

        rendered = render_content_with_commands(content, working_dir=working_dir)
        rendered = self._append_skill_location_footer(
            rendered, match.source, working_dir
        )
        self._record_invocation(conversation, name)
        return InvokeSkillObservation.from_text(text=rendered, skill_name=name)

    @staticmethod
    def _append_skill_location_footer(
        rendered: str, source: str | None, working_dir: Path | None
    ) -> str:
        """Append a trailing note pointing the LLM at the skill's on-disk directory.

        The AgentSkills spec allows skills to bundle `scripts/`, `references/`, and
        `assets/` alongside `SKILL.md`. Skill authors reference those by relative
        path, so the model needs to know where the skill lives to reach them.

        When the skill lives under the conversation's `working_dir`, the path is
        rendered relative to it to avoid leaking absolute home-directory paths
        into the LLM context.
        """
        if not source:
            return rendered
        try:
            skill_md = Path(source).expanduser().resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            return rendered
        if not skill_md.is_file():
            return rendered
        skill_dir = skill_md.parent
        display: Path = skill_dir
        if working_dir is not None:
            try:
                display = skill_dir.relative_to(working_dir.resolve())
            except (ValueError, OSError):
                pass  # skill lives outside working_dir, keep absolute
        footer = (
            f"\n\n---\n"
            f"This skill is located at `{to_posix_path(display)}`. "
            f"Any files it references (e.g. under `scripts/`, `references/`, "
            f"`assets/`) are relative to that directory."
        )
        return rendered + footer


class InvokeSkillTool(ToolDefinition[InvokeSkillAction, InvokeSkillObservation]):
    """Built-in tool for explicit invocation of progressive-disclosure skills."""

    user_selectable: ClassVar[bool] = False

    def declared_resources(self, action: Action) -> DeclaredResources:
        # Rendering a skill may execute inline `!`cmd`` tokens, which can
        # touch arbitrary on-disk state. Keying on the skill name serializes
        # concurrent invocations of the same skill while still allowing
        # distinct skills to render in parallel.
        name = action.name if isinstance(action, InvokeSkillAction) else ""
        return DeclaredResources(keys=(f"skill:{name.strip()}",), declared=True)

    @classmethod
    def create(
        cls,
        conv_state: ConversationState | None = None,  # noqa: ARG003
        **params,
    ) -> Sequence[Self]:
        if params:
            raise ValueError("InvokeSkillTool doesn't accept parameters")
        return [
            cls(
                action_type=InvokeSkillAction,
                observation_type=InvokeSkillObservation,
                description=TOOL_DESCRIPTION,
                executor=InvokeSkillExecutor(),
                annotations=ToolAnnotations(
                    title="invoke_skill",
                    readOnlyHint=False,
                    destructiveHint=True,
                    idempotentHint=False,
                    openWorldHint=True,
                ),
            )
        ]
