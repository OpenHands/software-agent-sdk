"""Agent-controlled context reset: the condense tool, warnings and fallback."""

import asyncio
from typing import Any

import pytest
from pydantic import PrivateAttr, ValidationError

from openhands.sdk.agent import Agent
from openhands.sdk.context.condenser import (
    AgentResetCondenser,
    LLMSummarizingCondenser,
    NoCondensationAvailableException,
)
from openhands.sdk.context.condenser.agent_reset_condenser import (
    AGENT_RESET_NOTICE,
    HARD_RESET_NOTICE,
)
from openhands.sdk.context.condenser.utils import get_total_token_count
from openhands.sdk.context.view import View
from openhands.sdk.conversation import Conversation
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.event import (
    ActionEvent,
    Condensation,
    CondensationRequest,
    ContextWarningEvent,
    MessageEvent,
    ObservationEvent,
    SystemPromptEvent,
)
from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.llm.exceptions import LLMContextWindowExceedError
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool.builtins.condense import (
    CONDENSE_NOT_SOLE,
    CondenseAction,
    CondenseExecutor,
    CondenseObservation,
)
from openhands.sdk.tool.builtins.think import ThinkAction, ThinkObservation


class RecordingLLM(TestLLM):
    """A scripted LLM that remembers the messages of every request."""

    _requests: list[list[Message]] = PrivateAttr(default_factory=list)

    def completion(self, messages: list[Message], *args: Any, **kwargs: Any):
        self._requests.append(list(messages))
        return super().completion(messages, *args, **kwargs)

    @property
    def requests(self) -> list[list[Message]]:
        return self._requests


def _tool_call(name: str, arguments: str, call_id: str) -> MessageToolCall:
    return MessageToolCall(
        id=call_id, name=name, arguments=arguments, origin="completion"
    )


def _calls(*calls: MessageToolCall) -> Message:
    return Message(
        role="assistant", content=[TextContent(text="")], tool_calls=list(calls)
    )


def _say(text: str) -> Message:
    return Message(role="assistant", content=[TextContent(text=text)])


def _condense(message: str | None = None, call_id: str = "call_condense") -> Message:
    arguments = (
        "{}" if message is None else f'{{"message_to_future_self": "{message}"}}'
    )
    return _calls(_tool_call("condense", arguments, call_id))


def _text(messages: list[Message]) -> str:
    return "\n".join(
        content.text
        for message in messages
        if message.role != "system"
        for content in message.content
        if isinstance(content, TextContent)
    )


def _conversation(
    scripted: list[Message | Exception], **condenser: Any
) -> tuple[LocalConversation, RecordingLLM]:
    llm = RecordingLLM.from_messages(scripted)
    assert isinstance(llm, RecordingLLM)
    agent = Agent(
        llm=llm,
        tools=[],
        include_default_tools=["FinishTool", "ThinkTool"],
        condenser=AgentResetCondenser(**condenser),
    )
    conversation = Conversation(agent=agent)
    assert isinstance(conversation, LocalConversation)
    return conversation, llm


def test_condense_tool_is_attached_only_in_agent_reset_mode():
    reset, _ = _conversation([])
    reset._ensure_agent_ready()
    assert "condense" in reset.agent.tools_map

    plain = Conversation(agent=Agent(llm=TestLLM.from_messages([]), tools=[]))
    assert isinstance(plain, LocalConversation)
    plain._ensure_agent_ready()
    assert "condense" not in plain.agent.tools_map


