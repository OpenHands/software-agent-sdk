"""Tests for opt-in PruneLastResultTool and ObservationPrunedEvent (#6514)."""

from __future__ import annotations

import json
import logging
from unittest.mock import Mock, patch

import pytest
from pydantic import TypeAdapter, ValidationError

from openhands.sdk import LLM, Agent, Conversation, Tool
from openhands.sdk.agent.utils import prepare_llm_messages
from openhands.sdk.context.condenser.base import CondenserBase
from openhands.sdk.context.view import View
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.visualizer.default import DefaultConversationVisualizer
from openhands.sdk.event import (
    AgentErrorEvent,
    Condensation,
    CondensationRequest,
    Event,
    MessageEvent,
    ObservationEvent,
    ObservationPrunedEvent,
    PrunedObservation,
    UserRejectObservation,
)
from openhands.sdk.llm import ImageContent, Message, MessageToolCall, TextContent
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool.builtins import (
    BUILT_IN_TOOL_CLASSES,
    BUILT_IN_TOOLS,
    PruneLastResultAction,
    PruneLastResultExecutor,
    PruneLastResultObservation,
    PruneLastResultTool,
    ThinkExecutor,
    ThinkObservation,
)
from openhands.sdk.tool.schema import Observation
from tests.sdk.agent.test_response_dispatch import _make_llm_response
from tests.sdk.context.view.conftest import (
    create_action_event,
    create_observation_event,
)


JUNK_LOG = "target/debug/fingerprint/noise\n" * 200 + "irrelevant build output"


def _conversation_with_view(view: View) -> Mock:
    conversation = Mock(spec=LocalConversation)
    conversation.state.view = view
    conversation.agent_view = view
    return conversation


def _make_pair(idx: int, text: str = JUNK_LOG, thinking: str | None = None):
    action = create_action_event(f"resp_{idx}", f"call_{idx}", thinking=thinking)
    obs = create_observation_event(action, text)
    return action, obs


def test_opt_in_only_default_agent_unchanged(tmp_path):
    assert PruneLastResultTool not in BUILT_IN_TOOLS
    assert BUILT_IN_TOOL_CLASSES["PruneLastResultTool"] is PruneLastResultTool

    default_agent = Agent(llm=LLM(model="test-model"))
    default_conv = Conversation(agent=default_agent, workspace=str(tmp_path / "a"))
    default_conv._ensure_agent_ready()
    assert PruneLastResultTool.name not in default_agent.tools_map
    default_conv.close()

    opt_in_agent = Agent(
        llm=LLM(model="test-model"),
        include_default_tools=["FinishTool", "PruneLastResultTool"],
    )
    opt_in_conv = Conversation(agent=opt_in_agent, workspace=str(tmp_path / "b"))
    opt_in_conv._ensure_agent_ready()
    assert PruneLastResultTool.name in opt_in_agent.tools_map
    opt_in_conv.close()

    tool_list_agent = Agent(
        llm=LLM(model="test-model"),
        tools=[Tool(name=PruneLastResultTool.name)],
    )
    tool_list_conv = Conversation(agent=tool_list_agent, workspace=str(tmp_path / "c"))
    tool_list_conv._ensure_agent_ready()
    assert PruneLastResultTool.name in tool_list_agent.tools_map
    tool_list_conv.close()


