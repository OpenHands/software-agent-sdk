"""Capture a conversation's trajectory journal the way a program enables it,
by pointing OPENHANDS_TRAJECTORY_SPOOL at a directory, then read the journal
back with the `python -m openhands.sdk.trajectory export` CLI.

Usage: trajectory.py MODE
  scripted  off without the variable; a scripted run with a terminal call, a
            close, a resume with a second run, and the CLI reading both
            journals (and refusing a missing one); a process killed before
            close, whose journal the next load reopens
  crash-child CID  (internal) run CID once, then exit without closing
  lost      a journal deleted under the live writer (capture goes on in a
            new journal that starts with a journal_lost gap), and a journal
            deleted between two loads (reported once by the next load)
  live      the run's real model: attempt rows for each model call, with
            credentials left out of the journal
  alias     the CLI given an `-o` that is the journal itself, a symlink to it
            or a hard link to it, each on a fresh copy of a closed journal;
            then a separate output file
"""

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

from sdk_verify import emit, make_llm, run_paths

from openhands.sdk import Agent, Conversation, Tool
from openhands.tools.terminal import TerminalTool


mode = sys.argv[1] if len(sys.argv) > 1 else "scripted"
paths = run_paths()
SCOPE = "scripted" if mode == "crash-child" else mode
SPOOL = paths["run"] / f"trajectory-spool-{SCOPE}"
PERSIST = paths["run"] / f"trajectory-conversations-{SCOPE}"
out: dict = {"ok": True, "mode": mode}


def conversation(llm, cid: uuid.UUID, *, terminal: bool = True) -> Conversation:
    tools = [Tool(name=TerminalTool.name)] if terminal else []
    agent = Agent(llm=llm, tools=tools)
    return Conversation(
        agent=agent,
        workspace=str(paths["workspace"]),
        persistence_dir=str(PERSIST),
        conversation_id=cid,
        visualizer=None,
        delete_on_close=False,
    )


def export(journal: Path) -> tuple[int, list[dict], bytes]:
    target = journal.with_suffix(".ndjson")
    proc = subprocess.run(
        [sys.executable, "-m", "openhands.sdk.trajectory", "export", str(journal)]
        + ["-o", str(target)],
        capture_output=True,
    )
    data = target.read_bytes() if target.exists() else b""
    rows = [json.loads(line) for line in data.splitlines() if line]
    return proc.returncode, rows, data


def summarize(rows: list[dict]) -> dict:
    kinds = [r["kind"] for r in rows]
    payloads: set[str] = set()
    refs: set[str] = set()
    for r in rows:
        payloads.update(r.get("payloads", {}))
        body = r["data"].get("body")
        if isinstance(body, dict) and "$payload" in body:
            refs.add(body["$payload"])
    run_end = [r["data"].get("status") for r in rows if r["kind"] == "run_end"]
    return {
        "rows": len(rows),
        "seq_contiguous": [r["seq"] for r in rows] == list(range(1, len(rows) + 1)),
        "v1": all(r.get("v") == 1 for r in rows),
        "first": kinds[0] if kinds else None,
        "last": kinds[-1] if kinds else None,
        "reason": rows[0]["data"].get("reason") if rows else None,
        "capture_start_conversation": rows[0]["data"].get("conversation_id")
        if rows
        else None,
        "kinds": sorted(set(kinds)),
        "events": kinds.count("event"),
        "event_row_ids_ok": all(
            r["id"] == f"event:{r['data']['event_id']}"
            for r in rows
            if r["kind"] == "event"
        ),
        "event_bodies_resolved": bool(refs) and refs <= payloads,
        "run_end_status": run_end,
        "tool_names": [
            r["data"].get("tool_name") for r in rows if r["kind"] == "tool_start"
        ],
        "tool_result_status": [
            r["data"].get("status") for r in rows if r["kind"] == "tool_result"
        ],
        "run_ids_on_tools": all(
            r.get("run_id") for r in rows if r["kind"] in ("tool_start", "tool_result")
        ),
    }


