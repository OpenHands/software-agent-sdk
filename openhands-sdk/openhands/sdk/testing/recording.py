"""Record a multi-agent run once, then replay it with only some agents live::

    recording = LLMRecording.replay("recordings/review", live={"critic"})
    writer = Agent(llm=recording.wrap(writer_llm), tools=[...])
    critic = Agent(llm=recording.wrap(critic_llm), tools=[...])

An agent is named by its LLM's ``usage_id``; each reply is one JSON file,
``<folder>/<agent>/<turn>.json``, holding the assistant message; edit a file's
``message`` to try an edge case. Call ``recording.check()`` after the run: SDK
code that catches every exception (hooks, titles) can hide a replay error.
"""

from __future__ import annotations

import inspect
import json
import re
import threading
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NoReturn, Self

from pydantic import Field, PrivateAttr, SerializeAsAny

from openhands.sdk.llm.call_context import resolve_llm_call_context
from openhands.sdk.llm.llm import LLM
from openhands.sdk.llm.llm_response import LLMResponse
from openhands.sdk.llm.message import Message
from openhands.sdk.llm.router.base import RouterLLM
from openhands.sdk.testing.test_llm import TestLLM


if TYPE_CHECKING:
    from openhands.sdk.llm.llm import LLMCallContext


__all__ = [
    "LLMRecording",
    "LLMReplayError",
    "RecordReplayLLM",
]

_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]")


class LLMReplayError(Exception):
    """Raised when the recording or a replayed agent's turn is missing."""


