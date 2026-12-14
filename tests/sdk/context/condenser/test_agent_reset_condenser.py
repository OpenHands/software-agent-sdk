"""Agent-controlled context reset: the condense tool, warnings and fallback."""

import asyncio
from typing import Any

import pytest
from litellm.types.utils import Delta, ModelResponseStream, StreamingChoices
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
from openhands.sdk.conversation.types import ConversationCallbackType
from openhands.sdk.event import (
    ActionEvent,
    Condensation,
    CondensationRequest,
    ContextWarningEvent,
    Event,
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
    CondenseObservation,
)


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
    scripted: list[Message | Exception],
    *,
    callbacks: list[ConversationCallbackType] | None = None,
    **condenser: Any,
) -> tuple[LocalConversation, RecordingLLM]:
    llm = RecordingLLM.from_messages(scripted)
    assert isinstance(llm, RecordingLLM)
    agent = Agent(
        llm=llm,
        tools=[],
        include_default_tools=["FinishTool", "ThinkTool"],
        condenser=AgentResetCondenser(**condenser),
    )
    conversation = Conversation(agent=agent, callbacks=callbacks)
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


def test_reset_keeps_user_message_sent_between_condense_action_and_observation():
    follow_up = "Please also check the release notes."

    def on_event(event: Event) -> None:
        if isinstance(event, ActionEvent) and event.tool_name == "condense":
            conversation.send_message(follow_up)

    conversation, llm = _conversation(
        [_condense(), _say("Done.")], callbacks=[on_event]
    )
    conversation.send_message("Reset now.")
    conversation.run()

    after_reset = _text(llm.requests[1])
    assert after_reset.count(follow_up) == 1
    assert after_reset.index(AGENT_RESET_NOTICE) < after_reset.index(follow_up)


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


@pytest.mark.parametrize("mixed", [False, True])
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


def _assert_pending_after_reset(conversation, llm, follow_up):
    initial, deciding, fresh = map(_text, llm.requests)
    assert follow_up not in initial
    assert deciding.count(follow_up) == 1
    assert fresh.count(follow_up) == 1
    assert "original task" not in fresh
    assert AGENT_RESET_NOTICE in fresh
    events = [
        Event.model_validate_json(e.model_dump_json())
        for e in conversation.state.events
    ]
    reset = next(e for e in events if isinstance(e, Condensation))
    replay = AgentResetCondenser().condense(
        View.from_events(events[: events.index(reset)])
    )
    assert isinstance(replay, Condensation)
    assert replay.forgotten_event_ids == reset.forgotten_event_ids
    assert replay.summary_offset == reset.summary_offset


def test_reset_keeps_user_input_from_sync_token_callback(monkeypatch):
    follow_up = "Please check BRAVO493."
    conversation, llm = _conversation(
        [
            _calls(_tool_call("think", '{"thought": "first"}', "one")),
            _condense("checkpoint"),
            _say("Done."),
        ]
    )
    original = RecordingLLM.completion

    def stream(self, messages, *args, on_token=None, **kwargs):
        result = original(self, messages, *args, **kwargs)
        if len(self.requests) == 1:
            assert on_token is not None
            on_token(
                ModelResponseStream(
                    choices=[
                        StreamingChoices(
                            delta=Delta(role="assistant", content="Thinking")
                        )
                    ]
                )
            )
        return result

    monkeypatch.setattr(RecordingLLM, "completion", stream)
    conversation.set_token_callbacks([lambda _: conversation.send_message(follow_up)])
    try:
        conversation.send_message("original task")
        conversation.run()
        _assert_pending_after_reset(conversation, llm, follow_up)
    finally:
        conversation.close()


@pytest.mark.parametrize("use_async", [False, True])
def test_reset_keeps_user_input_between_sibling_actions(use_async):
    follow_up = "Please check CHARLIE741."

    def inject(event: Event) -> None:
        if isinstance(event, ActionEvent) and event.tool_call_id == "one":
            conversation.send_message(follow_up)

    conversation, llm = _conversation(
        [
            _calls(
                _tool_call("think", '{"thought": "first"}', "one"),
                _tool_call("think", '{"thought": "second"}', "two"),
            ),
            _condense("checkpoint"),
            _say("Done."),
        ],
        callbacks=[inject],
    )
    try:
        conversation.send_message("original task")
        if use_async:
            asyncio.run(conversation.arun())
        else:
            conversation.run()
        events = list(conversation.state.events)
        one, two, _ = [e for e in events if isinstance(e, ActionEvent)]
        assert one.llm_response_id == two.llm_response_id
        between = events[events.index(one) + 1 : events.index(two)]
        assert len(between) == 1 and isinstance(between[0], MessageEvent)
        assert _text([between[0].llm_message]) == follow_up
        _assert_pending_after_reset(conversation, llm, follow_up)
    finally:
        conversation.close()


