"""Issue retrieval, status resolution and failed creation requests."""

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from requests import Response
from requests.exceptions import HTTPError, ReadTimeout

if TYPE_CHECKING:
    from src.mcp_atlassian.exceptions import MCPAtlassianAuthenticationError
    from src.mcp_atlassian.jira import JiraFetcher
else:
    from mcp_atlassian.exceptions import MCPAtlassianAuthenticationError
    from mcp_atlassian.jira import JiraFetcher


@pytest.mark.parametrize(
    ("status", "retry_after", "error_type", "detail"),
    [
        (401, None, MCPAtlassianAuthenticationError, "Jira API (401)"),
        (403, None, MCPAtlassianAuthenticationError, "Jira API (403)"),
        (404, None, ValueError, "Issue TEAM-7 not found"),
        (429, "0", ValueError, "Retry-After: 0 seconds"),
        (429, "25", ValueError, "Retry-After: 25 seconds"),
        (
            429,
            "Wed, 21 Oct 2015 07:28:00 GMT",
            ValueError,
            "Retry-After: Wed, 21 Oct 2015 07:28:00 GMT.",
        ),
        (429, None, ValueError, "No Retry-After header provided"),
        (503, None, HTTPError, "Service unavailable"),
    ],
)
def test_issue_http_error(
    mock_atlassian_jira: MagicMock,
    jira_fetcher: JiraFetcher,
    status: int,
    retry_after: str | None,
    error_type: type[Exception],
    detail: str,
) -> None:
    response = Response()
    response.status_code = status
    if retry_after is not None:
        response.headers["retry-after"] = retry_after
    failure = HTTPError(
        "Service unavailable" if status == 503 else "Rejected", response=response
    )
    mock_atlassian_jira.get_issue.side_effect = failure

    with pytest.raises(error_type) as caught:
        jira_fetcher.get_issue("TEAM-7")
    assert detail in str(caught.value)
    if status == 429:
        assert "Jira API rate limit hit (429)" in str(caught.value)
    if status == 503:
        assert caught.value is failure
    else:
        assert caught.value.__cause__ is failure


def test_issue_read_timeout_identifies_issue(
    mock_atlassian_jira: MagicMock, jira_fetcher: JiraFetcher
) -> None:
    timeout = ReadTimeout("Read timed out")
    mock_atlassian_jira.get_issue.side_effect = timeout
    with pytest.raises(
        Exception, match="Error retrieving issue TEAM-7: Read timed out"
    ) as exc:
        jira_fetcher.get_issue("TEAM-7")
    assert exc.value.__cause__ is timeout


@pytest.mark.parametrize("status", ["42", 42, {"id": "42"}, {"name": "dOnE"}])
def test_status_update_uses_transition_id_not_destination_id(
    mock_atlassian_jira: MagicMock,
    jira_fetcher: JiraFetcher,
    status: str | int | dict[str, str],
) -> None:
    api = mock_atlassian_jira
    api.get_issue_transitions_full.return_value = {
        "transitions": [
            {"id": "11", "name": "Start", "to": {"name": "Active"}},
            {"id": "42", "name": "Close", "to": {"id": "7", "name": "Done"}},
        ]
    }
    api.get_issue.return_value = {"key": "TEAM-7", "fields": {"summary": "Fixed"}}
    issue = jira_fetcher.update_issue(
        "TEAM-7", fields={"summary": "Fixed"}, status=status, return_fields=["summary"]
    )
    api.update_issue.assert_called_once_with(
        issue_key="TEAM-7", update={"fields": {"summary": "Fixed"}}
    )
    api.set_issue_status_by_transition_id.assert_called_once_with(
        issue_key="TEAM-7", transition_id=42
    )
    api.get_issue.assert_called_once_with("TEAM-7", fields="summary")
    assert issue.summary == "Fixed"


@pytest.mark.parametrize(
    ("available", "options"),
    [
        ([], "None found"),
        (
            [{"name": "Pause"}, {"name": "Close", "to": {"name": "Done"}}],
            "Pause, Close -> Done",
        ),
    ],
)
def test_unavailable_status_lists_alternatives(
    mock_atlassian_jira: MagicMock,
    jira_fetcher: JiraFetcher,
    available: list[dict],
    options: str,
) -> None:
    api = mock_atlassian_jira
    api.get_issue_transitions_full.return_value = {"transitions": available}
    with pytest.raises(
        ValueError, match="Could not find transition to status 'Lost'"
    ) as exc:
        jira_fetcher.update_issue("TEAM-7", status="Lost")
    assert f"Available transitions: {options}" in str(exc.value)
    api.set_issue_status_by_transition_id.assert_not_called()
    api.update_issue.assert_not_called()


@pytest.mark.parametrize(
    ("project", "title", "kind", "missing"),
    [
        ("", "Work", "Task", "Project key"),
        ("TEAM", "", "Task", "Summary"),
        ("TEAM", "Work", "", "Issue type"),
    ],
)
def test_create_rejects_missing_input_before_writing(
    mock_atlassian_jira: MagicMock,
    jira_fetcher: JiraFetcher,
    project: str,
    title: str,
    kind: str,
    missing: str,
) -> None:
    with pytest.raises(ValueError, match=f"{missing} is required"):
        jira_fetcher.create_issue(project, title, kind)
    mock_atlassian_jira.create_issue.assert_not_called()
    mock_atlassian_jira.post.assert_not_called()


@pytest.mark.parametrize(
    ("created", "error_type", "detail"),
    [
        ([], TypeError, "Unexpected return value type from `jira.create_issue`"),
        ({"id": "7"}, ValueError, "No issue key in response"),
    ],
)
def test_create_rejects_malformed_response_without_retrying_write(
    mock_atlassian_jira: MagicMock,
    jira_fetcher: JiraFetcher,
    created: object,
    error_type: type[Exception],
    detail: str,
) -> None:
    api = mock_atlassian_jira
    api.create_issue.return_value = created
    with pytest.raises(error_type, match=detail):
        jira_fetcher.create_issue("TEAM", "Work", "Task")
    api.create_issue.assert_called_once()
    api.get_issue.assert_not_called()


def test_create_keeps_the_key_when_the_read_back_is_malformed(
    mock_atlassian_jira: MagicMock, jira_fetcher: JiraFetcher
) -> None:
    api = mock_atlassian_jira
    api.create_issue.return_value = {"id": "7", "key": "TEAM-7"}
    api.get_issue.return_value = []
    issue = jira_fetcher.create_issue("TEAM", "Work", "Task")
    assert issue.to_simplified_dict() == {"id": "7", "key": "TEAM-7"}
    assert issue.refetch_error is not None
    assert "Unexpected return value type" in issue.refetch_error
    api.create_issue.assert_called_once()
