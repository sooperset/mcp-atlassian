"""Tests for lifecycle management utilities."""

import asyncio
import signal
import subprocess
import sys
import threading
from collections.abc import Callable
from typing import Any
from unittest.mock import patch

import pytest

from mcp_atlassian.utils.lifecycle import (
    ensure_clean_exit,
    is_shutdown_requested,
    setup_signal_handlers,
    wait_for_shutdown_request,
)


@pytest.fixture(autouse=True)
def _isolate_shutdown_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mcp_atlassian.utils.lifecycle._shutdown_requested", False)


def _registered_handlers() -> dict[int, Callable[[int, Any], None]]:
    """Return the handlers setup_signal_handlers() registers, installing none."""
    handlers: dict[int, Callable[[int, Any], None]] = {}
    with patch("signal.signal", side_effect=handlers.__setitem__):
        setup_signal_handlers()
    return handlers


# Runs the SIGTERM handler and, between any two lines that call executes, runs
# it again, which is what Python does when a second signal arrives: the handler
# is called on the same thread before the first call goes on. Python does not
# trace a trace function, so the nested call runs through undisturbed.
_REENTER_HANDLER_AT_EVERY_LINE = """
import signal, sys
from unittest.mock import patch

from mcp_atlassian.utils.lifecycle import is_shutdown_requested, setup_signal_handlers

handlers = {}
with patch("signal.signal", side_effect=handlers.__setitem__):
    setup_signal_handlers()
handler = handlers[signal.SIGTERM]


def second_signal(frame, event, arg):
    if event == "line":
        handler(signal.SIGTERM, None)
    return second_signal


previous = sys.gettrace()
sys.settrace(second_signal)
handler(signal.SIGTERM, None)
sys.settrace(previous)

assert is_shutdown_requested()
print("handler returned")
"""


