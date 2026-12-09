"""What a local conversation tells a sandbox host on the turn-pickup socket.

Usage: turn_pickup.py turns|error|absent

The program binds a Unix socket, names it in `OH_TURN_PICKUP_SOCKET` (the
variable `openhands.sdk.conversation.turn_pickup.SOCKET_ENV` names) before
the conversation is built, and records every JSON line the conversation
sends to it. Scripted: no model call is made.

- `turns`: two messages are queued before the first `run()`; during that
  run's first model call a third message is sent; a second `run()` follows a
  fourth message. Reports each signal's `op`, the texts of the messages a
  `turn_pickup` names, and the fields of each signal.
- `error`: the model call raises, so `run()` fails; reports the signals.
- `absent`: the variable names a path nobody listens on; reports whether
  the run finished and how long it took.
"""

import json
import os
import socket
import sys
import tempfile
import threading
import time

from sdk_verify import emit, make_llm, run_paths, script_messages

from openhands.sdk import Agent, Conversation
from openhands.sdk.conversation.turn_pickup import SOCKET_ENV
from openhands.sdk.event import MessageEvent
from openhands.sdk.testing import TestLLM


mode = sys.argv[1] if len(sys.argv) > 1 else "turns"
paths = run_paths()
signals: list[dict] = []


def listen(path: str) -> socket.socket:
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen()

    def serve() -> None:
        while True:
            try:
                connection, _ = server.accept()
            except OSError:
                return
            with connection, connection.makefile("rb") as stream:
                for line in stream:
                    signals.append(json.loads(line))

    threading.Thread(target=serve, daemon=True).start()
    return server


def wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


class HookedLLM(TestLLM):
    """A scripted model that runs `during_first_call` inside its first call."""

    def completion(self, *args, **kwargs):
        hook = getattr(self, "_hook", None)
        if self.call_count == 0 and hook:
            hook()
        return super().completion(*args, **kwargs)


class FailingLLM(TestLLM):
    def completion(self, *args, **kwargs):
        raise RuntimeError("QA_S04_MODEL_DOWN")


def conversation_with(llm):
    return Conversation(
        agent=Agent(llm=llm, tools=[]),
        workspace=str(paths["workspace"]),
        persistence_dir=str(paths["conversations"]),
        visualizer=None,
    )


def texts_by_id(conversation) -> dict[str, str]:
    with conversation.state:
        return {
            e.id: e.llm_message.content[0].text
            for e in conversation.state.events
            if isinstance(e, MessageEvent) and e.source == "user"
        }


socket_dir = tempfile.mkdtemp(prefix="pickup-", dir="/tmp")
socket_path = os.path.join(socket_dir, "host.sock")
os.environ[SOCKET_ENV] = socket_path

if mode == "absent":
    llm = make_llm(script=[{"text": "hello"}])
    conversation = conversation_with(llm)
    conversation.send_message("QA_S04_NOBODY_LISTENS")
    started = time.monotonic()
    conversation.run()
    elapsed = time.monotonic() - started
    status = conversation.state.execution_status.value
    conversation.close()
    emit(
        {
            "socket_exists": os.path.exists(socket_path),
            "execution_status": status,
            "run_seconds": round(elapsed, 3),
        }
    )
    raise SystemExit(0)

server = listen(socket_path)

if mode == "error":
    llm = FailingLLM.from_messages([])
    conversation = conversation_with(llm)
    conversation.send_message("QA_S04_WILL_FAIL")
    run_error = None
    try:
        conversation.run()
    except Exception as error:  # noqa: BLE001 - reported, not judged here
        run_error = type(error).__name__
    wait_for(lambda: [s["op"] for s in signals][-1:] == ["turn_finished"])
    ids = texts_by_id(conversation)
    emit(
        {
            "run_error": run_error,
            "ops": [s["op"] for s in signals],
            "pickup_texts": [
                [ids.get(m, m) for m in s["message_ids"]]
                for s in signals
                if s["op"] == "turn_pickup"
            ],
        }
    )
    conversation.close()
    raise SystemExit(0)

# turns
llm = HookedLLM.from_messages(
    script_messages(
        [
            {"tool": "think", "args": {"thought": "QA_S04 thinking"}},
            {"finish": "first turn done"},
            {"finish": "second turn done"},
        ]
    )
)
conversation = conversation_with(llm)
llm._hook = lambda: conversation.send_message("QA_S04_SENT_MID_CALL")  # type: ignore[attr-defined]
conversation.send_message("QA_S04_FIRST")
conversation.send_message("QA_S04_SECOND")
before_ns = time.time_ns()
conversation.run()
first_run_done = wait_for(lambda: [s["op"] for s in signals][-1:] == ["turn_finished"])
after_first = len(signals)
conversation.send_message("QA_S04_NEXT_TURN")
conversation.run()
wait_for(lambda: [s["op"] for s in signals].count("turn_finished") >= 2)
time.sleep(0.3)  # anything sent late would show up here
after_ns = time.time_ns()
ids = texts_by_id(conversation)
cid = str(conversation.id)
pickups = [s for s in signals if s["op"] == "turn_pickup"]
finished = [s for s in signals if s["op"] == "turn_finished"]
emit(
    {
        "first_run_signals": after_first,
        "ops": [s["op"] for s in signals],
        "pickup_texts": [[ids.get(m, m) for m in s["message_ids"]] for s in pickups],
        "all_conversation_ids_match": all(s["conversation_id"] == cid for s in signals),
        "pickup_keys": sorted(pickups[0]) if pickups else [],
        "pickup_ids_hex32_unique": len({s["pickup_id"] for s in pickups})
        == len(pickups)
        and all(
            len(s["pickup_id"]) == 32 and int(s["pickup_id"], 16) >= 0
            for s in pickups
        ),
        "pickup_times_in_window": all(
            before_ns <= s["pickup_realtime_ns"] <= after_ns for s in pickups
        ),
        "finished_keys": sorted(finished[0]) if finished else [],
        "first_run_done": first_run_done,
    }
)
conversation.close()
server.close()
