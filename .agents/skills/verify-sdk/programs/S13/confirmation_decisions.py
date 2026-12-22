"""A caller's approvals and rejections recorded as ConfirmationDecisionEvents.

Every scenario parks a scripted agent under AlwaysConfirm and answers it the
way a program does, then reports what `conversation.state.events` holds.

approve   two parallel terminal calls wait; respond_to_confirmation(True,
          action_ids=...) records one approval naming both, then runs them;
          answering again
          with nothing pending (accept, then reject) records nothing.
reject    two parallel calls wait (one is `rm -rf victim`);
          respond_to_confirmation(False, reason, action_ids=...) records one
          rejection naming
          both plus a UserRejectObservation per call with the reason; a
          second reject records nothing; a later run() lets the agent finish.
none      an ordinary run under NeverConfirm, a plain run while actions wait,
          and reject_pending_actions(reason).
reload    the approve and reject conversations reopened by id.
live      (mode `live`) the run's real model under AlwaysConfirm, each batch
          approved with its displayed action ids.

Modes:
  local                         LocalConversation with a scripted TestLLM.
  live                          LocalConversation on the run's real model.
  remote URL URL URL URL URL    RemoteConversation against the agent server
                                that `control-agent-server exec` names
                                (AGENT_SERVER_URL, SESSION_API_KEY), one
                                `fixture llm-stub` per scenario, in order:
                                approve, reject, plain, run-approve,
                                reject-pending.
  attach ID [ID ...]            RemoteConversation.attach to each id (after a
                                server restart, say) and report its decisions.

The scripts are the same in local and remote modes: local mode passes SCRIPTS
to TestLLM, remote mode expects each stub to answer with the same steps.
"""

import os
import sys
import uuid
from pathlib import Path
from typing import Any

from sdk_verify import emit

from openhands.sdk import LLM, Agent, Conversation, Tool
from openhands.sdk.conversation.state import ConversationState
from openhands.sdk.event import (
    ConfirmationDecisionEvent,
    LLMConvertibleEvent,
    ObservationEvent,
    UserRejectObservation,
)
from openhands.sdk.security import AlwaysConfirm
from openhands.tools.terminal import TerminalTool


def term(command: str) -> dict:
    return {"tool": "terminal", "args": {"command": command}}


SCRIPTS: dict[str, list[dict]] = {
    "approve": [
        {"tools": [term("echo a > a.txt"), term("echo b > b.txt")]},
        {"finish": "approved and done"},
    ],
    "reject": [
        {"tools": [term("rm -rf victim"), term("echo r > r.txt")]},
        {"finish": "rejected and done"},
    ],
    "plain": [term("echo plain > plain.txt"), {"finish": "plain done"}],
    "run_approve": [term("echo ran > ran.txt"), {"finish": "ran done"}],
    "reject_pending": [term("echo rp > rp.txt"), {"finish": "rp done"}],
}
TOOLS = [Tool(name=TerminalTool.name)]


def decisions(c) -> list[ConfirmationDecisionEvent]:
    return [e for e in c.state.events if isinstance(e, ConfirmationDecisionEvent)]


def rejections(c) -> list[UserRejectObservation]:
    return [e for e in c.state.events if isinstance(e, UserRejectObservation)]


def observed_ids(c) -> set[str]:
    return {e.action_id for e in c.state.events if isinstance(e, ObservationEvent)}


def pending_ids(c) -> list[str]:
    return [a.id for a in ConversationState.get_unmatched_actions(c.state.events)]


def decision_rows(c, pending: list[str]) -> list[dict]:
    return [
        {
            "decision": d.decision.value,
            "source": d.source,
            "covers_pending": d.action_ids == pending,
            "action_ids": d.action_ids,
            "id": d.id,
        }
        for d in decisions(c)
    ]


def index_of(c, event_id: str) -> int:
    return next(i for i, e in enumerate(c.state.events) if e.id == event_id)