class LLMRecording:
    """A folder of recorded model replies, shared by every LLM it wraps.

    Build one with :meth:`record` or :meth:`replay`, then pass each agent's LLM
    through :meth:`wrap`. In replay mode an agent named in ``live`` calls its
    real LLM; every other agent answers turn by turn from the recording,
    whatever it is asked. A router's agents are its routes' ``usage_id`` values.
    Every call on an agent's LLM takes its next turn when it starts,
    ``generate_title`` included; ``ask_agent`` records as ``ask-agent-llm``. Only
    model replies are replayed: tools run again, so start the workspace in its
    recorded state and at its recorded path. Recorded tool calls can hold absolute
    paths: replayed in a copy, they edit the original. An LLM not passed through
    :meth:`wrap` calls its real model, as do those the SDK loads from a profile
    and a forked conversation's.

    Conversations whose LLMs share a ``usage_id`` (task-tool sub-agents inherit
    their parent's LLM) are named ``agent``, ``agent-2``, ... in the order they
    first call the model. Parallel siblings can therefore replay each other's
    replies, and :meth:`check` cannot tell: give them distinct ``usage_id`` values
    or run them one at a time (``tool_concurrency_limit=1``; for the workflow tool,
    whose ``map_agents`` items always share one, ``max_concurrency=1``).

    Local conversations only: turn counters live in memory, so neither an agent
    server nor a conversation resumed in another process is covered.
    """

    def __init__(
        self,
        path: str | Path,
        mode: Literal["record", "replay"],
        live: Collection[str] = (),
    ) -> None:
        self.path = Path(path)
        self.mode = mode
        live = (live,) if isinstance(live, str) else live
        self.live = frozenset(_UNSAFE_NAME.sub("_", name) for name in live)
        self._lock = threading.Lock()
        self._agents: dict[tuple[str, str | None], str] = {}
        self._turns: dict[str, int] = {}
        self._error: LLMReplayError | None = None

    @classmethod
    def record(cls, path: str | Path) -> LLMRecording:
        """Call every wrapped LLM for real and save each reply under ``path``."""
        if any(Path(path).glob("*/*.json")):
            raise FileExistsError(
                f"{path} already holds a recording; delete it or record to a new folder"
            )
        return cls(path, "record")

    @classmethod
    def replay(cls, path: str | Path, *, live: Collection[str] = ()) -> LLMRecording:
        """Answer from the recording at ``path``, except the agents in ``live``."""
        recording = cls(path, "replay", live)
        if not recording.path.is_dir():
            raise LLMReplayError(f"No recording at {path}")
        return recording

    def check(self) -> None:
        """Raise the first replay error, in case the code it reached swallowed it,
        or name the ``live`` agents whose model never replied. Also raise if no
        wrapped LLM replied, as when the agents ran on an agent server."""
        if self._error is not None:
            raise self._error
        # A failed call gives its turn back, so a turn means a reply.
        replied = {agent for agent, turns in self._turns.items() if turns}
        if not replied:
            raise LLMReplayError(
                f"No wrapped LLM replied, so nothing was {self.mode}ed: wrap each "
                "agent's LLM; agents on an agent server are not covered"
            )
        if silent := self.live - replied:
            raise LLMReplayError(f"No model reply for live agents {sorted(silent)}")

    def wrap(self, llm: LLM) -> LLM:
        """Return an LLM with ``llm``'s configuration that records or replays.

        A ``RouterLLM`` stays a router: each route is wrapped and records under
        its own ``usage_id``.
        """
        if isinstance(llm, RouterLLM):
            routes = {name: self.wrap(r) for name, r in llm.llms_for_routing.items()}
            return llm.model_copy(update={"llms_for_routing": routes})
        if isinstance(llm, RecordReplayLLM):
            raise ValueError(f"{llm.usage_id!r} is already wrapped")
        config = {
            name: value
            for name, value in llm
            if name in llm.model_fields_set and name in LLM.model_fields
        }
        config["model"] = llm.model
        config["usage_id"] = llm.usage_id
        wrapped = RecordReplayLLM(**config, wrapped=llm)
        wrapped._recording = self
        wrapped._session = llm.session
        return wrapped

    def __deepcopy__(self, memo: dict[int, Any]) -> Self:
        # Deep copies share the recording; its lock cannot be deep-copied.
        return self

    def _start_turn(self, usage_id: str, call_context: LLMCallContext | None) -> _Turn:
        key = (usage_id, resolve_llm_call_context(call_context).session_id)
        with self._lock:
            agent = self._agents.get(key)
            if agent is None:
                agent = self._name(usage_id)
                self._agents[key] = agent
            # Reserved now, so overlapping calls never share a turn file.
            index = self._turns[agent] = self._turns.get(agent, 0) + 1
        return _Turn(self, agent, index, self.mode == "record" or agent in self.live)

    def _name(self, usage_id: str) -> str:
        base = _UNSAFE_NAME.sub("_", usage_id).lstrip(".") or "_"
        seen = sum(1 for used, _ in self._agents if used == usage_id)
        agent = base if seen == 0 else f"{base}-{seen + 1}"
        if agent.casefold() in {used.casefold() for used in self._agents.values()}:
            raise ValueError(
                f"usage_id {usage_id!r} would be recorded as {agent!r}, which "
                "another usage_id already uses; give the agents distinct "
                "usage_ids"
            )
        return agent


