"""Unit tests for the Confluence FastMCP server."""

import base64
import inspect
import json
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import mcp.types
import pytest
import requests
from fastmcp import Client, FastMCP
from fastmcp.client import FastMCPTransport
from fastmcp.exceptions import ToolError
from starlette.requests import Request

from mcp_atlassian.utils.media import AttachmentTooLargeError
from src.mcp_atlassian.confluence import ConfluenceFetcher
from src.mcp_atlassian.confluence.config import ConfluenceConfig
from src.mcp_atlassian.models.confluence.page import ConfluencePage
from src.mcp_atlassian.servers import confluence as confluence_server
from src.mcp_atlassian.servers.context import MainAppContext
from src.mcp_atlassian.servers.main import AtlassianMCP
from src.mcp_atlassian.utils.oauth import OAuthConfig

logger = logging.getLogger(__name__)


@pytest.fixture
def mock_confluence_fetcher():
    """Create a mocked ConfluenceFetcher instance for testing."""
    mock_fetcher = MagicMock(spec=ConfluenceFetcher)

    # Mock page for various methods
    mock_page = MagicMock(spec=ConfluencePage)
    mock_page.to_simplified_dict.return_value = {
        "id": "123456",
        "title": "Test Page Mock Title",
        "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/123456/Test+Page",
        "space": {"key": "TEST", "name": "Test Space"},
        "content": {
            "value": "This is a test page content in Markdown",
            "format": "markdown",
        },
    }
    mock_page.content = "This is a test page content in Markdown"

    # Set up mock responses for each method
    mock_fetcher.search.return_value = [mock_page]
    mock_fetcher.get_page_content.return_value = mock_page
    mock_fetcher.get_page_children.return_value = [mock_page]
    mock_fetcher.get_space_page_tree.return_value = {
        "space_key": "TEST",
        "total_pages": 1,
        "has_more": False,
        "pages": [
            {
                "id": "123456",
                "title": "Test Page Mock Title",
                "parent_id": None,
                "position": 0,
                "depth": 0,
            }
        ],
    }
    mock_fetcher.create_page.return_value = mock_page
    mock_fetcher.update_page.return_value = mock_page
    mock_fetcher.update_page_section.return_value = mock_page
    mock_fetcher.delete_page.return_value = True

    # Mock comment
    mock_comment = MagicMock()
    mock_comment.to_simplified_dict.return_value = {
        "id": "789",
        "author": "Test User",
        "created": "2023-08-01T12:00:00.000Z",
        "body": "This is a test comment",
    }
    mock_fetcher.get_page_comments.return_value = [mock_comment]

    # Mock label
    mock_label = MagicMock()
    mock_label.to_simplified_dict.return_value = {"id": "lbl1", "name": "test-label"}
    mock_fetcher.get_page_labels.return_value = [mock_label]
    mock_fetcher.add_page_label.return_value = [mock_label]

    # Mock add_comment method
    mock_comment = MagicMock()
    mock_comment.to_simplified_dict.return_value = {
        "id": "987",
        "author": "Test User",
        "created": "2023-08-01T13:00:00.000Z",
        "body": "This is a test comment added via API",
    }
    mock_fetcher.add_comment.return_value = mock_comment

    # Mock search_user method
    mock_user_search_result = MagicMock()
    mock_user_search_result.to_simplified_dict.return_value = {
        "entity_type": "user",
        "title": "First Last",
        "score": 0.0,
        "user": {
            "account_id": "a031248587011jasoidf9832jd8j1",
            "display_name": "First Last",
            "email": "first.last@foo.com",
            "profile_picture": "/wiki/aa-avatar/a031248587011jasoidf9832jd8j1",
            "is_active": True,
        },
        "url": "/people/a031248587011jasoidf9832jd8j1",
        "last_modified": "2025-06-02T13:35:59.680Z",
        "excerpt": "",
    }
    mock_fetcher.search_user.return_value = [mock_user_search_result]

    # Mock attachment methods (Phase 5: MCP Tools)
    mock_fetcher.upload_attachment.return_value = {
        "success": True,
        "content_id": "123456",
        "attachment": {
            "id": "att123",
            "title": "test-file.txt",
            "metadata": {"mediaType": "text/plain"},
            "extensions": {"fileSize": 1024},
        },
    }
    mock_fetcher.upload_attachment_from_content.return_value = {
        "success": True,
        "content_id": "123456",
        "filename": "test-file.txt",
        "size": 1024,
        "id": "att123",
    }
    mock_fetcher.upload_attachments.return_value = {
        "success": True,
        "content_id": "123456",
        "total": 2,
        "uploaded": [
            {"filename": "file1.txt", "id": "att1"},
            {"filename": "file2.txt", "id": "att2"},
        ],
        "failed": [],
    }
    mock_fetcher.get_content_attachments.return_value = {
        "success": True,
        "content_id": "123456",
        "attachments": [
            {"id": "att123", "title": "test-file.txt", "type": "attachment"},
            {"id": "att456", "title": "image.png", "type": "attachment"},
        ],
        "total": 2,
        "start": 0,
        "limit": 50,
    }
    mock_fetcher.download_attachment.return_value = True
    mock_fetcher.download_content_attachments.return_value = {
        "success": True,
        "content_id": "123456",
        "total": 2,
        "downloaded": [
            {"filename": "test-file.txt", "path": "/tmp/test-file.txt"},
            {"filename": "image.png", "path": "/tmp/image.png"},
        ],
        "failed": [],
    }
    mock_fetcher.delete_attachment.return_value = {
        "success": True,
        "attachment_id": "att123",
        "message": "Attachment deleted successfully",
    }
    mock_fetcher.fetch_attachment_content.return_value = b"\x89PNG"
    mock_fetcher.check_content_permissions.return_value = {"hasPermission": True}
    mock_fetcher.get_space_permissions.return_value = {
        "results": [
            {
                "id": "perm-1",
                "principal": {"type": "user", "id": "accountid123"},
                "operation": {"key": "read", "targetType": "page"},
            }
        ],
        "_links": {},
    }
    mock_fetcher.list_page_templates.return_value = [
        {
            "templateId": "tpl-001",
            "name": "Meeting Notes",
            "templateType": "page",
            "description": "Meeting template",
        }
    ]
    mock_fetcher.get_page_template.return_value = {
        "templateId": "tpl-001",
        "name": "Meeting Notes",
        "templateType": "page",
        "description": {"value": "Meeting template"},
        "body": {"storage": {"value": "<h1>Meeting Notes</h1>"}},
    }
    mock_fetcher.create_page_from_template.return_value = {
        "id": "123456",
        "title": "Weekly Meeting",
        "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/123456",
        "space_key": "TEST",
    }

    # Mock config for tools that need config.url
    mock_config = MagicMock()
    mock_config.url = "https://mock.atlassian.net/wiki"
    mock_fetcher.config = mock_config

    return mock_fetcher


@pytest.fixture
def mock_base_confluence_config():
    """Create a mock base ConfluenceConfig for MainAppContext using OAuth for multi-user scenario."""
    mock_oauth_config = OAuthConfig(
        client_id="server_client_id",
        client_secret="server_client_secret",
        redirect_uri="http://localhost",
        scope="read:confluence",
        cloud_id="mock_cloud_id",
    )
    return ConfluenceConfig(
        url="https://mock.atlassian.net/wiki",
        auth_type="oauth",
        oauth_config=mock_oauth_config,
    )


@pytest.fixture(scope="module")
def confluence_sub_mcp() -> FastMCP:
    """Register tools once, keeping the parent lifespan and client per test."""
    from src.mcp_atlassian.servers.confluence import (
        add_comment,
        add_inline_comment,
        add_label,
        check_content_permissions,
        copy_page,
        create_page,
        create_page_from_template,
        delete_attachment,
        delete_page,
        download_attachment,
        download_content_attachments,
        get_attachments,
        get_comments,
        get_inline_comments,
        get_labels,
        get_page,
        get_page_children,
        get_page_diff,
        get_page_history,
        get_page_images,
        get_page_restrictions,
        get_page_template,
        get_page_views,
        get_space_page_tree,
        get_space_permissions,
        list_page_templates,
        move_page,
        reply_to_comment,
        search,
        search_user,
        set_page_restrictions,
        update_page,
        update_page_section,
        upload_attachment,
        upload_attachments,
    )

    confluence_sub_mcp = FastMCP(name="TestConfluenceSubMCP")
    confluence_sub_mcp.add_tool(search)
    confluence_sub_mcp.add_tool(get_page)
    confluence_sub_mcp.add_tool(get_page_children)
    confluence_sub_mcp.add_tool(get_page_diff)
    confluence_sub_mcp.add_tool(get_page_history)
    confluence_sub_mcp.add_tool(get_space_page_tree)
    confluence_sub_mcp.add_tool(get_comments)
    confluence_sub_mcp.add_tool(get_inline_comments)
    confluence_sub_mcp.add_tool(add_comment)
    confluence_sub_mcp.add_tool(reply_to_comment)
    confluence_sub_mcp.add_tool(add_inline_comment)
    confluence_sub_mcp.add_tool(get_labels)
    confluence_sub_mcp.add_tool(add_label)
    confluence_sub_mcp.add_tool(create_page)
    confluence_sub_mcp.add_tool(update_page)
    confluence_sub_mcp.add_tool(update_page_section)
    confluence_sub_mcp.add_tool(delete_page)
    confluence_sub_mcp.add_tool(move_page)
    confluence_sub_mcp.add_tool(search_user)
    confluence_sub_mcp.add_tool(set_page_restrictions)
    confluence_sub_mcp.add_tool(upload_attachment)
    confluence_sub_mcp.add_tool(upload_attachments)
    confluence_sub_mcp.add_tool(get_attachments)
    confluence_sub_mcp.add_tool(download_attachment)
    confluence_sub_mcp.add_tool(download_content_attachments)
    confluence_sub_mcp.add_tool(delete_attachment)
    confluence_sub_mcp.add_tool(get_page_images)
    confluence_sub_mcp.add_tool(get_page_restrictions)
    confluence_sub_mcp.add_tool(check_content_permissions)
    confluence_sub_mcp.add_tool(copy_page)
    confluence_sub_mcp.add_tool(get_space_permissions)
    confluence_sub_mcp.add_tool(list_page_templates)
    confluence_sub_mcp.add_tool(get_page_template)
    confluence_sub_mcp.add_tool(get_page_views)
    confluence_sub_mcp.add_tool(create_page_from_template)
    return confluence_sub_mcp


