"""Jira tool responses and requests at the fetcher boundary."""

import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp.exceptions import ToolError
from requests.exceptions import ReadTimeout

if TYPE_CHECKING:
    from src.mcp_atlassian.exceptions import MCPAtlassianAuthenticationError
    from src.mcp_atlassian.jira import JiraFetcher
    from src.mcp_atlassian.models.jira import (
        JiraIssue,
        JiraIssueLinkType,
        JiraSearchResult,
    )
    from src.mcp_atlassian.servers import jira
    from src.mcp_atlassian.utils.truncation import mark_truncated
else:
    from mcp_atlassian.exceptions import MCPAtlassianAuthenticationError
    from mcp_atlassian.jira import JiraFetcher
    from mcp_atlassian.models.jira import JiraIssue, JiraIssueLinkType, JiraSearchResult
    from mcp_atlassian.servers import jira
    from mcp_atlassian.utils.truncation import mark_truncated

pytestmark = pytest.mark.anyio


@pytest.fixture
def fetcher(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    monkeypatch.delenv("JIRA_PROJECTS_FILTER", raising=False)
    mock = MagicMock(spec=JiraFetcher)
    mock.config = MagicMock(projects_filter=None)
    monkeypatch.setattr(jira, "get_jira_fetcher", AsyncMock(return_value=mock))
    return mock


@pytest.mark.parametrize(
    ("fields", "expected"),
    [("summary, status", ["summary", "status"]), ("*all", "*all")],
)
async def test_agile_issue_pages_keep_fields_and_offsets(
    fetcher: MagicMock, fields: str, expected: list[str] | str
) -> None:
    empty = JiraSearchResult(total=15, start_at=15, max_results=5)
    fetcher.get_board_issues.return_value = empty
    fetcher.get_sprint_issues.return_value = empty

    board = await jira.get_board_issues(
        MagicMock(), "12", "project = TEST", fields, 15, 5, expand="changelog"
    )
    sprint = await jira.get_sprint_issues(MagicMock(), "34", fields, 15, 5)

    assert (
        json.loads(board)
        == json.loads(sprint)
        == {
            "total": 15,
            "start_at": 15,
            "max_results": 5,
            "issues": [],
        }
    )
    fetcher.get_board_issues.assert_called_once_with(
        board_id="12",
        jql="project = TEST",
        fields=expected,
        start=15,
        limit=5,
        expand="changelog",
    )
    fetcher.get_sprint_issues.assert_called_once_with(
        sprint_id="34", fields=expected, start=15, limit=5
    )


@pytest.mark.parametrize(
    "error",
    [
        MCPAtlassianAuthenticationError("403 Forbidden"),
        ReadTimeout("Jira read timed out"),
        ValueError("Invalid user response"),
    ],
)
async def test_user_lookup_errors_identify_the_failed_request(
    fetcher: MagicMock, error: Exception
) -> None:
    fetcher.get_current_user_profile.side_effect = error
    fetcher.search_assignable_users.side_effect = error

    profile = await jira.get_user_profile(MagicMock(), "ME", expand="groups")
    users = await jira.search_assignable_users(
        MagicMock(), "Kim", issue_key="TEST-1", limit=3
    )

    assert json.loads(profile) == {
        "success": False,
        "error": str(error),
        "user_identifier": "ME",
    }
    assert json.loads(users) == {"success": False, "error": str(error), "query": "Kim"}
    fetcher.get_current_user_profile.assert_called_once_with(expand="groups")
    fetcher.search_assignable_users.assert_called_once_with(
        query="Kim", issue_key="TEST-1", project_key=None, limit=3
    )


@pytest.mark.parametrize(
    ("name_filter", "ids"), [(None, ["1", "2"]), ("LoC", ["2"]), ("other", [])]
)
async def test_link_type_filter_matches_substrings_without_case(
    fetcher: MagicMock, name_filter: str | None, ids: list[str]
) -> None:
    fetcher.get_issue_link_types.return_value = [
        JiraIssueLinkType(id="1", name="Duplicates"),
        JiraIssueLinkType(id="2", name="Blocks"),
    ]
    links = json.loads(await jira.get_link_types(MagicMock(), name_filter))
    assert [link["id"] for link in links] == ids


@pytest.mark.parametrize(
    ("comment", "visibility", "extra"),
    [
        (None, None, {}),
        ("Ready", None, {"comment": {"body": "Ready"}}),
        (
            "Ready",
            '{"type":"group","value":"team"}',
            {
                "comment": {
                    "body": "Ready",
                    "visibility": {"type": "group", "value": "team"},
                }
            },
        ),
    ],
)
async def test_create_link_keeps_direction_and_optional_comment(
    fetcher: MagicMock, comment: str | None, visibility: str | None, extra: dict
) -> None:
    fetcher.create_issue_link.return_value = {"success": True, "link_type": "Blocks"}
    result = await jira.create_issue_link(
        MagicMock(),
        "Blocks",
        "TEST-1",
        "TEST-2",
        comment=comment,
        comment_visibility=visibility,
    )

    expected = {
        "type": {"name": "Blocks"},
        "inwardIssue": {"key": "TEST-1"},
        "outwardIssue": {"key": "TEST-2"},
        **extra,
    }
    fetcher.create_issue_link.assert_called_once_with(expected)
    assert json.loads(result) == {"success": True, "link_type": "Blocks"}


@pytest.mark.parametrize(
    ("link_type", "visibility", "message"),
    [
        ("", None, "link_type, inward_issue_key, and outward_issue_key are required"),
        ("Blocks", "{", "comment_visibility must be a valid JSON object"),
    ],
)
async def test_invalid_link_is_rejected_before_submission(
    fetcher: MagicMock, link_type: str, visibility: str | None, message: str
) -> None:
    fetcher.create_issue_link.return_value = {"success": True}
    with pytest.raises(ToolError, match=message):
        await jira.create_issue_link(
            MagicMock(), link_type, "TEST-1", "TEST-2", "Ready", visibility
        )
    fetcher.create_issue_link.assert_not_called()


async def test_remove_link_requires_id_before_submitting(fetcher: MagicMock) -> None:
    with pytest.raises(ToolError, match="link_id is required"):
        await jira.remove_issue_link(MagicMock(), "")
    fetcher.remove_issue_link.assert_not_called()

    fetcher.remove_issue_link.return_value = {"success": True, "link_id": "42"}
    response = await jira.remove_issue_link(MagicMock(), "42")
    assert json.loads(response) == {"success": True, "link_id": "42"}
    fetcher.remove_issue_link.assert_called_once_with("42")


async def test_issue_survives_failures_in_optional_sections(fetcher: MagicMock) -> None:
    fetcher.get_issue.return_value = JiraIssue(key="TEST-1", summary="Ready")
    fetcher.get_remote_issue_links.side_effect = ReadTimeout("Links timed out")
    fetcher.get_available_transitions.side_effect = ReadTimeout("Transitions timed out")
    fetcher.get_issue_watchers.side_effect = MCPAtlassianAuthenticationError("403")
    fetcher.get_worklogs.side_effect = ReadTimeout("Worklogs timed out")

    response = await jira.get_issue(
        MagicMock(),
        "TEST-1",
        fields="summary,comment",
        include="comments,remote_links,transitions,watchers,worklogs",
    )
    issue = json.loads(response)
    assert fetcher.get_issue.call_args.kwargs["fields"] == ["summary", "comment"]
    assert issue["summary"] == "Ready"
    assert issue["comments"] == issue["remote_links"] == issue["transitions"] == []
    assert issue["watchers"] == {}
    assert issue["worklogs"] == []
    assert "truncated" not in issue


async def test_issue_signals_incomplete_worklogs(fetcher: MagicMock) -> None:
    fetcher.get_issue.return_value = JiraIssue(key="TEST-1")
    fetcher.get_worklogs.return_value = mark_truncated([{"id": "7"}], certain=True)

    response = await jira.get_issue(
        MagicMock(), "TEST-1", fields="", include="comment,worklog"
    )
    issue = json.loads(response)
    assert fetcher.get_issue.call_args.kwargs["fields"] == ["comment"]
    assert issue["worklogs"] == [{"id": "7"}]
    assert issue["truncated"] is True
    assert "worklog read limit" in issue["hint"]
