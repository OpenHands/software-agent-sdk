from pathlib import Path

import pytest
from pydantic import ValidationError

from openhands.sdk.context.condenser import (
    LLMSummarizingCondenser,
    NoOpCondenser,
)
from openhands.sdk.hooks.config import HookConfig
from openhands.sdk.mcp.config import MCPServer, dump_mcp_config
from openhands.sdk.subagent.schema import (
    AgentDefinition,
    AgentDefinitionError,
    SubAgentCondenserSettings,
    _extract_examples,
)


class TestAgentDefinition:
    """Tests for AgentDefinition loading."""

    def test_load_agent_basic(self, tmp_path: Path):
        """Test loading a basic agent definition."""
        agent_md = tmp_path / "test-agent.md"
        agent_md.write_text(
            """---
name: test-agent
description: A test agent
model: gpt-4
tools:
  - Read
  - Write
---

You are a test agent.
"""
        )

        agent = AgentDefinition.load(agent_md)

        assert agent.name == "test-agent"
        assert agent.description == "A test agent"
        assert agent.model == "gpt-4"
        assert agent.tools == ["Read", "Write"]
        assert agent.system_prompt == "You are a test agent."

    def test_load_agent_with_examples(self, tmp_path: Path):
        """Test loading agent with when_to_use examples."""
        agent_md = tmp_path / "helper.md"
        agent_md.write_text(
            """---
name: helper
description: A helper. <example>When user needs help</example>
---

Help the user.
"""
        )

        agent = AgentDefinition.load(agent_md)
        assert len(agent.when_to_use_examples) == 1
        assert "When user needs help" in agent.when_to_use_examples[0]

    def test_load_agent_with_color(self, tmp_path: Path):
        """Test loading agent with color."""
        agent_md = tmp_path / "colored.md"
        agent_md.write_text(
            """---
name: colored
color: blue
---

Content.
"""
        )

        agent = AgentDefinition.load(agent_md)
        assert agent.color == "blue"

    def test_load_agent_with_tools_as_string(self, tmp_path: Path):
        """Test loading agent with tools as single string."""
        agent_md = tmp_path / "single-tool.md"
        agent_md.write_text(
            """---
name: single-tool
tools: Read
---

Content.
"""
        )

        agent = AgentDefinition.load(agent_md)
        assert agent.tools == ["Read"]

    def test_load_agent_defaults(self, tmp_path: Path):
        """Test agent defaults when fields not provided."""
        agent_md = tmp_path / "minimal.md"
        agent_md.write_text(
            """---
---

Just content.
"""
        )

        agent = AgentDefinition.load(agent_md)
        assert agent.name == "minimal"  # From filename
        assert agent.model == "inherit"
        assert agent.tools == []

    def test_load_agent_with_max_iteration_per_run(self, tmp_path: Path):
        """Test loading agent with max_iteration_per_run."""
        agent_md = tmp_path / "limited.md"
        agent_md.write_text(
            """---
name: limited
max_iteration_per_run: 10
---

Content.
"""
        )

        agent = AgentDefinition.load(agent_md)
        assert agent.max_iteration_per_run == 10

    def test_load_agent_without_max_iteration_per_run(self, tmp_path: Path):
        """Test that max_iteration_per_run defaults to None when omitted."""
        agent_md = tmp_path / "default.md"
        agent_md.write_text(
            """---
name: default-iter
---

Content.
"""
        )

        agent = AgentDefinition.load(agent_md)
        assert agent.max_iteration_per_run is None

    def test_load_boolean_max_iteration_per_run_is_not_one(self, tmp_path: Path):
        agent_md = tmp_path / "a.md"
        agent_md.write_text("---\nmax_iteration_per_run: yes\n---\n\nPrompt.\n")

        assert AgentDefinition.load(agent_md).max_iteration_per_run is None

    @pytest.mark.parametrize(
        ("field", "frontmatter"),
        [
            pytest.param(
                "max_iteration_per_run",
                "max_iteration_per_run: 5",
                id="max_iteration_per_run",
            ),
            pytest.param("skills", "skills: my-skill", id="skills"),
            pytest.param(
                "profile_store_dir",
                "profile_store_dir: /some/path",
                id="profile_store_dir",
            ),
            pytest.param(
                "mcp_config",
                "mcp_config:\n"
                "  fetch:\n"
                "    command: uvx\n"
                "    args:\n"
                "      - mcp-server-fetch",
                id="mcp_config",
            ),
            pytest.param(
                "permission_mode",
                "permission_mode: never_confirm",
                id="permission_mode",
            ),
        ],
    )
    def test_known_field_not_in_metadata(
        self, tmp_path: Path, field: str, frontmatter: str
    ):
        agent_md = tmp_path / "meta-check.md"
        agent_md.write_text(
            f"---\nname: meta-check\n{frontmatter}\ncustom_field: value\n---\n"
            "\nContent.\n"
        )

        agent = AgentDefinition.load(agent_md)
        assert field not in agent.metadata
        assert agent.metadata.get("custom_field") == "value"

    def test_max_iteration_per_run_zero_raises(self):
        """max_iteration_per_run=0 should fail Pydantic validation."""
        with pytest.raises(ValidationError):
            AgentDefinition(name="bad", max_iteration_per_run=0)

    def test_max_iteration_per_run_negative_raises(self):
        """Negative max_iteration_per_run should fail Pydantic validation."""
        with pytest.raises(ValidationError):
            AgentDefinition(name="bad", max_iteration_per_run=-1)

    def test_load_agent_with_metadata(self, tmp_path: Path):
        """Test loading agent with extra metadata."""
        agent_md = tmp_path / "meta.md"
        agent_md.write_text(
            """---
name: meta-agent
custom_field: custom_value
---

Content.
"""
        )

        agent = AgentDefinition.load(agent_md)
        assert agent.metadata.get("custom_field") == "custom_value"

    def test_load_agent_with_hooks(self, tmp_path: Path):
        """Test loading agent with hook configuration."""
        agent_md = tmp_path / "hooked.md"
        agent_md.write_text(
            """---
name: hooked-agent
description: An agent with hooks
hooks:
  pre_tool_use:
    - matcher: "terminal"
      hooks:
        - command: "./scripts/validate.sh"
          timeout: 10
  post_tool_use:
    - matcher: "*"
      hooks:
        - command: "./scripts/log.sh"
---

You are a hooked agent.
"""
        )

        agent = AgentDefinition.load(agent_md)
        assert agent.hooks is not None
        assert isinstance(agent.hooks, HookConfig)
        assert len(agent.hooks.pre_tool_use) == 1
        assert agent.hooks.pre_tool_use[0].matcher == "terminal"
        assert agent.hooks.pre_tool_use[0].hooks[0].command == "./scripts/validate.sh"
        assert agent.hooks.pre_tool_use[0].hooks[0].timeout == 10
        assert len(agent.hooks.post_tool_use) == 1
        assert agent.hooks.post_tool_use[0].matcher == "*"
        # hooks should not appear in metadata
        assert "hooks" not in agent.metadata

    def test_load_agent_hooks_none_when_missing(self, tmp_path: Path):
        """Test that hooks defaults to None when not in frontmatter."""
        agent_md = tmp_path / "no-hooks.md"
        agent_md.write_text(
            """---
name: no-hooks-agent
---

Content.
"""
        )

        agent = AgentDefinition.load(agent_md)
        assert agent.hooks is None

    def test_skills_default_empty(self):
        """Test that skills defaults to empty list."""
        agent = AgentDefinition(name="no-skills")
        assert agent.skills == []

    def test_skills_as_list(self):
        """Test creating AgentDefinition with skill names as list."""
        agent = AgentDefinition(
            name="skilled-agent",
            skills=["code-review", "linting"],
        )
        assert agent.skills == ["code-review", "linting"]

    def test_load_skills_comma_separated(self, tmp_path: Path):
        """Test loading skills from comma-separated frontmatter string."""
        agent_md = tmp_path / "agent.md"
        agent_md.write_text(
            """---
name: skilled-agent
skills: code-review, linting, testing
---

Prompt.
"""
        )
        agent = AgentDefinition.load(agent_md)
        assert agent.skills == ["code-review", "linting", "testing"]

    def test_load_skills_as_yaml_list(self, tmp_path: Path):
        """Test loading skills from YAML list in frontmatter."""
        agent_md = tmp_path / "agent.md"
        agent_md.write_text(
            """---
name: skilled-agent
skills:
  - code-review
  - linting
---

Prompt.
"""
        )
        agent = AgentDefinition.load(agent_md)
        assert agent.skills == ["code-review", "linting"]

    def test_load_skills_single_string(self, tmp_path: Path):
        """Test loading a single skill name from frontmatter string."""
        agent_md = tmp_path / "agent.md"
        agent_md.write_text(
            """---
name: skilled-agent
skills: code-review
---

Prompt.
"""
        )
        agent = AgentDefinition.load(agent_md)
        assert agent.skills == ["code-review"]

    def test_load_skills_default_empty(self, tmp_path: Path):
        """Test that loading from file without skills gives empty list."""
        agent_md = tmp_path / "agent.md"
        agent_md.write_text(
            """---
name: file-agent
---

Prompt.
"""
        )
        agent = AgentDefinition.load(agent_md)
        assert agent.skills == []

    def test_load_agent_with_profile_store_dir(self, tmp_path: Path):
        """Test loading agent with profile_store_dir from frontmatter."""
        agent_md = tmp_path / "profiled.md"
        agent_md.write_text(
            """---
name: profiled
profile_store_dir: /custom/profiles
---

Content.
"""
        )

        agent = AgentDefinition.load(agent_md)
        assert agent.profile_store_dir == "/custom/profiles"

    def test_load_agent_without_profile_store_dir(self, tmp_path: Path):
        """Test that profile_store_dir defaults to None when omitted."""
        agent_md = tmp_path / "default.md"
        agent_md.write_text(
            """---
name: no-profile-dir
---

Content.
"""
        )

        agent = AgentDefinition.load(agent_md)
        assert agent.profile_store_dir is None

    def test_profile_store_dir_default_none(self):
        """Test that profile_store_dir defaults to None on direct construction."""
        agent = AgentDefinition(name="test")
        assert agent.profile_store_dir is None

    def test_mcp_config_default_none(self):
        """Test that mcp_config defaults to None on direct construction."""
        agent = AgentDefinition(name="test")
        assert agent.mcp_config is None

    def test_mcp_config(self):
        """Test creating AgentDefinition with typed MCP servers."""
        servers = {"fetch": MCPServer(command="uvx", args=["mcp-server-fetch"])}
        agent = AgentDefinition(name="mcp-agent", mcp_config=servers)
        assert agent.mcp_config is not None
        assert dump_mcp_config(agent.mcp_config) == {
            "fetch": {"command": "uvx", "args": ["mcp-server-fetch"]}
        }

    def test_load_mcp_config_from_frontmatter(self, tmp_path: Path):
        """Test loading mcp_config from YAML frontmatter."""
        agent_md = tmp_path / "mcp-agent.md"
        agent_md.write_text(
            """---
name: mcp-agent
mcp_config:
  fetch:
    command: uvx
    args:
      - mcp-server-fetch
  filesystem:
    command: npx
    args:
      - -y
      - "@modelcontextprotocol/server-filesystem"
---

You are an agent with MCP tools.
"""
        )

        agent = AgentDefinition.load(agent_md)
        assert agent.mcp_config is not None
        assert "fetch" in agent.mcp_config
        servers = dump_mcp_config(agent.mcp_config)
        assert servers["fetch"]["command"] == "uvx"
        assert servers["fetch"]["args"] == ["mcp-server-fetch"]
        assert "filesystem" in agent.mcp_config

    def test_load_without_mcp_config(self, tmp_path: Path):
        """Test that loading from file without mcp_config gives None."""
        agent_md = tmp_path / "agent.md"
        agent_md.write_text(
            """---
name: no-mcp
---

Prompt.
"""
        )
        agent = AgentDefinition.load(agent_md)
        assert agent.mcp_config is None

    def test_mcp_config_env_vars_preserved_in_env_field(self, tmp_path: Path):
        """Test that ${VAR} references in env values are preserved."""
        agent_md = tmp_path / "agent.md"
        agent_md.write_text(
            """---
name: agent
mcp_config:
  my-server:
    command: npx
    args:
      - mcp-server
    env:
      API_KEY: ${MY_API_KEY}
---

Prompt.
"""
        )
        agent = AgentDefinition.load(agent_md)
        mcp_config = agent.mcp_config
        assert mcp_config is not None
        dumped = dump_mcp_config(mcp_config)
        # Placeholder preserved for runtime expansion with per-conversation secrets
        assert dumped["my-server"]["env"]["API_KEY"] == "${MY_API_KEY}"

    def test_mcp_config_env_vars_preserved_in_command(self, tmp_path: Path):
        """Test that ${VAR} references in command are preserved."""
        agent_md = tmp_path / "agent.md"
        agent_md.write_text(
            """---
name: agent
mcp_config:
  my-server:
    command: ${PLUGIN_ROOT}/bin/server
    args:
      - --config
      - ${PLUGIN_ROOT}/config.json
---

Prompt.
"""
        )
        agent = AgentDefinition.load(agent_md)
        mcp_config = agent.mcp_config
        assert mcp_config is not None
        dumped = dump_mcp_config(mcp_config)
        # Placeholders preserved for runtime expansion
        assert dumped["my-server"]["command"] == "${PLUGIN_ROOT}/bin/server"
        assert dumped["my-server"]["args"] == [
            "--config",
            "${PLUGIN_ROOT}/config.json",
        ]

    def test_mcp_config_env_vars_preserved_in_url_and_headers(self, tmp_path: Path):
        """Test that ${VAR} references in url and headers are preserved."""
        agent_md = tmp_path / "agent.md"
        agent_md.write_text(
            """---
name: agent
mcp_config:
  remote:
    transport: http
    url: ${API_BASE}/mcp
    headers:
      Authorization: Bearer ${AUTH_TOKEN}
---

Prompt.
"""
        )
        agent = AgentDefinition.load(agent_md)
        mcp_config = agent.mcp_config
        assert mcp_config is not None
        dumped = dump_mcp_config(mcp_config)
        # Placeholders preserved for runtime expansion
        assert dumped["remote"]["url"] == "${API_BASE}/mcp"
        assert dumped["remote"]["headers"]["Authorization"] == ("Bearer ${AUTH_TOKEN}")

    def test_mcp_config_placeholders_preserved(self, tmp_path: Path):
        """Test that all ${VAR} placeholders are preserved unchanged."""
        agent_md = tmp_path / "agent.md"
        agent_md.write_text(
            """---
name: agent
mcp_config:
  my-server:
    command: ${SOME_VAR}
---

Prompt.
"""
        )
        agent = AgentDefinition.load(agent_md)
        mcp_config = agent.mcp_config
        assert mcp_config is not None
        assert dump_mcp_config(mcp_config)["my-server"]["command"] == "${SOME_VAR}"

    def test_permission_mode_defaults_to_none(self):
        """Test that permission_mode defaults to None (inherit parent)."""
        agent = AgentDefinition(name="test")
        assert agent.permission_mode is None

    @pytest.mark.parametrize(
        "mode",
        [
            "never_confirm",
            "confirm_risky",
            "always_confirm",
        ],
    )
    def test_permission_mode_valid_values(self, mode: str):
        """Test setting permission_mode to each valid value."""
        agent = AgentDefinition(name="test", permission_mode=mode)
        assert agent.permission_mode == mode

    def test_load_permission_mode_from_frontmatter(self, tmp_path: Path):
        """Test loading permission_mode from frontmatter."""
        agent_md = tmp_path / "agent.md"
        agent_md.write_text(
            """---
name: secure-agent
permission_mode: always_confirm
---

Prompt.
"""
        )
        agent = AgentDefinition.load(agent_md)
        assert agent.permission_mode == "always_confirm"

    def test_load_permission_mode_none_when_omitted(self, tmp_path: Path):
        """Test that permission_mode is None when not in frontmatter."""
        agent_md = tmp_path / "agent.md"
        agent_md.write_text(
            """---
name: basic-agent
---

Prompt.
"""
        )
        agent = AgentDefinition.load(agent_md)
        assert agent.permission_mode is None

    def test_get_confirmation_policy_none(self):
        """Test that None permission_mode returns None (inherit parent)."""
        agent = AgentDefinition(name="test")
        assert agent.get_confirmation_policy() is None

    @pytest.mark.parametrize(
        "permission_mode, expected_class_name",
        [
            ("always_confirm", "AlwaysConfirm"),
            ("never_confirm", "NeverConfirm"),
            ("confirm_risky", "ConfirmRisky"),
        ],
    )
    def test_get_confirmation_policy_returns_instance(
        self, permission_mode: str, expected_class_name: str
    ):
        """Test that each permission_mode returns the correct policy instance."""
        agent = AgentDefinition(name="test", permission_mode=permission_mode)
        policy = agent.get_confirmation_policy()
        assert policy is not None
        assert type(policy).__name__ == expected_class_name

    def test_load_permission_mode_invalid_raises(self, tmp_path: Path):
        """Test that an invalid permission_mode raises ValueError."""
        agent_md = tmp_path / "agent.md"
        agent_md.write_text(
            """---
name: agent
permission_mode: invalid_mode
---

Prompt.
"""
        )
        with pytest.raises(ValueError, match="Invalid permission_mode"):
            AgentDefinition.load(agent_md)


