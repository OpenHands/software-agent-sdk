"""Tests for combining marketplace registrations across scopes."""

import pytest

from openhands.agent_server.marketplaces_composition import (
    compose_marketplaces,
    derive_marketplace_name,
    duplicate_marketplace_names,
)
from openhands.sdk.marketplace import MarketplaceRegistration


def _reg(name: str, owner: str = "acme", **extra) -> dict:
    return {"name": name, "source": f"github:{owner}/{name}", **extra}


def _summary(composed) -> list[tuple[str, str, str]]:
    return [(m.name, m.scope, m.registration.source) for m in composed]


@pytest.mark.parametrize(
    ("instance", "org", "personal", "expected"),
    [
        pytest.param(
            [_reg("a"), _reg("b")],
            [_reg("a", "org")],
            [],
            [("a", "org", "github:org/a"), ("b", "instance", "github:acme/b")],
            id="org-replaces-instance-in-place",
        ),
        pytest.param(
            [_reg("a")],
            [_reg("c", "org")],
            [_reg("d", "me")],
            [
                ("a", "instance", "github:acme/a"),
                ("c", "org", "github:org/c"),
                ("d", "personal", "github:me/d"),
            ],
            id="new-names-are-added-in-scope-order",
        ),
        pytest.param(
            [_reg("a")],
            [_reg("b", "org")],
            [_reg("a", "me"), _reg("b", "me")],
            [("a", "instance", "github:acme/a"), ("b", "org", "github:org/b")],
            id="personal-never-shadows-instance-or-org",
        ),
        pytest.param(
            [_reg("a"), _reg("a", "later")],
            [],
            [_reg("p", "first"), _reg("p", "second")],
            [("a", "instance", "github:later/a"), ("p", "personal", "github:second/p")],
            id="a-repeated-name-within-a-scope-keeps-the-last",
        ),
        pytest.param(
            None,
            None,
            None,
            [],
            id="no-scopes",
        ),
        pytest.param(
            [MarketplaceRegistration(name="model", source="github:acme/model")],
            [],
            [],
            [("model", "instance", "github:acme/model")],
            id="registration-models-are-accepted",
        ),
    ],
)
def test_compose_marketplaces(instance, org, personal, expected) -> None:
    assert _summary(compose_marketplaces(instance, org, personal)) == expected


@pytest.mark.parametrize(
    "invalid",
    [
        {"name": "no-source"},
        {"source": "github:acme/no-name"},
        {"name": "abs", "source": "github:acme/x", "repo_path": "/etc"},
        {"name": "up", "source": "github:acme/x", "repo_path": "../up"},
        {"name": "back", "source": "github:acme/x", "repo_path": "a\\b"},
        {"name": "empty", "source": "github:acme/x", "repo_path": ""},
    ],
)
@pytest.mark.parametrize("scope", ["instance", "org", "personal"])
def test_invalid_entries_are_skipped_in_every_scope(invalid, scope) -> None:
    lists = {"instance": [_reg("ok")], "org": [], "personal": []}
    lists[scope] = [*lists[scope], invalid]

    composed = compose_marketplaces(lists["instance"], lists["org"], lists["personal"])

    assert _summary(composed) == [("ok", "instance", "github:acme/ok")]


@pytest.mark.parametrize(
    ("marketplaces", "reserved", "expected"),
    [
        ([_reg("a"), _reg("b")], [], []),
        ([_reg("a"), _reg("a"), _reg("a")], [], ["a"]),
        ([_reg("a"), _reg("b"), _reg("a")], ["b"], ["b", "a"]),
        # Names are compared exactly, as compose_marketplaces keys them.
        ([_reg(" a ")], ["a"], []),
        ([{"name": ""}, {}], [""], []),
        ([MarketplaceRegistration(name="x", source="s")], ["x"], ["x"]),
        (None, ["x"], []),
    ],
)
def test_duplicate_marketplace_names(marketplaces, reserved, expected) -> None:
    assert duplicate_marketplace_names(marketplaces, reserved) == expected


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
