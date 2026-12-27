"""Confluence tool responses with the Atlassian client replaced at the HTTP edge."""

import json
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, call, patch

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp.types import BlobResourceContents, ContentBlock, EmbeddedResource, TextContent
from requests import Response
from requests.exceptions import HTTPError, ReadTimeout

if TYPE_CHECKING:
    from src.mcp_atlassian.confluence import ConfluenceConfig, ConfluenceFetcher
    from src.mcp_atlassian.exceptions import MCPAtlassianAuthenticationError
    from src.mcp_atlassian.servers import confluence
else:
    from mcp_atlassian.confluence import ConfluenceConfig, ConfluenceFetcher
    from mcp_atlassian.exceptions import MCPAtlassianAuthenticationError
    from mcp_atlassian.servers import confluence

pytestmark = pytest.mark.anyio

CLOUD = "https://example.atlassian.net/wiki"
DC = "https://example.org/confluence"


def _json(content: ContentBlock) -> Any:
    assert isinstance(content, TextContent)
    return json.loads(content.text)


@pytest.fixture
def fetcher(mock_confluence_client: MagicMock) -> ConfluenceFetcher:
    config = ConfluenceConfig(url=CLOUD, auth_type="external")
    instance = ConfluenceFetcher(config=config)
    instance.close()
    instance.confluence = mock_confluence_client
    return instance


@pytest.fixture
async def client(
    fetcher: ConfluenceFetcher, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Client]:
    monkeypatch.delenv("CONFLUENCE_SPACES_FILTER", raising=False)
    with patch.object(confluence, "get_confluence_fetcher", return_value=fetcher):
        async with Client(confluence.confluence_mcp) as connected:
            yield connected


async def test_cloud_views_without_title(
    client: Client, mock_confluence_client: MagicMock
) -> None:
    get = mock_confluence_client._session.get
    get.return_value.json.return_value = {
        "count": 8,
        "lastSeen": "2025-01-12T09:00:00Z",
    }

    result = await client.call_tool(
        "get_page_views", {"page_id": "42", "include_title": False}
    )

    assert _json(result.content[0]) == {
        "page_id": "42",
        "total_views": 8,
        "last_viewed": "2025-01-12T09:00:00+00:00",
    }
    get.assert_called_once_with(f"{CLOUD}/rest/api/analytics/content/42/views")


@pytest.mark.parametrize("failure", [HTTPError("Not found"), ReadTimeout("timed out")])
async def test_cloud_view_request_failure(
    client: Client, mock_confluence_client: MagicMock, failure: Exception
) -> None:
    mock_confluence_client._session.get.side_effect = failure
    result = await client.call_tool(
        "get_page_views", {"page_id": "42", "include_title": False}
    )
    assert _json(result.content[0]) == {
        "error": f"Failed to get page views: {failure}",
        "page_id": "42",
    }


async def test_dc_analytics_unavailable_without_request(
    client: Client, fetcher: ConfluenceFetcher, mock_confluence_client: MagicMock
) -> None:
    fetcher.config.url = DC
    result = await client.call_tool("get_page_views", {"page_id": "42"})
    data = _json(result.content[0])
    assert data["page_id"] == "42"
    assert "only available for Confluence Cloud" in data["error"]
    mock_confluence_client._session.get.assert_not_called()


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            MCPAtlassianAuthenticationError("expired"),
            {
                "error": "Authentication failed. Please check your credentials.",
                "details": "expired",
            },
        ),
        (
            ReadTimeout("read timed out"),
            {"error": "Failed to get page views: read timed out", "page_id": "42"},
        ),
    ],
)
async def test_view_failures_preserve_details(
    client: Client, fetcher: ConfluenceFetcher, error: Exception, expected: dict
) -> None:
    with patch.object(fetcher, "get_page_views", side_effect=error):
        result = await client.call_tool("get_page_views", {"page_id": "42"})
    assert _json(result.content[0]) == expected


async def test_get_page_prefers_id_even_on_failure(
    client: Client, fetcher: ConfluenceFetcher, mock_confluence_client: MagicMock
) -> None:
    fetcher.config.url = DC
    mock_confluence_client.get_page_by_id.side_effect = HTTPError("404 Not Found")

    result = await client.call_tool(
        "get_page", {"page_id": "42", "title": "Guide", "space_key": "ABC"}
    )

    assert _json(result.content[0]) == {
        "error": "Failed to retrieve page by ID '42': 404 Not Found"
    }
    mock_confluence_client.get_page_by_title.assert_not_called()


