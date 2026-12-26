import uuid
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from pydantic import SecretStr

from openhands.sdk import LLM, Agent
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.hooks.config import HookConfig, HookDefinition, HookMatcher
from openhands.sdk.llm.llm_profile_store import LLMProfileStore
from openhands.sdk.subagent.registry import (
    _reset_registry_for_tests,
    register_agent,
)
from openhands.sdk.subagent.schema import AgentDefinition
from openhands.tools.preset import register_builtins_agents
from openhands.tools.task.manager import (
    Task,
    TaskManager,
    TaskStatus,
)


def _make_llm() -> LLM:
    return LLM(
        model="gpt-4o",
        api_key=SecretStr("test-key"),
        usage_id="test-llm",
    )


def _make_profile_store(base_dir: Path, profiles: dict[str, str]) -> LLMProfileStore:
    """Save one LLM profile per name -> model mapping into a store."""
    store = LLMProfileStore(base_dir=base_dir / "profiles")
    for name, model in profiles.items():
        store.save(
            name,
            LLM(model=model, api_key=SecretStr(f"{name}-key"), usage_id=name),
            include_secrets=True,
        )
    return store


def _make_parent_conversation(
    tmp_path: Path,
    persistence_dir: str | Path | None = None,
) -> LocalConversation:
    """Create a real (minimal) parent conversation for the manager."""
    llm = _make_llm()
    agent = Agent(llm=llm, tools=[])
    return LocalConversation(
        agent=agent,
        workspace=str(tmp_path),
        visualizer=None,
        delete_on_close=False,
        persistence_dir=persistence_dir,
    )


def _manager_with_parent(
    tmp_path: Path,
    persistence_dir: str | Path | None = None,
) -> tuple[TaskManager, LocalConversation]:
    """Return a TaskManager whose parent conversation is already set."""
    manager = TaskManager()
    parent = _make_parent_conversation(tmp_path, persistence_dir=persistence_dir)
    manager._ensure_parent(parent)
    return manager, parent


class TestTaskStatusEnum:
    def test_all_values(self):
        assert TaskStatus.RUNNING == "running"
        assert TaskStatus.COMPLETED == "completed"
        assert TaskStatus.ERROR == "error"

    def test_is_str_enum(self):
        assert isinstance(TaskStatus.RUNNING, str)
        assert f"status={TaskStatus.RUNNING}" == "status=running"


class TestTaskState:
    """Tests for TaskState"""

    def test_initial_state(self):
        """TaskState should start with 'running' status."""
        state = Task(
            id="test_1",
            conversation=None,
            status=TaskStatus.RUNNING,
            conversation_id=uuid.uuid4(),
        )
        assert state.status == "running"
        assert state.result is None
        assert state.error is None

    @pytest.mark.parametrize("result", ["Done!", ""])
    def test_set_completed(self, result):
        """set_completed should update status and result."""
        state = Task(
            id="test_1",
            conversation=None,
            status=TaskStatus.RUNNING,
            conversation_id=uuid.uuid4(),
        )
        state.set_result(result)
        assert state.status == "completed"
        assert state.result == result
        assert state.error is None

    def test_set_error(self):
        """set_error should update status, error, and result."""
        state = Task(
            id="test_1",
            conversation=None,
            status=TaskStatus.RUNNING,
            conversation_id=uuid.uuid4(),
        )
        state.set_error("Something went wrong")
        assert state.status == "error"
        assert state.error == "Something went wrong"
        assert state.result is None


