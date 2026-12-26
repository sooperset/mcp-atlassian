"""API response conversions and the data returned to tool callers."""

from datetime import date
from typing import Any

import pytest

from mcp_atlassian.models.base import ApiModel
from mcp_atlassian.models.confluence.page import ConfluencePage
from mcp_atlassian.models.confluence.search import ConfluenceSearchResult
from mcp_atlassian.models.confluence.user_search import ConfluenceUserSearchResult
from mcp_atlassian.models.jira.adf import (
    _inline_matches,
    _InlineScanner,
    markdown_to_adf,
)
from mcp_atlassian.models.jira.common import (
    JiraAttachment,
    JiraIssueType,
    JiraPriority,
    JiraResolution,
    JiraStatus,
)
from mcp_atlassian.models.jira.issue import JiraIssue
from mcp_atlassian.models.jira.link import JiraIssueLink
from mcp_atlassian.models.jira.project import JiraProject
from mcp_atlassian.models.jira.queue import (
    JiraQueue,
    JiraQueueIssuesResult,
    JiraServiceDesk,
    JiraServiceDeskQueuesResult,
)
from mcp_atlassian.models.jira.request import (
    JiraRequestType,
    JiraRequestTypeFieldsResult,
    JiraRequestTypesResult,
)
from mcp_atlassian.models.jira.search import JiraSearchResult
from mcp_atlassian.models.jira.worklog import JiraWorklog


def test_missing_parser_names_the_method_to_implement() -> None:
    with pytest.raises(NotImplementedError, match=r"implement from_api_response$"):
        ApiModel.from_api_response({})


def test_default_output_serializes_dates_as_json_strings() -> None:
    class Release(ApiModel):
        released: date

    release = Release(released=date(2025, 3, 2))
    assert release.to_simplified_dict() == {"released": "2025-03-02"}


@pytest.mark.parametrize(
    "model", [JiraProject, JiraIssueLink, JiraPriority, JiraIssueType, JiraStatus]
)
def test_numeric_ids_are_normalized_to_strings(
    model: type[
        JiraProject | JiraIssueLink | JiraPriority | JiraIssueType | JiraStatus
    ],
) -> None:
    assert model.from_api_response({"id": 731}).id == "731"


def test_attachment_keeps_download_url_and_byte_count() -> None:
    url = "https://jira.example/download/8"
    attachment = JiraAttachment.from_api_response(
        {"filename": "notes.txt", "content": url, "size": "934"}
    )
    assert attachment.to_simplified_dict() == {
        "filename": "notes.txt",
        "url": url,
        "size": 934,
    }


def test_resolution_keeps_its_identifier() -> None:
    resolution = JiraResolution.from_api_response({"id": 34, "name": "Fixed"})
    assert resolution.to_simplified_dict() == {"id": "34", "name": "Fixed"}


@pytest.mark.parametrize("fields", [{"id": "8"}, {"id": "8", "timeSpentSeconds": None}])
def test_absent_worklog_duration_adds_no_seconds(fields: dict[str, Any]) -> None:
    worklog = JiraWorklog.from_api_response(fields)
    assert worklog.to_simplified_dict()["time_spent_seconds"] == 0


@pytest.mark.parametrize(
    "model",
    [
        JiraServiceDesk,
        JiraServiceDeskQueuesResult,
        JiraRequestType,
        JiraRequestTypeFieldsResult,
    ],
)
def test_non_object_service_desk_payload_returns_defaults(
    model: type[ApiModel],
) -> None:
    payload: Any = ["unexpected"]
    assert model.from_api_response(payload) == model()


@pytest.mark.parametrize("model", [JiraServiceDeskQueuesResult, JiraRequestTypesResult])
def test_missing_pagination_uses_page_length_and_default_limit(
    model: type[JiraServiceDeskQueuesResult | JiraRequestTypesResult],
) -> None:
    result = model.from_api_response({"values": [{"id": "7"}]}).to_simplified_dict()
    assert (result["start"], result["limit"], result["size"]) == (0, 50, 1)


def test_queue_issue_page_keeps_offset_and_nested_queue_id() -> None:
    page = JiraQueueIssuesResult.from_api_response(
        {"start": 15, "values": [{"key": "ABC-19"}]},
        queue=JiraQueue(id="8", name="Open"),
    ).to_simplified_dict()
    assert page["start"] == 15
    assert page["queue"] == {"id": "8", "name": "Open"}


def test_jira_search_display_names_keep_full_result_count() -> None:
    search = JiraSearchResult.model_validate({"total": 81, "start_at": 20})
    assert search.to_display_name_dict()["total"] == 81


def test_browse_url_preserves_context_path_ending_in_underscore() -> None:
    issue = JiraIssue.from_api_response(
        {"key": "ABC-8"}, base_url="https://example.org/jira_/"
    )
    expected = "https://example.org/jira_/browse/ABC-8"
    assert issue.to_simplified_dict()["browse_url"] == expected


def test_missing_rendered_comment_body_does_not_hide_other_comments() -> None:
    issue = JiraIssue.from_api_response(
        {
            "renderedFields": {
                "comment": {"comments": [{"id": 1}, {"id": 2, "body": "<p>OK</p>"}]}
            }
        }
    )
    assert issue.rendered_fields["comment"] == [{"id": "2", "body": "<p>OK</p>"}]


def test_dropping_a_parent_link_also_removes_its_epic_name() -> None:
    issue = JiraIssue.from_api_response(
        {
            "key": "ABC-2",
            "fields": {"customfield_701": "OTHER-8", "customfield_702": "Launch"},
            "names": {"customfield_701": "Parent Link", "customfield_702": "Epic Name"},
        },
        allowed_projects={"ABC"},
    )
    assert issue.custom_fields == {}


def test_empty_markdown_has_an_explicit_empty_paragraph() -> None:
    assert markdown_to_adf("")["content"] == [{"type": "paragraph", "content": []}]


def test_emphasis_does_not_span_line_breaks() -> None:
    assert list(_inline_matches("**line one\nline two**")) == []


def test_missing_delimiter_reports_the_documented_sentinel() -> None:
    scanner = _InlineScanner("early * and unclosed text")
    assert scanner._next("*", 0) == 6
    assert scanner._next("*", 7) == -1


def test_empty_inline_code_delimiters_stay_literal() -> None:
    text = "Empty `` here"
    paragraph = markdown_to_adf(text)["content"][0]
    assert paragraph["content"] == [{"type": "text", "text": text}]


def test_confluence_page_without_body_omits_content() -> None:
    page = ConfluencePage.from_api_response(
        {"id": "42", "body": {"view": {"value": "<p>Text</p>"}}}, include_body=False
    )
    assert "content" not in page.to_simplified_dict()


def test_space_search_prefers_the_returned_url_over_the_generated_url() -> None:
    result = ConfluenceSearchResult.from_api_response(
        {"results": [{"space": {"key": "DOCS"}, "url": "/teams/docs"}]},
        base_url="https://wiki.example",
    )
    assert result.results[0].url == "https://wiki.example/teams/docs"


def test_validated_confluence_search_retains_the_page_count() -> None:
    search = ConfluenceSearchResult.model_validate({"total_size": 7, "results": [{}]})
    assert search.total_size == 7


def test_user_search_includes_relevance_score() -> None:
    result = ConfluenceUserSearchResult.from_api_response({"score": 0.625})
    assert result.to_simplified_dict()["score"] == 0.625
