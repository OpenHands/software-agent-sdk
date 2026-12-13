"""Conversation-scoped Git author and committer identity."""

from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator


IdentityValue = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, pattern=r"^[^\x00]+$")
]


class GitIdentity(BaseModel):
    """Git identity supplied for one conversation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: IdentityValue | None = None
    email: IdentityValue | None = None

    @model_validator(mode="after")
    def _require_identity(self) -> Self:
        if self.name is None and self.email is None:
            raise ValueError("Git identity requires a name or an email")
        return self

    def as_env(self) -> dict[str, str]:
        return {
            f"GIT_{role}_{field}": value
            for role in ("AUTHOR", "COMMITTER")
            for field, value in (("NAME", self.name), ("EMAIL", self.email))
            if value is not None
        }
