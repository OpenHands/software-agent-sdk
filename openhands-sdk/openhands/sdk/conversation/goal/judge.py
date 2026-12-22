"""LLM judge that decides whether a ``/goal`` objective is complete.

This is the reusable kernel of the goal feature: a pure
``objective + transcript -> verdict`` evaluator with no dependency on the
critic machinery. The ``/goal`` runner uses it to drive continuation, but it
can equally back a status command, a stop hook, or a server endpoint.
"""

import asyncio
import contextlib
import json
import math
import re
from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from openhands.sdk.conversation.goal.prompts import (
    JUDGE_SYSTEM_PROMPT,
    JUDGE_USER_PROMPT,
)
from openhands.sdk.event import Event, LLMConvertibleEvent
from openhands.sdk.llm import LLM, LLMResponse, Message, TextContent, content_to_str
from openhands.sdk.logger import get_logger


logger = get_logger(__name__)


class GoalVerdict(BaseModel):
    """The judge's verdict on whether the objective is complete."""

    score: float = Field(
        ge=0.0,
        le=1.0,
        description="Probability (0-1) that the full objective is provably done.",
    )
    complete: bool = Field(
        description="Whether the judge considers the objective complete."
    )
    missing: str = Field(
        default="",
        description="Concise description of what remains, or empty if complete.",
    )


def judge_goal(
    judge_llm: LLM,
    objective: str,
    events: Sequence[Event],
    *,
    require_valid: bool = False,
) -> GoalVerdict:
    """Audit the transcript with an incomplete fallback for malformed replies.

    Set ``require_valid=True`` to retry once and raise if parsing still fails.
    """
    llm, messages = _prepare_judge(judge_llm, objective, events)
    for _ in range(2 if require_valid else 1):
        verdict = _parse_verdict(llm.completion(messages=messages).message)
        if verdict is not None:
            return verdict
    return _invalid_verdict(require_valid)


async def ajudge_goal(
    judge_llm: LLM,
    objective: str,
    events: Sequence[Event],
    *,
    require_valid: bool = False,
) -> GoalVerdict:
    llm, messages = _prepare_judge(judge_llm, objective, events)
    for _ in range(2 if require_valid else 1):
        response = await _acomplete(llm, messages)
        verdict = _parse_verdict(response.message)
        if verdict is not None:
            return verdict
    return _invalid_verdict(require_valid)


async def _acomplete(llm: LLM, messages: list[Message]) -> LLMResponse:
    if (
        type(llm).acompletion is not LLM.acompletion
        or type(llm).completion is LLM.completion
    ):
        return await llm.acompletion(messages=messages)

    worker = asyncio.create_task(asyncio.to_thread(llm.completion, messages=messages))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        # Drain the synchronous request before releasing ownership.
        while not worker.done():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(worker)
        if not worker.cancelled():
            worker.exception()
        raise


def _prepare_judge(
    judge_llm: LLM, objective: str, events: Sequence[Event]
) -> tuple[LLM, list[Message]]:
    convertible = [e for e in events if isinstance(e, LLMConvertibleEvent)]
    transcript = _render_transcript(convertible)
    system_prompt = JUDGE_SYSTEM_PROMPT
    user_prompt = JUDGE_USER_PROMPT.format(objective=objective, transcript=transcript)

    # The judge only needs the verdict text. Force non-streaming so reusing a
    # streaming agent LLM as the judge does not trip completion()'s requirement
    # of an on_token callback when stream=True.
    if judge_llm.stream:
        judge_llm = judge_llm.model_copy(update={"stream": False})
    return judge_llm, [
        Message(role="system", content=[TextContent(text=system_prompt)]),
        Message(role="user", content=[TextContent(text=user_prompt)]),
    ]


def _render_transcript(events: Sequence[LLMConvertibleEvent]) -> str:
    """Render events as a plain ``role: text`` transcript for the judge.

    The agent's ``system`` prompt is excluded: it is large (~thousands of tokens)
    and carries no goal-specific evidence, so it would only inflate the judge's
    token cost on every audit.
    """
    turns = [
        (msg.role, text)
        for msg in LLMConvertibleEvent.events_to_messages(list(events))
        if msg.role != "system"
        and (text := "\n".join(content_to_str(msg.content)).strip())
    ]
    return "\n\n".join(f"{role}: {text}" for role, text in turns)


def _parse_verdict(message: Message) -> GoalVerdict | None:
    raw = "\n".join(content_to_str(message.content)).strip()

    data: Any = None
    candidates = [raw]
    block = re.search(r"\{.*\}", raw, re.DOTALL)
    if block:
        candidates.append(block.group(0))
    for candidate in candidates:
        with contextlib.suppress(ValueError, RecursionError):
            data = json.loads(candidate)
            break

    if isinstance(data, dict):
        score = data.get("score")
        if score is None:
            score = 0.0
        elif isinstance(score, str):
            with contextlib.suppress(ValueError):
                score = float(score)
        if data.get("missing") is None:
            data["missing"] = ""
        if type(score) is int or (type(score) is float and math.isfinite(score)):
            data["score"] = max(0.0, min(1.0, score))
            with contextlib.suppress(ValidationError):
                return GoalVerdict.model_validate(data, strict=True)

    logger.warning("judge_goal: could not parse verdict")
    return None


def _invalid_verdict(require_valid: bool) -> GoalVerdict:
    reason = "Judge verdict could not be parsed."
    if require_valid:
        raise ValueError(reason)
    return GoalVerdict(score=0.0, complete=False, missing=reason)