class TestTaskManager:
    """Tests for TaskManager."""

    def setup_method(self):
        _reset_registry_for_tests()

    def teardown_method(self):
        _reset_registry_for_tests()

    def test_init_defaults(self):
        """Manager should initialize with correct defaults."""
        manager = TaskManager()
        assert len(manager._tasks) == 0
        assert manager._parent_conversation is None

    def test_persistence_dir_none_at_init(self):
        manager = TaskManager()
        assert manager._persistence_dir is None

    def test_generate_task_id(self):
        """Generated task IDs should be unique and prefixed."""
        manager = TaskManager()

        tasks_ids: list[str] = []
        for j in range(10):
            id_, _ = manager._generate_ids()
            tasks_ids.append(id_)
            manager._tasks[id_] = Task(
                id=id_,
                conversation=None,
                status=TaskStatus.RUNNING,
                conversation_id=uuid.uuid4(),
            )
            assert id_.startswith("task_")

        assert len(tasks_ids) == len(set(tasks_ids))

    def test_parent_conversation_raises_before_set(self):
        """Accessing parent_conversation before first call should raise."""
        manager = TaskManager()
        with pytest.raises(RuntimeError, match="Parent conversation not set"):
            _ = manager.parent_conversation

    def test_ensure_parent_sets_once(self):
        """_ensure_parent should only set the parent on the first call."""
        manager = TaskManager()
        conv1 = MagicMock()
        conv2 = MagicMock()

        manager._ensure_parent(conv1)
        assert manager._parent_conversation is conv1

        manager._ensure_parent(conv2)
        # Still the first one
        assert manager._parent_conversation is conv1

    def test_returns_running_task_state(self, tmp_path):
        manager, _ = _manager_with_parent(tmp_path)
        register_builtins_agents()

        task = manager._create_task(
            subagent_type="general-purpose",
            description="test task",
        )
        assert isinstance(task, Task)
        assert task.status == TaskStatus.RUNNING
        assert task.id.startswith("task_")
        assert task.conversation is not None
        assert task.result is None
        assert task.error is None

    def test_registers_uuid(self, tmp_path):
        manager, _ = _manager_with_parent(tmp_path)
        register_builtins_agents()

        task = manager._create_task(subagent_type="general-purpose", description=None)
        assert task.id in manager._tasks
        assert isinstance(manager._tasks[task.id].conversation_id, uuid.UUID)

    def test_create_task_uses_parent_max_iteration_when_factory_is_none(self, tmp_path):
        """Fallback to parent's max_iteration_per_run when factory has none."""
        register_builtins_agents()
        llm = _make_llm()
        agent = Agent(llm=llm, tools=[])
        parent = LocalConversation(
            agent=agent,
            workspace=str(tmp_path),
            visualizer=None,
            delete_on_close=False,
            max_iteration_per_run=100,
        )
        manager = TaskManager()
        manager._ensure_parent(parent)

        task = manager._create_task(subagent_type="default", description=None)
        assert task.conversation is not None
        assert task.conversation.max_iteration_per_run == 100

    def test_create_task_prefers_factory_max_iteration_over_parent(self, tmp_path):
        """Factory definition max_iteration_per_run takes precedence over parent."""
        from openhands.sdk.subagent.registry import agent_definition_to_factory

        agent_def = AgentDefinition(
            name="limited_agent",
            description="Agent with iteration limit",
            model="inherit",
            tools=[],
            system_prompt="You are limited.",
            max_iteration_per_run=50,
        )
        factory_func = agent_definition_to_factory(agent_def)
        register_agent(
            name="limited_agent",
            factory_func=factory_func,
            description=agent_def,
        )

        llm = _make_llm()
        agent = Agent(llm=llm, tools=[])
        parent = LocalConversation(
            agent=agent,
            workspace=str(tmp_path),
            visualizer=None,
            delete_on_close=False,
            max_iteration_per_run=200,
        )
        manager = TaskManager()
        manager._ensure_parent(parent)

        task = manager._create_task(subagent_type="limited_agent", description=None)
        assert task.conversation is not None
        assert task.conversation.max_iteration_per_run == 50

    def test_resume_unknown_task_raises(self, tmp_path):
        manager, _ = _manager_with_parent(tmp_path)
        with pytest.raises(ValueError, match="not found"):
            manager._resume_task(
                resume="task_nonexistent", subagent_type="general-purpose"
            )

    def test_resume_after_evict(self, tmp_path):
        """A task that was created, evicted, and then resumed should work."""
        manager, _ = _manager_with_parent(tmp_path)
        register_builtins_agents()

        # Create and evict a task (simulating a completed first run)
        task = manager._create_task(subagent_type="general-purpose", description=None)
        original_id = task.id
        original_uuid = task.conversation_id
        manager._evict_task(task)
        assert original_id in manager._tasks

        # Resume it
        resumed = manager._resume_task(
            resume=original_id, subagent_type="general-purpose"
        )
        assert resumed.id == original_id
        assert resumed.conversation_id == original_uuid
        assert resumed.status == TaskStatus.RUNNING
        assert resumed.conversation is not None
        assert resumed.conversation.state.id == original_uuid

    def test_default_agent_type(self, tmp_path):
        """'default' should return an agent without raising."""
        manager, _ = _manager_with_parent(tmp_path)
        register_builtins_agents()
        agent = manager._get_sub_agent("general-purpose")
        assert isinstance(agent, Agent)
        assert agent.llm.stream is False

    def test_registered_agent_type(self, tmp_path):
        """A registered factory should produce the correct agent."""
        factory_called_with: list[LLM] = []

        def factory(llm: LLM) -> Agent:
            factory_called_with.append(llm)
            return Agent(llm=llm, tools=[])

        register_agent(
            name="test_expert",
            factory_func=factory,
            description="test",
        )

        manager, _ = _manager_with_parent(tmp_path)
        agent = manager._get_sub_agent("test_expert")
        assert isinstance(agent, Agent)
        assert len(factory_called_with) == 1
        assert factory_called_with[0].stream is False

    def test_unknown_agent_type_raises(self, tmp_path):
        manager, _ = _manager_with_parent(tmp_path)
        with pytest.raises(ValueError, match="Unknown agent"):
            manager._get_sub_agent("nonexistent_agent")

    def test_close(self, tmp_path):
        manager, _ = _manager_with_parent(tmp_path)
        assert manager._persistence_dir is not None
        assert manager._persistence_dir.exists()

        manager._tasks["tasks_123"] = Task(
            id="tasks_123",
            conversation_id=uuid.uuid4(),
            status=TaskStatus.RUNNING,
        )

        manager.close()

        assert not manager._persistence_dir.exists()
        assert len(manager._tasks) == 0

    def test_returns_local_conversation(self, tmp_path):
        manager, _ = _manager_with_parent(tmp_path)
        register_builtins_agents()
        task_id, conversation_id = manager._generate_ids()
        agent = manager._get_sub_agent("general-purpose")

        conv = manager._get_conversation(
            description="quiz",
            task_id=task_id,
            subagent_type="default",
            worker_agent=agent,
            max_iteration_per_run=500,
            conversation_id=conversation_id,
        )
        assert isinstance(conv, LocalConversation)
        assert conv.max_iteration_per_run == 500

    def test_persistence_dir_is_tmp_dir(self, tmp_path):
        manager, _ = _manager_with_parent(tmp_path)
        register_builtins_agents()
        task_id, conversation_id = manager._generate_ids()
        agent = manager._get_sub_agent("general-purpose")

        conv = manager._get_conversation(
            description=None,
            max_iteration_per_run=500,
            task_id=task_id,
            subagent_type="default",
            worker_agent=agent,
            conversation_id=conversation_id,
        )
        # The conversation's persistence dir should be under the manager's tmp_dir
        persistence_dir = conv.state.persistence_dir
        assert persistence_dir is not None
        conv_persistence = Path(persistence_dir)
        assert str(conv_persistence).startswith(str(manager._persistence_dir))

    def test_no_visualizer_when_parent_has_none(self, tmp_path):
        manager, _ = _manager_with_parent(tmp_path)
        register_builtins_agents()
        task_id, conversation_id = manager._generate_ids()
        agent = manager._get_sub_agent("general-purpose")

        conv = manager._get_conversation(
            description="test",
            max_iteration_per_run=500,
            task_id=task_id,
            subagent_type="default",
            conversation_id=conversation_id,
            worker_agent=agent,
        )
        assert conv._visualizer is None

    def test_sub_agents_inherit_parent_prompt_cache_key(self, tmp_path):
        """Sibling sub-agents share the parent's OpenAI prefix-cache shard."""
        manager, parent = _manager_with_parent(tmp_path)
        register_builtins_agents()
        parent_key = str(parent.state.id)

        sub_keys = []
        for _ in range(2):
            task_id, conversation_id = manager._generate_ids()
            agent = manager._get_sub_agent("general-purpose")
            conv = manager._get_conversation(
                description=None,
                max_iteration_per_run=500,
                task_id=task_id,
                subagent_type="default",
                conversation_id=conversation_id,
                worker_agent=agent,
            )
            sub_keys.append(conv.get_llm_call_context().prompt_cache_key)

        assert sub_keys == [parent_key, parent_key]

    def test_resumed_sub_agent_keeps_parent_prompt_cache_key(self, tmp_path):
        """A resumed task stays on the parent's prefix-cache shard (#6655)."""
        manager, parent = _manager_with_parent(tmp_path)
        register_builtins_agents()

        task = manager._create_task(subagent_type="general-purpose", description=None)
        manager._evict_task(task)
        resumed = manager._resume_task(resume=task.id, subagent_type="general-purpose")

        assert resumed.conversation is not None
        assert resumed.conversation.get_llm_call_context().prompt_cache_key == str(
            parent.state.id
        )

    def test_marks_conversation_as_delegate_with_linking_metadata(self, tmp_path):
        """A sub-agent conversation must be built inside a detached trace,
        tagged with the originating task_id/subagent_type (software-agent-sdk#4365).
        Exercises the real `detached_delegate_context`, not a mock of it."""
        from openhands.sdk.observability import laminar as lam

        manager, parent = _manager_with_parent(tmp_path)
        register_builtins_agents()
        task_id, conversation_id = manager._generate_ids()
        agent = manager._get_sub_agent("general-purpose")

        with (
            patch("lmnr.Laminar") as mock_laminar,
            patch(
                "openhands.sdk.conversation.base.start_root_span",
                return_value=None,
            ) as mock_start_root_span,
        ):
            mock_laminar.get_laminar_span_context.return_value = None
            lam._observability_enabled = True
            try:
                manager._get_conversation(
                    description="test",
                    max_iteration_per_run=500,
                    task_id=task_id,
                    subagent_type="general-purpose",
                    conversation_id=conversation_id,
                    worker_agent=agent,
                )
            finally:
                lam._observability_enabled = False

        mock_start_root_span.assert_called_once()
        kwargs = mock_start_root_span.call_args.kwargs
        assert kwargs["tags"] == ["delegate"]
        assert kwargs["metadata"] == {
            "is_delegate": True,
            "task_id": task_id,
            "subagent_type": "general-purpose",
            "parent_session_id": str(parent.state.id),
        }

    def test_resume_task_marks_conversation_as_delegate(self, tmp_path):
        """Resuming a task must also build a detached, delegate-tagged trace."""
        from openhands.sdk.observability import laminar as lam

        manager, parent = _manager_with_parent(tmp_path)
        register_builtins_agents()

        task = manager._create_task(subagent_type="general-purpose", description=None)
        manager._evict_task(task)

        with (
            patch("lmnr.Laminar") as mock_laminar,
            patch(
                "openhands.sdk.conversation.base.start_root_span",
                return_value=None,
            ) as mock_start_root_span,
        ):
            mock_laminar.get_laminar_span_context.return_value = None
            lam._observability_enabled = True
            try:
                manager._resume_task(resume=task.id, subagent_type="general-purpose")
            finally:
                lam._observability_enabled = False

        mock_start_root_span.assert_called_once()
        kwargs = mock_start_root_span.call_args.kwargs
        assert kwargs["tags"] == ["delegate"]
        assert kwargs["metadata"] == {
            "is_delegate": True,
            "task_id": task.id,
            "subagent_type": "general-purpose",
            "parent_session_id": str(parent.state.id),
        }

    def test_delegate_metadata_includes_parent_span_link(self, tmp_path):
        """When a parent span is active, its trace_id/span_id/tool_call_id must
        be merged into the delegate's observability metadata."""
        from types import SimpleNamespace

        from openhands.sdk.observability import laminar as lam

        manager, parent = _manager_with_parent(tmp_path)
        register_builtins_agents()
        task_id, conversation_id = manager._generate_ids()
        agent = manager._get_sub_agent("general-purpose")

        parent_ctx = SimpleNamespace(
            trace_id="11111111-1111-1111-1111-111111111111",
            span_id="22222222-2222-2222-2222-222222222222",
            metadata={"tool_call_id": "call_abc123"},
        )

        with (
            patch("lmnr.Laminar") as mock_laminar,
            patch(
                "openhands.sdk.conversation.base.start_root_span",
                return_value=None,
            ) as mock_start_root_span,
        ):
            mock_laminar.get_laminar_span_context.return_value = parent_ctx
            lam._observability_enabled = True
            try:
                manager._get_conversation(
                    description="test",
                    max_iteration_per_run=500,
                    task_id=task_id,
                    subagent_type="general-purpose",
                    conversation_id=conversation_id,
                    worker_agent=agent,
                )
            finally:
                lam._observability_enabled = False

        kwargs = mock_start_root_span.call_args.kwargs
        assert kwargs["metadata"] == {
            "is_delegate": True,
            "task_id": task_id,
            "subagent_type": "general-purpose",
            "parent_session_id": str(parent.state.id),
            "delegate.parent_trace_id": str(parent_ctx.trace_id),
            "delegate.parent_span_id": str(parent_ctx.span_id),
            "tool_call_id": "call_abc123",
        }


