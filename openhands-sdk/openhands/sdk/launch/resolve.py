from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, cast
from uuid import UUID

from pydantic import SecretStr

from openhands.sdk.launch.errors import (
    AgentLaunchError,
    LaunchStoreError,
    UnresolvedProfileReferences,
)
from openhands.sdk.llm.meta_profile_store import MetaProfile
from openhands.sdk.llm.router import RouterLLM
from openhands.sdk.llm.router.state import ModelRouterSelection
from openhands.sdk.marketplace import MarketplaceRegistration
from openhands.sdk.mcp.config import MCPServer
from openhands.sdk.profiles.agent_profile import (
    ACPAgentProfile,
    LaunchedAgentProfile,
    OpenHandsAgentProfile,
)
from openhands.sdk.profiles.resolver import (
    ProfileNotFound,
    _build_acp_settings,
    _build_openhands_settings,
    _compute_mcp_filter,
    _profile_skills,
    _select_skills,
)
from openhands.sdk.settings.model import ACPAgentSettings, OpenHandsAgentSettings
from openhands.sdk.skills import Skill


if TYPE_CHECKING:
    from openhands.sdk.llm.llm import LLM
    from openhands.sdk.llm.llm_profile_store import LLMProfileLoader


class AgentProfileLoader(Protocol):
    def name_for_id(self, profile_id: str | UUID) -> str | None: ...

    def load(self, name: str) -> OpenHandsAgentProfile | ACPAgentProfile: ...


class MetaProfileLoader(Protocol):
    def load(self, name: str) -> MetaProfile: ...


@dataclass(frozen=True, kw_only=True)
class LaunchStores:
    """The stores a launch reads, as seen by the process that holds them."""

    llm_profiles: LLMProfileLoader
    mcp_config: Mapping[str, MCPServer]
    skills: Callable[[], Sequence[Skill]]
    # Names of the public catalog tier that `public_skills` filters; None
    # counts every catalog skill as public.
    public_skill_names: Callable[[], Collection[str]] | None = None
    # Server-wide credential: a profile is secret-free, so every OpenHands
    # profile launch uses this one.
    critic_api_key: SecretStr | None = None
    agent_profiles: AgentProfileLoader | None = None
    meta_profiles: MetaProfileLoader | None = None
    llm_profile_names: Callable[[], Sequence[str]] | None = None
    # Marketplaces an OpenHands profile launch loads auto_load plugins and
    # skills from at conversation start; ACP launches ignore them.
    registered_marketplaces: Sequence[MarketplaceRegistration] = ()


@dataclass(frozen=True)
class ResolvedLaunch:
    """Reference-free agent settings plus the provenance of the launch."""

    settings: OpenHandsAgentSettings | ACPAgentSettings
    profile: LaunchedAgentProfile | None = None

    @property
    def allowed_secrets(self) -> frozenset[str] | None:
        if self.profile is None or self.profile.secret_refs is None:
            return None
        return frozenset(self.profile.secret_refs)


AgentProfileSource = UUID | OpenHandsAgentProfile | ACPAgentProfile

_UNSET = object()


