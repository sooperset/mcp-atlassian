"""Jira request payloads, page boundaries, and caller-visible errors."""

from datetime import datetime, timedelta, timezone
from unittest.mock import call, patch

import pytest

from mcp_atlassian.jira import JiraFetcher


@pytest.fixture
def server(jira_fetcher: JiraFetcher) -> JiraFetcher:
    jira_fetcher.config.url = "https://jira.example.invalid"
    return jira_fetcher


def test_request_types_forward_a_single_item_window(jira_fetcher: JiraFetcher) -> None:
    jira_fetcher.jira.get.return_value = {"values": [{"id": "61"}]}
    result = jira_fetcher.get_request_types("4", start_at=7, limit=1)
    jira_fetcher.jira.get.assert_called_once_with(
        "rest/servicedeskapi/servicedesk/4/requesttype", params={"start": 7, "limit": 1}
    )
    assert [item.id for item in result.request_types] == ["61"]


def test_customer_request_preserves_schema_less_text_and_label_only_option(
    jira_fetcher: JiraFetcher,
) -> None:
    api = jira_fetcher.jira
    api.default_headers = {}
    api.get.return_value = {
        "requestTypeFields": [
            {"fieldId": "summary"},
            {
                "fieldId": "customfield_10",
                "jiraSchema": {"type": "option"},
                "validValues": [{"label": "Hardware"}],
            },
        ]
    }
    api.post.return_value = {"issueKey": "SUP-16"}

    jira_fetcher.create_customer_request(
        "4", "61", {"summary": "New laptop", "customfield_10": "hardware"}
    )

    api.get.assert_called_once_with(
        "rest/servicedeskapi/servicedesk/4/requesttype/61/field"
    )
    api.post.assert_called_once_with(
        "rest/servicedeskapi/request",
        data={
            "serviceDeskId": "4",
            "requestTypeId": "61",
            "requestFieldValues": {
                "summary": "New laptop",
                "customfield_10": {"value": "Hardware"},
            },
        },
        headers={"X-ExperimentalApi": "opt-in"},
    )


@pytest.mark.parametrize(
    ("desk", "request_type", "message"),
    [
        (" ", "61", "Service desk ID is required"),
        ("4", "\t", "Request type ID is required"),
    ],
)
def test_blank_request_field_ids_fail_before_lookup(
    jira_fetcher: JiraFetcher, desk: str, request_type: str, message: str
) -> None:
    with pytest.raises(ValueError) as error:
        jira_fetcher.get_request_type_fields(desk, request_type)
    assert str(error.value) == message
    jira_fetcher.jira.get.assert_not_called()


@pytest.mark.parametrize(("key", "ids"), [("", ["temp1"]), ("SUP-16", [])])
def test_incomplete_attachment_request_is_not_sent(
    jira_fetcher: JiraFetcher, key: str, ids: list[str]
) -> None:
    jira_fetcher.jira.default_headers = {}
    jira_fetcher.jira.post.return_value = {}
    jira_fetcher._attach_files_to_request(key, ids)
    jira_fetcher.jira.post.assert_not_called()


def test_cloud_options_prefer_global_context_and_page_by_returned_count(
    jira_fetcher: JiraFetcher,
) -> None:
    contexts = "rest/api/3/field/customfield_10/context"
    options = f"{contexts}/34/option"
    jira_fetcher.jira.get.side_effect = [
        {"values": [{"id": "12"}, {"id": "34", "isGlobalContext": True}]},
        {"values": [{"id": "1", "value": "Low"}], "total": 2},
        {"values": [{"id": "2", "value": "High"}], "total": 2},
    ]

    result = jira_fetcher.get_field_options("customfield_10")

    assert [item.value for item in result] == ["Low", "High"]
    assert jira_fetcher.jira.get.call_args_list == [
        call(contexts, params={"startAt": 0, "maxResults": 100}),
        call(options, params={"startAt": 0, "maxResults": 100}),
        call(options, params={"startAt": 1, "maxResults": 100}),
    ]


@pytest.mark.parametrize("entries", [[], [{"fieldId": "summary"}]])
def test_server_stops_field_lookup_on_empty_page_or_reported_total(
    server: JiraFetcher, entries: list[dict[str, str]]
) -> None:
    server.jira.issue_createmeta_issuetypes.return_value = {
        "values": [{"name": "Bug", "id": "21"}]
    }
    fields = server.jira.issue_createmeta_fieldtypes
    fields.side_effect = [
        {"values": entries, "total": 1},
        {"values": [], "total": 0},
    ]

    options = server.get_field_options(
        "customfield_10", project_key="X", issue_type="Bug"
    )
    assert options == []
    fields.assert_called_once_with(project="X", issue_type_id="21", start=0, limit=50)