class TestTaskManagerLLMProfile:
    """Tests for the per-call llm_profile override on task creation/resume.

    The conftest redirects the default profile-store dir to ``tmp_path``, so
    ``_make_profile_store(tmp_path, ...)`` writes exactly where the parent
    conversation's store (and the registry's cached getter) resolves.
    """

    def setup_method(self):
        _reset_registry_for_tests()

    def teardown_method(self):
        _reset_registry_for_tests()

    def test_create_task_with_llm_profile(self, tmp_path):
        """A saved profile's LLM replaces the parent-inherited one."""
        manager, parent = _manager_with_parent(tmp_path)
        register_builtins_agents()
        _make_profile_store(tmp_path, {"fast": "fast-model"})
        parent_model = parent.agent.llm.model
        parent_metrics = parent.agent.llm.metrics

        task = manager._create_task(
            subagent_type="general-purpose",
            description=None,
            llm_profile="fast",
        )

        assert task.llm_profile == "fast"
        assert task.conversation is not None
        assert task.conversation.agent.llm.model == "fast-model"
        assert task.conversation.agent.llm.stream is False
        assert task.conversation.agent.llm.metrics is not parent_metrics
        assert parent.agent.llm.model == parent_model
        assert "profile:fast" not in parent.llm_registry.list_usage_ids()

    def test_create_task_unknown_profile_raises(self, tmp_path):
        """Unknown profiles raise before any task state is created."""
        manager, _ = _manager_with_parent(tmp_path)
        register_builtins_agents()
        _make_profile_store(tmp_path, {"fast": "fast-model"})

        with pytest.raises(FileNotFoundError, match="not found") as excinfo:
            manager._create_task(
                subagent_type="general-purpose",
                description=None,
                llm_profile="missing",
            )

        assert "fast" in str(excinfo.value)  # available profiles are listed
        assert len(manager._tasks) == 0

    def test_definition_model_conflicts_with_llm_profile(self, tmp_path):
        """A definition-owned model must not silently ignore ``llm_profile``."""
        from openhands.sdk.subagent.registry import agent_definition_to_factory

        agent_def = AgentDefinition(
            name="pinned_agent",
            description="Agent with its own model profile",
            model="pinned",
            tools=[],
            system_prompt="You are pinned.",
        )
        register_agent(
            name="pinned_agent",
            factory_func=agent_definition_to_factory(agent_def),
            description=agent_def,
        )

        manager, _ = _manager_with_parent(tmp_path)
        _make_profile_store(tmp_path, {"pinned": "pinned-model"})

        with pytest.raises(ValueError, match="already selects model profile 'pinned'"):
            manager._create_task(
                subagent_type="pinned_agent",
                description=None,
                llm_profile="typo-does-not-exist",
            )

        assert len(manager._tasks) == 0

    def test_subscription_profile_keeps_worker_condenser(self, tmp_path):
        """Subscription workers retain the factory's supported condenser."""
        manager, parent = _manager_with_parent(tmp_path)
        register_builtins_agents()
        subscription_llm = _make_llm()
        subscription_llm.is_subscription = True

        with patch.object(parent, "load_profile_llm", return_value=subscription_llm):
            task = manager._create_task(
                subagent_type="general-purpose",
                description=None,
                llm_profile="subscription",
            )

        assert task.conversation is not None
        assert task.conversation.agent.llm.is_subscription is True
        condenser = task.conversation.agent.condenser
        assert isinstance(condenser, LLMSummarizingCondenser)
        assert condenser.llm.is_subscription is True

    def test_resume_with_llm_profile(self, tmp_path):
        """Resuming with llm_profile rebuilds the worker on that profile."""
        manager, _ = _manager_with_parent(tmp_path)
        register_builtins_agents()
        _make_profile_store(tmp_path, {"fast": "fast-model"})

        task = manager._create_task(subagent_type="general-purpose", description=None)
        original_id = task.id
        manager._evict_task(task)

        resumed = manager._resume_task(
            resume=original_id,
            subagent_type="general-purpose",
            llm_profile="fast",
        )

        assert resumed.id == original_id
        assert resumed.llm_profile == "fast"
        assert resumed.conversation is not None
        assert resumed.conversation.agent.llm.model == "fast-model"
        assert resumed.conversation.agent.llm.stream is False

    def test_resume_definition_model_conflicts_with_llm_profile(self, tmp_path):
        """Resume reports a definition/profile conflict without mutating state."""
        from openhands.sdk.subagent.registry import agent_definition_to_factory

        manager, _ = _manager_with_parent(tmp_path)
        register_builtins_agents()
        _make_profile_store(
            tmp_path,
            {"fast": "fast-model", "pinned": "pinned-model"},
        )
        task = manager._create_task(
            subagent_type="general-purpose",
            description=None,
            llm_profile="fast",
        )
        manager._evict_task(task)

        agent_def = AgentDefinition(
            name="pinned_agent",
            description="Agent with its own model profile",
            model="pinned",
            tools=["terminal", "file_editor", "task_tracker"],
            system_prompt="You are pinned.",
        )
        register_agent(
            name="pinned_agent",
            factory_func=agent_definition_to_factory(agent_def),
            description=agent_def,
        )

        with pytest.raises(ValueError, match="already selects model profile 'pinned'"):
            manager._resume_task(
                resume=task.id,
                subagent_type="pinned_agent",
                llm_profile="ignored-missing-profile",
            )

        assert manager._tasks[task.id].llm_profile == "fast"
        assert manager._tasks[task.id].conversation is None

    def test_resume_definition_model_discards_stored_profile(self, tmp_path):
        """A pinned definition replaces a stored inherited-model profile."""
        from openhands.sdk.subagent.registry import agent_definition_to_factory

        manager, _ = _manager_with_parent(tmp_path)
        register_builtins_agents()
        _make_profile_store(
            tmp_path,
            {"fast": "fast-model", "pinned": "pinned-model"},
        )
        task = manager._create_task(
            subagent_type="general-purpose",
            description=None,
            llm_profile="fast",
        )
        manager._evict_task(task)

        agent_def = AgentDefinition(
            name="pinned_agent",
            description="Agent with its own model profile",
            model="pinned",
            tools=["terminal", "file_editor", "task_tracker"],
            system_prompt="You are pinned.",
        )
        register_agent(
            name="pinned_agent",
            factory_func=agent_definition_to_factory(agent_def),
            description=agent_def,
        )

        resumed = manager._resume_task(
            resume=task.id,
            subagent_type="pinned_agent",
        )

        assert resumed.llm_profile is None
        assert resumed.conversation is not None
        assert resumed.conversation.agent.llm.model == "pinned-model"

    def test_resume_without_profile_keeps_original(self, tmp_path):
        """A bare resume keeps the profile the task was created with."""
        manager, _ = _manager_with_parent(tmp_path)
        register_builtins_agents()
        _make_profile_store(tmp_path, {"fast": "fast-model"})

        task = manager._create_task(
            subagent_type="general-purpose", description=None, llm_profile="fast"
        )
        original_id = task.id
        manager._evict_task(task)

        resumed = manager._resume_task(
            resume=original_id, subagent_type="general-purpose"
        )

        assert resumed.llm_profile == "fast"
        assert resumed.conversation is not None
        assert resumed.conversation.agent.llm.model == "fast-model"

    def test_resume_after_profile_removed_returns_clear_error(self, tmp_path):
        """A bare resume fails clearly if its stored profile was removed."""
        manager, _ = _manager_with_parent(tmp_path)
        register_builtins_agents()
        store = _make_profile_store(tmp_path, {"fast": "fast-model"})

        task = manager._create_task(
            subagent_type="general-purpose", description=None, llm_profile="fast"
        )
        manager._evict_task(task)
        store.delete("fast")

        with pytest.raises(FileNotFoundError, match="Profile `fast` not found"):
            manager._resume_task(
                resume=task.id,
                subagent_type="general-purpose",
            )

        assert manager._tasks[task.id].llm_profile == "fast"
        assert manager._tasks[task.id].conversation is None

    def test_resume_with_explicit_profile_overrides_stored(self, tmp_path):
        """An explicit resume-time profile replaces the stored one for later
        bare resumes."""
        manager, _ = _manager_with_parent(tmp_path)
        register_builtins_agents()
        _make_profile_store(tmp_path, {"fast": "fast-model", "slow": "slow-model"})

        task = manager._create_task(
            subagent_type="general-purpose", description=None, llm_profile="fast"
        )
        original_id = task.id
        manager._evict_task(manager._tasks[original_id])

        resumed = manager._resume_task(
            resume=original_id,
            subagent_type="general-purpose",
            llm_profile="slow",
        )
        assert resumed.llm_profile == "slow"
        assert resumed.conversation is not None
        assert resumed.conversation.agent.llm.model == "slow-model"

        manager._evict_task(manager._tasks[original_id])
        resumed_again = manager._resume_task(
            resume=original_id, subagent_type="general-purpose"
        )
        assert resumed_again.llm_profile == "slow"
        assert resumed_again.conversation is not None
        assert resumed_again.conversation.agent.llm.model == "slow-model"

    def test_resume_after_inherit_created_still_inherits(self, tmp_path):
        """A task created without llm_profile keeps inheriting the parent
        model on bare resumes."""
        manager, _ = _manager_with_parent(tmp_path)
        register_builtins_agents()

        task = manager._create_task(subagent_type="general-purpose", description=None)
        original_id = task.id
        manager._evict_task(task)

        resumed = manager._resume_task(
            resume=original_id, subagent_type="general-purpose"
        )

        assert resumed.llm_profile is None
        assert resumed.conversation is not None
        assert resumed.conversation.agent.llm.model == "gpt-4o"