def journals(cid: uuid.UUID) -> list[Path]:
    folder = SPOOL / cid.hex
    found = sorted(folder.glob("*.sqlite3")) if folder.is_dir() else []

    def started(path: Path) -> str:
        _, rows, _ = export(path)
        return rows[0]["time"] if rows else ""

    return sorted(found, key=started)


if mode == "crash-child":
    # Run once with the spool set, then die without closing anything. No
    # terminal tool: its tmux server would outlive the process.
    os.environ["OPENHANDS_TRAJECTORY_SPOOL"] = str(SPOOL)
    conv = conversation(
        make_llm([{"finish": "crash"}]), uuid.UUID(sys.argv[2]), terminal=False
    )
    conv.send_message("finish")
    conv.run()
    time.sleep(2)  # let the writer thread commit the rows
    os._exit(0)
elif mode == "scripted":
    # Off: without the variable nothing is written anywhere.
    os.environ.pop("OPENHANDS_TRAJECTORY_SPOOL", None)
    off_id = uuid.uuid4()
    conv = conversation(make_llm([{"finish": "off"}]), off_id)
    conv.send_message("finish")
    conv.run()
    conv.close()
    out["off_spool_exists"] = SPOOL.exists()

    os.environ["OPENHANDS_TRAJECTORY_SPOOL"] = str(SPOOL)
    cid = uuid.uuid4()
    conv = conversation(
        make_llm(
            [
                {"tool": "terminal", "args": {"command": "echo captured-step"}},
                {"finish": "first done"},
            ]
        ),
        cid,
    )
    conv.send_message("echo something, then finish")
    conv.run()
    first_events = len(conv.state.events)
    conv.close()
    out["status"] = conv.state.execution_status.value
    first = journals(cid)
    out["journals_after_first"] = len(first)
    out["journal_name_is_hex"] = bool(first) and all(
        len(p.stem) == 32 and int(p.stem, 16) >= 0 for p in first
    )
    code, rows, _ = export(first[0])
    out["export_exit"] = code
    out["first"] = summarize(rows)
    out["first"]["conversation_events"] = first_events
    out["first"]["conversation_hex_ok"] = (
        out["first"]["capture_start_conversation"] == cid.hex
    )

    # Resume: a new Conversation with the same id appends a second capture.
    conv = conversation(make_llm([{"finish": "second done"}]), cid)
    conv.send_message("finish again")
    conv.run()
    total_events = len(conv.state.events)
    conv.close()
    both = journals(cid)
    out["journals_after_resume"] = len(both)
    out["first_journal_unchanged"] = bool(both) and both[0] == first[0]
    resumed = [p for p in both if p != first[0]]
    code2, rows2, _ = export(resumed[0]) if resumed else (None, [], b"")
    out["resume"] = summarize(rows2)
    out["resume"]["new_events"] = total_events - first_events
    _, rows_again, _ = export(first[0])
    out["first_rows_after_resume"] = len(rows_again)

    # A process that dies without closing leaves a journal with no
    # capture_end; the next load reopens that journal and marks the crash.
    crash_id = uuid.uuid4()
    killed = subprocess.run(
        [sys.executable, __file__, "crash-child", str(crash_id)], capture_output=True
    )
    out["crash_child_exit"] = killed.returncode
    crashed = journals(crash_id)
    _, before, _ = export(crashed[0]) if crashed else (None, [], b"")
    out["crash_before_last"] = before[-1]["kind"] if before else None
    conv = conversation(make_llm([{"finish": "after crash"}]), crash_id, terminal=False)
    conv.close()
    after_crash = journals(crash_id)
    out["crash_journals_after_reopen"] = len(after_crash)
    _, after, _ = export(after_crash[0]) if after_crash else (None, [], b"")
    new_rows = after[len(before) :]
    out["crash_reopen_rows"] = [
        r["data"].get("kind", r["kind"]) if r["kind"] == "capture_gap" else r["kind"]
        for r in new_rows
    ]
    out["crash_seq_contiguous"] = [r["seq"] for r in after] == list(
        range(1, len(after) + 1)
    )

    # The CLI refuses a path that is not a journal.
    missing = subprocess.run(
        [sys.executable, "-m", "openhands.sdk.trajectory", "export"]
        + [str(SPOOL / "missing.sqlite3")],
        capture_output=True,
        text=True,
    )
    out["missing_exit"] = missing.returncode
    out["missing_says_no_journal"] = "No journal at" in missing.stderr
    # Writing to stdout without -o gives the same rows.
    stdout = subprocess.run(
        [sys.executable, "-m", "openhands.sdk.trajectory", "export", str(first[0])],
        capture_output=True,
    )
    out["stdout_matches_file"] = (
        stdout.stdout == first[0].with_suffix(".ndjson").read_bytes()
    )