def test_signal_handler_can_be_reentered() -> None:
    """A signal that arrives while the handler runs must not deadlock it.

    A handler that takes a non-reentrant lock (``threading.Event.set()``
    does) waits forever for the lock its first call holds, and the process
    ignores everything after: stdin closing, further SIGTERMs. Clients that
    signal the process group while a launcher such as ``uvx`` forwards the
    signal send two close together. Runs in a child process so a deadlock
    ends as a timeout here.
    """
    try:
        result = subprocess.run(
            [sys.executable, "-c", _REENTER_HANDLER_AT_EVERY_LINE],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("the signal handler deadlocked when it was entered again")

    assert result.returncode == 0, result.stderr
    assert "handler returned" in result.stdout


class TestSetupSignalHandlers:
    """Test signal handler setup functionality."""

    @patch("signal.signal")
    def test_setup_signal_handlers_all_platforms(self, mock_signal):
        """Test that signal handlers are registered for all platforms."""
        setup_signal_handlers()

        # Check that SIGTERM and SIGINT handlers were registered
        assert any(call[0][0] == signal.SIGTERM for call in mock_signal.call_args_list)
        assert any(call[0][0] == signal.SIGINT for call in mock_signal.call_args_list)

        # Check that all handlers are callable
        for call in mock_signal.call_args_list:
            assert callable(call[0][1])

    def test_setup_signal_handlers_no_sigpipe(self, monkeypatch):
        """Windows has no SIGPIPE but still needs both shutdown handlers."""
        monkeypatch.delattr(signal, "SIGPIPE", raising=False)
        assert set(_registered_handlers()) == {signal.SIGTERM, signal.SIGINT}

    @patch("signal.signal")
    def test_signal_handler_function(self, mock_signal):
        """Test that the signal handler function works correctly."""
        handler = None

        # Capture the handler function
        def capture_handler(sig, func):
            nonlocal handler
            if sig == signal.SIGTERM:
                handler = func

        mock_signal.side_effect = capture_handler

        setup_signal_handlers()

        # Call the handler
        assert handler is not None
        handler(signal.SIGTERM, None)

        # Check the shutdown request was recorded instead of calling sys.exit
        assert is_shutdown_requested()

    def test_sigpipe_does_not_request_shutdown(self, monkeypatch):
        """A broken pipe on one response must not stop the server."""
        sigpipe = getattr(signal, "SIGPIPE", 13)
        monkeypatch.setattr(signal, "SIGPIPE", sigpipe, raising=False)
        handlers = _registered_handlers()
        assert handlers[sigpipe] is not handlers[signal.SIGTERM]
        handlers[sigpipe](sigpipe, None)
        assert not is_shutdown_requested()


class _StopEvent(threading.Event):
    """Notify the test once the real worker starts polling."""

    def __init__(self) -> None:
        super().__init__()
        self.polling = threading.Event()

    def wait(self, timeout: float | None = None) -> bool:
        self.polling.set()
        return super().wait(timeout)


class TestWaitForShutdownRequest:
    """Test the awaitable that the run path uses to notice a signal."""

    def test_returns_when_shutdown_requested(self):
        """The waiter returns once the signal handler records the request."""
        stop_event = _StopEvent()
        sigterm_handler = _registered_handlers()[signal.SIGTERM]

        async def scenario():
            waiter = asyncio.create_task(
                wait_for_shutdown_request(stop_event, poll_interval=0.01)
            )
            try:
                assert await asyncio.to_thread(stop_event.polling.wait, 2)
                assert not waiter.done()
                sigterm_handler(signal.SIGTERM, None)
                await asyncio.wait_for(waiter, timeout=2)
            finally:
                stop_event.set()

        asyncio.run(scenario())
        assert is_shutdown_requested()

    def test_stop_event_ends_the_wait(self):
        """A server that stops for another reason does not leave the poll running."""
        stop_event = _StopEvent()

        async def scenario():
            waiter = asyncio.create_task(
                wait_for_shutdown_request(stop_event, poll_interval=0.01)
            )
            try:
                assert await asyncio.to_thread(stop_event.polling.wait, 2)
                assert not waiter.done()
            finally:
                stop_event.set()
            await asyncio.wait_for(waiter, timeout=2)

        asyncio.run(scenario())
        assert not is_shutdown_requested()


class TestEnsureCleanExit:
    """Test the clean exit functionality."""

    @patch("sys.stderr")
    @patch("sys.stdout")
    def test_ensure_clean_exit(self, mock_stdout, mock_stderr):
        """Test that output streams are flushed on exit."""
        # Mock streams as open
        mock_stdout.closed = False
        mock_stderr.closed = False

        ensure_clean_exit()

        # Check both streams were flushed
        mock_stdout.flush.assert_called_once()
        mock_stderr.flush.assert_called_once()

    @patch("sys.stderr")
    @patch("sys.stdout")
    def test_ensure_clean_exit_closed_stdout(self, mock_stdout, mock_stderr):
        """Test that closed stdout is handled gracefully."""
        # Mock stdout as closed, stderr as open
        mock_stdout.closed = True
        mock_stderr.closed = False

        ensure_clean_exit()

        # Check stdout was not flushed
        mock_stdout.flush.assert_not_called()
        # Check stderr was still flushed
        mock_stderr.flush.assert_called_once()

    @patch("sys.stderr")
    @patch("sys.stdout")
    def test_ensure_clean_exit_closed_stderr(self, mock_stdout, mock_stderr):
        """Test that closed stderr is handled gracefully."""
        # Mock stderr as closed, stdout as open
        mock_stdout.closed = False
        mock_stderr.closed = True

        ensure_clean_exit()

        # Check stdout was flushed
        mock_stdout.flush.assert_called_once()
        # Check stderr was not flushed
        mock_stderr.flush.assert_not_called()

    @patch("sys.stderr")
    @patch("sys.stdout")
    def test_ensure_clean_exit_both_closed(self, mock_stdout, mock_stderr):
        """Test that both streams being closed is handled gracefully."""
        # Mock both streams as closed
        mock_stdout.closed = True
        mock_stderr.closed = True

        ensure_clean_exit()

        # Check neither stream was flushed
        mock_stdout.flush.assert_not_called()
        mock_stderr.flush.assert_not_called()

    @patch("sys.stderr")
    @patch("sys.stdout")
    def test_ensure_clean_exit_flush_raises_value_error(self, mock_stdout, mock_stderr):
        """Test that ValueError during flush is handled gracefully."""
        # Mock streams as open but flush raises ValueError
        mock_stdout.closed = False
        mock_stderr.closed = False
        mock_stdout.flush.side_effect = ValueError("I/O operation on closed file")
        mock_stderr.flush.side_effect = ValueError("I/O operation on closed file")

        # Should not raise exception
        ensure_clean_exit()

        # Check both streams had flush attempts
        mock_stdout.flush.assert_called_once()
        mock_stderr.flush.assert_called_once()

    @patch("sys.stderr")
    @patch("sys.stdout")
    def test_ensure_clean_exit_no_closed_attribute(self, mock_stdout, mock_stderr):
        """Test handling of streams without 'closed' attribute."""
        # Remove closed attribute to simulate non-standard streams
        if hasattr(mock_stdout, "closed"):
            delattr(mock_stdout, "closed")
        if hasattr(mock_stderr, "closed"):
            delattr(mock_stderr, "closed")

        # Should not raise exception
        ensure_clean_exit()

        # Check neither stream was flushed (no closed attribute)
        mock_stdout.flush.assert_not_called()
        mock_stderr.flush.assert_not_called()
