"""Compact discovery through a client that only knows the initial list."""

import json
from unittest.mock import AsyncMock

import pytest
from fastmcp import Client
from mcp.types import CallToolResult

from mcp_atlassian.servers.error_handling import ErrorPreservingFastMCP
from mcp_atlassian.servers.main import main_mcp

pytestmark = pytest.mark.anyio
SEARCH, READ, WRITE = "search_tools", "run_read_tool", "run_write_tool"
WATCHERS, ADD = "jira_get_issue_watchers", "jira_add_watcher"
ISSUE = {"issue_key": "OPS-1"}


@pytest.fixture(autouse=True)
def site(clean_environment, basic_auth_environment, monkeypatch):
    monkeypatch.setenv("TOOL_LIST_PROFILE", "compact")
    monkeypatch.setenv("TOOLSETS", "all")
    for key in (
        "ENABLED_TOOLS",
        "READ_ONLY_MODE",
        "JIRA_PROJECTS_FILTER",
        "CONFLUENCE_SPACES_FILTER",
    ):
        monkeypatch.delenv(key, raising=False)


async def search(client, query):
    reply = await client.call_tool_mcp(SEARCH, {"query": query})
    assert not reply.isError
    return json.loads(reply.content[0].text)


async def run(client, runner, name, arguments):
    return await client.call_tool_mcp(runner, {"name": name, "arguments": arguments})


@pytest.mark.parametrize("count", [98, 96], ids=["cloud", "server-dc"])
async def test_first_list_and_reachable_catalog(monkeypatch, caplog, count):
    if count == 96:
        monkeypatch.setenv("JIRA_URL", "https://jira.example.test")
        monkeypatch.setenv("CONFLUENCE_URL", "https://wiki.example.test")

    monkeypatch.delenv("TOOL_LIST_PROFILE")
    async with Client(main_mcp) as client:
        original = {t.name: t for t in await client.list_tools()}
    assert len(original) == count
    for profile in ("", "typo"):
        caplog.clear()
        monkeypatch.setenv("TOOL_LIST_PROFILE", profile)
        async with Client(main_mcp) as client:
            assert await client.list_tools() == list(original.values())
            assert (await client.call_tool_mcp(SEARCH, {"query": "groups"})).isError
            assert (await run(client, READ, WATCHERS, ISSUE)).isError
        assert ("TOOL_LIST_PROFILE" in caplog.text) == bool(profile)

    monkeypatch.setenv("TOOL_LIST_PROFILE", "compact")
    # Stop at dispatch so every name, including destructive writes, is safe to try.
    dispatch = AsyncMock(return_value=CallToolResult(content=[]))
    monkeypatch.setattr(ErrorPreservingFastMCP, "_call_tool_mcp", dispatch)
    async with Client(main_mcp) as client:
        shown = {t.name: t for t in await client.list_tools()}
        assert len(shown) == 28
        assert shown.keys() - original.keys() == {SEARCH, READ, WRITE}
        assert all(shown[n] == original[n] for n in shown.keys() & original.keys())
        assert "partial" in shown[SEARCH].description
        assert "before" in shown[SEARCH].description
        for name in (SEARCH, READ, WRITE):
            assert shown[name].annotations.readOnlyHint is (name != WRITE)

        found = set()
        for group in (await search(client, "groups"))["groups"]:
            for entry in (await search(client, group))["tools"]:
                name = entry["name"]
                tool = original[name]
                assert name not in found
                found.add(name)
                assert entry["inputSchema"] == tool.inputSchema
                assert entry.get("outputSchema") == tool.outputSchema
                assert entry["description"] == tool.description
                write = "write" in tool.meta["fastmcp"]["tags"]
                assert entry["runner"] == (WRITE if write else READ)
                dispatch.reset_mock()
                await run(client, entry["runner"], name, {})
                dispatch.assert_awaited_once_with(name, {})
        assert found == original.keys()


async def test_keyword_and_exact_search(monkeypatch):
    dispatch = AsyncMock()
    monkeypatch.setattr(ErrorPreservingFastMCP, "_call_tool_mcp", dispatch)
    async with Client(main_mcp) as client:
        initial = await client.list_tools()
        hits = (await search(client, "list sprints on a board"))["tools"]
        assert 1 <= len(hits) <= 5
        assert hits[0]["name"] == "jira_get_sprints_from_board"
        assert (await search(client, hits[0]["name"]))["tools"] == hits[:1]
        assert len((await search(client, "jira_agile"))["tools"]) > 5
        assert (await search(client, "zzznomatches"))["tools"] == []
        for runner, name in (
            (READ, ADD),
            (WRITE, WATCHERS),
            (READ, "jira_unknown"),
            (READ, SEARCH),
            (READ, READ),
            (WRITE, WRITE),
            (READ, WRITE),
        ):
            reply = await run(client, runner, name, {})
            assert reply.isError and reply.content[0].text == f"Unknown tool: {name}"
        assert (await client.call_tool_mcp(SEARCH, {"query": []})).isError
        assert (await run(client, READ, WATCHERS, [])).isError
        assert await client.list_tools() == initial
    dispatch.assert_not_awaited()


@pytest.mark.parametrize(
    ("settings", "target"),
    [
        ({"TOOLSETS": "default"}, ADD),
        ({"ENABLED_TOOLS": WATCHERS}, ADD),
        ({"READ_ONLY_MODE": "true"}, ADD),
        ({"JIRA_URL": ""}, ADD),
        ({"JIRA_URL": "https://jira.example.test"}, "jira_move_issue"),
    ],
)
async def test_excluded_targets(monkeypatch, settings, target):
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    dispatch = AsyncMock()
    monkeypatch.setattr(ErrorPreservingFastMCP, "_call_tool_mcp", dispatch)
    async with Client(main_mcp) as client:
        names = {t.name for t in await client.list_tools()}
        if "READ_ONLY_MODE" in settings or "ENABLED_TOOLS" in settings:
            assert WRITE not in names
        assert (await search(client, target))["tools"] == []
        keywords = target.replace("_", " ")
        assert target not in {
            t["name"] for t in (await search(client, keywords))["tools"]
        }
        reply = await run(client, WRITE, target, {})
        assert reply.isError and reply.content[0].text == f"Unknown tool: {target}"
        if settings.get("JIRA_URL") != "":
            assert reply == await client.call_tool_mcp(target, {})
    dispatch.assert_not_awaited()


async def test_no_service_has_no_helpers(monkeypatch):
    monkeypatch.delenv("JIRA_URL")
    monkeypatch.delenv("CONFLUENCE_URL")
    async with Client(main_mcp) as client:
        assert await client.list_tools() == []
        assert (await client.call_tool_mcp(SEARCH, {"query": "groups"})).isError
        assert (await run(client, READ, WATCHERS, ISSUE)).isError
