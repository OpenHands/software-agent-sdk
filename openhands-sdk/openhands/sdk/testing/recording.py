"""Record a multi-agent run once, then replay it with only some agents live::

    recording = LLMRecording.replay("recordings/review", live={"critic"})
    writer = Agent(llm=recording.wrap(writer_llm), tools=[...])
    critic = Agent(llm=recording.wrap(critic_llm), tools=[...])

An agent is named by its LLM's ``usage_id``; each reply is one JSON file,
``<folder>/<agent>/<turn>.json``, holding the assistant message; edit a file's
``message`` to try an edge case.
"""

from __future__ import annotations

import inspect
import json
import re
import threading
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Self

from pydantic import Field, PrivateAttr, SerializeAsAny

from openhands.sdk.llm.call_context import resolve_llm_call_context
from openhands.sdk.llm.llm import LLM
from openhands.sdk.llm.llm_response import LLMResponse
from openhands.sdk.llm.message import Message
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
    whatever it is asked.

    Conversations whose LLMs share a ``usage_id`` (task-tool sub-agents inherit
    their parent's LLM) are named ``agent``, ``agent-2``, ... in the order they
    first call the model. That order is deterministic only when they run one at
    a time: parallel siblings need distinct ``usage_id`` values, or
    ``tool_concurrency_limit=1``, to replay their own replies.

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
        self.live = frozenset(live)
        self._lock = threading.Lock()
        self._agents: dict[tuple[str, str | None], str] = {}
        self._turns: dict[str, int] = {}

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

    def wrap(self, llm: LLM) -> RecordReplayLLM:
        """Return an LLM with ``llm``'s configuration that records or replays."""
        config = {
            name: value
            for name, value in llm
            if name in llm.model_fields_set and name in LLM.model_fields
        }
        config["model"] = llm.model
        config["usage_id"] = llm.usage_id
        wrapped = RecordReplayLLM(**config, wrapped=llm)
        wrapped._recording = self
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
            live = self.mode == "record" or agent in self.live
            turn = self._turns.get(agent, 0) + 1
        return _Turn(self, agent, turn, live)

    def _name(self, usage_id: str) -> str:
        base = _UNSAFE_NAME.sub("_", usage_id).lstrip(".") or "_"
        seen = sum(1 for used, _ in self._agents if used == usage_id)
        agent = base if seen == 0 else f"{base}-{seen + 1}"
        if agent in self._agents.values():
            raise ValueError(
                f"usage_id {usage_id!r} would be recorded as {agent!r}, which "
                "another usage_id already uses; give the agents distinct "
                "usage_ids"
            )
        return agent

    def _end_turn(self, turn: _Turn) -> None:
        with self._lock:
            self._turns[turn.agent] = max(self._turns.get(turn.agent, 0), turn.index)


@dataclass(frozen=True)
class _Turn:
    recording: LLMRecording
    agent: str
    index: int
    live: bool

    def __enter__(self) -> _Turn:
        return self

    def __exit__(self, exc_type: object, *_: object) -> None:
        if exc_type is None:
            self.recording._end_turn(self)

    @property
    def file(self) -> Path:
        return self.recording.path / self.agent / f"{self.index:03d}.json"

    def replay(self, model: str) -> LLMResponse:
        if not self.file.is_file():
            raise LLMReplayError(
                f"Agent {self.agent!r} has no recorded reply at {self.file}; "
                "add it, make it live, or record again"
            )
        data = json.loads(self.file.read_text())
        message = Message.model_validate(data["message"])
        reply = TestLLM.from_messages([message], model=model).completion([])
        if data.get("end_turn") is False:
            raw = reply.raw_response.model_copy(update={"end_turn": False})
            reply = reply.model_copy(update={"raw_response": raw})
        return reply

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
        self.file.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        return response


class RecordReplayLLM(LLM):
    """An LLM that records the replies of ``wrapped`` or replays them.

    Made by :meth:`LLMRecording.wrap`; not meant to be built directly. Copies
    made with ``model_copy`` (the task tool makes one per sub-agent) keep the
    recording and pass configuration changes and ``reset_metrics`` on to
    ``wrapped``. The recording is not serialized, so a forked conversation gets a
    plain LLM.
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

    def reset_metrics(self) -> None:
        super().reset_metrics()
        self.wrapped.reset_metrics()

    def _turn(self, method: Callable[..., Any], args: Any, kwargs: Any) -> _Turn:
        # Bind, because call_context may be passed by position.
        call = inspect.signature(method).bind(self, *args, **kwargs).arguments
        return self._recording._start_turn(self.usage_id, call.get("call_context"))

    def completion(self, *args: Any, **kwargs: Any) -> LLMResponse:
        with self._turn(LLM.completion, args, kwargs) as turn:
            if turn.live:
                return turn.finish(self.wrapped.completion(*args, **kwargs))
            return turn.replay(self.model)

    async def acompletion(self, *args: Any, **kwargs: Any) -> LLMResponse:
        with self._turn(LLM.acompletion, args, kwargs) as turn:
            if turn.live:
                return turn.finish(await self.wrapped.acompletion(*args, **kwargs))
            return turn.replay(self.model)

    def responses(self, *args: Any, **kwargs: Any) -> LLMResponse:
        with self._turn(LLM.responses, args, kwargs) as turn:
            if turn.live:
                return turn.finish(self.wrapped.responses(*args, **kwargs))
            return turn.replay(self.model)

    async def aresponses(self, *args: Any, **kwargs: Any) -> LLMResponse:
        with self._turn(LLM.aresponses, args, kwargs) as turn:
            if turn.live:
                return turn.finish(await self.wrapped.aresponses(*args, **kwargs))
            return turn.replay(self.model)