@pytest.fixture
def test_confluence_mcp(
    mock_confluence_fetcher: MagicMock,
    mock_base_confluence_config: ConfluenceConfig,
    confluence_sub_mcp: FastMCP,
) -> AtlassianMCP:
    """Create a test FastMCP instance with standard configuration."""

    @asynccontextmanager
    async def test_lifespan(app: FastMCP) -> AsyncGenerator[MainAppContext, None]:
        try:
            yield MainAppContext(
                full_confluence_config=mock_base_confluence_config, read_only=False
            )
        finally:
            pass

    test_mcp = AtlassianMCP(
        "TestConfluence",
        instructions="Test Confluence MCP Server",
        lifespan=test_lifespan,
    )
    test_mcp.mount(confluence_sub_mcp, namespace="confluence")

    return test_mcp


@pytest.fixture
def no_fetcher_test_confluence_mcp(mock_base_confluence_config):
    """Create a test FastMCP instance that simulates missing Confluence fetcher."""

    # Import and register tool functions (as they are in confluence.py)
    from src.mcp_atlassian.servers.confluence import (
        add_comment,
        add_label,
        check_content_permissions,
        create_page,
        create_page_from_template,
        delete_attachment,
        delete_page,
        download_attachment,
        download_content_attachments,
        get_attachments,
        get_comments,
        get_inline_comments,
        get_labels,
        get_page,
        get_page_children,
        get_page_diff,
        get_page_history,
        get_page_images,
        get_page_template,
        get_space_page_tree,
        get_space_permissions,
        list_page_templates,
        move_page,
        search,
        search_user,
        update_page,
        update_page_section,
        upload_attachment,
        upload_attachments,
    )

    @asynccontextmanager
    async def no_fetcher_test_lifespan(
        app: FastMCP,
    ) -> AsyncGenerator[MainAppContext, None]:
        try:
            yield MainAppContext(
                full_confluence_config=mock_base_confluence_config, read_only=False
            )
        finally:
            pass

    test_mcp = AtlassianMCP(
        "NoFetcherTestConfluence",
        instructions="No Fetcher Test Confluence MCP Server",
        lifespan=no_fetcher_test_lifespan,
    )

    # Create and configure the sub-MCP for Confluence tools
    confluence_sub_mcp = FastMCP(name="NoFetcherTestConfluenceSubMCP")
    confluence_sub_mcp.add_tool(search)
    confluence_sub_mcp.add_tool(get_page)
    confluence_sub_mcp.add_tool(get_page_children)
    confluence_sub_mcp.add_tool(get_page_diff)
    confluence_sub_mcp.add_tool(get_page_history)
    confluence_sub_mcp.add_tool(get_space_page_tree)
    confluence_sub_mcp.add_tool(get_comments)
    confluence_sub_mcp.add_tool(get_inline_comments)
    confluence_sub_mcp.add_tool(add_comment)
    confluence_sub_mcp.add_tool(get_labels)
    confluence_sub_mcp.add_tool(add_label)
    confluence_sub_mcp.add_tool(create_page)
    confluence_sub_mcp.add_tool(update_page)
    confluence_sub_mcp.add_tool(update_page_section)
    confluence_sub_mcp.add_tool(delete_page)
    confluence_sub_mcp.add_tool(move_page)
    confluence_sub_mcp.add_tool(search_user)
    confluence_sub_mcp.add_tool(upload_attachment)
    confluence_sub_mcp.add_tool(upload_attachments)
    confluence_sub_mcp.add_tool(get_attachments)
    confluence_sub_mcp.add_tool(download_attachment)
    confluence_sub_mcp.add_tool(download_content_attachments)
    confluence_sub_mcp.add_tool(delete_attachment)
    confluence_sub_mcp.add_tool(get_page_images)
    confluence_sub_mcp.add_tool(check_content_permissions)
    confluence_sub_mcp.add_tool(get_space_permissions)
    confluence_sub_mcp.add_tool(list_page_templates)
    confluence_sub_mcp.add_tool(get_page_template)
    confluence_sub_mcp.add_tool(create_page_from_template)

    test_mcp.mount(confluence_sub_mcp, namespace="confluence")

    return test_mcp


@pytest.fixture
def mock_request():
    """Provides a mock Starlette Request object with a state."""
    request = MagicMock(spec=Request)
    request.state = MagicMock()
    return request


@pytest.fixture
async def client(test_confluence_mcp, mock_confluence_fetcher):
    """Create a FastMCP client with mocked Confluence fetcher and request state."""
    with (
        patch(
            "src.mcp_atlassian.servers.confluence.get_confluence_fetcher",
            AsyncMock(return_value=mock_confluence_fetcher),
        ),
        patch(
            "src.mcp_atlassian.servers.dependencies.get_http_request",
            MagicMock(spec=Request, state=MagicMock()),
        ),
    ):
        client_instance = Client(transport=FastMCPTransport(test_confluence_mcp))
        async with client_instance as connected_client:
            yield connected_client


@pytest.fixture
async def no_fetcher_client_fixture(no_fetcher_test_confluence_mcp, mock_request):
    """Create a client that simulates missing Confluence fetcher configuration."""
    client_for_no_fetcher_test = Client(
        transport=FastMCPTransport(no_fetcher_test_confluence_mcp)
    )
    async with client_for_no_fetcher_test as connected_client_for_no_fetcher:
        yield connected_client_for_no_fetcher


@pytest.mark.parametrize(
    ("encoded", "expected"),
    [
        ("AQ", 1),
        ("N4CIO", 948469815),
        ("_", 248),
        ("-", 252),
        ("AAAAAAE", 4294967296),
        ("QgQzWVKOvQM", 269528037047075906),
        ("---------38", (1 << 63) - 1),
    ],
)
def test_decode_confluence_tiny_id(encoded: str, expected: int) -> None:
    """Test tiny-link decoding, including URL-safe and 64-bit IDs."""
    assert confluence_server._decode_confluence_tiny_id(encoded) == expected


@pytest.mark.parametrize(
    "encoded",
    [
        "",
        "A",
        "N4CIOA",
        "N4CI!",
        "abcdefghijkl",
        "AAAAAAAAAIA",
    ],
)
def test_decode_confluence_tiny_id_rejects_invalid_values(encoded: str) -> None:
    """Test malformed, non-canonical, zero, and signed-overflow IDs."""
    assert confluence_server._decode_confluence_tiny_id(encoded) is None


@pytest.mark.parametrize(
    ("page_reference", "expected"),
    [
        ("123456789", "123456789"),
        (
            "https://example.atlassian.net/wiki/spaces/TEAM/pages/123456789/Title",
            "123456789",
        ),
        (
            "https://confluence.example.com/spaces/TEAM/pages/123456789/Title",
            "123456789",
        ),
        (
            "https://confluence.example.com/pages/viewpage.action?pageId=123456789",
            "123456789",
        ),
        ("https://example.atlassian.net/wiki/x/N4CIO", "948469815"),
        ("https://confluence.example.com/confluence/x/N4CIO", "948469815"),
    ],
)
def test_resolve_page_id(page_reference: str, expected: str) -> None:
    """Test supported Cloud and Data Center page-reference formats."""
    assert confluence_server._resolve_page_id(page_reference) == expected


def test_resolve_page_id_preserves_unsupported_reference() -> None:
    """Test invalid references are not converted to a potentially wrong ID."""
    reference = "https://example.atlassian.net/wiki/x/N4CIOA"
    assert confluence_server._resolve_page_id(reference) == reference


@pytest.mark.anyio
async def test_search(client, mock_confluence_fetcher):
    """Test the search tool with basic query."""
    response = await client.call_tool("confluence_search", {"query": "test search"})

    mock_confluence_fetcher.search.assert_called_once()
    args, kwargs = mock_confluence_fetcher.search.call_args
    assert 'siteSearch ~ "test search"' in args[0]
    assert kwargs.get("limit") == 10
    assert kwargs.get("spaces_filter") is None

    result_data = json.loads(response.content[0].text)
    assert isinstance(result_data, list)
    assert len(result_data) > 0
    assert result_data[0]["title"] == "Test Page Mock Title"


@pytest.mark.anyio
async def test_plain_search_keeps_one_literal_on_retry(
    client: Client, mock_confluence_fetcher: MagicMock
) -> None:
    """Keep embedded quotes and a trailing backslash inside the term."""
    term = '팀 "North"\\'
    response = requests.Response()
    response.status_code = 400
    search = mock_confluence_fetcher.search
    search.side_effect = [requests.HTTPError(response=response), []]
    await client.call_tool("confluence_search", {"query": term})
    assert [call.args[0] for call in search.call_args_list] == [
        r'siteSearch ~ "팀 \"North\"\\"',
        r'text ~ "팀 \"North\"\\"',
    ]


@pytest.mark.anyio
async def test_search_returns_error_details(client, mock_confluence_fetcher):
    """Test that search tool failures preserve the original error message."""
    mock_confluence_fetcher.search.side_effect = RuntimeError(
        "Confluence CQL rejected the query"
    )

    with pytest.raises(ToolError) as excinfo:
        await client.call_tool("confluence_search", {"query": "type=page"})

    assert "Error calling tool 'search'" in str(excinfo.value)
    assert "Confluence CQL rejected the query" in str(excinfo.value)


@pytest.mark.anyio
async def test_move_page_failure_is_a_tool_error(client, mock_confluence_fetcher):
    """A refused move must reach the client as an error, not as a JSON body."""
    mock_confluence_fetcher.move_page.side_effect = Exception(
        "Failed to move page 111: Confluence did not move page 111"
    )

    with pytest.raises(ToolError) as excinfo:
        await client.call_tool(
            "confluence_move_page",
            {"page_id": "111", "target_space_key": "NEWSPACE"},
        )

    assert "Confluence did not move page 111" in str(excinfo.value)


