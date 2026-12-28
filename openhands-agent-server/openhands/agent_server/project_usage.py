"""What a project has cost: the LLM usage of its conversations, summed.

Each conversation keeps its own usage in its saved state
(``ConversationState.stats``). The conversation service already composes that
state into ``ConversationInfo`` for the conversation list, and caches it until
``base_state.json`` changes, so a project's usage is a sum over its members
read from there: no event log is read, and no running step is waited on.

Membership is the ``project`` tag. Resolved and archived members keep it, so
they keep counting; a conversation removed from the project stops counting.
"""

from collections.abc import Iterable
from uuid import UUID

from pydantic import BaseModel, Field

from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.models import ConversationInfo
from openhands.sdk.conversation.types import PROJECT_TAG_KEY
from openhands.sdk.llm.utils.metrics import Metrics, TokenUsage
from openhands.sdk.utils.datetime import OpenHandsUUID


class ProjectSpend(BaseModel):
    """Usage summed over some ledgers, never adding up different currencies."""

    model_name: str | None = Field(
        default=None, description="The model, on a per-model entry."
    )
    cost: float | None = Field(
        default=None,
        description=(
            "The cost, when it is in a single currency (`currency`); `null` when "
            "it mixes currencies: read `cost_by_currency` then."
        ),
    )
    currency: str | None = Field(
        default=None, description="ISO 4217 code of `cost`; `null` with `cost`."
    )
    cost_by_currency: dict[str, float] = Field(
        default_factory=dict, description="The cost per ISO 4217 currency code."
    )
    priced: bool = Field(
        default=True,
        description=(
            "`false` when some of the tokens came with no cost (a model without "
            "a known price): the cost leaves them out."
        ),
    )
    accumulated_token_usage: TokenUsage | None = None


class ProjectConversationUsage(BaseModel):
    conversation_id: OpenHandsUUID
    title: str | None = None
    coordinator: bool = Field(
        default=False, description="Whether this is the project's coordinator."
    )
    usage: ProjectSpend | None = Field(
        default=None,
        description=(
            "The conversation's own usage, all its models together. `null` when "
            "its saved state can't be read."
        ),
    )


class ProjectUsage(BaseModel):
    project_id: OpenHandsUUID
    total: ProjectSpend = Field(description="Every member conversation's usage.")
    complete: bool = Field(
        description=(
            "Whether every member's usage could be read. When `false`, `total` "
            "leaves out the conversations whose `usage` is `null`."
        )
    )
    models: list[ProjectSpend] = Field(
        default_factory=list,
        description="The total by model, costliest first; unused models left out.",
    )
    conversations: list[ProjectConversationUsage] = Field(
        default_factory=list,
        description="The coordinator first, then the others, costliest first.",
    )


def _has_tokens(tokens: TokenUsage | None) -> bool:
    return tokens is not None and any(
        (
            tokens.prompt_tokens,
            tokens.completion_tokens,
            tokens.cache_read_tokens,
            tokens.cache_write_tokens,
            tokens.reasoning_tokens,
        )
    )


def _unpriced(metrics: Metrics) -> bool:
    return metrics.accumulated_cost == 0 and _has_tokens(
        metrics.accumulated_token_usage
    )


class _Tally:
    """Ledgers added up with what a sum alone would lose: whether all of them
    were priced. ``Metrics.merge`` keeps each currency apart."""

    def __init__(self, model_name: str | None = None) -> None:
        self.model_name = model_name
        self.metrics = Metrics()
        self.priced = True

    def add(self, metrics: Metrics) -> None:
        self.metrics.merge(metrics)
        self.priced = self.priced and not _unpriced(metrics)

    @property
    def amount(self) -> float:
        """For ordering only: the amounts with no regard to their units."""
        return sum(self.metrics.cost_by_currency.values())

    @property
    def used(self) -> bool:
        return self.amount > 0 or _has_tokens(self.metrics.accumulated_token_usage)

    def spend(self) -> ProjectSpend:
        by_currency = self.metrics.cost_by_currency
        currency = self.metrics.currency
        return ProjectSpend(
            model_name=self.model_name,
            cost=sum(by_currency.values()) if currency is not None else None,
            currency=currency,
            cost_by_currency=dict(sorted(by_currency.items())),
            priced=self.priced,
            accumulated_token_usage=self.metrics.accumulated_token_usage,
        )


def sum_project_usage(
    project_id: UUID,
    coordinator_id: UUID | None,
    members: Iterable[tuple[UUID, str | None, ConversationInfo | None]],
) -> ProjectUsage:
    """Sum the members' usage: ``(id, title, info)`` each, ``info`` ``None``
    when the conversation's state can't be read."""
    total = _Tally()
    by_model: dict[str, _Tally] = {}
    rows: list[tuple[ProjectConversationUsage, float]] = []
    for conversation_id, title, info in members:
        own: _Tally | None = None
        if info is not None:
            own = _Tally()
            for metrics in info.stats.usage_to_metrics.values():
                own.add(metrics)
                total.add(metrics)
                name = metrics.model_name
                by_model.setdefault(name, _Tally(name)).add(metrics)
        row = ProjectConversationUsage(
            conversation_id=conversation_id,
            title=title,
            coordinator=conversation_id == coordinator_id,
            usage=own.spend() if own is not None else None,
        )
        rows.append((row, own.amount if own is not None else 0.0))
    models = sorted(
        (m for m in by_model.values() if m.used), key=lambda m: m.amount, reverse=True
    )
    if len(models) == 1:
        total.model_name = models[0].model_name
    # ``sorted`` is stable: the coordinator leads, the rest go costliest first.
    rows.sort(key=lambda entry: (not entry[0].coordinator, -entry[1]))
    return ProjectUsage(
        project_id=project_id,
        total=total.spend(),
        complete=all(row.usage is not None for row, _ in rows),
        models=[m.spend() for m in models],
        conversations=[row for row, _ in rows],
    )


async def project_usage(
    service: ConversationService, project_id: UUID, coordinator_id: UUID | None
) -> ProjectUsage:
    members = [
        stored
        for stored, _ in await service.list_tagged_conversations(
            PROJECT_TAG_KEY, project_id.hex
        )
    ]
    infos = await service.batch_get_conversations([stored.id for stored in members])
    return sum_project_usage(
        project_id,
        coordinator_id,
        [
            (stored.id, stored.title, info)
            for stored, info in zip(members, infos, strict=True)
        ],
    )
