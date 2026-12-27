"""Confluence attachment filtering on the two REST API versions."""

from unittest.mock import MagicMock

from src.mcp_atlassian.confluence import ConfluenceFetcher


def test_cloud_filters_on_server_and_normalizes_attachment(
    mock_atlassian_confluence: MagicMock,
    confluence_fetcher: ConfluenceFetcher,
) -> None:
    get = mock_atlassian_confluence._session.get
    get.return_value.json.return_value = {
        "results": [
            {
                "id": "att8",
                "title": "notes.txt",
                "mediaType": "text/plain",
                "fileSize": 42,
            }
        ]
    }
    result = confluence_fetcher.get_content_attachments(
        "312", limit=2, filename="notes.txt"
    )
    get.assert_called_once()
    assert get.call_args.args == (
        "https://example.atlassian.net/wiki/api/v2/pages/312/attachments",
    )
    assert get.call_args.kwargs["params"]["filename"] == "notes.txt"
    assert result["total"] == 1
    assert result["attachments"][0]["extensions"] == {
        "fileSize": 42,
        "mediaType": "text/plain",
    }


def test_dc_filters_the_requested_page(
    mock_atlassian_confluence: MagicMock,
    confluence_fetcher: ConfluenceFetcher,
) -> None:
    confluence_fetcher.config.url = "https://wiki.example.org"
    get = mock_atlassian_confluence.get_attachments_from_content
    match = {
        "id": "att8",
        "title": "notes.txt",
        "extensions": {"mediaType": "text/plain"},
    }
    get.return_value = {
        "results": [match, {**match, "id": "att9", "title": "notes.txt.bak"}],
        "size": 2,
    }

    result = confluence_fetcher.get_content_attachments(
        "312", start=4, limit=2, filename="notes.txt"
    )
    get.assert_called_once()
    assert get.call_args.args == ("312",)
    assert get.call_args.kwargs["start"] == 4
    assert get.call_args.kwargs["limit"] == 2
    assert result["attachments"] == [match]
    assert result["total"] == 1
