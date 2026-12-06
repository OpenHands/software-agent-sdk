"""
Unit tests for pause functionality.

Tests the core behavior: pause agent execution between steps.
Key requirements:
1. Multiple pause method calls successively only create one PauseEvent
2. Calling conversation.pause() while conversation.run() is still running in a
   separate thread will pause the agent
3. Calling conversation.run() on an already paused agent will resume it
"""

import asyncio
import threading
from collections.abc import Sequence
from typing import Any, ClassVar

import pytest
from pydantic import PrivateAttr, SecretStr

from openhands.sdk.agent import Agent
from openhands.sdk.conversation import Conversation, LocalConversation
from openhands.sdk.conversation.base import BaseConversation
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.conversation.state import (
    ConversationExecutionStatus,
    ConversationState,
)
from openhands.sdk.event import (
    ActionEvent,
    InterruptEvent,
    MessageEvent,
    ObservationEvent,
    PauseEvent,
)
from openhands.sdk.llm import (
    LLM,
    ImageContent,
    LLMCallContext,
    LLMResponse,
    Message,
    MessageToolCall,
    TextContent,
    TokenCallbackType,
)
from openhands.sdk.security.confirmation_policy import AlwaysConfirm
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import (
    Action,
    Observation,
    Tool,
    ToolDefinition,
    ToolExecutor,
    register_tool,
)


class PauseFunctionalityMockAction(Action):
    """Mock action schema for testing."""

    command: str


class PauseFunctionalityMockObservation(Observation):
    """Mock observation schema for testing."""

    result: str

    @property
    def to_llm_content(self) -> Sequence[TextContent | ImageContent]:
        return [TextContent(text=self.result)]


class BlockingExecutor(
    ToolExecutor[PauseFunctionalityMockAction, PauseFunctionalityMockObservation]
):
    def __init__(self, step_entered: threading.Event):
        self.step_entered: threading.Event = step_entered

    def __call__(
        self,
        action: PauseFunctionalityMockAction,
        conversation: BaseConversation | None = None,
    ) -> PauseFunctionalityMockObservation:
        # Signal we've entered tool execution for this step
        self.step_entered.set()
        return PauseFunctionalityMockObservation(result=f"Executed: {action.command}")


class TestExecutor(
    ToolExecutor[PauseFunctionalityMockAction, PauseFunctionalityMockObservation]
):
    """Test executor for pause functionality testing."""

    def __call__(
        self,
        action: PauseFunctionalityMockAction,
        conversation: BaseConversation | None = None,
    ) -> PauseFunctionalityMockObservation:
        return PauseFunctionalityMockObservation(result=f"Executed: {action.command}")


class PauseFunctionalityTestTool(
    ToolDefinition[PauseFunctionalityMockAction, PauseFunctionalityMockObservation]
):
    """Concrete tool for pause functionality testing."""

    name: ClassVar[str] = "test_tool"

    @classmethod
    def create(
        cls, conv_state=None, **params
    ) -> Sequence["PauseFunctionalityTestTool"]:
        return [
            cls(
                description="A test tool",
                action_type=PauseFunctionalityMockAction,
                observation_type=PauseFunctionalityMockObservation,
                executor=TestExecutor(),
            )
        ]


class BlockingTestTool(
    ToolDefinition[PauseFunctionalityMockAction, PauseFunctionalityMockObservation]
):
    """Concrete tool for blocking pause testing."""

    name: ClassVar[str] = "test_tool"

    @classmethod
    def create(
        cls, conv_state=None, step_entered=None, **params
    ) -> Sequence["BlockingTestTool"]:
        if step_entered is None:
            raise ValueError("step_entered is required for BlockingTestTool")
        return [
            cls(
                description="Blocking tool for pause test",
                action_type=PauseFunctionalityMockAction,
                observation_type=PauseFunctionalityMockObservation,
                executor=BlockingExecutor(step_entered),
            )
        ]


