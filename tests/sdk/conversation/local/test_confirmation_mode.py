"""
Unit tests for confirmation mode functionality.

Tests the core behavior: pause action execution for user confirmation.
"""

import asyncio
import threading
from collections.abc import Sequence
from contextlib import closing
from typing import ClassVar
from unittest.mock import MagicMock, Mock, patch

import pytest
from litellm import ChatCompletionMessageToolCall
from litellm.types.utils import (
    Choices,
    Function,
    Message as LiteLLMMessage,
    ModelResponse,
)
from pydantic import SecretStr

from openhands.sdk.agent import Agent
from openhands.sdk.conversation import Conversation, LocalConversation
from openhands.sdk.conversation.state import (
    ConversationExecutionStatus,
    ConversationState,
)
from openhands.sdk.event import (
    ActionEvent,
    AgentErrorEvent,
    ConfirmationDecisionEvent,
    HookExecutionEvent,
    MessageEvent,
    ObservationEvent,
)
from openhands.sdk.event.base import Event
from openhands.sdk.event.llm_convertible import UserRejectObservation
from openhands.sdk.hooks import HookConfig
from openhands.sdk.llm import (
    LLM,
    ImageContent,
    Message,
    MessageToolCall,
    MetricsSnapshot,
    TextContent,
)
from openhands.sdk.llm.utils.metrics import TokenUsage
from openhands.sdk.security.confirmation_policy import AlwaysConfirm, NeverConfirm
from openhands.sdk.tool import (
    Tool,
    ToolDefinition,
    ToolExecutor,
    register_tool,
)
from openhands.sdk.tool.schema import Action, Observation
from tests.command_utils import python_command


class MockConfirmationModeAction(Action):
    """Mock action schema for testing."""

    command: str


class MockConfirmationModeObservation(Observation):
    """Mock observation schema for testing."""

    result: str

    @property
    def to_llm_content(self) -> Sequence[TextContent | ImageContent]:
        return [TextContent(text=self.result)]


class TestExecutor(
    ToolExecutor[MockConfirmationModeAction, MockConfirmationModeObservation]
):
    """Test executor for confirmation mode testing."""

    def __call__(
        self,
        action: MockConfirmationModeAction,
        conversation=None,  # noqa: ARG002
    ) -> MockConfirmationModeObservation:
        return MockConfirmationModeObservation(result=f"Executed: {action.command}")


class ConfirmationTestTool(
    ToolDefinition[MockConfirmationModeAction, MockConfirmationModeObservation]
):
    """Concrete tool for confirmation mode testing."""

    name: ClassVar[str] = "test_tool"

    @classmethod
    def create(cls, conv_state=None, **params) -> Sequence["ConfirmationTestTool"]:
        return [
            cls(
                description="A test tool",
                action_type=MockConfirmationModeAction,
                observation_type=MockConfirmationModeObservation,
                executor=TestExecutor(),
            )
        ]


