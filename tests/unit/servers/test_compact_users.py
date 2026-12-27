"""Exercise compact discovery on one HTTP server with two sets of credentials."""

import json
from functools import partial
from threading import Barrier
from unittest.mock import MagicMock

import anyio
import httpx
import pytest
from cachetools import TTLCache
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from mcp.types import CallToolResult, TextContent

from mcp_atlassian.servers import dependencies
from mcp_atlassian.servers.main import main_mcp
from mcp_atlassian.utils import urls


def _json(result: CallToolResult):
    assert not result.isError
    (content,) = result.content
    assert isinstance(content, TextContent)
    return json.loads(content.text)


@pytest.mark.anyio
@pytest.mark.usefixtures("clean_environment")
async def test_compact_clients_keep_their_own_services_and_identity(monkeypatch):
    for key in (
        "IGNORE_HEADER_AUTH",
        "ATLASSIAN_EXTERNAL_AUTH_ENABLE",
        "MCP_ALLOWED_URL_DOMAINS",
        "JIRA_PROJECTS_FILTER",
        "CONFLUENCE_SPACES_FILTER",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("TOOL_LIST_PROFILE", "compact")
    monkeypatch.setenv("TOOLSETS", "all")
    monkeypatch.setenv("READ_ONLY_MODE", "false")
    monkeypatch.setenv("JIRA_FETCHER_MAX_WORKERS", "2")
    monkeypatch.setenv(
        "ENABLED_TOOLS",
        "jira_get_issue_watchers,jira_get_worklog,jira_get_project_versions,"
        "confluence_get_attachments,confluence_get_labels,confluence_add_label",
    )
    monkeypatch.setattr(urls, "_check_dns_resolution", lambda *a, **kw: None)
    monkeypatch.setattr(dependencies, "_validation_cache", TTLCache(maxsize=4, ttl=60))

    # Require both clients to reach the same Jira operation at the same time.
    overlap = Barrier(2, timeout=10)

    def jira_fetcher(config):
        user = {"fake-alice": "alice", "fake-bob": "bob"}[config.personal_token]

        def watchers(issue_key):
            overlap.wait()
            return {"issue_key": issue_key, "watchers": [user]}

        jira = MagicMock(config=config)
        jira.get_current_user_account_id.return_value = user
        jira.get_issue_watchers.side_effect = watchers
        return jira

    monkeypatch.setattr(dependencies, "JiraFetcher", jira_fetcher)
    wiki = MagicMock()
    wiki.config.spaces_filter = None
    wiki.get_current_user_info.return_value = {"email": "bob@example.test"}
    wiki.get_page_labels.return_value = []
    wiki_fetcher = MagicMock(return_value=wiki)
    monkeypatch.setattr(dependencies, "ConfluenceFetcher", wiki_fetcher)
    app = main_mcp.http_app(path="/mcp", stateless_http=True, json_response=True)
    http = partial(httpx.AsyncClient, transport=httpx.ASGITransport(app=app))

    async def exercise(user):
        headers = {
            "X-Atlassian-Jira-Url": "https://jira.example.test",
            "X-Atlassian-Jira-Personal-Token": f"fake-{user}",
        }
        has_wiki = user == "bob"
        if has_wiki:
            headers["X-Atlassian-Confluence-Url"] = "https://wiki.example.test"
            headers["X-Atlassian-Confluence-Personal-Token"] = "fake-wiki"
        transport = StreamableHttpTransport(
            "http://127.0.0.1:8000/mcp", headers=headers, httpx_client_factory=http
        )
        async with Client(transport) as client:
            shown = {tool.name: tool for tool in await client.list_tools()}
            reads = shown["run_read_tool"].description
            assert "jira_get_issue_watchers" in reads
            assert ("confluence_get_attachments" in reads) == has_wiki
            assert ("run_write_tool" in shown) == has_wiki
            if has_wiki:
                assert "confluence_add_label" in shown["run_write_tool"].description
            else:
                assert "confluence_" not in reads
            result = await client.call_tool_mcp(
                "run_read_tool",
                {"name": "jira_get_issue_watchers", "arguments": {"issue_key": "SO-1"}},
            )
            assert _json(result) == {"issue_key": "SO-1", "watchers": [user]}

            search = await client.call_tool_mcp("search_tools", {"query": "labels"})
            names = {tool["name"] for tool in _json(search)["tools"]}
            assert ("confluence_get_labels" in names) == has_wiki
            labels = await client.call_tool_mcp(
                "run_read_tool",
                {"name": "confluence_get_labels", "arguments": {"page_id": "42"}},
            )
            if has_wiki:
                assert _json(labels) == []
            else:
                assert labels.isError
                assert "Unknown tool: confluence_get_labels" in str(labels.content)

    async with app.router.lifespan_context(app), anyio.create_task_group() as tasks:
        tasks.start_soon(exercise, "alice")
        tasks.start_soon(exercise, "bob")
    wiki_fetcher.assert_called_once()
    assert wiki_fetcher.call_args.kwargs["config"].personal_token == "fake-wiki"
    wiki.get_page_labels.assert_called_once_with("42")