def resolve(
    source: AgentProfileSource,
    stores: LaunchStores,
    *,
    selected_llm_profile_ref: str | None = None,
    llm_profile_ref: str | None = None,
    selected_reasoning_effort: str | None = None,
    acp_model: str | None | object = _UNSET,
    acp_effort: str | None | object = _UNSET,
) -> ResolvedLaunch:
    """Resolve a stored profile id or a profile into a ``ResolvedLaunch``.

    Every reference is copied into the result, so the runtime that finalizes it
    needs no store. All dangling references are raised together as
    :class:`UnresolvedProfileReferences`; a store that cannot be read raises
    :class:`LaunchStoreError`; an unknown profile id raises ``ProfileNotFound``.

    ``acp_model`` / ``acp_effort`` override the profile's stored values for this
    launch only. Omit them to keep the stored values; pass ``None`` to clear a
    stored value so the ACP server's default applies.
    """
    profile = (
        _load_stored_profile(source, stores) if isinstance(source, UUID) else source
    )
    selected_ref = _selected_llm_profile_ref(selected_llm_profile_ref, llm_profile_ref)
    if selected_ref is not None and not isinstance(profile, OpenHandsAgentProfile):
        raise AgentLaunchError(
            "agent_launch_additions.selected_llm_profile_ref applies only to an "
            "OpenHands Agent Profile"
        )
    if selected_reasoning_effort is not None and not isinstance(
        profile, OpenHandsAgentProfile
    ):
        raise AgentLaunchError(
            "agent_launch_additions.selected_reasoning_effort applies only to an "
            "OpenHands Agent Profile"
        )
    if acp_model is not _UNSET and not isinstance(profile, ACPAgentProfile):
        raise AgentLaunchError(
            "agent_launch_additions.acp_model applies only to an ACP Agent Profile"
        )
    if acp_effort is not _UNSET and not isinstance(profile, ACPAgentProfile):
        raise AgentLaunchError(
            "agent_launch_additions.acp_effort applies only to an ACP Agent Profile"
        )

    mcp_config, _, dangling_mcp = _compute_mcp_filter(
        dict(stores.mcp_config), profile.mcp_server_refs
    )
    catalog = _load_skills(stores)
    if isinstance(profile, ACPAgentProfile):
        if dangling_mcp:
            raise UnresolvedProfileReferences(mcp_server_refs=dangling_mcp)
        try:
            acp_overrides: dict[str, str | None] = {}
            if acp_model is not _UNSET:
                acp_overrides["acp_model"] = cast(str | None, acp_model)
            if acp_effort is not _UNSET:
                acp_overrides["acp_effort"] = cast(str | None, acp_effort)
            settings = _build_acp_settings(
                profile,
                mcp_config,
                _select_skills(catalog, []),
                **acp_overrides,
            )
        except ValueError as exc:
            raise AgentLaunchError(str(exc)) from exc
    else:
        skills = _profile_skills(
            profile, catalog, _load_public_skill_names(profile, stores)
        )
        settings = _resolve_openhands(
            profile,
            stores,
            mcp_config,
            skills,
            dangling_mcp,
            selected_ref,
            selected_reasoning_effort,
        )
    if not isinstance(settings, OpenHandsAgentSettings | ACPAgentSettings):
        raise AgentLaunchError(f"Unsupported agent kind {settings.agent_kind!r}")
    return ResolvedLaunch(
        settings=settings,
        profile=LaunchedAgentProfile(
            agent_profile_id=profile.id,
            revision=profile.revision,
            secret_refs=profile.secret_refs,
            integration_refs=profile.integration_refs,
            llm_profile_ref=selected_ref,
        ),
    )


def _resolve_openhands(
    profile: OpenHandsAgentProfile,
    stores: LaunchStores,
    mcp_config: dict[str, MCPServer],
    skills: list[Skill],
    dangling_mcp: list[str],
    selected_llm_profile_ref: str | None,
    selected_reasoning_effort: str | None,
) -> OpenHandsAgentSettings | ACPAgentSettings:
    llm_ref = selected_llm_profile_ref or profile.llm_profile_ref
    llm, dangling_llm_refs = _load_profile_llm_routes(
        profile, stores, llm_ref, selected_reasoning_effort
    )
    meta_profile, meta_llms, dangling_meta, dangling_meta_llms = _load_meta_profile(
        profile, stores
    )
    if dangling_llm_refs or dangling_mcp or dangling_meta or dangling_meta_llms:
        raise UnresolvedProfileReferences(
            llm_profile_refs=dangling_llm_refs,
            mcp_server_refs=dangling_mcp,
            meta_profile_ref=dangling_meta,
            meta_profile_llm_refs=dangling_meta_llms,
        )
    if llm is None:
        raise AgentLaunchError("Resolved profile LLM was unexpectedly empty.")
    try:
        return _build_openhands_settings(
            profile,
            # A profile cannot express streaming; LLM degrades to non-streaming
            # when the runtime wires no token callback.
            llm.model_copy(update={"stream": True}),
            mcp_config,
            skills,
            browser_available=None,
            meta_profile=meta_profile,
            meta_profile_llms=meta_llms,
            critic_api_key=stores.critic_api_key,
            registered_marketplaces=stores.registered_marketplaces,
        )
    except ValueError as exc:
        raise AgentLaunchError(str(exc)) from exc


def _load_stored_profile(
    profile_id: UUID, stores: LaunchStores
) -> OpenHandsAgentProfile | ACPAgentProfile:
    if stores.agent_profiles is None:
        raise ProfileNotFound(f"Agent profile with id '{profile_id}' not found")
    try:
        name = stores.agent_profiles.name_for_id(profile_id)
        if name is None:
            raise ProfileNotFound(f"Agent profile with id '{profile_id}' not found")
        return stores.agent_profiles.load(name)
    except ProfileNotFound:
        raise
    except FileNotFoundError as exc:
        raise ProfileNotFound(
            f"Agent profile with id '{profile_id}' not found"
        ) from exc
    except TimeoutError as exc:
        raise LaunchStoreError("Agent profile store is busy", retryable=True) from exc
    except (OSError, ValueError) as exc:
        raise LaunchStoreError(f"Could not load agent profile: {exc}") from exc


def _load_skills(stores: LaunchStores) -> list[Skill]:
    try:
        return list(stores.skills())
    except Exception as exc:
        raise LaunchStoreError(f"Skill discovery failed: {exc}") from exc


def _load_public_skill_names(
    profile: OpenHandsAgentProfile, stores: LaunchStores
) -> frozenset[str] | None:
    if profile.public_skills is None or stores.public_skill_names is None:
        return None
    try:
        return frozenset(stores.public_skill_names())
    except Exception as exc:
        raise LaunchStoreError(f"Skill discovery failed: {exc}") from exc


