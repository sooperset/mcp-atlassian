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
    CallToolResult,
    TextContent,
    ToolAnnotations,
)
from mcp.types import Tool as MCPTool
from pydantic import BaseModel, ConfigDict, Field, ValidationError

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
        "jira_get_link_types",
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


# Still callable by clients that cached the former discovery helper.
SEARCH = "search_tools"
READ = MCPTool(
    name="run_read_tool",
    description="Read data.",
    inputSchema=_Run.model_json_schema(),
    annotations=ToolAnnotations(readOnlyHint=True),
)
WRITE = MCPTool(
    name="run_write_tool",
    description="May change or delete data.",
    inputSchema=_Run.model_json_schema(),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True),
)
HELPERS = frozenset({SEARCH, READ.name, WRITE.name})

_HINTS = {
    "jira_get_issue_development_info": "PRs, commits, branches",
    "jira_get_issues_development_info": "PRs, commits, branches",
    "jira_get_sprints_from_board": "state active/future/closed",
    "jira_remove_watcher": "account_id on Cloud, username on Server/DC",
    "jira_edit_comment": "edit body or delete",
    "confluence_check_content_permissions": "check user or group access",
    "confluence_move_page": "append under target parent",
    "confluence_get_attachments": "list files without downloading",
}


def restrict_references(tool: MCPTool, permitted: set[str]) -> MCPTool:
    """Remove references to unavailable operations from a request-local copy."""

    def clean(text: str) -> str:
        return re.sub(
            r"\b(?:jira|confluence)_[a-z0-9_]+\b",
            lambda m: m[0] if m[0] in permitted else "an unavailable tool",
            text,
        )

    if tool.description:
        tool.description = clean(tool.description)
    for prop in tool.inputSchema.get("properties", {}).values():
        if "description" in prop:
            prop["description"] = clean(prop["description"])
    return tool


def _signature(tool: MCPTool) -> str:
    schema = tool.inputSchema
    required = schema.get("required", [])
    properties = schema.get("properties", {})
    args = []
    for name in sorted(properties, key=lambda p: p not in required):
        param = name if name in required else name + "?"
        kind = properties[name].get("type", "any")
        if kind != "string":
            param += f":{kind}"
        args.append(param)
    line = f"{tool.name}({','.join(args)})"
    if hint := _HINTS.get(tool.name):
        line += f" {hint}"
    if tool.annotations and tool.annotations.destructiveHint:
        line += " [destructive]"
    return line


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


def helpers(tools: Sequence[Tool], descriptors: Sequence[MCPTool]) -> list[MCPTool]:
    """Describe only the hidden operations permitted for this request."""
    routes = {t.name: _runner(t) for t in tools}
    read_only = WRITE.name not in routes.values()
    result = []
    for runner in (READ, WRITE):
        lines = [
            _signature(t)
            for t in descriptors
            if t.name not in PINNED and routes[t.name] == runner.name
        ]
        if not lines:
            continue
        helper = runner.model_copy(deep=True)
        helper.description = (
            ("Read-only access. No writes available. " if read_only else "")
            + f"{runner.description} "
            + 'Call directly with {"name":"...","arguments":{...}}. '
            "No search needed. ? means optional. Values are strings unless marked. "
            "Invalid arguments return the full schema.\n" + "\n".join(lines)
        )
        result.append(helper)
    return result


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
        message = f"Unknown tool: {SEARCH}"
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
    permitted = {t.name for t in tools}
    for tool in matches:
        entry = restrict_references(describe(tool), permitted).model_dump(
            include={
                "name",
                "description",
                "inputSchema",
                "outputSchema",
                "annotations",
            },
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


def argument_error(tool: MCPTool, reason: str) -> CallToolResult:
    """Return the permitted target's schema alongside an input error."""
    return CallToolResult(
        isError=True,
        content=[
            TextContent(type="text", text=reason),
            TextContent(type="text", text=tool.model_dump_json(exclude_none=True)),
        ],
    )


def resolve(
    tools: Sequence[Tool],
    runner: str,
    arguments: dict[str, Any],
    describe: Callable[[Tool], MCPTool],
) -> CallToolRequest | CallToolResult:
    """Build a normal call only for a currently permitted target of this kind."""
    name = arguments.get("name")
    if not isinstance(name, str):
        raise ValueError('Expected {"name":"...","arguments":{...}}')
    target = next((t for t in tools if t.name == name and _runner(t) == runner), None)
    if target is None:
        message = f"Unknown tool: {name}"
        raise NotFoundError(message)
    try:
        call = _Run.model_validate(arguments)
    except ValidationError as exc:
        descriptor = restrict_references(describe(target), {t.name for t in tools})
        return argument_error(descriptor, str(exc))
    return CallToolRequest(
        params=CallToolRequestParams(name=call.name, arguments=call.arguments)
    )