class Surface:
    """Builds the conversations of one mode."""

    remote = False

    def conversation(self, name: str, policy: bool = True):
        raise NotImplementedError

    def llm_roles(self, name: str) -> list[list[str]] | None:  # noqa: ARG002
        return None


class Local(Surface):
    def __init__(self) -> None:
        from sdk_verify import run_paths

        paths = run_paths()
        self.ws = paths["workspace"]
        self.store = paths["conversations"]
        self.llms: dict[str, Any] = {}

    def conversation(self, name: str, policy: bool = True, cid: str | None = None):
        from sdk_verify import script_messages

        from openhands.sdk.testing import TestLLM

        class RecordingLLM(TestLLM):
            """TestLLM that keeps the roles of every request it is sent."""

            def completion(self, messages, *args, **kwargs):  # type: ignore[override]
                seen.append([m.role for m in messages])
                return super().completion(messages, *args, **kwargs)

        seen: list[list[str]] = []
        llm = RecordingLLM.from_messages(
            script_messages(SCRIPTS[name]), usage_id="agent"
        )
        self.llms[name] = seen
        ws = self.ws / name
        ws.mkdir(exist_ok=True)
        c = Conversation(
            agent=Agent(llm=llm, tools=TOOLS),
            workspace=str(ws),
            persistence_dir=str(self.store),
            visualizer=None,
            **({"conversation_id": uuid.UUID(cid)} if cid else {}),
        )
        if policy and cid is None:
            c.set_confirmation_policy(AlwaysConfirm())
        return c

    def workdir(self, name: str) -> Path:
        return self.ws / name

    def llm_roles(self, name: str) -> list[list[str]] | None:
        return self.llms.get(name)

    def reopen(self, name: str, cid: str):
        return self.conversation(name, cid=cid)


class Remote(Surface):
    remote = True

    def __init__(self, urls: list[str]) -> None:
        from openhands.sdk.workspace import RemoteWorkspace

        self.RemoteWorkspace = RemoteWorkspace
        self.urls = dict(zip(SCRIPTS, urls, strict=True)) if urls else {}
        self.host = os.environ["AGENT_SERVER_URL"]
        self.key = os.environ["SESSION_API_KEY"]
        self.base = Path(
            os.environ.get("QA_DECISIONS_DIR")
            or os.path.join(
                os.environ["AGENT_SERVER_VERIFY_RUN"], "fixtures", "qa-decisions"
            )
        )

    def workspace(self, name: str):
        path = self.base / name
        path.mkdir(parents=True, exist_ok=True)
        return self.RemoteWorkspace(
            host=self.host, api_key=self.key, working_dir=str(path)
        )

    def workdir(self, name: str) -> Path:
        return self.base / name

    def conversation(self, name: str, policy: bool = True):
        llm = LLM(
            model="openai/qa-stub",
            api_key="qa-stub-key",
            base_url=self.urls[name] + "/v1",
            num_retries=0,
            usage_id="agent",
        )
        c = Conversation(
            agent=Agent(llm=llm, tools=TOOLS),
            workspace=self.workspace(name),
            visualizer=None,
            delete_on_close=False,
        )
        # A title set up front keeps the server's auto-title from spending a
        # scripted step of the stub.
        c.set_title(f"qa-decisions {name}")
        if policy:
            c.set_confirmation_policy(AlwaysConfirm())
        return c

    def reopen(self, name: str, cid: str):
        from openhands.sdk.conversation.impl.remote_conversation import (
            RemoteConversation,
        )

        return RemoteConversation.attach(
            self.workspace(name), uuid.UUID(cid), visualizer=None
        )


def status(c) -> str:
    return c.state.execution_status.value


def settled_status(s: Surface, c) -> tuple[str, str]:
    """The status right after a reject returned, and once it settled.

    A RemoteConversation learns the new status from the events socket, which
    can trail the rejection's REST response for a moment; it is polled for up
    to 10 s. A LocalConversation has changed it before the call returns.
    """
    import time

    immediate = status(c)
    deadline = time.monotonic() + (10 if s.remote else 0)
    while status(c) == "waiting_for_confirmation" and time.monotonic() < deadline:
        time.sleep(0.2)
    return immediate, status(c)


