"""Epic poem demo endpoint.

Returns the poem name used by the ``/epic-poem`` slash command. The value
is sourced from the ``EPIC_POEM_NAME`` environment variable (default
``"The OpenHands Epic"``) so a preview deployment can override it.

This is the agent-server leg of the ``/epic-poem`` cross-repo demo used to
exercise the ``verify-this`` preview-verification automation with a
multi-PR, multi-repo bundle.
"""

import os

from fastapi import APIRouter
from pydantic import BaseModel

epic_poem_router = APIRouter(prefix="/epic-poem", tags=["Epic poem"])

DEFAULT_EPIC_POEM_NAME = "The OpenHands Epic"


class EpicPoemName(BaseModel):
    name: str


@epic_poem_router.get("/name", response_model=EpicPoemName)
async def get_epic_poem_name() -> EpicPoemName:
    """Return the poem's title."""
    name = os.environ.get("EPIC_POEM_NAME", DEFAULT_EPIC_POEM_NAME).strip()
    if not name:
        name = DEFAULT_EPIC_POEM_NAME
    return EpicPoemName(name=name)
