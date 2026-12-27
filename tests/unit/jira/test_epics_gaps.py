"""Epic discovery and child search through the Jira client."""

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from requests import Response
from requests.exceptions import HTTPError

if TYPE_CHECKING:
    from src.mcp_atlassian.exceptions import MCPAtlassianAuthenticationError
    from src.mcp_atlassian.jira import JiraFetcher
else:
    from mcp_atlassian.exceptions import MCPAtlassianAuthenticationError
    from mcp_atlassian.jira import JiraFetcher


def test_epic_fields_use_existing_issue_when_names_are_localized(
    mock_atlassian_jira: MagicMock,
    jira_fetcher: JiraFetcher,
) -> None:
    mock_atlassian_jira.get_all_fields.return_value = [
        {"id": "customfield_301", "name": "Farbe"},
        {
            "id": "customfield_302",
            "name": "Verknüpfung",
            "schema": {"custom": "com.pyxis.greenhopper.jira:gh-epic-link"},
        },
        {"id": "customfield_303", "name": "Statusfarbe"},
    ]
    mock_atlassian_jira.jql.return_value = {
        "issues": [
            {
                "key": "TEST-1",
                "fields": {
                    "summary": "Roadmap",
                    "customfield_300": None,
                    "customfield_301": "BLUE",
                    "customfield_303": "green",
                    "customfield_302": "PLAN-2",
                    "customfield_304": "Release",
                    "customfield_305": "Other text",
                },
            }
        ]
    }

    ids = jira_fetcher.get_field_ids_to_epic()

    assert ids["epic_name"] == "customfield_304"
    assert ids["epic_color"] == "customfield_301"
    assert ids["epic_link"] == "customfield_302"
    mock_atlassian_jira.jql.assert_called_once_with(
        "issuetype = Epic ORDER BY created DESC", fields="*all", limit=1
    )


@pytest.fixture
def epics(
    mock_atlassian_jira: MagicMock,
    jira_fetcher: JiraFetcher,
    monkeypatch: pytest.MonkeyPatch,
) -> JiraFetcher:
    monkeypatch.delenv("ATLASSIAN_MAX_PAGINATION_LIMIT", raising=False)
    mock_atlassian_jira.get_issue.return_value = {
        "key": "TEST-1",
        "fields": {"issuetype": {"name": "Epic"}},
    }
    mock_atlassian_jira.get_all_fields.return_value = [
        {"id": "customfield_901", "name": "Epic Link"},
        {"id": "customfield_902", "name": "Epic Name"},
    ]
    return jira_fetcher


def test_malformed_epic_response_fails_before_child_search(
    mock_atlassian_jira: MagicMock, epics: JiraFetcher
) -> None:
    mock_atlassian_jira.get_issue.return_value = []

    with pytest.raises(Exception, match="Unexpected return value type") as exc:
        epics.get_epic_issues("TEST-1")
    assert isinstance(exc.value.__cause__, TypeError)
    mock_atlassian_jira.post.assert_not_called()


def test_custom_epic_type_is_verified_before_searching_children(
    mock_atlassian_jira: MagicMock,
    epics: JiraFetcher,
) -> None:
    mock_atlassian_jira.get_issue.return_value = {
        "fields": {"issuetype": {"name": "Feature"}}
    }
    mock_atlassian_jira.post.side_effect = [
        {"issues": [{"key": "TEST-1"}]},
        {"issues": [{"key": "TEST-2"}]},
    ]

    assert [child.key for child in epics.get_epic_issues("TEST-1")] == ["TEST-2"]
    verify, children = mock_atlassian_jira.post.call_args_list
    assert verify.kwargs["json"]["jql"] == 'key = "TEST-1" AND issuetype = Epic'
    assert verify.kwargs["json"]["maxResults"] == 1
    assert children.kwargs["json"]["jql"] == (
        'issueFunction in issuesScopedToEpic("TEST-1")'
    )


@pytest.mark.parametrize(
    ("empty_pages", "winning_query"),
    [
        (3, '"Epic Link" = "TEST-1"'),
        (4, 'issueLink = "relates to" and issueLink = "TEST-1"'),
        (8, '"customfield_10014" = "TEST-1"'),
    ],
)
def test_cloud_summary_uses_page_token_from_first_matching_query(
    mock_atlassian_jira: MagicMock,
    epics: JiraFetcher,
    empty_pages: int,
    winning_query: str,
) -> None:
    mock_atlassian_jira.post.side_effect = [{"issues": []}] * empty_pages + [
        {"issues": [{"key": "TEST-2"}], "nextPageToken": "more"}
    ]

    result = epics.get_epic_summary("TEST-1", max_children=1, include_children=True)

    assert result["total_children"] == 1
    assert result["children"][0]["key"] == "TEST-2"
    assert result["completion_percentage"] is None
    assert result["reason"] == "truncated"
    assert mock_atlassian_jira.post.call_count == empty_pages + 1
    assert mock_atlassian_jira.post.call_args.args == ("rest/api/3/search/jql",)
    assert mock_atlassian_jira.post.call_args.kwargs["json"]["jql"] == winning_query


@pytest.mark.parametrize("empty_pages", [1, 2, 3, 4, 8])
def test_cloud_auth_error_stops_fallback_queries(
    mock_atlassian_jira: MagicMock, epics: JiraFetcher, empty_pages: int
) -> None:
    denied = Response()
    denied.status_code = 403
    mock_atlassian_jira.post.side_effect = [{"issues": []}] * empty_pages + [
        HTTPError(response=denied)
    ]

    with pytest.raises(MCPAtlassianAuthenticationError, match=r"Jira API \(403\)"):
        epics.get_epic_summary("TEST-1")
    assert mock_atlassian_jira.post.call_count == empty_pages + 1


def test_server_empty_second_page_ends_only_the_winning_search(
    mock_atlassian_jira: MagicMock,
    epics: JiraFetcher,
) -> None:
    epics.config.url = "https://jira.example.test"
    mock_atlassian_jira.jql.side_effect = [
        {"issues": []},
        {"issues": [{"key": "TEST-2"}, {"key": "TEST-2"}]},
        {"issues": []},
    ]

    result = epics.get_epic_summary("TEST-1", max_children=2)

    assert result["total_children"] == 1
    assert result["truncated"] is False
    assert result["completion_percentage"] == 0.0
    _, first, second = mock_atlassian_jira.jql.call_args_list
    assert first.args == second.args == ('parent = "TEST-1"',)
    assert first.kwargs["start"] == 0
    assert second.kwargs["start"] == 2
    assert second.kwargs["limit"] == 1
    mock_atlassian_jira.post.assert_not_called()