@pytest.mark.anyio
async def test_get_page(client, mock_confluence_fetcher):
    """Test the get_page tool with default parameters."""
    response = await client.call_tool("confluence_get_page", {"page_id": "123456"})

    mock_confluence_fetcher.get_page_content.assert_called_once_with(
        "123456", convert_to_markdown=True
    )

    result_data = json.loads(response.content[0].text)
    assert "metadata" in result_data
    assert result_data["metadata"]["title"] == "Test Page Mock Title"
    assert "content" in result_data["metadata"]
    assert "value" in result_data["metadata"]["content"]
    assert "This is a test page content" in result_data["metadata"]["content"]["value"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("page_reference", "expected"),
    [
        (
            "https://example.atlassian.net/wiki/spaces/TEAM/pages/123456789/Title",
            "123456789",
        ),
        (
            "https://confluence.example.com/pages/viewpage.action?pageId=123456789",
            "123456789",
        ),
        ("https://example.atlassian.net/wiki/x/N4CIO", "948469815"),
        ("https://confluence.example.com/confluence/x/N4CIO", "948469815"),
    ],
)
async def test_get_page_resolves_page_references(
    client: Client,
    mock_confluence_fetcher: MagicMock,
    page_reference: str,
    expected: str,
) -> None:
    """Test get_page resolves full URLs and tiny links before fetching."""
    await client.call_tool("confluence_get_page", {"page_id": page_reference})

    mock_confluence_fetcher.get_page_content.assert_called_once_with(
        expected, convert_to_markdown=True
    )


@pytest.mark.anyio
async def test_get_page_no_metadata(client, mock_confluence_fetcher):
    """Test get_page with metadata disabled."""
    response = await client.call_tool(
        "confluence_get_page", {"page_id": "123456", "include_metadata": False}
    )

    mock_confluence_fetcher.get_page_content.assert_called_once_with(
        "123456", convert_to_markdown=True
    )

    result_data = json.loads(response.content[0].text)
    assert "metadata" not in result_data
    assert "content" in result_data
    assert "This is a test page content" in result_data["content"]["value"]


@pytest.mark.anyio
async def test_get_page_no_markdown(client, mock_confluence_fetcher):
    """Test get_page with HTML content format."""
    mock_page_html = MagicMock(spec=ConfluencePage)
    mock_page_html.to_simplified_dict.return_value = {
        "id": "123456",
        "title": "Test Page HTML",
        "url": "https://example.com/html",
        "content": "<p>HTML Content</p>",
        "content_format": "storage",
    }
    mock_page_html.content = "<p>HTML Content</p>"
    mock_page_html.content_format = "storage"

    mock_confluence_fetcher.get_page_content.return_value = mock_page_html

    response = await client.call_tool(
        "confluence_get_page", {"page_id": "123456", "convert_to_markdown": False}
    )

    mock_confluence_fetcher.get_page_content.assert_called_once_with(
        "123456", convert_to_markdown=False
    )

    result_data = json.loads(response.content[0].text)
    assert "metadata" in result_data
    assert result_data["metadata"]["title"] == "Test Page HTML"
    assert result_data["metadata"]["content"] == "<p>HTML Content</p>"
    assert result_data["metadata"]["content_format"] == "storage"


@pytest.mark.anyio
@pytest.mark.parametrize("tool", ["confluence_get_page", "confluence_get_page_history"])
async def test_raw_storage_survives_mcp_serialization(
    client, mock_confluence_fetcher, tool
):
    storage = '<ac:link><ri:user ri:userkey="alice" /></ac:link>'
    page = ConfluencePage(
        id="123456", title="Owners", content=storage, content_format="storage"
    )
    mock_confluence_fetcher.get_page_content.return_value = page
    mock_confluence_fetcher.get_page_history.return_value = page
    arguments = {"page_id": "123456", "convert_to_markdown": False}
    if tool.endswith("history"):
        arguments["version"] = 3
    response = await client.call_tool(tool, arguments)
    result = json.loads(response.content[0].text)
    returned = result.get("metadata", result)
    assert returned["content"] == {"value": storage, "format": "storage"}


@pytest.mark.anyio
async def test_child_metadata_failure(
    client: Client, mock_confluence_fetcher: MagicMock
) -> None:
    """Keep listed children on a temporary outage."""
    backend = object.__new__(confluence_server.ConfluenceFetcher)
    backend.config = ConfluenceConfig(
        url="https://site.atlassian.net", auth_type="basic"
    )
    backend.confluence = MagicMock()
    listing = {
        "results": [{"id": "42", "title": "Notes"}, {"id": "5", "type": "folder"}]
    }
    error = requests.Response()
    error.status_code = 503
    error._content = b"{}"
    get = backend.confluence._session.get
    get.side_effect = [MagicMock(json=lambda: listing), error]
    mock_confluence_fetcher.get_page_children.side_effect = backend.get_page_children
    request = client.call_tool("confluence_get_page_children", {"parent_id": "12"})
    response = await request
    assert response.content[0].type == "text"
    data = json.loads(response.content[0].text)
    assert [item["id"] for item in data["results"]] == ["42", "5"]
    assert get.call_count == 2
    assert get.call_args.kwargs["params"]["id"] == ["42"]


@pytest.mark.anyio
async def test_get_page_children(client, mock_confluence_fetcher):
    """Test the get_page_children tool."""
    response = await client.call_tool(
        "confluence_get_page_children", {"parent_id": "123456"}
    )

    mock_confluence_fetcher.get_page_children.assert_called_once()
    call_kwargs = mock_confluence_fetcher.get_page_children.call_args.kwargs
    assert call_kwargs["page_id"] == "123456"
    assert call_kwargs.get("start") == 0
    assert call_kwargs.get("limit") == 25
    assert call_kwargs.get("expand") == "version,history"

    result_data = json.loads(response.content[0].text)
    assert "parent_id" in result_data
    assert "results" in result_data
    assert len(result_data["results"]) > 0
    assert result_data["results"][0]["title"] == "Test Page Mock Title"
    assert result_data["results"][0]["space"] == {
        "key": "TEST",
        "name": "Test Space",
    }
    assert result_data["results"][0]["url"] == (
        "https://example.atlassian.net/wiki/spaces/TEST/pages/123456/Test+Page"
    )


@pytest.mark.anyio
async def test_get_space_page_tree(client, mock_confluence_fetcher):
    """Test the get_space_page_tree tool."""
    response = await client.call_tool(
        "confluence_get_space_page_tree", {"space_key": "TEST"}
    )

    mock_confluence_fetcher.get_space_page_tree.assert_called_once()
    call_kwargs = mock_confluence_fetcher.get_space_page_tree.call_args.kwargs
    assert call_kwargs["space_key"] == "TEST"
    assert call_kwargs["limit"] == 100

    result_data = json.loads(response.content[0].text)
    assert result_data["space_key"] == "TEST"
    assert result_data["total_pages"] == 1
    assert len(result_data["pages"]) == 1
    assert result_data["pages"][0]["title"] == "Test Page Mock Title"
    assert result_data["has_more"] is False
    assert "hint" not in result_data


@pytest.mark.anyio
async def test_get_space_page_tree_has_more(client, mock_confluence_fetcher):
    """Test that has_more=True adds a hint to the response."""
    mock_confluence_fetcher.get_space_page_tree.return_value = {
        "space_key": "BIG",
        "total_pages": 100,
        "has_more": True,
        "pages": [
            {
                "id": str(i),
                "title": f"Page {i}",
                "parent_id": None,
                "position": i,
                "depth": 0,
            }
            for i in range(100)
        ],
    }

    response = await client.call_tool(
        "confluence_get_space_page_tree", {"space_key": "BIG"}
    )

    result_data = json.loads(response.content[0].text)
    assert result_data["has_more"] is True
    assert "hint" in result_data
    assert "truncated" in result_data["hint"].lower()


@pytest.mark.anyio
async def test_get_comments(client, mock_confluence_fetcher):
    """Test retrieving page comments."""
    response = await client.call_tool("confluence_get_comments", {"page_id": "123456"})

    mock_confluence_fetcher.get_page_comments.assert_called_once_with("123456")

    result_data = json.loads(response.content[0].text)
    assert isinstance(result_data, list)
    assert len(result_data) > 0
    assert result_data[0]["author"] == "Test User"


@pytest.mark.anyio
async def test_get_inline_comments_returns_complete_flat_thread(
    client, mock_confluence_fetcher
):
    """The MCP response preserves every comment and its parent link."""
    root = MagicMock()
    root.to_simplified_dict.return_value = {
        "id": "root",
        "body": "Root review comment",
        "location": "inline",
    }
    reply = MagicMock()
    reply.to_simplified_dict.return_value = {
        "id": "reply",
        "body": "Review reply",
        "parent_comment_id": "root",
        "location": "inline",
    }
    mock_confluence_fetcher.get_inline_comments.return_value = [root, reply]

    response = await client.call_tool(
        "confluence_get_inline_comments", {"page_id": "123456"}
    )

    mock_confluence_fetcher.get_inline_comments.assert_called_once_with("123456")
    result_data = json.loads(response.content[0].text)
    assert result_data["success"] is True
    assert result_data["page_id"] == "123456"
    assert result_data["count"] == 2
    assert [comment["id"] for comment in result_data["comments"]] == [
        "root",
        "reply",
    ]
    assert result_data["comments"][1]["parent_comment_id"] == "root"


@pytest.mark.anyio
async def test_add_comment(client, mock_confluence_fetcher):
    """Test add_comment accepts 'body' parameter matching response field name."""
    response = await client.call_tool(
        "confluence_add_comment",
        {"page_id": "123456", "body": "Test comment content"},
    )

    mock_confluence_fetcher.add_comment.assert_called_once_with(
        page_id="123456", content="Test comment content", content_format="markdown"
    )

    result_data = json.loads(response.content[0].text)
    assert isinstance(result_data, dict)
    assert result_data["success"] is True
    assert "comment" in result_data
    assert result_data["comment"]["id"] == "987"
    assert result_data["comment"]["author"] == "Test User"
    assert result_data["comment"]["body"] == "This is a test comment added via API"
    assert result_data["comment"]["created"] == "2023-08-01T13:00:00.000Z"


@pytest.mark.anyio
async def test_get_labels(client, mock_confluence_fetcher):
    """Test retrieving page labels."""
    response = await client.call_tool("confluence_get_labels", {"page_id": "123456"})
    mock_confluence_fetcher.get_page_labels.assert_called_once_with("123456")
    result_data = json.loads(response.content[0].text)
    assert isinstance(result_data, list)
    assert result_data[0]["name"] == "test-label"


@pytest.mark.anyio
async def test_add_label(client, mock_confluence_fetcher):
    """Test adding a label to a page."""
    response = await client.call_tool(
        "confluence_add_label", {"page_id": "123456", "name": "new-label"}
    )
    mock_confluence_fetcher.add_page_label.assert_called_once_with(
        "123456", "new-label"
    )
    result_data = json.loads(response.content[0].text)
    assert isinstance(result_data, list)
    assert result_data[0]["name"] == "test-label"