elif mode == "live":
    os.environ["OPENHANDS_TRAJECTORY_SPOOL"] = str(SPOOL)
    llm = make_llm()
    secret = llm.api_key.get_secret_value() if llm.api_key else ""
    cid = uuid.uuid4()
    conv = conversation(llm, cid)
    conv.send_message(
        "Run the shell command `echo live-trajectory` with the terminal tool,"
        " then finish."
    )
    conv.run()
    conv.close()
    out["status"] = conv.state.execution_status.value
    found = journals(cid)
    out["journals"] = len(found)
    code, rows, data = export(found[0])
    out["export_exit"] = code
    out["summary"] = summarize(rows)
    starts = [r for r in rows if r["kind"] == "attempt_start"]
    ends = [r for r in rows if r["kind"] == "attempt_end"]
    out["attempt_starts"] = len(starts)
    out["attempt_ends"] = len(ends)
    out["attempt_end_status"] = sorted({r["data"]["status"] for r in ends})
    out["attempt_usage_ids"] = sorted({r["data"]["usage_id"] for r in starts})
    out["attempt_adapters"] = sorted({r["data"]["adapter"] for r in starts})
    out["api_key_omitted"] = all(
        "api_key" in r["data"]["omitted_params"] for r in starts
    )
    out["usage_recorded"] = all(r["data"].get("usage") for r in ends)
    out["attempt_ids_pair"] = {r["data"]["attempt_id"] for r in starts} == {
        r["data"]["attempt_id"] for r in ends
    }
    out["secret_in_journal"] = bool(secret) and secret.encode() in data
    out["secret_in_sqlite"] = bool(secret) and any(
        secret.encode() in p.read_bytes() for p in (SPOOL / cid.hex).iterdir()
    )