def test_latest_observation_prune_preserves_prefix_and_persists_reload_fork(
    tmp_path, caplog
):
    agent = Agent(
        llm=LLM(model="test-model"),
        include_default_tools=["FinishTool", "PruneLastResultTool"],
    )
    persist_dir = tmp_path / "persist"
    conv = Conversation(
        agent=agent,
        workspace=str(tmp_path / "ws"),
        persistence_dir=str(persist_dir),
    )
    conv._ensure_agent_ready()

    a1, o1 = _make_pair(1, "turn 1 important findings")
    a2, o2 = _make_pair(2, JUNK_LOG)
    for event in (a1, o1, a2, o2):
        conv.state.append_event(event)

    before_messages = prepare_llm_messages(conv.state.view)
    prefix_before = [m.model_dump() for m in before_messages[:-1]]

    prune_msg = Message(
        role="assistant",
        content=[],
        tool_calls=[
            MessageToolCall(
                name=PruneLastResultTool.name,
                id="prune_call_1",
                arguments=json.dumps({"summary": "grep hit target/ fingerprints"}),
                origin="completion",
            )
        ],
    )
    with patch.object(LLM, "generate", return_value=_make_llm_response(prune_msg)):
        agent.step(conv, on_event=conv.state.append_event)

    # Next request sees summary instead of junk, and all earlier messages stay identical
    after_messages = prepare_llm_messages(conv.state.view)
    assert [m.model_dump() for m in after_messages[: len(prefix_before)]] == (
        prefix_before
    )
    pruned_msg = next(m for m in after_messages if m.tool_call_id == "call_2")
    assert "[pruned] grep hit target/ fingerprints" in str(pruned_msg.content)
    assert "fingerprint/noise" not in str(pruned_msg.content)

    # Event log keeps the original observation verbatim AND a distinct prune event
    stored_events = list(conv.state.events)
    raw_o2 = next(e for e in stored_events if e.id == o2.id)
    assert isinstance(raw_o2, ObservationEvent)
    assert raw_o2.observation.text == JUNK_LOG

    prune_events = [e for e in stored_events if isinstance(e, ObservationPrunedEvent)]
    assert len(prune_events) == 1
    assert not any(isinstance(e, Condensation) for e in stored_events)
    pe = prune_events[0]
    assert pe.target_event_id == o2.id
    assert pe.target_tool_call_id == "call_2"
    assert pe.summary == "grep hit target/ fingerprints"
    assert "call_2" in pe.visualize.plain and pe.summary in pe.visualize.plain

    # Visualizer renders ObservationPrunedEvent cleanly
    viz = DefaultConversationVisualizer()
    viz.on_event(pe)

    # JSON persistence round-trip + View.from_events reload + fork consistency
    adapter = TypeAdapter(Event)
    reloaded = [adapter.validate_json(e.model_dump_json()) for e in stored_events]
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="openhands.sdk.context.view.view"):
        reloaded_view = View.from_events(reloaded)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    reloaded_o2 = next(e for e in reloaded_view.events if e.id == o2.id)
    assert isinstance(reloaded_o2, ObservationEvent)
    assert isinstance(reloaded_o2.observation, PrunedObservation)
    assert "[pruned] grep hit target/ fingerprints" in reloaded_o2.observation.text

    # Branch forked before ObservationPrunedEvent retains the original unpruned text
    prune_idx = next(
        idx for idx, e in enumerate(reloaded) if isinstance(e, ObservationPrunedEvent)
    )
    fork_view = View.from_events(reloaded[:prune_idx])
    fork_o2 = next(e for e in fork_view.events if e.id == o2.id)
    assert isinstance(fork_o2, ObservationEvent)
    assert fork_o2.observation.text == JUNK_LOG

    branches = [conv.fork(from_event_id=o2.id), conv.fork()]
    branch_ids = [branch.id for branch in branches]
    for branch in branches:
        branch.close()
    conv.close()

    for branch_id, pruned in zip(branch_ids, (False, True), strict=True):
        resumed = Conversation(
            agent=Agent(
                llm=LLM(model="test-model"),
                include_default_tools=["FinishTool", "PruneLastResultTool"],
            ),
            workspace=str(tmp_path / "ws"),
            persistence_dir=str(persist_dir),
            conversation_id=branch_id,
        )
        try:
            visible = prepare_llm_messages(resumed.state.view)
            result = next(m for m in visible if m.tool_call_id == "call_2")
            assert ("fingerprint/noise" in str(result.content)) != pruned
            assert ("[pruned] grep hit" in str(result.content)) == pruned
            assert [m.model_dump_json() for m in visible[: len(prefix_before)]] == [
                m.model_dump_json() for m in before_messages[:-1]
            ]
            original = next(e for e in resumed.state.events if e.id == o2.id)
            assert isinstance(original, ObservationEvent)
            assert original.observation.text == JUNK_LOG
        finally:
            resumed.close()


