"""The project/space allowlist guards every Jira and Confluence tool.

These tests enumerate the registered tools instead of listing them by hand, so
a new tool (or a new argument on an existing tool) fails here until its
arguments are classified in ``mcp_atlassian.servers.scope_guard``.
"""

from __future__ import annotations

import inspect
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp import Client
from fastmcp.client import FastMCPTransport
from fastmcp.exceptions import ToolError
from requests import Response
from requests.exceptions import HTTPError

from mcp_atlassian.confluence import ConfluenceConfig, ConfluenceFetcher
from mcp_atlassian.exceptions import ScopeViolationError
from mcp_atlassian.jira import JiraConfig, JiraFetcher
from mcp_atlassian.servers.confluence import confluence_mcp
from mcp_atlassian.servers.context import MainAppContext
from mcp_atlassian.servers.jira import NUMERIC_ID_PATTERN, jira_mcp
from mcp_atlassian.servers.scope_guard import (
    CONFLUENCE_SCOPE_POLICY,
    JIRA_SCOPE_POLICY,
    ScopePolicy,
    ToolScopeGuard,
)

# Tools that take no project/space identifier. Search tools are bounded by the
# allowlist inside the JQL/CQL; project listings filter their results; the
# rest return instance-wide metadata.
JIRA_TOOLS_WITHOUT_SCOPED_ARGS = {
    "get_user_profile",
    "search",
    "search_fields",
    "get_link_types",
    "get_all_projects",
    "search_projects",
}
CONFLUENCE_TOOLS_WITHOUT_SCOPED_ARGS = {"search", "search_user"}

SERVERS = [
    pytest.param(jira_mcp, JIRA_SCOPE_POLICY, id="jira"),
    pytest.param(confluence_mcp, CONFLUENCE_SCOPE_POLICY, id="confluence"),
]


def _run(coro: Any) -> Any:
    import anyio

    async def runner() -> Any:
        return await coro

    return anyio.run(runner)


def _tools(server: Any) -> list[Any]:
    return list(_run(server.list_tools()))


def _params(tool: Any) -> list[str]:
    return list(inspect.signature(tool.fn).parameters)


@pytest.mark.parametrize(("server", "policy"), SERVERS)
def test_every_tool_argument_is_classified(server: Any, policy: ScopePolicy) -> None:
    unclassified = {
        tool.name: [p for p in _params(tool) if policy.classify(p) is None]
        for tool in _tools(server)
    }
    assert {k: v for k, v in unclassified.items() if v} == {}


@pytest.mark.parametrize(
    ("server", "policy", "expected"),
    [
        pytest.param(
            jira_mcp, JIRA_SCOPE_POLICY, JIRA_TOOLS_WITHOUT_SCOPED_ARGS, id="jira"
        ),
        pytest.param(
            confluence_mcp,
            CONFLUENCE_SCOPE_POLICY,
            CONFLUENCE_TOOLS_WITHOUT_SCOPED_ARGS,
            id="confluence",
        ),
    ],
)
def test_tools_without_scoped_arguments_are_pinned(
    server: Any, policy: ScopePolicy, expected: set[str]
) -> None:
    without = {
        tool.name
        for tool in _tools(server)
        if not any(p in policy.checks for p in _params(tool))
    }
    assert without == expected


@pytest.mark.parametrize(
    ("policy", "fetcher_cls"),
    [(JIRA_SCOPE_POLICY, JiraFetcher), (CONFLUENCE_SCOPE_POLICY, ConfluenceFetcher)],
)
def test_scope_checks_name_real_fetcher_methods(
    policy: ScopePolicy, fetcher_cls: type
) -> None:
    for name, check in policy.checks.items():
        method = getattr(check, "__name__", "")
        if method.startswith("ensure_"):
            assert callable(getattr(fetcher_cls, method, None)), (name, method)


@pytest.mark.parametrize(
    ("server", "policy", "fetcher_cls"),
    [
        pytest.param(jira_mcp, JIRA_SCOPE_POLICY, JiraFetcher, id="jira"),
        pytest.param(
            confluence_mcp, CONFLUENCE_SCOPE_POLICY, ConfluenceFetcher, id="confluence"
        ),
    ],
)
def test_tool_checks_name_real_tools_arguments_and_methods(
    server: Any, policy: ScopePolicy, fetcher_cls: type
) -> None:
    params = {tool.name: _params(tool) for tool in _tools(server)}
    for (tool_name, arg), check in policy.tool_checks.items():
        assert arg in params[tool_name], (tool_name, arg)
        assert arg in policy.checks, (tool_name, arg)
        assert callable(getattr(fetcher_cls, check.__name__, None)), check.__name__


