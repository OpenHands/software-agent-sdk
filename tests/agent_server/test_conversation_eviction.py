"""Idle-conversation eviction in ``ConversationService`` (OSS-1495)."""

import asyncio
import time
from uuid import UUID

import pytest
from pydantic import SecretStr

from openhands.agent_server.bash_service import BashEventService
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.models import (
    BashOutput,
    ExecuteBashRequest,
    StartConversationRequest,
)
from openhands.agent_server.pub_sub import Subscriber
from openhands.sdk import LLM, Agent, Event
from openhands.sdk.agent import ACPAgent
from openhands.sdk.credential import ResolvedCredential
from openhands.sdk.secret import StaticSecret
from openhands.sdk.security.confirmation_policy import AlwaysConfirm, NeverConfirm
from openhands.sdk.security.llm_analyzer import LLMSecurityAnalyzer
from openhands.sdk.security.toolshield_llm_analyzer import (
    ToolShieldLLMSecurityAnalyzer,
)
from openhands.sdk.utils.cipher import Cipher
from openhands.sdk.workspace import LocalWorkspace


def _make_request(workspace_dir) -> StartConversationRequest:
    workspace_dir.mkdir()
    return StartConversationRequest(
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
    )


class _DummySubscriber(Subscriber):
    """Stand-in for an external (e.g. websocket) subscriber."""

    async def __call__(self, event: Event) -> None:
        return None


class _FakeBinding:
    """Minimal VersionedCredentialBinding stub (only its identity is checked)."""

    async def load(self) -> ResolvedCredential:
        return ResolvedCredential(value="v", version="1")

    async def replace(self, expected_version: str, value: str) -> str:
        return value


@pytest.mark.asyncio
async def test_eviction_task_started_only_when_configured(tmp_path):
    conversations_dir = tmp_path / "conversations"

    async with ConversationService(conversations_dir=conversations_dir) as service:
        assert service._eviction_task is None

    async with ConversationService(
        conversations_dir=conversations_dir,
        conversation_idle_ttl_seconds=1800,
    ) as service:
        assert service._eviction_task is not None
        assert not service._eviction_task.done()

    # The task is cancelled and cleared on shutdown.
    assert service._eviction_task is None


@pytest.mark.asyncio
async def test_idle_conversation_is_evicted_and_rehydrated(tmp_path):
    """An idle conversation is evicted from memory but re-hydrates on access.

    This reproduces the reported leak: without eviction a finished
    conversation stays fully loaded in ``_event_services`` until it is
    explicitly deleted or the server restarts.
    """
    conversations_dir = tmp_path / "conversations"
    request = _make_request(tmp_path / "workspace")

    async with ConversationService(
        conversations_dir=conversations_dir,
        conversation_idle_ttl_seconds=1800,
    ) as service:
        info, _ = await service.start_conversation(request)
        conversation_id = info.id

        assert service._event_services is not None
        event_service = service._event_services[conversation_id]
        assert event_service.is_open()

        # Simulate the conversation having gone idle well past the TTL.
        event_service._last_active_monotonic = time.monotonic() - 10_000
        await service._evict_idle_conversations(1800)

        # The runtime is gone from memory, but the catalog record survives.
        assert conversation_id not in service._event_services
        assert conversation_id in service._conversation_records
        assert not event_service.is_open()

        # Next access transparently re-hydrates a fresh runtime from disk.
        rehydrated = await service.get_event_service(conversation_id)
        assert rehydrated is not None
        assert rehydrated is not event_service
        assert conversation_id in service._event_services


@pytest.mark.asyncio
async def test_recently_active_conversation_is_not_evicted(tmp_path):
    conversations_dir = tmp_path / "conversations"
    request = _make_request(tmp_path / "workspace")

    async with ConversationService(
        conversations_dir=conversations_dir,
        conversation_idle_ttl_seconds=1800,
    ) as service:
        info, _ = await service.start_conversation(request)
        conversation_id = info.id

        # Freshly started: idle time is ~0, so it stays resident.
        await service._evict_idle_conversations(1800)

        assert service._event_services is not None
        assert conversation_id in service._event_services


@pytest.mark.asyncio
async def test_access_defers_eviction(tmp_path):
    """Accessing a live runtime refreshes its idle clock (touch)."""
    conversations_dir = tmp_path / "conversations"
    request = _make_request(tmp_path / "workspace")

    async with ConversationService(
        conversations_dir=conversations_dir,
        conversation_idle_ttl_seconds=1800,
    ) as service:
        info, _ = await service.start_conversation(request)
        conversation_id = info.id
        assert service._event_services is not None
        event_service = service._event_services[conversation_id]

        # Age the conversation past the TTL, then access it.
        event_service._last_active_monotonic = time.monotonic() - 10_000
        assert await service.get_event_service(conversation_id) is event_service
        assert event_service.idle_seconds() < 1800

        # Because the access refreshed the clock, eviction leaves it in place.
        await service._evict_idle_conversations(1800)
        assert conversation_id in service._event_services