def test_thinking_loop_and_parallel_batch_invariants_hold_without_warnings(caplog):
    a1 = create_action_event("batch_1", "call_1", thinking="inspecting repo")
    a2 = create_action_event("batch_1", "call_2").model_copy(update={"thought": []})
    o1 = create_observation_event(a1, "sibling kept verbatim")
    o2 = create_observation_event(a2, JUNK_LOG).model_copy(
        update={"extended_content": [TextContent(text="path rule kept")]}
    )
    a_prune = create_action_event("batch_2", "call_prune").model_copy(
        update={"thought": []}
    )
    o_prune = create_observation_event(a_prune, "Pruned.")
    pe = ObservationPrunedEvent(
        target_event_id=o2.id,
        target_tool_name=o2.tool_name,
        target_tool_call_id=o2.tool_call_id,
        summary="build log irrelevant",
    )

    events = [a1, a2, o1, o2, a_prune, o_prune, pe]
    with caplog.at_level(logging.WARNING, logger="openhands.sdk.context.view.view"):
        view = View.from_events(events)
    assert not caplog.records
    assert [e.id for e in view.events] == [
        a1.id,
        a2.id,
        o1.id,
        o2.id,
        a_prune.id,
        o_prune.id,
    ]
    assert view.events[2] == o1
    assert isinstance(view.events[3], ObservationEvent)
    assert view.events[3].tool_call_id == "call_2"
    assert view.events[3].extended_content == [TextContent(text="path rule kept")]

    messages = prepare_llm_messages(view)
    assert [m.tool_call_id for m in messages if m.role == "tool"] == [
        "call_1",
        "call_2",
        "call_prune",
    ]
    call_2_msg = next(m for m in messages if m.tool_call_id == "call_2")
    assert "[pruned] build log irrelevant" in str(call_2_msg.content)
    assert "path rule kept" in str(call_2_msg.content)
    assert "fingerprint/noise" not in str(call_2_msg.content)


def test_refuses_invalid_targets_and_leaves_view_unchanged():
    executor = PruneLastResultExecutor()
    valid_action = PruneLastResultAction(summary="summary line")

    # 1. No preceding batch
    a_only = create_action_event("r1", "c1")
    conv_empty = _conversation_with_view(View(events=[a_only]))
    res = executor(valid_action, conv_empty)
    assert res.is_error and res.follow_up_events() == ()

    # 2. User message between preceding batch and current batch
    a1, o1 = _make_pair(1)
    user_msg = MessageEvent(
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="next task")]),
    )
    a2 = create_action_event("r2", "c2").model_copy(update={"action": valid_action})
    conv_cross = _conversation_with_view(View(events=[a1, o1, user_msg, a2]))
    res = executor(valid_action, conv_cross)
    assert res.is_error and res.follow_up_events() == ()

    # 3. Error observation
    err_o1 = o1.model_copy(
        update={"observation": o1.observation.model_copy(update={"is_error": True})}
    )
    conv_err = _conversation_with_view(View(events=[a1, err_o1, a2]))
    assert executor(valid_action, conv_err).is_error

    # 4. Rejected tool outcome (non-ObservationEvent)
    rej = UserRejectObservation(
        tool_name=a1.tool_name,
        tool_call_id=a1.tool_call_id,
        action_id=a1.id,
        rejection_reason="denied",
    )
    conv_rej = _conversation_with_view(View(events=[a1, rej, a2]))
    assert executor(valid_action, conv_rej).is_error

    # 5. Already pruned observation
    pruned_o1 = o1.model_copy(
        update={"observation": PrunedObservation.from_text("[pruned] done")}
    )
    conv_pruned = _conversation_with_view(View(events=[a1, pruned_o1, a2]))
    assert executor(valid_action, conv_pruned).is_error

    # 6. Prune receipt itself cannot be pruned
    receipt_o1 = o1.model_copy(
        update={"observation": PruneLastResultObservation.from_text("Pruned.")}
    )
    conv_receipt = _conversation_with_view(View(events=[a1, receipt_o1, a2]))
    assert executor(valid_action, conv_receipt).is_error

    # 7. Multiline summary refused
    conv_ok = _conversation_with_view(View(events=[a1, o1, a2]))
    assert executor(PruneLastResultAction(summary="line1\nline2"), conv_ok).is_error

    # 8. Timed-out or unfinished observation refused
    class _StubTerminalObs(Observation):
        timeout: bool = False
        exit_code: int | None = None

    timeout_o1 = o1.model_copy(
        update={"observation": _StubTerminalObs.from_text(JUNK_LOG, timeout=True)}
    )
    running_o1 = o1.model_copy(
        update={"observation": _StubTerminalObs.from_text(JUNK_LOG, exit_code=-1)}
    )
    assert executor(
        valid_action,
        _conversation_with_view(View(events=[a1, timeout_o1, a2])),
    ).is_error
    assert executor(
        valid_action,
        _conversation_with_view(View(events=[a1, running_o1, a2])),
    ).is_error