def _selected_llm_profile_ref(
    selected_llm_profile_ref: str | None, llm_profile_ref: str | None
) -> str | None:
    if (
        selected_llm_profile_ref is not None
        and llm_profile_ref is not None
        and selected_llm_profile_ref != llm_profile_ref
    ):
        raise AgentLaunchError(
            "agent_launch_additions.selected_llm_profile_ref and "
            "agent_launch_additions.llm_profile_ref disagree"
        )
    return selected_llm_profile_ref or llm_profile_ref


def _profile_llm_refs(
    profile: OpenHandsAgentProfile, stores: LaunchStores, selected_ref: str
) -> list[str]:
    available = profile.available_llm_profile_refs
    if available == "all":
        if stores.llm_profile_names is None:
            raise LaunchStoreError(
                "Could not list LLM profiles for `available_llm_profile_refs='all'`"
            )
        refs = list(dict.fromkeys(stores.llm_profile_names()))
    elif available is None:
        refs = [selected_ref]
    else:
        refs = list(available)
        if selected_ref not in refs:
            raise AgentLaunchError(
                f"LLM profile {selected_ref!r} is not available to agent profile "
                f"{profile.name!r}"
            )
    return list(dict.fromkeys([selected_ref, *refs]))


def _load_profile_llm_routes(
    profile: OpenHandsAgentProfile,
    stores: LaunchStores,
    selected_ref: str,
    selected_reasoning_effort: str | None,
) -> tuple[LLM | None, list[str]]:
    refs = _profile_llm_refs(profile, stores, selected_ref)
    loaded: dict[str, LLM] = {}
    dangling: list[str] = []
    for ref in refs:
        llm = _load_llm(stores, ref)
        if llm is None:
            dangling.append(ref)
            continue
        update: dict[str, object] = {"stream": True}
        if ref == selected_ref and selected_reasoning_effort is not None:
            update["reasoning_effort"] = selected_reasoning_effort
        loaded[ref] = llm.model_copy(update=update)
    if dangling:
        return None, dangling
    if len(loaded) == 1:
        return next(iter(loaded.values())), []
    return (
        RouterLLM(
            llms_for_routing=loaded,
            selection=ModelRouterSelection(
                mode="manual", manual_route_name=selected_ref
            ),
        ),
        [],
    )


def _load_llm(stores: LaunchStores, name: str) -> LLM | None:
    from openhands.sdk.llm.provider_connection_store import ProviderConnectionNotFound

    try:
        return stores.llm_profiles.load(name)
    except FileNotFoundError:
        return None
    except ProviderConnectionNotFound as exc:
        raise AgentLaunchError(f"LLM profile {name!r}: {exc}") from exc
    except TimeoutError as exc:
        raise LaunchStoreError("LLM profile store is busy", retryable=True) from exc
    except (OSError, ValueError) as exc:
        raise LaunchStoreError(f"Could not load LLM profile {name!r}: {exc}") from exc


def _load_meta_profile(
    profile: OpenHandsAgentProfile, stores: LaunchStores
) -> tuple[MetaProfile | None, dict[str, LLM], str | None, list[str]]:
    name = profile.meta_profile_ref
    if not profile.enable_classify_and_switch_llm_tool or name is None:
        return None, {}, None, []
    if stores.meta_profiles is None:
        return None, {}, name, []
    try:
        meta = stores.meta_profiles.load(name)
    except FileNotFoundError:
        return None, {}, name, []
    except TimeoutError as exc:
        raise LaunchStoreError("Meta-profile store is busy", retryable=True) from exc
    except (OSError, ValueError) as exc:
        raise LaunchStoreError(f"Could not load meta-profile {name!r}: {exc}") from exc

    llms: dict[str, LLM] = {}
    dangling: list[str] = []
    refs = [meta.classifier_model, *(cls.model for cls in meta.classes)]
    for ref in dict.fromkeys(refs):
        llm = _load_llm(stores, ref)
        if llm is None:
            dangling.append(ref)
        else:
            llms[ref] = llm
    if meta.prompt_template is not None and stores.llm_profile_names is not None:
        try:
            names = stores.llm_profile_names()
        except TimeoutError as exc:
            raise LaunchStoreError("LLM profile store is busy", retryable=True) from exc
        except OSError as exc:
            raise LaunchStoreError(f"Could not list LLM profiles: {exc}") from exc
        # Direct routing may pick any saved LLM profile, so an unreadable one
        # that the meta-profile does not name is skipped rather than fatal.
        for ref in names:
            if ref in llms:
                continue
            try:
                llm = _load_llm(stores, ref)
            except (AgentLaunchError, LaunchStoreError):
                continue
            if llm is not None:
                llms[ref] = llm
    return meta, llms, None, dangling