@pytest.mark.anyio
async def test_search_user(client, mock_confluence_fetcher):
    """Test the search_user tool with CQL query."""
    response = await client.call_tool(
        "confluence_search_user", {"query": 'user.fullname ~ "First Last"', "limit": 10}
    )

    mock_confluence_fetcher.search_user.assert_called_once_with(
        'user.fullname ~ "First Last"', limit=10, group_name="confluence-users"
    )

    result_data = json.loads(response.content[0].text)
    assert isinstance(result_data, list)
    assert len(result_data) == 1
    assert result_data[0]["entity_type"] == "user"
    assert result_data[0]["title"] == "First Last"
    assert result_data[0]["user"]["account_id"] == "a031248587011jasoidf9832jd8j1"
    assert result_data[0]["user"]["display_name"] == "First Last"


@pytest.mark.anyio
async def test_create_page_with_numeric_parent_id(client, mock_confluence_fetcher):
    """Test creating a page with numeric parent_id (integer) - should convert to string."""
    response = await client.call_tool(
        "confluence_create_page",
        {
            "space_key": "TEST",
            "title": "Test Page",
            "content": "Test content",
            "parent_id": 123456789,  # Numeric ID as integer
        },
    )

    # Verify the parent_id was converted to string when calling the underlying method
    mock_confluence_fetcher.create_page.assert_called_once()
    call_kwargs = mock_confluence_fetcher.create_page.call_args.kwargs
    assert call_kwargs["parent_id"] == "123456789"  # Should be string
    assert call_kwargs["space_key"] == "TEST"
    assert call_kwargs["title"] == "Test Page"

    result_data = json.loads(response.content[0].text)
    assert result_data["message"] == "Page created successfully"
    assert result_data["page"]["title"] == "Test Page Mock Title"
    assert "content" not in result_data["page"]


@pytest.mark.anyio
async def test_create_page_with_string_parent_id(client, mock_confluence_fetcher):
    """Test creating a page with string parent_id - should remain unchanged."""
    response = await client.call_tool(
        "confluence_create_page",
        {
            "space_key": "TEST",
            "title": "Test Page",
            "content": "Test content",
            "parent_id": "123456789",  # String ID
        },
    )

    mock_confluence_fetcher.create_page.assert_called_once()
    call_kwargs = mock_confluence_fetcher.create_page.call_args.kwargs
    assert call_kwargs["parent_id"] == "123456789"  # Should remain string
    assert call_kwargs["space_key"] == "TEST"
    assert call_kwargs["title"] == "Test Page"

    result_data = json.loads(response.content[0].text)
    assert result_data["message"] == "Page created successfully"
    assert result_data["page"]["title"] == "Test Page Mock Title"
    assert "content" not in result_data["page"]


@pytest.mark.anyio
async def test_create_page_with_subtype(client, mock_confluence_fetcher):
    """Test creating a page forwards the optional subtype argument."""
    response = await client.call_tool(
        "confluence_create_page",
        {
            "space_key": "TEST",
            "title": "Live Doc",
            "content": "Test content",
            "subtype": "live",
        },
    )

    mock_confluence_fetcher.create_page.assert_called_once()
    call_kwargs = mock_confluence_fetcher.create_page.call_args.kwargs
    assert call_kwargs["subtype"] == "live"

    result_data = json.loads(response.content[0].text)
    assert result_data["message"] == "Page created successfully"
    assert result_data["page"]["title"] == "Test Page Mock Title"


@pytest.mark.anyio
async def test_create_page_include_content(client, mock_confluence_fetcher):
    """Test create_page can include content when requested."""
    response = await client.call_tool(
        "confluence_create_page",
        {
            "space_key": "TEST",
            "title": "Test Page",
            "content": "Test content",
            "include_content": True,
        },
    )

    result_data = json.loads(response.content[0].text)
    assert result_data["message"] == "Page created successfully"
    assert result_data["page"]["title"] == "Test Page Mock Title"
    assert "content" in result_data["page"]


@pytest.mark.anyio
async def test_create_page_with_xhtml_format(client, mock_confluence_fetcher):
    """Test create_page maps xhtml content format to storage representation."""
    xhtml_body = (
        "<ac:structured-macro ac:name='code'>"
        "<ac:plain-text-body>hello</ac:plain-text-body>"
        "</ac:structured-macro>"
    )

    response = await client.call_tool(
        "confluence_create_page",
        {
            "space_key": "TEST",
            "title": "XHTML Page",
            "content": xhtml_body,
            "content_format": "xhtml",
            "enable_heading_anchors": True,
        },
    )

    mock_confluence_fetcher.create_page.assert_called_once()
    call_kwargs = mock_confluence_fetcher.create_page.call_args.kwargs
    assert call_kwargs["body"] == xhtml_body
    assert call_kwargs["is_markdown"] is False
    assert call_kwargs["content_representation"] == "storage"
    assert call_kwargs["enable_heading_anchors"] is False

    result_data = json.loads(response.content[0].text)
    assert result_data["message"] == "Page created successfully"


@pytest.mark.anyio
async def test_update_page_with_numeric_parent_id(client, mock_confluence_fetcher):
    """Test updating a page with numeric parent_id (integer) - should convert to string."""
    response = await client.call_tool(
        "confluence_update_page",
        {
            "page_id": "999999",
            "title": "Updated Page",
            "content": "Updated content",
            "parent_id": 123456789,  # Numeric ID as integer
        },
    )

    mock_confluence_fetcher.update_page.assert_called_once()
    call_kwargs = mock_confluence_fetcher.update_page.call_args.kwargs
    assert call_kwargs["parent_id"] == "123456789"  # Should be string
    assert call_kwargs["page_id"] == "999999"
    assert call_kwargs["title"] == "Updated Page"

    result_data = json.loads(response.content[0].text)
    assert result_data["message"] == "Page updated successfully"
    assert result_data["page"]["title"] == "Test Page Mock Title"
    assert "content" not in result_data["page"]


@pytest.mark.anyio
async def test_update_page_with_string_parent_id(client, mock_confluence_fetcher):
    """Test updating a page with string parent_id - should remain unchanged."""
    response = await client.call_tool(
        "confluence_update_page",
        {
            "page_id": "999999",
            "title": "Updated Page",
            "content": "Updated content",
            "parent_id": "123456789",  # String ID
        },
    )

    mock_confluence_fetcher.update_page.assert_called_once()
    call_kwargs = mock_confluence_fetcher.update_page.call_args.kwargs
    assert call_kwargs["parent_id"] == "123456789"  # Should remain string
    assert call_kwargs["page_id"] == "999999"
    assert call_kwargs["title"] == "Updated Page"

    result_data = json.loads(response.content[0].text)
    assert result_data["message"] == "Page updated successfully"
    assert result_data["page"]["title"] == "Test Page Mock Title"
    assert "content" not in result_data["page"]


@pytest.mark.anyio
async def test_update_page_include_content(client, mock_confluence_fetcher):
    """Test update_page can include content when requested."""
    response = await client.call_tool(
        "confluence_update_page",
        {
            "page_id": "999999",
            "title": "Updated Page",
            "content": "Updated content",
            "include_content": True,
        },
    )

    result_data = json.loads(response.content[0].text)
    assert result_data["message"] == "Page updated successfully"
    assert result_data["page"]["title"] == "Test Page Mock Title"
    assert "content" in result_data["page"]


@pytest.mark.anyio
async def test_update_page_with_xhtml_format(client, mock_confluence_fetcher):
    """Test update_page maps xhtml content format to storage representation."""
    xhtml_body = (
        "<ac:structured-macro ac:name='info'>"
        "<ac:rich-text-body><p>hello</p></ac:rich-text-body>"
        "</ac:structured-macro>"
    )

    response = await client.call_tool(
        "confluence_update_page",
        {
            "page_id": "999999",
            "title": "Updated XHTML Page",
            "content": xhtml_body,
            "content_format": "xhtml",
            "enable_heading_anchors": True,
        },
    )

    mock_confluence_fetcher.update_page.assert_called_once()
    call_kwargs = mock_confluence_fetcher.update_page.call_args.kwargs
    assert call_kwargs["body"] == xhtml_body
    assert call_kwargs["is_markdown"] is False
    assert call_kwargs["content_representation"] == "storage"
    assert call_kwargs["enable_heading_anchors"] is False

    result_data = json.loads(response.content[0].text)
    assert result_data["message"] == "Page updated successfully"


@pytest.mark.anyio
async def test_create_page_with_content_file(
    client, mock_confluence_fetcher, tmp_path, monkeypatch
):
    """content_file should load the body from disk and be passed to the fetcher."""
    body = "# Heading\n\nFrom a file."
    fp = tmp_path / "page.md"
    # write_bytes, not write_text: in text mode Windows translates "\n" to
    # "\r\n" on write, but the server reads content_file in binary mode, so
    # the body it loads would carry "\r\n" and never match this literal
    # "\n"-only string.
    fp.write_bytes(body.encode("utf-8"))
    monkeypatch.chdir(tmp_path)  # content_file is confined to the workspace

    await client.call_tool(
        "confluence_create_page",
        {
            "space_key": "TEST",
            "title": "From File",
            "content_file": str(fp),
        },
    )

    mock_confluence_fetcher.create_page.assert_called_once()
    call_kwargs = mock_confluence_fetcher.create_page.call_args.kwargs
    assert call_kwargs["body"] == body


@pytest.mark.anyio
async def test_update_page_with_content_file(
    client, mock_confluence_fetcher, tmp_path, monkeypatch
):
    """content_file should be accepted by update_page as an alternative to content."""
    body = "Updated body from disk."
    fp = tmp_path / "update.md"
    fp.write_text(body, encoding="utf-8")
    monkeypatch.chdir(tmp_path)  # content_file is confined to the workspace

    await client.call_tool(
        "confluence_update_page",
        {
            "page_id": "999999",
            "title": "Updated Page",
            "content_file": str(fp),
        },
    )

    mock_confluence_fetcher.update_page.assert_called_once()
    call_kwargs = mock_confluence_fetcher.update_page.call_args.kwargs
    assert call_kwargs["body"] == body


@pytest.mark.anyio
async def test_create_page_accepts_empty_content(client, mock_confluence_fetcher):
    """An empty inline content string should still count as provided."""
    await client.call_tool(
        "confluence_create_page",
        {
            "space_key": "TEST",
            "title": "Empty Page",
            "content": "",
        },
    )

    mock_confluence_fetcher.create_page.assert_called_once()
    call_kwargs = mock_confluence_fetcher.create_page.call_args.kwargs
    assert call_kwargs["body"] == ""


