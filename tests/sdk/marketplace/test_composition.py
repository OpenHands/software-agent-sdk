"""Tests for combining marketplace registrations across scopes."""

from openhands.sdk.marketplace import (
    MarketplaceRegistration,
    compose_marketplaces,
    derive_marketplace_name,
    duplicate_marketplace_names,
)


def _names_and_scopes(composed):
    return [(item.name, item.scope) for item in composed]


def test_org_overrides_instance_entry_in_place() -> None:
    composed = compose_marketplaces(
        [
            {"name": "public", "source": "github:acme/public", "auto_load": True},
            {"name": "tools", "source": "github:acme/tools"},
        ],
        [
            {"name": "public", "source": "github:acme/public", "auto_load": False},
            {"name": "internal", "source": "github:acme/internal"},
        ],
        None,
    )

    assert _names_and_scopes(composed) == [
        ("public", "org"),
        ("tools", "instance"),
        ("internal", "org"),
    ]
    assert composed[0].registration.auto_load is False


def test_personal_entries_only_add_names() -> None:
    composed = compose_marketplaces(
        [{"name": "public", "source": "github:acme/public"}],
        [{"name": "internal", "source": "github:acme/internal"}],
        [
            {"name": "internal", "source": "github:me/fake-internal"},
            MarketplaceRegistration(name="mine", source="github:me/skills"),
        ],
    )

    assert _names_and_scopes(composed) == [
        ("public", "instance"),
        ("internal", "org"),
        ("mine", "personal"),
    ]
    assert composed[1].registration.source == "github:acme/internal"


def test_invalid_entries_are_skipped() -> None:
    composed = compose_marketplaces(
        [{"name": "ok", "source": "github:acme/ok"}, {"name": "no-source"}],
        None,
        [{"name": "bad-path", "source": "github:me/x", "repo_path": "../up"}],
    )

    assert _names_and_scopes(composed) == [("ok", "instance")]


def test_duplicate_marketplace_names_reports_repeats_and_reserved() -> None:
    assert duplicate_marketplace_names(
        [
            {"name": "a", "source": "x"},
            {"name": "b", "source": "x"},
            {"name": "a", "source": "y"},
            MarketplaceRegistration(name="public", source="z"),
        ],
        reserved_names=["public"],
    ) == ["a", "public"]


def test_derive_marketplace_name() -> None:
    assert derive_marketplace_name("github:acme/skills") == "skills"
    assert derive_marketplace_name("https://example.com/acme/tools.git") == "tools"
    assert derive_marketplace_name("local") == "local"