class TestExtractExamples:
    """Tests for _extract_examples function."""

    def test_extract_single_example(self):
        """Test extracting single example."""
        description = "A tool. <example>Use when X</example>"
        examples = _extract_examples(description)
        assert examples == ["Use when X"]

    def test_extract_multiple_examples(self):
        """Test extracting multiple examples."""
        description = "<example>First</example> text <example>Second</example>"
        examples = _extract_examples(description)
        assert examples == ["First", "Second"]

    def test_extract_no_examples(self):
        """Test when no examples present."""
        description = "A tool without examples"
        examples = _extract_examples(description)
        assert examples == []

    def test_extract_multiline_example(self):
        """Test extracting multiline example."""
        description = """<example>
        Multi
        Line
        </example>"""
        examples = _extract_examples(description)
        assert len(examples) == 1
        assert "Multi" in examples[0]


class TestAgentDefinitionCondenser:
    """Tests for the condenser frontmatter field."""

    def test_condenser_absent_is_none(self, tmp_path: Path):
        agent_md = tmp_path / "a.md"
        agent_md.write_text("---\nname: a\n---\n\nPrompt.\n")
        assert AgentDefinition.load(agent_md).condenser is None

    @pytest.mark.parametrize("value", ["none", "false"])
    def test_condenser_disables(self, tmp_path: Path, value: str):
        from openhands.sdk.context.condenser import NoOpCondenser

        agent_md = tmp_path / "a.md"
        agent_md.write_text(f"---\nname: a\ncondenser: {value}\n---\n\nPrompt.\n")
        assert isinstance(AgentDefinition.load(agent_md).condenser, NoOpCondenser)

    def test_condenser_invalid_string_raises(self, tmp_path: Path):
        agent_md = tmp_path / "a.md"
        agent_md.write_text("---\nname: a\ncondenser: bogus\n---\n\nPrompt.\n")
        with pytest.raises(ValueError, match="Invalid condenser value"):
            AgentDefinition.load(agent_md)

    def test_condenser_not_in_metadata(self, tmp_path: Path):
        """condenser is a known field, not leaked into metadata extras."""
        agent_md = tmp_path / "a.md"
        agent_md.write_text("---\nname: a\ncondenser: none\n---\n\nPrompt.\n")
        assert "condenser" not in AgentDefinition.load(agent_md).metadata


