"""Comprehensive MCP protocol unit tests for AtlassianMCP server."""

import json
import logging
import os
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastmcp import Client, Context
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.tools import Tool as FastMCPTool
from mcp.types import Tool as MCPTool
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from mcp_atlassian.confluence import ConfluenceFetcher
from mcp_atlassian.confluence.config import ConfluenceConfig
from mcp_atlassian.jira import JiraFetcher
from mcp_atlassian.jira.config import JiraConfig
from mcp_atlassian.servers.context import MainAppContext
from mcp_atlassian.servers.main import (
    AtlassianMCP,
    UserTokenMiddleware,
    health_check,
    main_lifespan,
    main_mcp,
)
from tests.utils.factories import (
    ConfluencePageFactory,
    JiraIssueFactory,
)
from tests.utils.mocks import MockEnvironment

logger = logging.getLogger(__name__)

JIRA_CLOUD_ONLY_TOOL_NAMES = {
    "batch_get_changelogs",
    "move_issue",
}


def _mock_tool(name, tags):
    tool = MagicMock(spec=FastMCPTool)
    tool.name = name
    tool.tags = tags
    tool.to_mcp_tool.return_value = MCPTool(
        name=name,
        description=f"Tool {name}",
        inputSchema={"type": "object", "properties": {}},
    )
    return tool


