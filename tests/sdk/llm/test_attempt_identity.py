import asyncio
from contextlib import closing
from uuid import uuid4

import pytest

from openhands.sdk.context.view.properties.batch_atomicity import BatchAtomicityProperty
from openhands.sdk.conversation.stuck_detector import StuckDetector
from openhands.sdk.conversation.visualizer.default import DefaultConversationVisualizer
from openhands.sdk.event import ActionEvent, AgentErrorEvent, MessageEvent
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.trajectory.journal import SPOOL_ENV
from tests.sdk.trajectory.support import (
    Provider,
    error_reply,
    journals,
    llm,
    opened,
    rows,
    text_reply,
    tool_reply,
)


@pytest.mark.parametrize("use_async", [False, True])
async def test_reused_ids_preserve_independent_tool_turns_after_reload(
    tmp_path, monkeypatch, use_async
):
    monkeypatch.delenv(SPOOL_ENV, raising=False)
    cid = uuid4()
    with closing(Provider()) as provider:
        first = tool_reply("one")
        extra = tool_reply("parallel", call_id="sibling")
        first.body["choices"][0]["message"]["tool_calls"].extend(
            extra.body["choices"][0]["message"]["tool_calls"]
        )
        second = tool_reply("two")
        second.body["usage"] = {
            "prompt_tokens": 42,
            "completion_tokens": 6,
            "total_tokens": 48,
        }
        provider.script(error_reply(), first, second, text_reply("done"))
        with opened(provider, tmp_path, cid) as conv:
            assert conv._trajectory is None
            conv.send_message("Use the tools.")
            if use_async:
                await conv.arun()
            else:
                conv.run()

        with opened(provider, tmp_path, cid) as conv:
            events = list(conv.state.events)
            a, sibling, b = [e for e in events if isinstance(e, ActionEvent)]
            (message,) = [
                e for e in events if isinstance(e, MessageEvent) and e.source == "agent"
            ]
            assert a.llm_response_id == b.llm_response_id == message.llm_response_id
            assert a.tool_call_id == b.tool_call_id
            batches = BatchAtomicityProperty()
            assert batches.enforce([b], events) == set()
            assert batches.enforce([a, b], events) == {a.id}
            assert batches.enforce([a, sibling], events) == set()
            assert a.llm_attempt_id == sibling.llm_attempt_id
            ids = [a.llm_attempt_id, b.llm_attempt_id, message.llm_attempt_id]
            assert None not in ids and len(set(ids)) == 3
            metrics = conv.state.stats.get_combined_metrics()
            assert [v.attempt_id for v in metrics.token_usages] == ids
            assert [v.attempt_id for v in metrics.costs] == ids
            assert [v.attempt_id for v in metrics.response_latencies] == ids
            visualizer = DefaultConversationVisualizer()
            visualizer.initialize(conv.state)
            assert visualizer._find_request_usage(a) == metrics.token_usages[0]
            assert visualizer._find_request_usage(b) == metrics.token_usages[1]
            assert [visualizer._claim_batch_primary(v) for v in [a, sibling, b]] == [
                True,
                False,
                True,
            ]
            old = [
                ActionEvent.model_validate(e.model_dump(exclude={"llm_attempt_id"}))
                for e in (a, sibling)
            ]
            assert batches.enforce([old[0], b], [*old, b]) == {a.id}


def test_parallel_validation_failures_count_once_per_attempt(tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    monkeypatch.setenv(SPOOL_ENV, str(spool))
    cid = uuid4()
    with closing(Provider()) as provider, opened(provider, tmp_path, cid) as conv:
        bad = tool_reply("invalid")
        calls = bad.body["choices"][0]["message"]["tool_calls"]
        calls[0]["function"]["arguments"] = "{}"
        calls.append({**calls[0], "id": "call_2"})
        provider.script(bad, bad, text_reply("ok"))
        conv.send_message("Try the tool.")
        conv.run()
        actions = [e for e in conv.state.events if isinstance(e, ActionEvent)]
        errors = [e for e in conv.state.events if isinstance(e, AgentErrorEvent)]
        assert len(actions) == len(errors) == 4
        detector = StuckDetector(conv.state)
        assert (
            detector._action_error_streak(
                list(reversed(actions)), list(reversed(errors))
            )
            == 2
        )

    (journal,) = journals(spool, cid)
    ids = [
        row["data"]["attempt_id"]
        for row in rows(journal)
        if row["kind"] == "attempt_start"
    ]
    assert [a.llm_attempt_id for a in actions] == [ids[0], ids[0], ids[1], ids[1]]


async def test_concurrent_replies_keep_their_own_usage_and_cost(monkeypatch):
    monkeypatch.delenv(SPOOL_ENV, raising=False)
    with closing(Provider()) as provider:
        model = llm(provider)
        provider.script(text_reply("one", cost="0.01"), text_reply("two", cost="0.02"))
        messages = [Message(role="user", content=[TextContent(text="Reply.")])]
        results = await asyncio.gather(
            model.acompletion(messages), model.acompletion(messages)
        )
    assert results[0].id == results[1].id
    assert results[0].attempt_id != results[1].attempt_id
    by_attempt = {c.attempt_id: c.cost for c in model.metrics.costs}
    assert len(by_attempt) == 2
    for result in results:
        content = result.message.content[0]
        assert isinstance(content, TextContent)
        assert by_attempt[result.attempt_id] == {"one": 0.01, "two": 0.02}[content.text]
