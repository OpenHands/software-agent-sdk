import copy
import time
from typing import final

from pydantic import BaseModel, Field, field_validator, model_validator


class Cost(BaseModel):
    model: str
    cost: float = Field(ge=0.0, description="Cost must be non-negative")
    timestamp: float = Field(default_factory=time.time)
    source: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("cost")
    @classmethod
    def validate_cost(cls, v: float) -> float:
        if v < 0:
            raise ValueError("Cost cannot be negative")
        return v


class ResponseLatency(BaseModel):
    """Metric tracking the round-trip time per completion call."""

    model: str
    latency: float = Field(ge=0.0, description="Latency must be non-negative")
    response_id: str

    @field_validator("latency")
    @classmethod
    def validate_latency(cls, v: float) -> float:
        return max(0.0, v)


class TokenUsage(BaseModel):
    """Metric tracking detailed token usage per completion call."""

    model: str = Field(default="")
    prompt_tokens: int = Field(
        default=0,
        ge=0,
        description=(
            "Non-negative prompt token count. Includes cache_read_tokens for "
            "LiteLLM/OpenAI-style usage; some providers/ACP report cached reads "
            "separately. To match cache_hit_rate's input denominator, use "
            "prompt_tokens, adding cache_read_tokens only when "
            "cache_read_tokens > prompt_tokens."
        ),
    )
    completion_tokens: int = Field(
        default=0, ge=0, description="Completion tokens must be non-negative"
    )
    cache_read_tokens: int = Field(
        default=0,
        ge=0,
        description=(
            "Non-negative cached-read token count. A subset of prompt_tokens "
            "for LiteLLM/OpenAI-style usage, so do not add it to prompt_tokens "
            "again. Some providers/ACP report cached reads separately, which "
            "can make cache_read_tokens exceed prompt_tokens; see "
            "MetricsSnapshot.cache_hit_rate for the denominator rule."
        ),
    )
    cache_write_tokens: int = Field(
        default=0,
        ge=0,
        description=(
            "Non-negative cache-write token count. Like cache_read_tokens, "
            "included in prompt_tokens for LiteLLM's Anthropic and Bedrock "
            "usage, so do not add it to prompt_tokens again."
        ),
    )
    reasoning_tokens: int = Field(
        default=0, ge=0, description="Reasoning tokens must be non-negative"
    )
    context_window: int = Field(
        default=0, ge=0, description="Context window must be non-negative"
    )
    per_turn_token: int = Field(
        default=0, ge=0, description="Per turn tokens must be non-negative"
    )
    response_id: str = Field(default="")
    attempt_id: str | None = Field(default=None, exclude_if=lambda value: value is None)

    def __add__(self, other: "TokenUsage") -> "TokenUsage":
        """Add two TokenUsage instances together."""
        return TokenUsage(
            model=self.model,
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
            cache_write_tokens=self.cache_write_tokens + other.cache_write_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
            context_window=max(self.context_window, other.context_window),
            per_turn_token=other.per_turn_token,
            response_id=self.response_id,
        )


USD = "USD"


def _add_amounts(
    into: dict[str, float], amounts: dict[str, float], sign: float = 1.0
) -> None:
    for currency, amount in amounts.items():
        total = into.get(currency, 0.0) + sign * amount
        if total > 0:
            into[currency] = total
        else:
            into.pop(currency, None)


