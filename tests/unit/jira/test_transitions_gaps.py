"""Transition identifiers as sent to Jira through the public fetcher."""

from typing import Any
from unittest.mock import MagicMock

import pytest

from src.mcp_atlassian.jira import JiraFetcher


@pytest.mark.parametrize(
    ("identifier", "expected"),
    [
        ("resolve", "resolve"),
        ({"id": 32}, "32"),
        ({"name": "Close", "ID": "0032"}, "32"),
        ({"transitionId": "resolve"}, "resolve"),
        ({"id": None, "transition_id": "42"}, "42"),
        ({"value": 12}, "12"),
        ({"value": "0021"}, "21"),
        ({"value": "close"}, "close"),
    ],
)
def test_cloud_transition_id_in_request(
    mock_atlassian_jira: MagicMock,
    jira_fetcher: JiraFetcher,
    identifier: Any,
    expected: str,
) -> None:
    api = mock_atlassian_jira
    api.get_issue_transitions_full.return_value = {"transitions": []}
    api.resource_url.return_value = "rest/api/3/issue/TEST-1/transitions"
    api.get_issue.return_value = {"key": "TEST-1", "fields": {"summary": "Updated"}}

    result = jira_fetcher.transition_issue("TEST-1", identifier)
    api.resource_url.assert_called_once_with(
        "issue/TEST-1/transitions", api_version="3"
    )
    api.post.assert_called_once_with(
        "rest/api/3/issue/TEST-1/transitions",
        data={"transition": {"id": expected}},
        params=None,
    )
    assert result.summary == "Updated"


def test_dc_transition_keeps_wiki_comment(
    mock_atlassian_jira: MagicMock, jira_fetcher: JiraFetcher
) -> None:
    jira_fetcher.config.url = "https://jira.example.org"
    api = mock_atlassian_jira
    api.resource_url.return_value = "rest/api/2/issue"
    api.get_issue_transitions_full.return_value = {"transitions": []}
    api.get_issue.return_value = {"key": "TEST-1", "fields": {"summary": "Closed"}}
    result = jira_fetcher.transition_issue("TEST-1", "0032", comment="Ready")
    api.post.assert_called_once_with(
        "rest/api/2/issue/TEST-1/transitions",
        data={
            "transition": {"id": "32"},
            "update": {"comment": [{"add": {"body": "Ready"}}]},
        },
    )
    assert result.summary == "Closed"


@pytest.mark.parametrize(
    ("identifier", "message"),
    [
        (None, "transition_id cannot be None"),
        ({}, "Could not extract valid transition ID"),
        ({"id": None}, "Could not extract valid transition ID"),
    ],
)
def test_missing_id_does_not_submit_transition(
    mock_atlassian_jira: MagicMock,
    jira_fetcher: JiraFetcher,
    identifier: Any,
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        jira_fetcher.transition_issue("TEST-1", identifier)
    mock_atlassian_jira.post.assert_not_called()
    mock_atlassian_jira.get_issue_transitions_full.assert_not_called()
