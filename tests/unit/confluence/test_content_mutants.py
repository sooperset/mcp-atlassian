"""Confluence page, comment and search results across API versions."""

from unittest.mock import MagicMock, patch

import pytest

from mcp_atlassian.confluence import ConfluenceFetcher


@pytest.fixture
def server(confluence_fetcher: ConfluenceFetcher) -> ConfluenceFetcher:
    confluence_fetcher.config.url = "https://docs.example"
    return confluence_fetcher


@pytest.mark.parametrize("inline", [True, False])
def test_comment_conversion_receives_page_space(
    server: ConfluenceFetcher,
    mock_atlassian_confluence: MagicMock,
    mock_preprocessor: MagicMock,
    *,
    inline: bool,
) -> None:
    api = mock_atlassian_confluence
    api.get_page_by_id.return_value = {"space": {"key": "OPS"}}
    response = {
        "id": "16",
        "body": {"view": {"value": "Review"}},
        "extensions": {"location": "inline"},
    }
    if inline:
        api.get_page_comments.return_value = {"results": [response]}
        (comment,) = server.get_inline_comments("7")
    else:
        api.add_comment.return_value = response
        comment = server.add_comment("7", "Review", content_format="storage")
    assert comment and comment.body == "Processed Markdown"
    mock_preprocessor.process_html_content.assert_called_once_with(
        "Review", space_key="OPS", confluence_client=api
    )


def test_bad_search_response_identifies_the_operation(
    server: ConfluenceFetcher, mock_atlassian_confluence: MagicMock
) -> None:
    mock_atlassian_confluence.cql.return_value = {"results": None}
    with pytest.raises(
        ValueError, match="Confluence search returned a malformed response"
    ):
        server.search("type = page")


def test_ancestor_result_never_includes_expanded_body(
    server: ConfluenceFetcher, mock_atlassian_confluence: MagicMock
) -> None:
    mock_atlassian_confluence.get_page_ancestors.return_value = [
        {"id": "7", "body": {"view": {"value": "Parent body"}}}
    ]
    (parent,) = server.get_page_ancestors("16")
    assert parent.id == "7"
    assert not parent.content


def test_equal_positions_are_sorted_by_title(
    server: ConfluenceFetcher, mock_atlassian_confluence: MagicMock
) -> None:
    mock_atlassian_confluence.get_all_pages_from_space_raw.return_value = {
        "results": [{"id": "1", "title": "Zulu"}, {"id": "2", "title": "Alpha"}]
    }
    tree = server.get_space_page_tree("OPS")
    assert [page["title"] for page in tree["pages"]] == ["Alpha", "Zulu"]


def test_page_list_supplies_missing_space_and_preserves_existing_name(
    server: ConfluenceFetcher, mock_atlassian_confluence: MagicMock
) -> None:
    mock_atlassian_confluence.get_all_pages_from_space.return_value = [
        {"id": "7", "space": {"key": "OPS", "name": "Operations"}},
        {"id": "8"},
    ]
    named, unnamed = server.get_space_pages("OPS", convert_to_markdown=False)
    assert named.space and named.space.name == "Operations"
    assert unnamed.space and unnamed.space.key == "OPS"


def test_missing_child_page_list_does_not_discard_folders(
    server: ConfluenceFetcher, mock_atlassian_confluence: MagicMock
) -> None:
    mock_atlassian_confluence.get_page_child_by_type.side_effect = [
        None,
        [{"id": "11", "type": "folder"}],
    ]
    (folder,) = server.get_page_children("7")
    assert folder.id == "11"


def test_child_storage_is_returned_without_markdown_conversion(
    server: ConfluenceFetcher, mock_atlassian_confluence: MagicMock
) -> None:
    body = "<p>Original</p>"
    mock_atlassian_confluence.get_page_child_by_type.return_value = [
        {"id": "8", "body": {"storage": {"value": body}}}
    ]
    (child,) = server.get_page_children(
        "7", expand="body.storage", convert_to_markdown=False, include_folders=False
    )
    assert child.content == body
    assert child.content_format == "storage"


def test_cloud_children_accept_a_single_item_window(
    confluence_fetcher: ConfluenceFetcher,
) -> None:
    with patch("mcp_atlassian.confluence.client.ConfluenceV2Adapter") as adapter:
        children = adapter.return_value.get_page_direct_children
        children.return_value = {"results": [{"id": "8"}, {"id": "9"}]}
        (child,) = confluence_fetcher.get_page_children("7", limit=1)
    assert child.id == "8"
    children.assert_called_once_with(page_id="7", limit=1, cursor=None)