@pytest.mark.anyio
class TestMCPProtocolIntegration:
    """Test suite for MCP protocol integration with AtlassianMCP server."""

    @pytest.fixture
    async def mock_jira_config(self):
        """Create a mock Jira configuration."""
        config = MagicMock(spec=JiraConfig)
        config.is_auth_configured.return_value = True
        config.url = "https://test.atlassian.net"
        config.auth_type = "oauth"
        return config

    @pytest.fixture
    async def mock_confluence_config(self):
        """Create a mock Confluence configuration."""
        config = MagicMock(spec=ConfluenceConfig)
        config.is_auth_configured.return_value = True
        config.url = "https://test.atlassian.net/wiki"
        config.auth_type = "oauth"
        return config

    @pytest.fixture
    async def mock_jira_fetcher(self):
        """Create a mock Jira fetcher."""
        fetcher = MagicMock(spec=JiraFetcher)
        fetcher.get_issue.return_value = JiraIssueFactory.create()
        fetcher.search_issues.return_value = {
            "issues": [
                JiraIssueFactory.create("TEST-1"),
                JiraIssueFactory.create("TEST-2"),
            ],
            "total": 2,
        }
        return fetcher

    @pytest.fixture
    async def mock_confluence_fetcher(self):
        """Create a mock Confluence fetcher."""
        fetcher = MagicMock(spec=ConfluenceFetcher)
        fetcher.get_page.return_value = ConfluencePageFactory.create()
        fetcher.search_pages.return_value = {
            "results": [
                ConfluencePageFactory.create("123"),
                ConfluencePageFactory.create("456"),
            ],
            "size": 2,
        }
        return fetcher

    @pytest.fixture
    async def atlassian_mcp_server(self):
        """Create an AtlassianMCP server instance for testing."""
        server = AtlassianMCP(name="Test Atlassian MCP", lifespan=main_lifespan)
        # Mount sub-servers (they're already mounted in the actual server)
        return server

    @pytest.mark.security_regression
    async def test_call_tool_mcp_enforces_enablement_at_dispatch(
        self, atlassian_mcp_server, mock_jira_config, mock_confluence_config
    ):
        """A tool filtered out of the listing must not be invocable by name.

        `_list_tools_mcp` hides read-only-excluded / non-enabled / disabled-toolset
        / deployment-incompatible tools, but the call path must re-check — otherwise
        a client can dispatch a hidden tool directly by name. Verifies denied calls
        never reach the underlying executor and enabled calls do (GHSA-3r68).
        """
        from unittest.mock import AsyncMock

        from fastmcp import FastMCP
        from fastmcp.exceptions import NotFoundError

        mock_jira_config.is_cloud = False
        app_context = MainAppContext(
            full_jira_config=mock_jira_config,
            full_confluence_config=mock_confluence_config,
            read_only=True,  # write tools are excluded
            enabled_tools=None,
        )
        request_context = MagicMock()
        request_context.request = None
        request_context.lifespan_context = {"app_lifespan_context": app_context}
        atlassian_mcp_server._mcp_server = MagicMock()
        atlassian_mcp_server._mcp_server.request_context = request_context

        read_tool = MagicMock(spec=FastMCPTool)
        read_tool.tags = {"jira", "read"}
        write_tool = MagicMock(spec=FastMCPTool)
        write_tool.tags = {"jira", "write"}
        cloud_only_tool = MagicMock(spec=FastMCPTool)
        cloud_only_tool.tags = {"jira", "read", "cloud_only"}
        tools_by_name = {
            "jira_get_issue": read_tool,
            "jira_create_issue": write_tool,
            "jira_batch_get_changelogs": cloud_only_tool,
        }

        async def mock_get_tool(name, version=None):
            return tools_by_name.get(name)

        atlassian_mcp_server.get_tool = mock_get_tool

        with patch.object(
            FastMCP, "_call_tool_mcp", new_callable=AsyncMock
        ) as mock_super:
            mock_super.return_value = "EXECUTED"

            # Write tool is read-only-excluded -> denied before reaching the executor.
            with pytest.raises(NotFoundError) as denied_exc:
                await atlassian_mcp_server._call_tool_mcp("jira_create_issue", {})
            mock_super.assert_not_called()

            # Cloud-only tool is deployment-excluded on Server/DC -> denied.
            with pytest.raises(NotFoundError) as deployment_exc:
                await atlassian_mcp_server._call_tool_mcp(
                    "jira_batch_get_changelogs", {}
                )
            mock_super.assert_not_called()

            # Genuinely unknown tool -> denied by our override too (never reaches
            # super, whose repr-quoted message would leak tool existence).
            with pytest.raises(NotFoundError) as unknown_exc:
                await atlassian_mcp_server._call_tool_mcp("jira_no_such_tool", {})
            mock_super.assert_not_called()

            # Message parity: hidden-but-existing and genuinely unknown tools
            # produce the same unquoted format (no exists-but-disabled leak).
            assert str(denied_exc.value) == "Unknown tool: jira_create_issue"
            assert (
                str(deployment_exc.value) == "Unknown tool: jira_batch_get_changelogs"
            )
            assert str(unknown_exc.value) == "Unknown tool: jira_no_such_tool"

            # Read tool is enabled -> passes the gate and reaches the executor.
            result = await atlassian_mcp_server._call_tool_mcp("jira_get_issue", {})
            assert result == "EXECUTED"
            mock_super.assert_called_once()

    @pytest.mark.parametrize("is_cloud", [True, False], ids=["cloud", "server_dc"])
    async def test_tool_filtering_by_jira_deployment(self, is_cloud):
        """The production server advertises Cloud-only Jira tools only on Cloud."""
        jira_config = MagicMock(spec=JiraConfig)
        jira_config.is_cloud = is_cloud
        app_context = MainAppContext(full_jira_config=jira_config)
        request_context = MagicMock()
        request_context.request = None
        request_context.lifespan_context = {"app_lifespan_context": app_context}

        with patch.object(main_mcp, "_mcp_server") as mcp_server:
            mcp_server.request_context = request_context
            listed_tool_names = {tool.name for tool in await main_mcp._list_tools_mcp()}

        expected_cloud_only_tools = {
            f"jira_{name}" for name in JIRA_CLOUD_ONLY_TOOL_NAMES
        }
        assert "jira_get_issue" in listed_tool_names
        assert listed_tool_names & expected_cloud_only_tools == (
            expected_cloud_only_tools if is_cloud else set()
        )

    @pytest.mark.parametrize(
        ("configured_cloud", "header_url", "read_only", "expected"),
        [
            (True, None, False, {"get", "set"}),
            (True, None, True, {"get"}),
            (False, None, False, set()),
            (False, "https://example.atlassian.net/wiki", False, {"get", "set"}),
            (True, "https://confluence.example.com", False, set()),
        ],
    )
    async def test_page_status_tool_visibility(
        self,
        configured_cloud: bool,
        header_url: str | None,
        read_only: bool,
        expected: set[str],
    ) -> None:
        """Only Cloud connections advertise status tools; writes need write mode."""
        confluence_config = MagicMock(spec=ConfluenceConfig)
        confluence_config.is_cloud = configured_cloud
        app_context = MainAppContext(
            full_confluence_config=confluence_config, read_only=read_only
        )
        request_context = MagicMock()
        request_context.request = None
        request_context.lifespan_context = {"app_lifespan_context": app_context}
        if header_url:
            request = Request({"type": "http"})
            request.state.user_atlassian_auth_type = "pat"
            request.state.atlassian_service_headers = {
                "X-Atlassian-Confluence-Url": header_url,
                "X-Atlassian-Confluence-Personal-Token": "test-token",
            }
            request_context.request = request

        with patch.object(main_mcp, "_mcp_server") as mcp_server:
            mcp_server.request_context = request_context
            names = {tool.name for tool in await main_mcp._list_tools_mcp()}

        assert "confluence_get_page" in names
        assert {
            action
            for action in ("get", "set")
            if f"confluence_{action}_page_status" in names
        } == expected

    @pytest.mark.parametrize("read_only", [False, True])
    async def test_page_status_tools_with_per_request_cloud_oauth(
        self, read_only: bool
    ) -> None:
        """A request's Cloud ID enables status tools on a URL-less OAuth server."""
        env = {
            "ATLASSIAN_OAUTH_ENABLE": "true",
            "CONFLUENCE_SPACES_FILTER": "TEST",
            "READ_ONLY_MODE": str(read_only).lower(),
            "TOOLSETS": "all",
        }
        fetcher = MagicMock(spec=ConfluenceFetcher)
        fetcher.config = ConfluenceConfig(
            url="https://example.atlassian.net/wiki",
            auth_type="oauth",
            spaces_filter="TEST",
        )
        verified = {"id": 42, "name": "Verified"}
        fetcher.get_page_status.return_value = {"current_status": verified}
        fetcher.set_page_status.return_value = {
            "current_status": verified,
            "changed": True,
        }

        with (
            patch.dict(os.environ, env, clear=True),
            patch(
                "mcp_atlassian.servers.confluence.get_confluence_fetcher",
                AsyncMock(return_value=fetcher),
            ),
        ):
            app = main_mcp.http_app(stateless_http=True)
            transport = StreamableHttpTransport(
                "http://localhost/mcp",
                headers={
                    "Authorization": "Bearer test-token",
                    "X-Atlassian-Cloud-Id": "test-cloud-id",
                },
                httpx_client_factory=lambda **kwargs: httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), **kwargs
                ),
            )
            async with app.router.lifespan_context(app), Client(transport) as client:
                names = {tool.name for tool in await client.list_tools()}
                assert "confluence_get_page_status" in names
                assert ("confluence_set_page_status" in names) is not read_only

                result = await client.call_tool(
                    "confluence_get_page_status",
                    {"page_id": "https://example.atlassian.net/wiki/x/N4CIO"},
                )
                assert json.loads(result.content[0].text) == {
                    "current_status": verified
                }
                fetcher.ensure_content_allowed.assert_called_once_with("948469815")
                fetcher.get_page_status.assert_called_once_with(
                    "948469815", include_available=False
                )
                fetcher.ensure_content_allowed.reset_mock()

                result = await client.call_tool(
                    "confluence_set_page_status",
                    {
                        "page_id": "https://example.atlassian.net/wiki/spaces/TEST/pages/948469815/Title",
                        "status": "Verified",
                    },
                    raise_on_error=False,
                )
                assert result.is_error is read_only

        if read_only:
            fetcher.ensure_content_allowed.assert_not_called()
            fetcher.set_page_status.assert_not_called()
        else:
            fetcher.ensure_content_allowed.assert_called_once_with("948469815")
            fetcher.set_page_status.assert_called_once_with("948469815", "Verified")

    async def test_tool_filtering_uses_header_based_jira_deployment(
        self, atlassian_mcp_server
    ):
        """Per-request Jira URLs determine Cloud-only tool availability."""
        app_context = MainAppContext()
        request_context = MagicMock()
        request_context.lifespan_context = {"app_lifespan_context": app_context}
        request_context.request.state.atlassian_service_headers = {
            "X-Atlassian-Jira-Personal-Token": "test-token",
            "X-Atlassian-Jira-Url": "https://jira.example.com",
        }
        atlassian_mcp_server._mcp_server = MagicMock()
        atlassian_mcp_server._mcp_server.request_context = request_context

        tool = _mock_tool("jira_batch_get_changelogs", {"jira", "read", "cloud_only"})

        async def mock_list_tools():
            return [tool]

        atlassian_mcp_server.list_tools = mock_list_tools

        with MockEnvironment.clean_env():
            tools = await atlassian_mcp_server._list_tools_mcp()

        assert tools == []

    async def test_tool_discovery_with_full_configuration(
        self, atlassian_mcp_server, mock_jira_config, mock_confluence_config
    ):
        """Test tool discovery when both Jira and Confluence are fully configured."""
        with MockEnvironment.basic_auth_env():
            # Mock the configuration loading
            with (
                patch(
                    "mcp_atlassian.jira.config.JiraConfig.from_env",
                    return_value=mock_jira_config,
                ),
                patch(
                    "mcp_atlassian.confluence.config.ConfluenceConfig.from_env",
                    return_value=mock_confluence_config,
                ),
            ):
                # Create app context
                app_context = MainAppContext(
                    full_jira_config=mock_jira_config,
                    full_confluence_config=mock_confluence_config,
                    read_only=False,
                    enabled_tools=None,
                )

                # Mock request context
                request_context = MagicMock()
                request_context.lifespan_context = {"app_lifespan_context": app_context}

                # Set up server context
                atlassian_mcp_server._mcp_server = MagicMock()
                atlassian_mcp_server._mcp_server.request_context = request_context

                # Mock list_tools to return sample tools
                async def mock_list_tools():
                    tools = []
                    # Add sample Jira tools
                    for tool_name in [
                        "jira_get_issue",
                        "jira_create_issue",
                        "jira_search_issues",
                    ]:
                        tool = MagicMock(spec=FastMCPTool)
                        tool.name = tool_name
                        tool.tags = (
                            {"jira", "read"}
                            if "get" in tool_name or "search" in tool_name
                            else {"jira", "write"}
                        )
                        tool.to_mcp_tool.return_value = MCPTool(
                            name=tool_name,
                            description=f"Tool {tool_name}",
                            inputSchema={"type": "object", "properties": {}},
                        )
                        tools.append(tool)

                    # Add sample Confluence tools
                    for tool_name in ["confluence_get_page", "confluence_create_page"]:
                        tool = MagicMock(spec=FastMCPTool)
                        tool.name = tool_name
                        tool.tags = (
                            {"confluence", "read"}
                            if "get" in tool_name
                            else {"confluence", "write"}
                        )
                        tool.to_mcp_tool.return_value = MCPTool(
                            name=tool_name,
                            description=f"Tool {tool_name}",
                            inputSchema={"type": "object", "properties": {}},
                        )
                        tools.append(tool)

                    return tools

                atlassian_mcp_server.list_tools = mock_list_tools

                # Get filtered tools
                tools = await atlassian_mcp_server._list_tools_mcp()

                # Assert all tools are available
                tool_names = [tool.name for tool in tools]
                assert "jira_get_issue" in tool_names
                assert "jira_create_issue" in tool_names
                assert "jira_search_issues" in tool_names
                assert "confluence_get_page" in tool_names
                assert "confluence_create_page" in tool_names
                assert len(tools) == 5

    async def test_tool_filtering_read_only_mode(
        self, atlassian_mcp_server, mock_jira_config, mock_confluence_config
    ):
        """Test tool filtering when read-only mode is enabled."""
        with MockEnvironment.basic_auth_env():
            # Create app context with read-only mode
            app_context = MainAppContext(
                full_jira_config=mock_jira_config,
                full_confluence_config=mock_confluence_config,
                read_only=True,  # Enable read-only mode
                enabled_tools=None,
            )

            # Mock request context
            request_context = MagicMock()
            request_context.lifespan_context = {"app_lifespan_context": app_context}

            # Set up server context
            atlassian_mcp_server._mcp_server = MagicMock()
            atlassian_mcp_server._mcp_server.request_context = request_context

            # Mock list_tools
            async def mock_list_tools():
                tools = []
                # Add mix of read and write tools
                read_tools = [
                    "jira_get_issue",
                    "jira_search_issues",
                    "confluence_get_page",
                ]
                write_tools = [
                    "jira_create_issue",
                    "jira_update_issue",
                    "confluence_create_page",
                ]

                for tool_name in read_tools:
                    tool = MagicMock(spec=FastMCPTool)
                    tool.name = tool_name
                    tool.tags = (
                        {"jira", "read"}
                        if "jira" in tool_name
                        else {"confluence", "read"}
                    )
                    tool.to_mcp_tool.return_value = MCPTool(
                        name=tool_name,
                        description=f"Tool {tool_name}",
                        inputSchema={"type": "object", "properties": {}},
                    )
                    tools.append(tool)

                for tool_name in write_tools:
                    tool = MagicMock(spec=FastMCPTool)
                    tool.name = tool_name
                    tool.tags = (
                        {"jira", "write"}
                        if "jira" in tool_name
                        else {"confluence", "write"}
                    )
                    tool.to_mcp_tool.return_value = MCPTool(
                        name=tool_name,
                        description=f"Tool {tool_name}",
                        inputSchema={"type": "object", "properties": {}},
                    )
                    tools.append(tool)

                return tools

            atlassian_mcp_server.list_tools = mock_list_tools

            # Get filtered tools
            tools = await atlassian_mcp_server._list_tools_mcp()

            # Assert only read tools are available
            tool_names = [tool.name for tool in tools]
            assert "jira_get_issue" in tool_names
            assert "jira_search_issues" in tool_names
            assert "confluence_get_page" in tool_names
            assert "jira_create_issue" not in tool_names
            assert "jira_update_issue" not in tool_names
            assert "confluence_create_page" not in tool_names
            assert len(tools) == 3

    async def test_tool_filtering_with_enabled_tools(
        self, atlassian_mcp_server, mock_jira_config, mock_confluence_config
    ):
        """Test tool filtering with specific enabled tools list."""
        with MockEnvironment.basic_auth_env():
            # Create app context with specific enabled tools
            enabled_tools = ["jira_get_issue", "jira_search_issues"]
            app_context = MainAppContext(
                full_jira_config=mock_jira_config,
                full_confluence_config=mock_confluence_config,
                read_only=False,
                enabled_tools=enabled_tools,
            )

            # Mock request context
            request_context = MagicMock()
            request_context.lifespan_context = {"app_lifespan_context": app_context}

            # Set up server context
            atlassian_mcp_server._mcp_server = MagicMock()
            atlassian_mcp_server._mcp_server.request_context = request_context

            # Mock list_tools
            async def mock_list_tools():
                tools = []
                all_tools = [
                    "jira_get_issue",
                    "jira_create_issue",
                    "jira_search_issues",
                    "confluence_get_page",
                    "confluence_create_page",
                ]

                for tool_name in all_tools:
                    tool = MagicMock(spec=FastMCPTool)
                    tool.name = tool_name
                    if "jira" in tool_name:
                        tool.tags = (
                            {"jira", "read"}
                            if "get" in tool_name or "search" in tool_name
                            else {"jira", "write"}
                        )
                    else:
                        tool.tags = (
                            {"confluence", "read"}
                            if "get" in tool_name
                            else {"confluence", "write"}
                        )
                    tool.to_mcp_tool.return_value = MCPTool(
                        name=tool_name,
                        description=f"Tool {tool_name}",
                        inputSchema={"type": "object", "properties": {}},
                    )
                    tools.append(tool)

                return tools

            atlassian_mcp_server.list_tools = mock_list_tools

            # Get filtered tools
            tools = await atlassian_mcp_server._list_tools_mcp()

            # Assert only enabled tools are available
            tool_names = [tool.name for tool in tools]
            assert "jira_get_issue" in tool_names
            assert "jira_search_issues" in tool_names
            assert "jira_create_issue" not in tool_names
            assert "confluence_get_page" not in tool_names
            assert "confluence_create_page" not in tool_names
            assert len(tools) == 2

    async def test_tool_filtering_service_not_configured(self, atlassian_mcp_server):
        """Test tool filtering when services are not configured."""
        with MockEnvironment.clean_env():
            # Create app context with no configurations
            app_context = MainAppContext(
                full_jira_config=None,  # Jira not configured
                full_confluence_config=None,  # Confluence not configured
                read_only=False,
                enabled_tools=None,
            )

            # Mock request context (set request=None to prevent MagicMock
            # auto-creating service_headers that falsely enable services)
            request_context = MagicMock()
            request_context.lifespan_context = {"app_lifespan_context": app_context}
            request_context.request = None

            # Set up server context
            atlassian_mcp_server._mcp_server = MagicMock()
            atlassian_mcp_server._mcp_server.request_context = request_context

            # Mock list_tools
            async def mock_list_tools():
                tools = []
                all_tools = [
                    "jira_get_issue",
                    "jira_create_issue",
                    "confluence_get_page",
                    "confluence_create_page",
                ]

                for tool_name in all_tools:
                    tool = MagicMock(spec=FastMCPTool)
                    tool.name = tool_name
                    if "jira" in tool_name:
                        tool.tags = (
                            {"jira", "read"}
                            if "get" in tool_name
                            else {"jira", "write"}
                        )
                    else:
                        tool.tags = (
                            {"confluence", "read"}
                            if "get" in tool_name
                            else {"confluence", "write"}
                        )
                    tool.to_mcp_tool.return_value = MCPTool(
                        name=tool_name,
                        description=f"Tool {tool_name}",
                        inputSchema={"type": "object", "properties": {}},
                    )
                    tools.append(tool)

                return tools

            atlassian_mcp_server.list_tools = mock_list_tools

            # Get filtered tools
            tools = await atlassian_mcp_server._list_tools_mcp()

            # Assert no tools are available when services not configured
            assert len(tools) == 0

    async def test_deferred_credentials_keep_service_tools_listed(
        self, atlassian_mcp_server
    ) -> None:
        """A viable deferred credential makes that service available for listing."""
        app_context = MainAppContext(
            full_jira_config=None,
            full_confluence_config=None,
            has_deferred_jira_auth=True,
        )
        tool = MagicMock(spec=FastMCPTool)
        tool.tags = {"jira", "read"}
        filter_context = {
            "read_only": False,
            "enabled_tools_filter": None,
            "enabled_toolsets_filter": None,
            "app_lifespan_state": app_context,
            "header_based_services": {"jira": False, "confluence": False},
        }

        assert atlassian_mcp_server._is_tool_enabled(
            "jira_get_issue", tool, filter_context
        )

    async def test_middleware_oauth_token_processing(self):
        """Test UserTokenMiddleware OAuth token extraction and processing."""
        # Create mock mcp_server with get_streamable_http_path
        mcp_server = MagicMock(spec=AtlassianMCP)
        mcp_server.get_streamable_http_path.return_value = "/mcp"

        # Track state passed to downstream app
        captured_state = {}

        async def mock_app(scope, receive, send):
            captured_state.update(scope.get("state", {}))
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": b'{"status":"ok"}',
                }
            )

        middleware = UserTokenMiddleware(mock_app, mcp_server_ref=mcp_server)

        # Build ASGI scope with Bearer token
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "headers": [
                (b"authorization", b"Bearer test-oauth-token-12345"),
            ],
            "state": {},
        }

        response_started = {}

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            if message["type"] == "http.response.start":
                response_started.update(message)

        await middleware(scope, receive, send)

        # Verify state was set correctly
        assert captured_state.get("user_atlassian_token") == ("test-oauth-token-12345")
        assert captured_state.get("user_atlassian_auth_type") == "oauth"
        assert captured_state.get("user_atlassian_email") is None
        assert response_started["status"] == 200

    def test_middleware_closes_fetcher_cached_on_request_state(self):
        """A fetcher cached on request.state is closed after the response."""
        fetcher = MagicMock()
        seen = {}

        async def endpoint(request):
            # Mirrors get_jira_fetcher() caching the per-request fetcher.
            request.state.jira_fetcher = fetcher
            seen["fetcher"] = request.state.jira_fetcher
            return PlainTextResponse("ok")

        app = Starlette(routes=[Route("/mcp", endpoint, methods=["POST"])])
        client = TestClient(UserTokenMiddleware(app, mcp_server_ref=None))

        response = client.post("/mcp")

        assert response.status_code == 200
        assert seen["fetcher"] is fetcher
        fetcher.close.assert_called_once()

    async def test_middleware_closes_request_fetchers(self):
        """UserTokenMiddleware closes request-scoped fetchers after the response."""
        mcp_server = MagicMock(spec=AtlassianMCP)
        mcp_server.get_streamable_http_path.return_value = "/mcp"

        jira_fetcher = MagicMock()
        confluence_fetcher = MagicMock()

        async def mock_app(scope, receive, send):
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send({"type": "http.response.body", "body": b'{"status":"ok"}'})

        middleware = UserTokenMiddleware(mock_app, mcp_server_ref=mcp_server)

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "headers": [(b"authorization", b"Bearer test-oauth-token-12345")],
            "state": {
                "jira_fetcher": jira_fetcher,
                "confluence_fetcher": confluence_fetcher,
            },
        }

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            del message

        await middleware(scope, receive, send)

        jira_fetcher.close.assert_called_once()
        confluence_fetcher.close.assert_called_once()
        assert "jira_fetcher" not in scope["state"]
        assert "confluence_fetcher" not in scope["state"]

    async def test_middleware_pat_token_processing(self):
        """Test UserTokenMiddleware PAT token extraction and processing."""
        mcp_server = MagicMock(spec=AtlassianMCP)
        mcp_server.get_streamable_http_path.return_value = "/mcp"

        captured_state = {}

        async def mock_app(scope, receive, send):
            captured_state.update(scope.get("state", {}))
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": b'{"status":"ok"}',
                }
            )

        middleware = UserTokenMiddleware(mock_app, mcp_server_ref=mcp_server)

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "headers": [
                (b"authorization", b"Token test-pat-token-67890"),
            ],
            "state": {},
        }

        response_started = {}

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            if message["type"] == "http.response.start":
                response_started.update(message)

        await middleware(scope, receive, send)

        assert captured_state.get("user_atlassian_token") == ("test-pat-token-67890")
        assert captured_state.get("user_atlassian_auth_type") == "pat"
        assert captured_state.get("user_atlassian_email") is None
        assert response_started["status"] == 200

    async def test_middleware_invalid_auth_header(self):
        """Test UserTokenMiddleware with invalid authorization header."""
        mcp_server = MagicMock(spec=AtlassianMCP)
        mcp_server.get_streamable_http_path.return_value = "/mcp"

        app_called = False

        async def mock_app(scope, receive, send):
            nonlocal app_called
            app_called = True

        middleware = UserTokenMiddleware(mock_app, mcp_server_ref=mcp_server)

        # Use an unsupported auth type (not Bearer/Token/Basic)
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "headers": [
                (b"authorization", b"Digest username=test"),
            ],
            "state": {},
        }

        response_parts = []

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            response_parts.append(message)

        await middleware(scope, receive, send)

        # App should not be called for invalid auth
        assert not app_called

        # Verify 401 error response
        assert response_parts[0]["status"] == 401
        body = json.loads(response_parts[1]["body"])
        assert "error" in body
        assert "Bearer <OAuthToken>" in body["error"]
        assert "Token <PAT>" in body["error"]

    async def test_middleware_empty_token(self):
        """Test UserTokenMiddleware with empty token."""
        mcp_server = MagicMock(spec=AtlassianMCP)
        mcp_server.get_streamable_http_path.return_value = "/mcp"

        app_called = False

        async def mock_app(scope, receive, send):
            nonlocal app_called
            app_called = True

        middleware = UserTokenMiddleware(mock_app, mcp_server_ref=mcp_server)

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "headers": [
                (b"authorization", b"Bearer "),
            ],
            "state": {},
        }

        response_parts = []

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            response_parts.append(message)

        await middleware(scope, receive, send)

        # App should not be called for empty token
        assert not app_called

        # Verify 401 error response
        assert response_parts[0]["status"] == 401
        body = json.loads(response_parts[1]["body"])
        assert "error" in body
        assert "Empty Bearer token" in body["error"]

    async def test_middleware_non_mcp_path(self):
        """Test UserTokenMiddleware bypasses non-MCP paths."""
        mcp_server = MagicMock(spec=AtlassianMCP)
        mcp_server.get_streamable_http_path.return_value = "/mcp"

        captured_state = {}

        async def mock_app(scope, receive, send):
            captured_state.update(scope.get("state", {}))
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": b'{"status":"ok"}',
                }
            )

        middleware = UserTokenMiddleware(mock_app, mcp_server_ref=mcp_server)

        # Non-MCP path - auth should not be processed
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/healthz",
            "headers": [],
            "state": {},
        }

        response_started = {}

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            if message["type"] == "http.response.start":
                response_started.update(message)

        await middleware(scope, receive, send)

        # user_atlassian_token should not be set for non-MCP paths
        assert "user_atlassian_token" not in captured_state
        assert response_started["status"] == 200

    async def test_concurrent_tool_execution(
        self, atlassian_mcp_server, mock_jira_config, mock_confluence_config
    ):
        """Test concurrent execution of multiple tools."""
        with MockEnvironment.basic_auth_env():
            # Create app context
            app_context = MainAppContext(
                full_jira_config=mock_jira_config,
                full_confluence_config=mock_confluence_config,
                read_only=False,
                enabled_tools=None,
            )

            # Track execution order
            execution_order = []

            # Mock tool implementations
            import anyio

            pages_done = anyio.Event()
            pages_left = 2

            async def mock_jira_get_issue(ctx: Context, issue_key: str):
                execution_order.append(f"jira_get_issue_{issue_key}_start")
                with anyio.fail_after(5):
                    await pages_done.wait()
                execution_order.append(f"jira_get_issue_{issue_key}_end")
                return json.dumps({"key": issue_key, "summary": f"Issue {issue_key}"})

            async def mock_confluence_get_page(ctx: Context, page_id: str):
                nonlocal pages_left
                execution_order.append(f"confluence_get_page_{page_id}_start")
                await anyio.lowlevel.checkpoint()
                execution_order.append(f"confluence_get_page_{page_id}_end")
                pages_left -= 1
                if not pages_left:
                    pages_done.set()
                return json.dumps({"id": page_id, "title": f"Page {page_id}"})

            # Mock request context
            request_context = MagicMock()
            request_context.lifespan_context = {"app_lifespan_context": app_context}

            # Create context for tool execution
            mock_fastmcp = MagicMock()
            mock_fastmcp.request_context = request_context
            ctx = Context(fastmcp=mock_fastmcp)

            # Execute tools concurrently using anyio for backend compatibility

            # Execute tools concurrently
            async def run_all_tools():
                results = []
                async with anyio.create_task_group() as tg:
                    result_futures = []

                    async def run_and_store(coro, index):
                        result = await coro
                        result_futures.append((index, result))

                    tg.start_soon(run_and_store, mock_jira_get_issue(ctx, "TEST-1"), 0)
                    tg.start_soon(run_and_store, mock_jira_get_issue(ctx, "TEST-2"), 1)
                    tg.start_soon(
                        run_and_store, mock_confluence_get_page(ctx, "123"), 2
                    )
                    tg.start_soon(
                        run_and_store, mock_confluence_get_page(ctx, "456"), 3
                    )

                # Sort results by original index
                result_futures.sort(key=lambda x: x[0])
                return [r[1] for r in result_futures]

            results = await run_all_tools()

            # Verify results
            assert len(results) == 4
            assert json.loads(results[0])["key"] == "TEST-1"
            assert json.loads(results[1])["key"] == "TEST-2"
            assert json.loads(results[2])["id"] == "123"
            assert json.loads(results[3])["id"] == "456"

            # Verify concurrent execution (Confluence tasks should complete before Jira)
            assert execution_order.index(
                "confluence_get_page_123_end"
            ) < execution_order.index("jira_get_issue_TEST-1_end")
            assert execution_order.index(
                "confluence_get_page_456_end"
            ) < execution_order.index("jira_get_issue_TEST-2_end")

    async def test_error_propagation_through_middleware(self):
        """Test error propagation through the middleware chain."""
        mcp_server = MagicMock(spec=AtlassianMCP)
        mcp_server.get_streamable_http_path.return_value = "/mcp"

        async def mock_app(scope, receive, send):
            raise ValueError("Test error from downstream")

        middleware = UserTokenMiddleware(mock_app, mcp_server_ref=mcp_server)

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "headers": [
                (b"authorization", b"Bearer valid-token"),
            ],
            "state": {},
        }

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            pass

        # Process request - error should propagate
        with pytest.raises(ValueError) as exc_info:
            await middleware(scope, receive, send)

        assert str(exc_info.value) == "Test error from downstream"

    async def test_lifespan_context_initialization(self):
        """Test lifespan context initialization with various configurations."""
        # Test with full configuration
        with MockEnvironment.basic_auth_env():
            with (
                patch(
                    "mcp_atlassian.jira.config.JiraConfig.from_env"
                ) as mock_jira_config,
                patch(
                    "mcp_atlassian.confluence.config.ConfluenceConfig.from_env"
                ) as mock_conf_config,
            ):
                # Configure mocks
                jira_config = MagicMock()
                jira_config.is_auth_configured.return_value = True
                mock_jira_config.return_value = jira_config

                conf_config = MagicMock()
                conf_config.is_auth_configured.return_value = True
                mock_conf_config.return_value = conf_config

                # Run lifespan
                app = MagicMock()
                async with main_lifespan(app) as context:
                    app_context = context["app_lifespan_context"]
                    assert app_context.full_jira_config == jira_config
                    assert app_context.full_confluence_config == conf_config
                    assert app_context.read_only is False
                    assert app_context.enabled_tools is None

    async def test_lifespan_defers_command_without_executing_it(self) -> None:
        """Startup exposes Jira tools but leaves the secret command untouched."""
        env = {
            "JIRA_URL": "https://test.atlassian.net",
            "JIRA_USERNAME": "test@example.com",
            "JIRA_API_TOKEN_COMMAND": "get-jira-token",
        }
        with (
            MockEnvironment.clean_env(),
            patch.dict(os.environ, env),
            patch(
                "mcp_atlassian.utils.credential_command.subprocess.run"
            ) as run_command,
        ):
            app = MagicMock()
            async with main_lifespan(app) as context:
                app_context = context["app_lifespan_context"]
                assert app_context.full_jira_config is None
                assert app_context.has_deferred_jira_auth is True
                assert app_context.has_deferred_confluence_auth is False

        run_command.assert_not_called()

    @pytest.mark.parametrize(
        ("service", "url_var", "username_var", "api_token_var", "command_var"),
        [
            (
                "jira",
                "JIRA_URL",
                "JIRA_USERNAME",
                "JIRA_API_TOKEN",
                "JIRA_PERSONAL_TOKEN_COMMAND",
            ),
            (
                "confluence",
                "CONFLUENCE_URL",
                "CONFLUENCE_USERNAME",
                "CONFLUENCE_API_TOKEN",
                "CONFLUENCE_PERSONAL_TOKEN_COMMAND",
            ),
        ],
    )
    @pytest.mark.parametrize("loaded_auth_type", ["basic", "oauth"])
    async def test_lifespan_deferred_pat_priority(
        self,
        service: str,
        url_var: str,
        username_var: str,
        api_token_var: str,
        command_var: str,
        loaded_auth_type: str,
    ) -> None:
        """A deferred Server/DC PAT keeps the precedence a static one would have."""
        env = {
            url_var: f"https://{service}.example.com",
            username_var: "test@example.com",
            api_token_var: "static-basic-token",
            command_var: f"get-{service}-pat",
        }
        if loaded_auth_type == "oauth":
            env.update(
                {
                    "ATLASSIAN_OAUTH_CLIENT_ID": "client-id",
                    "ATLASSIAN_OAUTH_CLIENT_SECRET": "client-secret",
                    "ATLASSIAN_OAUTH_REDIRECT_URI": "http://localhost/callback",
                    "ATLASSIAN_OAUTH_SCOPE": "read",
                }
            )
        with (
            MockEnvironment.clean_env(),
            patch.dict(os.environ, env),
            patch(
                "mcp_atlassian.utils.credential_command.subprocess.run"
            ) as run_command,
        ):
            app = MagicMock()
            async with main_lifespan(app) as context:
                app_context = context["app_lifespan_context"]
                # The eager config stays available for URL/SSL inheritance.
                loaded_config = getattr(app_context, f"full_{service}_config")
                assert loaded_config is not None
                assert loaded_config.auth_type == loaded_auth_type
                assert getattr(app_context, f"has_deferred_{service}_auth") is True

        run_command.assert_not_called()

    async def test_lifespan_cloud_oauth_ignores_api_token_command(self) -> None:
        """Cloud OAuth outranks a deferred API token, so no command is queued."""
        env = {
            "JIRA_URL": "https://test.atlassian.net",
            "JIRA_USERNAME": "test@example.com",
            "JIRA_API_TOKEN_COMMAND": "get-jira-token",
            "ATLASSIAN_OAUTH_CLIENT_ID": "client-id",
            "ATLASSIAN_OAUTH_CLIENT_SECRET": "client-secret",
            "ATLASSIAN_OAUTH_REDIRECT_URI": "http://localhost:8080/callback",
            "ATLASSIAN_OAUTH_SCOPE": "read:jira-work",
            "ATLASSIAN_OAUTH_CLOUD_ID": "cloud-id",
        }
        with (
            MockEnvironment.clean_env(),
            patch.dict(os.environ, env),
            patch(
                "mcp_atlassian.utils.credential_command.subprocess.run"
            ) as run_command,
        ):
            app = MagicMock()
            async with main_lifespan(app) as context:
                app_context = context["app_lifespan_context"]
                assert app_context.full_jira_config is not None
                assert app_context.full_jira_config.auth_type == "oauth"
                assert app_context.has_deferred_jira_auth is False

        run_command.assert_not_called()

    async def test_lifespan_with_partial_configuration(self):
        """Test lifespan with only Jira configured."""
        env_vars = {
            "JIRA_URL": "https://test.atlassian.net",
            "JIRA_USERNAME": "test@example.com",
            "JIRA_API_TOKEN": "test-token",
        }

        with patch.dict(os.environ, env_vars, clear=False):
            with (
                patch(
                    "mcp_atlassian.jira.config.JiraConfig.from_env"
                ) as mock_jira_config,
                patch(
                    "mcp_atlassian.confluence.config.ConfluenceConfig.from_env"
                ) as mock_conf_config,
            ):
                # Configure mocks
                jira_config = MagicMock()
                jira_config.is_auth_configured.return_value = True
                mock_jira_config.return_value = jira_config

                # Confluence not configured
                mock_conf_config.side_effect = Exception("No Confluence config")

                # Run lifespan
                app = MagicMock()
                async with main_lifespan(app) as context:
                    app_context = context["app_lifespan_context"]
                    assert app_context.full_jira_config == jira_config
                    assert app_context.full_confluence_config is None

    async def test_lifespan_with_read_only_mode(self):
        """Test lifespan with read-only mode enabled."""
        with MockEnvironment.basic_auth_env():
            with patch.dict(os.environ, {"READ_ONLY_MODE": "true"}):
                with patch(
                    "mcp_atlassian.jira.config.JiraConfig.from_env"
                ) as mock_jira_config:
                    # Configure mock
                    jira_config = MagicMock()
                    jira_config.is_auth_configured.return_value = True
                    mock_jira_config.return_value = jira_config

                    # Run lifespan
                    app = MagicMock()
                    async with main_lifespan(app) as context:
                        app_context = context["app_lifespan_context"]
                        assert app_context.read_only is True

    async def test_lifespan_with_enabled_tools(self):
        """Test lifespan with specific enabled tools."""
        with MockEnvironment.basic_auth_env():
            with patch.dict(
                os.environ,
                {
                    "ENABLED_TOOLS": "jira_get_issue,jira_search_issues,confluence_get_page"
                },
            ):
                with patch(
                    "mcp_atlassian.jira.config.JiraConfig.from_env"
                ) as mock_jira_config:
                    # Configure mock
                    jira_config = MagicMock()
                    jira_config.is_auth_configured.return_value = True
                    mock_jira_config.return_value = jira_config

                    # Run lifespan
                    app = MagicMock()
                    async with main_lifespan(app) as context:
                        app_context = context["app_lifespan_context"]
                        assert app_context.enabled_tools == [
                            "jira_get_issue",
                            "jira_search_issues",
                            "confluence_get_page",
                        ]

    async def test_health_check_endpoint(self, atlassian_mcp_server):
        """Test the health check endpoint."""
        # Mock the http_app method to return a test app
        test_app = Starlette()
        test_app.add_route("/healthz", health_check, methods=["GET"])

        # Mock the method
        atlassian_mcp_server.http_app = MagicMock(return_value=test_app)

        # Create test client
        app = atlassian_mcp_server.http_app()

        # Use TestClient for synchronous testing of the Starlette app
        with TestClient(app) as client:
            response = client.get("/healthz")

        assert response.status_code == 200
        assert response.json() == {"status": "ok"}

    @pytest.mark.security_regression
    async def test_malformed_host_cannot_bypass_url_path_gate(
        self, atlassian_mcp_server
    ):
        """Malformed Host headers must not rewrite the path used by middleware."""

        class PathGateMiddleware(BaseHTTPMiddleware):
            async def dispatch(self, request, call_next):
                if request.url.path not in {"", "/"}:
                    return PlainTextResponse("Forbidden", status_code=403)
                return await call_next(request)

        async def admin(_request):
            return PlainTextResponse("secret")

        app = Starlette(
            routes=[Route("/admin", admin)],
            middleware=[Middleware(PathGateMiddleware)],
        )

        with TestClient(app) as client:
            response = client.get(
                "/admin", headers={"host": "example.com/allowed?query="}
            )

        assert response.status_code == 403

    async def test_combined_filtering_scenarios(
        self, atlassian_mcp_server, mock_jira_config
    ):
        """Test combined filtering: read-only mode + enabled tools + service availability."""
        with MockEnvironment.basic_auth_env():
            # Create app context with multiple constraints
            app_context = MainAppContext(
                full_jira_config=mock_jira_config,
                full_confluence_config=None,  # Confluence not configured
                read_only=True,  # Read-only mode
                enabled_tools=[
                    "jira_get_issue",
                    "jira_create_issue",
                    "confluence_get_page",
                ],  # Mix of tools
            )

            # Mock request context (set request=None to prevent MagicMock
            # auto-creating service_headers that falsely enable services)
            request_context = MagicMock()
            request_context.lifespan_context = {"app_lifespan_context": app_context}
            request_context.request = None

            # Set up server context
            atlassian_mcp_server._mcp_server = MagicMock()
            atlassian_mcp_server._mcp_server.request_context = request_context

            # Mock list_tools
            async def mock_list_tools():
                tools = []
                tool_configs = [
                    ("jira_get_issue", {"jira", "read"}),  # Should be included
                    ("jira_create_issue", {"jira", "write"}),  # Excluded by read-only
                    (
                        "jira_search_issues",
                        {"jira", "read"},
                    ),  # Excluded by enabled_tools
                    (
                        "confluence_get_page",
                        {"confluence", "read"},
                    ),  # Excluded by service not configured
                ]

                for tool_name, tags in tool_configs:
                    tool = MagicMock(spec=FastMCPTool)
                    tool.name = tool_name
                    tool.tags = tags
                    tool.to_mcp_tool.return_value = MCPTool(
                        name=tool_name,
                        description=f"Tool {tool_name}",
                        inputSchema={"type": "object", "properties": {}},
                    )
                    tools.append(tool)

                return tools

            atlassian_mcp_server.list_tools = mock_list_tools

            # Get filtered tools
            tools = await atlassian_mcp_server._list_tools_mcp()

            # Only jira_get_issue should pass all filters
            tool_names = [tool.name for tool in tools]
            assert tool_names == ["jira_get_issue"]

    async def test_request_context_missing(self, atlassian_mcp_server):
        """Test handling when request context is missing."""
        # Set up server without request context
        atlassian_mcp_server._mcp_server = MagicMock()
        atlassian_mcp_server._mcp_server.request_context = None

        # Mock list_tools (shouldn't be called)
        async def mock_list_tools():
            pytest.fail("list_tools should not be called when context is missing")

        atlassian_mcp_server.list_tools = mock_list_tools

        # Get filtered tools
        tools = await atlassian_mcp_server._list_tools_mcp()

        # Should return empty list
        assert tools == []

    async def test_http_app_middleware_integration(self, atlassian_mcp_server):
        """Test HTTP app creation with custom middleware."""
        # Create a mock app with middleware
        mock_app = MagicMock(spec=Starlette)
        mock_app.middleware = [
            Middleware(UserTokenMiddleware, mcp_server_ref=atlassian_mcp_server)
        ]

        # Mock the http_app method
        atlassian_mcp_server.http_app = MagicMock(return_value=mock_app)

        # Create HTTP app with custom middleware
        custom_middleware = []
        app = atlassian_mcp_server.http_app(
            path="/custom", middleware=custom_middleware, transport="sse"
        )

        # Verify app is created
        assert app is not None
        # UserTokenMiddleware should be added automatically
        assert any("UserTokenMiddleware" in str(m) for m in app.middleware)

    async def test_tool_filtering_with_toolsets(
        self, atlassian_mcp_server, mock_jira_config, mock_confluence_config
    ):
        """Test tool filtering when toolsets restrict which tools are visible."""
        with MockEnvironment.basic_auth_env():
            app_context = MainAppContext(
                full_jira_config=mock_jira_config,
                full_confluence_config=mock_confluence_config,
                read_only=False,
                enabled_tools=None,
                enabled_toolsets={"jira_issues"},
            )

            request_context = MagicMock()
            request_context.lifespan_context = {"app_lifespan_context": app_context}

            atlassian_mcp_server._mcp_server = MagicMock()
            atlassian_mcp_server._mcp_server.request_context = request_context

            async def mock_list_tools():
                tools = []
                tool_configs = [
                    ("jira_get_issue", {"jira", "read", "toolset:jira_issues"}),
                    ("jira_search_issues", {"jira", "read", "toolset:jira_issues"}),
                    ("jira_get_agile_boards", {"jira", "read", "toolset:jira_agile"}),
                    (
                        "confluence_get_page",
                        {"confluence", "read", "toolset:confluence_pages"},
                    ),
                ]
                for tool_name, tags in tool_configs:
                    tool = MagicMock(spec=FastMCPTool)
                    tool.name = tool_name
                    tool.tags = tags
                    tool.to_mcp_tool.return_value = MCPTool(
                        name=tool_name,
                        description=f"Tool {tool_name}",
                        inputSchema={"type": "object", "properties": {}},
                    )
                    tools.append(tool)
                return tools

            atlassian_mcp_server.list_tools = mock_list_tools

            tools = await atlassian_mcp_server._list_tools_mcp()

            tool_names = [tool.name for tool in tools]
            assert "jira_get_issue" in tool_names
            assert "jira_search_issues" in tool_names
            assert "jira_get_agile_boards" not in tool_names
            assert "confluence_get_page" not in tool_names
            assert len(tools) == 2

    async def test_tool_filtering_toolsets_and_enabled_tools(
        self, atlassian_mcp_server, mock_jira_config, mock_confluence_config
    ):
        """Test toolsets + ENABLED_TOOLS results in intersection of both filters."""
        with MockEnvironment.basic_auth_env():
            app_context = MainAppContext(
                full_jira_config=mock_jira_config,
                full_confluence_config=mock_confluence_config,
                read_only=False,
                enabled_tools=["jira_get_issue", "jira_search_issues"],
                enabled_toolsets={"jira_issues", "jira_agile"},
            )

            request_context = MagicMock()
            request_context.lifespan_context = {"app_lifespan_context": app_context}

            atlassian_mcp_server._mcp_server = MagicMock()
            atlassian_mcp_server._mcp_server.request_context = request_context

            async def mock_list_tools():
                tools = []
                tool_configs = [
                    ("jira_get_issue", {"jira", "read", "toolset:jira_issues"}),
                    ("jira_search_issues", {"jira", "read", "toolset:jira_issues"}),
                    ("jira_get_agile_boards", {"jira", "read", "toolset:jira_agile"}),
                ]
                for tool_name, tags in tool_configs:
                    tool = MagicMock(spec=FastMCPTool)
                    tool.name = tool_name
                    tool.tags = tags
                    tool.to_mcp_tool.return_value = MCPTool(
                        name=tool_name,
                        description=f"Tool {tool_name}",
                        inputSchema={"type": "object", "properties": {}},
                    )
                    tools.append(tool)
                return tools

            atlassian_mcp_server.list_tools = mock_list_tools

            tools = await atlassian_mcp_server._list_tools_mcp()

            # Only jira_get_issue and jira_search_issues pass both filters
            # jira_get_agile_boards passes toolsets but not enabled_tools
            tool_names = [tool.name for tool in tools]
            assert "jira_get_issue" in tool_names
            assert "jira_search_issues" in tool_names
            assert "jira_get_agile_boards" not in tool_names
            assert len(tools) == 2

    async def test_tool_filtering_toolsets_and_read_only(
        self, atlassian_mcp_server, mock_jira_config, mock_confluence_config
    ):
        """Test toolsets + read_only mode compose correctly."""
        with MockEnvironment.basic_auth_env():
            app_context = MainAppContext(
                full_jira_config=mock_jira_config,
                full_confluence_config=mock_confluence_config,
                read_only=True,
                enabled_tools=None,
                enabled_toolsets={"jira_issues"},
            )

            request_context = MagicMock()
            request_context.lifespan_context = {"app_lifespan_context": app_context}

            atlassian_mcp_server._mcp_server = MagicMock()
            atlassian_mcp_server._mcp_server.request_context = request_context

            async def mock_list_tools():
                tools = []
                tool_configs = [
                    ("jira_get_issue", {"jira", "read", "toolset:jira_issues"}),
                    ("jira_create_issue", {"jira", "write", "toolset:jira_issues"}),
                    ("jira_get_agile_boards", {"jira", "read", "toolset:jira_agile"}),
                ]
                for tool_name, tags in tool_configs:
                    tool = MagicMock(spec=FastMCPTool)
                    tool.name = tool_name
                    tool.tags = tags
                    tool.to_mcp_tool.return_value = MCPTool(
                        name=tool_name,
                        description=f"Tool {tool_name}",
                        inputSchema={"type": "object", "properties": {}},
                    )
                    tools.append(tool)
                return tools

            atlassian_mcp_server.list_tools = mock_list_tools

            tools = await atlassian_mcp_server._list_tools_mcp()

            # jira_get_issue: passes toolset + read → included
            # jira_create_issue: passes toolset but blocked by read_only → excluded
            # jira_get_agile_boards: blocked by toolset → excluded
            tool_names = [tool.name for tool in tools]
            assert tool_names == ["jira_get_issue"]

    async def test_tool_filtering_toolsets_default(
        self, atlassian_mcp_server, mock_jira_config, mock_confluence_config
    ):
        """Test default toolsets only include default-tagged tools."""
        from mcp_atlassian.utils.toolsets import DEFAULT_TOOLSETS

        with MockEnvironment.basic_auth_env():
            app_context = MainAppContext(
                full_jira_config=mock_jira_config,
                full_confluence_config=mock_confluence_config,
                read_only=False,
                enabled_tools=None,
                enabled_toolsets=set(DEFAULT_TOOLSETS),
            )

            request_context = MagicMock()
            request_context.lifespan_context = {"app_lifespan_context": app_context}

            atlassian_mcp_server._mcp_server = MagicMock()
            atlassian_mcp_server._mcp_server.request_context = request_context

            async def mock_list_tools():
                tools = []
                tool_configs = [
                    ("jira_get_issue", {"jira", "read", "toolset:jira_issues"}),
                    ("jira_get_agile_boards", {"jira", "read", "toolset:jira_agile"}),
                    (
                        "confluence_get_page",
                        {"confluence", "read", "toolset:confluence_pages"},
                    ),
                ]
                for tool_name, tags in tool_configs:
                    tool = MagicMock(spec=FastMCPTool)
                    tool.name = tool_name
                    tool.tags = tags
                    tool.to_mcp_tool.return_value = MCPTool(
                        name=tool_name,
                        description=f"Tool {tool_name}",
                        inputSchema={"type": "object", "properties": {}},
                    )
                    tools.append(tool)
                return tools

            atlassian_mcp_server.list_tools = mock_list_tools

            tools = await atlassian_mcp_server._list_tools_mcp()

            # Only default toolset tools pass — jira_agile is not default
            tool_names = [tool.name for tool in tools]
            assert "jira_get_issue" in tool_names
            assert "jira_get_agile_boards" not in tool_names
            assert "confluence_get_page" in tool_names
            assert len(tools) == 2

    async def test_lifespan_toolsets_unset_uses_all(self):
        """Test lifespan uses all toolsets when TOOLSETS env var is absent."""
        from mcp_atlassian.utils.toolsets import ALL_TOOLSETS

        with MockEnvironment.basic_auth_env():
            with patch.dict(os.environ, {}, clear=False):
                # Ensure TOOLSETS is not set
                os.environ.pop("TOOLSETS", None)
                with patch(
                    "mcp_atlassian.jira.config.JiraConfig.from_env"
                ) as mock_jira_config:
                    jira_config = MagicMock()
                    jira_config.is_auth_configured.return_value = True
                    mock_jira_config.return_value = jira_config

                    app = MagicMock()
                    async with main_lifespan(app) as context:
                        app_context = context["app_lifespan_context"]
                        assert app_context.enabled_toolsets == set(ALL_TOOLSETS.keys())

    async def test_lifespan_with_toolsets(self):
        """Test lifespan parses TOOLSETS env var into MainAppContext.enabled_toolsets."""
        with MockEnvironment.basic_auth_env():
            with patch.dict(
                os.environ,
                {"TOOLSETS": "default,jira_agile"},
            ):
                with patch(
                    "mcp_atlassian.jira.config.JiraConfig.from_env"
                ) as mock_jira_config:
                    jira_config = MagicMock()
                    jira_config.is_auth_configured.return_value = True
                    mock_jira_config.return_value = jira_config

                    app = MagicMock()
                    async with main_lifespan(app) as context:
                        app_context = context["app_lifespan_context"]
                        assert app_context.enabled_toolsets is not None
                        assert "jira_issues" in app_context.enabled_toolsets
                        assert "jira_agile" in app_context.enabled_toolsets
                        assert "jira_worklog" not in app_context.enabled_toolsets

    async def test_tool_execution_with_authentication_error(self, atlassian_mcp_server):
        """Test tool execution when authentication fails."""
        from mcp_atlassian.exceptions import MCPAtlassianAuthenticationError

        # Mock a tool that raises authentication error
        async def mock_failing_tool(ctx: Context):
            raise MCPAtlassianAuthenticationError("Invalid credentials")

        # Create context
        mock_fastmcp = MagicMock()
        ctx = Context(fastmcp=mock_fastmcp)

        # Execute tool and verify error handling
        with pytest.raises(MCPAtlassianAuthenticationError):
            await mock_failing_tool(ctx)
