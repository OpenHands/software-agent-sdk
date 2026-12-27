"""Routes for user-facing experimental features (see :mod:`.experimental_features`)."""

from fastapi import APIRouter, Depends

from openhands.agent_server.access import reads
from openhands.agent_server.dependencies import get_settings_store
from openhands.agent_server.errors import error_responses
from openhands.agent_server.experimental_features import (
    ExperimentalFeature,
    ExperimentalFeatureUpdate,
    experimental_feature_flags,
    find_experimental_feature,
    is_enabled,
)
from openhands.agent_server.persistence import (
    FileSettingsStore,
    PersistedSettings,
    run_store,
)
from openhands.sdk.errors import Conflict, NotFound


experimental_features_router = APIRouter(
    prefix="/settings/experimental", tags=["Settings"]
)


@experimental_features_router.get("", response_model=list[ExperimentalFeature])
@reads
async def list_experimental_features(
    store: FileSettingsStore = Depends(get_settings_store),
) -> list[ExperimentalFeature]:
    """List the features the user can turn on or off, and whether each is on."""
    settings = await run_store(store.load) or PersistedSettings()
    return experimental_feature_flags(settings.experimental_features)


@experimental_features_router.patch(
    "/{key}",
    response_model=ExperimentalFeature,
    responses=error_responses(
        {
            NotFound: "There is no feature with this key",
            Conflict: "The settings file cannot be read",
        }
    ),
)
def update_experimental_feature(
    key: str,
    payload: ExperimentalFeatureUpdate,
    store: FileSettingsStore = Depends(get_settings_store),
) -> ExperimentalFeature:
    """Turn a feature on or off."""
    feature = find_experimental_feature(key)
    if feature is None:
        raise NotFound(f"Unknown experimental feature: {key}")

    def apply(settings: PersistedSettings) -> PersistedSettings:
        settings.experimental_features = {
            **settings.experimental_features,
            key: payload.enabled,
        }
        return settings

    try:
        settings = store.update(apply)
    except RuntimeError:
        raise Conflict("Settings file is corrupted or encrypted with a different key")
    return ExperimentalFeature(
        key=feature.key,
        label=feature.label,
        description=feature.description,
        enabled=is_enabled(settings.experimental_features, key),
    )
