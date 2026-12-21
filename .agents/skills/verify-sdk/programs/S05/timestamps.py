"""Event timestamps as a program in a non-UTC time zone sees them.

Usage: timestamps.py CONVERSATION_ID ZONE

Runs with the process time zone set to ZONE (for example Asia/Kolkata), so a
local time and UTC differ. Reports the timestamp of a freshly built event and
of every saved event of the conversation, then rewrites one saved event file
with a naive timestamp (no UTC offset: the same instant as local wall-clock
time, the form older event files carry) and reopens the conversation to see
how that event is served.
"""

import os
import sys
import time


cid, zone = sys.argv[1], sys.argv[2]
os.environ["TZ"] = zone
time.tzset()

import json  # noqa: E402
from datetime import UTC, datetime  # noqa: E402

from sdk_verify import (  # noqa: E402
    conversation_dir,
    conversation_record,
    emit,
    import_tools,
    make_llm,
    open_conversation,
)

from openhands.sdk.event import Event, MessageEvent  # noqa: E402
from openhands.sdk.llm import Message, TextContent  # noqa: E402


def utc_offset_zero(stamp: str) -> bool:
    parsed = datetime.fromisoformat(stamp)
    return parsed.tzinfo is not None and parsed.utcoffset().total_seconds() == 0


fresh = MessageEvent(
    source="user", llm_message=Message(role="user", content=[TextContent(text="hi")])
)
fresh_parsed = datetime.fromisoformat(fresh.timestamp)

record = conversation_record(cid)
import_tools(record["tools"])
files = sorted((conversation_dir(cid) / "events").glob("event-*.json"))
saved = [Event.model_validate_json(f.read_text()) for f in files]

# Rewrite one saved event with the same instant as naive local time.
target = next(f for f, e in zip(files, saved) if isinstance(e, MessageEvent))
data = json.loads(target.read_text())
original = data["timestamp"]
naive = datetime.fromisoformat(original).astimezone().replace(tzinfo=None).isoformat()
data["timestamp"] = naive
target.write_text(json.dumps(data))

conversation = open_conversation(record, llm=make_llm([]))
served = next(e for e in conversation.state.events if e.id == data["id"])
conversation.close()

emit(
    {
        "ok": True,
        "zone": zone,
        "local_offset_hours": datetime.now().astimezone().utcoffset().total_seconds()
        / 3600,
        "fresh_timestamp": fresh.timestamp,
        "fresh_tz_utc": fresh_parsed.tzinfo == UTC,
        "fresh_ends_with_offset": fresh.timestamp.endswith("+00:00"),
        "saved_events": len(saved),
        "saved_all_utc": all(utc_offset_zero(e.timestamp) for e in saved),
        "naive_written": naive,
        "naive_on_disk": json.loads(target.read_text())["timestamp"] == naive,
        "original_timestamp": original,
        "served_timestamp": served.timestamp,
        "served_same_instant_utc": served.timestamp == original,
    }
)
