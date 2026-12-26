"""Public development panel response when plugins return mixed shapes."""

from unittest.mock import MagicMock

import pytest

from src.mcp_atlassian.jira import JiraFetcher


def test_nested_development_data_retains_repository_context(
    mock_atlassian_jira: MagicMock,
    jira_fetcher: JiraFetcher,
) -> None:
    mock_atlassian_jira.get_issue.return_value = {"id": "17"}
    mock_atlassian_jira.url = jira_fetcher.config.url
    repo = {"name": "app", "url": "https://git.example.org/app"}
    detail = {
        "branches": [False],
        "pullRequests": [None],
        "repositories": [
            None,
            {},
            repo,
            {
                **repo,
                "pullRequests": [
                    False,
                    {
                        "id": "23",
                        "reviewers": [None, {"name": "Lee"}],
                        "source": {"branch": "work"},
                        "destination": {"branch": "main"},
                    },
                ],
                "branches": [None, {"name": "work"}],
                "commits": [None, {"id": "abcdef"}],
            },
        ],
    }
    get = mock_atlassian_jira._session.get
    get.return_value.json.side_effect = [{"summary": {}}, {"detail": [None, detail]}]
    result = jira_fetcher.get_issue_development_info(
        "TEST-7", application_type="stash", data_type="repository"
    )

    assert get.call_count == 2
    get.assert_called_with(
        f"{jira_fetcher.config.url}/rest/dev-status/1.0/issue/detail",
        params={"issueId": "17", "applicationType": "stash", "dataType": "repository"},
    )
    assert result["detail"] == [detail]
    assert result["repositories"] == [{**repo, "avatar": ""}]
    (pr,) = result["pullRequests"]
    (branch,) = result["branches"]
    (commit,) = result["commits"]
    assert (pr["source"], pr["destination"], pr["reviewers"]) == (
        "work",
        "main",
        ["Lee"],
    )
    assert branch["name"] == "work"
    assert commit["id"] == "abcdef"
    for item in (pr, branch, commit):
        assert item["repository"] == "app"
        assert item["repositoryUrl"] == repo["url"]


@pytest.mark.parametrize(
    ("issue", "message"),
    [
        ([], "Unexpected return value type from jira.get_issue"),
        ({"id": "17"}, "Unexpected response type from dev-status API"),
    ],
)
def test_development_errors_name_the_failed_endpoint(
    mock_atlassian_jira: MagicMock,
    jira_fetcher: JiraFetcher,
    issue: object,
    message: str,
) -> None:
    mock_atlassian_jira.get_issue.return_value = issue
    get = mock_atlassian_jira._session.get
    get.return_value.json.return_value = []
    with pytest.raises(
        Exception, match="Error retrieving development info for TEST-7"
    ) as exc:
        jira_fetcher.get_issue_development_info(
            "TEST-7", application_type="stash", data_type="repository"
        )
    assert message in str(exc.value)
    assert isinstance(exc.value.__cause__, TypeError)
    assert get.call_count == (2 if issue else 0)
