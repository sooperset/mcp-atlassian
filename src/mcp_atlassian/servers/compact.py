"""Opt-in discovery for clients that can only call tools from the first list."""

import json
import re
from collections.abc import Callable, Sequence
from itertools import pairwise
from typing import Any

from fastmcp.exceptions import NotFoundError
from fastmcp.server.transforms.search import BM25SearchTransform
from fastmcp.tools import Tool
from mcp.types import (
    CallToolRequest,
    CallToolRequestParams,
    TextContent,
    ToolAnnotations,
)
from mcp.types import Tool as MCPTool
from pydantic import BaseModel, ConfigDict, Field

from mcp_atlassian.utils.toolsets import get_toolset_tag

# These names affect presentation only. Access still comes from the service tools.
PINNED = frozenset(
    {
        "confluence_add_comment",
        "confluence_create_page",
        "confluence_get_comments",
        "confluence_get_labels",
        "confluence_get_page",
        "confluence_get_page_children",
        "confluence_get_page_history",
        "confluence_reply_to_comment",
        "confluence_search",
        "confluence_update_page",
        "confluence_update_page_section",
        "jira_add_comment",
        "jira_create_issue",
        "jira_create_issue_link",
        "jira_get_create_fields",
        "jira_get_field_options",
        "jira_get_issue",
        "jira_get_project_issue_types",
        "jira_get_transitions",
        "jira_search",
        "jira_search_assignable_users",
        "jira_search_fields",
        "jira_search_projects",
        "jira_transition_issue",
        "jira_update_issue",
    }
)


class _Search(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    query: str = Field(min_length=1)


class _Run(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    name: str
    arguments: dict[str, Any]


SEARCH = MCPTool(
    name="search_tools",
    description=(
        "Find Jira and Confluence operations beyond the partial initial list. "
        "Search before giving up on a missing action or field. Use short English "
        "keywords for up to five matches, an exact tool name, or a group name "
        "for all its tools. Query 'groups' to list groups. Pass the chosen name "
        "and arguments matching inputSchema to its runner."
    ),
    inputSchema=_Search.model_json_schema(),
    annotations=ToolAnnotations(readOnlyHint=True),
)
READ = MCPTool(
    name="run_read_tool",
    description=(
        "Read data with a tool found by search_tools. Put its inputs in arguments."
    ),
    inputSchema=_Run.model_json_schema(),
    annotations=ToolAnnotations(readOnlyHint=True),
)
WRITE = MCPTool(
    name="run_write_tool",
    description=(
        "Run a write tool found by search_tools. Put its inputs in arguments. "
        "May change or delete data."
    ),
    inputSchema=_Run.model_json_schema(),
    annotations=ToolAnnotations(readOnlyHint=False),
)
HELPERS = frozenset({SEARCH.name, READ.name, WRITE.name})


def _runner(tool: Tool) -> str | None:
    """Require an unambiguous access tag on a service tool."""
    if tool.name in HELPERS or not get_toolset_tag(tool.tags):
        return None
    access = tool.tags & {"read", "write"}
    if access == {"read"}:
        return READ.name
    if access == {"write"}:
        return WRITE.name
    return None


def helpers(tools: Sequence[Tool]) -> list[MCPTool]:
    """Offer only runners with permitted targets in this request."""
    available = {_runner(t) for t in tools}
    runners = [r for r in (READ, WRITE) if r.name in available]
    if not runners:
        return []
    # Clients may search the initial list locally before exposing this helper.
    # Only advertise groups that are actually accessible in this request.
    groups = {tag for t in tools if _runner(t) and (tag := get_toolset_tag(t.tags))}
    discovery = SEARCH.model_copy(deep=True)
    discovery.description = f"{SEARCH.description} Groups: {', '.join(sorted(groups))}."
    return [discovery, *(tool.model_copy(deep=True) for tool in runners)]


async def _keywords(catalog: list[Tool], query: str) -> list[Tool]:
    """Favor operation names over incidental references in parameter descriptions."""
    words = re.findall(r"[a-z0-9]+", query)
    services = {"jira", "confluence"}.intersection(words)
    if len(services) == 1:
        catalog = [t for t in catalog if t.name.partition("_")[0] in services]
    if not catalog:
        return []

    # Match singular/plural nouns and split compounds such as "work log".
    terms = {word.removesuffix("s") for word in words if word not in services}

    def priority(tool: Tool) -> tuple[bool, bool, bool, int, int]:
        parts = tool.name.split("_")[1:]
        names = {p.removesuffix("s") for p in parts}
        for a, b in pairwise(words):
            if (a + b).removesuffix("s") in names:
                names.update((a.removesuffix("s"), b.removesuffix("s")))
        # Preserve full-text relevance for sentences with context beyond the name.
        if not terms or not terms <= names:
            return False, False, False, 0, 0
        # For a bare noun, prefer listing metadata to transferring files.
        listing = parts[0] in {"get", "list"}
        destructive = bool(tool.annotations and tool.annotations.destructiveHint)
        exact = len(set(parts).intersection(words))
        return True, listing, not destructive, exact, -len(parts)

    # Keep BM25 order within ties. Rerank before truncating, including tools
    # matched only by normalized name. The index lives for one request only.
    ranked = await BM25SearchTransform(max_results=len(catalog))._search(catalog, query)
    candidates = {t.name: t for t in ranked}
    for tool in catalog:
        if priority(tool)[0]:
            candidates.setdefault(tool.name, tool)
    return sorted(candidates.values(), key=priority, reverse=True)[:5]


async def search(
    tools: Sequence[Tool],
    arguments: dict[str, Any],
    describe: Callable[[Tool], MCPTool],
) -> list[TextContent]:
    """Search this request's permitted tools by group, name or English keywords."""
    catalog = [t for t in tools if _runner(t)]
    if not catalog:
        message = f"Unknown tool: {SEARCH.name}"
        raise NotFoundError(message)
    query = _Search.model_validate(arguments).query.strip().lower()
    groups = {tag for t in catalog if (tag := get_toolset_tag(t.tags))}
    matches: Sequence[Tool]
    if query == "groups":
        return [TextContent(type="text", text=json.dumps({"groups": sorted(groups)}))]
    group = query.removeprefix("groups ").strip()
    if group in groups:
        matches = [t for t in catalog if get_toolset_tag(t.tags) == group]
    elif query.startswith(("jira_", "confluence_")):
        matches = [t for t in catalog if t.name == query]
    else:
        matches = await _keywords(catalog, query)

    results = []
    for tool in matches:
        entry = describe(tool).model_dump(
            include={"name", "description", "inputSchema", "outputSchema"},
            exclude_none=True,
        )
        results.append({**entry, "runner": _runner(tool)})
    payload: dict[str, Any] = {"tools": results}
    if results:
        payload["hint"] = (
            "Discovery only. Call the chosen runner with the tool's name and "
            "an arguments object matching its inputSchema."
        )
    else:
        payload["hint"] = "Query 'groups', then search for a returned group name."
    return [TextContent(type="text", text=json.dumps(payload, separators=(",", ":")))]


def resolve(
    tools: Sequence[Tool], runner: str, arguments: dict[str, Any]
) -> CallToolRequest:
    """Build a normal call only for a currently permitted target of this kind."""
    call = _Run.model_validate(arguments)
    if not any(t.name == call.name and _runner(t) == runner for t in tools):
        message = f"Unknown tool: {call.name}"
        raise NotFoundError(message)
    return CallToolRequest(
        params=CallToolRequestParams(name=call.name, arguments=call.arguments)
    )
