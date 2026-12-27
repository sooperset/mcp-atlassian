"""Compact discovery through a client that only knows the initial list."""

import json
import re
from functools import partial
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp import Client
from mcp.types import EmbeddedResource, ImageContent

from mcp_atlassian.confluence.attachments import AttachmentsMixin
from mcp_atlassian.exceptions import ScopeViolationError
from mcp_atlassian.servers.error_handling import ErrorPreservingFastMCP
from mcp_atlassian.servers.main import main_mcp
from mcp_atlassian.utils import media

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


async def compare(client, runner, name, arguments):
    direct = await client.call_tool_mcp(name, arguments)
    assert await run(client, runner, name, arguments) == direct
    return direct


@pytest.mark.parametrize("count", [98, 96], ids=["cloud", "server-dc"])
async def test_first_list_and_reachable_catalog(monkeypatch, caplog, count):
    if count == 96:
        monkeypatch.setenv("JIRA_URL", "https://jira.example.test")
        monkeypatch.setenv("CONFLUENCE_URL", "https://wiki.example.test")

    monkeypatch.delenv("TOOL_LIST_PROFILE")
    async with Client(main_mcp) as client:
        original = {t.name: t for t in await client.list_tools()}
        invalid = await client.call_tool_mcp(WATCHERS, {})
        assert invalid.isError
    assert len(original) == count
    for profile in ("", "typo"):
        caplog.clear()
        monkeypatch.setenv("TOOL_LIST_PROFILE", profile)
        async with Client(main_mcp) as client:
            assert await client.list_tools() == list(original.values())
            assert await client.call_tool_mcp(WATCHERS, {}) == invalid
            assert (await client.call_tool_mcp(SEARCH, {"query": "groups"})).isError
            assert (await run(client, READ, WATCHERS, ISSUE)).isError
        assert ("TOOL_LIST_PROFILE" in caplog.text) == bool(profile)

    monkeypatch.setenv("TOOL_LIST_PROFILE", "compact")
    # Stop at dispatch so every name, including destructive writes, is safe to try.
    dispatch = AsyncMock(return_value=([], {"result": "ok"}))
    monkeypatch.setattr(ErrorPreservingFastMCP, "_call_tool_mcp", dispatch)
    async with Client(main_mcp) as client:
        shown = {t.name: t for t in await client.list_tools()}
        assert len(shown) == 28
        assert {
            "jira_get_issue",
            "confluence_search",
            "confluence_get_labels",
            "jira_create_issue_link",
        } <= shown.keys()
        assert not {"jira_edit_comment", "confluence_get_page_diff"} & shown.keys()
        assert not {WATCHERS, ADD} & shown.keys()
        assert shown.keys() - original.keys() == {READ, WRITE}
        assert all(shown[n] == original[n] for n in shown.keys() & original.keys())
        assert "jira_get_link_types" in shown
        assert shown[WRITE].annotations.destructiveHint is True
        assert sum(len(t.model_dump_json()) for t in shown.values()) * 2 < sum(
            len(t.model_dump_json()) for t in original.values()
        )
        for name in (READ, WRITE):
            assert shown[name].annotations.readOnlyHint is (name != WRITE)

        signatures = {}
        for runner in (READ, WRITE):
            for line in shown[runner].description.splitlines()[1:]:
                name, _, tail = line.partition("(")
                assert name not in signatures
                signatures[name] = runner
                tool = original[name]
                schema = tool.inputSchema
                params = tail.partition(")")[0].split(",")
                assert {p.partition(":")[0].rstrip("?") for p in params} == set(
                    schema["properties"]
                )
                for param in params:
                    key, _, kind = param.partition(":")
                    field = key.rstrip("?")
                    assert key.endswith("?") == (
                        field not in schema.get("required", [])
                    )
                    assert (kind or "string") == schema["properties"][field]["type"]
                assert ("[destructive]" in line) == bool(
                    tool.annotations.destructiveHint
                )
        assert signatures.keys() == original.keys() - shown.keys()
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
                assert entry["annotations"] == tool.annotations.model_dump(
                    exclude_none=True
                )
                write = "write" in tool.meta["fastmcp"]["tags"]
                assert entry["runner"] == (WRITE if write else READ)
                if name in signatures:
                    assert entry["runner"] == signatures[name]
                dispatch.reset_mock()
                assert not (await compare(client, entry["runner"], name, {})).isError
                assert dispatch.await_count == 2
                assert all(c.args == (name, {}) for c in dispatch.await_args_list)
        assert found == original.keys()


