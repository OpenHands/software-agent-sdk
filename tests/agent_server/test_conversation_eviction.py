"""Idle-conversation eviction in ``ConversationService`` (OSS-1495)."""

import asyncio
import time

import pytest

from openhands.agent_server.bash_service import BashEventService
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.models import (
    BashOutput,
    ExecuteBashRequest,
    StartConversationRequest,
)
from openhands.agent_server.pub_sub import Subscriber
from openhands.sdk import LLM, Agent, Event
from openhands.sdk.credential import ResolvedCredential
from openhands.sdk.security.confirmation_policy import NeverConfirm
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


@pytest.mark.asyncio
async def test_eviction_with_blocked_browser_portal_unblocks_creates_and_slots(
    tmp_path,
):
    """Regression test for #7748: a stuck browser handler on the shared portal
    during idle eviction must not stall unrelated conversation creates or
    exhaust max_concurrent_runs slots with 429s.
    """
    import threading
    from unittest.mock import AsyncMock, MagicMock, patch

    from openhands.sdk.tool import Tool
    from openhands.tools.browser_use import BrowserToolSet
    from openhands.tools.browser_use.impl import BrowserToolExecutor

    conversations_dir = tmp_path / "conversations"
    mock_server = MagicMock()
    mock_server._close_all_sessions = AsyncMock()
    portal_blocked = threading.Event()
    release_portal = threading.Event()

    def make_browser_request(name: str) -> StartConversationRequest:
        ws = tmp_path / name
        ws.mkdir()
        return StartConversationRequest(
            agent=Agent(
                llm=LLM(model="gpt-4o", usage_id="test-llm"),
                tools=[Tool(name=BrowserToolSet.name)],
            ),
            workspace=LocalWorkspace(working_dir=str(ws)),
            confirmation_policy=NeverConfirm(),
        )

    BrowserToolSet._shared_executor = None
    try:
        with (
            patch.object(
                BrowserToolExecutor,
                "check_chromium_available",
                return_value="/usr/bin/chromium",
            ),
            patch.object(
                BrowserToolExecutor,
                "_ensure_chromium_available",
                return_value="/usr/bin/chromium",
            ),
            patch(
                "openhands.tools.browser_use.impl.CustomBrowserUseServer",
                return_value=mock_server,
            ),
        ):
            async with ConversationService(
                conversations_dir=conversations_dir,
                conversation_idle_ttl_seconds=1800,
                max_concurrent_runs=3,
            ) as service:
                # Active Conversation A and idle Conversation B share BrowserToolSet.
                info_a, _ = await service.start_conversation(
                    make_browser_request("ws_a")
                )
                info_b, _ = await service.start_conversation(
                    make_browser_request("ws_b")
                )
                assert service._event_services is not None
                service_a = service._event_services[info_a.id]
                service_b = service._event_services[info_b.id]
                await asyncio.to_thread(
                    service_a.get_conversation()._ensure_agent_ready
                )
                await asyncio.to_thread(
                    service_b.get_conversation()._ensure_agent_ready
                )

                shared_executor = BrowserToolSet._shared_executor
                assert isinstance(shared_executor, BrowserToolExecutor)
                shared_executor._cleanup_timeout_seconds = 0.25

                # Simulate Conversation A running a browser turn whose handler
                # blocks the shared BlockingPortal event loop thread.
                run_a = asyncio.create_task(asyncio.sleep(3600))
                service_a._run_task = run_a

                async def wedge_portal_loop() -> None:
                    portal_blocked.set()
                    release_portal.wait(timeout=5.0)

                shared_executor._async_executor.portal.start_task_soon(
                    wedge_portal_loop
                )
                assert await asyncio.to_thread(portal_blocked.wait, 2.0)

                try:
                    # Age Conversation B past TTL and run idle eviction while
                    # Conversation A's browser portal is still wedged.
                    service_b._last_active_monotonic = time.monotonic() - 10_000
                    evict_task = asyncio.create_task(
                        service._evict_idle_conversations(1800)
                    )
                    await asyncio.wait_for(evict_task, timeout=1.5)

                    # B was evicted without tearing down A's shared browser executor.
                    assert info_b.id not in service._event_services
                    assert BrowserToolSet._shared_executor is shared_executor
                    assert not shared_executor._cleanup_initiated

                    # Unrelated creates succeed immediately without exhausting the
                    # 3-slot max_concurrent_runs pool (more than 3 creates succeed).
                    for idx in range(5):
                        created_info, is_new = await asyncio.wait_for(
                            service.start_conversation(
                                _make_request(tmp_path / f"ws_unrelated_{idx}")
                            ),
                            timeout=1.5,
                        )
                        assert is_new
                        assert (conversations_dir / created_info.id.hex).is_dir()

                    # A failed create releases its RunSlot so full capacity remains.
                    bad_ws = tmp_path / "ws_bad"
                    bad_ws.mkdir()
                    with pytest.raises(Exception):
                        await service.start_conversation(
                            StartConversationRequest(
                                agent=Agent(
                                    llm=LLM(model="gpt-4o", usage_id="test-llm"),
                                    tools=[],
                                ),
                                workspace=LocalWorkspace(working_dir=str(bad_ws)),
                                # Mismatched workspace triggers validation failure.
                                parent_conversation_id=info_a.id,
                            )
                        )
                    assert (
                        service._run_semaphore is not None
                        and not service._run_semaphore.locked()
                    )

                    # Now make Conversation A idle too and evict it while the
                    # portal is STILL wedged: eviction must abandon cleanup
                    # within cleanup_timeout_seconds and must not block concurrent
                    # unrelated creates.
                    run_a.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await run_a
                    service_a._run_task = None
                    service_a._last_active_monotonic = time.monotonic() - 10_000

                    evict_a_task = asyncio.create_task(
                        service._evict_idle_conversations(1800)
                    )
                    # Launch an unrelated create concurrently with A's slow eviction.
                    concurrent_info, concurrent_new = await asyncio.wait_for(
                        service.start_conversation(
                            _make_request(tmp_path / "ws_during_evict")
                        ),
                        timeout=1.0,
                    )
                    assert concurrent_new
                    assert (conversations_dir / concurrent_info.id.hex).is_dir()

                    await asyncio.wait_for(evict_a_task, timeout=1.5)
                    assert info_a.id not in service._event_services
                    assert not BrowserToolSet._shared_executor_creation_lock.locked()
                    assert not service._exclusive_lifecycle_pending
                finally:
                    if not run_a.done():
                        run_a.cancel()
                    release_portal.set()
    finally:
        release_portal.set()
        if BrowserToolSet._shared_executor is not None:
            BrowserToolSet._shared_executor.close()
            BrowserToolSet._shared_executor = None