# --- every scoped tool rejects an out-of-allowlist target -------------------

FORBIDDEN = "SECRET"


def _jira_fetcher(*, missing: bool = False) -> JiraFetcher:
    fetcher = JiraFetcher(
        config=JiraConfig(
            url="https://example.atlassian.net",
            auth_type="basic",
            username="u",
            api_token="t",
            projects_filter="ALLOWED",
        )
    )
    # Only the scope lookups exist: a tool body that runs fails at once
    # instead of looping over MagicMock pagination.
    backend = MagicMock(spec_set=["issue", "get"])
    backend.issue.return_value = {
        "key": f"{FORBIDDEN}-1",
        "fields": {"project": {"key": FORBIDDEN}},
    }
    if missing:
        backend.issue.side_effect = LookupError("404 Not Found")

    def get(path: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        if missing:
            raise LookupError("404 Not Found")
        if path.startswith("rest/agile/1.0/board/"):
            return {"location": {"projectKey": FORBIDDEN}}
        if path.startswith("rest/agile/1.0/sprint/"):
            return {"originBoardId": 7}
        if path.startswith("rest/api/2/version/"):
            return {"projectId": "10"}
        if path.startswith("rest/api/2/project/"):
            return {"key": FORBIDDEN}
        if path.startswith("rest/api/2/issueLink/"):
            return {
                "inwardIssue": {"key": f"{FORBIDDEN}-1"},
                "outwardIssue": {"key": f"{FORBIDDEN}-2"},
            }
        if path.startswith("rest/servicedeskapi/servicedesk/"):
            return {"projectKey": FORBIDDEN}
        raise AssertionError(f"unexpected Jira GET {path}")

    backend.get.side_effect = get
    fetcher.jira = backend
    return fetcher


def _confluence_fetcher(*, missing: bool = False) -> ConfluenceFetcher:
    fetcher = ConfluenceFetcher(
        config=ConfluenceConfig(
            url="https://example.atlassian.net/wiki",
            auth_type="basic",
            username="u",
            api_token="t",
            spaces_filter="ALLOWED",
        )
    )
    backend = MagicMock(spec_set=["url", "_session"])
    backend.url = "https://example.atlassian.net/wiki"

    def session_get(url: str, *args: Any, **kwargs: Any) -> Any:
        if missing:
            raise LookupError("404 Not Found")
        if "/api/v2/spaces/" in url:
            payload: dict[str, Any] = {"key": FORBIDDEN}
        else:
            payload = {"space": {"key": FORBIDDEN}}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)

    backend._session.get.side_effect = session_get
    fetcher.confluence = backend
    return fetcher


_JIRA_VALUES: dict[str, Any] = {
    "issue_key": f"{FORBIDDEN}-1",
    "inward_issue_key": f"{FORBIDDEN}-1",
    "outward_issue_key": f"{FORBIDDEN}-2",
    "epic_key": f"{FORBIDDEN}-3",
    "issue_keys": f"{FORBIDDEN}-1",
    "issue_ids_or_keys": f"{FORBIDDEN}-1",
    "project_key": FORBIDDEN,
    "target_project_key": FORBIDDEN,
    "board_id": "7",
    "sprint_id": "8",
    "version_id": "9",
    "link_id": "10",
    "service_desk_id": "11",
    "issues": json.dumps(
        [{"project_key": FORBIDDEN, "summary": "s", "issue_type": "Task"}]
    ),
}
_CONFLUENCE_VALUES: dict[str, Any] = {
    "page_id": "123",
    "parent_id": "124",
    "target_parent_id": "125",
    "source_page_id": "126",
    "destination_parent_id": "127",
    "content_id": "128",
    "comment_id": "129",
    "attachment_id": "att130",
    "space_key": FORBIDDEN,
    "target_space_key": FORBIDDEN,
    "destination_space_key": FORBIDDEN,
    "space_id": "131",
    "template_id": "132",
}