class TestAgentDefinitionMaxBudget:
    """Tests for the max_budget_per_run frontmatter field."""

    def test_absent_is_none(self, tmp_path: Path):
        md = tmp_path / "a.md"
        md.write_text("---\nname: a\n---\n\nPrompt.\n")
        assert AgentDefinition.load(md).max_budget_per_run is None

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            pytest.param("2.5", 2.5, id="numeric"),
            pytest.param('"1.0"', 1.0, id="string"),
        ],
    )
    def test_parses_value(self, tmp_path: Path, value: str, expected: float):
        md = tmp_path / "a.md"
        md.write_text(f"---\nname: a\nmax_budget_per_run: {value}\n---\n\nPrompt.\n")
        assert AgentDefinition.load(md).max_budget_per_run == expected

    def test_not_in_metadata(self, tmp_path: Path):
        md = tmp_path / "a.md"
        md.write_text("---\nname: a\nmax_budget_per_run: 3\n---\n\nPrompt.\n")
        assert "max_budget_per_run" not in AgentDefinition.load(md).metadata


def test_load_empty_frontmatter_values_fall_back_to_defaults(tmp_path: Path):
    md = tmp_path / "reviewer.md"
    md.write_text("---\nname:\ndescription:\nmodel:\n---\n\nPrompt.\n")

    agent = AgentDefinition.load(md)

    assert agent.name == "reviewer"
    assert agent.description == ""
    assert agent.model == "inherit"


