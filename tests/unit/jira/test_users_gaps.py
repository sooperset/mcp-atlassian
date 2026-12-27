"""Assignment should use a matching user identifier accepted by the deployment."""

from unittest.mock import MagicMock

import pytest
from requests.exceptions import ReadTimeout

from src.mcp_atlassian.jira import JiraFetcher


@pytest.fixture
def directory(mock_atlassian_jira: MagicMock, jira_fetcher: JiraFetcher) -> JiraFetcher:
    api = mock_atlassian_jira
    api.user_find_by_user_string.return_value = []
    api._session.get.return_value.status_code = 403
    api.resource_url.return_value = "rest/api/2/user/assignable/search"
    api.get_issue.return_value = {"key": "TEAM-7", "fields": {"summary": "Assigned"}}
    return jira_fetcher


@pytest.mark.parametrize(
    ("deployment", "identity", "expected"),
    [
        ("cloud", {"accountId": "abc", "name": "sam"}, "abc"),
        ("dc", {"name": "sam", "key": "JIRAUSER42"}, "sam"),
        ("dc", {"key": "JIRAUSER42"}, "JIRAUSER42"),
    ],
)
def test_assignable_lookup_skips_partial_matches(
    mock_atlassian_jira: MagicMock,
    directory: JiraFetcher,
    deployment: str,
    identity: dict[str, str],
    expected: str,
) -> None:
    if deployment == "dc":
        directory.config.url = "https://jira.example.org"
    api = mock_atlassian_jira
    api.get.return_value = [
        {"displayName": "Sam Jr", "accountId": "other", "name": "junior"},
        {"displayName": "Sam"},
        {"displayName": "Sam", **identity},
    ]
    issue = directory.assign_issue("TEAM-7", "SAM")
    query_key = "username" if deployment == "dc" else "query"
    api.get.assert_called_once_with(
        "rest/api/2/user/assignable/search",
        params={query_key: "SAM", "maxResults": 20, "startAt": 0, "issueKey": "TEAM-7"},
    )
    api.assign_issue.assert_called_once_with("TEAM-7", expected)
    assert issue.key == "TEAM-7"


def test_lookup_failure_never_unassigns_issue(
    mock_atlassian_jira: MagicMock, directory: JiraFetcher
) -> None:
    mock_atlassian_jira.get.side_effect = ReadTimeout("directory unavailable")
    with pytest.raises(ValueError, match="Could not find account ID for user: Sam"):
        directory.assign_issue("TEAM-7", "Sam")
    mock_atlassian_jira.assign_issue.assert_not_called()