def _schema_type(schema: dict[str, Any]) -> str | None:
    if "type" in schema:
        return schema["type"]
    for option in schema.get("anyOf", []):
        if option.get("type") != "null":
            return option.get("type")
    return None


def _dummy(schema: dict[str, Any]) -> Any:
    if schema.get("pattern") == NUMERIC_ID_PATTERN:
        return "1"
    return {
        "string": "x",
        "integer": 1,
        "number": 1,
        "boolean": False,
        "array": [],
        "object": {},
    }.get(_schema_type(schema) or "string", "x")


def _arguments(tool: Any, values: dict[str, Any]) -> dict[str, Any]:
    props = tool.parameters.get("properties", {})
    required = set(tool.parameters.get("required", []))
    args: dict[str, Any] = {}
    for name, schema in props.items():
        if name in values:
            value = values[name]
            if _schema_type(schema) == "array" and isinstance(value, str):
                value = [value]
            elif _schema_type(schema) == "integer":
                value = int(value) if str(value).isdigit() else 1
            args[name] = value
        elif name in required:
            args[name] = _dummy(schema)
    return args


def _scoped_tool_ids(server: Any, policy: ScopePolicy) -> list[str]:
    return [
        tool.name
        for tool in _tools(server)
        if any(p in policy.checks for p in _params(tool))
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("tool_name", _scoped_tool_ids(jira_mcp, JIRA_SCOPE_POLICY))
async def test_every_jira_tool_rejects_forbidden_project(tool_name: str) -> None:
    fetcher = _jira_fetcher()
    tool = await jira_mcp.get_tool(tool_name)
    with patch(
        "mcp_atlassian.servers.jira.get_jira_fetcher",
        AsyncMock(return_value=fetcher),
    ):
        async with Client(transport=FastMCPTransport(jira_mcp)) as client:
            with pytest.raises(ToolError, match="outside the configured"):
                await client.call_tool(tool_name, _arguments(tool, _JIRA_VALUES))
    # Only scope lookups reached the backend: the tool body never ran.
    called = {call[0] for call in fetcher.jira.method_calls}
    assert called <= {"issue", "get"}, called


@pytest.mark.anyio
@pytest.mark.parametrize(
    "tool_name", _scoped_tool_ids(confluence_mcp, CONFLUENCE_SCOPE_POLICY)
)
async def test_every_confluence_tool_rejects_forbidden_space(tool_name: str) -> None:
    fetcher = _confluence_fetcher()
    tool = await confluence_mcp.get_tool(tool_name)
    with patch(
        "mcp_atlassian.servers.confluence.get_confluence_fetcher",
        AsyncMock(return_value=fetcher),
    ):
        async with Client(transport=FastMCPTransport(confluence_mcp)) as client:
            with pytest.raises(ToolError, match="outside the configured"):
                await client.call_tool(tool_name, _arguments(tool, _CONFLUENCE_VALUES))
    called = {call[0] for call in fetcher.confluence.method_calls}
    assert called <= {"_session.get"}, called


async def _denial_text(server: Any, getter: str, fetcher: Any, tool_name: str) -> str:
    tool = await server.get_tool(tool_name)
    values = _JIRA_VALUES if server is jira_mcp else _CONFLUENCE_VALUES
    with patch(getter, AsyncMock(return_value=fetcher)):
        async with Client(transport=FastMCPTransport(server)) as client:
            with pytest.raises(ToolError, match="outside the configured") as exc:
                await client.call_tool(tool_name, _arguments(tool, values))
    return str(exc.value)


@pytest.mark.anyio
@pytest.mark.security_regression
@pytest.mark.parametrize("tool_name", _scoped_tool_ids(jira_mcp, JIRA_SCOPE_POLICY))
async def test_jira_denial_reads_the_same_for_missing_targets(tool_name: str) -> None:
    """A denial never shows whether the target exists or what it belongs to."""
    getter = "mcp_atlassian.servers.jira.get_jira_fetcher"
    existing = await _denial_text(jira_mcp, getter, _jira_fetcher(), tool_name)
    missing = await _denial_text(
        jira_mcp, getter, _jira_fetcher(missing=True), tool_name
    )
    assert existing == missing


@pytest.mark.anyio
@pytest.mark.security_regression
@pytest.mark.parametrize(
    "tool_name", _scoped_tool_ids(confluence_mcp, CONFLUENCE_SCOPE_POLICY)
)
async def test_confluence_denial_reads_the_same_for_missing_targets(
    tool_name: str,
) -> None:
    getter = "mcp_atlassian.servers.confluence.get_confluence_fetcher"
    existing = await _denial_text(
        confluence_mcp, getter, _confluence_fetcher(), tool_name
    )
    missing = await _denial_text(
        confluence_mcp, getter, _confluence_fetcher(missing=True), tool_name
    )
    assert existing == missing


# --- guard behaviour ----------------------------------------------------------


def _ctx(app: MainAppContext | None) -> Any:
    lifespan = {"app_lifespan_context": app} if app is not None else {}
    return SimpleNamespace(request_context=SimpleNamespace(lifespan_context=lifespan))


@pytest.mark.anyio
async def test_guard_skips_fetcher_when_no_filter_configured() -> None:
    getter = AsyncMock()
    guard = ToolScopeGuard(JIRA_SCOPE_POLICY, getter)
    app = MainAppContext(
        full_jira_config=JiraConfig(
            url="https://example.atlassian.net",
            auth_type="basic",
            username="u",
            api_token="t",
        )
    )
    await guard("get_issue", {"ctx": _ctx(app), "issue_key": "ANY-1"})
    getter.assert_not_awaited()


@pytest.mark.anyio
async def test_guard_allows_in_allowlist_target() -> None:
    fetcher = _jira_fetcher()
    fetcher.jira.issue.return_value = {
        "key": "ALLOWED-1",
        "fields": {"project": {"key": "ALLOWED"}},
    }
    guard = ToolScopeGuard(JIRA_SCOPE_POLICY, AsyncMock(return_value=fetcher))
    await guard("get_issue", {"ctx": _ctx(None), "issue_key": "ALLOWED-1"})


@pytest.mark.anyio
async def test_guard_refuses_unclassified_argument_under_filter() -> None:
    guard = ToolScopeGuard(JIRA_SCOPE_POLICY, AsyncMock(return_value=_jira_fetcher()))
    with pytest.raises(ScopeViolationError, match="cannot be used"):
        await guard("new_tool", {"ctx": _ctx(None), "mystery_id": "1"})


@pytest.mark.anyio
async def test_guard_ignores_empty_optional_targets() -> None:
    fetcher = _jira_fetcher()
    guard = ToolScopeGuard(JIRA_SCOPE_POLICY, AsyncMock(return_value=fetcher))
    await guard(
        "get_agile_boards",
        {"ctx": _ctx(None), "project_key": None, "board_name": "b"},
    )
    assert fetcher.jira.method_calls == []


@pytest.mark.anyio
async def test_guard_refuses_fetcher_without_operator_filter() -> None:
    """A per-request fetcher whose config lost the operator filter is refused."""
    fetcher = _jira_fetcher()
    fetcher.config.projects_filter = None
    guard = ToolScopeGuard(JIRA_SCOPE_POLICY, AsyncMock(return_value=fetcher))
    app = MainAppContext(
        full_jira_config=JiraConfig(
            url="https://example.atlassian.net",
            auth_type="basic",
            username="u",
            api_token="t",
            projects_filter="ALLOWED",
        )
    )
    with pytest.raises(ScopeViolationError):
        await guard("get_issue", {"ctx": _ctx(app), "issue_key": f"{FORBIDDEN}-1"})


@pytest.mark.anyio
async def test_guard_reads_operator_filter_from_env_without_lifespan_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Header-only deployments have no lifespan config; the env var still binds."""
    monkeypatch.setenv("JIRA_PROJECTS_FILTER", "ALLOWED")
    fetcher = _jira_fetcher()
    fetcher.config.projects_filter = None
    guard = ToolScopeGuard(JIRA_SCOPE_POLICY, AsyncMock(return_value=fetcher))
    with pytest.raises(ScopeViolationError):
        await guard("get_issue", {"ctx": _ctx(None), "issue_key": f"{FORBIDDEN}-1"})


@pytest.mark.anyio
async def test_guard_refuses_fetcher_with_different_filter() -> None:
    fetcher = _jira_fetcher()
    fetcher.config.projects_filter = f"ALLOWED,{FORBIDDEN}"
    guard = ToolScopeGuard(JIRA_SCOPE_POLICY, AsyncMock(return_value=fetcher))
    app = MainAppContext(
        full_jira_config=JiraConfig(
            url="https://example.atlassian.net",
            auth_type="basic",
            username="u",
            api_token="t",
            projects_filter="ALLOWED",
        )
    )
    with pytest.raises(ScopeViolationError):
        await guard("get_issue", {"ctx": _ctx(app), "issue_key": f"{FORBIDDEN}-1"})


# Refused by the scope guard, by the argument schema, or by the tool's own
# input parsing before any backend call.
_EMPTY_REFUSED = "outside the configured|String should match pattern|Invalid JSON"


def _empty_values(values: dict[str, Any]) -> dict[str, Any]:
    return {name: "" for name in values}


@pytest.mark.anyio
@pytest.mark.parametrize("tool_name", _scoped_tool_ids(jira_mcp, JIRA_SCOPE_POLICY))
async def test_every_jira_tool_rejects_empty_scoped_argument(tool_name: str) -> None:
    fetcher = _jira_fetcher()
    tool = await jira_mcp.get_tool(tool_name)
    with patch(
        "mcp_atlassian.servers.jira.get_jira_fetcher",
        AsyncMock(return_value=fetcher),
    ):
        async with Client(transport=FastMCPTransport(jira_mcp)) as client:
            with pytest.raises(ToolError, match=_EMPTY_REFUSED):
                await client.call_tool(
                    tool_name, _arguments(tool, _empty_values(_JIRA_VALUES))
                )
    called = {call[0] for call in fetcher.jira.method_calls}
    assert called <= {"issue", "get"}, called


@pytest.mark.anyio
@pytest.mark.parametrize(
    "tool_name", _scoped_tool_ids(confluence_mcp, CONFLUENCE_SCOPE_POLICY)
)
async def test_every_confluence_tool_rejects_empty_scoped_argument(
    tool_name: str,
) -> None:
    fetcher = _confluence_fetcher()
    tool = await confluence_mcp.get_tool(tool_name)
    with patch(
        "mcp_atlassian.servers.confluence.get_confluence_fetcher",
        AsyncMock(return_value=fetcher),
    ):
        async with Client(transport=FastMCPTransport(confluence_mcp)) as client:
            with pytest.raises(ToolError, match=_EMPTY_REFUSED):
                await client.call_tool(
                    tool_name, _arguments(tool, _empty_values(_CONFLUENCE_VALUES))
                )
    called = {call[0] for call in fetcher.confluence.method_calls}
    assert called <= {"_session.get"}, called


@pytest.mark.anyio
async def test_guard_checks_share_the_site_worker_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scope checks go through the per-site worker slots like tool calls."""
    import dataclasses
    import threading

    import anyio

    from mcp_atlassian.servers.async_utils import FETCHER_MAX_WORKERS_ENV

    monkeypatch.setenv(FETCHER_MAX_WORKERS_ENV, "1")
    lock = threading.Lock()
    active = 0
    max_active = 0
    second_entered = threading.Event()
    entered = 0

    def check(fetcher: Any, value: str) -> None:
        nonlocal active, max_active, entered
        with lock:
            active += 1
            entered += 1
            max_active = max(max_active, active)
            if entered == 2:
                second_entered.set()
        if entered == 1:
            # With the limit honoured the second check cannot start yet.
            second_entered.wait(1.0)
        with lock:
            active -= 1

    policy = dataclasses.replace(
        JIRA_SCOPE_POLICY,
        checks={**JIRA_SCOPE_POLICY.checks, "issue_key": check},
    )
    fetcher = _jira_fetcher()
    guard = ToolScopeGuard(policy, AsyncMock(return_value=fetcher))

    async with anyio.create_task_group() as tg:
        for key in ("ALLOWED-1", "ALLOWED-2"):
            tg.start_soon(guard, "get_issue", {"ctx": _ctx(None), "issue_key": key})

    assert entered == 2
    assert max_active == 1


def _allowed_update_fetcher() -> JiraFetcher:
    fetcher = JiraFetcher(
        config=JiraConfig(
            url="https://example.atlassian.net",
            auth_type="basic",
            username="u",
            api_token="t",
            projects_filter="ALLOWED",
        )
    )
    issue = {
        "id": "1",
        "key": "ALLOWED-1",
        "fields": {"project": {"key": "ALLOWED"}, "summary": "s"},
    }
    backend = MagicMock(spec_set=["issue", "get", "get_issue", "update_issue"])
    backend.issue.return_value = issue
    backend.get_issue.return_value = issue
    fetcher.jira = backend
    return fetcher


def _sent_update_fields(fetcher: JiraFetcher) -> list[dict[str, Any]]:
    return [
        call.kwargs["update"]["fields"]
        for call in fetcher.jira.update_issue.call_args_list
    ]


@pytest.mark.anyio
async def test_update_issue_fields_cannot_set_project() -> None:
    fetcher = _allowed_update_fetcher()
    with patch(
        "mcp_atlassian.servers.jira.get_jira_fetcher",
        AsyncMock(return_value=fetcher),
    ):
        async with Client(transport=FastMCPTransport(jira_mcp)) as client:
            try:
                await client.call_tool(
                    "update_issue",
                    {
                        "issue_key": "ALLOWED-1",
                        "fields": json.dumps(
                            {"fields": {"project": {"key": FORBIDDEN}}}
                        ),
                    },
                )
            except ToolError:
                pass
    assert all("project" not in sent for sent in _sent_update_fields(fetcher))


@pytest.mark.anyio
async def test_update_issue_additional_fields_drop_project() -> None:
    fetcher = _allowed_update_fetcher()
    with (
        patch(
            "mcp_atlassian.servers.jira.get_jira_fetcher",
            AsyncMock(return_value=fetcher),
        ),
        patch.object(
            JiraFetcher,
            "_generate_field_map",
            return_value={"project": "project", "summary": "summary"},
        ),
    ):
        async with Client(transport=FastMCPTransport(jira_mcp)) as client:
            try:
                await client.call_tool(
                    "update_issue",
                    {
                        "issue_key": "ALLOWED-1",
                        "additional_fields": json.dumps(
                            {"project": {"key": FORBIDDEN}, "summary": "t"}
                        ),
                    },
                )
            except ToolError:
                pass
    sent = _sent_update_fields(fetcher)
    assert sent == [{"summary": "t"}]


# --- Confluence page references (URL / tiny link) in get_page -----------------

_WIKI = "https://example.atlassian.net/wiki"
_PAGE_URL = f"{_WIKI}/spaces/TEAM/pages/123456789/Some+Title"
_PAGE_URL_NO_TITLE = f"{_WIKI}/spaces/TEAM/pages/123456789"
_PAGE_ID_URL = f"{_WIKI}/pages/viewpage.action?pageId=123456789"
_TINY_URL = f"{_WIKI}/x/sWjeOg"  # tiny link of page 987654321


def _routed_confluence_fetcher(
    spaces_filter: str | None, space_by_page: dict[str, str]
) -> ConfluenceFetcher:
    """A basic-auth Cloud fetcher whose v1 content lookups answer from a dict.

    ``get_page_content`` is stubbed so a test can see which ID the tool fetched.
    """
    fetcher = ConfluenceFetcher(
        config=ConfluenceConfig(
            url=_WIKI,
            auth_type="basic",
            username="u",
            api_token="t",
            spaces_filter=spaces_filter,
        )
    )
    backend = MagicMock(spec_set=["url", "_session"])
    backend.url = _WIKI

    def session_get(url: str, *args: Any, **kwargs: Any) -> Any:
        page_id = url.rsplit("/", 1)[-1]
        if url != f"{_WIKI}/rest/api/content/{page_id}" or page_id not in space_by_page:
            response = Response()
            response.status_code = 404
            raise HTTPError(response=response)
        payload = {"space": {"key": space_by_page[page_id]}}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)

    backend._session.get.side_effect = session_get
    fetcher.confluence = backend
    page = MagicMock()
    page.content = "body"
    page.to_simplified_dict.return_value = {"title": "T"}
    fetcher.get_page_content = MagicMock(return_value=page)  # type: ignore[method-assign]
    return fetcher