def test_load_utf8_bom_frontmatter(tmp_path: Path):
    md = tmp_path / "file-stem.md"
    md.write_bytes("\ufeff---\nname: bom-agent\n---\n\nPrompt.\n".encode())

    agent = AgentDefinition.load(md)

    assert agent.name == "bom-agent"
    assert agent.system_prompt == "Prompt."


class TestAgentDefinitionCondenserMapping:
    """Frontmatter ``condenser:`` mappings carry tuning params, not a full spec.

    The condenser LLM is injected at factory time, so a tuning-only mapping must
    load successfully (it could not before: ``LLMSummarizingCondenser.llm`` is
    required).
    """

    def test_tuning_mapping_loads(self, tmp_path: Path):
        agent_md = tmp_path / "tuned.md"
        agent_md.write_text(
            "---\nname: tuned\ncondenser:\n  max_size: 600\n  keep_first: 8\n"
            "  max_tokens: 4096\n---\n\nPrompt.\n"
        )

        condenser = AgentDefinition.load(agent_md).condenser

        assert isinstance(condenser, SubAgentCondenserSettings)
        assert condenser.max_size == 600
        assert condenser.keep_first == 8
        assert condenser.max_tokens == 4096

    def test_tuning_mapping_accepts_summarizing_kind(self, tmp_path: Path):
        """The repro shape uses ``kind: LLMSummarizingCondenser``."""
        agent_md = tmp_path / "tuned.md"
        agent_md.write_text(
            "---\nname: tuned\ncondenser:\n  kind: LLMSummarizingCondenser\n"
            "  max_size: 600\n  keep_first: 8\n---\n\nPrompt.\n"
        )

        condenser = AgentDefinition.load(agent_md).condenser

        assert isinstance(condenser, SubAgentCondenserSettings)
        assert condenser.max_size == 600
        assert condenser.keep_first == 8

    def test_mapping_enabled_false_is_recorded(self, tmp_path: Path):
        agent_md = tmp_path / "off.md"
        agent_md.write_text(
            "---\nname: off\ncondenser:\n  enabled: false\n---\n\nPrompt.\n"
        )

        condenser = AgentDefinition.load(agent_md).condenser

        assert isinstance(condenser, SubAgentCondenserSettings)
        assert condenser.enabled is False

    def test_quoted_false_disables_full_spec(self, tmp_path: Path):
        """YAML quoting must not bypass enabled: false on a dedicated-LLM spec."""
        agent_md = tmp_path / "off.md"
        agent_md.write_text(
            "---\nname: off\ncondenser:\n  kind: LLMSummarizingCondenser\n"
            "  max_size: 600\n  llm:\n    model: gpt-4o\n"
            '  enabled: "false"\n---\n\nPrompt.\n'
        )

        assert isinstance(AgentDefinition.load(agent_md).condenser, NoOpCondenser)

    def test_invalid_enabled_names_field(self, tmp_path: Path):
        agent_md = tmp_path / "bad.md"
        agent_md.write_text(
            "---\nname: bad\ncondenser:\n  kind: NoOpCondenser\n"
            '  enabled: "maybe"\n---\n\nPrompt.\n'
        )

        with pytest.raises(AgentDefinitionError) as excinfo:
            AgentDefinition.load(agent_md)

        assert excinfo.value.field == "enabled"
        assert "valid boolean" in str(excinfo.value)

    def test_enabled_false_with_inline_llm_builds_noop(self, tmp_path: Path):
        """``enabled: false`` wins even when a full spec carries its own LLM."""
        agent_md = tmp_path / "off.md"
        agent_md.write_text(
            "---\nname: off\ncondenser:\n  kind: LLMSummarizingCondenser\n"
            "  max_size: 600\n  llm:\n    model: gpt-4o\n"
            "  enabled: false\n---\n\nPrompt.\n"
        )

        assert isinstance(AgentDefinition.load(agent_md).condenser, NoOpCondenser)

    def test_inline_llm_without_kind_names_kind(self, tmp_path: Path):
        agent_md = tmp_path / "broken.md"
        agent_md.write_text(
            "---\nname: broken\ncondenser:\n  max_size: 600\n"
            "  llm:\n    model: gpt-4o\n---\n\nPrompt.\n"
        )

        with pytest.raises(AgentDefinitionError) as excinfo:
            AgentDefinition.load(agent_md)

        assert excinfo.value.field == "kind"
        assert "requires kind" in str(excinfo.value)

    def test_kind_must_be_a_string(self, tmp_path: Path):
        agent_md = tmp_path / "broken.md"
        agent_md.write_text(
            "---\nname: broken\ncondenser:\n  kind:\n"
            "    - LLMSummarizingCondenser\n---\n\nPrompt.\n"
        )

        with pytest.raises(AgentDefinitionError) as excinfo:
            AgentDefinition.load(agent_md)

        assert excinfo.value.field == "kind"
        assert "must be a string" in str(excinfo.value)

    def test_window_error_states_actual_maximum(self, tmp_path: Path):
        bad = tmp_path / "bad.md"
        bad.write_text(
            "---\nname: bad\ncondenser:\n  max_size: 20\n"
            "  keep_first: 9\n---\n\nPrompt.\n"
        )

        with pytest.raises(AgentDefinitionError) as excinfo:
            AgentDefinition.load(bad)

        assert "at most 8 for max_size=20" in str(excinfo.value)

        good = tmp_path / "good.md"
        good.write_text(
            "---\nname: good\ncondenser:\n  max_size: 20\n"
            "  keep_first: 8\n---\n\nPrompt.\n"
        )
        condenser = AgentDefinition.load(good).condenser
        assert isinstance(condenser, SubAgentCondenserSettings)
        assert condenser.keep_first == 8

    def test_window_too_small_names_max_size(self, tmp_path: Path):
        bad = tmp_path / "bad.md"
        bad.write_text("---\nname: bad\ncondenser:\n  max_size: 3\n---\n\nPrompt.\n")

        with pytest.raises(AgentDefinitionError) as excinfo:
            AgentDefinition.load(bad)

        assert excinfo.value.field == "max_size"
        assert "max_size=3 is too small" in str(excinfo.value)

    def test_mapping_kind_noop_still_loads_as_condenser(self, tmp_path: Path):
        agent_md = tmp_path / "noop.md"
        agent_md.write_text(
            "---\nname: noop\ncondenser:\n  kind: NoOpCondenser\n---\n\nPrompt.\n"
        )

        assert isinstance(AgentDefinition.load(agent_md).condenser, NoOpCondenser)

    def test_invalid_field_names_file_and_field(self, tmp_path: Path):
        """An unbuildable ``llm`` is reported, not silently swallowed."""
        agent_md = tmp_path / "broken.md"
        agent_md.write_text(
            "---\nname: broken\ncondenser:\n  kind: LLMSummarizingCondenser\n"
            "  max_size: 600\n  llm: not-a-mapping\n---\n\nPrompt.\n"
        )

        with pytest.raises(AgentDefinitionError) as excinfo:
            AgentDefinition.load(agent_md)

        error = excinfo.value
        assert error.field == "llm"
        assert error.name == "broken"
        assert error.source is not None and error.source.endswith("broken.md")
        assert "broken.md" in str(error)
        assert "field 'llm'" in str(error)

    def test_unknown_field_names_offending_field(self, tmp_path: Path):
        agent_md = tmp_path / "broken.md"
        agent_md.write_text(
            "---\nname: broken\ncondenser:\n  max_size: 600\n"
            "  bogus_param: 1\n---\n\nPrompt.\n"
        )

        with pytest.raises(AgentDefinitionError, match="field 'bogus_param'"):
            AgentDefinition.load(agent_md)

    def test_impossible_window_names_keep_first(self, tmp_path: Path):
        agent_md = tmp_path / "broken.md"
        agent_md.write_text(
            "---\nname: broken\ncondenser:\n  max_size: 10\n"
            "  keep_first: 8\n---\n\nPrompt.\n"
        )

        with pytest.raises(AgentDefinitionError) as excinfo:
            AgentDefinition.load(agent_md)

        assert excinfo.value.field == "keep_first"
        assert "field 'keep_first'" in str(excinfo.value)

    def test_inherit_string_uses_default_condenser(self, tmp_path: Path):
        """``condenser: inherit`` predates tuning mappings and must keep loading."""
        agent_md = tmp_path / "inherit.md"
        agent_md.write_text("---\nname: inherit\ncondenser: inherit\n---\n\nPrompt.\n")

        assert AgentDefinition.load(agent_md).condenser is None