elif mode == "lost":
    os.environ["OPENHANDS_TRAJECTORY_SPOOL"] = str(SPOOL)
    records: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    logging.getLogger().addHandler(Collect(level=logging.ERROR))

    def labels(rows: list[dict]) -> list[str]:
        return [
            f"capture_gap:{r['data']['kind']}"
            if r["kind"] == "capture_gap"
            else r["kind"]
            for r in rows
        ]

    def settle(path: Path) -> int:
        # The writer commits on its own thread; wait until the rows stop growing.
        last = -1
        for _ in range(50):
            with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
                count = db.execute("SELECT COUNT(*) FROM rows").fetchone()[0]
            if count and count == last:
                return count
            last = count
            time.sleep(0.2)
        return last

    def listed(cid: uuid.UUID) -> set[Path]:
        return set((SPOOL / cid.hex).glob("*.sqlite3"))

    def unlink_journal(path: Path) -> None:
        for name in (path.name, f"{path.name}-wal", f"{path.name}-shm"):
            path.with_name(name).unlink(missing_ok=True)

    # Deleted under a live writer: the next write goes to a new capture.
    cid = uuid.uuid4()
    conv = conversation(
        make_llm([{"finish": "before"}, {"finish": "after"}]), cid, terminal=False
    )
    conv.send_message("QA_BEFORE_LOSS")
    conv.run()
    (old,) = listed(cid)
    out["live_rows_before"] = settle(old)
    unlink_journal(old)
    conv.send_message("QA_AFTER_LOSS")
    conv.run()
    conv.close()
    out["live_status"] = conv.state.execution_status.value
    found = listed(cid)
    out["live_journals"] = len(found)
    out["live_old_journal_exists"] = old.exists()
    out["live_old_lock_exists"] = old.with_suffix(".lock").exists()
    new = [p for p in found if p != old]
    _, rows, data = export(new[0]) if new else (None, [], b"")
    out["live_new"] = labels(rows)
    out["live_new_seq_contiguous"] = [r["seq"] for r in rows] == list(
        range(1, len(rows) + 1)
    )
    out["live_capture_id_is_new"] = bool(rows) and (
        rows[0]["data"].get("capture_id") == new[0].stem
    )
    gaps = [r for r in rows if r["kind"] == "capture_gap"]
    out["live_lost_capture_id_is_old"] = bool(gaps) and (
        gaps[0]["data"].get("lost_capture_id") == old.stem
    )
    out["live_new_has_after"] = b"QA_AFTER_LOSS" in data
    out["live_new_has_before"] = b"QA_BEFORE_LOSS" in data
    out["live_logged"] = any(
        "was removed or replaced; capture goes on in" in m for m in records
    )

    # Deleted between loads (its lock left behind): the next load records the
    # gap once, and the load after that records nothing.
    cid2 = uuid.uuid4()
    conv = conversation(make_llm([{"finish": "first"}]), cid2, terminal=False)
    conv.send_message("first load")
    conv.run()
    conv.close()
    (gone,) = listed(cid2)
    unlink_journal(gone)
    out["between_lock_left"] = gone.with_suffix(".lock").exists()
    reloads = []
    for _ in range(2):
        seen = listed(cid2)
        conversation(make_llm([{"finish": "x"}]), cid2, terminal=False).close()
        added = sorted(listed(cid2) - seen)
        _, rows, _ = export(added[0]) if added else (None, [], b"")
        reloads.append(rows)
    out["between_first_reload"] = labels(reloads[0])
    out["between_second_reload"] = labels(reloads[1])
    gaps = [r for r in reloads[0] if r["kind"] == "capture_gap"]
    out["between_lost_capture_id_is_old"] = bool(gaps) and (
        gaps[0]["data"].get("lost_capture_id") == gone.stem
    )
    out["between_lock_exists_after"] = gone.with_suffix(".lock").exists()
elif mode == "alias":
    os.environ["OPENHANDS_TRAJECTORY_SPOOL"] = str(SPOOL)
    cid = uuid.uuid4()
    conv = conversation(make_llm([{"finish": "done"}]), cid, terminal=False)
    conv.send_message("finish")
    conv.run()
    conv.close()
    source = journals(cid)[0]

    def digest(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    for kind in ("same", "symlink", "hardlink", "separate"):
        folder = paths["run"] / f"trajectory-alias-{kind}"
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir()
        journal = folder / "scratch.sqlite3"
        shutil.copyfile(source, journal)
        before = (journal.stat().st_size, digest(journal))
        target = folder / "out.ndjson"
        if kind == "same":
            target = journal
        elif kind == "symlink":
            target.symlink_to(journal)
        elif kind == "hardlink":
            os.link(journal, target)
        proc = subprocess.run(
            [sys.executable, "-m", "openhands.sdk.trajectory", "export"]
            + [str(journal), "-o", str(target)],
            capture_output=True,
            text=True,
        )
        out[kind] = {
            "exit": proc.returncode,
            "size_before": before[0],
            "size_after": journal.stat().st_size,
            "journal_unchanged": (journal.stat().st_size, digest(journal)) == before,
            "stderr": proc.stderr.strip().splitlines()[-1:] if proc.stderr else [],
        }
        if kind == "separate":
            out[kind]["rows"] = len(target.read_bytes().splitlines())
else:
    raise SystemExit(f"unknown mode {mode}")

emit(out)