class RepeatingTestLLM(TestLLM):
    """A ``TestLLM`` that never exhausts: it repeats one scripted response.

    The run loop consumes scripted responses far faster than the test thread can
    observe them, so a finite script can be drained before ``pause()`` lands.
    That turns the run into ``ERROR`` (``TestLLMExhaustedError``) instead of
    ``PAUSED``. Repeating the response mirrors the infinite ``side_effect`` this
    test used before it was migrated to ``TestLLM``, so the pause assertion stays
    deterministic regardless of how many actions the loop emits first.
    """

    _template: Message = PrivateAttr()

    def __init__(self, template: Message, **data: Any) -> None:
        super().__init__(**data)
        self._template = template

    def completion(
        self,
        messages: list[Message],
        tools: Sequence[ToolDefinition] | None = None,
        add_security_risk_prediction: bool = False,
        on_token: TokenCallbackType | None = None,
        call_context: LLMCallContext | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        if not self._scripted_responses:
            self._scripted_responses.append(self._template)
        return super().completion(
            messages,
            tools,
            add_security_risk_prediction,
            on_token,
            call_context,
            **kwargs,
        )


class TestPauseFunctionality:
    """Test suite for pause functionality."""

    def setup_method(self):
        """Set up test fixtures."""

        self.llm: LLM = LLM(
            model="gpt-4o-mini", api_key=SecretStr("test-key"), usage_id="test-llm"
        )

        register_tool("test_tool", PauseFunctionalityTestTool)

        self.agent: Agent = Agent(
            llm=self.llm,
            tools=[Tool(name="test_tool")],
        )
        self.conversation: LocalConversation = Conversation(agent=self.agent)

    def _use_scripted_llm(self, responses: list[Message | Exception]) -> None:
        """Rebuild the agent and conversation around a TestLLM."""
        # A known model keeps agent setup from looking up vision profiles over HTTP.
        self.llm = TestLLM.from_messages(responses, model="gpt-4o-mini")
        self.agent = Agent(llm=self.llm, tools=[Tool(name="test_tool")])
        self.conversation = Conversation(agent=self.agent)

    def test_pause_basic_functionality(self):
        """Test basic pause operations."""
        # Test initial state
        assert (
            self.conversation.state.execution_status == ConversationExecutionStatus.IDLE
        )
        # Note: With lazy init, system prompt event not added until first use

        # Test pause method
        self.conversation.pause()
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.PAUSED
        )

        pause_events = [
            event
            for event in self.conversation.state.events
            if isinstance(event, PauseEvent)
        ]
        assert len(pause_events) == 1
        assert pause_events[0].source == "user"

    def test_pause_during_normal_execution(self):
        """Test pausing before run() starts - pause is reset and agent runs normally."""
        # LLM returns a message that finishes execution
        self._use_scripted_llm(
            [Message(role="assistant", content=[TextContent(text="Task completed")])]
        )

        # Send message and start execution
        self.conversation.send_message(
            Message(role="user", content=[TextContent(text="Hello")])
        )

        # Pause immediately (before run starts)
        self.conversation.pause()

        # Verify pause was set
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.PAUSED
        )

        # Run resets pause flag at start and proceeds normally
        self.conversation.run()

        # Agent should be finished (pause was reset at start of run)
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.FINISHED
        )

        # Should have pause event from the pause() call
        pause_events = [
            event
            for event in self.conversation.state.events
            if isinstance(event, PauseEvent)
        ]
        assert len(pause_events) == 1

    def test_resume_paused_agent(self):
        """Test pausing before run() - pause is reset and agent runs normally."""
        # LLM returns a message that finishes execution
        self._use_scripted_llm(
            [Message(role="assistant", content=[TextContent(text="Task completed")])]
        )

        # Send message
        self.conversation.send_message(
            Message(role="user", content=[TextContent(text="Hello")])
        )

        # Pause before run
        self.conversation.pause()
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.PAUSED
        )

        # First run() call resets pause and runs normally
        self.conversation.run()

        # Agent should be finished (pause was reset at start of run)
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.FINISHED
        )

        # Should have agent message since run completed normally
        agent_messages = [
            event
            for event in self.conversation.state.events
            if isinstance(event, MessageEvent) and event.source == "agent"
        ]
        assert len(agent_messages) == 1  # Agent ran and completed

    def test_pause_with_confirmation_mode(self):
        """Test that pause before run() with confirmation mode - pause is reset and agent waits for confirmation."""  # noqa: E501
        # LLM returns an action
        tool_call = MessageToolCall(
            id="call_1",
            name="test_tool",
            arguments='{"command": "test_command"}',
            origin="completion",
        )
        self._use_scripted_llm(
            [Message(role="assistant", content=[], tool_calls=[tool_call])]
        )

        # Enable confirmation mode
        self.conversation.set_confirmation_policy(AlwaysConfirm())
        self.conversation.pause()
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.PAUSED
        )

        # Send message
        self.conversation.send_message(
            Message(role="user", content=[TextContent(text="Execute command")])
        )

        # Run resets pause and proceeds to create action, then waits for confirmation
        self.conversation.run()

        # Pause should be reset, agent should be waiting for confirmation
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        )

        # Action did not execute (no ObservationEvent should be recorded)

        observations = [
            event
            for event in self.conversation.state.events
            if isinstance(event, ObservationEvent)
        ]
        assert len(observations) == 0

        # But there should be at least one ActionEvent pending confirmation
        action_events = [
            event
            for event in self.conversation.state.events
            if isinstance(event, ActionEvent)
        ]
        assert len(action_events) >= 1

    def test_multiple_pause_calls_create_one_event(self):
        """Test that multiple successive pause calls only create one PauseEvent."""
        # Call pause multiple times successively
        self.conversation.pause()
        self.conversation.pause()
        self.conversation.pause()

        # Should have only ONE pause event (requirement #1)
        pause_events = [
            event
            for event in self.conversation.state.events
            if isinstance(event, PauseEvent)
        ]
        assert len(pause_events) == 1, (
            f"Expected 1 PauseEvent, got {len(pause_events)}. "
            "Multiple successive pause calls should only create one PauseEvent."
        )

        # State should be paused
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.PAUSED
        )

    @pytest.mark.timeout(3)
    def test_pause_while_running_continuous_actions(self):
        step_entered = threading.Event()

        blocking_tool = BlockingTestTool.create(step_entered=step_entered)[0]
        register_tool("test_tool", blocking_tool)

        # LLM keeps emitting actions (no finish). The run pauses during the first
        # one; the response repeats indefinitely so the loop cannot drain the
        # script and fail with TestLLMExhaustedError before pause() takes effect.
        tool_call = MessageToolCall(
            id="call_loop",
            name="test_tool",
            arguments='{"command": "loop_forever"}',
            origin="completion",
        )
        llm = RepeatingTestLLM(
            Message(
                role="assistant",
                content=[TextContent(text="I'll execute loop_forever")],
                tool_calls=[tool_call],
            ),
            model="gpt-4o-mini",
        )
        agent = Agent(
            llm=llm,
            tools=[Tool(name="test_tool")],
        )
        conversation = Conversation(agent=agent, stuck_detection=False)

        # Swap them in for this test only
        self.agent = agent
        self.conversation = conversation

        # Seed a user message
        self.conversation.send_message(
            Message(
                role="user", content=[TextContent(text="Loop actions until paused")]
            )
        )

        run_exc: list[Exception | None] = [None]
        finished = threading.Event()

        def run_agent():
            try:
                self.conversation.run()
            except Exception as e:
                run_exc[0] = e
            finally:
                finished.set()

        t = threading.Thread(target=run_agent, daemon=True)
        t.start()

        # Wait until we're *inside* tool execution of the current iteration
        assert step_entered.wait(timeout=3.0), "Agent never reached tool execution"
        self.conversation.pause()
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.PAUSED
        )

        assert finished.wait(timeout=3.0), "run() did not exit after pause"
        t.join(timeout=0.1)
        assert run_exc[0] is None, f"Run thread failed with: {run_exc[0]}"

        # paused, not finished, exactly one PauseEvent
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.PAUSED
        )
        pause_events = [
            e for e in self.conversation.state.events if isinstance(e, PauseEvent)
        ]
        assert len(pause_events) == 1, f"Expected 1 PauseEvent, got {len(pause_events)}"

    def _hold_agent_startup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[threading.Event, threading.Event]:
        """Make run()/arun() block in agent startup until the test releases it.

        Agent startup (plugins, MCP servers, an ACP subprocess) runs inside run()
        before the run loop; the conversation is still IDLE there.
        """
        entered, release = threading.Event(), threading.Event()
        ready = LocalConversation._ensure_agent_ready

        def held_ready(conversation: LocalConversation) -> None:
            entered.set()
            assert release.wait(timeout=3.0), "test never released agent startup"
            ready(conversation)

        monkeypatch.setattr(LocalConversation, "_ensure_agent_ready", held_ready)
        return entered, release

    @pytest.mark.timeout(5)
    @pytest.mark.parametrize("paused_before_run", [False, True])
    @pytest.mark.parametrize("stop", ["pause", "interrupt"])
    def test_stop_during_run_startup_is_not_resumed(
        self, monkeypatch: pytest.MonkeyPatch, stop: str, paused_before_run: bool
    ):
        """pause()/interrupt() from another thread while run() is starting stops it.

        From IDLE the stop moves the conversation to PAUSED; run() must not treat
        that PAUSED as a resume request (requirement 2, not 3). From PAUSED (a
        resumed or restored conversation) the stop finds it already PAUSED; run()
        must not resume it either.
        """
        self._use_scripted_llm(
            [Message(role="assistant", content=[TextContent(text="Task completed")])]
        )
        self.conversation.send_message(
            Message(role="user", content=[TextContent(text="Hello")])
        )
        if paused_before_run:
            self.conversation.pause()
        entered, release = self._hold_agent_startup(monkeypatch)

        run_exc: list[Exception | None] = [None]

        def run_agent():
            try:
                self.conversation.run()
            except Exception as e:
                run_exc[0] = e

        t = threading.Thread(target=run_agent, daemon=True)
        t.start()
        assert entered.wait(timeout=3.0), "run() never reached agent startup"
        getattr(self.conversation, stop)()
        release.set()
        t.join(timeout=3.0)

        assert not t.is_alive(), "run() did not return"
        assert run_exc[0] is None, f"Run thread failed with: {run_exc[0]}"
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.PAUSED
        )
        assert isinstance(self.llm, TestLLM)
        assert self.llm.call_count == 0, "the LLM was called after the stop"

        # The pause is honoured once; the next run() resumes as before.
        self.conversation.run()
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.FINISHED
        )
        assert self.llm.call_count == 1

    @pytest.mark.timeout(5)
    @pytest.mark.asyncio
    @pytest.mark.parametrize("paused_before_run", [False, True])
    @pytest.mark.parametrize("stop", ["pause", "interrupt"])
    async def test_stop_during_arun_startup_is_not_resumed(
        self, monkeypatch: pytest.MonkeyPatch, stop: str, paused_before_run: bool
    ):
        """Same for arun(): agent startup runs in a worker thread there.

        interrupt() cancels the arun() task while it awaits that worker, before
        the run loop's CancelledError handler is in place.
        """
        self._use_scripted_llm(
            [Message(role="assistant", content=[TextContent(text="Task completed")])]
        )
        self.conversation.send_message(
            Message(role="user", content=[TextContent(text="Hello")])
        )
        if paused_before_run:
            self.conversation.pause()
        entered, release = self._hold_agent_startup(monkeypatch)

        task = asyncio.create_task(self.conversation.arun())
        assert await asyncio.to_thread(entered.wait, 3.0), (
            "arun() never reached agent startup"
        )
        getattr(self.conversation, stop)()
        release.set()
        await asyncio.wait_for(task, timeout=3.0)

        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.PAUSED
        )
        assert isinstance(self.llm, TestLLM)
        assert self.llm.call_count == 0, "the LLM was called after the stop"
        if stop == "interrupt" and not paused_before_run:
            assert any(
                isinstance(e, InterruptEvent) for e in self.conversation.state.events
            )

    @pytest.mark.timeout(5)
    @pytest.mark.parametrize("stop", ["pause", "interrupt"])
    def test_stop_during_run_startup_from_error_keeps_error(
        self, monkeypatch: pytest.MonkeyPatch, stop: str
    ):
        """pause() changes only IDLE/RUNNING, so a stop during startup from ERROR
        must still keep run() from moving ERROR to RUNNING and calling the LLM."""
        self._use_scripted_llm(
            [
                RuntimeError("provider error"),
                Message(role="assistant", content=[TextContent(text="Task completed")]),
            ]
        )
        self.conversation.send_message(
            Message(role="user", content=[TextContent(text="Hello")])
        )
        with pytest.raises(ConversationRunError):
            self.conversation.run()
        self.conversation.send_message(
            Message(role="user", content=[TextContent(text="Try again")])
        )
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.ERROR
        )
        assert isinstance(self.llm, TestLLM)
        assert self.llm.call_count == 1
        entered, release = self._hold_agent_startup(monkeypatch)

        t = threading.Thread(target=self.conversation.run, daemon=True)
        t.start()
        assert entered.wait(timeout=3.0), "run() never reached agent startup"
        getattr(self.conversation, stop)()
        release.set()
        t.join(timeout=3.0)

        assert not t.is_alive(), "run() did not return"
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.ERROR
        )
        assert self.llm.call_count == 1, "the LLM was called after the stop"

        self.conversation.run()
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.FINISHED
        )
        assert self.llm.call_count == 2

    @pytest.mark.timeout(5)
    @pytest.mark.parametrize("stop", ["pause", "interrupt"])
    def test_stop_during_run_startup_does_not_confirm_pending_actions(
        self, monkeypatch: pytest.MonkeyPatch, stop: str
    ):
        """In confirmation mode run() confirms pending actions; a stop during its
        startup must leave them pending instead."""
        tool_call = MessageToolCall(
            id="call_1",
            name="test_tool",
            arguments='{"command": "test_command"}',
            origin="completion",
        )
        self._use_scripted_llm(
            [
                Message(role="assistant", content=[], tool_calls=[tool_call]),
                Message(role="assistant", content=[TextContent(text="Task completed")]),
            ]
        )
        self.conversation.set_confirmation_policy(AlwaysConfirm())
        self.conversation.send_message(
            Message(role="user", content=[TextContent(text="Execute command")])
        )
        self.conversation.run()
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        )
        entered, release = self._hold_agent_startup(monkeypatch)

        t = threading.Thread(target=self.conversation.run, daemon=True)
        t.start()
        assert entered.wait(timeout=3.0), "run() never reached agent startup"
        getattr(self.conversation, stop)()
        release.set()
        t.join(timeout=3.0)

        assert not t.is_alive(), "run() did not return"
        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        )
        assert not any(
            isinstance(e, ObservationEvent) for e in self.conversation.state.events
        ), "a pending action ran after the stop"

        self.conversation.run()
        assert any(
            isinstance(e, ObservationEvent) for e in self.conversation.state.events
        )

    @pytest.mark.timeout(5)
    def test_pause_racing_resume_of_paused_conversation_is_kept(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """A pause() on a PAUSED conversation that lands while run() is moving it
        to RUNNING (after the pause count was read) must still stop the run.

        The pause is injected from another thread right before that transition.
        """
        self._use_scripted_llm(
            [Message(role="assistant", content=[TextContent(text="Task completed")])]
        )
        self.conversation.send_message(
            Message(role="user", content=[TextContent(text="Hello")])
        )
        self.conversation.pause()
        pauses: list[threading.Thread] = []
        transition = ConversationState.transition

        def transition_with_racing_pause(
            state: ConversationState, to: ConversationExecutionStatus, reason: str
        ) -> None:
            if to == ConversationExecutionStatus.RUNNING and not pauses:
                pauses.append(threading.Thread(target=self.conversation.pause))
                pauses[0].start()
                # Give a pause() that skips the state lock time to return.
                pauses[0].join(timeout=0.2)
            transition(state, to, reason)

        monkeypatch.setattr(
            ConversationState, "transition", transition_with_racing_pause
        )
        self.conversation.run()
        pauses[0].join(timeout=3.0)

        assert (
            self.conversation.state.execution_status
            == ConversationExecutionStatus.PAUSED
        )
        assert isinstance(self.llm, TestLLM)
        assert self.llm.call_count == 0, "the LLM was called after the pause"
