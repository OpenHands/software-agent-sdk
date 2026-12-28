"""OpenHands Workspace - Docker and container-based workspace implementations."""

from typing import TYPE_CHECKING

from openhands.sdk.workspace import PlatformType, TargetType

from .agent_sandbox import AgentSandboxWorkspace
from .apptainer import ApptainerWorkspace
from .cloud import (
    CloneResult,
    GitProvider,
    OpenHandsCloudWorkspace,
    RepoMapping,
    RepoSource,
)
from .docker import DockerWorkspace
from .remote_api import APIRemoteWorkspace


if TYPE_CHECKING:
    from .amber import AmberWorkspace
    from .docker import DockerDevWorkspace

__all__ = [
    "APIRemoteWorkspace",
    "AgentSandboxWorkspace",
    "AmberWorkspace",
    "ApptainerWorkspace",
    "CloneResult",
    "DockerDevWorkspace",
    "DockerWorkspace",
    "GitProvider",
    "OpenHandsCloudWorkspace",
    "PlatformType",
    "RepoMapping",
    "RepoSource",
    "TargetType",
]


def __getattr__(name: str):
    """Load optional workspace implementations on demand."""
    if name == "AmberWorkspace":
        from .amber import AmberWorkspace

        return AmberWorkspace
    if name == "DockerDevWorkspace":
        from .docker import DockerDevWorkspace

        return DockerDevWorkspace
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
