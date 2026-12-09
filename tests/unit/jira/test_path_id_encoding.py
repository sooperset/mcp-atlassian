"""Jira board and sprint ids placed in a REST path stay one encoded path segment.

The fetcher runs with a real requests session; only the HTTP adapter's
``send`` is replaced, so the recorded URL is the one that would go on the wire.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import patch
from urllib.parse import quote, urlsplit

import pytest
import requests

from mcp_atlassian.jira import JiraConfig, JiraFetcher
from mcp_atlassian.utils.ssrf_adapter import SsrfPinningAdapter

Sent = list[tuple[str, str]]

_ID = "1/zz?q=1#f"
_ENC = quote(_ID, safe="")


def _response(request: requests.PreparedRequest) -> Any:
    response = requests.Response()
    response.status_code = 200
    response.url = str(request.url)
    response.request = request
    response.headers["Content-Type"] = "application/json"
    response._content = json.dumps(
        {"values": [], "issues": [], "total": 0, "id": 1, "name": "s"}
    ).encode()
    return response


@pytest.fixture
def wire() -> Iterator[Sent]:
    sent: Sent = []

    def send(self: Any, request: Any, **kwargs: Any) -> Any:
        target = urlsplit(request.url)
        path = target.path + (f"?{target.query}" if target.query else "")
        sent.append((request.method, path))
        return _response(request)

    with patch.object(SsrfPinningAdapter, "send", send):
        yield sent


def _sent(wire: Sent, method: str, expected: str) -> bool:
    """Return whether ``method`` went to exactly the ``expected`` path."""
    return any(m == method and p.split("?", 1)[0] == expected for m, p in wire)


def _cloud_basic() -> JiraFetcher:
    return JiraFetcher(
        config=JiraConfig(
            url="https://example.atlassian.net",
            auth_type="basic",
            username="u@example.invalid",
            api_token="dummy",
        )
    )


Call = Callable[[JiraFetcher, str], Any]

_CASES = [
    pytest.param(
        lambda f, i: f.get_all_sprints_from_board(i),
        "GET",
        "/rest/agile/1.0/board/{id}/sprint",
        id="sprints_from_board",
    ),
    pytest.param(
        lambda f, i: f.get_board_issues(i, "project = PROJ"),
        "GET",
        "/rest/agile/1.0/board/{id}/issue",
        id="board_issues",
    ),
    pytest.param(
        lambda f, i: f.update_sprint(i, "s", None, None, None, None),
        "POST",
        "/rest/agile/1.0/sprint/{id}",
        id="update_sprint",
    ),
    pytest.param(
        lambda f, i: f.add_issues_to_sprint(i, ["PROJ-1"]),
        "POST",
        "/rest/agile/1.0/sprint/{id}/issue",
        id="add_issues_to_sprint",
    ),
]


def _run(call: Call, value: str) -> None:
    try:
        call(_cloud_basic(), value)
    except Exception:  # noqa: BLE001 - only the wire path matters
        pass


@pytest.mark.parametrize(("call", "method", "expected"), _CASES)
def test_jira_agile_call_sends_plain_id(
    wire: Sent, call: Call, method: str, expected: str
) -> None:
    _run(call, "1")
    assert _sent(wire, method, expected.format(id="1")), wire


@pytest.mark.parametrize(("call", "method", "expected"), _CASES)
def test_jira_agile_call_encodes_id(
    wire: Sent, call: Call, method: str, expected: str
) -> None:
    _run(call, _ID)
    assert _sent(wire, method, expected.format(id=_ENC)), wire
    assert not any("/zz" in p for _, p in wire), wire