async def test_keyword_and_exact_search(monkeypatch):
    dispatch = AsyncMock()
    monkeypatch.setattr(ErrorPreservingFastMCP, "_call_tool_mcp", dispatch)
    async with Client(main_mcp) as client:
        initial = await client.list_tools()
        result = await search(client, "list sprints on a board")
        assert "runner" in result["hint"] and "arguments" in result["hint"]
        hits = result["tools"]
        assert 1 <= len(hits) <= 5
        assert hits[0]["name"] == "jira_get_sprints_from_board"
        assert (await search(client, hits[0]["name"]))["tools"] == hits[:1]
        assert len((await search(client, "jira_agile"))["tools"]) > 5
        assert await search(client, "groups jira_agile") == await search(
            client, "jira_agile"
        )
        empty = await search(client, "zzznomatches")
        assert empty["tools"] == [] and "groups" in empty["hint"]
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
    ("query", "expected"),
    [
        ("confluence attachment", "confluence_get_attachments"),
        ("confluence attachments", "confluence_get_attachments"),
        ("confluence upload attachment", "confluence_upload_attachment"),
        ("jira work log", "jira_get_worklog"),
        ("jira add worklogs", "jira_add_worklog"),
        ("jira create issue link", "jira_create_issue_link"),
        ("jira issue link", "jira_create_issue_link"),
        ("jira remove issue link", "jira_remove_issue_link"),
    ],
)
async def test_operation_names_rank_before_incidental_mentions(query, expected):
    async with Client(main_mcp) as client:
        hits = (await search(client, query))["tools"]
        assert 1 <= len(hits) <= 5
        assert hits[0]["name"] == expected
        assert all(t["name"].startswith(query.split()[0] + "_") for t in hits)


async def test_long_query_still_matches_permission_descriptions():
    async with Client(main_mcp) as client:
        result = await search(client, "Confluence check page access permissions user")
        assert "confluence_check_content_permissions" in {
            t["name"] for t in result["tools"]
        }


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
        listed = await client.list_tools()
        for tool in listed:
            assert not re.search(rf"\b{target}\b", tool.description or "")
            assert not re.search(rf"\b{target}\b", json.dumps(tool.inputSchema))
            assert tool.name != target
        names = {t.name for t in listed}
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


async def test_helper_description_respects_the_current_catalog(monkeypatch):
    hidden = "jira_get_worklog,jira_get_agile_boards,jira_get_project_versions"
    monkeypatch.setenv("ENABLED_TOOLS", f"{WATCHERS},{hidden}")
    async with Client(main_mcp) as client:
        tools = {t.name: t for t in await client.list_tools()}
        assert set(tools) == {READ}
        assert "Read-only" in tools[READ].description
        assert WATCHERS in tools[READ].description
        assert ADD not in tools[READ].description
        groups = (await search(client, "groups"))["groups"]
        assert "jira_watchers" in groups
        assert "confluence_labels" not in groups
        assert "jira_links" not in groups


async def test_filtered_references_in_pins_results_and_errors(monkeypatch):
    # Both a pinned operation and a hidden operation reference another tool.
    pinned = "jira_create_issue_link"
    hidden = "confluence_list_page_templates"
    enabled = [pinned, hidden, WATCHERS, "jira_get_worklog", "jira_get_agile_boards"]
    monkeypatch.setenv("ENABLED_TOOLS", ",".join(enabled))
    async with Client(main_mcp) as client:
        listed = {t.name: t for t in await client.list_tools()}
        assert hidden in listed[READ].description
        assert "jira_get_link_types" not in listed[pinned].model_dump_json()
        assert "jira_add_comment" not in listed[pinned].model_dump_json()
        entry = (await search(client, hidden))["tools"][0]
        error = await run(client, READ, hidden, {"limit": -1})
        assert error.isError
        for text in (json.dumps(entry), error.model_dump_json()):
            assert "confluence_get_page_template" not in text
        assert json.loads(error.content[1].text)["inputSchema"] == entry["inputSchema"]


