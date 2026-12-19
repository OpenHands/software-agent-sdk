"""Combine the marketplaces the instance sets with the ones a user adds.

Identity is the marketplace **name**, the key ``plugin@marketplace``
resolution uses. Users can only add: a personal marketplace whose name an
instance one already takes is dropped.

It lives in the agent server rather than the SDK because scopes are a hosting
policy: an agent built directly on the SDK registers its marketplaces itself.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from openhands.sdk.marketplace.registration import MarketplaceRegistration


MarketplaceScope = Literal["instance", "personal"]


@dataclass(frozen=True, slots=True)
class ScopedMarketplace:
    """A registration and the scope it came from."""

    registration: MarketplaceRegistration
    scope: MarketplaceScope

    @property
    def name(self) -> str:
        return self.registration.name


def derive_marketplace_name(source: str) -> str:
    """Best-effort marketplace name from a source string.

    ``github:owner/repo`` and ``https://host/owner/repo.git`` give ``repo``.
    A source without a separator is returned unchanged.
    """
    source = source.strip()
    if ":" in source:
        source = source.split(":", 1)[-1]
    if "/" in source:
        source = source.rstrip("/").split("/")[-1]
    return source.removesuffix(".git")


def compose_marketplaces(
    instance: Sequence[MarketplaceRegistration],
    personal: Sequence[MarketplaceRegistration],
) -> list[ScopedMarketplace]:
    """One marketplace per name, instance ones first.

    A name repeated within a scope keeps its last entry, at the position of its
    first; a personal name that an instance marketplace takes is dropped.
    """
    inherited = {m.name: ScopedMarketplace(m, "instance") for m in instance}
    added = {m.name: m for m in personal if m.name not in inherited}
    return [
        *inherited.values(),
        *(ScopedMarketplace(m, "personal") for m in added.values()),
    ]
