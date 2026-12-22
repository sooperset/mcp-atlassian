"""Confluence ids placed in a REST path stay one encoded path segment.

The fetchers run with a real requests session; only the HTTP adapter's
``send`` is replaced, so the recorded URL is the one that would go on the wire.
"""

from __future__ import annotations

import io
import json
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import quote, urlsplit

import pytest
import requests
from fastmcp import Client
from fastmcp.client import FastMCPTransport
from fastmcp.exceptions import ToolError

from mcp_atlassian.confluence import ConfluenceConfig, ConfluenceFetcher
from mcp_atlassian.servers.confluence import confluence_mcp
from mcp_atlassian.utils.oauth import BYOAccessTokenOAuthConfig
from mcp_atlassian.utils.ssrf_adapter import SsrfPinningAdapter

Sent = list[tuple[str, str]]

_ID = "123/zz?q=1#f"
_ENC = quote(_ID, safe="")
_OAUTH_BASE = "/ex/confluence/cid-0000"


def _response(request: requests.PreparedRequest) -> Any:
    response = requests.Response()
    response.status_code = 200
    response.url = str(request.url)
    response.request = request
    response.headers["Content-Type"] = "application/json"
    response._content = json.dumps(
        {"results": [], "_links": {}, "version": {"number": 1}}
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
    """Return whether ``method`` went to exactly the ``expected`` path.

    The query string is ignored; the path itself must match in full, so an id
    that reaches the client changed (``123`` as ``1234``) does not count.
    """
    path = expected.split("?", 1)[0]
    return any(m == method and p.split("?", 1)[0] == path for m, p in wire)


def _cloud_basic() -> ConfluenceFetcher:
    return ConfluenceFetcher(
        config=ConfluenceConfig(
            url="https://example.atlassian.net/wiki",
            auth_type="basic",
            username="u@example.invalid",
            api_token="dummy",
        )
    )


def _cloud_oauth() -> ConfluenceFetcher:
    return ConfluenceFetcher(
        config=ConfluenceConfig(
            url="https://example.atlassian.net/wiki",
            auth_type="oauth",
            oauth_config=BYOAccessTokenOAuthConfig(
                cloud_id="cid-0000", access_token="dummy-token"
            ),
        )
    )


Call = Callable[[ConfluenceFetcher, str], Any]

_CASES = [
    # permissions.py
    pytest.param(
        _cloud_basic,
        lambda f, i: f.check_content_permissions(i, "acc", "read"),
        "POST",
        "/wiki/rest/api/content/{id}/permission/check",
        id="check_content_permissions",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.get_space_permissions(i),
        "GET",
        "/wiki/api/v2/spaces/{id}/permissions",
        id="get_space_permissions",
    ),
    # analytics.py
    pytest.param(
        _cloud_basic,
        lambda f, i: f.get_page_views(i, include_title=False),
        "GET",
        "/wiki/rest/api/analytics/content/{id}/views",
        id="get_page_views",
    ),
    # restrictions.py
    pytest.param(
        _cloud_basic,
        lambda f, i: f.get_page_restrictions(i),
        "GET",
        "/wiki/rest/api/content/{id}/restriction/byOperation",
        id="get_page_restrictions",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.set_page_restrictions(i, read_users=[]),
        "PUT",
        "/wiki/rest/api/content/{id}/restriction",
        id="set_page_restrictions",
    ),
    # pages.py (Cloud copy)
    pytest.param(
        _cloud_basic,
        lambda f, i: f.copy_page(i, "ALLOWED", "t"),
        "POST",
        "/wiki/rest/api/content/{id}/copy",
        id="copy_page",
    ),
    # attachments.py (upload list endpoint)
    pytest.param(
        _cloud_basic,
        lambda f, i: f._send_attachment_request(
            i, "a.txt", io.BytesIO(b"x"), None, minor_edit=False
        ),
        "POST",
        "/wiki/rest/api/content/{id}/child/attachment",
        id="upload_attachment",
    ),
    # v2_adapter.py (Cloud OAuth)
    pytest.param(
        _cloud_oauth,
        lambda f, i: f.get_page_content(i),
        "GET",
        f"{_OAUTH_BASE}/api/v2/pages/{{id}}",
        id="v2_get_page",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.get_page_content(i),
        "GET",
        "/wiki/api/v2/pages/{id}",
        id="cloud_basic_v2_get_page",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.get_page_history(i, 1),
        "GET",
        "/wiki/api/v2/pages/{id}",
        id="cloud_basic_v2_page_by_version",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f._get_page_emoji(i),
        "GET",
        "/wiki/api/v2/pages/{id}/properties",
        id="cloud_basic_v2_get_properties",
    ),
    pytest.param(
        _cloud_oauth,
        lambda f, i: f._v2_adapter.update_page(i, "t", "<p>x</p>"),
        "PUT",
        f"{_OAUTH_BASE}/api/v2/pages/{{id}}",
        id="v2_update_page",
    ),
    pytest.param(
        _cloud_oauth,
        lambda f, i: f.delete_page(i),
        "DELETE",
        f"{_OAUTH_BASE}/api/v2/pages/{{id}}",
        id="v2_delete_page",
    ),
    pytest.param(
        _cloud_oauth,
        lambda f, i: f.get_page_children(i),
        "GET",
        f"{_OAUTH_BASE}/api/v2/pages/{{id}}/direct-children",
        id="v2_direct_children",
    ),
    pytest.param(
        _cloud_oauth,
        lambda f, i: f._v2_adapter.get_footer_comments(i),
        "GET",
        f"{_OAUTH_BASE}/api/v2/pages/{{id}}/footer-comments",
        id="v2_footer_comments",
    ),
    pytest.param(
        _cloud_oauth,
        lambda f, i: f._v2_adapter.get_inline_comments(i),
        "GET",
        f"{_OAUTH_BASE}/api/v2/pages/{{id}}/inline-comments",
        id="v2_inline_comments",
    ),
    pytest.param(
        _cloud_oauth,
        lambda f, i: f.get_page_labels(i),
        "GET",
        f"{_OAUTH_BASE}/api/v2/pages/{{id}}/labels",
        id="v2_labels",
    ),
    pytest.param(
        _cloud_oauth,
        lambda f, i: f.get_page_history(i, 1),
        "GET",
        f"{_OAUTH_BASE}/api/v2/pages/{{id}}?",
        id="v2_page_by_version",
    ),
    pytest.param(
        _cloud_oauth,
        lambda f, i: f._get_page_emoji(i),
        "GET",
        f"{_OAUTH_BASE}/api/v2/pages/{{id}}/properties",
        id="v2_get_properties",
    ),
    pytest.param(
        _cloud_oauth,
        lambda f, i: f._set_page_emoji(i, None),
        "DELETE",
        f"{_OAUTH_BASE}/api/v2/pages/{{id}}/properties/emoji-title-published",
        id="v2_set_property",
    ),
    pytest.param(
        _cloud_oauth,
        lambda f, i: f.get_content_attachments(i),
        "GET",
        f"{_OAUTH_BASE}/api/v2/pages/{{id}}/attachments",
        id="v2_attachments",
    ),
    pytest.param(
        _cloud_oauth,
        lambda f, i: f._v2_adapter.get_footer_comment(i),
        "GET",
        f"{_OAUTH_BASE}/api/v2/footer-comments/{{id}}",
        id="v2_footer_comment",
    ),
    pytest.param(
        _cloud_oauth,
        lambda f, i: f._v2_adapter.get_attachment_by_id(i),
        "GET",
        f"{_OAUTH_BASE}/api/v2/attachments/{{id}}",
        id="v2_attachment_by_id",
    ),
    pytest.param(
        _cloud_oauth,
        lambda f, i: f._v2_adapter.delete_attachment(i),
        "DELETE",
        f"{_OAUTH_BASE}/api/v2/attachments/{{id}}",
        id="v2_delete_attachment",
    ),
    pytest.param(
        _cloud_oauth,
        lambda f, i: f._v2_adapter.get_page_versions_list(i),
        "GET",
        f"{_OAUTH_BASE}/api/v2/pages/{{id}}/versions",
        id="v2_versions_list",
    ),
    pytest.param(
        _cloud_oauth,
        lambda f, i: f._v2_adapter.get_page_views(i),
        "GET",
        f"{_OAUTH_BASE}/rest/api/analytics/content/{{id}}/views",
        id="v2_page_views",
    ),
]


def _run(make: Callable[[], ConfluenceFetcher], call: Call, value: str) -> None:
    try:
        call(make(), value)
    except Exception:  # noqa: BLE001 - only the wire path matters
        pass


@pytest.mark.parametrize(("make", "call", "method", "expected"), _CASES)
def test_confluence_client_sends_plain_content_id(
    wire: Sent,
    make: Callable[[], ConfluenceFetcher],
    call: Call,
    method: str,
    expected: str,
) -> None:
    _run(make, call, "123")
    prefix = expected.format(id="123")
    assert _sent(wire, method, prefix), wire


@pytest.mark.parametrize(("make", "call", "method", "expected"), _CASES)
def test_confluence_client_encodes_content_id(
    wire: Sent,
    make: Callable[[], ConfluenceFetcher],
    call: Call,
    method: str,
    expected: str,
) -> None:
    _run(make, call, _ID)
    prefix = expected.format(id=_ENC)
    assert _sent(wire, method, prefix), wire
    assert not any("/zz" in p for _, p in wire), wire


async def _call_tool(
    make: Callable[[], ConfluenceFetcher], tool: str, args: dict[str, Any]
) -> None:
    with patch(
        "mcp_atlassian.servers.confluence.get_confluence_fetcher",
        AsyncMock(return_value=make()),
    ):
        async with Client(transport=FastMCPTransport(confluence_mcp)) as client:
            try:
                await client.call_tool(tool, args)
            except ToolError:
                pass  # The canned body may not parse; only the wire path matters.


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("make", "tool", "args", "method", "expected"),
    [
        pytest.param(
            _cloud_basic,
            "check_content_permissions",
            {"content_id": _ID, "user_identifier": "acc", "operation": "read"},
            "POST",
            f"/wiki/rest/api/content/{_ENC}/permission/check",
            id="check_content_permissions",
        ),
        pytest.param(
            _cloud_oauth,
            "delete_page",
            {"page_id": _ID},
            "DELETE",
            f"{_OAUTH_BASE}/api/v2/pages/{_ENC}",
            id="delete_page",
        ),
    ],
)
async def test_confluence_tool_encodes_content_id(
    wire: Sent,
    make: Callable[[], ConfluenceFetcher],
    tool: str,
    args: dict[str, Any],
    method: str,
    expected: str,
) -> None:
    await _call_tool(make, tool, args)
    assert _sent(wire, method, expected), wire
    assert not any("/zz" in p for _, p in wire), wire


