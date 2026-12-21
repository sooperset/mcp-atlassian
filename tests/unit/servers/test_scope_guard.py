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


@pytest.mark.anyio
async def test_guard_allows_and_denies_with_personal_space_filters() -> None:
    wildcard_fetcher = _confluence_fetcher()
    wildcard_fetcher.config.spaces_filter = "ALLOWED,~*"

    def wildcard_get(url: str, *args: Any, **kwargs: Any) -> Any:
        if url == "https://example.atlassian.net/wiki/rest/api/space/~someone":
            payload: dict[str, Any] = {"key": "~someone", "type": "personal"}
        elif url == "https://example.atlassian.net/wiki/rest/api/content/10":
            payload = {"space": {"key": "~someone", "type": "personal"}}
        elif url == f"https://example.atlassian.net/wiki/rest/api/space/{FORBIDDEN}":
            payload = {"key": FORBIDDEN, "type": "global"}
        else:
            raise AssertionError(f"unexpected URL {url}")
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)

    wildcard_fetcher.confluence._session.get.side_effect = wildcard_get
    guard = ToolScopeGuard(
        CONFLUENCE_SCOPE_POLICY, AsyncMock(return_value=wildcard_fetcher)
    )
    app_wildcard = MainAppContext(
        full_confluence_config=ConfluenceConfig(
            url="https://example.atlassian.net/wiki",
            auth_type="basic",
            username="u",
            api_token="t",
            spaces_filter="ALLOWED,~*",
        )
    )
    await guard("get_page", {"ctx": _ctx(app_wildcard), "space_key": "~someone"})
    await guard("get_page", {"ctx": _ctx(app_wildcard), "space_key": "ALLOWED"})
    await guard(
        "move_page",
        {
            "ctx": _ctx(app_wildcard),
            "page_id": "10",
            "target_space_key": "~someone",
        },
    )
    await guard(
        "copy_page",
        {
            "ctx": _ctx(app_wildcard),
            "source_page_id": "10",
            "destination_space_key": "~someone",
        },
    )
    with pytest.raises(ScopeViolationError):
        await guard("get_page", {"ctx": _ctx(app_wildcard), "space_key": FORBIDDEN})

    current_user_fetcher = _confluence_fetcher()
    current_user_fetcher.config.spaces_filter = "ALLOWED,~"

    def current_user_get(url: str, *args: Any, **kwargs: Any) -> Any:
        if url == "https://example.atlassian.net/wiki/rest/api/user/current":
            payload: dict[str, Any] = {
                "type": "known",
                "personalSpace": {"key": "~me", "type": "personal"},
            }
        elif url == "https://example.atlassian.net/wiki/rest/api/content/123":
            payload = {"space": {"key": "~other", "type": "personal"}}
        else:
            raise AssertionError(f"unexpected URL {url}")
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)

    current_user_fetcher.confluence._session.get.side_effect = current_user_get
    guard_me = ToolScopeGuard(
        CONFLUENCE_SCOPE_POLICY, AsyncMock(return_value=current_user_fetcher)
    )
    app_me = MainAppContext(
        full_confluence_config=ConfluenceConfig(
            url="https://example.atlassian.net/wiki",
            auth_type="basic",
            username="u",
            api_token="t",
            spaces_filter="ALLOWED,~",
        )
    )
    await guard_me("get_page", {"ctx": _ctx(app_me), "space_key": "~me"})
    with pytest.raises(ScopeViolationError):
        await guard_me("get_page", {"ctx": _ctx(app_me), "space_key": "~other"})
    with pytest.raises(ScopeViolationError):
        await guard_me("get_page", {"ctx": _ctx(app_me), "page_id": "123"})


@pytest.mark.anyio
async def test_get_confluence_fetcher_isolates_personal_space_across_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two HTTP requests with different PATs get isolated personal-space caches."""
    from mcp_atlassian.servers.dependencies import (
        _validation_cache,
        get_confluence_fetcher,
    )

    _validation_cache.clear()
    monkeypatch.setenv("CONFLUENCE_URL", "https://confluence.internal")
    monkeypatch.setenv("CONFLUENCE_SPACES_FILTER", "~")

    shared_app = MainAppContext(
        full_confluence_config=ConfluenceConfig(
            url="https://confluence.internal",
            auth_type="pat",
            personal_token="operator-pat",
            spaces_filter="~",
        )
    )

    def make_ctx_and_request(token: str) -> tuple[Any, Any]:
        ctx = _ctx(shared_app)
        state = SimpleNamespace(
            confluence_fetcher=None,
            user_atlassian_auth_type="pat",
            user_atlassian_token=token,
            user_atlassian_email=None,
            user_atlassian_cloud_id=None,
            atlassian_service_headers={},
        )
        request = SimpleNamespace(url="https://mcp.local/mcp", state=state, headers={})
        return ctx, request

    def fake_confluence_ctor(
        url: str, token: str | None = None, **kwargs: Any
    ) -> MagicMock:
        backend = MagicMock()
        backend.url = url
        backend._session = MagicMock()
        user_key = "~alice" if token == "token-alice" else "~bob"
        backend.get.return_value = {
            "type": "known",
            "email": f"{user_key[1:]}@example.com",
            "displayName": user_key[1:].title(),
        }

        def session_get(req_url: str, params: Any = None) -> Any:
            assert req_url == "https://confluence.internal/rest/api/user/current"
            assert params == {"expand": "personalSpace"}
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {
                    "type": "known",
                    "personalSpace": {"key": user_key, "type": "personal"},
                },
            )

        backend._session.get.side_effect = session_get
        return backend

    ctx_alice, req_alice = make_ctx_and_request("token-alice")
    ctx_bob, req_bob = make_ctx_and_request("token-bob")

    with (
        patch(
            "mcp_atlassian.confluence.client.Confluence",
            side_effect=fake_confluence_ctor,
        ),
        patch(
            "mcp_atlassian.servers.dependencies.get_http_request",
            side_effect=[req_alice, req_bob],
        ),
    ):
        fetcher_alice = await get_confluence_fetcher(ctx_alice)
        fetcher_bob = await get_confluence_fetcher(ctx_bob)

    assert fetcher_alice is not fetcher_bob
    fetcher_alice.ensure_space_allowed("~alice")
    fetcher_bob.ensure_space_allowed("~bob")
    with pytest.raises(ScopeViolationError):
        fetcher_alice.ensure_space_allowed("~bob")
    with pytest.raises(ScopeViolationError):
        fetcher_bob.ensure_space_allowed("~alice")