async def _call_confluence_tool(
    fetcher: ConfluenceFetcher, tool_name: str, arguments: dict[str, Any]
) -> Any:
    with patch(
        "mcp_atlassian.servers.confluence.get_confluence_fetcher",
        AsyncMock(return_value=fetcher),
    ):
        async with Client(transport=FastMCPTransport(confluence_mcp)) as client:
            return await client.call_tool(tool_name, arguments)


def _scope_lookups(fetcher: ConfluenceFetcher) -> list[str]:
    return [c.args[0] for c in fetcher.confluence._session.get.call_args_list]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("reference", "page_id"),
    [
        pytest.param("123456789", "123456789", id="numeric-id"),
        pytest.param(_PAGE_URL, "123456789", id="page-url"),
        pytest.param(_PAGE_URL_NO_TITLE, "123456789", id="page-url-without-title"),
        pytest.param(_PAGE_ID_URL, "123456789", id="viewpage-pageId-url"),
        pytest.param(_TINY_URL, "987654321", id="tiny-link"),
    ],
)
async def test_get_page_allows_reference_to_page_in_allowed_space(
    reference: str, page_id: str
) -> None:
    fetcher = _routed_confluence_fetcher("TEAM", {page_id: "TEAM"})
    await _call_confluence_tool(fetcher, "get_page", {"page_id": reference})
    # The space check and the fetch address the same page.
    assert _scope_lookups(fetcher) == [f"{_WIKI}/rest/api/content/{page_id}"]
    fetcher.get_page_content.assert_called_once_with(page_id, convert_to_markdown=True)


