from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from openhands.agent_server.persistence.trajectory_archive import (
    ArchiveGap,
    ObjectStore,
)
from openhands.sdk.observability.trajectory_journal import encode


LIFECYCLE_OBJECT = "lifecycle/conversation_deleted.json"
type LifecycleStatus = Literal["present", "absent", "unchecked"]


class ConversationDeleted(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_name: Literal["openhands.trajectory.lifecycle.v1"] = Field(alias="schema")
    code: Literal["lifecycle:conversation_deleted"]
    conversation_id: Annotated[
        str, StringConstraints(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    ]
    deleted_at: Annotated[
        str,
        StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$"),
    ]

    @field_validator("deleted_at")
    @classmethod
    def _checked_timestamp(cls, value: str) -> str:
        datetime.fromisoformat(value)
        return value


@dataclass(frozen=True)
class LifecycleSource:
    store: ObjectStore
    conversation_id: str


@dataclass(frozen=True)
class LifecycleSnapshot:
    status: LifecycleStatus
    marker: bytes | None = None
    revision: str | None = None


def read_lifecycle(
    conversation_id: str,
    source: LifecycleSource | None,
    marker: bytes | None,
) -> LifecycleSnapshot:
    if source is not None and UUID(source.conversation_id) != UUID(conversation_id):
        raise ArchiveGap("Lifecycle source belongs to another conversation")
    head = source.store.head(LIFECYCLE_OBJECT) if source is not None else None
    if source is not None:
        current = head.data if head is not None else None
        if marker is not None and marker != current:
            raise ArchiveGap("Supplied lifecycle marker differs from archive")
        marker = current
    if marker is None:
        return LifecycleSnapshot("absent" if source is not None else "unchecked")
    deleted = ConversationDeleted.model_validate_json(marker)
    if marker != encode(deleted.model_dump(by_alias=True)):
        raise ArchiveGap("Expected canonical lifecycle marker bytes")
    if UUID(deleted.conversation_id) != UUID(conversation_id):
        raise ArchiveGap("Lifecycle marker belongs to another conversation")
    return LifecycleSnapshot("present", marker, head.revision if head else None)