def _make_task_with_mock_conv(task_id: str, **conv_kwargs) -> Task:
    """Create a Task with a MagicMock conversation, bypassing Pydantic validation."""
    mock_conv = MagicMock(**conv_kwargs)
    # Default to a FINISHED run; a non-FINISHED status is now surfaced as an error,
    # so override state.execution_status to test stuck/paused paths.
    mock_conv.state.execution_status = ConversationExecutionStatus.FINISHED
    return Task.model_construct(
        id=task_id,
        conversation_id=uuid.uuid4(),
        conversation=mock_conv,
        status=TaskStatus.RUNNING,
        result=None,
        error=None,
    )


class TestRunTask:
    """Tests for TaskManager._run_task."""

    def setup_method(self):
        _reset_registry_for_tests()

    def teardown_method(self):
        _reset_registry_for_tests()

    def test_raises_when_conversation_is_none(self, tmp_path):
        """_run_task should raise RuntimeError if the task has no conversation."""
        manager, _ = _manager_with_parent(tmp_path)
        task = Task(
            id="task_00000001",
            conversation_id=uuid.uuid4(),
            conversation=None,
            status=TaskStatus.RUNNING,
        )
        with pytest.raises(RuntimeError, match="has no conversation"):
            manager._run_task(task=task, prompt="do something")

    @patch(
        "openhands.tools.task.manager.get_agent_final_response",
        return_value="task result",
    )
    def test_successful_run_sets_result(self, mock_get_response, tmp_path):
        """A successful run should set status to COMPLETED and populate result."""
        manager, _ = _manager_with_parent(tmp_path)

        task = _make_task_with_mock_conv("task_00000001")
        manager._tasks[task.id] = task

        result = manager._run_task(task=task, prompt="do something")

        assert result.status == TaskStatus.COMPLETED
        assert result.result == "task result"
        assert result.error is None
        conversation = task.conversation
        assert conversation is not None
        conversation.send_message.assert_called_once_with(  # type: ignore[attr-defined]
            "do something", sender=None
        )
        conversation.run.assert_called_once()  # type: ignore[attr-defined]

    @patch(
        "openhands.tools.task.manager.get_agent_final_response",
        return_value="task result",
    )
    def test_run_evicts_conversation_after_success(self, mock_get_response, tmp_path):
        """After a successful run, the task's conversation should be evicted."""
        manager, _ = _manager_with_parent(tmp_path)

        task = _make_task_with_mock_conv("task_00000001")
        mock_conv = task.conversation
        manager._tasks[task.id] = task

        manager._run_task(task=task, prompt="do something")

        # After eviction, the stored task should have no conversation
        assert manager._tasks[task.id].conversation is None
        assert mock_conv is not None
        mock_conv.pause.assert_called_once()  # type: ignore[attr-defined]
        mock_conv.close.assert_called_once()  # type: ignore[attr-defined]

    def test_run_sets_error_on_exception(self, tmp_path):
        """If the conversation raises, the task should be set to ERROR."""
        manager, _ = _manager_with_parent(tmp_path)

        task = _make_task_with_mock_conv(
            "task_00000001", **{"run.side_effect": RuntimeError("agent exploded")}
        )
        manager._tasks[task.id] = task

        result = manager._run_task(task=task, prompt="do something")

        assert result.status == TaskStatus.ERROR
        assert result.error is not None
        assert "agent exploded" in result.error
        assert result.result is None

    def test_non_finished_status_surfaced_as_error(self, tmp_path):
        """A sub-agent that ends non-FINISHED (e.g. STUCK) is surfaced as an error,
        not reported as an empty success."""
        manager, _ = _manager_with_parent(tmp_path)

        task = _make_task_with_mock_conv("task_00000001")
        assert task.conversation is not None
        mock_conv = cast(Any, task.conversation)
        mock_conv.state.execution_status = ConversationExecutionStatus.STUCK
        mock_conv.state.events = []
        manager._tasks[task.id] = task

        result = manager._run_task(task=task, prompt="do something")

        assert result.status == TaskStatus.ERROR
        assert result.result is None
        assert "stuck" in (result.error or "").lower()

    def test_run_evicts_conversation_after_error(self, tmp_path):
        """Even on error, the task's conversation should be evicted (finally block)."""
        manager, _ = _manager_with_parent(tmp_path)

        task = _make_task_with_mock_conv(
            "task_00000001", **{"run.side_effect": RuntimeError("boom")}
        )
        mock_conv = task.conversation
        manager._tasks[task.id] = task

        manager._run_task(task=task, prompt="do something")

        assert manager._tasks[task.id].conversation is None
        assert mock_conv is not None
        mock_conv.pause.assert_called_once()  # type: ignore[attr-defined]
        mock_conv.close.assert_called_once()  # type: ignore[attr-defined]

    @patch(
        "openhands.tools.task.manager.get_agent_final_response",
        return_value="done",
    )
    def test_run_passes_parent_visualizer_name_as_sender(
        self, mock_get_response, tmp_path
    ):
        """If parent has a visualizer with _name, it should be passed as sender."""
        manager, parent = _manager_with_parent(tmp_path)

        # Give the parent a visualizer with a _name
        mock_visualizer = MagicMock()
        mock_visualizer._name = "main-agent"
        parent._visualizer = mock_visualizer

        task = _make_task_with_mock_conv("task_00000001")
        manager._tasks[task.id] = task

        manager._run_task(task=task, prompt="hello")
        conversation = task.conversation
        assert conversation is not None
        task.conversation.send_message.assert_called_once_with(  # type: ignore[attr-defined]
            "hello", sender="main-agent"
        )


