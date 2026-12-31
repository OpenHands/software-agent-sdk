"""How a remote client's event cache merges the two events of one ACP tool call.

Usage: remote_events_merge.py

A `RemoteEventsList` (the event cache behind `RemoteConversation.state.events`)
talks to an `httpx.MockTransport` that serves the agent server's
`GET .../events/search` route, so no server runs. The server history is 99
unrelated `ACPToolCallEvent`s, then the start (`in_progress`) and the end of
one ACP call `calc`, delivered to the cache live through `add_event()` (the
WebSocket path) before `reconcile()` runs over the same history. Page 1
(`limit=100`) ends with the start event; page 2 holds the end event.

Scenarios (one object each):
- `page2_fails`: page 2 answers 503 (the end is `completed`, output `42`);
- `page2_fails_failed`: the same with a `failed` end (output `boom`);
- `all_pages`: both pages answer, nothing new on the server;
- `new_call`: a fresh call `fresh` whose start and end arrive only through
  `reconcile()` (both pages answer).

Each reports the cached entries for the call (`status`, `raw_output`) before
and after `reconcile()`, how many entries the cache holds for that call, and
the count `reconcile()` returned.
"""

import logging

import httpx
from sdk_verify import emit

from openhands.sdk.conversation.impl.remote_conversation import RemoteEventsList
from openhands.sdk.event.acp_tool_call import ACPToolCallEvent


logging.getLogger("openhands").setLevel(logging.ERROR)


def event(key: str, status: str, output: str | None = None) -> ACPToolCallEvent:
    return ACPToolCallEvent(
        tool_call_id=key, title="Calculate", status=status, raw_output=output
    )


def scenario(
    call: str,
    terminal: str,
    output: str,
    *,
    fail_page2: bool,
    live: bool,
) -> dict:
    history = [event(f"old-{i}", "completed") for i in range(99)]
    start = event(call, "in_progress")
    end = event(call, terminal, output)
    pages: list[str] = []

    def search(request: httpx.Request) -> httpx.Response:
        page_id = request.url.params.get("page_id")
        pages.append(page_id or "first")
        if page_id is None:
            items = history[:100]
            next_id = history[100].id if len(history) > 100 else None
        else:
            if fail_page2:
                return httpx.Response(503, json={"detail": "unavailable"})
            ids = [e.id for e in history]
            items = history[ids.index(page_id) :][:100]
            next_id = None
        return httpx.Response(
            200,
            json={
                "items": [e.model_dump(mode="json") for e in items],
                "next_page_id": next_id,
            },
        )

    with httpx.Client(
        base_url="https://example.invalid", transport=httpx.MockTransport(search)
    ) as client:
        events = RemoteEventsList(client, "demo")
        for e in (start, end):
            history.append(e)
            if live:
                events.add_event(e)

        def current() -> list[dict]:
            return [
                {"status": e.status, "raw_output": e.raw_output}
                for e in events
                if isinstance(e, ACPToolCallEvent) and e.tool_call_id == call
            ]

        before = current()
        pages.clear()
        added = events.reconcile()
        after = current()
    return {
        "before": before,
        "after": after,
        "entries": len(after),
        "added": added,
        "pages_requested": pages,
        "cached_total": len(events),
    }


emit(
    {
        "page2_fails": scenario("calc", "completed", "42", fail_page2=True, live=True),
        "page2_fails_failed": scenario(
            "calc", "failed", "boom", fail_page2=True, live=True
        ),
        "all_pages": scenario("calc", "completed", "42", fail_page2=False, live=True),
        "new_call": scenario("fresh", "completed", "7", fail_page2=False, live=False),
    }
)