def test_inline_agent_error_in_batch_and_same_batch_duplicate_rejection(tmp_path):
    # Inline validation error stays inside preceding batch; reused llm_batch_id
    # across turns still splits into two batches.
    a1 = create_action_event("same_id", "c1")
    a_bad = create_action_event("same_id", "c_bad").model_copy(update={"action": None})
    err = AgentErrorEvent(
        tool_name="t",
        tool_call_id="c_bad",
        action_id=a_bad.id,
        error="bad args",
    )
    a2 = create_action_event("same_id", "c2")
    o1 = create_observation_event(a1, "ok")
    o2 = create_observation_event(a2, JUNK_LOG)
    next_call = create_action_event("same_id", "c_prune").model_copy(
        update={"action": PruneLastResultAction(summary="junk")}
    )
    conv = _conversation_with_view(View(events=[a1, a_bad, err, a2, o1, o2, next_call]))
    res = PruneLastResultExecutor()(PruneLastResultAction(summary="junk"), conv)
    assert not res.is_error and res.pruned_event_id == o2.id

    # Concurrent duplicate prune calls in the same batch: first succeeds, second errors
    agent = Agent(
        llm=LLM(model="test-model"),
        include_default_tools=["FinishTool", "PruneLastResultTool"],
        tool_concurrency_limit=2,
    )
    live_conv = Conversation(agent=agent, workspace=str(tmp_path))
    live_conv._ensure_agent_ready()
    b1, ob1 = _make_pair(1, JUNK_LOG)
    for event in (b1, ob1):
        live_conv.state.append_event(event)

    dup_msg = Message(
        role="assistant",
        content=[],
        tool_calls=[
            MessageToolCall(
                name=PruneLastResultTool.name,
                id="p1",
                arguments=json.dumps({"summary": "first summary"}),
                origin="completion",
            ),
            MessageToolCall(
                name=PruneLastResultTool.name,
                id="p2",
                arguments=json.dumps({"summary": "second summary"}),
                origin="completion",
            ),
        ],
    )
    with patch.object(LLM, "generate", return_value=_make_llm_response(dup_msg)):
        agent.step(live_conv, on_event=live_conv.state.append_event)

    receipts = {
        e.tool_call_id: e.observation
        for e in live_conv.state.events
        if isinstance(e, ObservationEvent) and e.tool_call_id in {"p1", "p2"}
    }
    assert not receipts["p1"].is_error
    assert receipts["p2"].is_error
    pruned_events = [
        e for e in live_conv.state.events if isinstance(e, ObservationPrunedEvent)
    ]
    assert len(pruned_events) == 1 and pruned_events[0].summary == "first summary"
    live_conv.close()


def test_observation_pruned_event_does_not_clear_condensation_request():
    a1, o1 = _make_pair(1, JUNK_LOG)
    req = CondensationRequest()
    pe = ObservationPrunedEvent(
        target_event_id=o1.id,
        target_tool_name=o1.tool_name,
        target_tool_call_id=o1.tool_call_id,
        summary="short note",
    )
    prune = create_action_event("r2", "prune")
    receipt = create_observation_event(prune, "Pruned.")
    view = View.from_events([a1, o1, req, prune, receipt, pe])
    assert view.unhandled_condensation_request is True
    assert isinstance(view.events[1], ObservationEvent)
    assert "[pruned] short note" in view.events[1].observation.text


@pytest.mark.parametrize("key", ["event_id", "tool_call_id", "target_event_id"])
def test_no_id_override(key):
    tool = PruneLastResultTool.create()[0]
    with pytest.raises(ValidationError, match="extra_forbidden"):
        tool.action_from_arguments({"summary": "noise", key: "old-or-unknown"})