class TestStartTask:
    """Tests for TaskManager.start_task (create/resume dispatch + run)."""

    def setup_method(self):
        _reset_registry_for_tests()

    def teardown_method(self):
        _reset_registry_for_tests()

    def _fake_run_task(self, task: Task, prompt: str) -> Task:
        """Simulate a successful _run_task without hitting the LLM."""
        task.set_result(f"result for: {prompt}")
        return task

    def test_start_new_task_creates_and_runs(self, tmp_path):
        """start_task without resume should create a new task and run it."""
        manager, parent = _manager_with_parent(tmp_path)
        register_builtins_agents()

        with patch.object(manager, "_run_task", side_effect=self._fake_run_task):
            result = manager.start_task(
                prompt="do the thing",
                subagent_type="general-purpose",
                conversation=parent,
            )

        assert result.status == TaskStatus.COMPLETED
        assert result.result == "result for: do the thing"
        assert result.id.startswith("task_")
        assert result.id in manager._tasks

    def test_start_task_sets_parent_conversation(self, tmp_path):
        """start_task should set the parent conversation on first call."""
        manager = TaskManager()
        parent = _make_parent_conversation(tmp_path)
        register_builtins_agents()

        assert manager._parent_conversation is None

        with patch.object(manager, "_run_task", side_effect=self._fake_run_task):
            manager.start_task(
                prompt="hello",
                subagent_type="general-purpose",
                conversation=parent,
            )

        assert manager._parent_conversation is parent

    def test_start_task_with_resume(self, tmp_path):
        """start_task with resume should resume an existing task."""
        manager, parent = _manager_with_parent(tmp_path)
        register_builtins_agents()

        # Create and evict a task to simulate a prior completed run
        first = manager._create_task(subagent_type="general-purpose", description=None)
        original_id = first.id
        manager._evict_task(first)

        with patch.object(manager, "_run_task", side_effect=self._fake_run_task):
            result = manager.start_task(
                prompt="continue",
                subagent_type="general-purpose",
                resume=original_id,
                conversation=parent,
            )

        assert result.status == TaskStatus.COMPLETED
        assert result.result == "result for: continue"
        assert result.id == original_id

    def test_start_task_resume_unknown_raises(self, tmp_path):
        """start_task with an unknown resume ID should raise ValueError."""
        manager, parent = _manager_with_parent(tmp_path)
        register_builtins_agents()

        with pytest.raises(ValueError, match="not found"):
            manager.start_task(
                prompt="continue",
                subagent_type="general-purpose",
                resume="task_nonexistent",
                conversation=parent,
            )