_LIBRARY_CASES = [
    pytest.param(
        lambda f, i: f.get_page_content(i),
        "GET",
        "/wiki/api/v2/pages/{id}",
        id="get_page",
    ),
    pytest.param(
        lambda f, i: f.delete_page(i),
        "DELETE",
        "/wiki/rest/api/content/{id}",
        id="delete_page",
    ),
    pytest.param(
        lambda f, i: f.get_page_labels(i),
        "GET",
        "/wiki/rest/api/content/{id}/label",
        id="get_labels",
    ),
]


@pytest.mark.parametrize(("call", "method", "expected"), _LIBRARY_CASES)
def test_confluence_library_call_sends_plain_content_id(
    wire: Sent, call: Call, method: str, expected: str
) -> None:
    _run(_cloud_basic, call, "123")
    prefix = expected.format(id="123")
    assert _sent(wire, method, prefix), wire


@pytest.mark.parametrize(("call", "method", "expected"), _LIBRARY_CASES)
def test_confluence_library_call_encodes_content_id(
    wire: Sent, call: Call, method: str, expected: str
) -> None:
    _run(_cloud_basic, call, _ID)
    prefix = expected.format(id=_ENC)
    assert _sent(wire, method, prefix), wire
    assert not any("/zz" in p for _, p in wire), wire