@pytest.mark.parametrize(
    "case", ["short", "mixed", "wrong_owner", "late_user", "ambiguous"]
)
def test_does_not_fall_back_to_older_result(case):
    a, old = _make_pair(1)
    b, last = _make_pair(2)
    cmd = PruneLastResultAction(summary="remember failure")
    current = create_action_event("r3", "c3").model_copy(update={"action": cmd})
    if case == "short":
        last = create_observation_event(b, "OK")
    if case == "mixed":
        payload = last.observation.model_copy(
            update={
                "content": [
                    TextContent(text=JUNK_LOG),
                    ImageContent(image_urls=["https://example.org/plot.png"]),
                ]
            }
        )
        last = last.model_copy(update={"observation": payload})
    if case == "wrong_owner":
        last = last.model_copy(update={"action_id": a.id})
    events = [a, old, b, last, current]
    if case == "late_user":
        events.append(
            MessageEvent(
                source="user",
                llm_message=Message(
                    role="user", content=[TextContent(text="new task")]
                ),
            )
        )
    if case == "ambiguous":
        events.append(
            create_action_event("r3", "c4").model_copy(
                update={"action": cmd.model_copy(), "thought": []}
            )
        )
    view = View(events=events)
    before = view.model_dump_json()
    result = PruneLastResultExecutor()(cmd, _conversation_with_view(view))
    assert result.is_error and not result.follow_up_events()
    assert view.model_dump_json() == before


def test_rehydrated_action_and_reused_provider_ids():
    a, old = _make_pair(1)
    b, last = _make_pair(1)
    cmd = PruneLastResultAction(summary="build noise")
    current = create_action_event("resp_1", "c3").model_copy(update={"action": cmd})
    view = View(events=[a, old, b, last, current])
    result = PruneLastResultExecutor()(cmd.model_copy(), _conversation_with_view(view))
    assert not result.is_error and result.pruned_event_id == last.id
    view.append_event(result.follow_up_events()[0])
    assert view.events[1] == old
    assert view.events[3].id == last.id
    assert "[pruned] build noise" in str(view.events[3].to_llm_message().content)


def test_agent_refuses_explicit_older_id_without_rewriting_history(tmp_path):
    agent = Agent(
        llm=LLM(model="test-model"), include_default_tools=["PruneLastResultTool"]
    )
    conv = Conversation(agent=agent, workspace=str(tmp_path), visualizer=None)
    try:
        conv._ensure_agent_ready()
        a, old = _make_pair(1)
        b, recent = _make_pair(2)
        for e in (a, old, b, recent):
            conv.state.append_event(e)
        before = [m.model_dump_json() for m in prepare_llm_messages(conv.state.view)]
        msg = Message(
            role="assistant",
            content=[],
            tool_calls=[
                MessageToolCall(
                    name=PruneLastResultTool.name,
                    id="bad",
                    arguments=json.dumps({"summary": "noise", "event_id": old.id}),
                    origin="completion",
                )
            ],
        )
        with patch.object(LLM, "generate", return_value=_make_llm_response(msg)):
            agent.step(conv, on_event=conv.state.append_event)
        assert any(
            isinstance(e, AgentErrorEvent) and e.tool_call_id == "bad"
            for e in conv.state.events
        )
        assert not any(isinstance(e, ObservationPrunedEvent) for e in conv.state.events)
        after = prepare_llm_messages(conv.state.view)
        assert [m.model_dump_json() for m in after[: len(before)]] == before
    finally:
        conv.close()