async def test_bad_runner_arguments_return_only_the_matching_schema(jira):
    async with Client(main_mcp) as client:
        await client.list_tools()
        for runner, name in ((READ, WATCHERS), (WRITE, ADD)):
            for args in ({}, [], {"issue_key": "!"}):
                result = await run(client, runner, name, args)
                assert result.isError
                schema = json.loads(result.content[1].text)
                assert schema["name"] == name
                assert "issue_key" in schema["inputSchema"]["required"]
            other = WRITE if runner == READ else READ
            denied = await run(client, other, name, {})
            assert denied.isError and len(denied.content) == 1
            assert "inputSchema" not in denied.content[0].text
    jira.get_issue_watchers.assert_not_called()
    jira.add_watcher.assert_not_called()


@pytest.fixture
def jira(monkeypatch):
    fetcher = MagicMock()
    monkeypatch.setattr(
        "mcp_atlassian.servers.jira.get_jira_fetcher", AsyncMock(return_value=fetcher)
    )
    return fetcher


@pytest.fixture
def wiki(monkeypatch):
    fetcher = MagicMock()
    monkeypatch.setattr(
        "mcp_atlassian.servers.confluence.get_confluence_fetcher",
        AsyncMock(return_value=fetcher),
    )
    return fetcher


async def test_hidden_calls_keep_arguments_results_and_errors(jira):
    jira.get_issue_watchers.return_value = {"watchers": []}
    jira.add_watcher.return_value = {"success": True}
    async with Client(main_mcp) as client:
        await client.list_tools()
        for runner, name, args in (
            (READ, WATCHERS, ISSUE),
            (WRITE, ADD, {**ISSUE, "user_identifier": "alice"}),
        ):
            reply = await compare(client, runner, name, args)
            assert not reply.isError and reply.structuredContent
            invalid = await compare(client, runner, name, {**args, "issue_key": "!"})
            assert invalid.isError
        assert jira.get_issue_watchers.call_count == jira.add_watcher.call_count == 2
        jira.get_issue_watchers.assert_called_with("OPS-1")
        jira.add_watcher.assert_called_with("OPS-1", "alice")
        jira.get_issue_watchers.side_effect = ValueError("Lookup failed")
        error = await compare(client, READ, WATCHERS, ISSUE)
        assert error.isError and "Lookup failed" in str(error.content)


async def test_hidden_output_schema_is_still_checked(monkeypatch):
    bad_output = AsyncMock(return_value=([], {"result": 42}))
    monkeypatch.setattr(ErrorPreservingFastMCP, "_call_tool_mcp", bad_output)
    async with Client(main_mcp) as client:
        await client.list_tools()
        reply = await compare(client, READ, WATCHERS, ISSUE)
        assert reply.isError and "Output validation error" in str(reply.content)


async def test_project_and_space_scope_checks_run_before_service_calls(
    monkeypatch, jira, wiki
):
    monkeypatch.setenv("JIRA_PROJECTS_FILTER", "OPS")
    monkeypatch.setenv("CONFLUENCE_SPACES_FILTER", "DOC")
    jira.config.projects_filter = "OPS"
    wiki.config.spaces_filter = "DOC"
    jira.ensure_issue_allowed.side_effect = ScopeViolationError("Denied project")
    wiki.ensure_content_allowed.side_effect = ScopeViolationError("Denied space")
    async with Client(main_mcp) as client:
        project = await compare(
            client, WRITE, ADD, {"issue_key": "NO-1", "user_identifier": "alice"}
        )
        space = await compare(client, READ, "confluence_get_labels", {"page_id": "7"})
        assert project.isError and "Denied project" in str(project.content)
        assert space.isError and "Denied space" in str(space.content)
    jira.add_watcher.assert_not_called()
    wiki.get_page_labels.assert_not_called()