@pytest.mark.asyncio
async def test_running_conversation_is_not_evicted(tmp_path):
    conversations_dir = tmp_path / "conversations"
    request = _make_request(tmp_path / "workspace")

    async with ConversationService(
        conversations_dir=conversations_dir,
        conversation_idle_ttl_seconds=1800,
    ) as service:
        info, _ = await service.start_conversation(request)
        conversation_id = info.id
        assert service._event_services is not None
        event_service = service._event_services[conversation_id]

        event_service._last_active_monotonic = time.monotonic() - 10_000
        # Simulate an in-flight agent run.
        run_task = asyncio.create_task(asyncio.sleep(3600))
        event_service._run_task = run_task
        try:
            await service._evict_idle_conversations(1800)
            assert conversation_id in service._event_services
            assert event_service.is_open()
        finally:
            run_task.cancel()
            event_service._run_task = None


@pytest.mark.asyncio
async def test_conversation_with_running_bash_command_is_not_evicted(tmp_path):
    """A running conversation-scoped bash command keeps the conversation loaded.

    Evicting closes the scoped BashEventService, which kills the command's
    process group before any final BashOutput is written.
    """
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    request = _make_request(workspace_dir)

    async with ConversationService(
        conversations_dir=conversations_dir,
        conversation_idle_ttl_seconds=1800,
    ) as service:
        info, _ = await service.start_conversation(request)
        conversation_id = info.id
        assert service._event_services is not None
        event_service = service._event_services[conversation_id]
        bash_service = BashEventService(
            bash_events_dir=event_service.conversation_dir / "bash_events",
            default_cwd=str(workspace_dir),
        )
        event_service.bash_event_service = bash_service
        command, task = await bash_service.start_bash_command(
            ExecuteBashRequest(command="sleep 30", timeout=60)
        )

        event_service._last_active_monotonic = time.monotonic() - 10_000
        await service._evict_idle_conversations(1800)
        assert conversation_id in service._event_services
        assert event_service.is_open()
        assert not task.done()

        # Once the command finishes, the conversation becomes evictable and
        # the command's final output was written.
        assert await bash_service.stop_bash_command(command.id)
        await asyncio.wait_for(task, timeout=10)
        page = await bash_service.search_bash_events(command_id__eq=command.id)
        assert any(
            isinstance(item, BashOutput) and item.exit_code is not None
            for item in page.items
        )
        event_service._last_active_monotonic = time.monotonic() - 10_000
        await service._evict_idle_conversations(1800)
        assert conversation_id not in service._event_services


@pytest.mark.asyncio
async def test_conversation_with_external_subscriber_is_not_evicted(tmp_path):
    conversations_dir = tmp_path / "conversations"
    request = _make_request(tmp_path / "workspace")

    async with ConversationService(
        conversations_dir=conversations_dir,
        conversation_idle_ttl_seconds=1800,
    ) as service:
        info, _ = await service.start_conversation(request)
        conversation_id = info.id
        assert service._event_services is not None
        event_service = service._event_services[conversation_id]

        # A websocket-style external subscriber attaches after startup.
        assert not event_service.has_external_subscribers()
        subscriber_id = await event_service.subscribe_to_events(_DummySubscriber())
        assert event_service.has_external_subscribers()

        event_service._last_active_monotonic = time.monotonic() - 10_000
        await service._evict_idle_conversations(1800)
        assert conversation_id in service._event_services
        assert event_service.is_open()

        # Once the subscriber disconnects, the conversation becomes evictable.
        await event_service.unsubscribe_from_events(subscriber_id)
        assert not event_service.has_external_subscribers()
        await service._evict_idle_conversations(1800)
        assert conversation_id not in service._event_services
        assert conversation_id in service._conversation_records


@pytest.mark.asyncio
async def test_eviction_preserves_credential_bindings(tmp_path):
    """Runtime-only credential bindings survive eviction so rehydration keeps them."""
    conversations_dir = tmp_path / "conversations"
    request = _make_request(tmp_path / "workspace")

    async with ConversationService(
        conversations_dir=conversations_dir,
        conversation_idle_ttl_seconds=1800,
    ) as service:
        info, _ = await service.start_conversation(request)
        conversation_id = info.id
        assert service._event_services is not None
        event_service = service._event_services[conversation_id]

        # A binding activated at runtime lives only on the EventService and is
        # cleared by close(); it cannot be re-derived from disk.
        binding = _FakeBinding()
        event_service.credential_bindings = {"MY_SECRET": binding}

        event_service._last_active_monotonic = time.monotonic() - 10_000
        await service._evict_idle_conversations(1800)

        assert conversation_id not in service._event_services
        # The binding is handed back to the catalog for the next hydration.
        assert (
            service._credential_bindings.get(conversation_id, {}).get("MY_SECRET")
            is binding
        )


