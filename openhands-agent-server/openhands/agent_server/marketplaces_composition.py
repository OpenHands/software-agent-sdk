"""Combine marketplace registrations from the instance, org and personal scopes.

Marketplaces combine additively with precedence ``Instance < Org < Personal``.
Identity is the marketplace **name**, the key used by ``plugin@marketplace``
resolution. Narrower scopes cannot override broader ones:

- An org entry may replace an instance entry of the same name (for example to
  turn off ``auto_load``); a new org name is added.
- A personal entry whose name already exists at the instance or org scope is
  dropped, because users can only add. A new personal name is added.

Moved from OpenHands Enterprise (``app_server/settings/marketplace_composition``)
so every host follows the same rule. It lives in the agent server rather than
the SDK because scopes are a hosting policy: an agent built directly on the SDK
registers its marketplaces itself.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import ValidationError

from openhands.sdk.logger import get_logger
from openhands.sdk.marketplace.registration import MarketplaceRegistration


logger = get_logger(__name__)

MarketplaceScope = Literal["instance", "org", "personal"]

RawMarketplace = Mapping[str, Any] | MarketplaceRegistration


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


def duplicate_marketplace_names(
    marketplaces: Sequence[RawMarketplace] | None,
    reserved_names: Iterable[str] = (),
) -> list[str]:
    """Names repeated within ``marketplaces`` or already in ``reserved_names``.

    For a personal write, ``reserved_names`` are the instance and org names the
    user cannot shadow. Returned in first-seen order.
    """
    reserved: set[str] = {
        name.strip() for name in reserved_names if name and name.strip()
    }
    seen: set[str] = set()
    conflicts: list[str] = []
    for marketplace in marketplaces or []:
        name = _name_of(marketplace)
        if not name:
            continue
        if (name in reserved or name in seen) and name not in conflicts:
            conflicts.append(name)
        seen.add(name)
    return conflicts


def compose_marketplaces(
    instance_marketplaces: Sequence[RawMarketplace] | None,
    org_marketplaces: Sequence[RawMarketplace] | None,
    personal_marketplaces: Sequence[RawMarketplace] | None,
) -> list[ScopedMarketplace]:
    """Combine the three scopes, keyed on ``name``.

    Invalid entries are logged and skipped. Order is instance entries, then org
    additions, then personal additions; an org override keeps the position of
    the instance entry it replaces.
    """
    inherited: dict[str, ScopedMarketplace] = {}
    for raw in instance_marketplaces or []:
        registration = _coerce(raw)
        if registration is not None:
            inherited[registration.name] = ScopedMarketplace(registration, "instance")
    for raw in org_marketplaces or []:
        registration = _coerce(raw)
        if registration is not None:
            inherited[registration.name] = ScopedMarketplace(registration, "org")

    personal: dict[str, ScopedMarketplace] = {}
    for raw in personal_marketplaces or []:
        registration = _coerce(raw)
        if registration is None:
            continue
        if registration.name in inherited:
            logger.debug(
                "Personal marketplace '%s' shadows an inherited one; ignoring it",
                registration.name,
            )
            continue
        personal[registration.name] = ScopedMarketplace(registration, "personal")

    return [*inherited.values(), *personal.values()]


def _name_of(marketplace: RawMarketplace) -> str:
    if isinstance(marketplace, MarketplaceRegistration):
        name = marketplace.name
    else:
        name = marketplace.get("name")
    return name.strip() if isinstance(name, str) else ""


def _coerce(raw: RawMarketplace) -> MarketplaceRegistration | None:
    if isinstance(raw, MarketplaceRegistration):
        return raw
    try:
        return MarketplaceRegistration.model_validate(raw)
    except ValidationError as error:
        logger.warning("Skipping invalid marketplace entry: %s", error)
        return None