class TestTaskMetrics:
    """Tests for sub-agent metrics isolation and merge-back."""

    def setup_method(self):
        _reset_registry_for_tests()

    def teardown_method(self):
        _reset_registry_for_tests()

    def test_sub_agent_has_independent_metrics(self, tmp_path):
        """Sub-agent LLM must not share the parent's Metrics object."""
        manager, parent = _manager_with_parent(tmp_path)
        register_builtins_agents()

        parent_llm = parent.agent.llm
        sub_agent = manager._get_sub_agent("general-purpose")

        assert sub_agent.llm.metrics is not parent_llm.metrics

        before = parent_llm.metrics.accumulated_cost
        sub_agent.llm.metrics.add_cost(1.00)
        assert parent_llm.metrics.accumulated_cost == before

    def test_run_task_merges_metrics_into_parent(self, tmp_path):
        """After _run_task, sub-agent metrics appear in parent stats."""
        manager, parent = _manager_with_parent(tmp_path)
        register_builtins_agents()

        task = manager._create_task(
            subagent_type="general-purpose",
            description="test",
        )

        # Wire LLM into sub-conv stats (simulates what _ensure_agent_ready does)
        sub_conv = task.conversation
        assert sub_conv is not None
        sub_llm = sub_conv.agent.llm
        sub_conv.conversation_stats.usage_to_metrics[sub_llm.usage_id] = sub_llm.metrics

        # Simulate sub-agent LLM usage
        sub_llm.metrics.add_cost(1.50)
        sub_llm.metrics.add_token_usage(
            prompt_tokens=100,
            completion_tokens=50,
            cache_read_tokens=0,
            cache_write_tokens=0,
            context_window=128000,
            response_id="r1",
        )

        with (
            patch.object(sub_conv, "send_message"),
            patch.object(sub_conv, "run"),
            patch(
                "openhands.tools.task.manager.get_agent_final_response",
                return_value="done",
            ),
        ):
            manager._run_task(task=task, prompt="do something")

        # Metrics synced to parent under task:<id> key
        parent_stats = parent.conversation_stats
        assert f"task:{task.id}" in parent_stats.usage_to_metrics
        task_metrics = parent_stats.usage_to_metrics[f"task:{task.id}"]
        assert task_metrics.accumulated_cost == 1.50
        accumulated_token_usage = task_metrics.accumulated_token_usage
        assert accumulated_token_usage is not None
        assert accumulated_token_usage.prompt_tokens == 100
        # The rolled-up entry is attributed to the sub-agent's model, not
        # "default" (OHE-4216)
        assert task_metrics.model_name == sub_llm.metrics.model_name
        assert accumulated_token_usage.model == sub_llm.metrics.model_name

    def test_multiple_tasks_have_separate_metrics(self, tmp_path):
        """Each task gets its own metrics entry in parent stats."""
        manager, parent = _manager_with_parent(tmp_path)
        register_builtins_agents()

        for cost in (1.00, 2.00):
            task = manager._create_task(
                subagent_type="general-purpose",
                description="test",
            )
            sub_conv = task.conversation
            assert sub_conv is not None
            sub_llm = sub_conv.agent.llm
            sub_conv.conversation_stats.usage_to_metrics[sub_llm.usage_id] = (
                sub_llm.metrics
            )
            sub_llm.metrics.add_cost(cost)

            with (
                patch.object(sub_conv, "send_message"),
                patch.object(sub_conv, "run"),
                patch(
                    "openhands.tools.task.manager.get_agent_final_response",
                    return_value="done",
                ),
            ):
                manager._run_task(task=task, prompt="work")

        parent_stats = parent.conversation_stats
        assert (
            parent_stats.usage_to_metrics["task:task_00000001"].accumulated_cost == 1.00
        )
        assert (
            parent_stats.usage_to_metrics["task:task_00000002"].accumulated_cost == 2.00
        )