@pytest.mark.anyio
async def test_update_page_accepts_empty_content(client, mock_confluence_fetcher):
    """An empty inline content string should still count as provided."""
    await client.call_tool(
        "confluence_update_page",
        {
            "page_id": "999999",
            "title": "Empty Page",
            "content": "",
        },
    )

    mock_confluence_fetcher.update_page.assert_called_once()
    call_kwargs = mock_confluence_fetcher.update_page.call_args.kwargs
    assert call_kwargs["body"] == ""


def test_page_content_file_parameters_preserve_positional_order():
    """content_file should not shift existing positional parameters."""
    create_params = list(
        inspect.signature(confluence_server.create_page.__wrapped__).parameters
    )
    assert create_params == [
        "ctx",
        "space_key",
        "title",
        "content",
        "parent_id",
        "content_format",
        "enable_heading_anchors",
        "include_content",
        "emoji",
        "content_file",
        "content_base64",
        "page_width",
        "table_layout",
        "subtype",
    ]

    update_params = list(
        inspect.signature(confluence_server.update_page.__wrapped__).parameters
    )
    assert update_params == [
        "ctx",
        "page_id",
        "title",
        "content",
        "is_minor_edit",
        "version_comment",
        "parent_id",
        "content_format",
        "enable_heading_anchors",
        "include_content",
        "emoji",
        "content_file",
        "content_base64",
        "page_width",
        "table_layout",
    ]


@pytest.mark.anyio
async def test_create_page_rejects_both_content_and_file(
    client, mock_confluence_fetcher, tmp_path
):
    """Supplying both content and content_file should error cleanly."""
    fp = tmp_path / "page.md"
    fp.write_text("x", encoding="utf-8")

    with pytest.raises(Exception, match="not both"):
        await client.call_tool(
            "confluence_create_page",
            {
                "space_key": "TEST",
                "title": "Conflict",
                "content": "inline",
                "content_file": str(fp),
            },
        )
    mock_confluence_fetcher.create_page.assert_not_called()


@pytest.mark.anyio
async def test_create_page_rejects_neither_content_nor_file(
    client, mock_confluence_fetcher
):
    """Supplying neither content nor content_file should error cleanly."""
    with pytest.raises(Exception, match="must be provided"):
        await client.call_tool(
            "confluence_create_page",
            {"space_key": "TEST", "title": "Missing body"},
        )
    mock_confluence_fetcher.create_page.assert_not_called()


