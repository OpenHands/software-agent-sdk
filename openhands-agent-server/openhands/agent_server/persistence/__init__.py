"""Persistence module for settings and secrets storage.

Note: API request/response models (SecretCreateRequest, SecretItemResponse,
SecretsListResponse, SettingsResponse, SettingsUpdateRequest) are defined
in the SDK to enable sharing between SDK clients and agent-server.
See: openhands.sdk.settings.api_models
"""

from openhands.agent_server.persistence.async_store import run_store
from openhands.agent_server.persistence.models import (
    PERSISTED_SETTINGS_SCHEMA_VERSION,
    PROJECTS_SCHEMA_VERSION,
    SECRET_NAME_PATTERN,
    WORKSPACES_SCHEMA_VERSION,
    CustomSecret,
    IntelligentUISettings,
    MarketplaceSourceSettings,
    PersistedProjects,
    PersistedSettings,
    PersistedWorkspaces,
    ProjectItem,
    Secrets,
    SettingsUpdatePayload,
    WorkspaceItem,
    WorkspaceParentItem,
)
from openhands.agent_server.persistence.store import (
    FileProjectsStore,
    FileSecretsStore,
    FileSettingsStore,
    FileWorkspacesStore,
    SecretsStore,
    ServerStores,
    SettingsFileUnreadableError,
    SettingsStore,
    WorkspacesStore,
    reencrypt_stale_stores,
)
from openhands.sdk.llm.provider_connection_store import (
    PersistedProviderConnections,
    ProviderConnection,
    ProviderConnectionStore,
)


__all__ = [
    # Constants
    "PERSISTED_SETTINGS_SCHEMA_VERSION",
    "PROJECTS_SCHEMA_VERSION",
    "SECRET_NAME_PATTERN",
    "WORKSPACES_SCHEMA_VERSION",
    # Models
    "CustomSecret",
    "PersistedProjects",
    "PersistedProviderConnections",
    "MarketplaceSourceSettings",
    "IntelligentUISettings",
    "PersistedSettings",
    "PersistedWorkspaces",
    "ProjectItem",
    "ProviderConnection",
    "Secrets",
    "SettingsUpdatePayload",
    "WorkspaceItem",
    "WorkspaceParentItem",
    # Async access
    "run_store",
    # Stores
    "FileProjectsStore",
    "FileSecretsStore",
    "FileSettingsStore",
    "FileWorkspacesStore",
    "ProviderConnectionStore",
    "SecretsStore",
    "ServerStores",
    "SettingsFileUnreadableError",
    "SettingsStore",
    "WorkspacesStore",
    "reencrypt_stale_stores",
]