def _register_hooked_agent(name: str, hook_config: HookConfig) -> None:
    """Register an agent with hooks via AgentDefinition."""
    from openhands.sdk.subagent.registry import agent_definition_to_factory

    agent_def = AgentDefinition(
        name=name,
        description=f"Agent with hooks: {name}",
        model="inherit",
        tools=[],
        system_prompt=f"You are {name}.",
        hooks=hook_config,
    )
    factory_func = agent_definition_to_factory(agent_def)
    register_agent(name=name, factory_func=factory_func, description=agent_def)


class TestTaskManagerHooks:
    """Tests for hook_config propagation to sub-agent conversations."""

    def setup_method(self):
        _reset_registry_for_tests()

    def teardown_method(self):
        _reset_registry_for_tests()

    def test_create_task_passes_hook_config(self, tmp_path):
        """_create_task should pass AgentDefinition.hooks to the sub-conversation."""
        hook_config = HookConfig(
            pre_tool_use=[
                HookMatcher(
                    matcher="terminal",
                    hooks=[HookDefinition(command="./validate.sh", timeout=10)],
                )
            ]
        )
        _register_hooked_agent("hooked_agent", hook_config)

        manager, _ = _manager_with_parent(tmp_path)
        task = manager._create_task(
            subagent_type="hooked_agent",
            description="test hooks",
        )

        sub_conv = task.conversation
        assert sub_conv is not None
        assert sub_conv._pending_hook_config is not None
        assert len(sub_conv._pending_hook_config.pre_tool_use) == 1
        assert sub_conv._pending_hook_config.pre_tool_use[0].matcher == "terminal"

    def test_create_task_no_hooks_passes_none(self, tmp_path):
        """When the agent definition has no hooks, hook_config should be None."""
        register_builtins_agents()

        manager, _ = _manager_with_parent(tmp_path)
        task = manager._create_task(
            subagent_type="general-purpose",
            description="no hooks",
        )

        sub_conv = task.conversation
        assert sub_conv is not None
        assert sub_conv._pending_hook_config is None

    def test_resume_task_passes_hook_config(self, tmp_path):
        """_resume_task should pass hooks from the agent definition."""
        hook_config = HookConfig(
            post_tool_use=[
                HookMatcher(
                    matcher="*",
                    hooks=[HookDefinition(command="./log.sh")],
                )
            ]
        )
        _register_hooked_agent("hooked_resume", hook_config)

        manager, _ = _manager_with_parent(tmp_path)

        # Create and evict a task
        task = manager._create_task(
            subagent_type="hooked_resume",
            description="test",
        )
        original_id = task.id
        manager._evict_task(task)

        # Resume it
        resumed = manager._resume_task(
            resume=original_id, subagent_type="hooked_resume"
        )
        sub_conv = resumed.conversation
        assert sub_conv is not None
        assert sub_conv._pending_hook_config is not None
        assert len(sub_conv._pending_hook_config.post_tool_use) == 1
        assert sub_conv._pending_hook_config.post_tool_use[0].matcher == "*"

    def test_get_conversation_passes_hook_config(self, tmp_path):
        """_get_conversation should forward hook_config to LocalConversation."""
        register_builtins_agents()
        manager, _ = _manager_with_parent(tmp_path)

        hook_config = HookConfig(
            pre_tool_use=[
                HookMatcher(
                    matcher="file_editor",
                    hooks=[HookDefinition(command="./lint.sh")],
                )
            ]
        )

        task_id, conversation_id = manager._generate_ids()
        agent = manager._get_sub_agent("general-purpose")

        conv = manager._get_conversation(
            description="test",
            max_iteration_per_run=100,
            task_id=task_id,
            subagent_type="default",
            conversation_id=conversation_id,
            worker_agent=agent,
            hook_config=hook_config,
        )

        assert conv._pending_hook_config is not None
        assert len(conv._pending_hook_config.pre_tool_use) == 1
        assert conv._pending_hook_config.pre_tool_use[0].matcher == "file_editor"

    def test_get_conversation_without_hook_config(self, tmp_path):
        """_get_conversation without hook_config should leave it as None."""
        register_builtins_agents()
        manager, _ = _manager_with_parent(tmp_path)

        task_id, conversation_id = manager._generate_ids()
        agent = manager._get_sub_agent("general-purpose")

        conv = manager._get_conversation(
            description="test",
            max_iteration_per_run=100,
            task_id=task_id,
            subagent_type="default",
            conversation_id=conversation_id,
            worker_agent=agent,
        )

        assert conv._pending_hook_config is None


