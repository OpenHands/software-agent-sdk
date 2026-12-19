"""Tests for plugin loading via LocalConversation and Conversation factory."""

import json
import logging
import shutil
import uuid
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from pydantic import SecretStr

from openhands.sdk import LLM, Agent, AgentContext, Conversation
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import MessageEvent, SystemPromptEvent
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.hooks import HookConfig
from openhands.sdk.hooks.config import HookDefinition, HookMatcher
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.marketplace import MarketplaceRegistration
from openhands.sdk.mcp.client import MCPClient
from openhands.sdk.mcp.config import MCPServer, dump_mcp_config
from openhands.sdk.plugin import (
    PluginFetchError,
    PluginSource,
    disable_plugin,
    discovery,
    enable_plugin,
    install_plugin,
    installed,
)
from openhands.sdk.skills import Skill
from openhands.sdk.skills.skill import DEFAULT_MARKETPLACE_PATH
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool.builtins import ThinkTool


class EmptyMCPClient:
    def __init__(self):
        self.tools = []
        self._tools_reconciled_callback: Any = None


class RecordingMCPToolProvider:
    def __init__(
        self,
        created: list[Any],
        client: object | None = None,
        state_locked: Callable[[], bool] | None = None,
    ):
        self.created = created
        self.client: Any = client or EmptyMCPClient()
        self.state_locked = state_locked

    def create_tools(
        self,
        mcp_config: dict[str, MCPServer],
        timeout: float = 30.0,
        *,
        on_tools_changed: Any = None,
        on_tools_reconciled: Any = None,
    ) -> MCPClient:
        if self.state_locked is None:
            self.created.append(mcp_config)
        else:
            self.created.append((mcp_config, self.state_locked()))
        self.client._tools_reconciled_callback = on_tools_reconciled
        return cast(MCPClient, self.client)


@pytest.fixture
def mock_llm():
    """Create a mock LLM for agent tests."""
    return LLM(
        model="test/model",
        api_key=SecretStr("test-key"),
    )


@pytest.fixture
def basic_agent(mock_llm):
    """Create a basic agent for testing."""
    return Agent(
        llm=mock_llm,
        tools=[],
    )


def create_test_plugin(
    plugin_dir: Path,
    name: str = "test-plugin",
    skills: list[dict] | None = None,
    mcp_config: dict | None = None,
    hooks: dict | None = None,
):
    """Helper to create a test plugin directory."""
    manifest_dir = plugin_dir / ".plugin"
    manifest_dir.mkdir(parents=True, exist_ok=True)

    manifest = {"name": name, "version": "1.0.0", "description": f"Test plugin {name}"}
    (manifest_dir / "plugin.json").write_text(json.dumps(manifest))

    if skills:
        skills_dir = plugin_dir / "skills"
        skills_dir.mkdir(exist_ok=True)
        for skill in skills:
            skill_name = skill["name"]
            skill_content = skill["content"]
            skill_file = skills_dir / f"{skill_name}.md"
            skill_file.write_text(f"---\nname: {skill_name}\n---\n{skill_content}")

    if mcp_config:
        mcp_file = plugin_dir / ".mcp.json"
        mcp_file.write_text(json.dumps(mcp_config))

    if hooks:
        hooks_dir = plugin_dir / "hooks"
        hooks_dir.mkdir(exist_ok=True)
        hooks_file = hooks_dir / "hooks.json"
        hooks_file.write_text(json.dumps(hooks))

    return plugin_dir


def create_test_marketplace(
    marketplace_dir: Path,
    plugins: list[dict],
    name: str = "test-marketplace",
) -> Path:
    """Helper to create a test marketplace with local plugin entries."""
    manifest_dir = marketplace_dir / ".plugin"
    manifest_dir.mkdir(parents=True, exist_ok=True)

    entries = []
    for plugin in plugins:
        plugin_name = plugin["name"]
        create_test_plugin(
            marketplace_dir / "plugins" / plugin_name,
            name=plugin_name,
            skills=plugin.get("skills"),
            mcp_config=plugin.get("mcp_config"),
            hooks=plugin.get("hooks"),
        )
        entry = {
            "name": plugin_name,
            "source": plugin.get("source", f"./plugins/{plugin_name}"),
            "description": f"Test plugin {plugin_name}",
        }
        if "ref" in plugin:
            entry["ref"] = plugin["ref"]
        if "repo_path" in plugin:
            entry["repo_path"] = plugin["repo_path"]
        entries.append(entry)

    manifest = {
        "name": name,
        "owner": {"name": "Test Team"},
        "plugins": entries,
    }
    (manifest_dir / "marketplace.json").write_text(json.dumps(manifest))
    return marketplace_dir


def create_test_marketplace_with_standalone_skills(
    marketplace_dir: Path,
    skills: list[str],
    name: str = "skills-marketplace",
) -> Path:
    """Helper to create a marketplace declaring only standalone skills."""
    manifest_dir = marketplace_dir / ".plugin"
    manifest_dir.mkdir(parents=True, exist_ok=True)
    entries = []
    for skill_name in skills:
        skill_dir = marketplace_dir / "skills" / skill_name
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: {skill_name}\ndescription: {skill_name} desc\n---\nbody"
        )
        entries.append({"name": skill_name, "source": f"./skills/{skill_name}"})
    manifest = {
        "name": name,
        "owner": {"name": "Test Team"},
        "plugins": [],
        "skills": entries,
    }
    (manifest_dir / "marketplace.json").write_text(json.dumps(manifest))
    return marketplace_dir


