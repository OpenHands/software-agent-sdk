"""Tests for combining instance and personal marketplaces."""

import pytest

from openhands.agent_server.marketplaces_composition import (
    compose_marketplaces,
    derive_marketplace_name,
)
from openhands.sdk.marketplace import MarketplaceRegistration


def _reg(name: str, owner: str = "acme") -> MarketplaceRegistration:
    return MarketplaceRegistration(name=name, source=f"github:{owner}/{name}")


@pytest.mark.parametrize(
    ("instance", "personal", "expected"),
    [
        pytest.param(
            [_reg("a"), _reg("b")],
            [_reg("c", "me")],
            [
                ("a", "instance", "github:acme/a"),
                ("b", "instance", "github:acme/b"),
                ("c", "personal", "github:me/c"),
            ],
            id="personal-names-are-added-after-instance-ones",
        ),
        pytest.param(
            [_reg("a")],
            [_reg("a", "me"), _reg("b", "me")],
            [("a", "instance", "github:acme/a"), ("b", "personal", "github:me/b")],
            id="personal-never-shadows-instance",
        ),
        pytest.param(
            [_reg("a"), _reg("b"), _reg("a", "later")],
            [_reg("p", "first"), _reg("p", "second")],
            [
                ("a", "instance", "github:later/a"),
                ("b", "instance", "github:acme/b"),
                ("p", "personal", "github:second/p"),
            ],
            id="a-repeated-name-within-a-scope-keeps-the-last-in-place",
        ),
        pytest.param([], [], [], id="nothing"),
    ],
)
def test_compose_marketplaces(instance, personal, expected) -> None:
    composed = compose_marketplaces(instance, personal)

    assert [(m.name, m.scope, m.registration.source) for m in composed] == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("github:acme/skills", "skills"),
        ("github:acme/skills/", "skills"),
        ("https://example.com/acme/tools.git", "tools"),
        ("git@example.com:acme/tools.git", "tools"),
        ("/srv/marketplaces/local", "local"),
        ("  local  ", "local"),
        ("plain", "plain"),
    ],
)
def test_derive_marketplace_name(source, expected) -> None:
    assert derive_marketplace_name(source) == expected
