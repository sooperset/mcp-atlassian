"""Jira board and sprint ids placed in a REST path stay one encoded path segment.

The fetcher runs with a real requests session; only the HTTP adapter's
``send`` is replaced, so the recorded URL is the one that would go on the wire.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import patch
from urllib.parse import quote, urlsplit

import pytest
import requests

from mcp_atlassian.jira import JiraConfig, JiraFetcher
from mcp_atlassian.jira.issues import IssuesMixin
from mcp_atlassian.utils.ssrf_adapter import SsrfPinningAdapter

Sent = list[tuple[str, str]]

_ID = "1/zz?q=1#f"
_ENC = quote(_ID, safe="")


def _response(request: requests.PreparedRequest) -> Any:
    response = requests.Response()
    response.status_code = 200
    response.url = str(request.url)
    response.request = request
    response.headers["Content-Type"] = "application/json"
    response._content = json.dumps(
        {
            "values": [],
            "issues": [],
            "fields": {"attachment": []},
            "watchers": [],
            "worklogs": [],
            "transitions": [],
            "issueLinkTypes": [],
            "total": 0,
            "id": 1,
            "name": "s",
        }
    ).encode()
    return response


@pytest.fixture
def wire() -> Iterator[Sent]:
    sent: Sent = []

    def send(self: Any, request: Any, **kwargs: Any) -> Any:
        target = urlsplit(request.url)
        path = target.path + (f"?{target.query}" if target.query else "")
        sent.append((request.method, path))
        return _response(request)

    with patch.object(SsrfPinningAdapter, "send", send):
        yield sent


def _sent(wire: Sent, method: str, expected: str) -> bool:
    """Return whether ``method`` went to exactly the ``expected`` path."""
    return any(m == method and p.split("?", 1)[0] == expected for m, p in wire)


def _cloud_basic() -> JiraFetcher:
    return JiraFetcher(
        config=JiraConfig(
            url="https://example.atlassian.net",
            auth_type="basic",
            username="u@example.invalid",
            api_token="dummy",
        )
    )


Call = Callable[[JiraFetcher, str], Any]

_CASES = [
    pytest.param(
        lambda f, i: f.get_all_sprints_from_board(i),
        "GET",
        "/rest/agile/1.0/board/{id}/sprint",
        id="sprints_from_board",
    ),
    pytest.param(
        lambda f, i: f.get_board_issues(i, "project = PROJ"),
        "GET",
        "/rest/software/1.0/board/{id}/issue",
        id="board_issues",
    ),
    pytest.param(
        lambda f, i: f.update_sprint(i, "s", None, None, None, None),
        "POST",
        "/rest/agile/1.0/sprint/{id}",
        id="update_sprint",
    ),
    pytest.param(
        lambda f, i: f.add_issues_to_sprint(i, ["PROJ-1"]),
        "POST",
        "/rest/agile/1.0/sprint/{id}/issue",
        id="add_issues_to_sprint",
    ),
]


def _run(call: Call, value: str) -> None:
    try:
        call(_cloud_basic(), value)
    except Exception:  # noqa: BLE001 - only the wire path matters
        pass


@pytest.mark.parametrize(("call", "method", "expected"), _CASES)
def test_jira_agile_call_sends_plain_id(
    wire: Sent, call: Call, method: str, expected: str
) -> None:
    _run(call, "1")
    assert _sent(wire, method, expected.format(id="1")), wire


@pytest.mark.parametrize(("call", "method", "expected"), _CASES)
def test_jira_agile_call_encodes_id(
    wire: Sent, call: Call, method: str, expected: str
) -> None:
    _run(call, _ID)
    assert _sent(wire, method, expected.format(id=_ENC)), wire
    assert not any("/zz" in p for _, p in wire), wire


# Keys and ids handed to atlassian-python-api methods that build the REST path
# themselves. A plain key or id must reach the wire unchanged.

_API = "/rest/api/2"


def _server_pat(**overrides: Any) -> JiraFetcher:
    return JiraFetcher(
        config=JiraConfig(
            url="https://jira.example.invalid",
            auth_type="pat",
            personal_token="dummy",
            **overrides,
        )
    )


def _cloud_scoped() -> JiraFetcher:
    return JiraFetcher(
        config=JiraConfig(
            url="https://example.atlassian.net",
            auth_type="basic",
            username="u@example.invalid",
            api_token="dummy",
            projects_filter="PROJ",
        )
    )


def _cloud_internal_only() -> JiraFetcher:
    return JiraFetcher(
        config=JiraConfig(
            url="https://example.atlassian.net",
            auth_type="basic",
            username="u@example.invalid",
            api_token="dummy",
            internal_only_projects=frozenset({"SEC"}),
        )
    )


Make = Callable[[], JiraFetcher]


def _with_bug_type(fetcher: JiraFetcher) -> JiraFetcher:
    """Give the project one issue type so createmeta field lookups run."""
    fetcher.get_project_issue_types = (  # type: ignore[method-assign]
        lambda _key: [{"id": "10", "name": "Bug"}]
    )
    return fetcher


def _with_done_transition(fetcher: JiraFetcher) -> JiraFetcher:
    """Offer one transition to "Done" so a status update posts it."""
    fetcher.get_available_transitions = (  # type: ignore[method-assign]
        lambda _key: [{"id": "11", "to_status": "Done"}]
    )
    return fetcher


_ISSUE_CASES = [
    pytest.param(
        _cloud_basic,
        lambda f, i: f.get_issue(i, comment_limit=0),
        "GET",
        f"{_API}/issue/{{id}}",
        id="get_issue",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f._get_issue_comments_if_needed(i, 5),
        "GET",
        f"{_API}/issue/{{id}}/comment",
        id="issue_comments_if_needed",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.get_issue_comments(i),
        "GET",
        f"{_API}/issue/{{id}}/comment",
        id="get_issue_comments",
    ),
    pytest.param(
        _server_pat,
        lambda f, i: f.add_comment(i, "hello"),
        "POST",
        f"{_API}/issue/{{id}}/comment",
        id="add_comment",
    ),
    pytest.param(
        _server_pat,
        lambda f, i: f.delete_comment(i, "10"),
        "DELETE",
        f"{_API}/issue/{{id}}/comment/10",
        id="delete_comment",
    ),
    pytest.param(
        _server_pat,
        lambda f, i: f.delete_comment("PROJ-1", i),
        "DELETE",
        f"{_API}/issue/PROJ-1/comment/{{id}}",
        id="delete_comment_id",
    ),
    pytest.param(
        _server_pat,
        lambda f, i: f.delete_attachment(i),
        "DELETE",
        f"{_API}/attachment/{{id}}",
        id="delete_attachment",
    ),
    pytest.param(
        _cloud_scoped,
        lambda f, i: f._ensure_comment_on_issue(i, "10"),
        "GET",
        f"{_API}/issue/{{id}}",
        id="comment_owner_issue",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.get_issue_watchers(i),
        "GET",
        f"{_API}/issue/{{id}}/watchers",
        id="get_issue_watchers",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.add_watcher(i, "acc-1"),
        "POST",
        f"{_API}/issue/{{id}}/watchers",
        id="add_watcher",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.remove_watcher(i, account_id="acc-1"),
        "DELETE",
        f"{_API}/issue/{{id}}/watchers",
        id="remove_watcher",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.get_issue_development_info(i),
        "GET",
        f"{_API}/issue/{{id}}",
        id="development_info",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.get_worklogs(i),
        "GET",
        f"{_API}/issue/{{id}}/worklog",
        id="get_worklogs",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.add_worklog(i, "1h", original_estimate="2h"),
        "PUT",
        f"{_API}/issue/{{id}}",
        id="worklog_original_estimate",
    ),
    pytest.param(
        _server_pat,
        lambda f, i: f.add_worklog(i, "1h", comment="done"),
        "POST",
        f"{_API}/issue/{{id}}/worklog",
        id="add_worklog_server",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.update_issue(i, fields={"summary": "s"}),
        "PUT",
        f"{_API}/issue/{{id}}",
        id="update_issue",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.update_issue(i, fields={"summary": "s"}),
        "GET",
        f"{_API}/issue/{{id}}",
        id="update_issue_refetch",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: _with_done_transition(f).update_issue(
            i, fields={"summary": "s"}, status="Done"
        ),
        "PUT",
        f"{_API}/issue/{{id}}",
        id="update_issue_with_status",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: _with_done_transition(f).update_issue(i, status="Done"),
        "POST",
        f"{_API}/issue/{{id}}/transitions",
        id="update_issue_status_transition",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.assign_issue(i, None),
        "PUT",
        f"{_API}/issue/{{id}}/assignee",
        id="unassign_issue",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.assign_issue(i, {"accountId": "acc-1"}),
        "PUT",
        f"{_API}/issue/{{id}}/assignee",
        id="assign_issue_dict",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.delete_issue(i),
        "DELETE",
        f"{_API}/issue/{{id}}",
        id="delete_issue",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f._get_target_issue_type_id(i, "PROJ"),
        "GET",
        f"{_API}/issue/{{id}}",
        id="move_issue_source",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f._get_raw_transitions(i),
        "GET",
        f"{_API}/issue/{{id}}/transitions",
        id="raw_transitions",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: IssuesMixin.transition_issue(f, i, "Done"),
        "GET",
        f"{_API}/issue/{{id}}/transitions",
        id="transition_by_status_name",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.get_transitions(i),
        "GET",
        f"{_API}/issue/{{id}}/transitions",
        id="get_transitions",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.get_transitions(i, expand_fields=True),
        "GET",
        f"{_API}/issue/{{id}}/transitions",
        id="get_transitions_expanded",
    ),
    pytest.param(
        _server_pat,
        lambda f, i: f.transition_issue(i, "11"),
        "POST",
        f"{_API}/issue/{{id}}/transitions",
        id="transition_issue_server",
    ),
    pytest.param(
        _cloud_scoped,
        lambda f, i: f.ensure_issue_allowed(i),
        "GET",
        f"{_API}/issue/{{id}}",
        id="ensure_issue_allowed",
    ),
    pytest.param(
        _cloud_internal_only,
        lambda f, i: f._internal_only_issue_key(i),
        "GET",
        f"{_API}/issue/{{id}}",
        id="internal_only_lookup",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.get_issue_dates(i),
        "GET",
        f"{_API}/issue/{{id}}",
        id="issue_dates",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.get_issue_attachments(i),
        "GET",
        f"{_API}/issue/{{id}}",
        id="issue_attachments",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.get_issue_attachment_contents(i),
        "GET",
        f"{_API}/issue/{{id}}",
        id="issue_attachment_contents",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.upload_attachment(i, __file__),
        "POST",
        f"{_API}/issue/{{id}}/attachments",
        id="upload_attachment",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.link_issue_to_epic(i, "PROJ-2"),
        "GET",
        f"{_API}/issue/{{id}}",
        id="link_issue_to_epic_issue",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.link_issue_to_epic("PROJ-2", i),
        "GET",
        f"{_API}/issue/{{id}}",
        id="link_issue_to_epic_epic",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f._get_epic_issues_result(i),
        "GET",
        f"{_API}/issue/{{id}}",
        id="epic_issues",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, i: f.update_epic_fields(
            i, {"__epic_name_field": "customfield_1", "__epic_name_value": "n"}
        ),
        "PUT",
        f"{_API}/issue/{{id}}",
        id="update_epic_fields",
    ),
]

_PROJECT_CASES = [
    pytest.param(
        _cloud_basic,
        lambda f, k: f.get_project(k),
        "GET",
        f"{_API}/project/{{id}}",
        id="get_project",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, k: f.get_project_components(k),
        "GET",
        f"{_API}/project/{{id}}/components",
        id="project_components",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, k: f.get_project_versions(k),
        "GET",
        f"{_API}/project/{{id}}/versions",
        id="project_versions",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, k: f.get_project_roles(k),
        "GET",
        f"{_API}/project/{{id}}/role",
        id="project_roles",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, k: f.get_project_role_members(k, "10"),
        "GET",
        f"{_API}/project/{{id}}/role/10",
        id="project_role_members",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, k: f.get_project_role_members("PROJ", k),
        "GET",
        f"{_API}/project/PROJ/role/{{id}}",
        id="project_role_members_role_id",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, k: f.get_project_permission_scheme(k),
        "GET",
        f"{_API}/project/{{id}}/permissionscheme",
        id="project_permission_scheme",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, k: f.get_project_notification_scheme(k),
        "GET",
        f"{_API}/project/{{id}}/notificationscheme",
        id="project_notification_scheme",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, k: f.get_project_issue_types(k),
        "GET",
        f"{_API}/issue/createmeta/{{id}}/issuetypes",
        id="project_issue_types",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, k: _with_bug_type(f).get_required_fields("Bug", k),
        "GET",
        f"{_API}/issue/createmeta/{{id}}/issuetypes/10",
        id="required_fields",
    ),
    pytest.param(
        _server_pat,
        lambda f, k: _with_bug_type(f)._get_field_options_server(
            "customfield_1", k, "Bug"
        ),
        "GET",
        f"{_API}/issue/createmeta/{{id}}/issuetypes/10",
        id="field_options_server",
    ),
    pytest.param(
        _cloud_basic,
        lambda f, k: _with_bug_type(f).get_project_fields(k),
        "GET",
        f"{_API}/issue/createmeta/{{id}}/issuetypes/10",
        id="project_fields",
    ),
]


def _run_with(make: Make, call: Call, value: str) -> None:
    try:
        call(make(), value)
    except Exception:  # noqa: BLE001 - only the wire path matters
        pass


@pytest.mark.parametrize(
    ("make", "call", "method", "expected"), _ISSUE_CASES + _PROJECT_CASES
)
def test_jira_library_call_sends_plain_key(
    wire: Sent, make: Make, call: Call, method: str, expected: str
) -> None:
    plain = "PROJ-1" if "/issue/{id}" in expected else "PROJ"
    _run_with(make, call, plain)
    assert _sent(wire, method, expected.format(id=plain)), wire


@pytest.mark.parametrize(
    ("make", "call", "method", "expected"), _ISSUE_CASES + _PROJECT_CASES
)
def test_jira_library_call_encodes_key(
    wire: Sent, make: Make, call: Call, method: str, expected: str
) -> None:
    _run_with(make, call, _ID)
    assert _sent(wire, method, expected.format(id=_ENC)), wire
    assert not any("/zz" in p for _, p in wire), wire


@pytest.mark.parametrize("make", [_cloud_basic, _server_pat])
def test_agile_routes_for_both_deployments(wire: Sent, make: Make) -> None:
    fetcher = make()
    assert fetcher.get_all_agile_boards_model() == []
    assert fetcher.get_all_sprints_from_board_model("1") == []
    fetcher.create_sprint(
        "1", "Future", "2099-05-01T00:00:00.000Z", "2099-05-14T00:00:00.000Z"
    )
    fetcher.update_sprint("1", "s", None, None, None, None)
    fetcher.add_issues_to_sprint("1", ["PROJ-1"])
    fetcher.move_issues_to_backlog(["PROJ-1"])
    assert [(method, path.split("?")[0]) for method, path in wire] == [
        ("GET", "/rest/agile/1.0/board"),
        ("GET", "/rest/agile/1.0/board/1/sprint"),
        ("POST", "/rest/agile/1.0/sprint"),
        ("POST", "/rest/agile/1.0/sprint/1"),
        ("POST", "/rest/agile/1.0/sprint/1/issue"),
        ("POST", "/rest/agile/1.0/backlog/issue"),
    ]


def test_dc_issue_routes(wire: Sent) -> None:
    fetcher = _server_pat()
    issue = f"{_API}/issue/PROJ-1"
    fetcher.add_watcher("PROJ-1", "alice")
    fetcher.get_issue_watchers("PROJ-1")
    fetcher.get_worklogs("PROJ-1")
    fetcher.get_issue_attachment_contents("PROJ-1")
    assert fetcher.get_issue_attachments("PROJ-2") == []
    assert ("GET", f"{_API}/issue/PROJ-2?fields=attachment") in wire
    fetcher.get_available_transitions("PROJ-1")
    fetcher.delete_issue("PROJ-1")
    assert _sent(wire, "POST", f"{issue}/watchers")
    assert _sent(wire, "GET", f"{issue}/watchers")
    assert _sent(wire, "GET", f"{issue}/worklog")
    assert _sent(wire, "GET", issue)
    assert _sent(wire, "GET", f"{issue}/transitions")
    assert _sent(wire, "DELETE", issue)


def test_dc_issue_link_routes(wire: Sent) -> None:
    fetcher = _server_pat()
    fetcher.get_issue_link_types()
    fetcher.create_issue_link(
        {
            "type": {"name": "Duplicate"},
            "inwardIssue": {"key": "PROJ-1"},
            "outwardIssue": {"key": "PROJ-2"},
        }
    )
    fetcher.remove_issue_link("1")
    assert _sent(wire, "GET", f"{_API}/issueLinkType")
    assert _sent(wire, "POST", f"{_API}/issueLink")
    assert _sent(wire, "DELETE", f"{_API}/issueLink/1")


def test_cloud_project_routes(wire: Sent) -> None:
    fetcher = _cloud_basic()
    fetcher.get_all_projects()
    fetcher.create_project_version("PROJ", "v1")
    assert _sent(wire, "GET", f"{_API}/project/search")
    assert _sent(wire, "POST", f"{_API}/version")


@pytest.mark.parametrize(
    "method", ["get_project_epic_hierarchy", "get_cross_project_dependencies"]
)
def test_dc_project_analysis_uses_offset_search(wire: Sent, method: str) -> None:
    getattr(_server_pat(), method)("PROJ")
    assert _sent(wire, "GET", f"{_API}/search")