def approve(s: Surface) -> dict:
    c = s.conversation("approve")
    c.send_message("Write a.txt and b.txt.")
    c.run()
    out: dict = {"cid": str(c.id), "status_waiting": status(c)}
    pending = pending_ids(c)
    out["pending"] = len(pending)
    out["decisions_before"] = len(decisions(c))
    c.respond_to_confirmation(True, action_ids=pending)
    out["status"] = status(c)
    out["decisions"] = decision_rows(c, pending)
    out["ran"] = bool(pending) and set(pending) <= observed_ids(c)
    first_obs = min(
        (
            index_of(c, e.id)
            for e in c.state.events
            if isinstance(e, ObservationEvent) and e.action_id in pending
        ),
        default=-1,
    )
    out["decision_before_observations"] = bool(decisions(c)) and (
        index_of(c, decisions(c)[0].id) < first_obs
    )
    out["llm_convertible"] = any(
        isinstance(d, LLMConvertibleEvent) for d in decisions(c)
    )
    out["files"] = sorted(p.name for p in s.workdir("approve").glob("*.txt"))
    before = len(decisions(c))
    c.respond_to_confirmation(True)  # nothing pending: resumes, records nothing
    c.respond_to_confirmation(False, "late")
    out["nothing_pending_new_decisions"] = len(decisions(c)) - before
    out["nothing_pending_rejections"] = len(rejections(c))
    out["final"] = status(c)
    roles = s.llm_roles("approve")
    if roles is not None:
        out["llm_roles"] = roles
    c.close()
    return out


def reject(s: Surface) -> dict:
    victim = s.workdir("reject") / "victim"
    victim.mkdir(parents=True, exist_ok=True)
    c = s.conversation("reject")
    c.send_message("Delete victim and write r.txt.")
    c.run()
    out: dict = {"cid": str(c.id), "status_waiting": status(c)}
    pending = pending_ids(c)
    out["pending"] = len(pending)
    c.respond_to_confirmation(False, "QA_S13 not safe", action_ids=pending)
    out["status_immediate"], out["status"] = settled_status(s, c)
    out["decisions"] = decision_rows(c, pending)
    out["rejections"] = [
        {"reason": r.rejection_reason, "source": r.rejection_source}
        for r in rejections(c)
    ]
    out["rejections_cover_pending"] = [r.action_id for r in rejections(c)] == pending
    out["decision_before_rejections"] = bool(decisions(c)) and all(
        index_of(c, decisions(c)[0].id) < index_of(c, r.id) for r in rejections(c)
    )
    before = (len(decisions(c)), len(rejections(c)))
    c.respond_to_confirmation(False, "again")
    out["duplicate_new_decisions"] = len(decisions(c)) - before[0]
    out["duplicate_new_rejections"] = len(rejections(c)) - before[1]
    c.run()  # the agent reads the rejections and finishes
    out["final"] = status(c)
    out["victim_kept"] = victim.is_dir()
    out["r_written"] = (s.workdir("reject") / "r.txt").exists()
    roles = s.llm_roles("reject")
    if roles is not None:
        out["llm_roles"] = roles
    c.close()
    return out