def test_prune_first_in_batch_keeps_next_result_eligible(tmp_path, caplog):
    agent = Agent(
        llm=LLM(model="test-model"),
        include_default_tools=["PruneLastResultTool", "ThinkTool"],
        tool_concurrency_limit=2,
    )
    conv = Conversation(agent=agent, workspace=str(tmp_path), visualizer=None)
    try:
        conv._ensure_agent_ready()
        for event in _make_pair(1, thinking="inspect the source tree"):
            conv.state.append_event(event)
        second_log = "another noisy result " * 100
        caplog.clear()
        with (
            caplog.at_level(logging.WARNING, logger="openhands.sdk.context.view.view"),
            patch.object(
                ThinkExecutor,
                "__call__",
                return_value=ThinkObservation.from_text(second_log),
            ),
        ):
            for i in (1, 2):
                calls = [
                    MessageToolCall(
                        name=PruneLastResultTool.name,
                        id=f"prune_{i}",
                        arguments=json.dumps({"summary": f"noise {i}"}),
                        origin="completion",
                    )
                ]
                if i == 1:
                    calls.append(
                        MessageToolCall(
                            name="think",
                            id="next_tool",
                            arguments=json.dumps({"thought": "check next"}),
                            origin="completion",
                        )
                    )
                msg = Message(role="assistant", content=[], tool_calls=calls)
                with patch.object(
                    LLM, "generate", return_value=_make_llm_response(msg)
                ):
                    agent.step(conv, on_event=conv.state.append_event)
                messages = prepare_llm_messages(
                    View.from_events(list(conv.state.events))
                )
                results = {
                    m.tool_call_id: str(m.content) for m in messages if m.role == "tool"
                }
                assert "[pruned] noise 1" in results["call_1"]
                assert "fingerprint/noise" not in results["call_1"]
                assert ("another noisy result" in results["next_tool"]) == (i == 1)
                assert ("[pruned] noise 2" in results["next_tool"]) == (i == 2)
        assert [
            e.target_tool_call_id
            for e in conv.state.events
            if isinstance(e, ObservationPrunedEvent)
        ] == ["call_1", "next_tool"]
        assert not [r for r in caplog.records if "events dropped" in r.message]
    finally:
        conv.close()


class _FilteredView(CondenserBase):
    def condense(self, view: View, agent_llm: LLM | None = None) -> View:
        return View(events=view.events[:2])


@pytest.mark.parametrize("use_async", [False, True])
@pytest.mark.parametrize("filtered", [False, True])
async def test_run_uses_only_the_result_shown_to_the_agent(
    tmp_path, use_async, filtered
):
    def request(name: str, **arguments: str) -> Message:
        return Message(
            role="assistant",
            content=[],
            tool_calls=[
                MessageToolCall(
                    name=name,
                    id="call_" + name,
                    arguments=json.dumps(arguments),
                    origin="completion",
                )
            ],
        )

    llm = TestLLM.from_messages(
        [
            request("think", thought="Review build files"),
            request("prune_last_result", summary="build artifacts only"),
            Message(role="assistant", content=[TextContent(text="done")]),
        ]
    )
    agent = Agent(
        llm=llm,
        include_default_tools=["ThinkTool", "PruneLastResultTool"],
        condenser=_FilteredView() if filtered else None,
    )
    conv = Conversation(
        agent=agent, workspace=str(tmp_path), visualizer=None, max_iteration_per_run=5
    )
    try:
        conv.send_message("Investigate build output")
        with (
            patch.object(
                ThinkExecutor,
                "__call__",
                return_value=ThinkObservation.from_text(JUNK_LOG),
            ),
            patch.object(TestLLM, "completion", wraps=llm.completion) as completion,
        ):
            if use_async:
                await conv.arun()
            else:
                conv.run()
        assert completion.call_count == 3
        before = completion.call_args_list[1].kwargs["messages"]
        after = completion.call_args_list[2].kwargs["messages"]
        assert ("fingerprint/noise" in str(before)) == (not filtered)
        assert "fingerprint/noise" not in str(after)
        assert ("[pruned] build artifacts only" in str(after)) == (not filtered)
        events = list(conv.state.events)
        assert any(
            isinstance(e, ObservationEvent) and e.observation.text == JUNK_LOG
            for e in events
        )
        receipts = [
            e.observation
            for e in events
            if isinstance(e, ObservationEvent)
            and isinstance(e.observation, PruneLastResultObservation)
        ]
        assert len(receipts) == 1 and receipts[0].is_error == filtered
        assert sum(isinstance(e, ObservationPrunedEvent) for e in events) == int(
            not filtered
        )
    finally:
        conv.close()


def test_replay_ignores_stale_or_mismatched_prune():
    a, old = _make_pair(1)
    b, latest = _make_pair(2)
    current = create_action_event("r3", "c3")
    events = [a, old, b, latest, current, create_observation_event(current, "Pruned.")]
    view = View.from_events(events)
    before = view.model_dump_json()
    for target, call in [(old, old.tool_call_id), (latest, "unknown")]:
        view.append_event(
            ObservationPrunedEvent(
                target_event_id=target.id,
                target_tool_name=target.tool_name,
                target_tool_call_id=call,
                summary="wrong target",
            )
        )
        assert before == view.model_dump_json()