@pytest.mark.parametrize("first_tool", [False, True])
async def test_reset_keeps_input_sent_during_preceding_request(monkeypatch, first_tool):
    first = (
        _calls(_tool_call("think", '{"thought":"ALPHA"}', "call_think"))
        if first_tool
        else _say("ALPHA")
    )
    conversation, llm = _conversation([first, _condense("checkpoint"), _say("Done.")])
    original = RecordingLLM.acompletion
    pending = ["Also say BRAVO493.", "Then say CHARLIE123."]

    async def inject(self, messages, *args, **kwargs):
        if not self.requests:
            # The prompt is fixed, but the response has not yet been recorded.
            for text in pending:
                await asyncio.to_thread(conversation.send_message, text)
        return await original(self, messages, *args, **kwargs)

    monkeypatch.setattr(RecordingLLM, "acompletion", inject)
    try:
        conversation.send_message("Say ALPHA.")
        await conversation.arun()
        before, deciding, after = map(_text, llm.requests)
        assert "Say ALPHA." in before and "Say ALPHA." not in after
        for text in pending:
            assert text not in before and deciding.count(text) == 1
            assert after.count(text) == 1
        assert (
            after.index(pending[0])
            < after.index(pending[1])
            < after.index(AGENT_RESET_NOTICE)
        )

        # Recompute the decision from persisted events *before* the reset.
        events = list(conversation.state.events)
        reset = next(e for e in events if isinstance(e, Condensation))
        restored = [
            Event.model_validate_json(e.model_dump_json())
            for e in events[: events.index(reset)]
        ]
        replay = AgentResetCondenser().condense(View.from_events(restored))
        assert isinstance(replay, Condensation)
        assert replay.forgotten_event_ids == reset.forgotten_event_ids
        assert replay.summary_offset == reset.summary_offset
    finally:
        conversation.close()


def test_later_reply_retires_previously_unseen_input():
    first, follow_up = _user("first"), _user("follow-up")
    reply = _agent("first answer").model_copy(
        update={"unseen_user_message_ids": (follow_up.id,)}
    )
    events = [_system(), first, follow_up, reply, _agent("second answer")]
    events.extend(_condense_pair())
    reset = AgentResetCondenser().condense(View.from_events(events))
    assert isinstance(reset, Condensation)
    assert follow_up.id in reset.forgotten_event_ids


def test_legacy_response_before_reset_uses_event_order():
    old, answered, pending = _user("old"), _agent("done"), _user("pending")
    events = [_system(), old, answered, pending, *_condense_pair()]
    restored = []
    for event in events:
        payload = event.model_dump_json()
        assert "unseen_user_message_ids" not in payload
        restored.append(Event.model_validate_json(payload))
    reset = AgentResetCondenser().condense(View.from_events(restored))
    assert isinstance(reset, Condensation)
    assert old.id in reset.forgotten_event_ids
    assert pending.id not in reset.forgotten_event_ids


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
    fallback = _summarizer(_say("SUMMARY"), _say("REDUNDANT"))
    condenser = AgentResetCondenser(hard_condenser=fallback)

    condensation = condenser.condense(View.from_events(events))

    assert isinstance(condensation, Condensation)
    assert condensation.summary == f"{HARD_RESET_NOTICE}\n\nSUMMARY"
    assert pending.id not in condensation.forgotten_event_ids
    view = View.from_events([*events, condensation])
    assert [e.id for e in view.events][-1] == pending.id
    assert isinstance(view.events[0], SystemPromptEvent)

    # Rejected again with only the summary left: stop instead of paying for a
    # summary of the summary.
    warning = ContextWarningEvent(threshold=0.75, input_tokens=900, input_limit=1000)
    again = View.from_events([*events, condensation, warning, CondensationRequest()])
    with pytest.raises(NoCondensationAvailableException):
        condenser.condense(again)
    assert isinstance(fallback.llm, TestLLM)
    assert fallback.llm.remaining_responses == 1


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