@pytest.mark.asyncio
async def test_eviction_preserves_reassigned_stored_metadata(tmp_path):
    """A stored replaced at runtime (e.g. switch_acp_model) survives rehydration."""
    conversations_dir = tmp_path / "conversations"
    request = _make_request(tmp_path / "workspace")

    async with ConversationService(
        conversations_dir=conversations_dir,
        conversation_idle_ttl_seconds=1800,
    ) as service:
        info, _ = await service.start_conversation(request)
        conversation_id = info.id
        assert service._event_services is not None
        event_service = service._event_services[conversation_id]

        # switch_acp_model / secret updates *replace* event_service.stored and
        # persist it; the stale catalog object must not be used on rehydration.
        event_service.stored = event_service.stored.model_copy(
            update={"title": "new-title"}
        )
        await event_service.save_meta()

        event_service._last_active_monotonic = time.monotonic() - 10_000
        await service._evict_idle_conversations(1800)
        assert conversation_id not in service._event_services

        rehydrated = await service.get_event_service(conversation_id)
        assert rehydrated is not None
        assert rehydrated.stored.title == "new-title"


async def _evict(service: ConversationService, conversation_id: UUID) -> None:
    assert service._event_services is not None
    event_service = service._event_services[conversation_id]
    event_service._last_active_monotonic = time.monotonic() - 10_000
    await service._evict_idle_conversations(1800)


async def _unload(service: ConversationService, conversation_id: UUID) -> None:
    assert await service.unload_conversations(5) == (1, 0)


async def _archive_then_unarchive(
    service: ConversationService, conversation_id: UUID
) -> None:
    await service.set_conversation_archived(conversation_id, archived=True)
    await service.set_conversation_archived(conversation_id, archived=False)


def _codex_request(workspace_dir, credential: str, conversation_id=None):
    workspace_dir.mkdir(exist_ok=True)
    return StartConversationRequest(
        conversation_id=conversation_id,
        agent=ACPAgent(acp_command=["codex-acp"], acp_server="codex"),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        secrets={"CODEX_AUTH_JSON": StaticSecret(value=SecretStr(credential))},
    )


async def _secret_value(event_service, name: str) -> str | None:
    sources = (await event_service.get_state()).secret_registry.secret_sources
    return sources[name].get_value() if name in sources else None


@pytest.mark.asyncio
async def test_credential_posted_on_a_load_that_cannot_decrypt_is_not_evicted(
    tmp_path,
):
    """A credential a client posts again, to a server whose key cannot read
    the saved state, is held in memory only: saving it would write what could
    not be read as missing. Nothing else has it, so the conversation stays
    loaded until the state is saved."""
    conversations_dir = tmp_path / "conversations"
    async with ConversationService(
        conversations_dir=conversations_dir, cipher=Cipher("first-key")
    ) as service:
        info, _ = await service.start_conversation(
            _codex_request(tmp_path / "workspace", "first-value")
        )
    base_state = conversations_dir / info.id.hex / "base_state.json"
    saved = base_state.read_bytes()

    async with ConversationService(
        conversations_dir=conversations_dir,
        conversation_idle_ttl_seconds=1800,
        cipher=Cipher("other-key"),
    ) as service:
        await service.start_conversation(
            _codex_request(tmp_path / "workspace", "posted-again", info.id)
        )
        assert service._event_services is not None
        event_service = service._event_services[info.id]
        await _evict(service, info.id)

        assert info.id in service._event_services
        assert await _secret_value(event_service, "CODEX_AUTH_JSON") == "posted-again"
        assert base_state.read_bytes() == saved

        # Any change of the state saves it, and the credential with it.
        await event_service.set_max_budget_per_run(5.0)
        await _evict(service, info.id)

        assert info.id not in service._event_services
        rehydrated = await service.get_event_service(info.id)
        assert rehydrated is not None
        assert await _secret_value(rehydrated, "CODEX_AUTH_JSON") == "posted-again"