def test_last_issue_type_page_overrides_inconsistent_total(server: JiraFetcher) -> None:
    types = server.jira.issue_createmeta_issuetypes
    types.side_effect = [
        {"values": [{"id": "1"}], "isLast": True, "total": 2},
        {"values": [{"id": "2"}], "isLast": True, "total": 2},
    ]
    assert server.get_project_issue_types("X") == [{"id": "1"}]
    types.assert_called_once()


def test_failed_project_search_returns_zero_total(jira_fetcher: JiraFetcher) -> None:
    with patch.object(jira_fetcher, "search_issues", side_effect=ValueError("offline")):
        result = jira_fetcher.get_project_issues("X")
    assert result.total == 0
    assert result.issues == []


def test_service_desk_lookup_stops_without_explicit_more_pages(
    server: JiraFetcher,
) -> None:
    server.jira.get.side_effect = [
        {"values": [{"projectKey": "DEV"}]},
        {"values": [{"projectKey": "SUP"}]},
    ]
    assert server.get_service_desk_for_project("SUP") is None
    server.jira.get.assert_called_once()


def test_blank_project_is_rejected_before_lookup(server: JiraFetcher) -> None:
    with pytest.raises(ValueError, match="^Project key is required$"):
        server.get_service_desk_for_project("  ")
    server.jira.get.assert_not_called()


@pytest.mark.parametrize(
    ("desk", "start", "message"),
    [
        ("  ", 0, "Service desk ID is required"),
        ("4", -1, "start_at must be >= 0"),
    ],
)
def test_bad_queue_window_is_rejected_before_lookup(
    server: JiraFetcher, desk: str, start: int, message: str
) -> None:
    with pytest.raises(ValueError) as error:
        server.get_service_desk_queues(desk, start_at=start)
    assert str(error.value) == message
    server.jira.get.assert_not_called()


def test_queue_list_accepts_one_item(server: JiraFetcher) -> None:
    server.jira.get.return_value = {"values": [{"id": "8"}]}
    result = server.get_service_desk_queues("4", start_at=3, limit=1)
    assert [queue.id for queue in result.queues] == ["8"]
    server.jira.get.assert_called_once_with(
        "rest/servicedeskapi/servicedesk/4/queue",
        params={"start": 3, "limit": 1, "includeCount": "true"},
    )


def test_unrestricted_queue_keeps_total_and_query_on_one_issue_page(
    server: JiraFetcher,
) -> None:
    server.jira.get.side_effect = [
        {"id": "8", "jql": "project = SUP", "issueCount": 12},
        {"values": [{"key": "SUP-2"}]},
    ]
    result = server.get_queue_issues("4", "8", limit=1)
    assert result.issues == [{"key": "SUP-2"}]
    assert result.queue is not None
    assert result.queue.issue_count == 12
    assert result.queue.jql == "project = SUP"


def test_worklog_distinguishes_start_and_update(jira_fetcher: JiraFetcher) -> None:
    jira_fetcher.jira.post.return_value = {
        "started": "2026-02-03T08:30:00+0000",
        "created": "2026-02-03T09:30:00+0000",
        "updated": "2026-02-03T10:30:00+0000",
    }
    result = jira_fetcher.add_worklog("SUP-2", "1h")
    assert result["started"] == "2026-02-03 08:30:00+00:00"
    assert result["updated"] == "2026-02-03 10:30:00+00:00"


def test_reject_zero_duration_sprint_before_create(jira_fetcher: JiraFetcher) -> None:
    future = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    with pytest.raises(ValueError, match=r"^Start date must be before end date\.$"):
        jira_fetcher.create_sprint("7", "Sprint", future, future)
    jira_fetcher.jira.create_sprint.assert_not_called()


def test_invalid_sprint_error_names_the_rejected_id(jira_fetcher: JiraFetcher) -> None:
    with pytest.raises(ValueError) as error:
        jira_fetcher.get_sprint_issues("abc")
    assert str(error.value) == "Invalid sprint_id 'abc': must be an integer"


def test_sprint_search_error_preserves_the_cause(jira_fetcher: JiraFetcher) -> None:
    cause = ValueError("unavailable")
    with (
        patch.object(jira_fetcher, "search_issues", side_effect=cause),
        pytest.raises(Exception) as error,
    ):
        jira_fetcher.get_sprint_issues("31")
    assert str(error.value) == "Error searching issues for sprint: unavailable"
    assert error.value.__cause__ is cause


@pytest.mark.parametrize(
    ("url", "client_method"),
    [
        ("https://test.atlassian.net", "get"),
        ("https://jira.example.com", "get_issues_for_board"),
    ],
)
def test_board_search_error_preserves_the_cause(
    jira_fetcher: JiraFetcher, url: str, client_method: str
) -> None:
    cause = ValueError("unavailable")
    jira_fetcher.config.url = url
    getattr(jira_fetcher.jira, client_method).side_effect = cause
    with pytest.raises(Exception) as error:
        jira_fetcher.get_board_issues("7", "project = SUP")
    assert str(error.value) == "Error searching issues for board with JQL unavailable"
    assert error.value.__cause__ is cause
