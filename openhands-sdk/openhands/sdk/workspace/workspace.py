from pathlib import Path
from typing import Self, overload

from openhands.sdk.logger import get_logger
from openhands.sdk.workspace.base import BaseWorkspace
from openhands.sdk.workspace.local import LocalWorkspace
from openhands.sdk.workspace.remote.base import RemoteWorkspace
from openhands.sdk.workspace.remote.credentials import AuthScheme, CredentialProvider


logger = get_logger(__name__)


class Workspace:
    """Factory entrypoint that returns a LocalWorkspace or RemoteWorkspace.

    Usage:
        - Workspace(working_dir=...) -> LocalWorkspace
        - Workspace(working_dir=..., host="http://...") -> RemoteWorkspace
    """

    @overload
    def __new__(
        cls: type[Self],
        *,
        working_dir: str | Path = "workspace/project",
    ) -> LocalWorkspace: ...

    @overload
    def __new__(
        cls: type[Self],
        *,
        host: str,
        working_dir: str | Path = "workspace/project",
        api_key: str | None = None,
        api_key_provider: CredentialProvider | None = None,
        auth_scheme: AuthScheme = "session_api_key",
    ) -> RemoteWorkspace: ...

    def __new__(
        cls: type[Self],
        *,
        host: str | None = None,
        working_dir: str | Path = "workspace/project",
        api_key: str | None = None,
        api_key_provider: CredentialProvider | None = None,
        auth_scheme: AuthScheme = "session_api_key",
    ) -> BaseWorkspace:
        if host:
            return RemoteWorkspace(
                working_dir=working_dir,
                host=host,
                api_key=api_key,
                api_key_provider=api_key_provider,
                auth_scheme=auth_scheme,
            )
        return LocalWorkspace(working_dir=working_dir)
