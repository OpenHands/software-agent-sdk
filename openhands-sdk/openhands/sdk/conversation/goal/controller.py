import hashlib
import json
from collections.abc import Iterator, Sequence
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel, Field

from openhands.sdk.conversation import LocalConversation
from openhands.sdk.conversation.base import BaseConversation
from openhands.sdk.conversation.goal.boundary import (
    GoalAsked,
    can_continue,
    is_current,
    snapshot,
)
from openhands.sdk.conversation.goal.judge import GoalVerdict, ajudge_goal, judge_goal
from openhands.sdk.conversation.goal.policy import (
    Complete,
    Continue,
    Delivery,
    Goal,
    GoalContext,
    GoalDecision,
    resolve,
)
from openhands.sdk.conversation.goal.prompts import FOLLOWUP_PROMPT
from openhands.sdk.event import Event
from openhands.sdk.event.ask_user import find_pending_ask
from openhands.sdk.llm import LLM
from openhands.sdk.llm.router import RouterLLM


class GoalOutcome(BaseModel):
    """Result of a ``/goal`` loop.

    ``status`` distinguishes genuine completion from hitting the iteration cap,
    so a driver never has to guess whether a silent finish meant success.
    """

    status: Literal["complete", "capped"]
    iterations: int = Field(ge=1, description="Number of audit rounds performed.")
    verdict: GoalVerdict


GoalStatusName = Literal["running", "complete", "capped", "interrupted"]
"""Lifecycle state of a ``/goal`` loop."""

GoalPhase = Literal["delivering", "ready", "running", "checking"]


class GoalStatus(BaseModel):
    """Live status of a ``/goal`` loop, for a UI progress chip.

    The agent server publishes this as the ``value`` of a
    ``ConversationStateUpdateEvent`` with ``key="goal"`` at each lifecycle point
    (start, each round, and the terminal/interrupted state).
    """

    active: bool = Field(description="Whether the goal loop is still running.")
    status: GoalStatusName
    phase: GoalPhase | None = None
    iteration: int = Field(ge=0, description="Audit rounds completed so far.")
    attempts: int = Field(default=0, ge=0, description="Agent attempts started.")
    max_iterations: int = Field(ge=1)
    objective: str
    goal_id: str | None = None
    policy_id: str | None = None
    evaluation_id: str | None = None
    delivery: Delivery | None = None
    verdict: GoalVerdict | None = Field(
        default=None, description="Last judge verdict; set once the loop ends."
    )


class GoalContinue(BaseModel):
    """Decision to keep going: send ``followup`` before the next run."""

    followup: str
    verdict: GoalVerdict = Field(
        description="The judge's verdict for the round that just finished."
    )


class GoalDone(BaseModel):
    """Decision to stop: the loop finished with ``outcome``."""

    outcome: GoalOutcome


GoalStep = GoalContinue | GoalDone | GoalAsked


def _judge_decision(ctx: GoalContext, verdict: GoalVerdict) -> Complete | Continue:
    if verdict.complete:
        return Complete(value=verdict)
    feedback = FOLLOWUP_PROMPT.format(
        iteration=ctx.round,
        missing=verdict.missing or "Some requirements are not yet verified.",
    )
    return Continue(feedback, value=verdict)


# Provider dictionaries can carry credentials and request-specific metadata.
_INFERENCE_KEYS = frozenset(
    """
    model models provider order only ignore allow_fallbacks require_parameters
    sort quantizations data_collection zdr route
    reasoning effort reasoning_effort summary exclude enabled thinking type
    budget_tokens thinking_budget enable_thinking chat_template_kwargs
    temperature top_p top_k min_p seed max_tokens max_output_tokens
    max_completion_tokens frequency_penalty presence_penalty repetition_penalty
    response_format verbosity stop stop_token_ids
    """.split()
)


