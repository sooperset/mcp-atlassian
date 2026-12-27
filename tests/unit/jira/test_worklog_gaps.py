"""Worklog model conversion and incomplete pages."""

from unittest.mock import MagicMock, call

import pytest

from src.mcp_atlassian.jira import JiraFetcher


@pytest.mark.parametrize("response", [{}, {"worklogs": []}, {"worklogs": None}])
def test_missing_worklogs_return_no_models(
    mock_atlassian_jira: MagicMock, jira_fetcher: JiraFetcher, response: dict
) -> None:
    mock_atlassian_jira.worklog.return_value = response
    assert jira_fetcher.get_worklog_models("TEST-7") == []
    mock_atlassian_jira.worklog.assert_called_once_with("TEST-7")


def test_worklog_model_preserves_order_and_author(
    mock_atlassian_jira: MagicMock, jira_fetcher: JiraFetcher
) -> None:
    mock_atlassian_jira.worklog.return_value = {
        "worklogs": [
            {"id": 8, "author": {"displayName": "Lee"}, "timeSpentSeconds": "120"},
            {"id": "9", "timeSpentSeconds": "unknown", "comment": "Review"},
        ]
    }
    first, second = jira_fetcher.get_worklog_models("TEST-7")
    assert (first.id, first.time_spent_seconds) == ("8", 120)
    assert first.author is not None and first.author.display_name == "Lee"
    assert (second.id, second.time_spent_seconds, second.comment) == ("9", 0, "Review")


def test_empty_page_stops_before_inconsistent_total(
    mock_atlassian_jira: MagicMock, jira_fetcher: JiraFetcher
) -> None:
    api = mock_atlassian_jira
    api.resource_url.return_value = "rest/api/2/issue"
    api.get.side_effect = [
        {"total": 40, "worklogs": [{"id": "9", "timeSpentSeconds": 45}]},
        {"total": 40, "worklogs": []},
    ]
    logs = jira_fetcher.get_worklogs("TEST-7")
    assert [(log["id"], log["time_spent_seconds"]) for log in logs] == [("9", 45)]
    assert api.get.call_args_list == [
        call(
            "rest/api/2/issue/TEST-7/worklog",
            params={"maxResults": 100, "startAt": offset},
        )
        for offset in (0, 1)
    ]