def test_condense_clears_history_and_keeps_message_verbatim():
    conversation, llm = _conversation(
        [
            _calls(_tool_call("think", '{"thought": "noted"}', "call_think")),
            _say("Noted."),
            _condense("Code word: PELICAN. Next: write tests."),
            _say("Back, and I read my notes."),
        ]
    )
    conversation.send_message("Remember the code word is PELICAN.")
    conversation.run()
    conversation.send_message("Please condense now.")
    conversation.run()

    after_reset = _text(llm.requests[-1])
    assert "Remember the code word" not in after_reset
    assert "Noted." not in after_reset
    assert "Please condense now." in after_reset
    assert AGENT_RESET_NOTICE in after_reset
    assert "Code word: PELICAN. Next: write tests." in after_reset
    # The user's request stays before the notice, so it reads as already handled.
    assert after_reset.index("Please condense now.") < after_reset.index(
        AGENT_RESET_NOTICE
    )
    assert llm.requests[-1][0].role == "system"

    # Nothing was deleted from the log, and a cold rebuild gives the same view.
    events = list(conversation.state.events)
    assert sum(isinstance(e, Condensation) for e in events) == 1
    assert any(
        isinstance(e, MessageEvent) and "Remember the code word" in str(e)
        for e in events
    )
    rebuilt = View.from_events(events)
    assert [e.id for e in rebuilt.events] == [
        e.id for e in conversation.state.view.events
    ]


def test_condense_without_message_uses_plain_notice():
    conversation, llm = _conversation([_condense(), _say("Fresh start.")])
    conversation.send_message("Go.")
    conversation.run()

    assert AGENT_RESET_NOTICE in _text(llm.requests[-1])
    assert "Message from your past self" not in _text(llm.requests[-1])


def test_condense_alongside_other_tools_clears_nothing():
    conversation, llm = _conversation(
        [
            _calls(
                _tool_call("think", '{"thought": "x"}', "call_think"),
                _tool_call("condense", "{}", "call_condense"),
            ),
            _say("Understood."),
        ]
    )
    conversation.send_message("Remember PELICAN.")
    conversation.run()

    assert not any(isinstance(e, Condensation) for e in conversation.state.events)
    observation = next(
        e
        for e in conversation.state.events
        if isinstance(e, ObservationEvent) and e.tool_name == "condense"
    )
    assert observation.observation.is_error
    assert CONDENSE_NOT_SOLE in _text(llm.requests[-1])
    assert "Remember PELICAN." in _text(llm.requests[-1])


@pytest.mark.parametrize("mixed", [True, False])
@pytest.mark.parametrize("use_async", [False, True])
def test_resume_condense_checks_only_the_active_branch(mixed, use_async):
    single = _condense()
    batch = _calls(
        _tool_call("think", '{"thought":"x"}', "call_think"),
        _tool_call("condense", "{}", "call_condense"),
    )
    original, abandoned = (batch, single) if mixed else (single, batch)
    conversation, _ = _conversation(
        [original, _say("first"), abandoned, _say("second"), _say("resumed")]
    )
    try:
        conversation.send_message("root")
        root = conversation.state.events[-1]
        conversation.run()
        action = next(
            e
            for e in conversation.state.events
            if isinstance(e, ActionEvent) and e.tool_name == "condense"
        )
        conversation.navigate_to(root.id)
        conversation.send_message("alternative")
        conversation.run()
        conversation.navigate_to(action.id)
        conversation.send_message("resume")
        if use_async:
            asyncio.run(conversation.arun())
        else:
            conversation.run()
        active = conversation.state.active_branch()
        result = next(
            e
            for e in active
            if isinstance(e, ObservationEvent) and e.action_id == action.id
        )
        assert result.observation.is_error == mixed
        assert any(isinstance(e, Condensation) for e in active) == (not mixed)
    finally:
        conversation.close()


def _condense_pair(
    message: str | None = "handoff",
) -> tuple[ActionEvent, ObservationEvent]:
    action = ActionEvent(
        thought=[],
        action=CondenseAction(message_to_future_self=message),
        tool_name="condense",
        tool_call_id="call_condense",
        tool_call=_tool_call("condense", "{}", "call_condense"),
        llm_response_id="response_condense",
    )
    observation = ObservationEvent(
        observation=CondenseObservation.from_text("accepted"),
        action_id=action.id,
        tool_name="condense",
        tool_call_id="call_condense",
    )
    return action, observation


def _system() -> SystemPromptEvent:
    return SystemPromptEvent(
        system_prompt=TextContent(text="You are an agent."), tools=[]
    )


def _user(text: str) -> MessageEvent:
    return MessageEvent(
        source="user",
        llm_message=Message(role="user", content=[TextContent(text=text)]),
    )


