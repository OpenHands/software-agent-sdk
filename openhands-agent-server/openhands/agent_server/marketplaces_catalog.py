"""How the OpenHands kinds a marketplace can list become catalog entries.

A repository declares where each kind's JSON files are, in its manifest's
``catalogs`` (``OpenHands/extensions`` declares ``mcp``, ``app`` and
``automation``). The SDK's generic
:func:`openhands.sdk.marketplace.catalog.read_catalog` finds the files; the
readers here turn one JSON object into an entry.
"""

from collections.abc import Mapping
from typing import Any, Final, Literal

from openhands.sdk.marketplace.catalog import (
    CatalogContext,
    CatalogEntry,
    CatalogKindReader,
)


CatalogKind = Literal["skill", "plugin", "mcp", "app", "automation"]


def _mcp(item: dict[str, Any], context: CatalogContext) -> CatalogEntry:
    name = _id(item)
    return CatalogEntry(
        kind=context.kind,
        name=name,
        marketplace=context.marketplace,
        title=_text(item.get("name")) or name,
        description=_text(item.get("description")),
        tags=_unique(
            [*_strings(item.get("categories")), *_strings(item.get("keywords"))]
        ),
        # Only a stdio server runs a command on the host.
        runs_code=any(
            _dict(_dict(option).get("transport")).get("kind") == "stdio"
            for option in _list(item.get("connectionOptions"))
        ),
        manifest=item,
    )


def _app(item: dict[str, Any], context: CatalogContext) -> CatalogEntry:
    name = _id(item)
    source = _text(item.get("source"))
    if source is None:
        raise ValueError("Missing 'source'")
    install_source = context.install_source(source)
    if install_source is None:
        raise ValueError(f"Source '{source}' is outside the repo")
    return CatalogEntry(
        kind=context.kind,
        name=name,
        marketplace=context.marketplace,
        title=_text(item.get("name")) or name,
        description=_text(item.get("description")),
        tags=["beta"] if item.get("beta") is True else [],
        runs_code=True,  # an App is a bundle the Canvas loads
        install_source=install_source,
        manifest=item,
    )


def _automation(item: dict[str, Any], context: CatalogContext) -> CatalogEntry:
    name = _id(item)
    requires = _dict(item.get("requires"))
    return CatalogEntry(
        kind=context.kind,
        name=name,
        marketplace=context.marketplace,
        title=_text(item.get("name")) or name,
        description=_text(item.get("description")),
        tags=_strings([item.get("category")]),
        # Templates ship bundle files that the automation service runs, packed
        # from the repository the template comes from.
        runs_code=True,
        requires=_unique(
            [
                *_dict(requires.get("integrations")),
                *_strings(requires.get("builtInIntegrations")),
            ]
        ),
        manifest=item,
    )


CATALOG_READERS: Final[Mapping[str, CatalogKindReader]] = {
    "mcp": _mcp,
    "app": _app,
    "automation": _automation,
}


def _id(item: dict[str, Any]) -> str:
    value = _text(item.get("id"))
    if value is None:
        raise ValueError("Missing 'id'")
    return value


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _strings(value: object) -> list[str]:
    return [item for item in _list(value) if isinstance(item, str) and item]


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))
