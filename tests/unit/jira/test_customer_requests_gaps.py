"""Service desk request payloads, validation and fallback responses."""

from typing import Any
from unittest.mock import MagicMock

import pytest
from requests import Response
from requests.exceptions import HTTPError

from src.mcp_atlassian.jira import JiraFetcher


@pytest.fixture
def desk(mock_atlassian_jira: MagicMock, jira_fetcher: JiraFetcher) -> JiraFetcher:
    mock_atlassian_jira.default_headers = {"Accept": "application/json"}
    mock_atlassian_jira.get.return_value = {
        "requestTypeFields": [
            {
                "fieldId": "customfield_1",
                "name": "Teams",
                "jiraSchema": {"type": "array", "custom": "multiselect"},
                "validValues": [
                    "legacy",
                    {},
                    {"id": "DEV", "value": "Engineering", "label": "Developers"},
                    {"name": "Support"},
                ],
            },
            {
                "fieldId": "customfield_2",
                "jiraSchema": {"type": "array", "custom": "checkboxes"},
            },
            {"fieldId": "customfield_3", "jiraSchema": {"type": "option"}},
        ]
    }
    return jira_fetcher


@pytest.mark.parametrize(
    "teams",
    [
        "dev, support",
        [{"id": " ", "value": "Engineering"}, {"label": "Support"}],
        [{"name": "engineering"}, "Support"],
        ["Developers", {"name": "Support"}],
    ],
)
def test_select_payload_uses_canonical_ids_and_label_fallback(
    mock_atlassian_jira: MagicMock, desk: JiraFetcher, teams: str | list[Any]
) -> None:
    portal = "https://portal.example.com/requests/1"
    mock_atlassian_jira.post.return_value = {
        "issueKey": "SUP-1",
        "_links": {"web": portal},
    }

    result = desk.create_customer_request(
        "4",
        "23",
        {
            "customfield_1": teams,
            "customfield_2": 42,
            "customfield_3": {"value": "Unlisted"},
            "summary": "Access",
            "description": "   ",
        },
    )

    assert result.portal_url == portal
    mock_atlassian_jira.post.assert_called_once_with(
        "rest/servicedeskapi/request",
        data={
            "serviceDeskId": "4",
            "requestTypeId": "23",
            "requestFieldValues": {
                "customfield_1": [{"id": "DEV"}, {"value": "Support"}],
                "customfield_2": [42],
                "customfield_3": {"value": "Unlisted"},
                "summary": "Access",
            },
        },
        headers={"Accept": "application/json", "X-ExperimentalApi": "opt-in"},
    )


@pytest.mark.parametrize(
    ("invalid", "shape"),
    [
        (["private"], "list[len=1]"),
        ({"value": "private", "id": "?"}, "dict[keys=id,value]"),
        (None, "none"),
        (42, "int"),
    ],
)
def test_bad_selection_reports_field_and_shape_without_submitted_values(
    mock_atlassian_jira: MagicMock, desk: JiraFetcher, invalid: Any, shape: str
) -> None:
    with pytest.raises(ValueError, match="JSM_CUSTOMER_REQUEST_FIELD_ERROR") as exc:
        desk.create_customer_request("4", "23", {"customfield_1": ["DEV", invalid]})

    message = str(exc.value)
    assert "field 'Teams' (customfield_1)" in message
    assert f"provided_shape={shape}" in message
    assert "allowed_values=legacy, Developers, Support" in message
    assert "private" not in message
    mock_atlassian_jira.post.assert_not_called()


@pytest.mark.parametrize(
    ("desk_id", "type_id", "fields", "message"),
    [
        (" ", "23", {}, "Service desk ID is required"),
        ("4", " ", {}, "Request type ID is required"),
        ("4", "23", [], "request_field_values must be a dictionary"),
    ],
)
def test_invalid_request_fails_before_field_lookup(
    mock_atlassian_jira: MagicMock,
    desk: JiraFetcher,
    desk_id: str,
    type_id: str,
    fields: Any,
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        desk.create_customer_request(desk_id, type_id, fields)
    mock_atlassian_jira.get.assert_not_called()
    mock_atlassian_jira.post.assert_not_called()


@pytest.fixture
def on_behalf_error() -> HTTPError:
    response = Response()
    response.status_code = 403
    response._content = b'{"errorMessages":["Permission to raise denied"]}'
    return HTTPError(response=response)


def test_retry_attaches_files_only_to_created_request(
    mock_atlassian_jira: MagicMock, desk: JiraFetcher, on_behalf_error: HTTPError
) -> None:
    mock_atlassian_jira.post.side_effect = [
        on_behalf_error,
        {"key": "SUP-9"},
        {"id": "11"},
    ]
    mock_atlassian_jira.url = desk.config.url
    upload = mock_atlassian_jira._session.post
    upload.return_value.json.return_value = {
        "temporaryAttachments": [{"temporaryAttachmentId": "temp-1"}]
    }

    result = desk.create_customer_request(
        "4",
        "23",
        {"summary": "Retry"},
        raise_on_behalf_of="sam",
        request_participants=["team"],
        attachments=[{"filename": "note.txt", "base64": "aGk="}],
    )

    assert result.created_mode == "created_as_agent_fallback"
    assert result.request_key == "SUP-9"
    assert "status=403" in result.warnings[0]
    upload.assert_called_once()
    first, retry, attach = mock_atlassian_jira.post.call_args_list
    assert first.kwargs["data"] == {**retry.kwargs["data"], "raiseOnBehalfOf": "sam"}
    assert "raiseOnBehalfOf" not in retry.kwargs["data"]
    assert retry.kwargs["data"]["requestParticipants"] == ["team"]
    assert attach.args == ("rest/servicedeskapi/request/SUP-9/attachment",)
    assert attach.kwargs["data"] == {
        "temporaryAttachmentIds": ["temp-1"],
        "public": True,
    }


def test_failed_retry_keeps_both_api_errors(
    mock_atlassian_jira: MagicMock, desk: JiraFetcher, on_behalf_error: HTTPError
) -> None:
    unavailable = Response()
    unavailable.status_code = 503
    unavailable._content = b"Service\nunavailable"
    mock_atlassian_jira.post.side_effect = [
        on_behalf_error,
        HTTPError(response=unavailable),
    ]

    with pytest.raises(ValueError, match="fallback_failed") as exc:
        desk.create_customer_request("4", "23", {}, raise_on_behalf_of="sam")

    assert "status=403: Permission to raise denied" in str(exc.value)
    assert "status=503: Service unavailable" in str(exc.value)
    assert mock_atlassian_jira.post.call_count == 2


@pytest.mark.parametrize("delegate", [False, True])
def test_malformed_create_response_keeps_error_context(
    mock_atlassian_jira: MagicMock,
    desk: JiraFetcher,
    on_behalf_error: HTTPError,
    *,
    delegate: bool,
) -> None:
    mock_atlassian_jira.post.side_effect = [on_behalf_error, []] if delegate else [[]]

    with pytest.raises(ValueError, match="ServiceDesk request create API") as exc:
        desk.create_customer_request(
            "4",
            "23",
            {"summary": "Request"},
            raise_on_behalf_of="sam" if delegate else None,
        )

    assert isinstance(exc.value.__cause__, TypeError)
    assert ("fallback_failed" in str(exc.value)) is delegate
    assert mock_atlassian_jira.post.call_count == (2 if delegate else 1)