@pytest.mark.asyncio
async def test_conversation_loaded_under_another_key_without_new_secrets_is_evicted(
    tmp_path,
):
    """A load that cannot decrypt and is given nothing holds nothing a reload
    would lose, so it is evicted like any other idle conversation."""
    conversations_dir = tmp_path / "conversations"
    async with ConversationService(
        conversations_dir=conversations_dir, cipher=Cipher("first-key")
    ) as service:
        info, _ = await service.start_conversation(
            _make_request(tmp_path / "workspace").model_copy(
                update={"secrets": {"TOKEN": StaticSecret(value=SecretStr("v"))}}
            )
        )

    async with ConversationService(
        conversations_dir=conversations_dir,
        conversation_idle_ttl_seconds=1800,
        cipher=Cipher("other-key"),
    ) as service:
        assert await service.get_event_service(info.id) is not None
        await _evict(service, info.id)

        assert service._event_services is not None
        assert info.id not in service._event_services


@pytest.mark.asyncio
@pytest.mark.parametrize("leave_memory", [_evict, _unload, _archive_then_unarchive])
async def test_reload_keeps_runtime_policy_analyzer_and_secrets(tmp_path, leave_memory):
    """What a client set after creation is still in force once the
    conversation has left memory (idle eviction, an explicit unload, or
    archive and unarchive) and is loaded again (#4810)."""
    conversations_dir = tmp_path / "conversations"
    request = _make_request(tmp_path / "workspace").model_copy(
        update={"secrets": {"TOKEN": StaticSecret(value=SecretStr("start-value"))}}
    )

    async with ConversationService(
        conversations_dir=conversations_dir,
        conversation_idle_ttl_seconds=1800,
        cipher=Cipher("eviction-key"),
    ) as service:
        info, _ = await service.start_conversation(request)
        assert service._event_services is not None
        event_service = service._event_services[info.id]
        await event_service.set_confirmation_policy(AlwaysConfirm())
        await event_service.set_security_analyzer(LLMSecurityAnalyzer())
        await event_service.update_secrets(
            {"TOKEN": "runtime-value", "ADDED": "added-value"}
        )

        await leave_memory(service, info.id)
        assert info.id not in service._event_services

        rehydrated = await service.get_event_service(info.id)
        assert rehydrated is not None
        state = await rehydrated.get_state()
        assert isinstance(state.confirmation_policy, AlwaysConfirm)
        assert isinstance(state.security_analyzer, LLMSecurityAnalyzer)
        sources = state.secret_registry.secret_sources
        assert sources["TOKEN"].get_value() == "runtime-value"
        assert sources["ADDED"].get_value() == "added-value"


@pytest.mark.asyncio
async def test_conversation_whose_secrets_cannot_be_reloaded_is_not_evicted(tmp_path):
    """Without a cipher base_state.json has no secret values. The loaded
    conversation is their only copy, so it stays loaded."""
    request = _make_request(tmp_path / "workspace").model_copy(
        update={"secrets": {"TOKEN": StaticSecret(value=SecretStr("start-value"))}}
    )

    async with ConversationService(
        conversations_dir=tmp_path / "conversations",
        conversation_idle_ttl_seconds=1800,
    ) as service:
        info, _ = await service.start_conversation(request)
        assert service._event_services is not None
        event_service = service._event_services[info.id]

        event_service._last_active_monotonic = time.monotonic() - 10_000
        await service._evict_idle_conversations(1800)

        assert service._event_services[info.id] is event_service
        token = (await event_service.get_state()).secret_registry.secret_sources
        assert token["TOKEN"].get_value() == "start-value"


@pytest.mark.asyncio
async def test_conversation_whose_analyzer_key_cannot_be_reloaded_is_not_evicted(
    tmp_path,
):
    """Without a cipher the key inside a security analyzer is not saved
    either, and an analyzer without its key rates nothing. The conversation
    stays loaded."""
    request = _make_request(tmp_path / "workspace").model_copy(
        update={
            "security_analyzer": ToolShieldLLMSecurityAnalyzer(
                llm=LLM(
                    model="openai/guard",
                    api_key=SecretStr("guard-key"),
                    usage_id="guard",
                )
            )
        }
    )

    async with ConversationService(
        conversations_dir=tmp_path / "conversations",
        conversation_idle_ttl_seconds=1800,
    ) as service:
        info, _ = await service.start_conversation(request)
        assert service._event_services is not None
        event_service = service._event_services[info.id]

        event_service._last_active_monotonic = time.monotonic() - 10_000
        await service._evict_idle_conversations(1800)

        assert service._event_services[info.id] is event_service
        analyzer = (await event_service.get_state()).security_analyzer
        assert isinstance(analyzer, ToolShieldLLMSecurityAnalyzer)
        assert isinstance(analyzer.llm.api_key, SecretStr)
        assert analyzer.llm.api_key.get_secret_value() == "guard-key"