def _inference_options(value: object) -> object:
    if isinstance(value, dict):
        return {
            key: _inference_options(item)
            for key, item in value.items()
            if key in _INFERENCE_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [_inference_options(item) for item in value]
    return value if isinstance(value, (str, bool, int, float)) else None


def _endpoint(url: str | None) -> tuple[object, ...]:
    endpoint = urlsplit(url or "")
    return endpoint.scheme, endpoint.hostname, endpoint.port, endpoint.path


def _policy_id(llm: LLM) -> str:
    fallback = llm.fallback_strategy
    identity: tuple[object, ...] = (
        llm.model,
        llm.model_canonical_name,
        _endpoint(llm.base_url),
        _endpoint(llm.ollama_base_url),
        _endpoint(llm.aws_bedrock_runtime_endpoint),
        llm.aws_region_name,
        llm.api_version,
        llm.api_mode,
        llm.auth_type,
        llm.subscription_vendor,
        {
            key: value
            for key, value in llm.capability_overrides.items()
            if isinstance(value, bool) or key == "thinking_mode"
        },
        llm.reasoning_effort,
        llm.reasoning_summary,
        llm.extended_thinking_budget,
        llm.enable_encrypted_reasoning,
        llm.temperature,
        llm.top_p,
        llm.top_k,
        llm.seed,
        llm.max_message_chars,
        llm.max_input_tokens,
        llm.max_output_tokens,
        llm.drop_params,
        _inference_options(llm.litellm_extra_body),
        (fallback.fallback_llms, str(fallback.profile_store_dir)) if fallback else None,
    )
    if isinstance(llm, RouterLLM):
        identity += (
            llm.router_name,
            llm.selection.model_dump(),
            [(name, _policy_id(model)) for name, model in llm.llms_for_routing.items()],
        )
    payload = json.dumps(identity, sort_keys=True).encode()
    return "llm/v2/" + hashlib.sha256(payload).hexdigest()


def _judge_models(llm: LLM) -> Iterator[LLM]:
    if isinstance(llm, RouterLLM):
        for model in llm.llms_for_routing.values():
            yield from _judge_models(model)
    else:
        yield llm


class GoalController:
    """Adapt the LLM judge to the original Goal step interface."""

    def __init__(
        self,
        objective: str,
        judge_llm: LLM,
        *,
        max_iterations: int = 10,
        goal_id: str | None = None,
    ) -> None:
        if type(max_iterations) is not int or max_iterations < 1:
            raise ValueError("max_iterations must be >= 1.")
        self.goal_id = uuid4().hex if goal_id is None else goal_id
        self.policy_id = _policy_id(judge_llm)
        self.goal = Goal(objective, max_iterations - 1, self.goal_id)
        self.objective = objective
        self.judge_llm = judge_llm
        self.max_iterations = max_iterations
        self.iteration = 0

    def start(self) -> str:
        return self.objective

    def snapshot(
        self, conversation: LocalConversation
    ) -> GoalContext | GoalAsked | None:
        ctx = snapshot(conversation, self.goal, self.iteration)
        return None if isinstance(ctx, str) else ctx

    def register_judge(self, conversation: LocalConversation) -> None:
        with conversation.state:
            registry = conversation.llm_registry
            for model in _judge_models(self.judge_llm):
                if model.usage_id not in registry.usage_to_llm:
                    registry.add(model)

    def evaluate(
        self, ctx: GoalContext, *, conversation: BaseConversation | None = None
    ) -> GoalDecision:
        if isinstance(conversation, LocalConversation):
            self.register_judge(conversation)
        try:
            verdict = judge_goal(
                self.judge_llm, ctx.objective, ctx.events, require_valid=True
            )
            return _judge_decision(ctx, verdict)
        finally:
            if isinstance(conversation, LocalConversation):
                conversation.state.save_soon()

    async def aevaluate(self, ctx: GoalContext) -> GoalDecision:
        verdict = await ajudge_goal(
            self.judge_llm, ctx.objective, ctx.events, require_valid=True
        )
        return _judge_decision(ctx, verdict)

    def commit(
        self,
        conversation: LocalConversation,
        ctx: GoalContext,
        decision: GoalDecision,
    ) -> GoalStep | None:
        if ctx.round != self.iteration + 1 or not is_current(conversation, ctx):
            return None
        return self._step(ctx, decision, can_continue(conversation))

    def on_run_finished(self, events: Sequence[Event]) -> GoalStep:
        pending = find_pending_ask(events)
        if pending is not None:
            return GoalAsked(ask_id=pending.ask_id, question=pending.question)
        ctx = self.goal.context(self.iteration, events=tuple(events))
        return self._step(ctx, self.evaluate(ctx), True)

    def _step(
        self, ctx: GoalContext, decision: GoalDecision, allowed: bool
    ) -> GoalStep:
        verdict = decision.value
        if not isinstance(verdict, GoalVerdict):
            raise TypeError("Expected an LLM judge verdict.")
        status = resolve(ctx, decision, can_continue=allowed)
        if status in ("complete", "capped"):
            step = GoalDone(
                outcome=GoalOutcome(
                    status=status, iterations=ctx.round, verdict=verdict
                )
            )
        elif isinstance(decision, Continue):
            step = GoalContinue(followup=decision.feedback, verdict=verdict)
        else:
            raise TypeError("Unexpected LLM decision.")
        self.iteration = ctx.round
        return step