@dataclass(frozen=True)
class _Turn:
    recording: LLMRecording
    agent: str
    index: int
    live: bool

    def __enter__(self) -> _Turn:
        return self

    def __exit__(self, exc_type: object, *_: object) -> None:
        # A failed call gives its turn back, unless a later call has started.
        with self.recording._lock:
            if exc_type and self.recording._turns[self.agent] == self.index:
                self.recording._turns[self.agent] -= 1

    @property
    def file(self) -> Path:
        return self.recording.path / self.agent / f"{self.index:03d}.json"

    def _fail(self, problem: str) -> NoReturn:
        error = LLMReplayError(f"Agent {self.agent!r} {problem}")
        self.recording._error = self.recording._error or error
        raise error

    def replay(self, model: str) -> LLMResponse:
        if not self.file.is_file():
            self._fail(
                f"has no recorded reply at {self.file}; "
                "add it, make it live, or record again"
            )
        try:
            data = json.loads(self.file.read_text(encoding="utf-8"))
            message = Message.model_validate(data["message"])
        except (ValueError, KeyError, TypeError) as e:
            self._fail(f"has an unreadable reply at {self.file}: {e}")
        reply = TestLLM.from_messages([message], model=model).completion([])
        # A distinct ID per turn, so the stuck detector counts each attempt.
        update: dict[str, Any] = {"id": f"{self.agent}-{self.index:03d}"}
        if data.get("end_turn") is False:
            update["end_turn"] = False
        raw = reply.raw_response.model_copy(update=update)
        return reply.model_copy(update={"raw_response": raw})

    def finish(self, response: LLMResponse) -> LLMResponse:
        if self.recording.mode != "record":
            return response
        data: dict[str, Any] = {
            "message": response.message.model_dump(
                mode="json",
                exclude_none=True,
                exclude_defaults=True,
                exclude={"attempt_id"},
            ),
        }
        if response.continues_turn:
            data["end_turn"] = False
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.write_text(
            json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        return response


class RecordReplayLLM(LLM):
    """An LLM that records the replies of ``wrapped`` or replays them.

    Made by :meth:`LLMRecording.wrap`; not meant to be built directly. Copies
    made with ``model_copy`` (the task tool makes one per sub-agent) keep the
    recording and pass configuration changes on to ``wrapped``, which records its
    spend in the wrapper's ``metrics``. The recording is not serialized, so a
    forked conversation gets a plain LLM.
    """

    wrapped: SerializeAsAny[LLM] = Field(description="The LLM live calls go to.")
    _recording: LLMRecording = PrivateAttr()

    def model_copy(
        self,
        *,
        update: Mapping[str, Any] | None = None,
        deep: bool = False,
    ) -> Self:
        update = dict(update or {})
        if "wrapped" not in update:
            config = {k: v for k, v in update.items() if k in LLM.model_fields}
            update["wrapped"] = self.wrapped.model_copy(update=config, deep=deep)
        return super().model_copy(update=update, deep=deep)

    def _turn(self, method: Callable[..., Any], args: Any, kwargs: Any) -> _Turn:
        # Bind, because call_context may be passed by position.
        call = inspect.signature(method).bind(self, *args, **kwargs).arguments
        return self._recording._start_turn(self.usage_id, call.get("call_context"))

    @property
    def _live(self) -> LLM:
        # Copies and reset_metrics give this wrapper a new session; follow it.
        self.wrapped._session = self.session
        return self.wrapped

    # The wrapped LLM's generate picks the API, as a subclass may override it.
    def generate(self, *args: Any, **kwargs: Any) -> LLMResponse:
        with self._turn(LLM.generate, args, kwargs) as turn:
            if turn.live:
                return turn.finish(self._live.generate(*args, **kwargs))
            return turn.replay(self.model)

    async def agenerate(self, *args: Any, **kwargs: Any) -> LLMResponse:
        with self._turn(LLM.agenerate, args, kwargs) as turn:
            if turn.live:
                return turn.finish(await self._live.agenerate(*args, **kwargs))
            return turn.replay(self.model)

    def completion(self, *args: Any, **kwargs: Any) -> LLMResponse:
        with self._turn(LLM.completion, args, kwargs) as turn:
            if turn.live:
                return turn.finish(self._live.completion(*args, **kwargs))
            return turn.replay(self.model)

    async def acompletion(self, *args: Any, **kwargs: Any) -> LLMResponse:
        with self._turn(LLM.acompletion, args, kwargs) as turn:
            if turn.live:
                return turn.finish(await self._live.acompletion(*args, **kwargs))
            return turn.replay(self.model)

    def responses(self, *args: Any, **kwargs: Any) -> LLMResponse:
        with self._turn(LLM.responses, args, kwargs) as turn:
            if turn.live:
                return turn.finish(self._live.responses(*args, **kwargs))
            return turn.replay(self.model)

    async def aresponses(self, *args: Any, **kwargs: Any) -> LLMResponse:
        with self._turn(LLM.aresponses, args, kwargs) as turn:
            if turn.live:
                return turn.finish(await self._live.aresponses(*args, **kwargs))
            return turn.replay(self.model)
