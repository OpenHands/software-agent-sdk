"""Fire-and-forget work in ``ConversationService`` must not be dropped.

``asyncio`` keeps only a weak reference to a task, so a task created without
being stored anywhere can be garbage collected mid-flight, and one still
pending when the service shuts down never runs at all. Neither failure raises
or logs: the webhook simply never receives the conversation update.
"""

import asyncio
import gc
import weakref
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from openhands.agent_server.conversation_service import ConversationService


class _Payload(BaseModel):
    id: int = 1


class _SlowSubscriber:
    """Conversation webhook subscriber whose POST we can watch finish."""

    def __init__(self) -> None:
        self.spec = SimpleNamespace(base_url="http://127.0.0.1:1")
        self.posted: list[BaseModel] = []

    async def post_conversation_info(self, conversation_info: BaseModel) -> None:
        await asyncio.sleep(0.02)
        self.posted.append(conversation_info)


@pytest.mark.asyncio
async def test_spawned_task_is_referenced_until_it_finishes(tmp_path):
    service = ConversationService(conversations_dir=tmp_path / "conversations")
    started = asyncio.Event()
    release = asyncio.Event()

    async def work() -> None:
        started.set()
        await release.wait()

    service._spawn_background(work())
    await started.wait()

    assert len(service._background_tasks) == 1
    (task,) = service._background_tasks
    tracker = weakref.ref(task)
    # Drop our own reference: the service alone must keep the task alive.
    del task
    gc.collect()
    assert tracker() is not None
    assert not tracker().done()  # type: ignore[union-attr]

    release.set()
    # The done callback that drops the reference runs on a later loop tick.
    for _ in range(50):
        if not service._background_tasks:
            break
        await asyncio.sleep(0.01)
    assert service._background_tasks == set()


@pytest.mark.asyncio
async def test_shutdown_waits_for_spawned_work(tmp_path):
    completed: list[str] = []

    async with ConversationService(
        conversations_dir=tmp_path / "conversations"
    ) as service:

        async def slow_work() -> None:
            await asyncio.sleep(0.05)
            completed.append("done")

        service._spawn_background(slow_work())
        assert len(service._background_tasks) == 1

    assert completed == ["done"]
    assert service._background_tasks == set()


@pytest.mark.asyncio
async def test_shutdown_tolerates_failing_spawned_work(tmp_path):
    async with ConversationService(
        conversations_dir=tmp_path / "conversations"
    ) as service:

        async def broken() -> None:
            raise RuntimeError("webhook exploded")

        service._spawn_background(broken())

    assert service._background_tasks == set()


@pytest.mark.asyncio
async def test_webhook_notification_is_spawned_and_drained_on_shutdown(tmp_path):
    payload = _Payload()
    subscriber = _SlowSubscriber()

    async with ConversationService(
        conversations_dir=tmp_path / "conversations"
    ) as service:
        service._conversation_webhook_subscribers = [subscriber]  # type: ignore[list-item]

        await service._notify_conversation_webhooks(payload)
        # Not awaited inline: the caller is answered before the POST finishes.
        assert subscriber.posted == []
        assert len(service._background_tasks) == 1

    # Shutdown drains it, so the subscriber still receives the update.
    assert subscriber.posted == [payload]