class MetricsSnapshot(BaseModel):
    """A snapshot of metrics at a point in time.

    Does not include lists of individual costs, latencies, or token usages.
    """

    model_name: str = Field(default="default", description="Name of the model")
    accumulated_cost: float = Field(
        default=0.0, ge=0.0, description="Total accumulated cost, must be non-negative"
    )
    max_budget_per_task: float | None = Field(
        default=None, description="Maximum budget per task"
    )
    accumulated_token_usage: TokenUsage | None = Field(
        default=None, description="Accumulated token usage across all calls"
    )
    cost_by_currency: dict[str, float] = Field(
        default_factory=dict,
        description=(
            "`accumulated_cost` split by ISO 4217 currency code. Costs priced "
            "by the SDK are US dollars; an ACP agent reports its own currency. "
            "With more than one entry, `accumulated_cost` adds up amounts in "
            "different currencies and has no unit: read this instead."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _saved_before_currencies(cls, data: object) -> object:
        # Before the currency split existed, all persisted costs meant USD.
        # An explicit empty split belongs to the newer format.
        if (
            isinstance(data, dict)
            and "cost_by_currency" not in data
            and (data.get("accumulated_cost") or 0) > 0
        ):
            return {**data, "cost_by_currency": {USD: data["accumulated_cost"]}}
        return data

    @property
    def currency(self) -> str | None:
        """The one currency of ``accumulated_cost``; ``None`` when it mixes
        several. US dollars when nothing was spent."""
        if not self.cost_by_currency:
            return USD
        if len(self.cost_by_currency) == 1:
            return next(iter(self.cost_by_currency))
        return None

    @property
    def cache_hit_rate(self) -> float | None:
        """Fraction of accumulated input tokens served from cache (0.0-1.0).

        None when there is no input to measure. LiteLLM/OpenAI-style usage
        includes cached reads in ``prompt_tokens``. Some providers/ACP report
        them separately, so ``cache_read_tokens`` may exceed ``prompt_tokens``.
        The current heuristic uses ``prompt_tokens`` as the denominator,
        switching to ``prompt_tokens + cache_read_tokens`` only when
        ``cache_read_tokens > prompt_tokens``. This does not normalize all
        provider reporting conventions.

        For an OpenAI-style usage object with ``prompt_tokens=100`` and
        ``prompt_tokens_details.cached_tokens=40``, the normalized counts give:

        >>> usage = TokenUsage(prompt_tokens=100, cache_read_tokens=40)
        >>> MetricsSnapshot(accumulated_token_usage=usage).cache_hit_rate
        0.4

        The input total is 100, not 140: cached reads are already included.
        """
        usage = self.accumulated_token_usage
        if usage is None:
            return None
        prompt, cache_read = usage.prompt_tokens, usage.cache_read_tokens
        denom = prompt + cache_read if cache_read > prompt else prompt
        if denom <= 0:
            return None
        return cache_read / denom


@final
class Metrics(MetricsSnapshot):
    """Metrics class can record various metrics during running and evaluation.
    We track:
      - accumulated_cost and costs
      - max_budget_per_task (budget limit)
      - A list of ResponseLatency
      - A list of TokenUsage (one per call).

    A ledger can roll up into another one (see :meth:`roll_up_into`): what a
    conversation records for a role is also counted on the ``LLM`` it used.
    """

    # The roll-up target is wiring, not data. A slot keeps it out of what
    # pydantic serializes, compares and copies, so a copy is a plain snapshot.
    __slots__ = ("_rollup",)

    costs: list[Cost] = Field(
        default_factory=list, description="List of individual costs"
    )
    response_latencies: list[ResponseLatency] = Field(
        default_factory=list, description="List of response latencies"
    )
    token_usages: list[TokenUsage] = Field(
        default_factory=list, description="List of token usage records"
    )

    @field_validator("accumulated_cost")
    @classmethod
    def validate_accumulated_cost(cls, v: float) -> float:
        if v < 0:
            raise ValueError("Total cost cannot be negative.")
        return v

    @model_validator(mode="after")
    def initialize_accumulated_token_usage(self) -> "Metrics":
        if self.accumulated_token_usage is None:
            self.accumulated_token_usage = TokenUsage(
                model=self.model_name,
                prompt_tokens=0,
                completion_tokens=0,
                cache_read_tokens=0,
                cache_write_tokens=0,
                reasoning_tokens=0,
                context_window=0,
                response_id="",
            )
        return self

    def get_snapshot(self) -> MetricsSnapshot:
        """Get a snapshot of the current metrics without the detailed lists."""
        return MetricsSnapshot(
            model_name=self.model_name,
            accumulated_cost=self.accumulated_cost,
            max_budget_per_task=self.max_budget_per_task,
            accumulated_token_usage=copy.deepcopy(self.accumulated_token_usage)
            if self.accumulated_token_usage
            else None,
            cost_by_currency=dict(self.cost_by_currency),
        )

    def roll_up_into(self, target: "Metrics | None") -> None:
        """Also record into ``target`` whatever is recorded here from now on.

        What this ledger already holds is not copied over. ``None`` detaches.
        """
        if target is self:
            raise ValueError("Metrics cannot roll up into itself.")
        self._rollup = target

    @property
    def rolls_up_into(self) -> "Metrics | None":
        """The ledger that also records what this one does, if any."""
        try:
            return self._rollup
        except AttributeError:  # never attached: the slot is still empty
            return None

    def add_cost(
        self,
        value: float,
        *,
        model_name: str | None = None,
        source: str | None = None,
        currency: str = USD,
    ) -> None:
        if value < 0:
            raise ValueError("Added cost cannot be negative.")
        _add_amounts(self.cost_by_currency, {currency: value})
        self.accumulated_cost += value
        self.costs.append(
            Cost(
                cost=value,
                model=model_name or self.model_name,
                source=source,
            )
        )
        target = self.rolls_up_into
        if target is not None:
            target.add_cost(
                value, model_name=model_name, source=source, currency=currency
            )

    def add_response_latency(
        self, value: float, response_id: str, *, model_name: str | None = None
    ) -> None:
        self.response_latencies.append(
            ResponseLatency(
                latency=max(0.0, value),
                model=model_name or self.model_name,
                response_id=response_id,
            )
        )
        target = self.rolls_up_into
        if target is not None:
            target.add_response_latency(value, response_id, model_name=model_name)

    def add_token_usage(
        self,
        prompt_tokens: int,
        completion_tokens: int,
        cache_read_tokens: int,
        cache_write_tokens: int,
        context_window: int,
        response_id: str,
        reasoning_tokens: int = 0,
        *,
        model_name: str | None = None,
        attempt_id: str | None = None,
    ) -> None:
        """Add a single usage record."""
        # Token each turn for calculating context usage.
        per_turn_token = prompt_tokens + completion_tokens

        usage = TokenUsage(
            model=model_name or self.model_name,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            reasoning_tokens=reasoning_tokens,
            context_window=context_window,
            per_turn_token=per_turn_token,
            response_id=response_id,
            attempt_id=attempt_id,
        )
        self.token_usages.append(usage)

        # Update accumulated token usage using the __add__ operator
        new_usage = TokenUsage(
            model=self.model_name,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            reasoning_tokens=reasoning_tokens,
            context_window=context_window,
            per_turn_token=per_turn_token,
            response_id="",
        )
        if self.accumulated_token_usage is None:
            self.accumulated_token_usage = new_usage
        else:
            self.accumulated_token_usage = self.accumulated_token_usage + new_usage

        target = self.rolls_up_into
        if target is not None:
            target.add_token_usage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
                context_window=context_window,
                response_id=response_id,
                attempt_id=attempt_id,
                reasoning_tokens=reasoning_tokens,
                model_name=model_name,
            )

    def merge(self, other: "Metrics") -> None:
        """Merge 'other' metrics into this one."""
        target = self.rolls_up_into
        if target is not None:
            target.merge(other)

        _add_amounts(self.cost_by_currency, other.cost_by_currency)
        self.accumulated_cost += other.accumulated_cost

        # Keep the max_budget_per_task from other if it's set and this one isn't
        if self.max_budget_per_task is None and other.max_budget_per_task is not None:
            self.max_budget_per_task = other.max_budget_per_task

        self.costs += other.costs
        self.token_usages += other.token_usages
        self.response_latencies += other.response_latencies

        # Merge accumulated token usage using the __add__ operator
        if self.accumulated_token_usage is None:
            self.accumulated_token_usage = other.accumulated_token_usage
        elif other.accumulated_token_usage is not None:
            self.accumulated_token_usage = (
                self.accumulated_token_usage + other.accumulated_token_usage
            )

    def get(self) -> dict:
        """Return the metrics in a dictionary."""
        return {
            "accumulated_cost": self.accumulated_cost,
            "cost_by_currency": dict(self.cost_by_currency),
            "max_budget_per_task": self.max_budget_per_task,
            "accumulated_token_usage": self.accumulated_token_usage.model_dump()
            if self.accumulated_token_usage
            else None,
            "costs": [cost.model_dump() for cost in self.costs],
            "response_latencies": [
                latency.model_dump() for latency in self.response_latencies
            ],
            "token_usages": [usage.model_dump() for usage in self.token_usages],
        }

    def log(self) -> str:
        """Log the metrics."""
        metrics = self.get()
        logs = ""
        for key, value in metrics.items():
            logs += f"{key}: {value}\n"
        return logs

    def deep_copy(self) -> "Metrics":
        """Create a deep copy of the Metrics object."""
        return copy.deepcopy(self)

    def diff(self, baseline: "Metrics") -> "Metrics":
        """Calculate the difference between current metrics and a baseline.

        This is useful for tracking metrics for specific operations like delegates.

        Args:
            baseline: A metrics object representing the baseline state

        Returns:
            A new Metrics object containing only the differences since the baseline
        """
        result = Metrics(model_name=self.model_name)

        # Calculate cost difference
        result.accumulated_cost = self.accumulated_cost - baseline.accumulated_cost
        result.cost_by_currency = dict(self.cost_by_currency)
        _add_amounts(result.cost_by_currency, baseline.cost_by_currency, sign=-1.0)

        # Include only the costs appended after the baseline. The baseline is a
        # prefix of this history, so slice by position rather than filtering on
        # timestamps: a cost recorded in the same clock tick (or after a
        # backwards clock step) would be dropped while accumulated_cost counts
        # it, leaving the two disagreeing.
        result.costs = self.costs[len(baseline.costs) :]

        # Include only response latencies that were added after the baseline
        result.response_latencies = self.response_latencies[
            len(baseline.response_latencies) :
        ]

        # Include only token usages that were added after the baseline
        result.token_usages = self.token_usages[len(baseline.token_usages) :]

        # Calculate accumulated token usage difference
        base_usage = baseline.accumulated_token_usage
        current_usage = self.accumulated_token_usage

        if current_usage is not None and base_usage is not None:
            result.accumulated_token_usage = TokenUsage(
                model=self.model_name,
                prompt_tokens=current_usage.prompt_tokens - base_usage.prompt_tokens,
                completion_tokens=current_usage.completion_tokens
                - base_usage.completion_tokens,
                cache_read_tokens=current_usage.cache_read_tokens
                - base_usage.cache_read_tokens,
                cache_write_tokens=current_usage.cache_write_tokens
                - base_usage.cache_write_tokens,
                reasoning_tokens=current_usage.reasoning_tokens
                - base_usage.reasoning_tokens,
                context_window=current_usage.context_window,
                per_turn_token=0,
                response_id="",
            )
        elif current_usage is not None:
            result.accumulated_token_usage = current_usage
        else:
            result.accumulated_token_usage = None

        return result

    def __repr__(self) -> str:
        return f"Metrics({self.get()}"
