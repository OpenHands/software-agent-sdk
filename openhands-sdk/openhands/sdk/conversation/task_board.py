"""Wire contract for the shared task board of a conversation tree."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


TaskId = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)
]
Label = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)
]
CommitId = Annotated[str, Field(pattern=r"^[0-9a-fA-F]{7,64}$")]


class _BoardModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TaskBlocker(_BoardModel):
    reason: str = Field(min_length=1, max_length=2048, pattern=r"\S")
    by: Label = Field(description="Roster role blocking progress")


class _TaskSpec(_BoardModel):
    id: TaskId
    title: Label
    depends_on: list[TaskId] = Field(default_factory=list, max_length=128)
    parallel_group: Label | None = None


class BoardTask(_TaskSpec):
    version: int = Field(ge=1)
    status: Literal["todo", "in_progress", "blocked", "done"]
    owner: UUID | None
    role: Label | None
    blocked: TaskBlocker | None
    commit: CommitId | None

    @model_validator(mode="after")
    def validate_state(self) -> Self:
        assigned = self.status != "todo"
        if (self.owner is not None) != assigned or (self.role is not None) != assigned:
            raise ValueError("An assigned task needs both a conversation ID and a role")
        if (self.blocked is not None) != (self.status == "blocked"):
            raise ValueError("Only blocked tasks carry a blocker")
        if (self.commit is not None) != (self.status == "done"):
            raise ValueError("Only completed tasks carry a commit")
        return self


class TaskBoard(_BoardModel):
    root_id: UUID
    tasks: list[BoardTask]

    @model_validator(mode="after")
    def validate_graph(self) -> Self:
        # The server appends tasks in creation order. Reject corrupt snapshots
        # before converting to a dict, which would silently drop duplicate IDs.
        seen: set[str] = set()
        for task in self.tasks:
            if task.id in seen or not seen.issuperset(task.depends_on):
                raise ValueError("Invalid task ID or dependency order")
            seen.add(task.id)
        return self


class CreateTask(_TaskSpec):
    op: Literal["create"]


class _VersionedChange(_BoardModel):
    id: TaskId
    version: int = Field(
        ge=1, strict=True, description="Version returned by the last read"
    )


class ClaimTask(_VersionedChange):
    op: Literal["claim"]
    role: Label


class BlockTask(_VersionedChange):
    op: Literal["block"]
    blocked: TaskBlocker


class ResumeTask(_VersionedChange):
    op: Literal["resume"]


class ReleaseTask(_VersionedChange):
    op: Literal["release"]


class CompleteTask(_VersionedChange):
    op: Literal["complete"]
    commit: CommitId


BoardChange = Annotated[
    CreateTask | ClaimTask | BlockTask | ResumeTask | ReleaseTask | CompleteTask,
    Field(discriminator="op"),
]


class BoardChangeResult(_BoardModel):
    """A failed compare-and-set is an ordinary result with the current task."""

    applied: bool
    task: BoardTask
    conflict: (
        Literal[
            "already_exists",
            "stale",
            "not_claimable",
            "dependencies",
            "not_owner",
            "invalid_status",
        ]
        | None
    )
