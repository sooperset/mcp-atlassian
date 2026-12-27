"""OAuth callback outcomes without a listener, browser or real delays."""

from unittest.mock import Mock

import pytest

from src.mcp_atlassian.utils import oauth_setup


@pytest.mark.parametrize("error", [None, "access_denied"])
def test_wait_observes_callback_result(
    monkeypatch: pytest.MonkeyPatch, error: str | None
) -> None:
    def receive(_: int) -> None:
        oauth_setup.callback_received = True
        oauth_setup.callback_error = error

    monkeypatch.setattr(oauth_setup, "callback_received", False)
    monkeypatch.setattr(oauth_setup, "callback_error", None)
    clock = Mock()
    clock.time.side_effect = [10, 10]
    clock.sleep.side_effect = receive
    monkeypatch.setattr(oauth_setup, "time", clock)
    assert oauth_setup.wait_for_callback(timeout=1) is (error is None)
    clock.sleep.assert_called_once_with(1)


def test_callback_timeout_stops_at_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(oauth_setup, "callback_received", False)
    clock = Mock()
    clock.time.side_effect = [10, 10, 11]
    monkeypatch.setattr(oauth_setup, "time", clock)
    assert oauth_setup.wait_for_callback(timeout=1) is False
    clock.sleep.assert_called_once_with(1)