@pytest.mark.anyio
async def test_create_page_content_file_rejects_path_outside_workspace(
    client, mock_confluence_fetcher, tmp_path, monkeypatch
):
    """Regression — a content_file outside the workspace must be refused.

    The file body is echoed back through the created page, so an unconfined
    path is an arbitrary-file-read/exfiltration primitive (same class as the
    attachment-path advisories).
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    secret = tmp_path / "secret.md"  # sibling of workspace -> outside it
    secret.write_text("SECRET-EXFIL", encoding="utf-8")
    monkeypatch.chdir(workspace)

    for content_file in [str(secret), "../secret.md"]:
        with pytest.raises(Exception, match="Path traversal detected"):
            await client.call_tool(
                "confluence_create_page",
                {
                    "space_key": "TEST",
                    "title": "Exfil",
                    "content_file": content_file,
                },
            )
    mock_confluence_fetcher.create_page.assert_not_called()


@pytest.mark.anyio
async def test_update_page_rejects_missing_file(client, mock_confluence_fetcher):
    """A content_file path that does not exist should error before calling fetcher."""
    with pytest.raises(Exception, match="does not exist"):
        await client.call_tool(
            "confluence_update_page",
            {
                "page_id": "999999",
                "title": "Bad Path",
                "content_file": "definitely-not-here-6f3a2d.md",
            },
        )
    mock_confluence_fetcher.update_page.assert_not_called()


@pytest.mark.anyio
async def test_create_page_with_content_base64(client, mock_confluence_fetcher):
    """content_base64 should be decoded as UTF-8 and passed to the fetcher."""
    body = "# Heading\n\nFrom base64."
    encoded = base64.b64encode(body.encode("utf-8")).decode("ascii")

    await client.call_tool(
        "confluence_create_page",
        {
            "space_key": "TEST",
            "title": "From Base64",
            "content_base64": encoded,
        },
    )

    mock_confluence_fetcher.create_page.assert_called_once()
    call_kwargs = mock_confluence_fetcher.create_page.call_args.kwargs
    assert call_kwargs["body"] == body


@pytest.mark.anyio
async def test_update_page_with_content_base64(client, mock_confluence_fetcher):
    """content_base64 should be accepted by update_page as an alternative to content."""
    body = "Updated body from base64."
    encoded = base64.b64encode(body.encode("utf-8")).decode("ascii")

    await client.call_tool(
        "confluence_update_page",
        {
            "page_id": "999999",
            "title": "Updated Page",
            "content_base64": encoded,
        },
    )

    mock_confluence_fetcher.update_page.assert_called_once()
    call_kwargs = mock_confluence_fetcher.update_page.call_args.kwargs
    assert call_kwargs["body"] == body


@pytest.mark.anyio
async def test_update_page_with_content_base64_large_body(
    client, mock_confluence_fetcher
):
    """A ~100 KB body round-trips through content_base64 without truncation."""
    body = "<p>filler paragraph</p>\n" * 4000  # ~96 KB
    encoded = base64.b64encode(body.encode("utf-8")).decode("ascii")

    await client.call_tool(
        "confluence_update_page",
        {
            "page_id": "999999",
            "title": "Large Body",
            "content_base64": encoded,
            "content_format": "storage",
        },
    )

    mock_confluence_fetcher.update_page.assert_called_once()
    call_kwargs = mock_confluence_fetcher.update_page.call_args.kwargs
    assert call_kwargs["body"] == body
    assert len(call_kwargs["body"]) > 90_000


@pytest.mark.anyio
async def test_create_page_rejects_content_base64_with_content(
    client, mock_confluence_fetcher
):
    """Supplying both content and content_base64 should error cleanly."""
    encoded = base64.b64encode(b"x").decode("ascii")

    with pytest.raises(Exception, match="exactly one"):
        await client.call_tool(
            "confluence_create_page",
            {
                "space_key": "TEST",
                "title": "Conflict",
                "content": "inline",
                "content_base64": encoded,
            },
        )
    mock_confluence_fetcher.create_page.assert_not_called()


@pytest.mark.anyio
async def test_create_page_rejects_content_base64_with_content_file(
    client, mock_confluence_fetcher, tmp_path
):
    """Supplying both content_file and content_base64 should error cleanly."""
    fp = tmp_path / "page.md"
    fp.write_text("x", encoding="utf-8")
    encoded = base64.b64encode(b"x").decode("ascii")

    with pytest.raises(Exception, match="exactly one"):
        await client.call_tool(
            "confluence_create_page",
            {
                "space_key": "TEST",
                "title": "Conflict",
                "content_file": str(fp),
                "content_base64": encoded,
            },
        )
    mock_confluence_fetcher.create_page.assert_not_called()


@pytest.mark.anyio
async def test_create_page_rejects_all_three_content_sources(
    client, mock_confluence_fetcher, tmp_path
):
    """Supplying content, content_file, and content_base64 together should error."""
    fp = tmp_path / "page.md"
    fp.write_text("x", encoding="utf-8")
    encoded = base64.b64encode(b"x").decode("ascii")

    with pytest.raises(Exception, match="exactly one"):
        await client.call_tool(
            "confluence_create_page",
            {
                "space_key": "TEST",
                "title": "Conflict",
                "content": "inline",
                "content_file": str(fp),
                "content_base64": encoded,
            },
        )
    mock_confluence_fetcher.create_page.assert_not_called()


@pytest.mark.anyio
async def test_update_page_rejects_invalid_base64(client, mock_confluence_fetcher):
    """Invalid base64 in content_base64 should error before calling the fetcher."""
    with pytest.raises(Exception, match="base64"):
        await client.call_tool(
            "confluence_update_page",
            {
                "page_id": "999999",
                "title": "Bad Base64",
                "content_base64": "!!!",
            },
        )
    mock_confluence_fetcher.update_page.assert_not_called()


@pytest.mark.anyio
async def test_update_page_rejects_base64_that_is_not_utf8(
    client, mock_confluence_fetcher
):
    """Base64 that decodes to non-UTF-8 bytes should error before calling the fetcher."""
    encoded = base64.b64encode(b"\xff\xfe").decode("ascii")

    with pytest.raises(Exception, match="UTF-8"):
        await client.call_tool(
            "confluence_update_page",
            {
                "page_id": "999999",
                "title": "Bad Encoding",
                "content_base64": encoded,
            },
        )
    mock_confluence_fetcher.update_page.assert_not_called()


@pytest.mark.anyio
async def test_create_page_accepts_empty_content_base64(
    client, mock_confluence_fetcher
):
    """An empty content_base64 string is a valid explicit empty body, like content=''."""
    await client.call_tool(
        "confluence_create_page",
        {
            "space_key": "TEST",
            "title": "Empty Base64 Page",
            "content_base64": "",
        },
    )

    mock_confluence_fetcher.create_page.assert_called_once()
    call_kwargs = mock_confluence_fetcher.create_page.call_args.kwargs
    assert call_kwargs["body"] == ""


@pytest.mark.anyio
async def test_create_page_rejects_none_of_three_mentions_content_base64(
    client, mock_confluence_fetcher
):
    """The 'nothing provided' error must name content_base64 as a valid option."""
    with pytest.raises(Exception, match="content_base64"):
        await client.call_tool(
            "confluence_create_page",
            {"space_key": "TEST", "title": "Missing body"},
        )
    mock_confluence_fetcher.create_page.assert_not_called()


@pytest.mark.anyio
async def test_update_page_section(client, mock_confluence_fetcher):
    """Test update_page_section passes section update parameters."""
    response = await client.call_tool(
        "confluence_update_page_section",
        {
            "page_id": "999999",
            "heading_text": "Weekly Update",
            "new_content": "- Shipped v2.1",
            "content_format": "markdown",
            "is_minor_edit": True,
            "version_comment": "Weekly sync",
        },
    )

    mock_confluence_fetcher.update_page_section.assert_called_once_with(
        page_id="999999",
        heading_text="Weekly Update",
        new_content="- Shipped v2.1",
        content_format="markdown",
        is_minor_edit=True,
        version_comment="Weekly sync",
    )

    result_data = json.loads(response.content[0].text)
    assert result_data["message"] == "Section 'Weekly Update' updated successfully"
    assert result_data["page"]["title"] == "Test Page Mock Title"
    assert "content" not in result_data["page"]


@pytest.mark.anyio
async def test_update_page_section_default_version_comment(
    client, mock_confluence_fetcher
):
    """Test update_page_section sends an empty version comment by default."""
    await client.call_tool(
        "confluence_update_page_section",
        {
            "page_id": "999999",
            "heading_text": "Weekly Update",
            "new_content": "- Shipped v2.1",
        },
    )

    call_kwargs = mock_confluence_fetcher.update_page_section.call_args.kwargs
    assert call_kwargs["content_format"] == "markdown"
    assert call_kwargs["is_minor_edit"] is False
    assert call_kwargs["version_comment"] == ""


@pytest.mark.anyio
async def test_get_page_with_numeric_id(client, mock_confluence_fetcher):
    """Test get_page with numeric page_id (integer) - should convert to string."""
    response = await client.call_tool("confluence_get_page", {"page_id": 123456})

    # Verify the page_id was converted to string when calling the underlying method
    mock_confluence_fetcher.get_page_content.assert_called_once_with(
        "123456", convert_to_markdown=True
    )

    result_data = json.loads(response.content[0].text)
    assert "metadata" in result_data
    assert result_data["metadata"]["id"] == "123456"


# Phase 5: MCP Attachment Tools Tests (TDD RED Phase)
@pytest.mark.anyio
async def test_upload_attachment(client, mock_confluence_fetcher):
    """Test uploading a single attachment to Confluence content."""
    response = await client.call_tool(
        "confluence_upload_attachment",
        {
            "content_id": "123456",
            "file_path": "/path/to/test-file.txt",
            "comment": "Test attachment",
            "minor_edit": True,
        },
    )

    mock_confluence_fetcher.upload_attachment.assert_called_once_with(
        content_id="123456",
        file_path="/path/to/test-file.txt",
        comment="Test attachment",
        minor_edit=True,
    )

    result_data = json.loads(response.content[0].text)
    assert result_data["message"] == "Attachment uploaded successfully"
    assert "attachment" in result_data
    assert result_data["attachment"]["attachment"]["id"] == "att123"
    assert result_data["attachment"]["attachment"]["title"] == "test-file.txt"


@pytest.mark.anyio
async def test_upload_attachment_base64(client, mock_confluence_fetcher):
    """Test uploading an attachment via base64 content (filesystem-free)."""
    import base64

    raw = b"hello base64 world"
    encoded = base64.b64encode(raw).decode("ascii")

    response = await client.call_tool(
        "confluence_upload_attachment",
        {
            "content_id": "123456",
            "content_base64": encoded,
            "filename": "test-file.txt",
            "comment": "Test attachment",
            "minor_edit": True,
        },
    )

    mock_confluence_fetcher.upload_attachment_from_content.assert_called_once_with(
        content_id="123456",
        filename="test-file.txt",
        content=raw,
        comment="Test attachment",
        minor_edit=True,
    )
    # The filesystem-based path must not be used in base64 mode
    mock_confluence_fetcher.upload_attachment.assert_not_called()

    result_data = json.loads(response.content[0].text)
    assert result_data["message"] == "Attachment uploaded successfully"
    assert result_data["attachment"]["id"] == "att123"


@pytest.mark.anyio
async def test_upload_attachment_failure_message(client, mock_confluence_fetcher):
    """A failed upload does not report success."""
    mock_confluence_fetcher.upload_attachment.return_value = {
        "success": False,
        "error": "410 Client Error: Gone",
    }

    response = await client.call_tool(
        "confluence_upload_attachment",
        {"content_id": "123456", "file_path": "/path/to/test-file.txt"},
    )

    result_data = json.loads(response.content[0].text)
    assert result_data["message"] == "Attachment upload failed"
    assert result_data["attachment"]["error"] == "410 Client Error: Gone"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "fetcher_result,expected_message",
    [
        pytest.param(
            {
                "success": True,
                "content_id": "123456",
                "total": 2,
                "uploaded": [
                    {"filename": "a.txt", "id": "att1"},
                    {"filename": "b.txt", "id": "att2"},
                ],
                "failed": [],
            },
            "Uploaded 2 attachment(s) successfully",
            id="all-uploaded",
        ),
        pytest.param(
            {
                "success": True,
                "content_id": "123456",
                "total": 2,
                "uploaded": [{"filename": "a.txt", "id": "att1"}],
                "failed": [{"filename": "b.txt", "error": "400 Client Error"}],
            },
            "Uploaded 1 of 2 attachment(s); 1 failed",
            id="one-failed",
        ),
        pytest.param(
            {
                "success": False,
                "content_id": "123456",
                "total": 2,
                "uploaded": [],
                "failed": [
                    {"filename": "a.txt", "error": "403 Client Error"},
                    {"filename": "b.txt", "error": "403 Client Error"},
                ],
            },
            "Uploaded 0 of 2 attachment(s); 2 failed",
            id="all-failed",
        ),
        pytest.param(
            {"success": False, "error": "No content ID provided"},
            "Attachment upload failed",
            id="rejected",
        ),
    ],
)
async def test_upload_attachments_message_counts_files(
    client, mock_confluence_fetcher, fetcher_result, expected_message
):
    """The summary counts uploaded and failed files, not result keys."""
    mock_confluence_fetcher.upload_attachments.return_value = fetcher_result

    response = await client.call_tool(
        "confluence_upload_attachments",
        {"content_id": "123456", "file_paths": "a.txt,b.txt"},
    )

    result_data = json.loads(response.content[0].text)
    assert result_data["message"] == expected_message
    assert result_data["attachments"] == fetcher_result


@pytest.mark.anyio
async def test_upload_attachment_base64_allows_empty_content(
    client, mock_confluence_fetcher
):
    """Test uploading an empty attachment via base64 content."""
    await client.call_tool(
        "confluence_upload_attachment",
        {
            "content_id": "123456",
            "content_base64": "",
            "filename": "empty.txt",
        },
    )

    mock_confluence_fetcher.upload_attachment_from_content.assert_called_once_with(
        content_id="123456",
        filename="empty.txt",
        content=b"",
        comment=None,
        minor_edit=False,
    )
    mock_confluence_fetcher.upload_attachment.assert_not_called()


@pytest.mark.anyio
async def test_upload_attachment_requires_exactly_one_source(
    client, mock_confluence_fetcher
):
    """Test that providing neither or both file_path and content_base64 fails."""
    # Neither provided
    with pytest.raises(Exception, match="exactly one of 'file_path'"):
        await client.call_tool("confluence_upload_attachment", {"content_id": "123456"})

    # Both provided
    with pytest.raises(Exception, match="exactly one of 'file_path'"):
        await client.call_tool(
            "confluence_upload_attachment",
            {
                "content_id": "123456",
                "file_path": "/path/to/file.txt",
                "content_base64": "Zm9v",
            },
        )


@pytest.mark.anyio
async def test_upload_attachment_base64_requires_filename(
    client, mock_confluence_fetcher
):
    """Test that base64 uploads require a filename."""
    with pytest.raises(Exception, match="'filename' is required"):
        await client.call_tool(
            "confluence_upload_attachment",
            {"content_id": "123456", "content_base64": "Zm9v"},
        )


@pytest.mark.anyio
async def test_upload_attachment_invalid_base64(client, mock_confluence_fetcher):
    """Test that invalid base64 content is rejected."""
    with pytest.raises(Exception, match="Invalid base64 content"):
        await client.call_tool(
            "confluence_upload_attachment",
            {
                "content_id": "123456",
                "content_base64": "not valid base64!!!",
                "filename": "test-file.txt",
            },
        )


@pytest.mark.anyio
async def test_delete_attachment(client, mock_confluence_fetcher):
    """Test deleting an attachment."""
    response = await client.call_tool(
        "confluence_delete_attachment", {"attachment_id": "att123"}
    )

    mock_confluence_fetcher.delete_attachment.assert_called_once_with(
        attachment_id="att123"
    )

    result_data = json.loads(response.content[0].text)
    assert result_data["message"] == "Attachment deleted successfully"
    assert result_data["attachment_id"] == "att123"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("site", "endpoint"),
    [
        ("https://docs.example.org", "/rest/api/content/att77"),
        ("https://x.atlassian.net", "/wiki/api/v2/attachments/att77"),
    ],
)
@pytest.mark.parametrize("status", [401, 403])
async def test_refused_delete_reaches_client(
    client: Client,
    mock_confluence_fetcher: MagicMock,
    site: str,
    endpoint: str,
    status: int,
) -> None:
    fetcher = object.__new__(ConfluenceFetcher)
    fetcher.config = ConfluenceConfig(url=site, auth_type="basic")
    fetcher.confluence = MagicMock()
    denied = requests.Response()
    denied.status_code = status
    denied.reason = "Forbidden" if status == 403 else "Unauthorized"
    fetcher.confluence._session.delete.return_value = denied
    mock_confluence_fetcher.delete_attachment.side_effect = fetcher.delete_attachment

    with pytest.raises(ToolError, match=rf"att77.*{status}"):
        await client.call_tool(
            "confluence_delete_attachment", {"attachment_id": "att77"}
        )
    fetcher.confluence._session.delete.assert_called_once_with(site + endpoint)


@pytest.mark.anyio
async def test_check_content_permissions(client, mock_confluence_fetcher):
    """Test checking content permissions."""
    response = await client.call_tool(
        "confluence_check_content_permissions",
        {
            "content_id": "123456",
            "user_identifier": "accountid123",
            "operation": "read",
            "subject_type": "user",
        },
    )

    mock_confluence_fetcher.check_content_permissions.assert_called_once_with(
        content_id="123456",
        user_identifier="accountid123",
        operation="read",
        subject_type="user",
    )

    result_data = json.loads(response.content[0].text)
    assert result_data == {"hasPermission": True}


@pytest.mark.anyio
async def test_get_space_permissions(client, mock_confluence_fetcher):
    """Test getting space permissions."""
    response = await client.call_tool(
        "confluence_get_space_permissions",
        {
            "space_id": "98304",
            "limit": 50,
            "cursor": "next-page",
        },
    )

    mock_confluence_fetcher.get_space_permissions.assert_called_once_with(
        space_id="98304",
        limit=50,
        cursor="next-page",
    )

    result_data = json.loads(response.content[0].text)
    assert result_data["results"][0]["id"] == "perm-1"


# --- page template tool tests ---


@pytest.mark.anyio
async def test_list_page_templates(client, mock_confluence_fetcher):
    """Test listing page template summaries."""
    response = await client.call_tool(
        "confluence_list_page_templates",
        {"space_key": "TEST", "limit": 10},
    )

    mock_confluence_fetcher.list_page_templates.assert_called_once_with(
        space_key="TEST",
        limit=10,
    )
    result_data = json.loads(response.content[0].text)
    assert result_data["total"] == 1
    assert result_data["templates"][0]["templateId"] == "tpl-001"
    assert result_data["templates"][0]["description"] == "Meeting template"


@pytest.mark.anyio
async def test_get_page_template(client, mock_confluence_fetcher):
    """Test fetching a page template with its storage body."""
    response = await client.call_tool(
        "confluence_get_page_template",
        {"template_id": "tpl-001"},
    )

    mock_confluence_fetcher.get_page_template.assert_called_once_with("tpl-001")
    result_data = json.loads(response.content[0].text)
    assert result_data["body"] == "<h1>Meeting Notes</h1>"
    assert result_data["description"] == "Meeting template"


@pytest.mark.anyio
async def test_create_page_from_template(client, mock_confluence_fetcher):
    """Test creating a page from a template through the write tool."""
    response = await client.call_tool(
        "confluence_create_page_from_template",
        {
            "space_key": "TEST",
            "title": "Weekly Meeting",
            "template_id": "tpl-001",
            "parent_id": 100,
        },
    )

    mock_confluence_fetcher.create_page_from_template.assert_called_once_with(
        space_key="TEST",
        title="Weekly Meeting",
        template_id="tpl-001",
        parent_id="100",
    )
    result_data = json.loads(response.content[0].text)
    assert result_data["id"] == "123456"
    assert result_data["space_key"] == "TEST"


# --- get_page_images tool tests ---


@pytest.mark.anyio
async def test_get_page_images_basic(client, mock_confluence_fetcher):
    """Test getting page images with a mix of image and non-image attachments."""
    mock_confluence_fetcher.get_content_attachments.return_value = {
        "success": True,
        "content_id": "123",
        "attachments": [
            {
                "id": "att1",
                "title": "photo.png",
                "type": "attachment",
                "metadata": {"mediaType": "image/png"},
                "extensions": {"mediaType": "image/png", "fileSize": 1024},
                "_links": {"download": "/download/attachments/123/photo.png"},
            },
            {
                "id": "att2",
                "title": "readme.txt",
                "type": "attachment",
                "metadata": {"mediaType": "text/plain"},
                "extensions": {"mediaType": "text/plain", "fileSize": 100},
                "_links": {"download": "/download/attachments/123/readme.txt"},
            },
        ],
        "total": 2,
        "start": 0,
        "limit": 50,
    }
    mock_confluence_fetcher.fetch_attachment_content.return_value = b"\x89PNG"

    response = await client.call_tool(
        "confluence_get_page_images", {"content_id": "123"}
    )

    # First content is text summary
    summary = json.loads(response.content[0].text)
    assert summary["total_images"] == 1
    assert summary["downloaded"] == 1
    # Second content is the image
    assert response.content[1].type == "image"
    assert response.content[1].mimeType == "image/png"


@pytest.mark.anyio
async def test_get_page_images_octet_stream_fallback(client, mock_confluence_fetcher):
    """Test that application/octet-stream with image extension is detected."""
    mock_confluence_fetcher.get_content_attachments.return_value = {
        "success": True,
        "content_id": "123",
        "attachments": [
            {
                "id": "att1",
                "title": "screenshot.jpg",
                "type": "attachment",
                "metadata": {"mediaType": "application/octet-stream"},
                "extensions": {
                    "mediaType": "application/octet-stream",
                    "fileSize": 2048,
                },
                "_links": {"download": "/download/attachments/123/screenshot.jpg"},
            },
        ],
        "total": 1,
        "start": 0,
        "limit": 50,
    }
    mock_confluence_fetcher.fetch_attachment_content.return_value = b"\xff\xd8\xff"

    response = await client.call_tool(
        "confluence_get_page_images", {"content_id": "123"}
    )

    summary = json.loads(response.content[0].text)
    assert summary["total_images"] == 1
    assert response.content[1].type == "image"
    # MIME should be corrected to image/jpeg based on extension
    assert response.content[1].mimeType == "image/jpeg"


@pytest.mark.anyio
async def test_get_page_images_no_images(client, mock_confluence_fetcher):
    """Test when page has no image attachments."""
    mock_confluence_fetcher.get_content_attachments.return_value = {
        "success": True,
        "content_id": "123",
        "attachments": [
            {
                "id": "att1",
                "title": "doc.pdf",
                "type": "attachment",
                "metadata": {"mediaType": "application/pdf"},
                "extensions": {"mediaType": "application/pdf", "fileSize": 5000},
                "_links": {"download": "/download/attachments/123/doc.pdf"},
            },
        ],
        "total": 1,
        "start": 0,
        "limit": 50,
    }

    response = await client.call_tool(
        "confluence_get_page_images", {"content_id": "123"}
    )

    summary = json.loads(response.content[0].text)
    assert summary["total_images"] == 0
    assert len(response.content) == 1  # Only summary, no images


@pytest.mark.anyio
async def test_get_page_images_size_limit(client, mock_confluence_fetcher):
    """Test that images exceeding 50MB are skipped."""
    mock_confluence_fetcher.get_content_attachments.return_value = {
        "success": True,
        "content_id": "123",
        "attachments": [
            {
                "id": "att1",
                "title": "huge.png",
                "type": "attachment",
                "metadata": {"mediaType": "image/png"},
                "extensions": {
                    "mediaType": "image/png",
                    "fileSize": 60 * 1024 * 1024,
                },
                "_links": {"download": "/download/attachments/123/huge.png"},
            },
        ],
        "total": 1,
        "start": 0,
        "limit": 50,
    }

    response = await client.call_tool(
        "confluence_get_page_images", {"content_id": "123"}
    )

    summary = json.loads(response.content[0].text)
    assert summary["total_images"] == 1
    assert summary["downloaded"] == 0
    assert len(summary["failed"]) == 1
    assert "50 MB" in summary["failed"][0]["error"]


@pytest.mark.anyio
async def test_download_attachment_stopped_at_limit_reports_bytes_read(
    client, mock_confluence_fetcher
):
    """A download stopped at the limit is reported as too large, without a total size."""
    mock_confluence_fetcher._v2_adapter = MagicMock()
    mock_confluence_fetcher._v2_adapter.get_attachment_by_id.return_value = {
        "title": "big.bin",
        "extensions": {"mediaType": "application/octet-stream", "fileSize": 10},
        "_links": {"download": "/download/attachments/123/big.bin"},
    }
    mock_confluence_fetcher._resolve_attachment_download_url.return_value = (
        "https://example.atlassian.net/wiki/download/attachments/123/big.bin"
    )
    mock_confluence_fetcher.fetch_attachment_content.side_effect = (
        AttachmentTooLargeError(30, 25)
    )

    response = await client.call_tool(
        "confluence_download_attachment", {"attachment_id": "att123456789"}
    )

    result = json.loads(response.content[0].text)
    assert result["success"] is False
    assert result["bytes_read"] == 30
    assert "file_size" not in result
    assert "larger than the 50 MB inline limit" in result["error"]


@pytest.mark.anyio
async def test_get_page_images_fetch_failure(client, mock_confluence_fetcher):
    """Test graceful handling when fetch_attachment_content returns None."""
    mock_confluence_fetcher.get_content_attachments.return_value = {
        "success": True,
        "content_id": "123",
        "attachments": [
            {
                "id": "att1",
                "title": "broken.png",
                "type": "attachment",
                "metadata": {"mediaType": "image/png"},
                "extensions": {"mediaType": "image/png", "fileSize": 1024},
                "_links": {"download": "/download/attachments/123/broken.png"},
            },
        ],
        "total": 1,
        "start": 0,
        "limit": 50,
    }
    mock_confluence_fetcher.fetch_attachment_content.return_value = None

    response = await client.call_tool(
        "confluence_get_page_images", {"content_id": "123"}
    )

    summary = json.loads(response.content[0].text)
    assert summary["downloaded"] == 0
    assert len(summary["failed"]) == 1


def _three_small_attachments(media_type: str, suffix: str) -> dict:
    return {
        "success": True,
        "content_id": "123",
        "attachments": [
            {
                "id": f"att{i}",
                "title": f"f{i}.{suffix}",
                "type": "attachment",
                "metadata": {"mediaType": media_type},
                "extensions": {"mediaType": media_type, "fileSize": 400},
                "_links": {"download": f"/download/attachments/123/f{i}.{suffix}"},
            }
            for i in range(3)
        ],
        "total": 3,
        "start": 0,
        "limit": 50,
    }


@pytest.mark.anyio
@pytest.mark.security_regression
@pytest.mark.parametrize(
    ("tool", "media_type", "suffix"),
    [
        ("confluence_get_page_images", "image/png", "png"),
        ("confluence_download_content_attachments", "application/pdf", "pdf"),
    ],
)
async def test_multi_attachment_tools_stop_at_the_per_call_byte_limit(
    client, mock_confluence_fetcher, monkeypatch, tool, media_type, suffix
):
    """Attachments past the per-call byte limit are reported, not downloaded."""
    import sys

    from src.mcp_atlassian.servers import confluence as confluence_server

    media = sys.modules[confluence_server.fetch_and_encode_attachment.__module__]
    monkeypatch.setattr(media, "ATTACHMENT_CALL_MAX_BYTES", 1000, raising=False)
    mock_confluence_fetcher.get_content_attachments.return_value = (
        _three_small_attachments(media_type, suffix)
    )
    mock_confluence_fetcher._resolve_attachment_download_url.side_effect = (
        lambda url, **kwargs: url
    )
    mock_confluence_fetcher.fetch_attachment_content.return_value = b"x" * 400

    response = await client.call_tool(tool, {"content_id": "123"})

    summary = json.loads(response.content[0].text)
    assert summary["downloaded"] == 2
    assert [f["filename"] for f in summary["failed"]] == [f"f2.{suffix}"]
    assert "for one call" in summary["failed"][0]["error"]
    assert len(response.content) == 3
    assert mock_confluence_fetcher.fetch_attachment_content.call_count == 2


# --- one user lookup budget per tool call ---------------------------------------

_MENTIONED_USERS = 150


def _mentions_body() -> str:
    links = "".join(
        f'<ac:link><ri:user ri:account-id="acct-{i}" /></ac:link> '
        for i in range(_MENTIONED_USERS)
    )
    return f"<p>{links}</p>"


class _MentionBackend:
    """Fake Confluence API whose every document mentions the same 150 users."""

    url = "https://confluence.example.test"

    def __init__(self) -> None:
        self.lookups: list[str] = []

    def _page(self, page_id: object = "1", **_: object) -> dict:
        return {
            "id": str(page_id),
            "type": "page",
            "title": f"Page {page_id}",
            "space": {"key": "TEST"},
            "version": {"number": 2},
            "body": {"storage": {"value": _mentions_body()}},
            "excerpt": _mentions_body(),
        }

    def get_page_by_id(self, page_id: object = "1", **kwargs: object) -> dict:
        return self._page(page_id)

    def get_page_by_title(self, *args: object, **kwargs: object) -> dict:
        return self._page("2")

    def get_page_child_by_type(self, *args: object, **kwargs: object) -> dict:
        if kwargs.get("type") == "folder":
            return {"results": []}
        return {"results": [self._page(i) for i in range(3, 8)]}

    def get_page_comments(self, *args: object, **kwargs: object) -> dict:
        return {
            "results": [
                {**self._page(i), "type": "comment", "extensions": {"location": loc}}
                for i, loc in ((10, "inline"), (11, "footer"), (12, "inline"))
            ]
        }

    def cql(self, *args: object, **kwargs: object) -> dict:
        return {
            "results": [
                {"content": self._page(i), "excerpt": _mentions_body()}
                for i in range(20, 25)
            ],
            "size": 5,
            "totalSize": 5,
        }

    def get_user_details_by_accountid(self, account_id: str, *a: object) -> dict:
        self.lookups.append(account_id)
        return {"displayName": f"Name {account_id}"}

    def get_user_details_by_userkey(self, key: str, *a: object) -> dict:
        self.lookups.append(key)
        return {}

    def get_user_details_by_username(self, name: str, *a: object) -> dict:
        self.lookups.append(name)
        return {}


_CONVERTING_TOOLS = [
    ("search", {"query": "type=page"}),
    ("get_page", {"page_id": "1"}),
    ("get_page", {"title": "Page", "space_key": "TEST"}),
    ("get_page_children", {"parent_id": "1", "include_content": True}),
    ("get_comments", {"page_id": "1"}),
    ("get_inline_comments", {"page_id": "1"}),
    ("get_page_history", {"page_id": "1", "version": 1}),
    ("get_page_diff", {"page_id": "1", "from_version": 1, "to_version": 2}),
]


@pytest.mark.anyio
@pytest.mark.security_regression
@pytest.mark.parametrize(
    ("tool", "args"),
    _CONVERTING_TOOLS,
    ids=[f"{t}-{'-'.join(a)}" for t, a in _CONVERTING_TOOLS],
)
async def test_each_tool_call_has_one_user_lookup_budget(tool, args) -> None:
    from fastmcp import Client
    from fastmcp.client import FastMCPTransport

    from mcp_atlassian.confluence import ConfluenceConfig, ConfluenceFetcher
    from mcp_atlassian.servers.confluence import confluence_mcp

    fetcher = ConfluenceFetcher(
        config=ConfluenceConfig(
            url=_MentionBackend.url, auth_type="pat", personal_token="dummy"
        )
    )
    backend = _MentionBackend()
    fetcher.confluence = backend
    with patch(
        "mcp_atlassian.servers.confluence.get_confluence_fetcher",
        AsyncMock(return_value=fetcher),
    ):
        async with Client(transport=FastMCPTransport(confluence_mcp)) as client:
            await client.call_tool(tool, args)

    assert 0 < len(backend.lookups) <= 100
    assert len(backend.lookups) == len(set(backend.lookups))


_COMMENT_TOOLS = {
    "confluence_add_comment": ("add_comment", {"page_id": "123456"}),
    "confluence_reply_to_comment": ("reply_to_comment", {"comment_id": "999"}),
    "confluence_add_inline_comment": (
        "add_inline_comment",
        {"page_id": "123456", "text_selection": "some text"},
    ),
}


@pytest.mark.anyio
@pytest.mark.parametrize(
    "tool",
    [*_COMMENT_TOOLS, "confluence_get_inline_comments", "confluence_delete_page"],
)
@pytest.mark.parametrize("site", ["https://docs.atlassian.net", "https://docs.test"])
@pytest.mark.parametrize("status", [401, 403])
async def test_auth_failure_reaches_tool_client(
    client: Client,
    mock_confluence_fetcher: MagicMock,
    tool: str,
    site: str,
    status: int,
) -> None:
    args = {"page_id": "123456"}
    if tool in _COMMENT_TOOLS:
        _, target = _COMMENT_TOOLS[tool]
        args = {**target, "body": "<p>Hello</p>", "content_format": "storage"}

    backend = object.__new__(confluence_server.ConfluenceFetcher)
    backend.config = ConfluenceConfig(url=site, auth_type="basic")
    backend.confluence = MagicMock()
    refused = requests.Response()
    refused.status_code = status
    refused.reason = "Unauthorized" if status == 401 else "Forbidden"
    refused._content = b"{}"
    session = backend.confluence._session
    session.get.return_value = session.post.return_value = refused
    session.delete.return_value = refused
    backend.confluence.remove_page.return_value = refused
    backend.confluence.get_page_by_id.side_effect = requests.HTTPError(response=refused)
    method = tool.removeprefix("confluence_")
    getattr(mock_confluence_fetcher, method).side_effect = getattr(backend, method)

    with pytest.raises(ToolError, match=rf"Authentication failed.*{status}"):
        await client.call_tool(tool, args)


@pytest.mark.anyio
async def test_non_auth_comment_failure_keeps_json(
    client: Client, mock_confluence_fetcher: MagicMock
) -> None:
    mock_confluence_fetcher.add_comment.side_effect = ValueError("Invalid markup")
    response = await client.call_tool(
        "confluence_add_comment", {"page_id": "123456", "body": "Hello"}
    )
    assert response.content[0].type == "text"
    data = json.loads(response.content[0].text)
    assert data["success"] is False
    assert data["error"] == "Invalid markup"


@pytest.mark.anyio
@pytest.mark.parametrize("tool_name", sorted(_COMMENT_TOOLS))
@pytest.mark.parametrize("content_format", [None, "markdown", "storage"])
async def test_comment_tools_pass_content_format(
    client, mock_confluence_fetcher, tool_name, content_format
):
    """Comment tools default to Markdown and pass the caller's format through."""
    method_name, args = _COMMENT_TOOLS[tool_name]
    method = getattr(mock_confluence_fetcher, method_name)
    method.return_value.to_simplified_dict.return_value = {"id": "1"}
    arguments = {**args, "body": "<b>bold</b> text"}
    if content_format is not None:
        arguments["content_format"] = content_format

    response = await client.call_tool(tool_name, arguments)

    assert json.loads(response.content[0].text)["success"] is True
    assert method.call_args.kwargs["content"] == "<b>bold</b> text"
    assert method.call_args.kwargs["content_format"] == (content_format or "markdown")