class TestConfirmationMode:
    """Test suite for confirmation mode functionality."""

    def setup_method(self):
        """Set up test fixtures."""

        # Create a real LLM instance for Agent validation
        self.llm: LLM = LLM(
            model="gpt-4o-mini", api_key=SecretStr("test-key"), usage_id="test-llm"
        )

        # Create a MagicMock to override the completion method
        self.mock_llm: Mock = MagicMock()

        # Create a proper MetricsSnapshot mock for the LLM
        mock_token_usage = TokenUsage(
            model="test-model",
            prompt_tokens=100,
            completion_tokens=50,
            cache_read_tokens=0,
            cache_write_tokens=0,
            context_window=4096,
            per_turn_token=150,
            response_id="test-response-id",
        )
        mock_metrics_snapshot = MetricsSnapshot(
            model_name="test-model",
            accumulated_cost=0.00075,
            max_budget_per_task=None,
            accumulated_token_usage=mock_token_usage,
        )
        self.mock_llm.metrics.get_snapshot.return_value = mock_metrics_snapshot

        register_tool("test_tool", ConfirmationTestTool)

        self.agent: Agent = Agent(
            llm=self.llm,
            tools=[Tool(name="test_tool")],
        )
        self.conversation: LocalConversation = Conversation(agent=self.agent)

    def _mock_message_only(self, text: str = "Hello, how can I help you?") -> MagicMock:
        """Configure LLM to return a plain assistant message (no tool calls)."""
        return MagicMock(
            return_value=ModelResponse(
                id="response_msg",
                choices=[
                    Choices(message=LiteLLMMessage(role="assistant", content=text))
                ],
                created=0,
                model="test-model",
                object="chat.completion",
            )
        )

    def _hook_conversation(self, tmp_path, *commands: str, persistence_dir=None):
        hooks = [{"command": command} for command in commands]
        config = HookConfig.from_dict(
            {"hooks": {"PreToolUse": [{"matcher": "test_tool", "hooks": hooks}]}}
        )
        return closing(
            Conversation(
                agent=self.agent,
                workspace=str(tmp_path),
                hook_config=config,
                persistence_dir=persistence_dir,
                visualizer=None,
            )
        )

    @pytest.mark.parametrize("outcome", ["approve", "respond", "reject", "deny"])
    def test_hook_ask(self, tmp_path, outcome):
        commands = [
            python_command("""print('{"decision":"ask","reason":"Review this"}')""")
        ]
        if outcome == "deny":
            commands.append(
                python_command(
                    """print('{"decision":"deny","reason":"Not allowed"}')"""
                )
            )
        with self._hook_conversation(tmp_path, *commands) as conv:
            conv.set_confirmation_policy(NeverConfirm())
            conv.send_message("run the test")
            with patch(
                "openhands.sdk.llm.llm.litellm_completion",
                side_effect=[
                    self._mock_action_once().return_value,
                    self._mock_message_only().return_value,
                ],
            ):
                conv.run(hook_approvals=[])
                if outcome != "deny":
                    assert (
                        conv.state.execution_status
                        == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
                    )
                    pending = ConversationState.get_unmatched_actions(
                        conv.state.active_branch()
                    )
                    assert [a.tool_call_id for a in pending] == ["call_1"]
                    if outcome == "reject":
                        conv.respond_to_confirmation(False, "not now")
                        conv.run()
                    elif outcome == "respond":
                        conv.respond_to_confirmation(True)
                    else:
                        conv.run(hook_approvals=[pending[0].id])
            events = list(conv.state.events)
            asks = [
                e
                for e in events
                if isinstance(e, HookExecutionEvent) and e.decision == "ask"
            ]
            assert len(asks) == 1
            assert asks[0].reason == "Review this"
            assert "Review this" in asks[0].visualize.plain
            assert asks[0].action_id == next(
                e.id for e in events if isinstance(e, ActionEvent)
            )
            executed = [e for e in events if isinstance(e, ObservationEvent)]
            rejected = [e for e in events if isinstance(e, UserRejectObservation)]
            decisions = [e for e in events if isinstance(e, ConfirmationDecisionEvent)]
            if outcome == "deny":
                assert decisions == []
            else:
                expected = "rejected" if outcome == "reject" else "approved"
                assert [(e.decision, e.action_ids) for e in decisions] == [
                    (expected, [asks[0].action_id])
                ]
            if outcome in ("approve", "respond"):
                assert len(executed) == 1 and not rejected
            else:
                assert len(rejected) == 1 and not executed
                if outcome == "reject":
                    msg = str(rejected[0].to_llm_message())
                    assert "not now" in msg
                    assert "Review this" in msg
                assert rejected[0].rejection_source == (
                    "hook" if outcome == "deny" else "user"
                )

    @pytest.mark.parametrize("use_async", [False, True])
    @pytest.mark.parametrize("confirm_all", [False, True])
    def test_hook_ask_respects_batch_policy(self, tmp_path, use_async, confirm_all):
        command = python_command(
            "import json, sys; "
            "cmd = json.load(sys.stdin)['tool_input']['command']; "
            "print(json.dumps({'decision': 'ask' if cmd == 'review' else 'allow', "
            "'reason': 'Review one' if cmd == 'review' else 'Unrelated'}))"
        )
        response = self._mock_action_once(command="review").return_value
        other = self._mock_action_once(call_id="call_2", command="ok").return_value
        response.choices[0].message.tool_calls.extend(
            other.choices[0].message.tool_calls
        )
        with self._hook_conversation(tmp_path, command) as conv:
            conv.set_confirmation_policy(
                AlwaysConfirm() if confirm_all else NeverConfirm()
            )
            conv.send_message("run both")
            target = "litellm_acompletion" if use_async else "litellm_completion"
            with patch(f"openhands.sdk.llm.llm.{target}", return_value=response):
                if use_async:
                    asyncio.run(conv.arun(hook_approvals=[]))
                else:
                    conv.run(hook_approvals=[])
            assert (
                conv.state.execution_status
                == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
            )
            conv.reject_pending_actions("skip this one")
            events = list(conv.state.events)
            assert [
                e.tool_call_id for e in events if isinstance(e, ObservationEvent)
            ] == ([] if confirm_all else ["call_2"])
            assert [
                e.tool_call_id for e in events if isinstance(e, UserRejectObservation)
            ] == (["call_1", "call_2"] if confirm_all else ["call_1"])

            rejects = [e for e in events if isinstance(e, UserRejectObservation)]
            assert "Review one" in rejects[0].rejection_reason
            assert "Unrelated" not in rejects[0].rejection_reason
            if confirm_all:
                assert rejects[1].rejection_reason == "skip this one"

    def test_ask_reason_survives_restart(self, tmp_path):
        cmd = python_command("""print('{"decision":"ask","reason":"Check input"}')""")
        with self._hook_conversation(
            tmp_path, cmd, persistence_dir=tmp_path / "log"
        ) as conv:
            conv.set_confirmation_policy(NeverConfirm())
            conv.send_message("Run this")
            with patch(
                "openhands.sdk.llm.llm.litellm_completion",
                return_value=self._mock_action_once().return_value,
            ):
                conv.run(hook_approvals=[])
            conversation_id = conv.id
            assert (
                conv.state.execution_status
                == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
            )
            # A decision recorded before shutdown is not an execution grant.
            assert conv.decide_pending_actions(approve=True) is not None

        with closing(
            Conversation(
                agent=self.agent,
                conversation_id=conversation_id,
                persistence_dir=tmp_path / "log",
                workspace=str(tmp_path),
                visualizer=None,
            )
        ) as restored:
            pending = ConversationState.get_unmatched_actions(
                restored.state.active_branch()
            )
            assert [action.tool_call_id for action in pending] == ["call_1"]
            assert "Check input" in pending[0].visualize.plain
            assert [
                e.action_ids
                for e in restored.state.events
                if isinstance(e, ConfirmationDecisionEvent)
            ] == [[pending[0].id]]
            # A background retry or a stale approval must not consume the request.
            with patch(
                "openhands.sdk.llm.llm.litellm_completion", side_effect=AssertionError
            ):
                restored.run()
                restored.run(hook_approvals=["another-action"])
            assert (
                restored.state.execution_status
                == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
            )
            restored.reject_pending_actions("declined")
            events = list(restored.state.events)
            assert not any(isinstance(e, ObservationEvent) for e in events)
            rejected = [e for e in events if isinstance(e, UserRejectObservation)]
            assert len(rejected) == 1
            assert rejected[0].action_id == pending[0].id
            assert "Check input" in str(rejected[0].to_llm_message())
            assert "declined" in str(rejected[0].to_llm_message())

    @pytest.mark.parametrize("use_async", [False, True])
    @pytest.mark.parametrize("policy", [NeverConfirm, AlwaysConfirm])
    def test_ask_after_finish_does_not_hold_the_turn(self, tmp_path, use_async, policy):
        cmd = python_command("""print('{"decision":"ask"}')""")
        response = self._mock_finish_action().return_value
        extra = self._mock_action_once().return_value
        response.choices[0].message.tool_calls.extend(
            extra.choices[0].message.tool_calls
        )
        with self._hook_conversation(tmp_path, cmd) as conv:
            conv.set_confirmation_policy(policy())
            conv.send_message("Finish")
            target = "litellm_acompletion" if use_async else "litellm_completion"
            with patch(f"openhands.sdk.llm.llm.{target}", return_value=response):
                if use_async:
                    asyncio.run(conv.arun(hook_approvals=[]))
                else:
                    conv.run(hook_approvals=[])
            assert conv.state.execution_status == ConversationExecutionStatus.FINISHED
            assert [
                e.tool_call_id
                for e in conv.state.events
                if isinstance(e, ObservationEvent)
            ] == ["finish_call_1"]
            assert [
                e.tool_call_id
                for e in conv.state.events
                if isinstance(e, AgentErrorEvent)
            ] == ["call_1"]
            assert not ConversationState.get_unmatched_actions(
                conv.state.active_branch()
            )

    @pytest.mark.parametrize("use_async", [False, True])
    @pytest.mark.parametrize("policy", [NeverConfirm, AlwaysConfirm])
    def test_unattended_hook_ask_denies(self, tmp_path, use_async, policy):
        cmd = python_command("""print('{"decision":"ask","reason":"Check first"}')""")
        with self._hook_conversation(tmp_path, cmd) as conv:
            conv.set_confirmation_policy(policy())
            conv.send_message("Run this")
            target = "litellm_acompletion" if use_async else "litellm_completion"
            with patch(
                f"openhands.sdk.llm.llm.{target}",
                side_effect=[
                    self._mock_action_once().return_value,
                    self._mock_message_only().return_value,
                ],
            ):
                if use_async:
                    asyncio.run(conv.arun())
                else:
                    conv.run()
            events = list(conv.state.events)
            assert not any(isinstance(e, ObservationEvent) for e in events)
            rejected = [e for e in events if isinstance(e, UserRejectObservation)]
            assert len(rejected) == 1 and rejected[0].rejection_source == "hook"
            assert "Check first" in rejected[0].rejection_reason

    def test_unattended_ask_cannot_be_replayed_from_action(self, tmp_path):
        cmd = python_command("""print('{"decision":"ask","reason":"Check first"}')""")
        with self._hook_conversation(tmp_path, cmd) as conv:
            conv.set_confirmation_policy(NeverConfirm())
            conv.send_message("Run this")
            with patch(
                "openhands.sdk.llm.llm.litellm_completion",
                side_effect=[
                    self._mock_action_once().return_value,
                    self._mock_message_only().return_value,
                    self._mock_message_only().return_value,
                ],
            ):
                conv.run()
                action = next(
                    e for e in conv.state.events if isinstance(e, ActionEvent)
                )
                with closing(conv.fork(from_event_id=action.id)) as fork:
                    fork.run()
                    assert not any(
                        isinstance(e, ObservationEvent) for e in fork.state.events
                    )

    @pytest.mark.asyncio
    async def test_overlapping_hook_approvals_execute_once(self, tmp_path, monkeypatch):
        cmd = python_command("""print('{"decision":"ask"}')""")
        with self._hook_conversation(tmp_path, cmd) as conv:
            conv.set_confirmation_policy(NeverConfirm())
            conv.send_message("Run this")
            with patch(
                "openhands.sdk.llm.llm.litellm_acompletion",
                side_effect=[
                    self._mock_action_once().return_value,
                    self._mock_message_only().return_value,
                    self._mock_message_only().return_value,
                ],
            ):
                await conv.arun(hook_approvals=[])
                action = next(
                    e for e in conv.state.events if isinstance(e, ActionEvent)
                )
                # Park the first approval while tool setup releases the state lock.
                entered, release = threading.Event(), threading.Event()
                registry = type(conv.state.secret_registry)
                resolve = registry.resolve_uncached_values

                def paused_resolve(self):
                    if not entered.is_set():
                        entered.set()
                        assert release.wait(10)
                    resolve(self)

                monkeypatch.setattr(registry, "resolve_uncached_values", paused_resolve)
                first = asyncio.create_task(conv.arun(hook_approvals=[action.id]))
                try:
                    assert await asyncio.to_thread(entered.wait, 5)
                    await asyncio.wait_for(conv.arun(hook_approvals=[action.id]), 5)
                finally:
                    release.set()
                    await first
                assert [
                    e.action_ids
                    for e in conv.state.events
                    if isinstance(e, ConfirmationDecisionEvent)
                ] == [[action.id]]
                assert [
                    e.tool_call_id
                    for e in conv.state.events
                    if isinstance(e, ObservationEvent)
                ] == ["call_1"]

    @pytest.mark.parametrize("use_async", [False, True])
    def test_hook_approval_matches_one_pending_batch(self, tmp_path, use_async):
        cmd = python_command("""print('{"decision":"ask"}')""")
        response = self._mock_action_once().return_value
        other = self._mock_action_once(call_id="call_2").return_value
        response.choices[0].message.tool_calls.extend(
            other.choices[0].message.tool_calls
        )
        with self._hook_conversation(tmp_path, cmd) as conv:
            conv.set_confirmation_policy(NeverConfirm())
            conv.send_message("Run both")

            def run(ids):
                if use_async:
                    asyncio.run(conv.arun(hook_approvals=ids))
                else:
                    conv.run(hook_approvals=ids)

            target = "litellm_acompletion" if use_async else "litellm_completion"
            with patch(
                f"openhands.sdk.llm.llm.{target}",
                side_effect=[response, self._mock_message_only().return_value],
            ):
                run([])
                pending = ConversationState.get_unmatched_actions(
                    conv.state.active_branch()
                )
                ids = [a.id for a in pending]
                assert len(ids) == 2
                run(ids[:1])
                run([*ids, "stale"])
                assert not any(
                    isinstance(e, (ObservationEvent, ConfirmationDecisionEvent))
                    for e in conv.state.events
                )
                run(ids)
                assert [
                    e.action_ids
                    for e in conv.state.events
                    if isinstance(e, ConfirmationDecisionEvent)
                ] == [ids]
                assert [
                    e.tool_call_id
                    for e in conv.state.events
                    if isinstance(e, ObservationEvent)
                ] == ["call_1", "call_2"]
                conv.send_message("This is a different turn")
                before_retry = len(conv.state.events)
                run(ids)
                assert len(conv.state.events) == before_retry

    def _make_pending_action(self) -> None:
        """Enable confirmation mode and produce a single pending action."""
        self.conversation.set_confirmation_policy(AlwaysConfirm())
        mock_completion = self._mock_action_once()
        with patch(
            "openhands.sdk.llm.llm.litellm_completion",
            return_value=mock_completion.return_value,
        ):
            self.conversation.send_message(
                Message(role="user", content=[TextContent(text="execute a command")])
            )
            self.conversation.run()
        assert self.conversation.state.confirmation_policy == AlwaysConfirm()
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        )

    def _mock_action_once(
        self, call_id: str = "call_1", command: str = "test_command"
    ) -> MagicMock:
        """Configure LLM to return one tool call (action)."""
        litellm_tool_call = ChatCompletionMessageToolCall(
            id=call_id,
            type="function",
            function=Function(
                name="test_tool",
                arguments=f'{{"command": "{command}"}}',
            ),
        )
        return MagicMock(
            return_value=ModelResponse(
                id="response_action",
                choices=[
                    Choices(
                        message=LiteLLMMessage(
                            role="assistant",
                            content=f"I'll execute {command}",
                            tool_calls=[litellm_tool_call],
                        )
                    )
                ],
                created=0,
                model="test-model",
                object="chat.completion",
            )
        )

    def _mock_finish_action(self, message: str = "Task completed") -> MagicMock:
        """Configure LLM to return a FinishAction tool call."""
        tool_call = ChatCompletionMessageToolCall(
            id="finish_call_1",
            type="function",
            function=Function(
                name="finish",
                arguments=f'{{"message": "{message}"}}',
            ),
        )

        return MagicMock(
            return_value=ModelResponse(
                id="response_finish",
                choices=[
                    Choices(
                        message=LiteLLMMessage(
                            role="assistant",
                            content=f"I'll finish with: {message}",
                            tool_calls=[tool_call],
                        )
                    )
                ],
                created=0,
                model="test-model",
                object="chat.completion",
            )
        )

    def _mock_think_action(self, thought: str = "Let me think about this") -> MagicMock:
        """Configure LLM to return a ThinkAction tool call."""
        tool_call = ChatCompletionMessageToolCall(
            id="think_call_1",
            type="function",
            function=Function(
                name="think",
                arguments=f'{{"thought": "{thought}"}}',
            ),
        )

        return MagicMock(
            return_value=ModelResponse(
                id="response_think",
                choices=[
                    Choices(
                        message=LiteLLMMessage(
                            role="assistant",
                            content=f"I'll think: {thought}",
                            tool_calls=[tool_call],
                        )
                    )
                ],
                created=0,
                model="test-model",
                object="chat.completion",
            )
        )

    def _mock_multiple_actions_with_finish(self) -> MagicMock:
        """Configure LLM to return both a regular action and a FinishAction."""
        regular_tool_call = ChatCompletionMessageToolCall(
            id="call_1",
            type="function",
            function=Function(
                name="test_tool",
                arguments='{"command": "test_command"}',
            ),
        )

        finish_tool_call = ChatCompletionMessageToolCall(
            id="finish_call_1",
            type="function",
            function=Function(
                name="finish",
                arguments='{"message": "Task completed!"}',
            ),
        )

        return MagicMock(
            return_value=ModelResponse(
                id="response_multiple",
                choices=[
                    Choices(
                        message=LiteLLMMessage(
                            role="assistant",
                            content="I'll execute the command and then finish",
                            tool_calls=[
                                regular_tool_call,
                                finish_tool_call,
                            ],
                        )
                    )
                ],
                created=0,
                model="test-model",
                object="chat.completion",
            )
        )

    def _create_test_action(self, call_id="call_1", command="test_command"):
        """Helper to create test action events."""
        action = MockConfirmationModeAction(command=command)

        litellm_tool_call = ChatCompletionMessageToolCall(
            id=call_id,
            type="function",
            function=Function(
                name="test_tool",
                arguments=f'{{"command": "{command}"}}',
            ),
        )

        # Convert to MessageToolCall for ActionEvent
        tool_call = MessageToolCall.from_chat_tool_call(litellm_tool_call)

        action_event = ActionEvent(
            source="agent",
            thought=[TextContent(text="Test thought")],
            action=action,
            tool_name="test_tool",
            tool_call_id=call_id,
            tool_call=tool_call,
            llm_response_id="response_1",
        )

        return action_event

    def test_mock_observation(self):
        # First test a round trip in the context of Observation
        obs = MockConfirmationModeObservation(result="executed")

        # Now test embeddding this into an ObservationEvent
        event = ObservationEvent(
            observation=obs,
            action_id="action_id",
            tool_name="hammer",
            tool_call_id="tool_call_id",
        )
        dumped_event = event.model_dump()
        assert dumped_event["observation"]["kind"] == "MockConfirmationModeObservation"
        assert dumped_event["observation"]["result"] == "executed"
        loaded_event = event.model_validate(dumped_event)
        loaded_obs = loaded_event.observation
        assert isinstance(loaded_obs, MockConfirmationModeObservation)
        assert loaded_obs.result == "executed"

    def test_confirmation_mode_basic_functionality(self):
        """Test basic confirmation mode operations."""
        # Test initial state
        assert self.conversation.state.confirmation_policy == NeverConfirm()
        assert (
            self.conversation.state.execution_status == ConversationExecutionStatus.IDLE
        )
        assert (
            ConversationState.get_unmatched_actions(self.conversation.state.events)
            == []
        )

        # Enable confirmation mode
        self.conversation.set_confirmation_policy(AlwaysConfirm())
        assert self.conversation.state.confirmation_policy == AlwaysConfirm()

        # Disable confirmation mode
        self.conversation.set_confirmation_policy(NeverConfirm())
        assert self.conversation.state.confirmation_policy == NeverConfirm()

        # Test rejecting when no actions exist doesn't raise error
        self.conversation.reject_pending_actions("Nothing to reject")
        rejection_events = [
            event
            for event in self.conversation.state.events
            if isinstance(event, UserRejectObservation)
        ]
        assert len(rejection_events) == 0

    def test_getting_unmatched_events(self):
        """Test getting unmatched events (actions without observations)."""
        # Create test action
        action_event = self._create_test_action()
        events: list[Event] = [action_event]

        # Test: action without observation should be pending
        unmatched = ConversationState.get_unmatched_actions(events)
        assert len(unmatched) == 1
        assert unmatched[0].id == action_event.id

        # Add observation for the action
        obs = MockConfirmationModeObservation(result="test result")

        obs_event = ObservationEvent(
            source="environment",
            observation=obs,
            action_id=action_event.id,
            tool_name="test_tool",
            tool_call_id="call_1",
        )
        events.append(obs_event)

        # Test: action with observation should not be pending
        unmatched = ConversationState.get_unmatched_actions(events)
        assert len(unmatched) == 0

        # Test rejection functionality
        action_event2 = self._create_test_action("call_2", "test_command_2")
        events.append(action_event2)

        # Add rejection for the second action
        rejection = UserRejectObservation(
            action_id=action_event2.id,
            tool_name="test_tool",
            tool_call_id="call_2",
            rejection_reason="Test rejection",
        )
        events.append(rejection)

        # Test: rejected action should not be pending
        unmatched = ConversationState.get_unmatched_actions(events)
        assert len(unmatched) == 0

        # Test UserRejectObservation functionality
        llm_message = rejection.to_llm_message()
        assert llm_message.role == "tool"
        assert llm_message.name == "test_tool"
        assert llm_message.tool_call_id == "call_2"
        assert isinstance(llm_message.content[0], TextContent)
        assert "Action rejected: Test rejection" in llm_message.content[0].text

    def test_message_only_in_confirmation_mode_does_not_wait(self):
        """Don't confirm agent messages."""
        self.conversation.set_confirmation_policy(AlwaysConfirm())
        mock_completion = self._mock_message_only("Hello, how can I help you?")
        with patch(
            "openhands.sdk.llm.llm.litellm_completion",
            return_value=mock_completion.return_value,
        ):
            self.conversation.send_message(
                Message(role="user", content=[TextContent(text="some prompt")])
            )
            self.conversation.run()

        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.FINISHED
        )

        msg_events = [
            e
            for e in self.conversation.state.events
            if isinstance(e, MessageEvent) and e.source == "agent"
        ]
        assert len(msg_events) == 1
        assert isinstance(msg_events[0].llm_message.content[0], TextContent)
        assert msg_events[0].llm_message.content[0].text == "Hello, how can I help you?"

    @pytest.mark.parametrize("should_reject", [True, False])
    def test_action_then_confirm_or_reject(self, should_reject: bool):
        """
        Start in confirmation mode, get a pending action, then:
        - if should_reject is False: confirm by calling conversation.run()
        - if should_reject is True: reject via conversation.reject_pending_action
        """
        # Create a single pending action
        self._make_pending_action()

        if not should_reject:
            # Confirm path per your instruction: call run() to execute pending action
            mock_completion = self._mock_message_only("Task completed successfully!")
            with patch(
                "openhands.sdk.llm.llm.litellm_completion",
                return_value=mock_completion.return_value,
            ):
                self.conversation.run()

            # Expect an observation (tool executed) and no rejection
            obs_events = [
                e
                for e in self.conversation.state.events
                if isinstance(e, ObservationEvent)
            ]
            assert len(obs_events) == 1
            assert obs_events[0].observation.result == "Executed: test_command"  # type: ignore[attr-defined]
            rejection_events = [
                e
                for e in self.conversation.state.events
                if isinstance(e, UserRejectObservation)
            ]
            assert len(rejection_events) == 0
            assert (
                self.conversation.state.execution_status
                == ConversationExecutionStatus.FINISHED
            )
        else:
            self.conversation.reject_pending_actions("Not safe to run")

            # Expect a rejection event and no observation
            rejection_events = [
                e
                for e in self.conversation.state.events
                if isinstance(e, UserRejectObservation)
            ]
            assert len(rejection_events) == 1
            obs_events = [
                e
                for e in self.conversation.state.events
                if isinstance(e, ObservationEvent)
            ]
            assert len(obs_events) == 0

    def test_single_finish_action_skips_confirmation_entirely(self):
        """Test that a single FinishAction skips confirmation entirely."""
        # Enable confirmation mode
        self.conversation.set_confirmation_policy(AlwaysConfirm())

        # Mock LLM to return a single FinishAction
        mock_completion = self._mock_finish_action("Task completed successfully!")

        # Send a message that should trigger the finish action
        with patch(
            "openhands.sdk.llm.llm.litellm_completion",
            return_value=mock_completion.return_value,
        ):
            self.conversation.send_message(
                Message(
                    role="user", content=[TextContent(text="Please finish the task")]
                )
            )

            # Run the conversation
            self.conversation.run()

        # Single FinishAction should skip confirmation entirely
        assert (
            self.conversation.state.confirmation_policy == AlwaysConfirm()
        )  # Still in confirmation mode
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.FINISHED
        )  # Agent should be finished

        # Should have no pending actions (FinishAction was executed immediately)
        pending_actions = ConversationState.get_unmatched_actions(
            self.conversation.state.events
        )
        assert len(pending_actions) == 0

        # Should have an observation event (action was executed)
        obs_events = [
            e for e in self.conversation.state.events if isinstance(e, ObservationEvent)
        ]
        assert len(obs_events) == 1
        # FinishObservation should contain the finish message in content
        assert obs_events[0].observation.text == "Task completed successfully!"

    def test_think_and_finish_action_skips_confirmation_entirely(self):
        """First step: ThinkAction (skips confirmation). Second step: FinishAction."""
        # ThinkTool is opt-in, and this test exercises its confirmation behavior.
        self.agent = Agent(
            llm=self.llm,
            tools=[Tool(name="test_tool")],
            include_default_tools=["FinishTool", "ThinkTool"],
        )
        self.conversation = Conversation(agent=self.agent)

        # Enable confirmation mode
        self.conversation.set_confirmation_policy(AlwaysConfirm())

        # 1st model call -> ThinkAction; 2nd model call -> FinishAction
        mock_think = self._mock_think_action("Let me analyze this problem")
        mock_finish = self._mock_finish_action("Analysis complete")

        with patch(
            "openhands.sdk.llm.llm.litellm_completion",
            side_effect=[mock_think.return_value, mock_finish.return_value],
        ):
            # Kick things off (LLM returns ThinkAction; should execute immediately)
            self.conversation.send_message(
                Message(
                    role="user", content=[TextContent(text="Please think about this")]
                )
            )
            self.conversation.run()

        # Still in confirmation mode overall, but both actions should have executed
        assert self.conversation.state.confirmation_policy == AlwaysConfirm()
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.FINISHED
        )

        # No pending actions
        pending_actions = ConversationState.get_unmatched_actions(
            self.conversation.state.events
        )
        assert len(pending_actions) == 0

        # We should have two observations: one for ThinkAction, one for FinishAction
        obs_events = [
            e for e in self.conversation.state.events if isinstance(e, ObservationEvent)
        ]
        assert len(obs_events) == 2

        # 1) ThinkAction observation - should contain the standard message
        assert hasattr(obs_events[0].observation, "content")
        assert obs_events[0].observation.text == "Your thought has been logged."

        # 2) FinishAction observation - should contain the finish message
        assert hasattr(obs_events[1].observation, "content")
        assert obs_events[1].observation.text == "Analysis complete"

    def test_pause_during_confirmation_preserves_waiting_status(self):
        """Test that pausing during WAITING_FOR_CONFIRMATION preserves the status.

        This test reproduces the race condition issue where agent can be waiting
        for confirmation and the status is changed to paused instead. Waiting for
        confirmation is simply a special type of pause and should not be overridden.
        """
        # Create a pending action that puts agent in WAITING_FOR_CONFIRMATION state
        self._make_pending_action()

        # Verify we're in the expected state
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        )
        assert self.conversation.state.confirmation_policy == AlwaysConfirm()

        # Call pause() while in WAITING_FOR_CONFIRMATION state
        self.conversation.pause()

        # Status should remain WAITING_FOR_CONFIRMATION, not change to PAUSED
        # This is the key fix: waiting for confirmation is a special type of pause
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        )

        # Test that pause works correctly for other states
        # Reset to IDLE state
        with self.conversation._state:
            self.conversation._state.execution_status = ConversationExecutionStatus.IDLE

        # Pause from IDLE should change status to PAUSED
        self.conversation.pause()
        assert (
            self.conversation._state.execution_status
            == ConversationExecutionStatus.PAUSED
        )

        # Reset to RUNNING state
        with self.conversation._state:
            self.conversation._state.execution_status = (
                ConversationExecutionStatus.RUNNING
            )

        # Pause from RUNNING should change status to PAUSED
        self.conversation.pause()
        assert (
            self.conversation._state.execution_status
            == ConversationExecutionStatus.PAUSED
        )

    def test_is_confirmation_mode_active_property(self):
        """Test the is_confirmation_mode_active property behavior."""
        # Initially, no security analyzer and NeverConfirm policy
        assert self.conversation.state.security_analyzer is None
        assert self.conversation.state.confirmation_policy == NeverConfirm()
        assert not self.conversation.confirmation_policy_active
        assert not self.conversation.is_confirmation_mode_active

        # Set confirmation policy to AlwaysConfirm, but still no security analyzer
        self.conversation.set_confirmation_policy(AlwaysConfirm())
        assert self.conversation.state.security_analyzer is None
        assert self.conversation.state.confirmation_policy == AlwaysConfirm()
        assert self.conversation.confirmation_policy_active
        # Still False because no security analyzer
        assert not self.conversation.is_confirmation_mode_active

        # Create agent and set security analyzer on conversation state
        from openhands.sdk.security.llm_analyzer import LLMSecurityAnalyzer

        agent = Agent(
            llm=self.llm,
            tools=[Tool(name="test_tool")],
        )
        conversation_with_analyzer = Conversation(agent=agent)
        conversation_with_analyzer.set_security_analyzer(LLMSecurityAnalyzer())

        # Initially with security analyzer but NeverConfirm policy
        assert conversation_with_analyzer.state.security_analyzer is not None
        assert conversation_with_analyzer.state.confirmation_policy == NeverConfirm()
        assert not conversation_with_analyzer.confirmation_policy_active
        # False because policy is NeverConfirm
        assert not conversation_with_analyzer.is_confirmation_mode_active

        # Set confirmation policy to AlwaysConfirm with security analyzer
        conversation_with_analyzer.set_confirmation_policy(AlwaysConfirm())
        assert conversation_with_analyzer.state.security_analyzer is not None
        assert conversation_with_analyzer.state.confirmation_policy == AlwaysConfirm()
        assert conversation_with_analyzer.confirmation_policy_active
        # True because both conditions are met
        assert conversation_with_analyzer.is_confirmation_mode_active
