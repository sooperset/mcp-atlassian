"""JQL pagination and failure contracts across Jira deployments."""

from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest
from requests.exceptions import JSONDecodeError

from src.mcp_atlassian.jira import JiraFetcher


def test_cloud_follows_empty_page_with_fresh_cursor(
    mock_atlassian_jira: MagicMock, jira_fetcher: JiraFetcher
) -> None:
    requests = []
    pages: Iterator[dict[str, Any]] = iter(
        [
            {"issues": [], "nextPageToken": "next"},
            {"issues": [{"key": "TEST-3", "fields": {"summary": "Third"}}]},
        ]
    )

    def post(path: str, *, json: dict[str, Any]) -> dict[str, Any]:
        # Capture the payload before the next call advances the cursor.
        requests.append((path, json.copy()))
        return next(pages)

    mock_atlassian_jira.post.side_effect = post
    result = jira_fetcher.search_issues(
        "project = TEST", fields="", limit=2, start=9, page_token="first"
    )
    assert [issue.key for issue in result.issues] == ["TEST-3"]
    assert result.start_at == 0
    assert result.next_page_token is None
    assert requests == [
        (
            "rest/api/3/search/jql",
            {
                "jql": "project = TEST",
                "fields": ["id", "key"],
                "maxResults": 2,
                "nextPageToken": token,
            },
        )
        for token in ("first", "next")
    ]


def test_dc_empty_page_keeps_offset_and_caps_size(
    mock_atlassian_jira: MagicMock,
    jira_fetcher: JiraFetcher,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ATLASSIAN_MAX_PAGINATION_LIMIT", raising=False)
    jira_fetcher.config.url = "https://jira.example.org"
    mock_atlassian_jira.jql.return_value = {
        "issues": [],
        "startAt": 90,
        "maxResults": 50,
        "total": 90,
    }
    result = jira_fetcher.search_issues(
        "project = TEST",
        fields=("key", "summary"),
        start=90,
        limit=100,
        page_token="unused",
    )
    mock_atlassian_jira.jql.assert_called_once_with(
        "project = TEST", fields="key,summary", start=90, limit=50, expand=None
    )
    assert result.to_simplified_dict() == {
        "issues": [],
        "start_at": 90,
        "max_results": 50,
        "total": 90,
    }


@pytest.mark.parametrize(
    ("url", "method", "message"),
    [
        (
            "https://test.atlassian.net",
            "post",
            "Unexpected response type from v3 search API",
        ),
        (
            "https://jira.example.org",
            "jql",
            "Unexpected return value type from `jira.jql`",
        ),
    ],
)
def test_search_rejects_non_object_and_invalid_json(
    mock_atlassian_jira: MagicMock,
    jira_fetcher: JiraFetcher,
    url: str,
    method: str,
    message: str,
) -> None:
    jira_fetcher.config.url = url
    send = getattr(mock_atlassian_jira, method)
    send.return_value = ["wrong shape"]
    with pytest.raises(Exception, match=message) as invalid:
        jira_fetcher.search_issues("project = TEST")
    assert isinstance(invalid.value.__cause__, TypeError)

    error = JSONDecodeError("Expecting value", "<html>", 0)
    send.side_effect = error
    with pytest.raises(
        Exception, match="Error searching issues: Expecting value"
    ) as exc:
        jira_fetcher.search_issues("project = TEST")
    assert exc.value.__cause__ is error