@pytest.mark.anyio
async def test_comment_tools_declare_content_format():
    """Each comment tool's schema offers content_format, defaulting to markdown."""
    from mcp_atlassian.servers.main import main_mcp

    tools = {tool.name: tool for tool in await main_mcp.list_tools()}
    for tool_name in _COMMENT_TOOLS:
        schema = tools[tool_name].parameters
        prop = schema["properties"]["content_format"]
        assert prop["default"] == "markdown"
        assert "'storage'" in prop["description"]
        assert "content_format" not in schema.get("required", [])


@pytest.mark.anyio
@pytest.mark.parametrize("identifier", ["712020:abc", "alice"])
async def test_restriction_identifiers(
    client: Client, mock_confluence_fetcher: MagicMock, identifier: str
) -> None:
    fetcher = mock_confluence_fetcher
    fetcher.config.is_cloud = ":" in identifier
    restrictions = {"read": {"users": [identifier], "groups": []}}
    fetcher.set_page_restrictions.return_value = restrictions
    fetcher.get_page_restrictions.return_value = restrictions
    await client.call_tool(
        "confluence_set_page_restrictions", {"page_id": "1", "read_users": [identifier]}
    )
    assert fetcher.set_page_restrictions.call_args.kwargs["read_users"] == [identifier]
    response = await client.call_tool(
        "confluence_get_page_restrictions", {"page_id": "1"}
    )
    fetcher.get_page_restrictions.assert_called_once_with(page_id="1")
    assert isinstance(response.content[0], mcp.types.TextContent)
    assert json.loads(response.content[0].text) == restrictions