@pytest.mark.anyio
@pytest.mark.security_regression
@pytest.mark.parametrize(
    ("reference", "page_id"),
    [
        pytest.param("123456789", "123456789", id="numeric-id"),
        pytest.param(_PAGE_URL, "123456789", id="page-url"),
        pytest.param(_PAGE_ID_URL, "123456789", id="viewpage-pageId-url"),
        pytest.param(_TINY_URL, "987654321", id="tiny-link"),
    ],
)
async def test_get_page_denies_reference_to_page_in_other_space(
    reference: str, page_id: str
) -> None:
    # The URL names an allowed space, but the page it resolves to is not in it.
    fetcher = _routed_confluence_fetcher("TEAM", {page_id: "SECRET"})
    with pytest.raises(ToolError, match="outside the configured"):
        await _call_confluence_tool(fetcher, "get_page", {"page_id": reference})
    fetcher.get_page_content.assert_not_called()


@pytest.mark.anyio
@pytest.mark.security_regression
@pytest.mark.parametrize(
    "reference",
    [
        pytest.param(f"{_WIKI}/spaces/TEAM/overview", id="space-url-without-page"),
        pytest.param(f"{_WIKI}/spaces/TEAM/pages/abc", id="non-numeric-page"),
        pytest.param(f"{_WIKI}/x/N4CIOA", id="undecodable-tiny-link"),
        pytest.param("not a page reference", id="garbage"),
        pytest.param(f"{_WIKI}/spaces/TEAM/pages/999", id="unknown-page"),
    ],
)
async def test_get_page_denies_unresolvable_reference(reference: str) -> None:
    fetcher = _routed_confluence_fetcher("TEAM", {"123456789": "TEAM"})
    with pytest.raises(ToolError, match="outside the configured"):
        await _call_confluence_tool(fetcher, "get_page", {"page_id": reference})
    fetcher.get_page_content.assert_not_called()


@pytest.mark.anyio
@pytest.mark.security_regression
@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        pytest.param("get_comments", {"page_id": _PAGE_URL}, id="get_comments"),
        pytest.param("get_page_children", {"parent_id": _PAGE_URL}, id="children"),
    ],
)
async def test_other_tools_do_not_resolve_page_urls(
    tool_name: str, arguments: dict[str, Any]
) -> None:
    """Only get_page documents URLs; elsewhere the raw value is what is used."""
    fetcher = _routed_confluence_fetcher("TEAM", {"123456789": "TEAM"})
    with pytest.raises(ToolError, match="outside the configured"):
        await _call_confluence_tool(fetcher, tool_name, arguments)
    assert f"{_WIKI}/rest/api/content/123456789" not in _scope_lookups(fetcher)


@pytest.mark.anyio
async def test_get_page_reference_without_filter_makes_no_scope_calls() -> None:
    fetcher = _routed_confluence_fetcher(None, {})
    await _call_confluence_tool(fetcher, "get_page", {"page_id": _PAGE_URL})
    assert _scope_lookups(fetcher) == []
    fetcher.get_page_content.assert_called_once_with(
        "123456789", convert_to_markdown=True
    )
