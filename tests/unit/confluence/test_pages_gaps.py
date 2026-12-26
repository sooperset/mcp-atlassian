"""Child pagination through the public Confluence fetcher."""

from unittest.mock import MagicMock, call

import pytest
from requests import Response
from requests.exceptions import ReadTimeout

from src.mcp_atlassian.confluence import ConfluenceFetcher

PAGES = "https://example.atlassian.net/wiki/api/v2/pages"
CHILDREN = f"{PAGES}/42/direct-children"


def test_cloud_zero_limit_skips_the_request(
    confluence_fetcher: ConfluenceFetcher, mock_atlassian_confluence: MagicMock
) -> None:
    assert confluence_fetcher.get_page_children("42", limit=0) == []
    mock_atlassian_confluence._session.get.assert_not_called()


def test_cloud_offset_counts_only_pages_and_stops_on_repeated_cursor(
    confluence_fetcher: ConfluenceFetcher, mock_atlassian_confluence: MagicMock
) -> None:
    get = mock_atlassian_confluence._session.get
    first = MagicMock()
    first.json.return_value = {
        "results": [{"id": "1", "type": "folder"}, {"id": "2", "type": "page"}],
        "_links": None,
    }
    first.links = {"next": {"url": f"{CHILDREN}?cursor=a%2Bb"}}
    empty = MagicMock()
    empty.json.return_value = {"results": [], "_links": {"next": "?cursor=last"}}
    last = MagicMock()
    last.json.return_value = {
        "results": [None, {"id": "3", "type": "page"}],
        "_links": {"next": "?cursor=last"},
    }
    summary = MagicMock()
    summary.json.return_value = {"results": [{"id": "3", "version": {"number": 8}}]}
    get.side_effect = [first, empty, last, summary]

    pages = confluence_fetcher.get_page_children(
        "42", start=1, limit=2, include_folders=False
    )

    assert [page.id for page in pages] == ["3"]
    assert get.call_args_list == [
        call(CHILDREN, params={"limit": 2}),
        call(CHILDREN, params={"limit": 2, "cursor": "a+b"}),
        call(CHILDREN, params={"limit": 2, "cursor": "last"}),
        call(PAGES, params={"id": ["3"], "limit": 1}),
    ]


@pytest.mark.parametrize(
    "payload",
    [
        {"results": [{"id": "1"}]},
        {"results": [], "_links": None},
        {"results": {}, "_links": {"next": "?cursor=unused"}},
    ],
)
def test_cloud_offset_past_available_children(
    confluence_fetcher: ConfluenceFetcher,
    mock_atlassian_confluence: MagicMock,
    payload: dict,
) -> None:
    get = mock_atlassian_confluence._session.get
    get.return_value.json.return_value = payload
    assert confluence_fetcher.get_page_children("42", start=3, limit=2) == []
    get.assert_called_once_with(CHILDREN, params={"limit": 2})


def test_cloud_body_expansion_preserves_folders_without_fetching_their_content(
    confluence_fetcher: ConfluenceFetcher, mock_atlassian_confluence: MagicMock
) -> None:
    get = mock_atlassian_confluence._session.get
    get.return_value.json.side_effect = [
        {"results": [{"id": "1", "type": "folder"}, {"id": "2", "type": "page"}]},
        {"id": "2", "title": "Guide", "body": {"storage": {"value": "<p>Hi</p>"}}},
    ]

    children = confluence_fetcher.get_page_children(
        "42", limit=2, expand="body.storage", convert_to_markdown=False
    )

    assert [(item.id, item.type, item.content) for item in children] == [
        ("1", "folder", ""),
        ("2", "page", "<p>Hi</p>"),
    ]
    assert get.call_args_list == [
        call(CHILDREN, params={"limit": 2}),
        call(f"{PAGES}/2", params={"body-format": "storage"}),
    ]


def test_cloud_next_request_failure_does_not_return_a_partial_page(
    confluence_fetcher: ConfluenceFetcher, mock_atlassian_confluence: MagicMock
) -> None:
    first = MagicMock()
    first.json.return_value = {
        "results": [{"id": "1"}],
        "_links": {"next": "?cursor=last"},
    }
    failure = Response()
    failure.status_code = 503
    get = mock_atlassian_confluence._session.get
    get.side_effect = [first, failure]

    with pytest.raises(ValueError, match="direct children for page '42': 503"):
        confluence_fetcher.get_page_children("42", limit=2)
    assert get.call_args_list[-1] == call(
        CHILDREN, params={"limit": 2, "cursor": "last"}
    )


def test_cloud_timeout_identifies_parent(
    confluence_fetcher: ConfluenceFetcher, mock_atlassian_confluence: MagicMock
) -> None:
    timeout = ReadTimeout("read timed out")
    mock_atlassian_confluence._session.get.side_effect = timeout
    with pytest.raises(
        ValueError, match="direct children for page '42': read timed out"
    ) as err:
        confluence_fetcher.get_page_children("42")
    assert err.value.__cause__ is timeout


def test_dc_unwrapped_children_use_expandable_space_for_conversion(
    confluence_fetcher: ConfluenceFetcher,
    mock_atlassian_confluence: MagicMock,
    mock_preprocessor: MagicMock,
) -> None:
    confluence_fetcher.config.url = "https://example.org/confluence"
    get = mock_atlassian_confluence.get_page_child_by_type
    get.return_value = [
        {
            "id": "1",
            "_expandable": {"space": "/rest/api/space/OPS"},
            "body": {"storage": {"value": "<p>Notes</p>"}},
        }
    ]
    children = confluence_fetcher.get_page_children(
        "42", limit=2, expand="body.storage", include_folders=False
    )

    assert [(child.id, child.content) for child in children] == [
        ("1", "Processed Markdown"),
    ]
    mock_preprocessor.process_html_content.assert_called_once_with(
        "<p>Notes</p>",
        space_key="OPS",
        confluence_client=mock_atlassian_confluence,
        content_id="1",
    )
    get.assert_called_once_with(
        page_id="42", type="page", start=0, limit=2, expand="body.storage"
    )