def _agent(text: str) -> MessageEvent:
    return MessageEvent(
        source="agent",
        llm_message=Message(role="assistant", content=[TextContent(text=text)]),
    )


def test_reset_keeps_user_input_the_agent_has_not_answered():
    """A message recorded while the condense call was in flight, and one that
    arrived after its result, both survive the reset."""
    action, observation = _condense_pair()
    in_flight, later = _user("sent during the call"), _user("sent afterwards")
    events = [_system(), _user("old task"), _agent("done"), in_flight, action]
    events += [observation, later]

    condensation = AgentResetCondenser().condense(View.from_events(events))

    assert isinstance(condensation, Condensation)
    view = View.from_events([*events, condensation])
    assert [type(e).__name__ for e in view.events] == [
        "SystemPromptEvent",
        "MessageEvent",
        "CondensationSummaryEvent",
        "MessageEvent",
    ]
    assert view.events[1].id == in_flight.id
    assert view.events[3].id == later.id
    # Applying the reset settles it: the next step leaves the view alone.
    assert AgentResetCondenser().condense(view) is view


def test_reset_keeps_user_input_sent_while_condense_runs():
    """A message recorded between the condense call and its result (a callback
    on the action can send one) comes after the reset notice."""
    action, observation = _condense_pair()
    during = _user("sent while condense ran")
    events = [_system(), _user("old task"), _agent("done"), action, during]
    events += [observation]

    condensation = AgentResetCondenser().condense(View.from_events(events))

    assert isinstance(condensation, Condensation)
    view = View.from_events([*events, condensation])
    assert [type(e).__name__ for e in view.events] == [
        "SystemPromptEvent",
        "CondensationSummaryEvent",
        "MessageEvent",
    ]
    assert view.events[2].id == during.id


def test_follow_up_sent_from_a_callback_on_condense_reaches_the_model():
    llm = RecordingLLM.from_messages([_condense("handoff"), _say("On it.")])
    assert isinstance(llm, RecordingLLM)
    agent = Agent(llm=llm, tools=[], condenser=AgentResetCondenser())
    holder: list[LocalConversation] = []

    def follow_up(event: Any) -> None:
        if isinstance(event, ActionEvent) and event.tool_name == "condense":
            holder[0].send_message("Also check the release notes.")

    conversation = Conversation(agent=agent, callbacks=[follow_up])
    assert isinstance(conversation, LocalConversation)
    holder.append(conversation)
    conversation.send_message("Reset now.")
    conversation.run()

    assert _text(llm.requests[-1]).count("Also check the release notes.") == 1


def test_reset_keeps_input_the_last_answer_never_saw():
    """A message sent while the model wrote its previous answer is still
    unanswered: that answer's request did not contain it."""
    action, observation = _condense_pair()
    task, during = _user("task"), _user("sent while the answer was written")
    answer = _agent("done").model_copy(update={"unseen_user_message_ids": (during.id,)})
    events = [_system(), task, during, answer, action, observation]

    condensation = AgentResetCondenser().condense(View.from_events(events))

    assert isinstance(condensation, Condensation)
    view = View.from_events([*events, condensation])
    assert [e.id for e in view.events if isinstance(e, MessageEvent)] == [during.id]


def test_reset_keeps_input_sent_between_the_last_calls_of_a_response():
    action, observation = _condense_pair()
    first, second = _think_call("call_a"), _think_call("call_b")
    between = _user("sent between the calls")
    events = [_system(), _user("task"), first, between, second]
    events += [_think_result(first), _think_result(second), action, observation]

    condensation = AgentResetCondenser().condense(View.from_events(events))

    assert isinstance(condensation, Condensation)
    view = View.from_events([*events, condensation])
    assert [e.id for e in view.events if isinstance(e, MessageEvent)] == [between.id]


def _think_call(call_id: str) -> ActionEvent:
    return ActionEvent(
        thought=[],
        action=ThinkAction(thought=call_id),
        tool_name="think",
        tool_call_id=call_id,
        tool_call=_tool_call("think", "{}", call_id),
        llm_response_id="response_think",
    )


