"""Tests for View.prefix_modified_event_ids tracking across condensations."""

from openhands.sdk.context.view import View
from openhands.sdk.event.base import Event
from openhands.sdk.event.condenser import Condensation
from tests.sdk.context.view.conftest import (
    create_action_event,
    create_observation_event,
    message_event,
)


def test_uncondensed_view_has_no_prefix_modified_events() -> None:
    events = [message_event("u0"), message_event("u1"), message_event("u2")]
    view = View.from_events(events)
    assert view.prefix_modified_event_ids == set()


def test_condensation_marks_only_kept_events_after_edit_point() -> None:
    m0 = message_event("m0")
    m1 = message_event("m1")
    m2 = message_event("m2")
    m3 = message_event("m3")
    m4 = message_event("m4")
    cond = Condensation(
        forgotten_event_ids={m2.id},
        summary="summary",
        summary_offset=2,
        llm_response_id="sum1",
    )

    view = View.from_events([m0, m1, m2, m3, m4, cond])

    assert view.prefix_modified_event_ids == {m3.id, m4.id}
    assert m0.id not in view.prefix_modified_event_ids
    assert m1.id not in view.prefix_modified_event_ids
    assert cond.summary_event.id not in view.prefix_modified_event_ids


def test_condensation_without_summary_marks_events_after_first_forgotten() -> None:
    msgs = [message_event(f"m{i}") for i in range(5)]
    cond = Condensation(
        forgotten_event_ids={msgs[1].id, msgs[2].id},
        summary=None,
        summary_offset=None,
        llm_response_id="sum1",
    )

    view = View.from_events([*msgs, cond])

    assert view.prefix_modified_event_ids == {msgs[3].id, msgs[4].id}


def test_summary_only_condensation_marks_events_at_or_after_offset() -> None:
    msgs = [message_event(f"m{i}") for i in range(4)]
    cond_middle = Condensation(
        forgotten_event_ids=set(),
        summary="inserted",
        summary_offset=2,
        llm_response_id="sum1",
    )
    cond_end = Condensation(
        forgotten_event_ids=set(),
        summary="appended",
        summary_offset=4,
        llm_response_id="sum2",
    )

    view_middle = View.from_events([*msgs, cond_middle])
    assert view_middle.prefix_modified_event_ids == {msgs[2].id, msgs[3].id}

    view_end = View.from_events([*msgs, cond_end])
    assert view_end.prefix_modified_event_ids == set()


def test_noop_and_hard_reset_condensations_leave_prefix_modified_empty() -> None:
    msgs = [message_event(f"m{i}") for i in range(4)]
    noop_cond = Condensation(
        forgotten_event_ids={"nonexistent-id"},
        summary=None,
        summary_offset=None,
        llm_response_id="sum_noop",
    )
    assert View.from_events([*msgs, noop_cond]).prefix_modified_event_ids == set()

    hard_reset = Condensation(
        forgotten_event_ids={m.id for m in msgs[1:]},
        summary="hard reset",
        summary_offset=1,
        llm_response_id="sum_reset",
    )
    assert View.from_events([*msgs, hard_reset]).prefix_modified_event_ids == set()


def test_multiple_condensations_prune_forgotten_and_mark_subsequent_tail() -> None:
    m0 = message_event("m0")
    m1 = message_event("m1")
    m2 = message_event("m2")
    m3 = message_event("m3")
    c1 = Condensation(
        forgotten_event_ids={m1.id},
        summary="sum1",
        summary_offset=1,
        llm_response_id="r1",
    )
    m4 = message_event("m4")
    m5 = message_event("m5")
    c2 = Condensation(
        forgotten_event_ids={c1.summary_event.id, m2.id, m3.id},
        summary="sum2",
        summary_offset=1,
        llm_response_id="r2",
    )
    m6 = message_event("m6")

    events: list[Event] = [m0, m1, m2, m3, c1, m4, m5, c2, m6]
    from_events_view = View.from_events(events)

    incremental_view = View()
    for evt in events:
        incremental_view.append_event(evt)

    # m2 and m3 were pruned on c2; m4 and m5 were invalidated by c2; m6 came after c2.
    assert from_events_view.prefix_modified_event_ids == {m4.id, m5.id}
    assert incremental_view.prefix_modified_event_ids == {m4.id, m5.id}


def test_enforce_properties_marks_surviving_events_after_dropped_events() -> None:
    a1 = create_action_event("resp_1", "call_1", thinking="t1")
    o1 = create_observation_event(a1)
    a2 = create_action_event("resp_2", "call_2", thinking="t2")
    o2 = create_observation_event(a2)
    # Forget only a1 so ToolCallMatchingProperty drops orphaned o1 via enforce().
    cond = Condensation(
        forgotten_event_ids={a1.id},
        summary=None,
        summary_offset=None,
        llm_response_id="r1",
    )

    view = View.from_events([a1, o1, a2, o2, cond])
    assert [e.id for e in view.events] == [a2.id, o2.id]
    assert view.prefix_modified_event_ids == {a2.id, o2.id}
