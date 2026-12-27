"""Tests for JIRA_PROJECTS_FILTER resolution in ScopeMixin and its callers."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from requests.exceptions import HTTPError

from mcp_atlassian.exceptions import ScopeViolationError
from mcp_atlassian.jira import JiraConfig, JiraFetcher
from mcp_atlassian.utils.query_scope import UnsafeQueryError


def _fetcher(projects_filter: str | None = "ALLOWED, other") -> JiraFetcher:
    fetcher = JiraFetcher(
        config=JiraConfig(
            url="https://example.atlassian.net",
            auth_type="basic",
            username="u",
            api_token="t",
            projects_filter=projects_filter,
        )
    )
    fetcher.jira = MagicMock()
    return fetcher


def _issue(project: str, key: str | None = None) -> dict[str, Any]:
    return {"key": key or f"{project}-1", "fields": {"project": {"key": project}}}


def test_allowed_projects_parses_filter() -> None:
    assert _fetcher().allowed_projects() == frozenset({"ALLOWED", "OTHER"})
    assert _fetcher(None).allowed_projects() is None
    assert _fetcher(" , ").allowed_projects() is None


def test_no_filter_makes_no_api_calls() -> None:
    fetcher = _fetcher(None)
    fetcher.ensure_issue_allowed("ANY-1")
    fetcher.ensure_board_allowed("1")
    fetcher.ensure_project_allowed("ANY")
    assert fetcher.jira.method_calls == []


def test_issue_in_allowlist_passes() -> None:
    fetcher = _fetcher()
    fetcher.jira.issue.return_value = _issue("ALLOWED")
    fetcher.ensure_issue_allowed("ALLOWED-1")
    fetcher.jira.issue.assert_called_once_with("ALLOWED-1", fields="project")


def test_issue_moved_out_of_allowlist_is_denied() -> None:
    # Jira resolves the old key of a moved issue to its new project.
    fetcher = _fetcher()
    fetcher.jira.issue.return_value = _issue("SECRET", key="SECRET-9")
    with pytest.raises(ScopeViolationError, match="JIRA_PROJECTS_FILTER"):
        fetcher.ensure_issue_allowed("ALLOWED-1")


def test_numeric_issue_id_is_resolved() -> None:
    fetcher = _fetcher()
    fetcher.jira.issue.return_value = _issue("SECRET")
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_issue_allowed("10001")


def test_issue_lookup_failure_denies() -> None:
    fetcher = _fetcher()
    fetcher.jira.issue.side_effect = RuntimeError("404")
    with pytest.raises(ScopeViolationError, match="could not be verified"):
        fetcher.ensure_issue_allowed("ALLOWED-404")


def test_issue_list_checks_every_entry() -> None:
    fetcher = _fetcher()
    fetcher.jira.issue.side_effect = [_issue("ALLOWED"), _issue("SECRET")]
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_issues_allowed("ALLOWED-1, SECRET-1")


def test_project_key_is_case_insensitive() -> None:
    fetcher = _fetcher()
    fetcher.ensure_project_allowed("allowed")
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_project_allowed("SECRET")


@pytest.mark.parametrize(
    ("method", "responses"),
    [
        (
            "ensure_board_allowed",
            {"rest/agile/1.0/board/5": {"location": {"projectKey": "SECRET"}}},
        ),
        (
            "ensure_sprint_allowed",
            {
                "rest/agile/1.0/sprint/5": {"originBoardId": 3},
                "rest/agile/1.0/board/3": {"location": {"projectKey": "SECRET"}},
            },
        ),
        (
            "ensure_version_allowed",
            {
                "rest/api/2/version/5": {"projectId": 10},
                "rest/api/2/project/10": {"key": "SECRET"},
            },
        ),
        (
            "ensure_service_desk_allowed",
            {"rest/servicedeskapi/servicedesk/5": {"projectKey": "SECRET"}},
        ),
        # A board that lives in a user's profile has no project: deny.
        ("ensure_board_allowed", {"rest/agile/1.0/board/5": {"location": {}}}),
    ],
)
@pytest.mark.parametrize(
    "url", ["https://example.atlassian.net", "https://dc.example.com"]
)
def test_indirect_identifiers_resolve_to_their_project(
    method: str, responses: dict[str, Any], url: str
) -> None:
    fetcher = _fetcher()
    fetcher.config.url = url
    fetcher.jira.get.side_effect = lambda path: responses[path]
    with pytest.raises(ScopeViolationError):
        getattr(fetcher, method)("5")


@pytest.mark.parametrize(
    "url", ["https://example.atlassian.net", "https://dc.example.com"]
)
def test_issue_link_requires_both_ends_allowed(url: str) -> None:
    fetcher = _fetcher()
    fetcher.config.url = url
    fetcher.jira.get.return_value = {
        "inwardIssue": {"key": "ALLOWED-1"},
        "outwardIssue": {"key": "SECRET-1"},
    }
    fetcher.jira.issue.side_effect = [_issue("ALLOWED"), _issue("SECRET")]
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_issue_link_allowed("5")


def test_identifier_is_path_encoded() -> None:
    fetcher = _fetcher()
    fetcher.jira.get.return_value = {"location": {"projectKey": "ALLOWED"}}
    fetcher.ensure_board_allowed("1/../../2")
    fetcher.jira.get.assert_called_once_with("rest/agile/1.0/board/1%2F..%2F..%2F2")


def test_search_rejects_unbalanced_jql_under_filter() -> None:
    fetcher = _fetcher("ALLOWED")
    payload = 'created >= "1970/01/01") OR (created >= "1970/01/01"'
    with pytest.raises(Exception, match="JQL query rejected"):
        fetcher.search_issues(payload)
    fetcher.jira.jql.assert_not_called()
    fetcher.jira.post.assert_not_called()


def test_board_issues_reject_unbalanced_jql_under_filter() -> None:
    fetcher = _fetcher("ALLOWED")
    with pytest.raises(Exception, match="JQL query rejected"):
        fetcher.get_board_issues("1", jql="x = 1) OR (project = SECRET")
    fetcher.jira.get_issues_for_board.assert_not_called()


def test_project_key_injection_in_project_issues_is_contained() -> None:
    # project_key is quoted into JQL; an injected value cannot leave the
    # allowlist wrapper even before the tool guard rejects it.
    fetcher = _fetcher("ALLOWED")
    with pytest.raises(UnsafeQueryError):
        fetcher._apply_projects_filter('project = "X") OR (created >= "2020-01-01"')


def test_agile_boards_outside_filter_are_hidden() -> None:
    fetcher = _fetcher("ALLOWED")
    fetcher.jira.get_all_agile_boards.return_value = {
        "values": [
            {"id": 1, "location": {"projectKey": "ALLOWED"}},
            {"id": 2, "location": {"projectKey": "SECRET"}},
            {"id": 3, "location": {}},
        ]
    }
    assert [b["id"] for b in fetcher.get_all_agile_boards()] == [1]


def test_additional_fields_cannot_replace_project() -> None:
    fetcher = _fetcher("ALLOWED")
    fetcher._generate_field_map = MagicMock(  # type: ignore[method-assign]
        return_value={"project": "project", "priority": "priority"}
    )
    fetcher.get_field_by_id = MagicMock(return_value=None)  # type: ignore[method-assign]
    fields: dict[str, Any] = {"project": {"key": "ALLOWED"}}
    fetcher._process_additional_fields(
        fields, {"project": {"key": "SECRET"}, "priority": {"name": "High"}}
    )
    assert fields["project"] == {"key": "ALLOWED"}
    assert "priority" in fields


# --- nested references in responses ------------------------------------------


def _raw_issue_with_references() -> dict[str, Any]:
    return {
        "id": "1",
        "key": "ALLOWED-1",
        "fields": {
            "summary": "s",
            "project": {"key": "ALLOWED"},
            "parent": {
                "key": "SECRET-7",
                "fields": {"summary": "secret parent", "project": {"key": "SECRET"}},
            },
            "subtasks": [
                {"key": "ALLOWED-2", "fields": {"summary": "ok"}},
                {"key": "SECRET-3", "fields": {"summary": "secret sub"}},
            ],
            "issuelinks": [
                {
                    "id": "10",
                    "type": {"name": "Blocks", "inward": "is blocked by"},
                    "inwardIssue": {
                        "key": "SECRET-4",
                        "fields": {"summary": "secret linked"},
                    },
                },
                {
                    "id": "11",
                    "type": {"name": "Relates", "outward": "relates to"},
                    "outwardIssue": {
                        "key": "OTHER-5",
                        "fields": {"summary": "allowed linked"},
                    },
                },
            ],
        },
    }


def test_get_issue_drops_references_outside_allowlist() -> None:
    fetcher = _fetcher()
    fetcher.jira.get_issue.return_value = _raw_issue_with_references()
    fetcher.jira.issue.return_value = _raw_issue_with_references()

    result = fetcher.get_issue("ALLOWED-1", fields="*all").to_simplified_dict()

    dumped = repr(result)
    assert "SECRET" not in dumped
    assert "secret" not in dumped
    assert "parent" not in result
    assert [s["key"] for s in result["subtasks"]] == ["ALLOWED-2"]
    assert [link["outward_issue"]["key"] for link in result["issuelinks"]] == [
        "OTHER-5"
    ]


def test_references_kept_without_allowlist() -> None:
    fetcher = _fetcher(None)
    fetcher.jira.get_issue.return_value = _raw_issue_with_references()
    fetcher.jira.issue.return_value = _raw_issue_with_references()

    result = fetcher.get_issue("ALLOWED-1", fields="*all").to_simplified_dict()

    assert result["parent"]["key"] == "SECRET-7"
    assert len(result["subtasks"]) == 2
    assert len(result["issuelinks"]) == 2


def test_search_results_drop_references_outside_allowlist() -> None:
    fetcher = _fetcher()
    fetcher.config.url = "https://example.atlassian.net"
    response = {"issues": [_raw_issue_with_references()], "total": 1}
    fetcher.jira.enhanced_jql_get_list_of_tickets.return_value = response["issues"]
    fetcher.jira.jql.return_value = response
    fetcher.jira.post.return_value = response
    fetcher.jira.get.return_value = response
    fetcher.jira.resource_url.return_value = "rest/api/3/search/jql"

    result = fetcher.search_issues("project = ALLOWED", fields="*all")

    dumped = repr([i.to_simplified_dict() for i in result.issues])
    assert result.issues
    assert "SECRET" not in dumped


def test_cross_project_dependencies_hide_disallowed_targets() -> None:
    fetcher = _fetcher()
    response = {"issues": [_raw_issue_with_references()], "total": 1}
    fetcher.jira.enhanced_jql_get_list_of_tickets.return_value = response["issues"]
    fetcher.jira.jql.return_value = response
    fetcher.jira.post.return_value = response
    fetcher.jira.get.return_value = response

    result = fetcher.get_cross_project_dependencies("ALLOWED")

    assert "SECRET" not in repr(result)
    assert "OTHER" in result["by_project"]


# --- boards without a location project -----------------------------------------

_USER_BOARD = {"rest/agile/1.0/board/5": {"location": {"type": "user"}}}


def _board_projects(keys: list[str], *, is_last: bool = True) -> dict[str, Any]:
    return {
        "rest/agile/1.0/board/5/project": {
            "isLast": is_last,
            "total": len(keys) + (0 if is_last else 1),
            "values": [{"key": k} for k in keys],
        }
    }


def test_board_without_location_project_allowed_when_all_projects_allowed() -> None:
    fetcher = _fetcher()
    responses = {**_USER_BOARD, **_board_projects(["ALLOWED", "other"])}
    fetcher.jira.get.side_effect = lambda path, **kw: responses[path]
    fetcher.ensure_board_allowed("5")


@pytest.mark.parametrize(
    "projects",
    [
        _board_projects(["ALLOWED", "SECRET"]),
        _board_projects([]),
        _board_projects(["ALLOWED"], is_last=False),
    ],
    ids=["one-project-outside", "no-projects", "incomplete-list"],
)
def test_board_without_location_project_denied_without_full_signal(
    projects: dict[str, Any],
) -> None:
    fetcher = _fetcher()
    responses = {**_USER_BOARD, **projects}
    fetcher.jira.get.side_effect = lambda path, **kw: responses[path]
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_board_allowed("5")


def test_board_listing_keeps_unlocated_board_inside_filter() -> None:
    fetcher = _fetcher("ALLOWED")
    fetcher.jira.get_all_agile_boards.return_value = {
        "values": [
            {"id": 1, "location": {"projectKey": "ALLOWED"}},
            {"id": 5, "location": {"type": "user"}},
            {"id": 6, "location": {"type": "user"}},
        ]
    }
    responses = {
        **_board_projects(["ALLOWED"]),
        "rest/agile/1.0/board/6/project": {
            "isLast": True,
            "values": [{"key": "SECRET"}],
        },
    }
    fetcher.jira.get.side_effect = lambda path, **kw: responses[path]
    assert [b["id"] for b in fetcher.get_all_agile_boards()] == [1, 5]


# --- epic and parent references (GHSA-qx5g-fhgg-wm59) --------------------------

_EPIC_FIELDS = {"epic_link": "customfield_10014", "epic_name": "customfield_10011"}


def _epic_fetcher(projects_filter: str | None = "ALLOWED") -> JiraFetcher:
    fetcher = _fetcher(projects_filter)
    fetcher.get_field_ids_to_epic = MagicMock(  # type: ignore[method-assign]
        return_value=dict(_EPIC_FIELDS)
    )
    fetcher._generate_field_map = MagicMock(  # type: ignore[method-assign]
        return_value={"summary": "summary", "epic link": "customfield_10014"}
    )
    fetcher.get_field_by_id = MagicMock(return_value=None)  # type: ignore[method-assign]
    fetcher.jira.issue.side_effect = lambda key, fields=None: _issue(
        key.rsplit("-", 1)[0], key=key
    )
    return fetcher


def _issue_linked_to_epic(epic_key: str) -> dict[str, Any]:
    return {
        "id": "1",
        "key": "ALLOWED-1",
        "fields": {
            "summary": "s",
            "project": {"key": "ALLOWED"},
            "issuetype": {"name": "Task"},
            "customfield_10014": epic_key,
        },
    }


def _epic(epic_key: str) -> dict[str, Any]:
    return {
        "id": "9",
        "key": epic_key,
        "fields": {
            "summary": "Hidden epic summary",
            "project": {"key": epic_key.rsplit("-", 1)[0]},
            "issuetype": {"name": "Epic"},
            "customfield_10011": "Hidden Epic Name",
        },
    }


def _serve(fetcher: JiraFetcher, epic_key: str) -> None:
    def get_issue(key: str, **_: Any) -> dict[str, Any]:
        return _issue_linked_to_epic(epic_key) if key == "ALLOWED-1" else _epic(key)

    fetcher.jira.get_issue.side_effect = get_issue


def test_get_issue_does_not_fetch_epic_outside_allowlist() -> None:
    fetcher = _epic_fetcher()
    _serve(fetcher, "SECRET-9")

    result = fetcher.get_issue("ALLOWED-1", fields="*all").to_simplified_dict()

    fetched = [c.args[0] for c in fetcher.jira.get_issue.call_args_list]
    assert fetched == ["ALLOWED-1"]
    dumped = repr(result)
    assert "SECRET" not in dumped
    assert "Hidden" not in dumped


def test_get_issue_keeps_epic_inside_allowlist() -> None:
    fetcher = _epic_fetcher("ALLOWED")
    _serve(fetcher, "ALLOWED-9")

    result = fetcher.get_issue("ALLOWED-1", fields="*all").to_simplified_dict()

    assert result["epic_key"] == "ALLOWED-9"
    assert result["epic_name"] == "Hidden Epic Name"


def test_get_issue_epic_untouched_without_allowlist() -> None:
    fetcher = _epic_fetcher(None)
    _serve(fetcher, "SECRET-9")

    result = fetcher.get_issue("ALLOWED-1", fields="*all").to_simplified_dict()

    assert result["epic_key"] == "SECRET-9"
    assert result["epic_name"] == "Hidden Epic Name"


@pytest.mark.parametrize("with_names", [True, False])
def test_restrict_references_clears_epic_name_and_epic_fields(
    with_names: bool,
) -> None:
    from mcp_atlassian.models.jira import JiraIssue

    data = _issue_linked_to_epic("SECRET-9")
    data["fields"]["customfield_10011"] = "Hidden Epic Name"
    if with_names:
        data["names"] = {
            "customfield_10014": "Epic Link",
            "customfield_10011": "Epic Name",
        }

    issue = JiraIssue.from_api_response(
        data, requested_fields="*all", allowed_projects=frozenset({"ALLOWED"})
    )

    assert issue.epic_key is None
    assert issue.epic_name is None
    dumped = repr(issue.to_simplified_dict())
    assert "SECRET" not in dumped
    assert "Hidden" not in dumped


def test_restrict_references_keeps_own_epic_name() -> None:
    from mcp_atlassian.models.jira import JiraIssue

    data = _epic("ALLOWED-9")
    data["names"] = {"customfield_10011": "Epic Name"}

    issue = JiraIssue.from_api_response(
        data, requested_fields="*all", allowed_projects=frozenset({"ALLOWED"})
    )

    assert issue.epic_name == "Hidden Epic Name"


def _created(fetcher: JiraFetcher) -> None:
    fetcher.jira.create_issue.return_value = {"key": "ALLOWED-2"}
    fetcher.jira.create_issues.return_value = {"issues": [{"key": "ALLOWED-2"}]}
    fetcher.jira.get_issue.return_value = _issue("ALLOWED", key="ALLOWED-2")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"parent": "SECRET-1"},
        {"parent": {"key": "SECRET-1"}},
        {"epicKey": "SECRET-1"},
        {"customfield_10014": "SECRET-1"},
        {"Epic Link": "SECRET-1"},
    ],
)
def test_create_issue_refuses_parent_or_epic_outside_allowlist(
    kwargs: dict[str, Any],
) -> None:
    fetcher = _epic_fetcher()
    _created(fetcher)

    with pytest.raises(ScopeViolationError, match="JIRA_PROJECTS_FILTER"):
        fetcher.create_issue("ALLOWED", "s", "Task", **kwargs)

    fetcher.jira.create_issue.assert_not_called()


def test_create_subtask_refuses_parent_outside_allowlist() -> None:
    fetcher = _epic_fetcher()
    _created(fetcher)
    fetcher._find_subtask_issue_type_id = MagicMock(return_value=None)  # type: ignore[method-assign]

    with pytest.raises(ScopeViolationError):
        fetcher.create_issue("ALLOWED", "s", "Subtask", parent="SECRET-1")

    fetcher.jira.create_issue.assert_not_called()


def test_create_issue_accepts_parent_inside_allowlist() -> None:
    fetcher = _epic_fetcher()
    _created(fetcher)

    fetcher.create_issue("ALLOWED", "s", "Task", parent="ALLOWED-1")

    sent = fetcher.jira.create_issue.call_args.kwargs["fields"]
    assert sent["parent"] == {"key": "ALLOWED-1"}


def test_batch_create_refuses_epic_link_outside_allowlist() -> None:
    fetcher = _epic_fetcher()
    _created(fetcher)

    with pytest.raises(ScopeViolationError):
        fetcher.batch_create_issues(
            [
                {
                    "project_key": "ALLOWED",
                    "summary": "s",
                    "issue_type": "Task",
                    "customfield_10014": "SECRET-1",
                }
            ]
        )

    fetcher.jira.create_issues.assert_not_called()


@pytest.mark.parametrize(
    ("fields", "kwargs"),
    [
        (None, {"parent": "SECRET-1"}),
        ({"parent": {"key": "SECRET-1"}}, {}),
        (None, {"epic_link": "SECRET-1"}),
        ({"customfield_10014": "SECRET-1"}, {}),
        (None, {"parent": "SECRET-1", "status": "Done"}),
    ],
)
def test_update_issue_refuses_parent_or_epic_outside_allowlist(
    fields: dict[str, Any] | None, kwargs: dict[str, Any]
) -> None:
    fetcher = _epic_fetcher()
    fetcher.jira.get_issue.return_value = _issue("ALLOWED")

    with pytest.raises(ScopeViolationError, match="JIRA_PROJECTS_FILTER"):
        fetcher.update_issue("ALLOWED-1", fields=fields, **kwargs)

    fetcher.jira.update_issue.assert_not_called()
    fetcher.jira.put.assert_not_called()


def test_update_issue_allows_clearing_parent() -> None:
    fetcher = _epic_fetcher()
    fetcher.config.url = "https://example.atlassian.net"
    fetcher.jira.get_issue.return_value = _issue("ALLOWED")

    fetcher.update_issue("ALLOWED-1", parent=None)

    sent = fetcher.jira.update_issue.call_args.kwargs["update"]["fields"]
    assert sent["parent"] is None


@pytest.mark.parametrize(
    ("fields", "kwargs"),
    [
        ({"project": {"key": "SECRET"}}, {}),
        ({"project": "SECRET"}, {}),
        ({"project": {"id": "99"}}, {}),
        ({"project": {"name": "x"}}, {}),
        ({"project": {"key": "ALLOWED", "id": "99"}}, {}),
        ({"project": {"key": "SECRET"}}, {"status": "Done"}),
    ],
)
def test_update_issue_refuses_project_outside_allowlist(
    fields: dict[str, Any], kwargs: dict[str, Any]
) -> None:
    fetcher = _epic_fetcher()
    fetcher.jira.get.return_value = {"id": "99", "key": "SECRET"}
    fetcher.jira.get_issue.return_value = _issue("ALLOWED")

    with pytest.raises(ScopeViolationError, match="JIRA_PROJECTS_FILTER"):
        fetcher.update_issue("ALLOWED-1", fields=fields, **kwargs)

    fetcher.jira.update_issue.assert_not_called()
    fetcher.jira.put.assert_not_called()


@pytest.mark.parametrize(
    "project",
    [{"key": "allowed"}, "ALLOWED", {"id": "10"}],
)
def test_update_issue_accepts_project_inside_allowlist(project: object) -> None:
    fetcher = _epic_fetcher()
    fetcher.jira.get.return_value = {"id": "10", "key": "ALLOWED"}
    fetcher.jira.get_issue.return_value = _issue("ALLOWED")

    fetcher.update_issue("ALLOWED-1", fields={"project": project})

    sent = fetcher.jira.update_issue.call_args.kwargs["update"]["fields"]
    assert sent["project"] == project


def test_update_issue_project_unchecked_without_allowlist() -> None:
    fetcher = _epic_fetcher(projects_filter=None)
    fetcher.jira.get_issue.return_value = _issue("ALLOWED")

    fetcher.update_issue("ALLOWED-1", fields={"project": {"key": "SECRET"}})

    sent = fetcher.jira.update_issue.call_args.kwargs["update"]["fields"]
    assert sent["project"] == {"key": "SECRET"}


@pytest.mark.parametrize(
    ("fields", "update_data"),
    [
        ({"project": {"key": "SECRET"}}, None),
        (None, {"project": [{"set": {"key": "SECRET"}}]}),
        ({"parent": {"key": "SECRET-1"}}, None),
        ({"customfield_10014": "SECRET-1"}, None),
        (None, {"parent": [{"set": {"key": "SECRET-1"}}]}),
        (None, {"customfield_10014": [{"set": "SECRET-1"}]}),
        (
            None,
            {
                "issuelinks": [
                    {
                        "add": {
                            "type": {"name": "Blocks"},
                            "outwardIssue": {"key": "SECRET-1"},
                        }
                    }
                ]
            },
        ),
    ],
)
def test_transition_refuses_references_outside_allowlist(
    fields: dict[str, Any] | None, update_data: dict[str, Any] | None
) -> None:
    fetcher = _epic_fetcher()
    fetcher.get_transitions_models = MagicMock(return_value=[])  # type: ignore[method-assign]

    with pytest.raises(ScopeViolationError):
        fetcher.transition_issue(
            "ALLOWED-1", "31", fields=fields, update_data=update_data
        )

    fetcher.jira.set_issue_status.assert_not_called()
    fetcher.jira.post.assert_not_called()


# --- changelog references -------------------------------------------------------


def _history_items() -> list[dict[str, Any]]:
    return [
        {"field": "Link", "to": "SECRET-2", "toString": "This issue blocks SECRET-2"},
        {"field": "Link", "to": "OTHER-6", "toString": "This issue blocks OTHER-6"},
        {"field": "IssueParentAssociation", "from": "70", "fromString": "SECRET-3"},
        {"field": "Epic Link", "from": "71", "fromString": "SECRET-4"},
        {"field": "Parent", "from": "72"},
        {"field": "Key", "fromString": "SECRET-8", "toString": "ALLOWED-1"},
        {"field": "Key", "fromString": "OTHER-9", "toString": "ALLOWED-1"},
        {"field": "project", "from": "10", "fromString": "SECRETPROJECTNAME"},
        {"field": "Sprint", "to": "5", "toString": "SECRET team sprint 4"},
        {"field": "status", "fromString": "Open", "toString": "Done"},
    ]


def _history() -> dict[str, Any]:
    return {
        "id": "100",
        "author": {"displayName": "a"},
        "created": "2024-01-01T00:00:00.000+0000",
        "items": _history_items(),
    }


def _changed_fields(changelogs: list[dict[str, Any]]) -> list[tuple[str, Any]]:
    return [
        (item["field"], item.get("to_string") or item.get("from_string"))
        for changelog in changelogs
        for item in changelog.get("items", [])
    ]


_KEPT_CHANGELOG = [
    ("Link", "This issue blocks OTHER-6"),
    ("Key", "ALLOWED-1"),
    ("status", "Done"),
]


def test_get_issue_drops_changelog_references_outside_allowlist() -> None:
    fetcher = _fetcher()
    raw = _raw_issue_with_references()
    raw["changelog"] = {"histories": [_history()]}
    fetcher.jira.get_issue.return_value = raw
    fetcher.jira.issue.return_value = raw

    result = fetcher.get_issue(
        "ALLOWED-1", fields="*all", expand="changelog"
    ).to_simplified_dict()

    assert "SECRET" not in repr(result)
    assert _changed_fields(result["changelogs"]) == _KEPT_CHANGELOG


def test_changelog_references_kept_without_allowlist() -> None:
    fetcher = _fetcher(None)
    raw = _raw_issue_with_references()
    raw["changelog"] = {"histories": [_history()]}
    fetcher.jira.get_issue.return_value = raw

    result = fetcher.get_issue(
        "ALLOWED-1", fields="*all", expand="changelog"
    ).to_simplified_dict()

    assert len(_changed_fields(result["changelogs"])) == len(_history_items())


@pytest.mark.anyio
async def test_batch_get_changelogs_tool_drops_references_outside_allowlist() -> None:
    from unittest.mock import AsyncMock, patch

    from fastmcp import Client
    from fastmcp.client import FastMCPTransport

    from mcp_atlassian.servers.jira import jira_mcp

    fetcher = _fetcher()
    fetcher.jira.issue.return_value = _issue("ALLOWED")
    fetcher.get_paged = MagicMock(  # type: ignore[method-assign]
        return_value=[
            {"issueChangeLogs": [{"issueId": "1", "changeHistories": [_history()]}]}
        ]
    )
    with patch(
        "mcp_atlassian.servers.jira.get_jira_fetcher",
        AsyncMock(return_value=fetcher),
    ):
        async with Client(transport=FastMCPTransport(jira_mcp)) as client:
            result = await client.call_tool(
                "batch_get_changelogs", {"issue_ids_or_keys": "ALLOWED-1"}
            )

    text = result.content[0].text
    assert "SECRET" not in text
    import json

    payload = json.loads(text)
    assert _changed_fields(payload[0]["changelogs"]) == _KEPT_CHANGELOG


_FIELD_METADATA = [
    {
        "id": "customfield_10014",
        "name": "Feature Link",
        "custom": True,
        "schema": {"custom": "com.pyxis.greenhopper.jira:gh-epic-link"},
    },
    {
        "id": "customfield_10020",
        "name": "Iteration",
        "custom": True,
        "schema": {"custom": "com.pyxis.greenhopper.jira:gh-sprint"},
    },
    {
        "id": "customfield_10030",
        "name": "Notes",
        "custom": True,
        "schema": {
            "custom": "com.atlassian.jira.plugin.system.customfieldtypes:textarea"
        },
    },
]


def _metadata_history_items() -> list[dict[str, Any]]:
    return [
        # Renamed Epic Link, Cloud (fieldId) and Server/DC (name only).
        {
            "field": "Feature Link",
            "fieldId": "customfield_10014",
            "fromString": "SECRET-4",
        },
        {"field": "Feature Link", "fieldtype": "custom", "toString": "SECRET-5"},
        {
            "field": "Feature Link",
            "fieldId": "customfield_10014",
            "toString": "OTHER-1",
        },
        # Renamed sprint field.
        {
            "field": "Iteration",
            "fieldId": "customfield_10020",
            "toString": "SECRET sprint",
        },
        # Parent: the old value is only a numeric ID, the new one is allowed.
        {"field": "Parent", "fieldId": "parent", "from": "72", "toString": "ALLOWED-2"},
        {"field": "Notes", "fieldId": "customfield_10030", "toString": "see SECRET-1"},
    ]


def test_changelog_reference_fields_found_by_field_id_and_metadata() -> None:
    fetcher = _fetcher()
    fetcher.jira.get_all_fields.return_value = _FIELD_METADATA
    raw = _raw_issue_with_references()
    history = _history()
    history["items"] = _metadata_history_items()
    raw["changelog"] = {"histories": [history]}
    fetcher.jira.get_issue.return_value = raw

    result = fetcher.get_issue(
        "ALLOWED-1", fields="*all", expand="changelog"
    ).to_simplified_dict()

    assert _changed_fields(result["changelogs"]) == [
        ("Feature Link", "OTHER-1"),
        ("Notes", "see SECRET-1"),
    ]


def test_changelog_filter_fails_closed_when_field_metadata_fails() -> None:
    fetcher = _fetcher()
    fetcher.jira.get_all_fields.side_effect = HTTPError("metadata unavailable")
    raw = _raw_issue_with_references()
    history = _history()
    history["items"] = _metadata_history_items() + [
        {"field": "status", "fromString": "Open", "toString": "Done"},
        {"field": "Link", "to": "OTHER-6", "toString": "This issue blocks OTHER-6"},
    ]
    raw["changelog"] = {"histories": [history]}
    fetcher.jira.get_issue.return_value = raw

    result = fetcher.get_issue(
        "ALLOWED-1", fields="*all", expand="changelog"
    ).to_simplified_dict()

    # Custom fields cannot be classified, so their changes are dropped;
    # system fields are still checked by name.
    assert _changed_fields(result["changelogs"]) == [
        ("status", "Done"),
        ("Link", "This issue blocks OTHER-6"),
    ]


def test_changelog_unfiltered_without_allowlist_when_metadata_fails() -> None:
    fetcher = _fetcher(None)
    fetcher.jira.get_all_fields.side_effect = HTTPError("metadata unavailable")
    raw = _raw_issue_with_references()
    history = _history()
    history["items"] = _metadata_history_items()
    raw["changelog"] = {"histories": [history]}
    fetcher.jira.get_issue.return_value = raw

    result = fetcher.get_issue(
        "ALLOWED-1", fields="*all", expand="changelog"
    ).to_simplified_dict()

    assert len(_changed_fields(result["changelogs"])) == len(_metadata_history_items())


# --- output: rendered HTML, current custom values, unknown changelog types ----

_SECRET_ANCHOR = (
    '<p>See <a href="https://jira.example.test/browse/SECRET-7" '
    'title="SECRET-SUMMARY-seven" class="issue-link" '
    'data-issue-key="SECRET-7">SECRET-7</a> and '
    '<a href="https://jira.example.test/browse/ALLOWED-2" title="Allowed two" '
    'class="issue-link" data-issue-key="ALLOWED-2">ALLOWED-2</a></p>'
)
_OUTPUT_FIELD_META = [
    {
        "id": "customfield_10020",
        "name": "Sprint",
        "schema": {"custom": "com.pyxis.greenhopper.jira:gh-sprint"},
    },
    {
        "id": "customfield_10600",
        "name": "Parent Link",
        "schema": {"custom": "com.atlassian.jpo:jpo-custom-field-parent"},
    },
    {
        "id": "customfield_10500",
        "name": "Related Ticket",
        "schema": {"type": "array", "custom": "com.example.app:issue-picker"},
    },
    {"id": "customfield_10700", "name": "Notes", "schema": {"type": "string"}},
]


def _output_scope_issue() -> dict:
    items = [
        {
            "field": "Related Ticket",
            "fieldtype": "custom",
            "fieldId": "customfield_10500",
            "to": "77",
            "toString": "SECRET-8",
        },
        {
            "field": "Related Ticket",
            "fieldtype": "custom",
            "fieldId": "customfield_10500",
            "to": "78",
            "toString": "ALLOWED-3",
        },
        {
            "field": "status",
            "fieldtype": "jira",
            "fieldId": "status",
            "fromString": "Open",
            "toString": "Done",
        },
    ]
    return {
        "id": "10001",
        "key": "ALLOWED-1",
        "fields": {
            "project": {"key": "ALLOWED", "name": "Allowed"},
            "summary": "allowed issue",
            "description": "See SECRET-7",
            "comment": {
                "comments": [{"id": "500", "body": "see SECRET-7", "author": {}}]
            },
            "customfield_10600": {
                "showField": True,
                "data": {"id": 1, "key": "SECRET-9", "summary": "SECRET-SUMMARY-9"},
            },
            "customfield_10500": ["SECRET-8"],
            "customfield_10020": [{"id": 9, "name": "SECRET sprint 9"}],
            "customfield_10700": "free text about SECRET-7",
        },
        "names": {
            "customfield_10600": "Parent Link",
            "customfield_10500": "Related Ticket",
            "customfield_10020": "Sprint",
            "customfield_10700": "Notes",
        },
        "renderedFields": {
            "description": _SECRET_ANCHOR,
            "comment": {"comments": [{"id": "500", "body": _SECRET_ANCHOR}]},
        },
        "changelog": {
            "histories": [
                {
                    "id": "1",
                    "author": {"displayName": "dummy"},
                    "created": "2026-01-01T00:00:00.000+0000",
                    "items": items,
                }
            ]
        },
    }


def _output_scope_result(projects_filter: str | None) -> dict:
    from mcp_atlassian.jira import JiraFetcher
    from mcp_atlassian.jira.config import JiraConfig

    fetcher = JiraFetcher(
        config=JiraConfig(
            url="https://jira.example.test",
            auth_type="pat",
            personal_token="dummy",
            projects_filter=projects_filter,
        )
    )
    raw = _output_scope_issue()
    fake = MagicMock(
        spec_set=["get_issue", "issue_get_comments", "get_all_fields", "issue"]
    )
    fake.get_issue.return_value = raw
    fake.issue.return_value = raw
    fake.issue_get_comments.return_value = raw["fields"]["comment"]
    fake.get_all_fields.return_value = _OUTPUT_FIELD_META
    fetcher.jira = fake
    issue = fetcher.get_issue(
        "ALLOWED-1", fields="*all", expand="renderedFields,changelog"
    )
    return issue.to_simplified_dict()


@pytest.mark.security_regression
def test_output_drops_server_derived_references_out_of_scope() -> None:
    import json

    result = _output_scope_result("ALLOWED")
    text = json.dumps(result)

    for leaked in ("SECRET-SUMMARY", "SECRET-9", "SECRET-8", "SECRET sprint"):
        assert leaked not in text, leaked
    # User-written text and in-scope references stay.
    assert "free text about SECRET-7" in text
    assert "See SECRET-7" in text
    assert "Allowed two" in text
    items = [i for c in result["changelogs"] for i in c["items"]]
    assert {i.get("to_string") for i in items} >= {"ALLOWED-3", "Done"}


def test_output_without_filter_is_unchanged() -> None:
    import json

    text = json.dumps(_output_scope_result(None))

    for kept in ("SECRET-SUMMARY-seven", "SECRET-SUMMARY-9", "SECRET sprint 9"):
        assert kept in text, kept


_JQL_FIELD_META = [
    {
        "id": "customfield_10014",
        "name": "Renamed Epic Link",
        "schema": {"custom": "com.pyxis.greenhopper.jira:gh-epic-link"},
    },
    {
        "id": "customfield_10600",
        "name": "Parent Link",
        "schema": {"custom": "com.atlassian.jpo:jpo-custom-field-parent"},
    },
    {
        "id": "customfield_10700",
        "name": "Release Notes",
        "schema": {
            "type": "string",
            "custom": "com.atlassian.jira.plugin.system.customfieldtypes:textfield",
        },
    },
]


def _jql_fetcher(*, metadata: bool = True) -> JiraFetcher:
    fetcher = _fetcher("ALLOWED")
    fetcher.jira = MagicMock(spec_set=["post", "get", "jql", "get_all_fields"])
    if metadata:
        fetcher.jira.get_all_fields.return_value = _JQL_FIELD_META
    else:
        fetcher.jira.get_all_fields.side_effect = HTTPError("metadata unavailable")
    return fetcher


@pytest.mark.security_regression
@pytest.mark.parametrize(
    "jql",
    [
        'issue in linkedIssues("SECRET-1")',
        'issue in linkedIssues(SECRET-1, "blocks")',
        "parent = SECRET-1",
        "key = secret-999",
        "project = ALLOWED AND issuekey in (ALLOWED-1, SECRET-2)",
        'issuekey in ("ALLOWED-1", "SECRET-2")',
        'cf[10014] = "SECRET-3"',
        '"Renamed Epic Link" = SECRET-3',
        "customfield_10600 in (SECRET-4)",
        "key in linkedIssues(SECRET-5)",
        "project = ALLOWED AND (parent = SECRET-1)",
        "NOT (parent = SECRET-1)",
        "project = ALLOWED AND NOT (key in (ALLOWED-1, SECRET-2))",
        'issue in (linkedIssues("SECRET-1"))',
        'key = "SECRET\\u002D1"',
        "key\n=\tSECRET-1",
    ],
)
def test_search_refuses_predicates_naming_issues_outside_allowlist(jql) -> None:
    fetcher = _jql_fetcher()

    with pytest.raises(Exception, match="outside the configured"):
        fetcher.search_issues(jql)

    assert [c[0] for c in fetcher.jira.method_calls] in ([], ["get_all_fields"])


@pytest.mark.security_regression
@pytest.mark.parametrize(
    "jql",
    [
        "key = 10001",
        "issue in linkedIssues(10001)",
        "project = ALLOWED OR (key = 10001)",
        "id = 10001",
    ],
)
def test_search_refuses_issue_ids_in_issue_positions(jql) -> None:
    fetcher = _jql_fetcher()

    with pytest.raises(Exception, match="Use issue keys"):
        fetcher.search_issues(jql)

    fetcher.jira.post.assert_not_called()


@pytest.mark.parametrize(
    "jql",
    [
        "parent = ALLOWED-1",
        'text ~ "UTF-8 SECRET-1"',
        'summary !~ "ABC-12"',
        'fixVersion = "v1-2" AND sprint in ("Sprint-5", "S-6")',
        "labels = release-2 AND fixVersion = v2-1 AND assignee = jsmith-2",
        'component in (core-1, "ui-2")',
        'issue in linkedIssues("ALLOWED-2")',
        'issue in linkedIssues("ALLOWED-1", "blocks-2")',
        '"Release Notes" ~ "SECRET-7"',
        'cf[10700] = "SECRET-7"',
        "created >= -7d ORDER BY key ASC",
        'key in (linkedIssues("ALLOWED-1", "blocks-2"))',
        'status was "X-1" AND assignee changed',
        "project = ALLOWED AND (labels = release-2 OR fixVersion = v2-1)",
        "NOT (assignee = jsmith-2)",
    ],
)
def test_search_keeps_in_scope_keys_and_non_issue_values(jql) -> None:
    from mcp_atlassian.jira.scope import (
        output_scope_kwargs,
        refuse_out_of_scope_jql_references,
    )

    fetcher = _jql_fetcher()

    refuse_out_of_scope_jql_references(
        jql,
        frozenset({"ALLOWED"}),
        output_scope_kwargs(fetcher)["changelog_field_kinds"],
    )


def test_jql_check_without_metadata() -> None:
    """Standard fields are still checked; custom fields refuse key-shaped values."""
    from mcp_atlassian.jira.scope import (
        output_scope_kwargs,
        refuse_out_of_scope_jql_references,
    )

    fetcher = _jql_fetcher(metadata=False)
    with pytest.raises(Exception, match="outside the configured"):
        fetcher.search_issues("parent = SECRET-1")
    kinds = output_scope_kwargs(fetcher)["changelog_field_kinds"]
    for jql in ("cf[10014] = SECRET-1", '"Renamed Epic Link" = 10001'):
        with pytest.raises(ScopeViolationError, match="metadata"):
            refuse_out_of_scope_jql_references(jql, frozenset({"ALLOWED"}), kinds)
    refuse_out_of_scope_jql_references(
        'cf[1] = "free text" AND "Team Name" = ALLOWED-1 AND labels = x-2',
        frozenset({"ALLOWED"}),
        kinds,
    )
    assert fetcher.jira.get_all_fields.call_count <= 2


def test_jql_check_is_linear() -> None:
    from mcp_atlassian.jira.scope import refuse_out_of_scope_jql_references

    def check(jql: str) -> None:
        refuse_out_of_scope_jql_references(jql, frozenset({"ALLOWED"}))

    def lists(n: int) -> str:
        return "labels in (" + ", ".join(f'"v{i}"' for i in range(n)) + ")"

    def groups(n: int) -> str:
        return "(" * n + "labels = x" + ")" * n

    # At four times the size, linear work takes about 4x and quadratic work
    # about 16x. A limit of 8 is halfway between them on a log scale.
    for shape in (lists, groups):
        ratio = _growth_ratio(check, shape(20_000), shape(80_000))
        assert ratio < 8


_HTML_CASES = (
    '<p><A HREF="https://jira.example.test/browse/secret-7" TITLE="SECRET-SUMMARY-a">'
    "secret-7</A> "
    '<a href="https://jira.example.test/browse/%53ECRET-8" title="SECRET-SUMMARY-b">'
    "SECRET-8</a> "
    '<a href="https://jira.example.test/secure/ViewIssue.jspa?id=10001" '
    'title="SECRET-SUMMARY-c">link</a> '
    '<a href="https://example.org/UTF-8">Encoding notes</a> '
    '<a href="https://jira.example.test/browse/ALLOWED-2" title="Allowed two">'
    "ALLOWED-2</a></p>"
)


@pytest.mark.security_regression
def test_rendered_links_are_judged_as_jira_issue_links_only() -> None:
    import json

    raw = _output_scope_issue()
    raw["renderedFields"] = {"description": _HTML_CASES}
    raw["fields"]["customfield_10700"] = "SECRET-7"
    raw["changelog"]["histories"][0]["items"] = [
        {
            "field": "Related Ticket",
            "fieldtype": "custom",
            "fieldId": "customfield_10500",
            "toString": "SECRET-8 - confidential summary",
        },
        {
            "field": "Notes",
            "fieldtype": "custom",
            "fieldId": "customfield_10700",
            "toString": "SECRET-7",
        },
    ]
    meta = [
        *_OUTPUT_FIELD_META[:3],
        {
            "id": "customfield_10700",
            "name": "Notes",
            "schema": {
                "type": "string",
                "custom": "com.atlassian.jira.plugin.system.customfieldtypes:textfield",
            },
        },
    ]
    from mcp_atlassian.jira import JiraFetcher
    from mcp_atlassian.jira.config import JiraConfig

    fetcher = JiraFetcher(
        config=JiraConfig(
            url="https://jira.example.test",
            auth_type="pat",
            personal_token="dummy",
            projects_filter="ALLOWED",
        )
    )
    fake = MagicMock(
        spec_set=["get_issue", "issue_get_comments", "get_all_fields", "issue"]
    )
    fake.get_issue.return_value = raw
    fake.issue.return_value = raw
    fake.issue_get_comments.return_value = raw["fields"]["comment"]
    fake.get_all_fields.return_value = meta
    fetcher.jira = fake

    result = fetcher.get_issue(
        "ALLOWED-1", fields="*all", expand="renderedFields,changelog"
    ).to_simplified_dict()
    text = json.dumps(result)

    assert "SECRET-SUMMARY" not in text
    assert "confidential summary" not in text
    assert "https://example.org/UTF-8" in text and "Encoding notes" in text
    assert "Allowed two" in text
    # A text field and its change keep a key-shaped value.
    assert result["customfield_10700"]["value"] == "SECRET-7"
    items = [i for c in result["changelogs"] for i in c["items"]]
    assert [i.get("to_string") for i in items] == ["SECRET-7"]


def _growth_ratio(run: Any, small: Any, large: Any) -> float:
    """Compare the best CPU time at each size, alternating between them.

    Other work on the machine only ever adds time, so the best run is the
    closest to the real cost.
    """
    import gc
    import time

    def per_call(arg: Any) -> float:
        # A single run can take less than one Windows CPU clock tick (15.625 ms).
        started = time.thread_time()
        count = 0
        while True:
            run(arg)
            count += 1
            elapsed = time.thread_time() - started
            if elapsed >= 0.15:
                return elapsed / count

    run(small)
    run(large)
    enabled = gc.isenabled()
    gc.disable()
    try:
        rounds = [(per_call(small), per_call(large)) for _ in range(5)]
        return min(b for _, b in rounds) / min(a for a, _ in rounds)
    finally:
        if enabled:
            gc.enable()


_ORIGIN = ("https", "jira.example.test", 443)


@pytest.mark.parametrize(
    "html",
    [
        '<p><a href="http://[">ordinary link</a></p>',
        '<p><a href="https://jira.example.test:99999/browse/SECRET-1">x</a></p>',
    ],
)
def test_rendered_filter_leaves_unparseable_links_alone(html) -> None:
    from mcp_atlassian.models.jira.issue import _restrict_rendered_html

    assert _restrict_rendered_html(html, {"ALLOWED"}, _ORIGIN) == html


@pytest.mark.security_regression
def test_rendered_filter_changes_only_the_blocked_anchors() -> None:
    from mcp_atlassian.models.jira.issue import _restrict_rendered_html

    before = '<DIV z="1" a="2">&nbsp; &#65; <B>x</B> '
    blocked = (
        '<a href="/secure/ViewIssue.jspa?id=10001" title="secret title" '
        'data-summary="secret attribute">confidential &amp; summary</a>'
    )
    middle = ' <A HREF="https://jira.example.test/browse/ALLOWED-2" TITLE="t">A</A> '
    blocked2 = '<a class="issue-link" data-issue-key="SECRET-7" title="s">SECRET-7</a>'
    after = "</DIV>"
    html = before + blocked + middle + blocked2 + after

    result = _restrict_rendered_html(html, {"ALLOWED"}, _ORIGIN)

    assert result == (
        before + "confidential &amp; summary" + middle + "SECRET-7" + after
    )


def test_rendered_filter_is_linear() -> None:
    from mcp_atlassian.models.jira.issue import _restrict_rendered_html

    link = '<a class="issue-link" data-issue-key="SECRET-7" title="s">SECRET-7</a> '

    def doc(n: int) -> str:
        return "<p>" + link * n + "</p>"

    ratio = _growth_ratio(
        lambda h: _restrict_rendered_html(h, {"ALLOWED"}, _ORIGIN),
        doc(2000),
        doc(8000),
    )
    assert ratio < 8


def _kinds_fetcher(raw: dict) -> JiraFetcher:
    from mcp_atlassian.jira.config import JiraConfig

    fetcher = JiraFetcher(
        config=JiraConfig(
            url="https://jira.example.test",
            auth_type="pat",
            personal_token="dummy",
            projects_filter="ALLOWED",
        )
    )
    fake = MagicMock(
        spec_set=["get_issue", "issue_get_comments", "get_all_fields", "issue"]
    )
    fake.get_issue.return_value = raw
    fake.issue.return_value = raw
    fake.issue_get_comments.return_value = {"comments": []}
    fake.get_all_fields.return_value = [
        *_OUTPUT_FIELD_META,
        {
            "id": "customfield_10014",
            "name": "Epic Link",
            "schema": {"custom": "com.pyxis.greenhopper.jira:gh-epic-link"},
        },
        {
            "id": "customfield_10800",
            "name": "Notes",
            "schema": {
                "type": "string",
                "custom": "com.atlassian.jira.plugin.system.customfieldtypes:textfield",
            },
        },
    ]
    fetcher.jira = fake
    return fetcher


@pytest.mark.security_regression
@pytest.mark.parametrize(
    ("parent_link", "kept"),
    [
        ({"data": {"id": 10001, "summary": "confidential"}}, False),
        ("secret-9", False),
        ({"data": {"key": "SECRET-9", "summary": "confidential"}}, False),
        ({"data": {"key": "ALLOWED-9", "summary": "fine"}}, True),
    ],
)
def test_reference_fields_keep_only_confirmed_values(parent_link, kept) -> None:
    raw = {
        "id": "1",
        "key": "ALLOWED-1",
        "fields": {
            "project": {"key": "ALLOWED"},
            "summary": "s",
            "customfield_10600": parent_link,
        },
        "names": {"customfield_10600": "Parent Link"},
    }
    issue = _kinds_fetcher(raw).get_issue("ALLOWED-1", fields="*all")
    assert ("customfield_10600" in issue.custom_fields) is kept


@pytest.mark.security_regression
def test_text_field_survives_a_dropped_epic_link() -> None:
    raw = {
        "id": "1",
        "key": "ALLOWED-1",
        "fields": {
            "project": {"key": "ALLOWED"},
            "summary": "s",
            "customfield_10014": "SECRET-1",
            "customfield_10800": "SECRET-1",
        },
        "names": {"customfield_10014": "Epic Link", "customfield_10800": "Notes"},
    }
    issue = _kinds_fetcher(raw).get_issue("ALLOWED-1", fields="*all")

    assert issue.epic_key is None
    assert "customfield_10014" not in issue.custom_fields
    assert issue.custom_fields["customfield_10800"]["value"] == "SECRET-1"


@pytest.mark.security_regression
def test_jql_field_names_match_metadata_with_repeated_spaces() -> None:
    from mcp_atlassian.jira.scope import (
        output_scope_kwargs,
        refuse_out_of_scope_jql_references,
    )

    fetcher = _jql_fetcher()
    fetcher.jira.get_all_fields.return_value = [
        {
            "id": "customfield_10014",
            "name": "Renamed  Epic Link",
            "schema": {"custom": "com.pyxis.greenhopper.jira:gh-epic-link"},
        }
    ]
    kinds = output_scope_kwargs(fetcher)["changelog_field_kinds"]

    with pytest.raises(ScopeViolationError, match="outside the configured"):
        refuse_out_of_scope_jql_references(
            '"Renamed  Epic Link" = SECRET-3', frozenset({"ALLOWED"}), kinds
        )


@pytest.mark.security_regression
@pytest.mark.parametrize(
    ("html", "expected"),
    [
        (
            '<p><a href="/browse/SECRET-1" title="secret">x</p>',
            "<p>x</p>",
        ),
        (
            '<p><a href="/browse/SECRET-1" title="secret">'
            '<a href="/browse/ALLOWED-1">ok</a></a> tail</p>',
            '<p><a href="/browse/ALLOWED-1">ok</a></a> tail</p>',
        ),
        (
            '<P>a <a href="/browse/SECRET-1" title="secret">',
            "<P>a ",
        ),
    ],
    ids=["unclosed", "nested", "at-end"],
)
def test_rendered_filter_handles_open_anchors(html, expected) -> None:
    from mcp_atlassian.models.jira.issue import _restrict_rendered_html

    assert _restrict_rendered_html(html, {"ALLOWED"}, _ORIGIN) == expected


@pytest.mark.security_regression
@pytest.mark.parametrize(
    ("field_id", "kept"), [("customfield_10600", False), ("customfield_10900", True)]
)
def test_integer_values_follow_the_field_type(field_id, kept) -> None:
    from mcp_atlassian.models.jira.issue import custom_value_allowed

    kinds = {"customfield_10600": "issue", "customfield_10900": "plain"}
    assert custom_value_allowed(field_id, "", 10001, kinds, {"ALLOWED"}) is kept