def _think_result(action: ActionEvent) -> ObservationEvent:
    return ObservationEvent(
        observation=ThinkObservation.from_text("noted"),
        action_id=action.id,
        tool_name="think",
        tool_call_id=action.tool_call_id,
    )


class InterruptingLLM(RecordingLLM):
    """Logs a user message while the first response is being generated."""

    _send: Any = PrivateAttr(default=None)

    def completion(self, messages: list[Message], *args: Any, **kwargs: Any):
        if not self.requests and self._send is not None:
            self._send("Also check the release notes.")
        return super().completion(messages, *args, **kwargs)


def test_message_sent_during_generation_survives_a_later_reset():
    llm = InterruptingLLM.from_messages(
        [
            _calls(_tool_call("think", '{"thought": "a"}', "call_think")),
            _condense("handoff"),
            _say("On it."),
        ]
    )
    assert isinstance(llm, InterruptingLLM)
    conversation = Conversation(
        agent=Agent(
            llm=llm,
            tools=[],
            include_default_tools=["FinishTool", "ThinkTool"],
            condenser=AgentResetCondenser(),
        )
    )
    assert isinstance(conversation, LocalConversation)
    llm._send = conversation.send_message
    conversation.send_message("Think, then reset.")
    conversation.run()

    think = next(
        e
        for e in conversation.state.events
        if isinstance(e, ActionEvent) and e.tool_name == "think"
    )
    assert think.unseen_user_message_ids
    assert _text(llm.requests[-1]).count("Also check the release notes.") == 1
    assert "Think, then reset." not in _text(llm.requests[-1])


def test_failed_condense_call_does_not_reset():
    action, _ = _condense_pair()
    failed = ObservationEvent(
        observation=CondenseObservation.from_text("no", is_error=True),
        action_id=action.id,
        tool_name="condense",
        tool_call_id="call_condense",
    )
    view = View.from_events([_system(), _user("task"), action, failed])

    assert AgentResetCondenser().condense(view) is view


def _summarizer(*responses: Message) -> LLMSummarizingCondenser:
    return LLMSummarizingCondenser(
        llm=TestLLM.from_messages(list(responses), usage_id="condenser")
    )


def test_emergency_reset_summarizes_old_history_and_keeps_pending_input():
    pending = _user("new question")
    events = [_system(), _user("old task"), _agent("old answer"), pending]
    events.append(CondensationRequest())
    condenser = AgentResetCondenser(hard_condenser=_summarizer(_say("SUMMARY")))

    condensation = condenser.condense(View.from_events(events))

    assert isinstance(condensation, Condensation)
    assert condensation.summary == f"{HARD_RESET_NOTICE}\n\nSUMMARY"
    assert pending.id not in condensation.forgotten_event_ids
    view = View.from_events([*events, condensation])
    assert [e.id for e in view.events][-1] == pending.id
    assert isinstance(view.events[0], SystemPromptEvent)

    # Rejected again with only the summary left: stop instead of paying for a
    # summary of the summary.
    again = View.from_events([*events, condensation, CondensationRequest()])
    with pytest.raises(NoCondensationAvailableException):
        condenser.condense(again)


def test_emergency_reset_requires_a_usable_summary():
    events = [_system(), _user("task"), _agent("answer"), CondensationRequest()]
    condenser = AgentResetCondenser(hard_condenser=_summarizer(_say("  ")))

    with pytest.raises(NoCondensationAvailableException):
        condenser.condense(View.from_events(events))


def test_context_window_error_without_fallback_ends_the_run():
    conversation, _ = _conversation([LLMContextWindowExceedError("too long")])
    conversation.send_message("Go.")

    condenser = conversation.agent.condenser
    assert isinstance(condenser, AgentResetCondenser)
    assert not condenser.handles_condensation_requests()
    with pytest.raises(Exception):
        conversation.run()
    assert not any(
        isinstance(e, CondensationRequest | Condensation)
        for e in conversation.state.events
    )


def test_context_window_error_with_fallback_recovers():
    conversation, llm = _conversation(
        [
            _say("first answer"),
            LLMContextWindowExceedError("too long"),
            _say("recovered"),
        ],
        hard_condenser=_summarizer(_say("SUMMARY")),
    )
    conversation.send_message("first")
    conversation.run()
    conversation.send_message("second")
    conversation.run()

    last = _text(llm.requests[-1])
    assert HARD_RESET_NOTICE in last and "SUMMARY" in last
    assert "first answer" not in last
    assert last.rstrip().endswith("second")