def none(s: Surface) -> dict:
    out: dict = {}
    c = s.conversation("plain", policy=False)
    c.send_message("Write plain.txt.")
    c.run()
    out["plain"] = {
        "status": status(c),
        "decisions": len(decisions(c)),
        "ran": (s.workdir("plain") / "plain.txt").exists(),
        "cid": str(c.id),
    }
    c.close()
    c = s.conversation("run_approve")
    c.send_message("Write ran.txt.")
    c.run()
    waiting = status(c)
    c.run()  # a plain run does not approve
    still_waiting = status(c)
    pending = pending_ids(c)
    c.respond_to_confirmation(True, action_ids=pending)
    out["run_approve"] = {
        "status_waiting": waiting,
        "status_after_plain_run": still_waiting,
        "status": status(c),
        "decisions": len(decisions(c)),
        "ran": (s.workdir("run_approve") / "ran.txt").exists(),
    }
    c.close()
    c = s.conversation("reject_pending")
    c.send_message("Write rp.txt.")
    c.run()
    waiting = status(c)
    pending = pending_ids(c)
    c.reject_pending_actions("QA_S13 rejected pending")
    immediate, settled = settled_status(s, c)
    out["reject_pending"] = {
        "status_waiting": waiting,
        "status_immediate": immediate,
        "status": settled,
        "decisions": decision_rows(c, pending),
        "rejections": [r.rejection_reason for r in rejections(c)],
        "ran": (s.workdir("reject_pending") / "rp.txt").exists(),
    }
    c.close()
    return out


def reload(s: Surface, cids: dict[str, str], before: dict[str, list]) -> dict:
    out: dict = {}
    for name, cid in cids.items():
        c = s.reopen(name, cid)
        rows = [
            {"id": d.id, "decision": d.decision.value, "action_ids": d.action_ids}
            for d in decisions(c)
        ]
        out[name] = {"decisions": rows, "same": rows == before[name]}
        c.close()
    return out


def strip(rows: list[dict]) -> list[dict]:
    return [
        {"id": r["id"], "decision": r["decision"], "action_ids": r["action_ids"]}
        for r in rows
    ]


def live() -> dict:
    """The run's real model under AlwaysConfirm, every batch approved."""
    from sdk_verify import make_llm, run_paths

    ws = run_paths()["workspace"] / "live"
    ws.mkdir(parents=True, exist_ok=True)
    c = Conversation(
        agent=Agent(llm=make_llm(), tools=TOOLS),
        workspace=str(ws),
        visualizer=None,
        max_iteration_per_run=10,
    )
    c.set_confirmation_policy(AlwaysConfirm())
    c.send_message(
        "Use the terminal tool to run exactly this one command, then finish: "
        "echo qa-s13-live > live.txt"
    )
    c.run()
    first_wait = status(c)
    first_pending = pending_ids(c)
    answers = 0
    while status(c) == "waiting_for_confirmation" and answers < 6:
        answers += 1
        c.respond_to_confirmation(True, action_ids=pending_ids(c))
    rows = decisions(c)
    observed = observed_ids(c)
    out = {
        "first_wait": first_wait,
        "status": status(c),
        "answers": answers,
        "decisions": len(rows),
        "approved": all(d.decision.value == "approved" for d in rows),
        "first_names_pending": bool(rows) and rows[0].action_ids == first_pending,
        "all_ran": all(i in observed for d in rows for i in d.action_ids),
        "file": (ws / "live.txt").read_text().strip()
        if (ws / "live.txt").exists()
        else None,
    }
    c.close()
    return out


mode = sys.argv[1] if len(sys.argv) > 1 else "local"
if mode == "live":
    emit({"ok": True, "mode": mode, "live": live()})
    raise SystemExit(0)
if mode == "attach":
    s = Remote([])
    result: dict = {"ok": True, "mode": mode, "attached": {}}
    for cid in sys.argv[2:]:
        c = s.reopen("attach", cid)
        result["attached"][cid] = {
            "status": status(c),
            "events": len(c.state.events),
            "decisions": [
                {"decision": d.decision.value, "action_ids": d.action_ids}
                for d in decisions(c)
            ],
        }
        c.close()
    emit(result)
    raise SystemExit(0)

s = Local() if mode == "local" else Remote(sys.argv[2:])
result = {"ok": True, "mode": mode}
result["approve"] = approve(s)
result["reject"] = reject(s)
result["none"] = none(s)
result["reload"] = reload(
    s,
    {"approve": result["approve"]["cid"], "reject": result["reject"]["cid"]},
    {
        "approve": strip(result["approve"]["decisions"]),
        "reject": strip(result["reject"]["decisions"]),
    },
)
emit(result)