class TestTaskManagerPersistence:
    """Tests for persistence directory behavior."""

    def setup_method(self):
        _reset_registry_for_tests()

    def teardown_method(self):
        _reset_registry_for_tests()

    def test_no_persistence_uses_tmp_dir(self, tmp_path):
        """When the parent has no persistence_dir, manager uses a temp directory."""
        manager, parent = _manager_with_parent(tmp_path)
        assert parent.state.persistence_dir is None
        assert manager._persistence_dir is not None
        assert manager._persistence_dir.exists()
        assert "openhands_tasks_" in str(manager._persistence_dir)

    def test_no_persistence_close_deletes_tmp_dir(self, tmp_path):
        """When the parent has no persistence_dir, close() deletes the temp dir."""
        manager, _ = _manager_with_parent(tmp_path)
        persistence_dir = manager._persistence_dir
        assert persistence_dir is not None
        assert persistence_dir.exists()

        manager.close()

        assert not persistence_dir.exists()

    def test_with_persistence_creates_subagents_dir(self, tmp_path):
        """When the parent persists, manager creates a subagents/ subdirectory."""
        parent_persistence = tmp_path / "conversations"
        parent_persistence.mkdir()
        manager, parent = _manager_with_parent(
            tmp_path, persistence_dir=parent_persistence
        )

        assert parent.state.persistence_dir is not None
        assert manager._persistence_dir is not None
        assert manager._persistence_dir.exists()
        assert manager._persistence_dir.name == "subagents"
        assert str(manager._persistence_dir).startswith(
            str(parent.state.persistence_dir)
        )

    def test_with_persistence_close_preserves_subagents_dir(self, tmp_path):
        """When the parent persists, close() does NOT delete the subagents dir."""
        parent_persistence = tmp_path / "conversations"
        parent_persistence.mkdir()
        manager, _ = _manager_with_parent(tmp_path, persistence_dir=parent_persistence)
        persistence_dir = manager._persistence_dir
        assert persistence_dir is not None
        assert persistence_dir.exists()

        manager.close()

        # The subagents dir should be preserved for future restarts
        assert persistence_dir.exists()

    def test_with_persistence_subagent_conv_stored_under_subagents(self, tmp_path):
        """Sub-agent conversations should be persisted under the subagents/ dir."""
        parent_persistence = tmp_path / "conversations"
        parent_persistence.mkdir()
        manager, _ = _manager_with_parent(tmp_path, persistence_dir=parent_persistence)
        register_builtins_agents()

        task_id, conversation_id = manager._generate_ids()
        agent = manager._get_sub_agent("general-purpose")

        conv = manager._get_conversation(
            description=None,
            max_iteration_per_run=500,
            task_id=task_id,
            subagent_type="default",
            worker_agent=agent,
            conversation_id=conversation_id,
        )

        conv_persistence = conv.state.persistence_dir
        assert conv_persistence is not None
        assert str(conv_persistence).startswith(str(manager._persistence_dir))


class TestTaskManagerBudget:
    """The per-subagent cost budget flows from the agent definition / parent
    into the spawned sub-conversation."""

    def test_budget_from_agent_definition(self, tmp_path):
        from openhands.sdk.subagent.registry import agent_definition_to_factory

        agent_def = AgentDefinition(
            name="budgeted", model="inherit", tools=[], max_budget_per_run=4.0
        )
        register_agent(
            name="budgeted",
            factory_func=agent_definition_to_factory(agent_def),
            description=agent_def,
        )
        manager, _ = _manager_with_parent(tmp_path)
        task = manager._create_task(subagent_type="budgeted", description=None)
        assert task.conversation is not None
        assert task.conversation.max_budget_per_run == 4.0

    def test_budget_inherits_from_parent(self, tmp_path):
        register_builtins_agents()
        agent = Agent(llm=_make_llm(), tools=[])
        parent = LocalConversation(
            agent=agent,
            workspace=str(tmp_path),
            visualizer=None,
            delete_on_close=False,
            max_budget_per_run=7.0,
        )
        manager = TaskManager()
        manager._ensure_parent(parent)
        task = manager._create_task(subagent_type="general-purpose", description=None)
        assert task.conversation is not None
        assert task.conversation.max_budget_per_run == 7.0

    def test_resume_keeps_parent_run_limits(self, tmp_path):
        """A resumed task gets the same iteration and budget limits as a new one."""
        register_builtins_agents()
        agent = Agent(llm=_make_llm(), tools=[])
        parent = LocalConversation(
            agent=agent,
            workspace=str(tmp_path),
            visualizer=None,
            delete_on_close=False,
            max_iteration_per_run=3,
            max_budget_per_run=7.0,
        )
        manager = TaskManager()
        manager._ensure_parent(parent)
        task = manager._create_task(subagent_type="general-purpose", description=None)
        manager._evict_task(task)

        resumed = manager._resume_task(resume=task.id, subagent_type="general-purpose")
        assert resumed.conversation is not None
        assert resumed.conversation.max_iteration_per_run == 3
        assert resumed.conversation.max_budget_per_run == 7.0


class TestRunErrorSurfacing:
    """A sub-agent run that ends in a non-FINISHED status (stuck, paused, run-limit,
    ...) is surfaced to the parent task rather than reported as an empty success."""

    def test_run_stop_detail_returns_last_error(self):
        from types import SimpleNamespace

        from openhands.sdk.event.conversation_error import ConversationErrorEvent

        err = ConversationErrorEvent(
            source="environment",
            code="MaxIterationsReached",
            detail="Agent reached the maximum iteration limit.",
        )
        conv = SimpleNamespace(state=SimpleNamespace(events=[err]))
        detail = TaskManager._run_stop_detail(
            cast(LocalConversation, conv), ConversationExecutionStatus.ERROR
        )
        assert err.detail in detail

    def test_run_stop_detail_default_mentions_status(self):
        from types import SimpleNamespace

        conv = SimpleNamespace(state=SimpleNamespace(events=[]))
        detail = TaskManager._run_stop_detail(
            cast(LocalConversation, conv), ConversationExecutionStatus.STUCK
        )
        assert "stuck" in detail.lower()