def test_context_warning_reports_the_highest_new_threshold_once(monkeypatch):
    monkeypatch.setenv("ALLOW_SHORT_CONTEXT_WINDOWS", "true")
    events = [_system(), _user("word " * 400)]
    tokens = get_total_token_count(events, TestLLM.from_messages([]))
    llm = TestLLM.from_messages([], max_input_tokens=int(tokens / 0.25))
    condenser = AgentResetCondenser(warning_thresholds=(0.1, 0.2, 0.99))

    warning = condenser.context_warning(View.from_events(events), llm)

    assert warning is not None
    assert warning.threshold == 0.2
    assert warning.input_tokens == tokens
    assert condenser.context_warning(View.from_events([*events, warning]), llm) is None


def test_context_warning_needs_a_known_limit():
    view = View.from_events([_system(), _user("hello")])
    llm = TestLLM.from_messages([], model="unknown-model-xyz")

    assert AgentResetCondenser().context_warning(view, llm) is None


def test_agent_step_records_warning_before_the_request():
    conversation, llm = _conversation([_say("ok")], warning_thresholds=(0.0001, 0.5))
    conversation.agent.llm.max_input_tokens = 100_000
    conversation.send_message("hi")
    conversation.run()

    warnings = [
        e for e in conversation.state.events if isinstance(e, ContextWarningEvent)
    ]
    assert len(warnings) == 1
    assert "Context warning" in _text(llm.requests[0])


@pytest.mark.parametrize("thresholds", [(0.8, 0.7), (0.0,), (0.5, 1.5), (0.5, 0.5)])
def test_warning_thresholds_must_ascend_within_the_limit(thresholds):
    with pytest.raises(ValidationError):
        AgentResetCondenser(warning_thresholds=thresholds)


def test_agent_reset_condenser_round_trips_with_the_agent():
    agent = Agent(
        llm=TestLLM.from_messages([]),
        tools=[],
        condenser=AgentResetCondenser(
            warning_thresholds=(0.6, 0.9), hard_condenser=_summarizer()
        ),
    )

    restored = Agent.model_validate_json(agent.model_dump_json())

    assert isinstance(restored.condenser, AgentResetCondenser)
    assert restored.condenser.warning_thresholds == (0.6, 0.9)
    assert restored.condenser.hard_condenser is not None


def test_condense_works_on_the_async_path():
    conversation, llm = _conversation(
        [_say("Noted."), _condense("PELICAN"), _say("Back.")]
    )
    conversation.send_message("Remember PELICAN.")
    asyncio.run(conversation.arun())
    conversation.send_message("Condense please.")
    asyncio.run(conversation.arun())

    last = _text(llm.requests[-1])
    assert "Noted." not in last
    assert f"{AGENT_RESET_NOTICE}\n\nMessage from your past self:\nPELICAN" in last


def test_condense_tool_reads_only_the_tail_of_a_long_log(monkeypatch):
    conversation, _ = _conversation([])
    conversation._ensure_agent_ready()
    state = conversation.state
    for index in range(2_000):
        state.append_event(
            MessageEvent(
                source="user",
                llm_message=Message(
                    role="user", content=[TextContent(text=f"old {index}")]
                ),
            )
        )
    action, _ = _condense_pair()
    state.append_event(action)
    events = state.events
    assert isinstance(action.action, CondenseAction)

    log_type = type(events)
    read = log_type.__getitem__
    reads: list[Any] = []

    def counting_getitem(self, idx):
        reads.append(idx)
        return read(self, idx)

    def no_iteration(self):
        pytest.fail("the condense tool walked the whole event log")

    monkeypatch.setattr(log_type, "__getitem__", counting_getitem)
    monkeypatch.setattr(log_type, "__iter__", no_iteration)
    observation = CondenseExecutor()(action.action, conversation)

    assert not observation.is_error
    assert len(reads) <= 3