async def test_get_page_missing_title_match(
    client: Client, fetcher: ConfluenceFetcher, mock_confluence_client: MagicMock
) -> None:
    fetcher.config.url = DC
    mock_confluence_client.get_page_by_title.return_value = {"results": []}
    result = await client.call_tool("get_page", {"title": "Guide", "space_key": "ABC"})
    assert _json(result.content[0]) == {
        "error": "Page with title 'Guide' not found in space 'ABC'."
    }


async def test_get_page_empty_id_result(
    client: Client, fetcher: ConfluenceFetcher
) -> None:
    with patch.object(fetcher, "get_page_content", return_value=None):
        result = await client.call_tool("get_page", {"page_id": "42"})
    assert _json(result.content[0]) == {
        "error": "Page not found with the provided identifiers."
    }


async def test_get_page_rejects_incomplete_reference(client: Client) -> None:
    with pytest.raises(ToolError, match="both 'title' and 'space_key'"):
        await client.call_tool("get_page", {"title": "Guide"})


@pytest.mark.parametrize("status", [401, 403])
async def test_cloud_user_search_auth_error(
    client: Client, mock_confluence_client: MagicMock, status: int
) -> None:
    response = Response()
    response.status_code = status
    mock_confluence_client.get.side_effect = HTTPError(response=response)

    result = await client.call_tool("search_user", {"query": "Lee", "limit": 2})

    mock_confluence_client.get.assert_called_once_with(
        "rest/api/search/user", params={"cql": 'user.fullname ~ "Lee"', "limit": 2}
    )
    data = _json(result.content[0])
    assert data["error"] == "Authentication failed. Please check your credentials."
    assert f"Confluence API ({status})" in data["details"]


async def test_cloud_user_search_rejects_malformed_results(
    client: Client, mock_confluence_client: MagicMock
) -> None:
    mock_confluence_client.get.return_value = {"results": {}}
    result = await client.call_tool("search_user", {"query": "Lee"})
    error = _json(result.content[0])["error"]
    assert "malformed response where 'results' is not a list" in error


async def test_dc_user_search_stops_on_empty_page_with_next_link(
    client: Client, fetcher: ConfluenceFetcher, mock_confluence_client: MagicMock
) -> None:
    fetcher.config.url = DC
    mock_confluence_client.get.side_effect = [
        {"results": [{"displayName": "Sam Lee"}], "_links": {"next": "page2"}},
        {"results": [], "_links": {"next": "page3"}},
    ]

    result = await client.call_tool(
        "search_user", {"query": "lee", "group_name": "Project Team"}
    )

    assert [user["title"] for user in _json(result.content[0])] == ["Sam Lee"]
    path = "rest/api/group/Project%20Team/member"
    assert mock_confluence_client.get.call_args_list == [
        call(path, params={"start": 0, "limit": 200}),
        call(path, params={"start": 1, "limit": 200}),
    ]


async def test_bulk_download_keeps_successes_and_reports_partial_failures(
    client: Client, fetcher: ConfluenceFetcher, mock_confluence_client: MagicMock
) -> None:
    fetcher.config.url = DC
    mock_confluence_client.get_attachments_from_content.return_value = {
        "results": [
            None,
            {"title": "missing.txt"},
            {"title": "failed.txt", "_links": {"download": "/failed"}},
            {"title": "large.txt", "_links": {"download": "/large"}},
            {"title": "ok.txt", "_links": {"download": "/ok"}},
        ]
    }
    large = MagicMock()
    large.iter_content.return_value = [b"x" * 3]
    small = MagicMock()
    small.iter_content.return_value = [b"ok"]
    get = mock_confluence_client._session.get
    get.side_effect = [ReadTimeout("read timed out"), large, small]

    with patch("mcp_atlassian.utils.media.ATTACHMENT_CALL_MAX_BYTES", 2):
        result = await client.call_tool(
            "download_content_attachments", {"content_id": "42"}
        )

    summary, resource = result.content
    data = _json(summary)
    assert data["downloaded"] == 1
    missing, failed, oversized = data["failed"]
    assert missing == {"filename": "missing.txt", "error": "No download URL available"}
    assert failed == {"filename": "failed.txt", "error": "Fetch failed"}
    assert oversized["filename"] == "large.txt"
    assert "Downloaded size is 3 bytes" in oversized["error"]
    assert isinstance(resource, EmbeddedResource)
    assert isinstance(resource.resource, BlobResourceContents)
    assert str(resource.resource.uri) == "attachment:///42/ok.txt"
    assert resource.resource.blob == "b2s="
    assert get.call_args_list == [
        call(f"{DC}/{name}", stream=True) for name in ("failed", "large", "ok")
    ]