@pytest.mark.parametrize(
    ("name", "block"),
    [
        ("confluence_download_content_attachments", EmbeddedResource),
        ("confluence_get_page_images", ImageContent),
    ],
)
async def test_binary_blocks_and_per_call_byte_limit(monkeypatch, wiki, name, block):
    monkeypatch.setattr(media, "ATTACHMENT_CALL_MAX_BYTES", 8)
    wiki.get_content_attachments.return_value = {
        "success": True,
        "attachments": [
            {
                "id": str(n),
                "title": f"{n}.png",
                "_links": {"download": f"/{n}.png"},
                "extensions": {"mediaType": "image/png", "fileSize": 4},
            }
            for n in range(3)
        ],
    }
    wiki._resolve_attachment_download_url.side_effect = lambda url, **kw: url
    wiki.fetch_attachment_content.side_effect = [b"left", b"last"] * 2
    async with Client(main_mcp) as client:
        reply = await compare(client, READ, name, {"content_id": "42"})
    assert not reply.isError
    summary, first, second = reply.content
    assert isinstance(first, block) and isinstance(second, block)
    (failed,) = json.loads(summary.text)["failed"]
    assert failed["filename"] == "2.png" and "for one call" in failed["error"]
    assert wiki.fetch_attachment_content.call_count == 4


async def test_upload_respects_the_configured_directory(monkeypatch, wiki, tmp_path):
    monkeypatch.setenv("MCP_ATLASSIAN_FILES_DIR", str(tmp_path / "allowed"))
    wiki.upload_attachment.side_effect = partial(
        AttachmentsMixin.upload_attachment, wiki
    )
    args = {"content_id": "42", "file_path": str(tmp_path / "sample.txt")}
    async with Client(main_mcp) as client:
        reply = await compare(client, WRITE, "confluence_upload_attachment", args)
    result = json.loads(reply.content[0].text)["attachment"]
    assert not result["success"] and "resolves outside" in result["error"]
    wiki._upload_attachment_direct.assert_not_called()


@pytest.mark.parametrize(
    "settings",
    [
        {"TOOLSETS": "jira_fields"},
        {"TOOLSETS": "jira_comments"},
        {"TOOLSETS": "jira_transitions"},
        {"ENABLED_TOOLS": "jira_search,jira_get_issue"},
        {"ENABLED_TOOLS": WATCHERS},
        {"ENABLED_TOOLS": f"jira_search,{WATCHERS}"},
        {"ENABLED_TOOLS": f"{WATCHERS},jira_get_worklog"},
        {"ENABLED_TOOLS": f"jira_search,{ADD}", "READ_ONLY_MODE": "true"},
    ],
)
async def test_compact_never_lists_more_than_the_permitted_tools(monkeypatch, settings):
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("TOOL_LIST_PROFILE")
    async with Client(main_mcp) as client:
        original = await client.list_tools()
        assert original

    monkeypatch.setenv("TOOL_LIST_PROFILE", "compact")
    dispatch = AsyncMock(return_value=([], {"result": "ok"}))
    monkeypatch.setattr(ErrorPreservingFastMCP, "_call_tool_mcp", dispatch)
    async with Client(main_mcp) as client:
        shown = await client.list_tools()
        assert len(shown) <= len(original)
        if len(shown) == len(original):
            assert [t.name for t in shown] == [t.name for t in original]
        for tool in original:
            (entry,) = (await search(client, tool.name))["tools"]
            assert not (await compare(client, entry["runner"], tool.name, {})).isError
        assert dispatch.await_count == 2 * len(original)
        assert (await run(client, WRITE, ADD, ISSUE)).isError


async def test_helpers_appear_once_they_shorten_the_list(monkeypatch):
    hidden = f"{WATCHERS},jira_get_worklog,jira_get_link_types"
    monkeypatch.setenv("ENABLED_TOOLS", f"jira_search,{hidden}")
    async with Client(main_mcp) as client:
        assert {t.name for t in await client.list_tools()} == {
            "jira_search",
            "jira_get_link_types",
            READ,
        }
        (entry,) = (await search(client, WATCHERS))["tools"]
        assert entry["runner"] == READ