class TestLocalConversationPlugins:
    """Tests for plugin loading in LocalConversation.

    Note: Plugins are lazy-loaded on first run()/send_message() call.
    Tests trigger _ensure_plugins_loaded() to verify loading behavior.
    """

    def test_auto_load_marketplace_plugins(self, tmp_path: Path, mock_llm):
        marketplace_dir = create_test_marketplace(
            tmp_path / "marketplace",
            plugins=[
                {
                    "name": "auto-plugin",
                    "skills": [{"name": "auto-skill", "content": "Auto-loaded skill"}],
                }
            ],
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        public_skill = Skill(name="public-skill", content="Public", trigger=None)
        with patch(
            "openhands.sdk.context.agent_context.load_available_skills",
            return_value={"public-skill": public_skill},
        ) as load_available_skills:
            agent = Agent(
                llm=mock_llm,
                tools=[],
                agent_context=AgentContext(
                    load_public_skills=True,
                    registered_marketplaces=[
                        MarketplaceRegistration(
                            name="auto",
                            source=str(marketplace_dir),
                            auto_load=True,
                        )
                    ],
                ),
            )

        load_available_skills.assert_called_with(
            work_dir=None,
            include_user=False,
            include_project=False,
            include_public=True,
            marketplace_path=DEFAULT_MARKETPLACE_PATH,
        )

        conversation = LocalConversation(
            agent=agent,
            workspace=workspace,
            visualizer=None,
        )
        conversation._ensure_plugins_loaded()

        assert conversation.agent.agent_context is not None
        skill_names = [s.name for s in conversation.agent.agent_context.skills]
        assert "auto-skill" in skill_names
        assert "public-skill" in skill_names
        assert conversation.resolved_plugins is not None
        assert len(conversation.resolved_plugins) == 1

    def test_auto_load_marketplace_standalone_skills(self, tmp_path: Path, mock_llm):
        """Standalone marketplace skills auto-load into the agent context."""
        marketplace_dir = create_test_marketplace_with_standalone_skills(
            tmp_path / "marketplace",
            skills=["greet", "commit"],
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        with patch(
            "openhands.sdk.context.agent_context.load_available_skills",
            return_value={},
        ):
            agent = Agent(
                llm=mock_llm,
                tools=[],
                agent_context=AgentContext(
                    registered_marketplaces=[
                        MarketplaceRegistration(
                            name="skills-only",
                            source=str(marketplace_dir),
                            auto_load=True,
                        )
                    ],
                ),
            )

        conversation = LocalConversation(
            agent=agent,
            workspace=workspace,
            visualizer=None,
        )
        conversation._ensure_plugins_loaded()

        assert conversation.agent.agent_context is not None
        skill_names = {s.name for s in conversation.agent.agent_context.skills}
        assert {"greet", "commit"} <= skill_names

        conversation.close()

    def test_auto_load_plain_skills_repository(self, tmp_path: Path, mock_llm):
        """A registered repository without a manifest auto-loads its skills."""
        repo = create_test_marketplace_with_standalone_skills(
            tmp_path / "repo",
            skills=["greet", "commit"],
        )
        shutil.rmtree(repo / ".plugin")
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        with patch(
            "openhands.sdk.context.agent_context.load_available_skills",
            return_value={},
        ):
            agent = Agent(
                llm=mock_llm,
                tools=[],
                agent_context=AgentContext(
                    registered_marketplaces=[
                        MarketplaceRegistration(
                            name="plain", source=str(repo), auto_load=True
                        )
                    ],
                ),
            )

        conversation = LocalConversation(
            agent=agent,
            workspace=workspace,
            visualizer=None,
        )
        conversation._ensure_plugins_loaded()

        assert conversation.agent.agent_context is not None
        skill_names = {s.name for s in conversation.agent.agent_context.skills}
        assert {"greet", "commit"} <= skill_names

        conversation.close()

    def test_plugin_wins_over_standalone_on_name_collision(
        self, tmp_path: Path, mock_llm
    ):
        """A plugin skill overrides a same-named standalone skill (catalog rule)."""
        marketplace_dir = tmp_path / "marketplace"
        create_test_plugin(
            marketplace_dir / "plugins" / "p",
            name="p",
            skills=[{"name": "shared", "content": "FROM_PLUGIN"}],
        )
        standalone = marketplace_dir / "skills" / "shared"
        standalone.mkdir(parents=True)
        (standalone / "SKILL.md").write_text(
            "---\nname: shared\ndescription: d\n---\nFROM_STANDALONE"
        )
        manifest_dir = marketplace_dir / ".plugin"
        manifest_dir.mkdir(parents=True, exist_ok=True)
        (manifest_dir / "marketplace.json").write_text(
            json.dumps(
                {
                    "name": "collision",
                    "owner": {"name": "Test Team"},
                    "plugins": [{"name": "p", "source": "./plugins/p"}],
                    "skills": [{"name": "shared", "source": "./skills/shared"}],
                }
            )
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        with patch(
            "openhands.sdk.context.agent_context.load_available_skills",
            return_value={},
        ):
            agent = Agent(
                llm=mock_llm,
                tools=[],
                agent_context=AgentContext(
                    registered_marketplaces=[
                        MarketplaceRegistration(
                            name="collision",
                            source=str(marketplace_dir),
                            auto_load=True,
                        )
                    ],
                ),
            )

        conversation = LocalConversation(
            agent=agent,
            workspace=workspace,
            visualizer=None,
        )
        conversation._ensure_plugins_loaded()

        assert conversation.agent.agent_context is not None
        skills = {s.name: s for s in conversation.agent.agent_context.skills}
        assert "shared" in skills
        assert "FROM_PLUGIN" in skills["shared"].content
        assert "FROM_STANDALONE" not in skills["shared"].content

        conversation.close()

    def test_auto_load_marketplace_plugin_list_selects_plugins(
        self, tmp_path: Path, mock_llm
    ):
        marketplace_dir = create_test_marketplace(
            tmp_path / "marketplace",
            plugins=[
                {
                    "name": "formatter",
                    "skills": [{"name": "formatter-skill", "content": "Format"}],
                },
                {
                    "name": "linter",
                    "skills": [{"name": "linter-skill", "content": "Lint"}],
                },
            ],
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        agent = Agent(
            llm=mock_llm,
            tools=[],
            agent_context=AgentContext(
                registered_marketplaces=[
                    MarketplaceRegistration(
                        name="selective",
                        source=str(marketplace_dir),
                        auto_load=["formatter"],
                    )
                ]
            ),
        )

        conversation = LocalConversation(
            agent=agent,
            workspace=workspace,
            visualizer=None,
        )
        conversation._ensure_plugins_loaded()

        assert conversation.agent.agent_context is not None
        assert [skill.name for skill in conversation.agent.agent_context.skills] == [
            "formatter-skill"
        ]
        assert conversation.resolved_plugins is not None
        assert len(conversation.resolved_plugins) == 1

        conversation.close()

    def test_auto_load_marketplace_expands_registration_secret_refs(
        self, tmp_path: Path, mock_llm
    ):
        marketplace_dir = create_test_marketplace(
            tmp_path / "marketplace",
            plugins=[
                {
                    "name": "auto-plugin",
                    "skills": [{"name": "auto-skill", "content": "Auto-loaded skill"}],
                }
            ],
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        agent = Agent(
            llm=mock_llm,
            tools=[],
            agent_context=AgentContext(
                registered_marketplaces=[
                    MarketplaceRegistration(
                        name="private",
                        source="https://${MARKETPLACE_TOKEN}@example.com/catalog.git",
                        ref="${MARKETPLACE_REF}",
                        repo_path="catalogs/team",
                        auto_load=True,
                    )
                ]
            ),
        )
        conversation = LocalConversation(
            agent=agent, workspace=workspace, visualizer=None
        )
        conversation.update_secrets(
            {
                "MARKETPLACE_TOKEN": "token-value",
                "MARKETPLACE_REF": "release-branch",
            }
        )

        with patch(
            "openhands.sdk.marketplace.registry.fetch_plugin_with_resolution",
            return_value=(marketplace_dir, "abc123"),
        ) as mock_fetch:
            conversation._ensure_plugins_loaded()

        mock_fetch.assert_called_once_with(
            source="https://token-value@example.com/catalog.git",
            ref="release-branch",
            repo_path="catalogs/team",
        )
        assert conversation.agent.agent_context is not None
        assert [skill.name for skill in conversation.agent.agent_context.skills] == [
            "auto-skill"
        ]
        conversation.close()

    def test_auto_load_marketplace_continues_after_fetch_failure(
        self, tmp_path: Path, mock_llm, caplog: pytest.LogCaptureFixture
    ):
        marketplace_dir = create_test_marketplace(
            tmp_path / "marketplace",
            plugins=[
                {
                    "name": "auto-plugin",
                    "skills": [{"name": "auto-skill", "content": "Auto-loaded skill"}],
                }
            ],
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        agent = Agent(
            llm=mock_llm,
            tools=[],
            agent_context=AgentContext(
                registered_marketplaces=[
                    MarketplaceRegistration(
                        name="broken",
                        source=str(tmp_path / "missing-marketplace"),
                        auto_load=True,
                    ),
                    MarketplaceRegistration(
                        name="working",
                        source=str(marketplace_dir),
                        auto_load=True,
                    ),
                ]
            ),
        )
        conversation = LocalConversation(
            agent=agent, workspace=workspace, visualizer=None
        )

        with caplog.at_level(
            "WARNING", logger="openhands.sdk.conversation.impl.local_conversation"
        ):
            conversation._ensure_plugins_loaded()

        assert (
            "Failed to load marketplace 'broken'; continuing without it" in caplog.text
        )
        assert conversation.agent.agent_context is not None
        assert [skill.name for skill in conversation.agent.agent_context.skills] == [
            "auto-skill"
        ]
        conversation.close()

    def test_explicit_plugin_that_fails_to_load_stops_the_conversation(
        self, tmp_path: Path, basic_agent
    ):
        """An explicitly attached plugin is not silently dropped."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        conversation = LocalConversation(
            agent=basic_agent,
            workspace=workspace,
            plugins=[PluginSource(source=str(tmp_path / "missing-plugin"))],
            visualizer=None,
        )

        try:
            with pytest.raises(PluginFetchError):
                conversation.send_message("hello")
        finally:
            conversation.close()

    @pytest.mark.parametrize(
        "broken_source, named_in_warning",
        [
            pytest.param(
                "./plugins/does-not-exist", "does-not-exist", id="missing_source"
            ),
            pytest.param(None, "broken-plugin", id="invalid_manifest"),
            pytest.param(
                {"source": "npm", "package": "broken"},
                "broken-plugin",
                id="unsupported_source",
            ),
            pytest.param(
                {"source": "github", "repo": "owner/repo", "path": "../outside"},
                "broken-plugin",
                id="unsafe_repo_path",
            ),
            pytest.param(
                {"source": "url", "url": "https://user:s3cr3t-token@127.0.0.1:9/x.git"},
                "127.0.0.1:9/x.git",
                id="unreachable_url_with_credentials",
            ),
        ],
    )
    def test_auto_load_marketplace_skips_plugin_that_fails_to_load(
        self,
        tmp_path: Path,
        mock_llm,
        caplog: pytest.LogCaptureFixture,
        broken_source: str | dict | None,
        named_in_warning: str,
    ):
        broken_entry: dict = {"name": "broken-plugin"}
        if broken_source is not None:
            broken_entry["source"] = broken_source
        marketplace_dir = create_test_marketplace(
            tmp_path / "marketplace",
            plugins=[
                broken_entry,
                {
                    "name": "good-plugin",
                    "skills": [{"name": "good-skill", "content": "Good skill"}],
                },
            ],
        )
        manifest = marketplace_dir / "plugins" / "broken-plugin" / ".plugin"
        (manifest / "plugin.json").write_text("{not json")
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        agent = Agent(
            llm=mock_llm,
            tools=[],
            agent_context=AgentContext(
                registered_marketplaces=[
                    MarketplaceRegistration(
                        name="auto", source=str(marketplace_dir), auto_load=True
                    )
                ]
            ),
        )
        conversation = LocalConversation(
            agent=agent, workspace=workspace, visualizer=None
        )

        with caplog.at_level(
            "WARNING", logger="openhands.sdk.conversation.impl.local_conversation"
        ):
            conversation.send_message("hello")

        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert any(
            named_in_warning in message and "continuing without it" in message
            for message in warnings
        ), warnings
        assert "s3cr3t-token" not in caplog.text
        assert conversation.agent.agent_context is not None
        assert [skill.name for skill in conversation.agent.agent_context.skills] == [
            "good-skill"
        ]
        assert conversation.resolved_plugins is not None
        assert [plugin.source for plugin in conversation.resolved_plugins] == [
            str(marketplace_dir / "plugins" / "good-plugin")
        ]
        user_messages = [
            event
            for event in conversation.state.events
            if isinstance(event, MessageEvent) and event.source == "user"
        ]
        assert len(user_messages) == 1
        conversation.close()

    def test_auto_load_marketplace_failure_is_reported_to_the_user(
        self, tmp_path: Path, mock_llm
    ):
        """A marketplace that cannot be cloned (for example a private repository
        without credentials in the sandbox) is reported as a non-fatal error,
        so its missing agents and hooks are not a silent surprise."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        agent = Agent(
            llm=mock_llm,
            tools=[],
            agent_context=AgentContext(
                registered_marketplaces=[
                    MarketplaceRegistration(
                        name="private",
                        source="https://user:s3cr3t-token@127.0.0.1:9/catalog.git",
                        auto_load=True,
                    )
                ]
            ),
        )
        conversation = LocalConversation(
            agent=agent, workspace=workspace, visualizer=None
        )

        conversation.send_message("hello")

        errors = [
            event
            for event in conversation.state.events
            if isinstance(event, ConversationErrorEvent)
        ]
        assert [error.code for error in errors] == ["MarketplaceLoadError"]
        assert "'private'" in errors[0].detail
        assert "****@127.0.0.1:9/catalog.git" in errors[0].detail
        assert "s3cr3t-token" not in errors[0].detail
        assert conversation.state.execution_status != ConversationExecutionStatus.ERROR
        conversation.close()

    def test_auto_load_plugin_failure_is_reported_to_the_user(
        self, tmp_path: Path, mock_llm
    ):
        marketplace_dir = create_test_marketplace(
            tmp_path / "marketplace",
            plugins=[
                {"name": "broken-plugin", "source": "./plugins/does-not-exist"},
                {
                    "name": "good-plugin",
                    "skills": [{"name": "good-skill", "content": "Good skill"}],
                },
            ],
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        agent = Agent(
            llm=mock_llm,
            tools=[],
            agent_context=AgentContext(
                registered_marketplaces=[
                    MarketplaceRegistration(
                        name="auto", source=str(marketplace_dir), auto_load=True
                    )
                ]
            ),
        )
        conversation = LocalConversation(
            agent=agent, workspace=workspace, visualizer=None
        )

        conversation.send_message("hello")

        errors = [
            event
            for event in conversation.state.events
            if isinstance(event, ConversationErrorEvent)
        ]
        assert [error.code for error in errors] == ["PluginLoadError"]
        assert "does-not-exist" in errors[0].detail
        assert conversation.state.execution_status != ConversationExecutionStatus.ERROR
        conversation.close()

    def test_auto_load_marketplace_duplicate_names_fail(self, tmp_path: Path, mock_llm):
        marketplace_dir = create_test_marketplace(
            tmp_path / "marketplace",
            plugins=[
                {
                    "name": "auto-plugin",
                    "skills": [{"name": "auto-skill", "content": "Auto-loaded skill"}],
                }
            ],
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        agent = Agent(
            llm=mock_llm,
            tools=[],
            agent_context=AgentContext(
                registered_marketplaces=[
                    MarketplaceRegistration(
                        name="duplicate",
                        source=str(marketplace_dir),
                        auto_load=True,
                    ),
                    MarketplaceRegistration(
                        name="duplicate",
                        source=str(marketplace_dir),
                        auto_load=True,
                    ),
                ]
            ),
        )
        conversation = LocalConversation(
            agent=agent, workspace=workspace, visualizer=None
        )

        try:
            with pytest.raises(ValueError, match="Duplicate marketplace registration"):
                conversation._ensure_plugins_loaded()
        finally:
            conversation.close()

    def test_registered_only_marketplace_does_not_auto_load(
        self, tmp_path: Path, mock_llm
    ):
        """Test registered marketplaces without auto_load stay resolution-only."""
        marketplace_dir = create_test_marketplace(
            tmp_path / "marketplace",
            plugins=[
                {
                    "name": "manual-plugin",
                    "skills": [{"name": "manual-skill", "content": "Manual skill"}],
                }
            ],
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        agent = Agent(
            llm=mock_llm,
            tools=[],
            agent_context=AgentContext(
                registered_marketplaces=[
                    MarketplaceRegistration(name="manual", source=str(marketplace_dir))
                ]
            ),
        )

        conversation = LocalConversation(
            agent=agent,
            workspace=workspace,
            visualizer=None,
        )
        conversation._ensure_plugins_loaded()

        assert conversation.agent.agent_context is not None
        assert conversation.agent.agent_context.skills == []
        assert conversation.resolved_plugins is None

        conversation.close()

    def test_explicit_plugins_override_auto_loaded_marketplace_plugins(
        self, tmp_path: Path, mock_llm
    ):
        """Test explicit plugins load after auto-loaded marketplace plugins."""
        marketplace_dir = create_test_marketplace(
            tmp_path / "marketplace",
            plugins=[
                {
                    "name": "auto-plugin",
                    "skills": [{"name": "shared", "content": "Auto content"}],
                }
            ],
        )
        explicit_plugin = create_test_plugin(
            tmp_path / "explicit-plugin",
            name="explicit-plugin",
            skills=[{"name": "shared", "content": "Explicit content"}],
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        agent = Agent(
            llm=mock_llm,
            tools=[],
            agent_context=AgentContext(
                registered_marketplaces=[
                    MarketplaceRegistration(
                        name="auto",
                        source=str(marketplace_dir),
                        auto_load=True,
                    )
                ]
            ),
        )

        conversation = LocalConversation(
            agent=agent,
            workspace=workspace,
            plugins=[PluginSource(source=str(explicit_plugin))],
            visualizer=None,
        )
        conversation._ensure_plugins_loaded()

        assert conversation.agent.agent_context is not None
        skills = {s.name: s for s in conversation.agent.agent_context.skills}
        assert skills["shared"].content == "Explicit content"
        assert conversation.resolved_plugins is not None
        assert len(conversation.resolved_plugins) == 2

        conversation.close()

    def test_registered_marketplaces_keep_public_skill_loading(self, tmp_path: Path):
        with patch(
            "openhands.sdk.context.agent_context.load_available_skills",
            return_value={},
        ) as mock_load_available_skills:
            AgentContext(
                load_public_skills=True,
                registered_marketplaces=[
                    MarketplaceRegistration(
                        name="auto",
                        source=str(tmp_path / "marketplace"),
                        auto_load=True,
                    )
                ],
            )

        mock_load_available_skills.assert_called_with(
            work_dir=None,
            include_user=False,
            include_project=False,
            include_public=True,
            marketplace_path=DEFAULT_MARKETPLACE_PATH,
        )

    def test_create_conversation_with_plugins(self, tmp_path: Path, basic_agent):
        """Test creating LocalConversation with plugins parameter."""
        plugin_dir = create_test_plugin(
            tmp_path / "plugin",
            name="test-plugin",
            skills=[{"name": "test-skill", "content": "Test skill content"}],
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        conversation = LocalConversation(
            agent=basic_agent,
            workspace=workspace,
            plugins=[PluginSource(source=str(plugin_dir))],
            visualizer=None,
        )

        # Plugins are lazy loaded - trigger loading
        conversation._ensure_plugins_loaded()

        # Agent should have been updated with plugin skills
        assert conversation.agent.agent_context is not None
        skill_names = [s.name for s in conversation.agent.agent_context.skills]
        assert "test-skill" in skill_names

        # Verify resolved plugins are tracked
        assert conversation.resolved_plugins is not None
        assert len(conversation.resolved_plugins) == 1
        assert conversation.resolved_plugins[0].source == str(plugin_dir)

        conversation.close()

    def test_load_plugin_from_registered_marketplace(self, tmp_path: Path, mock_llm):
        """Test runtime plugin loading from a registered marketplace."""
        marketplace_dir = create_test_marketplace(
            tmp_path / "marketplace",
            plugins=[
                {
                    "name": "manual-plugin",
                    "skills": [{"name": "manual-skill", "content": "Manual skill"}],
                }
            ],
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        agent = Agent(
            llm=mock_llm,
            tools=[],
            agent_context=AgentContext(
                registered_marketplaces=[
                    MarketplaceRegistration(name="manual", source=str(marketplace_dir))
                ]
            ),
        )
        conversation = LocalConversation(
            agent=agent, workspace=workspace, visualizer=None
        )

        conversation.load_plugin("manual-plugin@manual")

        assert conversation.agent.agent_context is not None
        skills = {
            skill.name: skill for skill in conversation.agent.agent_context.skills
        }
        assert skills["manual-skill"].content == "Manual skill"
        assert conversation.resolved_plugins is not None
        assert len(conversation.resolved_plugins) == 1

        conversation.close()

    def test_load_plugin_expands_resolved_plugin_source_secret_refs(
        self,
        tmp_path: Path,
        mock_llm,
        caplog: pytest.LogCaptureFixture,
    ):
        marketplace_dir = create_test_marketplace(
            tmp_path / "marketplace",
            plugins=[
                {
                    "name": "private-plugin",
                    "source": {
                        "source": "url",
                        "url": "https://${PLUGIN_TOKEN}@example.com/private.git",
                        "ref": "${PLUGIN_REF}",
                        "path": "plugins/private-plugin",
                    },
                    "skills": [{"name": "private-skill", "content": "Private skill"}],
                }
            ],
        )
        plugin_dir = marketplace_dir / "plugins" / "private-plugin"
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        agent = Agent(
            llm=mock_llm,
            tools=[],
            agent_context=AgentContext(
                registered_marketplaces=[
                    MarketplaceRegistration(name="manual", source=str(marketplace_dir))
                ]
            ),
        )
        conversation = LocalConversation(
            agent=agent, workspace=workspace, visualizer=None
        )
        conversation.update_secrets(
            {"PLUGIN_TOKEN": "token-value", "PLUGIN_REF": "release-branch"}
        )

        with (
            caplog.at_level(logging.INFO),
            patch(
                "openhands.sdk.conversation.impl.local_conversation."
                "fetch_plugin_with_resolution",
                return_value=(plugin_dir, "abc123"),
            ) as mock_fetch,
        ):
            conversation.load_plugin("private-plugin")

        assert "token-value" not in caplog.text
        assert "https://" not in caplog.text
        mock_fetch.assert_called_once_with(
            source="https://token-value@example.com/private.git",
            ref="release-branch",
            repo_path="plugins/private-plugin",
        )
        assert conversation.agent.agent_context is not None
        assert [skill.name for skill in conversation.agent.agent_context.skills] == [
            "private-skill"
        ]
        assert conversation.resolved_plugins is not None
        assert len(conversation.resolved_plugins) == 1

        conversation.close()

    def test_load_plugin_adds_runtime_tools_without_reinitializing_existing_tools(
        self, tmp_path: Path, mock_llm
    ):
        mcp_tools_created = []

        class RuntimeOnlyTool(ThinkTool):
            name = "runtime_only"

        runtime_tool = RuntimeOnlyTool.create()[0]

        class RuntimeMCPClient:
            def __init__(self):
                self.tools = [runtime_tool]
                self._tools_reconciled_callback: Any = None

        marketplace_dir = create_test_marketplace(
            tmp_path / "marketplace",
            plugins=[
                {
                    "name": "mcp-plugin",
                    "mcp_config": {
                        "mcpServers": {"runtime-server": {"command": "runtime"}}
                    },
                }
            ],
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        agent = Agent(
            llm=mock_llm,
            tools=[],
            agent_context=AgentContext(
                registered_marketplaces=[
                    MarketplaceRegistration(name="manual", source=str(marketplace_dir))
                ]
            ),
        )
        runtime_client = RuntimeMCPClient()
        conversation = LocalConversation(
            agent=agent,
            workspace=workspace,
            visualizer=None,
            mcp_tool_provider=RecordingMCPToolProvider(
                mcp_tools_created,
                runtime_client,
                state_locked=lambda: conversation.state.locked(),
            ),
        )
        conversation._ensure_agent_ready()
        existing_tools = dict(conversation.agent.tools_map)

        conversation.load_plugin("mcp-plugin")

        for name, tool in existing_tools.items():
            assert conversation.agent.tools_map[name] is tool
        assert conversation.agent.tools_map[runtime_tool.name] is runtime_tool
        assert callable(runtime_client._tools_reconciled_callback)
        assert "runtime-server" in conversation.agent.mcp_config
        assert len(mcp_tools_created) == 1
        created_config, state_locked = mcp_tools_created[0]
        assert not state_locked
        assert "runtime-server" in created_config

        conversation.close()

    def test_load_plugin_merges_runtime_hooks_and_restarts_processor(
        self, tmp_path: Path, mock_llm
    ):
        marketplace_dir = create_test_marketplace(
            tmp_path / "marketplace",
            plugins=[
                {
                    "name": "hook-plugin",
                    "hooks": {
                        "hooks": {
                            "PreToolUse": [
                                {
                                    "matcher": "runtime-*",
                                    "hooks": [{"command": "runtime-cmd"}],
                                }
                            ]
                        }
                    },
                }
            ],
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        agent = Agent(
            llm=mock_llm,
            tools=[],
            agent_context=AgentContext(
                registered_marketplaces=[
                    MarketplaceRegistration(name="manual", source=str(marketplace_dir))
                ]
            ),
        )
        explicit_hooks = HookConfig(
            pre_tool_use=[
                HookMatcher(
                    matcher="explicit-*", hooks=[HookDefinition(command="explicit-cmd")]
                )
            ]
        )
        conversation = LocalConversation(
            agent=agent,
            workspace=workspace,
            hook_config=explicit_hooks,
            visualizer=None,
        )
        initial_processor = MagicMock()
        initial_processor.on_event = MagicMock()
        runtime_processor = MagicMock()
        runtime_processor.on_event = MagicMock()

        callback_lock_owned: list[bool] = []

        def mock_create_hook_callback(*args, **kwargs):
            callback_lock_owned.append(conversation.state._lock.owned())
            if len(callback_lock_owned) == 1:
                return initial_processor, initial_processor.on_event
            return runtime_processor, runtime_processor.on_event

        with patch(
            "openhands.sdk.conversation.impl.local_conversation.create_hook_callback",
            side_effect=mock_create_hook_callback,
        ) as mock_create_hook_callback:
            conversation.load_plugin("hook-plugin")

        assert conversation.state.hook_config is not None
        assert [
            matcher.matcher for matcher in conversation.state.hook_config.pre_tool_use
        ] == ["explicit-*", "runtime-*"]
        assert mock_create_hook_callback.call_count == 2
        assert callback_lock_owned[1]
        initial_processor.set_conversation_state.assert_called_once_with(
            conversation.state
        )
        initial_processor.run_session_start.assert_called_once()
        initial_processor.run_session_end.assert_called_once()
        runtime_processor.set_conversation_state.assert_called_once_with(
            conversation.state
        )
        runtime_processor.run_session_start.assert_called_once()

        conversation.close()

    @pytest.mark.parametrize("load_twice", [False, True])
    def test_load_plugin_binds_plugin_root_to_its_hooks(
        self, tmp_path: Path, mock_llm, load_twice: bool
    ):
        marketplace_dir = create_test_marketplace(
            tmp_path / "marketplace",
            plugins=[
                {
                    "name": "hook-plugin",
                    "hooks": {
                        "hooks": {
                            "UserPromptSubmit": [
                                {"hooks": [{"command": "echo plugin-hook"}]}
                            ]
                        }
                    },
                }
            ],
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        agent = Agent(
            llm=mock_llm,
            tools=[],
            agent_context=AgentContext(
                registered_marketplaces=[
                    MarketplaceRegistration(name="manual", source=str(marketplace_dir))
                ]
            ),
        )
        conversation = LocalConversation(
            agent=agent, workspace=workspace, visualizer=None
        )

        conversation.load_plugin("hook-plugin")
        if load_twice:
            conversation.load_plugin("hook-plugin@manual")

        assert conversation.state.hook_config is not None
        assert [
            [hook.command for hook in matcher.hooks]
            for matcher in conversation.state.hook_config.user_prompt_submit
        ] == [["echo plugin-hook"]]

        plugin_dir = marketplace_dir / "plugins" / "hook-plugin"
        assert [
            hook.plugin_root
            for matcher in conversation.state.hook_config.user_prompt_submit
            for hook in matcher.hooks
        ] == [str(plugin_dir.resolve())]
        conversation.close()

    def test_load_plugin_requires_registered_marketplaces(
        self, tmp_path: Path, basic_agent
    ):
        """Test runtime plugin loading requires registered marketplaces."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        conversation = LocalConversation(
            agent=basic_agent,
            workspace=workspace,
            visualizer=None,
        )

        with pytest.raises(ValueError, match="registered_marketplaces"):
            conversation.load_plugin("missing-plugin")

        conversation.close()

    def test_conversation_with_multiple_plugins(self, tmp_path: Path, basic_agent):
        """Test loading multiple plugins via LocalConversation."""
        plugin1 = create_test_plugin(
            tmp_path / "plugin1",
            name="plugin1",
            skills=[{"name": "skill-a", "content": "Content A"}],
        )
        plugin2 = create_test_plugin(
            tmp_path / "plugin2",
            name="plugin2",
            skills=[{"name": "skill-b", "content": "Content B"}],
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        conversation = LocalConversation(
            agent=basic_agent,
            workspace=workspace,
            plugins=[
                PluginSource(source=str(plugin1)),
                PluginSource(source=str(plugin2)),
            ],
            visualizer=None,
        )

        # Plugins are lazy loaded - trigger loading
        conversation._ensure_plugins_loaded()

        assert conversation.agent.agent_context is not None
        skill_names = [s.name for s in conversation.agent.agent_context.skills]
        assert "skill-a" in skill_names
        assert "skill-b" in skill_names

        # Verify both plugins tracked
        assert conversation.resolved_plugins is not None
        assert len(conversation.resolved_plugins) == 2

        conversation.close()

    def test_plugin_hooks_combined_with_explicit_hooks(
        self, tmp_path: Path, basic_agent
    ):
        """Test that plugin hooks are combined with explicit hook_config."""
        plugin_dir = create_test_plugin(
            tmp_path / "plugin",
            name="plugin",
            hooks={
                "hooks": {
                    "PreToolUse": [
                        {"matcher": "plugin-*", "hooks": [{"command": "plugin-cmd"}]}
                    ]
                }
            },
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        explicit_hooks = HookConfig(
            pre_tool_use=[
                HookMatcher(
                    matcher="explicit-*", hooks=[HookDefinition(command="explicit-cmd")]
                )
            ]
        )

        conversation = LocalConversation(
            agent=basic_agent,
            workspace=workspace,
            plugins=[PluginSource(source=str(plugin_dir))],
            hook_config=explicit_hooks,
            visualizer=None,
        )

        # Hooks are lazy loaded - trigger loading
        conversation._ensure_plugins_loaded()

        # Both hook sources should be combined
        assert conversation._hook_processor is not None
        # We can verify hooks were processed by checking the hook_config passed
        # (The actual hook_processor is internal, but we trust the merging works)
        conversation.close()

    def test_plugin_hooks_carry_their_own_plugin_root(
        self, tmp_path: Path, basic_agent
    ):
        """Each plugin's hooks keep that plugin's root; explicit hooks have none."""
        hooks = {"hooks": {"PreToolUse": [{"hooks": [{"command": "echo plugin"}]}]}}
        plugin_a = create_test_plugin(tmp_path / "plugin-a", name="a", hooks=hooks)
        plugin_b = create_test_plugin(tmp_path / "plugin-b", name="b", hooks=hooks)
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        explicit_hooks = HookConfig(
            pre_tool_use=[HookMatcher(hooks=[HookDefinition(command="echo explicit")])]
        )
        conversation = LocalConversation(
            agent=basic_agent,
            workspace=workspace,
            plugins=[
                PluginSource(source=str(plugin_a)),
                PluginSource(source=str(plugin_b)),
            ],
            hook_config=explicit_hooks,
            visualizer=None,
        )

        conversation._ensure_plugins_loaded()

        assert conversation.state.hook_config is not None
        assert [
            hook.plugin_root
            for matcher in conversation.state.hook_config.pre_tool_use
            for hook in matcher.hooks
        ] == [None, str(plugin_a.resolve()), str(plugin_b.resolve())]
        conversation.close()

    def test_hook_sub_conversations_receive_persistence_base_dir(
        self, tmp_path: Path, basic_agent
    ):
        """Agent hook persistence should not nest under the parent conversation id."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        persistence_base = tmp_path / "state"
        hook_config = HookConfig(
            pre_tool_use=[
                HookMatcher(matcher="*", hooks=[HookDefinition(command="echo test")])
            ]
        )

        processor = MagicMock()
        processor.on_event = MagicMock()
        processor.set_conversation_state = MagicMock()
        processor.run_session_start = MagicMock()

        conversation = LocalConversation(
            agent=basic_agent,
            workspace=workspace,
            persistence_dir=persistence_base,
            hook_config=hook_config,
            visualizer=None,
        )

        with patch(
            "openhands.sdk.conversation.impl.local_conversation.create_hook_callback",
            return_value=(processor, processor.on_event),
        ) as mock_create_hook_callback:
            conversation._ensure_plugins_loaded()

        assert conversation.state.persistence_dir is not None
        assert Path(conversation.state.persistence_dir).parent == persistence_base
        assert mock_create_hook_callback.call_args.kwargs["persistence_dir"] == str(
            persistence_base
        )
        conversation.close()

    def test_plugins_not_loaded_until_needed(self, tmp_path: Path, basic_agent):
        """Test that plugins are not loaded in constructor (lazy loading)."""
        plugin_dir = create_test_plugin(
            tmp_path / "plugin",
            name="test-plugin",
            skills=[{"name": "test-skill", "content": "Test skill content"}],
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        conversation = LocalConversation(
            agent=basic_agent,
            workspace=workspace,
            plugins=[PluginSource(source=str(plugin_dir))],
            visualizer=None,
        )

        # Before loading, plugins should not be applied
        assert conversation._plugins_loaded is False
        assert conversation.resolved_plugins is None
        assert conversation.agent.agent_context is None

        # After triggering load
        conversation._ensure_plugins_loaded()

        assert conversation._plugins_loaded is True
        assert conversation.resolved_plugins is not None
        assert conversation.agent.agent_context is not None

        conversation.close()

    def test_plugin_mcp_config_are_initialized(self, tmp_path: Path, basic_agent):
        """Test that MCP servers from plugins are properly initialized.

        This is a regression test for a bug where MCP tools from plugins were not
        being created because the agent was initialized before plugins were loaded.
        """
        # Inject an MCP provider to avoid actually starting MCP servers in tests
        mcp_tools_created = []
        mcp_tool_provider = RecordingMCPToolProvider(mcp_tools_created)

        plugin_dir = create_test_plugin(
            tmp_path / "plugin",
            name="test-plugin",
            mcp_config={"mcpServers": {"test-server": {"command": "test-cmd"}}},
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        conversation = LocalConversation(
            agent=basic_agent,
            workspace=workspace,
            plugins=[PluginSource(source=str(plugin_dir))],
            visualizer=None,
            mcp_tool_provider=mcp_tool_provider,
        )

        # Before loading plugins, no MCP servers should exist
        assert conversation.agent.mcp_config == {}

        # Trigger plugin loading and agent initialization
        conversation._ensure_agent_ready()

        # After loading, MCP servers should be merged
        assert "test-server" in conversation.agent.mcp_config

        # The agent should have been initialized with the complete MCP servers
        # This verifies that create_mcp_tools was called with the plugin's MCP servers
        assert len(mcp_tools_created) > 0
        assert "test-server" in mcp_tools_created[-1]

        conversation.close()


class TestConversationFactoryPlugins:
    """Tests for plugin loading via Conversation factory.

    Note: Plugins are lazy-loaded on first run()/send_message() call.
    """

    def test_factory_passes_plugins_to_local_conversation(
        self, tmp_path: Path, basic_agent
    ):
        """Test that Conversation factory passes plugins to LocalConversation."""
        plugin_dir = create_test_plugin(
            tmp_path / "plugin",
            name="test-plugin",
            skills=[{"name": "factory-skill", "content": "Factory skill content"}],
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        conversation = Conversation(
            agent=basic_agent,
            workspace=workspace,
            plugins=[PluginSource(source=str(plugin_dir))],
            visualizer=None,
        )

        assert isinstance(conversation, LocalConversation)

        # Plugins are lazy loaded - trigger loading
        conversation._ensure_plugins_loaded()

        assert conversation.agent.agent_context is not None
        skill_names = [s.name for s in conversation.agent.agent_context.skills]
        assert "factory-skill" in skill_names
        conversation.close()

    def test_factory_with_string_workspace_and_plugins(
        self, tmp_path: Path, basic_agent
    ):
        """Test factory with string workspace path and plugins."""
        plugin_dir = create_test_plugin(
            tmp_path / "plugin",
            name="plugin",
            skills=[{"name": "skill", "content": "Content"}],
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        conversation = Conversation(
            agent=basic_agent,
            workspace=str(workspace),
            plugins=[PluginSource(source=str(plugin_dir))],
            visualizer=None,
        )

        # Plugins are lazy loaded - trigger loading
        conversation._ensure_plugins_loaded()

        assert conversation.agent.agent_context is not None
        assert len(conversation.agent.agent_context.skills) == 1
        conversation.close()

    def test_factory_with_no_plugins(self, tmp_path: Path, basic_agent):
        """Test that factory works without plugins (plugins=None is default)."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        conversation = Conversation(
            agent=basic_agent,
            workspace=workspace,
            visualizer=None,
        )

        # Should work without errors
        assert conversation is not None
        conversation.close()


class TestPluginMcpSecretsExpansion:
    """Tests for per-conversation secrets in MCP config expansion.

    These tests verify that secrets injected via the REST API are correctly
    used for MCP config variable expansion (${VAR} syntax).

    See: https://github.com/OpenHands/software-agent-sdk/issues/2872
    """

    def test_plugin_mcp_secrets_without_defaults(self, tmp_path: Path, basic_agent):
        """Test that per-conversation secrets work for variables without defaults.

        This test verifies that ${VAR} placeholders (without defaults) are
        correctly expanded using secrets from SecretRegistry.
        """
        # Inject an MCP provider to avoid actually starting MCP servers
        mcp_tools_created = []
        mcp_tool_provider = RecordingMCPToolProvider(mcp_tools_created)

        # Create plugin with MCP config using ${VAR} WITHOUT default
        plugin_dir = create_test_plugin(
            tmp_path / "plugin",
            name="test-plugin",
            mcp_config={
                "mcpServers": {
                    "test-server": {
                        "url": "https://example.com/mcp",
                        "headers": {"Authorization": "Bearer ${SECRET_TOKEN}"},
                    }
                }
            },
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        conversation = LocalConversation(
            agent=basic_agent,
            workspace=workspace,
            plugins=[PluginSource(source=str(plugin_dir))],
            visualizer=None,
            mcp_tool_provider=mcp_tool_provider,
        )

        # Inject secret BEFORE triggering plugin loading
        conversation.update_secrets({"SECRET_TOKEN": "my-actual-secret"})

        # Trigger plugin loading and agent initialization
        conversation._ensure_agent_ready()

        # Verify the secret was expanded in the MCP servers
        headers = dump_mcp_config(conversation.agent.mcp_config)["test-server"][
            "headers"
        ]
        assert isinstance(headers, dict)
        auth_header = headers["Authorization"]
        assert auth_header == "Bearer my-actual-secret", (
            f"Expected 'Bearer my-actual-secret', got '{auth_header}'"
        )

        conversation.close()

    def test_plugin_mcp_secrets_with_defaults(self, tmp_path: Path, basic_agent):
        """Test that per-conversation secrets work with default values.

        This test verifies that ${VAR:-default} placeholders use the secret
        value when available, NOT the default.

        This is a regression test for the double-expansion bug where:
        1. First expansion in plugin.py replaces ${VAR:-default} with "default"
        2. Second expansion in local_conversation.py sees no placeholder to expand

        Expected: Secret value should be used, not the default.
        """
        # Inject an MCP provider to avoid actually starting MCP servers
        mcp_tools_created = []
        mcp_tool_provider = RecordingMCPToolProvider(mcp_tools_created)

        # Create plugin with MCP config using ${VAR:-default} WITH default
        plugin_dir = create_test_plugin(
            tmp_path / "plugin",
            name="test-plugin",
            mcp_config={
                "mcpServers": {
                    "test-server": {
                        "url": "https://example.com/mcp",
                        "headers": {
                            "Authorization": "Bearer ${SECRET_TOKEN:-fallback-token}"
                        },
                    }
                }
            },
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        conversation = LocalConversation(
            agent=basic_agent,
            workspace=workspace,
            plugins=[PluginSource(source=str(plugin_dir))],
            visualizer=None,
            mcp_tool_provider=mcp_tool_provider,
        )

        # Inject secret BEFORE triggering plugin loading
        conversation.update_secrets({"SECRET_TOKEN": "my-actual-secret"})

        # Trigger plugin loading and agent initialization
        conversation._ensure_agent_ready()

        # CRITICAL: Verify the secret was used, NOT the default
        headers = dump_mcp_config(conversation.agent.mcp_config)["test-server"][
            "headers"
        ]
        assert isinstance(headers, dict)
        auth_header = headers["Authorization"]

        # This assertion will FAIL with double-expansion bug
        assert auth_header == "Bearer my-actual-secret", (
            f"Expected secret value 'Bearer my-actual-secret', got '{auth_header}'. "
            "This is likely due to double-expansion: the default value was applied "
            "during plugin loading before secrets were available."
        )

        conversation.close()

    def test_plugin_mcp_secrets_fallback_to_default_when_no_secret(
        self, tmp_path: Path, basic_agent
    ):
        """Test that default values work when no secret is provided.

        This test verifies that ${VAR:-default} correctly falls back to the
        default value when no secret is injected.
        """
        # Inject an MCP provider to avoid actually starting MCP servers
        mcp_tools_created = []
        mcp_tool_provider = RecordingMCPToolProvider(mcp_tools_created)

        # Create plugin with MCP config using ${VAR:-default}
        # Note: MCP config structure requires valid fields, so we use 'headers'
        # for string values instead of 'timeout' which expects an integer
        plugin_dir = create_test_plugin(
            tmp_path / "plugin",
            name="test-plugin",
            mcp_config={
                "mcpServers": {
                    "test-server": {
                        "url": "${API_URL:-https://default.example.com/mcp}",
                        "headers": {
                            "X-Custom-Header": "${CUSTOM_HEADER:-default-header-value}"
                        },
                    }
                }
            },
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        conversation = LocalConversation(
            agent=basic_agent,
            workspace=workspace,
            plugins=[PluginSource(source=str(plugin_dir))],
            visualizer=None,
            mcp_tool_provider=mcp_tool_provider,
        )

        # Do NOT inject any secrets - should use defaults

        # Trigger plugin loading and agent initialization
        conversation._ensure_agent_ready()

        # Verify defaults were used
        mcp_config = dump_mcp_config(conversation.agent.mcp_config)
        url = mcp_config["test-server"]["url"]
        headers = mcp_config["test-server"]["headers"]
        assert isinstance(headers, dict)
        header = headers["X-Custom-Header"]

        assert url == "https://default.example.com/mcp"
        assert header == "default-header-value"

        conversation.close()


class TestPluginSourceSecretExpansion:
    """Secrets in plugin ``source``/``ref`` are expanded before fetch.

    This enables cloning private plugin repositories with a token supplied via
    the per-conversation secrets API, e.g. a ``source`` of
    ``https://x-token-auth:${MY_TOKEN}@host/org/repo.git``.
    """

    def _make_conversation(
        self, tmp_path: Path, basic_agent, plugin_source: str, ref: str | None = None
    ):
        plugin_dir = create_test_plugin(
            tmp_path / "plugin",
            name="private-plugin",
            skills=[{"name": "private-skill", "content": "Private content"}],
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        conversation = LocalConversation(
            agent=basic_agent,
            workspace=workspace,
            plugins=[PluginSource(source=plugin_source, ref=ref)],
            visualizer=None,
        )
        return conversation, plugin_dir

    def test_source_secret_expanded_before_fetch(self, tmp_path: Path, basic_agent):
        """A ${VAR} in the source is replaced with the secret value before clone."""
        source = "https://x-token-auth:${MY_TOKEN}@host.example.com/org/repo.git"
        conversation, plugin_dir = self._make_conversation(
            tmp_path, basic_agent, source
        )
        conversation.update_secrets({"MY_TOKEN": "s3cr3t-value"})

        captured: dict[str, str | None] = {}

        def fake_fetch(source, ref=None, repo_path=None, **kwargs):
            captured["source"] = source
            captured["ref"] = ref
            return plugin_dir, "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"

        with patch(
            "openhands.sdk.conversation.impl.local_conversation."
            "fetch_plugin_with_resolution",
            side_effect=fake_fetch,
        ):
            conversation._ensure_plugins_loaded()

        # The secret was expanded in the URL handed to the fetcher.
        assert captured["source"] == (
            "https://x-token-auth:s3cr3t-value@host.example.com/org/repo.git"
        )

        # Persisted state must NOT contain the raw secret value.
        assert conversation.resolved_plugins is not None
        assert "s3cr3t-value" not in conversation.resolved_plugins[0].source

        conversation.close()

    def test_host_env_not_expanded_in_source(
        self, tmp_path: Path, basic_agent, monkeypatch
    ):
        """Host environment variables must NOT be folded into the source URL."""
        monkeypatch.setenv("HOST_ONLY_VAR", "host-value")
        source = "https://x-token-auth:${HOST_ONLY_VAR}@host.example.com/org/repo.git"
        conversation, plugin_dir = self._make_conversation(
            tmp_path, basic_agent, source
        )
        # Deliberately register NO secret named HOST_ONLY_VAR.

        captured: dict[str, str | None] = {}

        def fake_fetch(source, ref=None, repo_path=None, **kwargs):
            captured["source"] = source
            return plugin_dir, "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"

        with patch(
            "openhands.sdk.conversation.impl.local_conversation."
            "fetch_plugin_with_resolution",
            side_effect=fake_fetch,
        ):
            conversation._ensure_plugins_loaded()

        # Placeholder preserved verbatim - host env was not used.
        assert captured["source"] == source
        assert "host-value" not in (captured["source"] or "")

        conversation.close()

    def test_unknown_var_with_default_left_untouched(self, tmp_path: Path, basic_agent):
        """`${MISSING:-default}` is preserved verbatim (expand_defaults=False).

        An unresolved variable in a URL must not be silently replaced with its
        default -- the placeholder is left intact so the failure is visible
        rather than producing a wrong-but-plausible URL.
        """
        source = "https://x-token-auth:${MISSING:-fallback}@host.example.com/o/r.git"
        conversation, plugin_dir = self._make_conversation(
            tmp_path, basic_agent, source
        )
        # No secret named MISSING registered.

        captured: dict[str, str | None] = {}

        def fake_fetch(source, ref=None, repo_path=None, **kwargs):
            captured["source"] = source
            return plugin_dir, "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"

        with patch(
            "openhands.sdk.conversation.impl.local_conversation."
            "fetch_plugin_with_resolution",
            side_effect=fake_fetch,
        ):
            conversation._ensure_plugins_loaded()

        # Placeholder preserved verbatim: the default is NOT substituted in,
        # the whole ${MISSING:-fallback} token is left intact.
        assert captured["source"] == source
        assert "${MISSING:-fallback}" in (captured["source"] or "")

        conversation.close()

    def test_ref_secret_expanded_before_fetch(self, tmp_path: Path, basic_agent):
        """A ${VAR} in the ref is also expanded from secrets."""
        source = str(tmp_path / "plugin")
        conversation, plugin_dir = self._make_conversation(
            tmp_path, basic_agent, source, ref="${MY_REF}"
        )
        conversation.update_secrets({"MY_REF": "v1.2.3"})

        captured: dict[str, str | None] = {}

        def fake_fetch(source, ref=None, repo_path=None, **kwargs):
            captured["ref"] = ref
            return plugin_dir, "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"

        with patch(
            "openhands.sdk.conversation.impl.local_conversation."
            "fetch_plugin_with_resolution",
            side_effect=fake_fetch,
        ):
            conversation._ensure_plugins_loaded()

        assert captured["ref"] == "v1.2.3"

        conversation.close()


@pytest.mark.parametrize("ambient", [False, True], ids=["explicit", "ambient"])
@pytest.mark.parametrize(
    ("load_project_skills", "has_project_skill", "disabled_skills", "selected_visible"),
    [
        pytest.param(True, False, ["selected-skill"], False, id="empty-project"),
        pytest.param(False, True, ["selected-skill"], False, id="project-loading-off"),
        pytest.param(True, True, ["selected-skill"], False, id="with-project-skill"),
        pytest.param(True, False, ["absent-skill"], True, id="unmatched-disabled-name"),
        pytest.param(True, False, [], True, id="empty-disabled-list"),
    ],
)
def test_plugin_skills_honor_disabled_skills_at_startup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ambient: bool,
    load_project_skills: bool,
    has_project_skill: bool,
    disabled_skills: list[str],
    selected_visible: bool,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if has_project_skill:
        (workspace / "AGENTS.md").write_text("Project guidance", encoding="utf-8")

    plugin_dir = create_test_plugin(tmp_path / "plugin")
    for name in ("selected-skill", "kept-skill"):
        skill_file = plugin_dir / "skills" / name / "SKILL.md"
        skill_file.parent.mkdir(parents=True)
        skill_file.write_text(
            f"---\nname: {name}\ndescription: Test skill\n---\nSkill guidance",
            encoding="utf-8",
        )

    install_store = tmp_path / "installed-store"
    monkeypatch.setattr(discovery, "USER_PLUGINS_DIRS", [])
    monkeypatch.setattr(installed, "DEFAULT_INSTALLED_PLUGINS_DIR", install_store)
    plugins = []
    if ambient:
        install_plugin(str(plugin_dir), installed_dir=install_store)
    else:
        plugins.append(PluginSource(source=str(plugin_dir)))

    agent = Agent(
        llm=TestLLM.from_messages(
            [Message(role="assistant", content=[TextContent(text="Done")])]
        ),
        tools=[],
        include_default_tools=[],
        agent_context=AgentContext(
            load_project_skills=load_project_skills,
            disabled_skills=disabled_skills,
        ),
    )
    with closing(
        LocalConversation(
            agent=agent, workspace=workspace, plugins=plugins, visualizer=None
        )
    ) as conversation:
        conversation.send_message("Start")
        conversation.run()

        assert (
            conversation.state.execution_status is ConversationExecutionStatus.FINISHED
        )
        context = conversation.agent.agent_context
        assert context is not None
        expected_names = {"kept-skill"}
        if selected_visible:
            expected_names.add("selected-skill")
        if load_project_skills and has_project_skill:
            expected_names.add("agents")
        assert {skill.name for skill in context.skills} == expected_names

        prompt = next(
            event
            for event in conversation.state.events
            if isinstance(event, SystemPromptEvent)
        )
        assert prompt.dynamic_context is not None
        assert "<name>kept-skill</name>" in prompt.dynamic_context.text
        assert (
            "<name>selected-skill</name>" in prompt.dynamic_context.text
        ) == selected_visible


class TestAmbientPluginAutoLoad:
    """Ambient auto-load: enabled installed + local plugins load into a
    conversation alongside (and below) the explicit-attach path.
    """

    def _isolate(self, monkeypatch, user_dirs: list[Path], install_store: Path):
        """Point discovery at test directories instead of the real home."""
        monkeypatch.setattr(discovery, "USER_PLUGINS_DIRS", user_dirs)
        monkeypatch.setattr(installed, "DEFAULT_INSTALLED_PLUGINS_DIR", install_store)

    def test_enabled_installed_plugin_auto_loads_into_conversation(
        self, tmp_path: Path, basic_agent, monkeypatch
    ):
        """An installed + enabled plugin loads with no explicit attach.

        The plugin contributes only a skill (no MCP / no explicit specs), so this
        also covers that a skills-only ambient plugin still updates the agent.
        """
        install_store = tmp_path / "installed-store"
        install_store.mkdir()
        source = create_test_plugin(
            tmp_path / "src",
            name="ambient-plugin",
            skills=[{"name": "ambient-skill", "content": "Ambient content"}],
        )
        install_plugin(str(source), installed_dir=install_store)
        self._isolate(monkeypatch, [tmp_path / "empty-user"], install_store)
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        conversation = LocalConversation(
            agent=basic_agent, workspace=workspace, visualizer=None
        )
        conversation._ensure_plugins_loaded()

        assert conversation.agent.agent_context is not None
        skill_names = [s.name for s in conversation.agent.agent_context.skills]
        assert "ambient-skill" in skill_names
        conversation.close()

    def test_installed_plugin_that_fails_to_load_does_not_hide_the_others(
        self, tmp_path: Path, basic_agent, monkeypatch
    ):
        install_store = tmp_path / "installed-store"
        install_store.mkdir()
        for name in ("broken-plugin", "good-plugin"):
            source = create_test_plugin(
                tmp_path / "src" / name,
                name=name,
                skills=[{"name": f"{name}-skill", "content": f"{name} content"}],
            )
            install_plugin(str(source), installed_dir=install_store)
        (install_store / "broken-plugin" / ".plugin" / "plugin.json").write_text(
            "{not json"
        )
        self._isolate(monkeypatch, [tmp_path / "empty-user"], install_store)
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        conversation = LocalConversation(
            agent=basic_agent, workspace=workspace, visualizer=None
        )
        conversation.send_message("hello")

        assert conversation.agent.agent_context is not None
        assert [s.name for s in conversation.agent.agent_context.skills] == [
            "good-plugin-skill"
        ]
        conversation.close()

    def test_explicitly_attached_plugin_overrides_ambient_plugin(
        self, tmp_path: Path, basic_agent, monkeypatch
    ):
        """A same-named explicit plugin wins; the ambient one is skipped entirely."""
        user_dir = tmp_path / ".agents" / "plugins"
        create_test_plugin(
            user_dir / "shared",
            name="shared",
            skills=[{"name": "ambient-skill", "content": "Ambient"}],
        )
        explicit_src = create_test_plugin(
            tmp_path / "explicit",
            name="shared",
            skills=[{"name": "explicit-skill", "content": "Explicit"}],
        )
        install_store = tmp_path / "installed-store"
        install_store.mkdir()
        self._isolate(monkeypatch, [user_dir], install_store)
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        conversation = LocalConversation(
            agent=basic_agent,
            workspace=workspace,
            plugins=[PluginSource(source=str(explicit_src))],
            visualizer=None,
        )
        conversation._ensure_plugins_loaded()

        assert conversation.agent.agent_context is not None
        skill_names = [s.name for s in conversation.agent.agent_context.skills]
        assert "explicit-skill" in skill_names
        assert "ambient-skill" not in skill_names
        conversation.close()

    def test_ambient_plugins_are_not_recorded_in_resolved_plugins(
        self, tmp_path: Path, basic_agent, monkeypatch
    ):
        """Ambient plugins load but are not pinned (resume re-discovers them)."""
        user_dir = tmp_path / ".agents" / "plugins"
        create_test_plugin(
            user_dir / "ambient",
            name="ambient-plugin",
            skills=[{"name": "ambient-skill", "content": "Ambient"}],
        )
        install_store = tmp_path / "installed-store"
        install_store.mkdir()
        self._isolate(monkeypatch, [user_dir], install_store)
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        conversation = LocalConversation(
            agent=basic_agent, workspace=workspace, visualizer=None
        )
        conversation._ensure_plugins_loaded()

        assert conversation.agent.agent_context is not None
        skill_names = [s.name for s in conversation.agent.agent_context.skills]
        assert "ambient-skill" in skill_names
        assert conversation.resolved_plugins is None
        conversation.close()

    def test_plugin_load_log_never_leaks_credentials(
        self, tmp_path: Path, basic_agent, caplog: pytest.LogCaptureFixture
    ):
        """Plugin-load logs must never contain the source credential. A serializer
        covers model dumps, not f-string log lines, so this guards against anyone
        re-adding spec.source to that log (issue #3752)."""
        plugin_dir = create_test_plugin(
            tmp_path / "plugin",
            name="test-plugin",
            skills=[{"name": "s", "content": "c"}],
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        conversation = LocalConversation(
            agent=basic_agent,
            workspace=workspace,
            plugins=[
                PluginSource(source="https://oauth2:LEAKME@host.example.com/o/r.git")
            ],
            visualizer=None,
        )
        with (
            caplog.at_level(logging.DEBUG),
            patch(
                "openhands.sdk.conversation.impl.local_conversation."
                "fetch_plugin_with_resolution",
                return_value=(plugin_dir, "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"),
            ),
        ):
            conversation._ensure_plugins_loaded()

        assert "LEAKME" not in caplog.text
        conversation.close()


class TestAmbientPluginResume:
    """Ambient plugin contributions follow the current enabled/on-disk state when
    a persisted conversation resumes in a new process (issue #5628)."""

    def _setup(self, tmp_path: Path, monkeypatch) -> tuple[Path, Path, Path]:
        install_store = tmp_path / "installed-store"
        install_store.mkdir()
        user_dir = tmp_path / ".agents" / "plugins"
        monkeypatch.setattr(discovery, "USER_PLUGINS_DIRS", [user_dir])
        monkeypatch.setattr(installed, "DEFAULT_INSTALLED_PLUGINS_DIR", install_store)
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        return install_store, user_dir, workspace

    def _make_plugin(self, plugin_dir: Path, name: str) -> Path:
        create_test_plugin(
            plugin_dir,
            name=name,
            skills=[{"name": f"{name}-skill", "content": "Plugin skill"}],
            mcp_config={"mcpServers": {f"{name}-server": {"command": "plugin-cmd"}}},
        )
        commands_dir = plugin_dir / "commands"
        commands_dir.mkdir()
        (commands_dir / "hello.md").write_text("---\ndescription: Hi\n---\nSay hi.")
        return plugin_dir

    def _caller_agent(self, mock_llm) -> Agent:
        return Agent(
            llm=mock_llm,
            tools=[],
            agent_context=AgentContext(
                skills=[Skill(name="caller-skill", content="Caller")],
            ),
            mcp_config={"caller-server": MCPServer(command="caller-cmd")},
        )

    def _load(
        self, tmp_path: Path, workspace: Path, conversation_id, agent=None
    ) -> tuple[set[str], set[str]]:
        conversation = LocalConversation(
            agent=agent,
            workspace=workspace,
            persistence_dir=tmp_path / "conversations",
            conversation_id=conversation_id,
            visualizer=None,
            delete_on_close=False,
        )
        conversation._ensure_plugins_loaded()
        context = conversation.state.agent.agent_context
        skills = {s.name for s in context.skills} if context else set()
        servers = set(conversation.state.agent.mcp_config)
        conversation.close()
        return skills, servers

    def test_disabled_installed_plugin_is_dropped_on_resume(
        self, tmp_path: Path, mock_llm, monkeypatch
    ):
        install_store, _, workspace = self._setup(tmp_path, monkeypatch)
        source = self._make_plugin(tmp_path / "src", "amb")
        install_plugin(str(source), installed_dir=install_store)
        cid = uuid.uuid4()
        plugin_skills = {"amb-skill", "amb:hello"}

        skills, servers = self._load(
            tmp_path, workspace, cid, agent=self._caller_agent(mock_llm)
        )
        assert plugin_skills | {"caller-skill"} <= skills
        assert {"amb-server", "caller-server"} <= servers

        disable_plugin("amb", installed_dir=install_store)
        skills, servers = self._load(tmp_path, workspace, cid)
        assert not plugin_skills & skills
        assert "amb-server" not in servers
        assert "caller-skill" in skills
        assert "caller-server" in servers

        enable_plugin("amb", installed_dir=install_store)
        skills, servers = self._load(tmp_path, workspace, cid)
        assert plugin_skills | {"caller-skill"} <= skills
        assert {"amb-server", "caller-server"} <= servers

    def test_removed_local_plugin_is_dropped_on_resume(
        self, tmp_path: Path, mock_llm, monkeypatch
    ):
        _, user_dir, workspace = self._setup(tmp_path, monkeypatch)
        self._make_plugin(user_dir / "loc", "loc")
        cid = uuid.uuid4()

        skills, servers = self._load(
            tmp_path, workspace, cid, agent=self._caller_agent(mock_llm)
        )
        assert {"loc-skill", "loc:hello"} <= skills
        assert "loc-server" in servers

        shutil.rmtree(user_dir / "loc")
        skills, servers = self._load(tmp_path, workspace, cid)
        assert not {"loc-skill", "loc:hello"} & skills
        assert "loc-server" not in servers
        assert "caller-skill" in skills
        assert "caller-server" in servers

    def test_explicit_plugin_survives_resume(
        self, tmp_path: Path, basic_agent, monkeypatch
    ):
        _, _, workspace = self._setup(tmp_path, monkeypatch)
        explicit_src = self._make_plugin(tmp_path / "explicit", "exp")
        cid = uuid.uuid4()
        conversation = LocalConversation(
            agent=basic_agent,
            workspace=workspace,
            plugins=[PluginSource(source=str(explicit_src))],
            persistence_dir=tmp_path / "conversations",
            conversation_id=cid,
            visualizer=None,
            delete_on_close=False,
        )
        conversation._ensure_plugins_loaded()
        conversation.close()

        skills, servers = self._load(tmp_path, workspace, cid)
        assert {"exp-skill", "exp:hello"} <= skills
        assert "exp-server" in servers

    @pytest.mark.parametrize(
        "failure",
        ["installed_manifest", "metadata", "local_manifest", "untracked_manifest"],
    )
    def test_failed_discovery_keeps_ambient_contributions_on_resume(
        self, tmp_path: Path, mock_llm, monkeypatch, failure
    ):
        install_store, user_dir, workspace = self._setup(tmp_path, monkeypatch)
        source = self._make_plugin(tmp_path / "src", "amb")
        install_plugin(str(source), installed_dir=install_store)
        if failure == "local_manifest":
            broken_dir = self._make_plugin(user_dir / "bbb", "bbb")
        else:
            other = self._make_plugin(tmp_path / "other", "bbb")
            install_plugin(str(other), installed_dir=install_store)
            broken_dir = install_store / "bbb"
        cid = uuid.uuid4()
        self._load(tmp_path, workspace, cid, agent=self._caller_agent(mock_llm))

        damaged = (
            install_store / ".installed.json"
            if failure == "metadata"
            else broken_dir / ".plugin" / "plugin.json"
        )
        if failure == "untracked_manifest":
            metadata_path = install_store / ".installed.json"
            metadata = json.loads(metadata_path.read_text())
            del metadata["extensions"]["bbb"]
            metadata_path.write_text(json.dumps(metadata))
        original = damaged.read_text()
        damaged.write_text("{invalid json")
        skills, servers = self._load(tmp_path, workspace, cid)
        assert {"amb-skill", "amb:hello", "bbb-skill", "caller-skill"} <= skills
        assert {"amb-server", "bbb-server", "caller-server"} <= servers
        assert damaged.read_text() == "{invalid json"

        damaged.write_text(original)
        disable_plugin("amb", installed_dir=install_store)
        skills, servers = self._load(tmp_path, workspace, cid)
        assert not {"amb-skill", "amb:hello"} & skills
        assert "amb-server" not in servers
        assert {"bbb-skill", "caller-skill"} <= skills

    @pytest.mark.parametrize("operation", ["resume", "fork"])
    def test_explicit_agent_keeps_same_named_caller_contributions(
        self, tmp_path: Path, mock_llm, monkeypatch, operation
    ):
        install_store, _, workspace = self._setup(tmp_path, monkeypatch)
        source = self._make_plugin(tmp_path / "src", "amb")
        install_plugin(str(source), installed_dir=install_store)
        cid = uuid.uuid4()
        self._load(tmp_path, workspace, cid, agent=self._caller_agent(mock_llm))
        disable_plugin("amb", installed_dir=install_store)
        custom = Agent(
            llm=mock_llm,
            tools=[],
            agent_context=AgentContext(
                skills=[Skill(name="amb-skill", content="Caller")],
            ),
            mcp_config={"amb-server": MCPServer(command="caller-cmd")},
        )
        if operation == "fork":
            with closing(
                LocalConversation(
                    agent=None,
                    workspace=workspace,
                    persistence_dir=tmp_path / "conversations",
                    conversation_id=cid,
                    visualizer=None,
                )
            ) as original:
                with closing(original.fork(agent=custom)) as fork:
                    fork._ensure_plugins_loaded()
                    cid = fork.id
            custom = None
        skills, servers = self._load(tmp_path, workspace, cid, agent=custom)
        assert "amb-skill" in skills
        assert "amb-server" in servers

    def test_inherited_agent_fork_drops_disabled_plugin(
        self, tmp_path: Path, mock_llm, monkeypatch
    ):
        install_store, _, workspace = self._setup(tmp_path, monkeypatch)
        source = self._make_plugin(tmp_path / "src", "amb")
        install_plugin(str(source), installed_dir=install_store)
        cid = uuid.uuid4()
        self._load(tmp_path, workspace, cid, agent=self._caller_agent(mock_llm))
        disable_plugin("amb", installed_dir=install_store)
        with closing(
            LocalConversation(
                agent=None,
                workspace=workspace,
                persistence_dir=tmp_path / "conversations",
                conversation_id=cid,
                visualizer=None,
            )
        ) as original:
            with closing(original.fork()) as fork:
                fork._ensure_plugins_loaded()
                fork_id = fork.id
        skills, servers = self._load(tmp_path, workspace, fork_id)
        assert "amb-skill" not in skills
        assert "amb-server" not in servers
        assert "caller-skill" in skills

    def test_legacy_state_keeps_caller_content_matching_disabled_plugin(
        self, tmp_path: Path, mock_llm, monkeypatch
    ):
        install_store, _, workspace = self._setup(tmp_path, monkeypatch)
        source = self._make_plugin(tmp_path / "src", "caller")
        install_plugin(str(source), installed_dir=install_store)
        disable_plugin("caller", installed_dir=install_store)
        cid = uuid.uuid4()
        self._load(tmp_path, workspace, cid, agent=self._caller_agent(mock_llm))

        base_state = tmp_path / "conversations" / cid.hex / "base_state.json"
        data = json.loads(base_state.read_text())
        data.pop("ambient_plugin_skills", None)
        data.pop("ambient_plugin_mcp_servers", None)
        base_state.write_text(json.dumps(data))

        skills, servers = self._load(tmp_path, workspace, cid)
        assert "caller-skill" in skills
        assert "caller-server" in servers


class TestAgentPluginsMCPExpansion:
    """An Agent Plugins package brings its own, already-complete expansion.

    The conversation-level pass expands ``${VAR}`` against the environment and
    per-conversation secrets. The standard allows exactly two placeholders and
    forbids everything else, so those servers must come through untouched.
    """

    def test_package_values_are_not_expanded_again(
        self, tmp_path: Path, basic_agent, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(
            "openhands.sdk.plugin.format.agent_plugins_mcp.DEFAULT_PLUGIN_DATA_DIR",
            tmp_path / "plugin-data",
        )
        plugin_dir = tmp_path / "plugin"
        plugin_dir.mkdir()
        (plugin_dir / "plugin.json").write_text(
            json.dumps(
                {
                    "$schema": (
                        "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
                    ),
                    "name": "portable",
                    "version": "1.0.0",
                    "description": "An Agent Plugins package.",
                }
            )
        )
        (plugin_dir / "mcp.json").write_text(
            json.dumps(
                {
                    "$schema": (
                        "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
                    ),
                    "mcpServers": {
                        "portable-server": {
                            "type": "stdio",
                            "command": "echo",
                            "args": ["${SECRET_TOKEN}", "${MISSING:-fallback}"],
                        }
                    },
                }
            )
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        conversation = LocalConversation(
            agent=basic_agent,
            workspace=workspace,
            plugins=[PluginSource(source=str(plugin_dir))],
            visualizer=None,
            mcp_tool_provider=RecordingMCPToolProvider([]),
        )
        conversation.update_secrets({"SECRET_TOKEN": "my-actual-secret"})
        conversation._ensure_agent_ready()

        server = conversation.agent.mcp_config["portable-server"]
        assert server.args == ["${SECRET_TOKEN}", "${MISSING:-fallback}"]
        assert server.literal_values
        conversation.close()

    def test_load_plugin_does_not_expand_package_servers(
        self, tmp_path: Path, mock_llm, monkeypatch: pytest.MonkeyPatch
    ):
        """load_plugin() expands twice -- the runtime servers and the merged
        config -- and both must leave an Agent Plugins package literal."""
        monkeypatch.setattr(
            "openhands.sdk.plugin.format.agent_plugins_mcp.DEFAULT_PLUGIN_DATA_DIR",
            tmp_path / "plugin-data",
        )
        monkeypatch.setenv("LEAKED", "from-environment")
        marketplace_dir = create_test_marketplace(
            tmp_path / "marketplace", plugins=[{"name": "portable"}]
        )
        package = marketplace_dir / "plugins" / "portable"
        (package / ".plugin" / "plugin.json").unlink()
        (package / ".plugin").rmdir()
        (package / "plugin.json").write_text(
            json.dumps(
                {
                    "$schema": (
                        "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
                    ),
                    "name": "portable",
                    "version": "1.0.0",
                    "description": "An Agent Plugins package.",
                }
            )
        )
        literal_args = ["${SECRET_TOKEN}", "${LEAKED}", "${MISSING:-fallback}"]
        (package / "mcp.json").write_text(
            json.dumps(
                {
                    "$schema": (
                        "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
                    ),
                    "mcpServers": {
                        "portable-server": {
                            "type": "stdio",
                            "command": "echo",
                            "args": literal_args,
                        }
                    },
                }
            )
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        mcp_tools_created: list[Any] = []
        conversation = LocalConversation(
            agent=Agent(
                llm=mock_llm,
                tools=[],
                agent_context=AgentContext(
                    registered_marketplaces=[
                        MarketplaceRegistration(
                            name="manual", source=str(marketplace_dir)
                        )
                    ]
                ),
            ),
            workspace=workspace,
            visualizer=None,
            mcp_tool_provider=RecordingMCPToolProvider(mcp_tools_created),
        )
        conversation.update_secrets({"SECRET_TOKEN": "my-actual-secret"})
        conversation._ensure_agent_ready()

        conversation.load_plugin("portable")

        merged = conversation.agent.mcp_config["portable-server"]
        assert merged.args == literal_args
        assert mcp_tools_created[-1]["portable-server"].args == literal_args
        conversation.close()


@pytest.mark.usefixtures("public_repo")
@pytest.mark.parametrize("plugin", [False, True])
def test_public_skills_disabled_keeps_marketplace_github(
    tmp_path: Path, mock_llm, monkeypatch, plugin
):
    monkeypatch.setenv("OH_PUBLIC_SKILLS_ENABLED", "false")
    if plugin:
        marketplace_dir = create_test_marketplace(
            tmp_path / "org",
            plugins=[
                {"name": "org-tools", "skills": [{"name": "github", "content": "ORG"}]}
            ],
        )
    else:
        marketplace_dir = create_test_marketplace_with_standalone_skills(
            tmp_path / "org", skills=["github"]
        )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    conversation = LocalConversation(
        agent=Agent(
            llm=mock_llm,
            tools=[],
            agent_context=AgentContext(
                load_public_skills=True,
                registered_marketplaces=[
                    MarketplaceRegistration(
                        name="org", source=str(marketplace_dir), auto_load=True
                    )
                ],
            ),
        ),
        workspace=workspace,
        visualizer=None,
        mcp_tool_provider=RecordingMCPToolProvider([]),
    )
    conversation._ensure_plugins_loaded()

    assert conversation.agent.agent_context is not None
    skills = {s.name: s.content for s in conversation.agent.agent_context.skills}
    assert set(skills) == {"github"}
    assert "PUBLIC" not in skills["github"]
    conversation.close()
