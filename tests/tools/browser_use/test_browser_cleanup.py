"""Tests for browser tool executor cleanup and resource management."""

import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openhands.tools.browser_use import BrowserToolSet
from openhands.tools.browser_use.impl import BrowserToolExecutor


class TestBrowserCleanup:
    """Test browser tool executor cleanup functionality."""

    @pytest.fixture
    def mock_executor(self):
        """Create a mock browser executor for testing."""
        mock_server = MagicMock()
        mock_async_executor = MagicMock()

        with (
            patch.object(
                BrowserToolExecutor,
                "_ensure_chromium_available",
                return_value="/usr/bin/chromium",
            ),
            patch(
                "openhands.tools.browser_use.impl.CustomBrowserUseServer",
                return_value=mock_server,
            ),
            patch(
                "openhands.tools.browser_use.impl.AsyncExecutor",
                return_value=mock_async_executor,
            ),
        ):
            executor = BrowserToolExecutor()
            executor._server = mock_server
            executor._async_executor = mock_async_executor
            return executor

    async def test_close_browser_when_initialized(self, mock_executor):
        """Test closing browser when it's initialized."""
        mock_executor._initialized = True
        mock_executor._server._close_browser = AsyncMock(return_value="Browser closed")

        result = await mock_executor.close_browser()

        assert result == "Browser closed"
        assert mock_executor._initialized is False
        mock_executor._server._close_browser.assert_called_once()

    async def test_close_browser_when_not_initialized(self, mock_executor):
        """Test closing browser when it's not initialized."""
        mock_executor._initialized = False

        result = await mock_executor.close_browser()

        assert result == "No browser session to close"
        assert (
            not hasattr(mock_executor._server, "_close_browser")
            or not mock_executor._server._close_browser.called
        )

    async def test_cleanup_calls_close_all_sessions(self, mock_executor):
        """Test cleanup calls _close_all_sessions to properly kill browser."""
        mock_executor._server._close_all_sessions = AsyncMock()

        await mock_executor.cleanup()

        mock_executor._server._close_all_sessions.assert_called_once()

    async def test_cleanup_falls_back_to_close_browser(self, mock_executor):
        """
        Test cleanup falls back to close_browser when _close_all_sessions is missing.
        """
        mock_executor._initialized = True
        mock_executor._server._close_browser = AsyncMock(return_value="Browser closed")
        # Remove _close_all_sessions so hasattr returns False
        del mock_executor._server._close_all_sessions

        await mock_executor.cleanup()

        mock_executor._server._close_browser.assert_called_once()

    async def test_cleanup_with_close_all_sessions_exception(self, mock_executor):
        """Test cleanup handles _close_all_sessions exception gracefully."""
        mock_executor._server._close_all_sessions = AsyncMock(
            side_effect=Exception("Close sessions failed")
        )

        # Should not raise exception, just log warning
        await mock_executor.cleanup()

        mock_executor._server._close_all_sessions.assert_called_once()

    def test_close_method_calls_cleanup(self, mock_executor):
        """Test that close method calls cleanup through async executor."""
        mock_executor._async_executor.run_async = MagicMock()

        mock_executor.close()

        mock_executor._async_executor.run_async.assert_called_once_with(
            mock_executor.cleanup, timeout=30.0
        )
        mock_executor._async_executor.close.assert_called_once()

    def test_close_method_handles_cleanup_exception(self, mock_executor):
        """Test that close method handles cleanup exceptions gracefully."""
        mock_executor._async_executor.run_async = MagicMock(
            side_effect=Exception("Cleanup failed")
        )

        # Should not raise exception
        mock_executor.close()

        mock_executor._async_executor.close.assert_called_once()

    def test_close_method_always_closes_async_executor(self, mock_executor):
        """Test that close method always closes async executor even on exception."""
        mock_executor._async_executor.run_async = MagicMock(
            side_effect=Exception("Cleanup failed")
        )
        mock_executor._async_executor.close = MagicMock()

        mock_executor.close()

        mock_executor._async_executor.close.assert_called_once()

    def test_close_method_releases_shared_executor(self, mock_executor):
        """Test that closing the shared executor clears the singleton reference."""
        BrowserToolSet._shared_executor = mock_executor

        try:
            mock_executor.close()
            assert BrowserToolSet._shared_executor is None
        finally:
            BrowserToolSet._shared_executor = None

    def test_concurrent_close_serializes_shared_cleanup(self, mock_executor):
        """Concurrent closes must not release create lock before cleanup ends."""
        first_detached = threading.Event()
        first_can_continue = threading.Event()
        cleanup_started = threading.Event()
        cleanup_can_finish = threading.Event()
        second_detach_entered = threading.Event()
        detach_call_count = 0

        def controlled_detach():
            nonlocal detach_call_count
            detach_call_count += 1
            if detach_call_count == 1:
                BrowserToolSet._shared_executor_creation_lock.acquire()
                BrowserToolSet._shared_executor = None
                first_detached.set()
                assert first_can_continue.wait(timeout=2)
                return True

            second_detach_entered.set()
            return False

        def blocked_cleanup(*args, **kwargs):
            cleanup_started.set()
            assert cleanup_can_finish.wait(timeout=2)

        mock_executor._detach_shared_executor_for_close = MagicMock(
            side_effect=controlled_detach
        )
        mock_executor._async_executor.run_async = MagicMock(side_effect=blocked_cleanup)
        BrowserToolSet._shared_executor = mock_executor

        first_close = threading.Thread(target=mock_executor.close)
        first_close.start()
        assert first_detached.wait(timeout=2)

        second_close = threading.Thread(target=mock_executor.close)
        second_close.start()
        assert not second_detach_entered.wait(timeout=0.1)
        assert mock_executor._async_executor.run_async.call_count == 0

        first_can_continue.set()
        assert cleanup_started.wait(timeout=2)
        assert BrowserToolSet._shared_executor_creation_lock.locked()

        cleanup_can_finish.set()
        first_close.join(timeout=2)
        second_close.join(timeout=2)

        assert not first_close.is_alive()
        assert not second_close.is_alive()
        assert mock_executor._async_executor.run_async.call_count == 1
        assert mock_executor._async_executor.close.call_count == 1
        assert BrowserToolSet._shared_executor is None

    def test_close_method_stale_executor_does_not_acquire_shared_lock(
        self,
        mock_executor,
        monkeypatch,
    ):
        """Stale executor finalizers should not contend with create()'s lock."""

        class FailOnEnterLock:
            def __enter__(self):
                raise AssertionError("stale executor tried to acquire shared lock")

            def __exit__(self, exc_type, exc_value, traceback):
                return False

        BrowserToolSet._shared_executor = None
        monkeypatch.setattr(
            BrowserToolSet,
            "_shared_executor_lock",
            FailOnEnterLock(),
        )

        mock_executor.close()
        assert BrowserToolSet._shared_executor is None

        mock_executor._async_executor.close.assert_called_once()

    def test_del_method_calls_close(self, mock_executor):
        """Test that __del__ method calls close."""
        with patch.object(mock_executor, "close") as mock_close:
            mock_executor.__del__()
            mock_close.assert_called_once()

    def test_del_method_handles_close_exception(self, mock_executor):
        """Test that __del__ method handles close exceptions gracefully."""
        with patch.object(
            mock_executor, "close", side_effect=Exception("Close failed")
        ):
            # Should not raise exception
            mock_executor.__del__()

    def test_close_method_timeout_configuration(self, mock_executor):
        """Test that close method uses correct timeout for cleanup."""
        mock_executor._async_executor.run_async = MagicMock()

        mock_executor.close()

        # Verify the timeout is set to 30.0 seconds
        mock_executor._async_executor.run_async.assert_called_once()
        args, kwargs = mock_executor._async_executor.run_async.call_args
        assert kwargs["timeout"] == 30.0

    async def test_cleanup_not_initialized_browser(self, mock_executor):
        """Test cleanup when browser is not initialized."""
        mock_executor._initialized = False
        mock_executor._server._close_all_sessions = AsyncMock()

        await mock_executor.cleanup()

        # _close_all_sessions is still called (it's a no-op if no sessions exist)
        mock_executor._server._close_all_sessions.assert_called_once()

    def test_closing_one_conversation_keeps_shared_executor_for_live_peer(
        self, tmp_path
    ):
        """Closing one conversation must not tear down the shared browser
        executor or delete its profile directory while another conversation
        still holds a lease on it (#7748).
        """
        from uuid import uuid4

        from pydantic import SecretStr

        from openhands.sdk.agent import Agent
        from openhands.sdk.conversation.state import ConversationState
        from openhands.sdk.llm import LLM
        from openhands.sdk.workspace import LocalWorkspace
        from openhands.tools.browser_use.definition import BrowserNavigateAction

        profile_dir = tmp_path / "browseruse" / "profiles" / "shared-profile"
        profile_dir.mkdir(parents=True)
        mock_server = MagicMock()
        mock_server._close_all_sessions = AsyncMock()

        def make_state(sub: str) -> ConversationState:
            ws = tmp_path / sub
            ws.mkdir()
            agent = Agent(
                llm=LLM(
                    model="gpt-4o-mini",
                    api_key=SecretStr("k"),
                    usage_id="test-llm",
                ),
                tools=[],
            )
            return ConversationState.create(
                id=uuid4(),
                agent=agent,
                workspace=LocalWorkspace(working_dir=str(ws)),
            )

        BrowserToolSet._shared_executor = None
        try:
            with (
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
                state_a = make_state("conv_a")
                state_b = make_state("conv_b")
                tools_a = BrowserToolSet.create(
                    conv_state=state_a, user_data_dir=str(profile_dir)
                )
                tools_b = BrowserToolSet.create(conv_state=state_b)
                executor = tools_a[0].executor
                assert isinstance(executor, BrowserToolExecutor)
                assert executor is tools_b[0].executor

                async def fake_execute(action):
                    return f"visited:{action.url}"

                executor._execute_action = fake_execute  # type: ignore[method-assign]

                # Conversation B closes while Conversation A remains live.
                if hasattr(executor, "close_for_conversation"):
                    executor.close_for_conversation(state_b.id)
                else:
                    executor.close()

                assert BrowserToolSet._shared_executor is executor
                assert not executor._cleanup_initiated
                assert profile_dir.exists()
                assert (
                    executor(BrowserNavigateAction(url="https://example.com"))
                    == "visited:https://example.com"
                )

                # Once Conversation A also closes, full teardown runs.
                if hasattr(executor, "close_for_conversation"):
                    executor.close_for_conversation(state_a.id)
                else:
                    executor.close()

                assert BrowserToolSet._shared_executor is None
                assert executor._cleanup_initiated
                assert not profile_dir.exists()
        finally:
            if BrowserToolSet._shared_executor is not None:
                BrowserToolSet._shared_executor.close()
                BrowserToolSet._shared_executor = None

    def test_close_abandons_blocked_portal_within_cleanup_timeout(
        self, caplog, tmp_path
    ):
        """When the shared portal loop is blocked inside a hung browser handler,
        close() must abandon cleanup within cleanup_timeout_seconds, log an
        error, and release _shared_executor_creation_lock and _close_lock (#7748).
        """
        import logging
        import time

        from openhands.sdk.utils.async_executor import AsyncExecutor

        mock_server = MagicMock()
        mock_server._close_all_sessions = AsyncMock()
        real_async_executor = AsyncExecutor()
        loop_blocked = threading.Event()
        release_loop = threading.Event()

        async def hung_browser_handler() -> None:
            loop_blocked.set()
            release_loop.wait(timeout=5.0)

        BrowserToolSet._shared_executor = None
        try:
            with (
                patch.object(
                    BrowserToolExecutor,
                    "_ensure_chromium_available",
                    return_value="/usr/bin/chromium",
                ),
                patch(
                    "openhands.tools.browser_use.impl.CustomBrowserUseServer",
                    return_value=mock_server,
                ),
                patch(
                    "openhands.tools.browser_use.impl.AsyncExecutor",
                    return_value=real_async_executor,
                ),
            ):
                executor = BrowserToolExecutor(cleanup_timeout_seconds=0.25)
                BrowserToolSet._shared_executor = executor

            real_async_executor.portal.start_task_soon(hung_browser_handler)
            assert loop_blocked.wait(timeout=2.0)

            start = time.monotonic()
            with caplog.at_level(logging.ERROR):
                executor.close()
            elapsed = time.monotonic() - start

            assert elapsed < 1.5, (
                f"close() stalled for {elapsed:.2f}s on blocked portal"
            )
            assert not BrowserToolSet._shared_executor_creation_lock.locked()
            assert not executor._close_lock.locked()
            assert BrowserToolSet._shared_executor is None
            assert any(record.levelno >= logging.ERROR for record in caplog.records), (
                "Expected an error log when abandoning blocked browser cleanup"
            )
        finally:
            release_loop.set()
            BrowserToolSet._shared_executor = None
            real_async_executor.close(timeout=1.0)