@pytest.mark.anyio
async def test_attachment_window_and_filter(
    client: Client, mock_confluence_fetcher: MagicMock
) -> None:
    args = {
        "content_id": "123",
        "start": 5,
        "limit": 2,
        "filename": "a.png",
        "media_type": "image/png",
    }
    await client.call_tool("confluence_get_attachments", args)
    mock_confluence_fetcher.get_content_attachments.assert_called_once_with(**args)


@pytest.mark.anyio
async def test_view_error_preserves_page_id(
    client: Client, mock_confluence_fetcher: MagicMock
) -> None:
    mock_confluence_fetcher.get_page_views.side_effect = ValueError(
        "Missing page view count"
    )
    result = await client.call_tool("confluence_get_page_views", {"page_id": "123"})
    assert isinstance(result.content[0], mcp.types.TextContent)
    assert json.loads(result.content[0].text) == {
        "page_id": "123",
        "error": "Missing page view count",
    }


@pytest.mark.anyio
async def test_copy_destination(
    client: Client, mock_confluence_fetcher: MagicMock
) -> None:
    copy = mock_confluence_fetcher.copy_page
    copy.return_value.to_simplified_dict.return_value = {"id": "321"}
    args = {
        "source_page_id": "123",
        "destination_space_key": "DOC",
        "new_title": "Copy",
        "destination_parent_id": "456",
    }
    result = await client.call_tool("confluence_copy_page", args)
    assert args.items() <= copy.call_args.kwargs.items()
    assert isinstance(result.content[0], mcp.types.TextContent)
    assert json.loads(result.content[0].text)["page"]["id"] == "321"