def test_legacy_inline_llm_spec_loads_as_condenser(tmp_path: Path):
    """A frontmatter full spec with its own summarizer LLM still works."""
    agent_md = tmp_path / "legacy.md"
    agent_md.write_text(
        "---\nname: legacy\ncondenser:\n  kind: LLMSummarizingCondenser\n"
        "  max_size: 600\n  keep_first: 8\n  llm:\n    model: gpt-4o\n"
        "    usage_id: my-condenser\n---\n\nPrompt.\n"
    )

    condenser = AgentDefinition.load(agent_md).condenser

    assert isinstance(condenser, LLMSummarizingCondenser)
    assert condenser.max_size == 600
    assert condenser.keep_first == 8
    assert condenser.llm.usage_id == "my-condenser"


def test_inline_llm_with_settings_kind_loads_as_condenser(tmp_path: Path):
    """``llm_summarizing`` plus an inline ``llm`` means the same condenser."""
    agent_md = tmp_path / "legacy.md"
    agent_md.write_text(
        "---\nname: legacy\ncondenser:\n  kind: llm_summarizing\n"
        "  max_size: 600\n  llm:\n    model: gpt-4o\n---\n\nPrompt.\n"
    )

    condenser = AgentDefinition.load(agent_md).condenser

    assert isinstance(condenser, LLMSummarizingCondenser)
    assert condenser.max_size == 600
    assert condenser.llm.model == "gpt-4o"


def test_partial_mapping_defers_unset_tuning(tmp_path: Path):
    agent_md = tmp_path / "partial.md"
    agent_md.write_text(
        "---\nname: partial\ncondenser:\n  max_tokens: 4096\n---\n\nPrompt.\n"
    )

    definition = AgentDefinition.load(agent_md)
    condenser = definition.condenser

    assert isinstance(condenser, SubAgentCondenserSettings)
    assert condenser.max_size is None
    assert condenser.keep_first is None
    assert condenser.max_tokens == 4096

    # The None placeholders survive the remote-conversation JSON round-trip.
    roundtripped = AgentDefinition.model_validate(definition.model_dump(mode="json"))
    assert isinstance(roundtripped.condenser, SubAgentCondenserSettings)
    assert roundtripped.condenser.max_size is None
    assert roundtripped.condenser.max_tokens == 4096


def test_window_validation_uses_default_max_size(tmp_path: Path):
    """``keep_first`` alone is validated against the default window."""
    agent_md = tmp_path / "too-many.md"
    agent_md.write_text(
        "---\nname: too-many\ncondenser:\n  keep_first: 119\n---\n\nPrompt.\n"
    )

    with pytest.raises(AgentDefinitionError, match="keep_first"):
        AgentDefinition.load(agent_md)

    ok = tmp_path / "ok.md"
    ok.write_text("---\nname: ok\ncondenser:\n  keep_first: 118\n---\n\nPrompt.\n")
    condenser = AgentDefinition.load(ok).condenser
    assert isinstance(condenser, SubAgentCondenserSettings)
    assert condenser.keep_first == 118
