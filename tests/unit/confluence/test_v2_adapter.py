"""Unit tests for ConfluenceV2Adapter class."""

from unittest.mock import MagicMock, Mock, call, patch

import pytest
import requests
from requests.exceptions import HTTPError

from mcp_atlassian.confluence.v2_adapter import ConfluenceV2Adapter


class TestConfluenceV2Adapter:
    """Test cases for ConfluenceV2Adapter."""

    @pytest.fixture
    def mock_session(self):
        """Create a mock session."""
        return MagicMock(spec=requests.Session)

    @pytest.fixture
    def v2_adapter(self, mock_session):
        """Create a ConfluenceV2Adapter instance."""
        return ConfluenceV2Adapter(
            session=mock_session, base_url="https://example.atlassian.net/wiki"
        )

    def test_get_page_success(self, v2_adapter, mock_session):
        """Test successful page retrieval."""
        # Mock the v2 API response
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "id": "123456",
            "status": "current",
            "title": "Test Page",
            "spaceId": "789",
            "authorId": "creator-account-id",
            "createdAt": "2024-01-01T09:00:00.000Z",
            "version": {
                "number": 5,
                "createdAt": "2024-01-02T10:00:00.000Z",
                "authorId": "updater-account-id",
                "message": "Updated page content",
            },
            "body": {
                "storage": {"value": "<p>Test content</p>", "representation": "storage"}
            },
            "_links": {"webui": "/pages/viewpage.action?pageId=123456"},
        }
        mock_session.get.return_value = mock_response

        # Mock space key lookup
        space_response = Mock()
        space_response.status_code = 200
        space_response.json.return_value = {"key": "TEST"}
        mock_session.get.side_effect = [mock_response, space_response]

        # Call the method
        result = v2_adapter.get_page("123456")

        # Verify the API call
        assert mock_session.get.call_count == 2
        mock_session.get.assert_any_call(
            "https://example.atlassian.net/wiki/api/v2/pages/123456",
            params={"body-format": "storage"},
        )

        # Verify the response format
        assert result["id"] == "123456"
        assert result["type"] == "page"
        assert result["title"] == "Test Page"
        assert result["space"]["key"] == "TEST"
        assert result["space"]["id"] == "789"
        assert result["version"]["number"] == 5
        assert result["version"]["when"] == "2024-01-02T10:00:00.000Z"
        assert result["version"]["by"]["accountId"] == "updater-account-id"
        assert result["history"]["createdDate"] == "2024-01-01T09:00:00.000Z"
        assert result["history"]["createdBy"]["accountId"] == "creator-account-id"
        assert result["history"]["lastUpdated"]["when"] == "2024-01-02T10:00:00.000Z"
        assert result["body"]["storage"]["value"] == "<p>Test content</p>"
        assert result["body"]["storage"]["representation"] == "storage"

    def test_get_page_not_found(self, v2_adapter, mock_session):
        """Test page retrieval when page doesn't exist."""
        # Mock a 404 response
        mock_response = Mock()
        mock_response.status_code = 404
        mock_response.text = "Page not found"
        mock_response.raise_for_status.side_effect = HTTPError(response=mock_response)
        mock_session.get.return_value = mock_response

        # Call the method and expect an exception
        with pytest.raises(ValueError, match="Failed to get page '999999'"):
            v2_adapter.get_page("999999")

    def test_get_page_with_minimal_response(self, v2_adapter, mock_session):
        """Test page retrieval with minimal v2 response."""
        # Mock the v2 API response without optional fields
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "id": "123456",
            "status": "current",
            "title": "Minimal Page",
        }
        mock_session.get.return_value = mock_response

        # Call the method
        result = v2_adapter.get_page("123456")

        # Verify the response handles missing fields gracefully
        assert result["id"] == "123456"
        assert result["type"] == "page"
        assert result["title"] == "Minimal Page"
        assert result["space"]["key"] == "unknown"  # Fallback when no spaceId
        assert result["version"]["number"] == 1  # Default version

    def test_get_page_network_error(self, v2_adapter, mock_session):
        """Test page retrieval with network error."""
        # Mock a network error
        mock_session.get.side_effect = requests.RequestException("Network error")

        # Call the method and expect an exception
        with pytest.raises(ValueError, match="Failed to get page '123456'"):
            v2_adapter.get_page("123456")

    def test_create_page_with_live_subtype(self, v2_adapter, mock_session):
        """Test creating a Live Doc page passes subtype to the v2 API."""
        space_response = Mock()
        space_response.json.return_value = {
            "results": [{"id": "space-123", "key": "TEAM"}]
        }
        create_response = Mock()
        create_response.json.return_value = {
            "id": "page-123",
            "status": "current",
            "title": "Live Agenda",
            "spaceId": "space-123",
            "subtype": "live",
            "version": {"number": 1},
        }
        mock_session.get.return_value = space_response
        mock_session.post.return_value = create_response

        result = v2_adapter.create_page(
            space_key="TEAM",
            title="Live Agenda",
            body="<p>Agenda</p>",
            parent_id="parent-123",
            subtype="live",
        )

        mock_session.post.assert_called_once_with(
            "https://example.atlassian.net/wiki/api/v2/pages",
            json={
                "spaceId": "space-123",
                "status": "current",
                "title": "Live Agenda",
                "body": {
                    "representation": "storage",
                    "value": "<p>Agenda</p>",
                },
                "parentId": "parent-123",
                "subtype": "live",
            },
        )
        assert result["id"] == "page-123"
        assert result["subtype"] == "live"

    def test_get_page_with_expand_parameter(self, v2_adapter, mock_session):
        """Test that expand parameter is accepted but not used."""
        # Mock the v2 API response
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "id": "123456",
            "status": "current",
            "title": "Test Page",
        }
        mock_session.get.return_value = mock_response

        # Call with expand parameter
        result = v2_adapter.get_page("123456", expand="body.storage,version")

        # Verify the API call doesn't include expand in params
        mock_session.get.assert_called_once_with(
            "https://example.atlassian.net/wiki/api/v2/pages/123456",
            params={"body-format": "storage"},
        )

        # Verify we still get a result
        assert result["id"] == "123456"

    def test_get_page_direct_children_resolves_space_key(
        self, v2_adapter, mock_session
    ):
        """Test v2 direct children are normalized with space metadata."""
        children_response = Mock()
        children_response.status_code = 200
        children_response.json.return_value = {
            "results": [
                {
                    "id": "123456",
                    "status": "current",
                    "title": "Child Page",
                    "type": "page",
                    "spaceId": "789",
                }
            ]
        }

        space_response = Mock()
        space_response.status_code = 200
        space_response.json.return_value = {"key": "TEST", "name": "Test Space"}

        mock_session.get.side_effect = [children_response, space_response]

        result = v2_adapter.get_page_direct_children("999")

        assert result["results"][0]["space"] == {
            "id": "789",
            "key": "TEST",
            "name": "Test Space",
        }
        assert mock_session.get.call_count == 2

    def test_get_page_direct_children_handles_repeated_space_ids(
        self, v2_adapter, mock_session
    ):
        """Test v2 direct children resolve each space ID once."""
        children_response = Mock()
        children_response.status_code = 200
        children_response.json.return_value = {
            "results": [
                {"id": "1", "title": "A", "type": "page", "spaceId": "789"},
                {"id": "2", "title": "B", "type": "folder", "spaceId": "789"},
            ]
        }

        space_response = Mock()
        space_response.status_code = 200
        space_response.json.return_value = {"key": "TEST", "name": "Test Space"}

        mock_session.get.side_effect = [children_response, space_response]

        result = v2_adapter.get_page_direct_children("999")

        assert result["results"][0]["space"]["key"] == "TEST"
        assert result["results"][1]["space"]["key"] == "TEST"
        assert result["results"][0]["space"]["name"] == "Test Space"
        assert mock_session.get.call_count == 2

    def test_get_page_direct_children_handles_numeric_space_id(
        self, v2_adapter, mock_session
    ):
        """Test numeric space IDs are normalized before lookup."""
        children_response = Mock()
        children_response.status_code = 200
        children_response.json.return_value = {
            "results": [
                {
                    "id": "123456",
                    "status": "current",
                    "title": "Child Page",
                    "type": "page",
                    "spaceId": 789,
                }
            ]
        }

        space_response = Mock()
        space_response.status_code = 200
        space_response.json.return_value = {"key": "TEST", "name": "Test Space"}

        mock_session.get.side_effect = [children_response, space_response]

        result = v2_adapter.get_page_direct_children("999")

        assert result["results"][0]["space"] == {
            "id": "789",
            "key": "TEST",
            "name": "Test Space",
        }
        assert mock_session.get.call_args_list[1][0][0].endswith("/api/v2/spaces/789")

    def test_get_page_direct_children_preserves_next_link_header(
        self, v2_adapter, mock_session
    ):
        """Test v2 pagination can use the response Link header."""
        children_response = Mock()
        children_response.status_code = 200
        children_response.links = {
            "next": {
                "url": (
                    "https://example.atlassian.net/wiki/api/v2/pages/999/"
                    "direct-children?cursor=next-token"
                )
            }
        }
        children_response.json.return_value = {
            "results": [{"id": "123456", "status": "current", "title": "Child Page"}]
        }

        mock_session.get.return_value = children_response

        result = v2_adapter.get_page_direct_children("999")

        assert result["_links"]["next"].endswith("cursor=next-token")

    @pytest.mark.parametrize(
        "method,call_kwargs,expected_path",
        [
            (
                "get_page_views",
                {"page_id": "123"},
                "/rest/api/analytics/content/123/views",
            ),
            (
                "get_page_attachments",
                {"page_id": "123"},
                "/api/v2/pages/123/attachments",
            ),
            (
                "get_attachment_by_id",
                {"attachment_id": "att-1"},
                "/api/v2/attachments/att-1",
            ),
            (
                "delete_attachment",
                {"attachment_id": "att-1"},
                "/api/v2/attachments/att-1",
            ),
        ],
        ids=["analytics", "page_attachments", "get_attachment", "delete_attachment"],
    )
    def test_no_double_wiki_prefix(
        self, v2_adapter, mock_session, method, call_kwargs, expected_path
    ):
        """Regression: URLs must not duplicate /wiki (issue #962)."""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"count": 0, "results": []}
        mock_session.get.return_value = mock_response
        mock_session.delete.return_value = mock_response

        getattr(v2_adapter, method)(**call_kwargs)

        # Grab the URL from whichever HTTP method was called
        if method == "delete_attachment":
            url = mock_session.delete.call_args[0][0]
        else:
            url = mock_session.get.call_args[0][0]

        assert "/wiki/wiki/" not in url, f"Double /wiki in URL: {url}"
        assert url.endswith(expected_path), f"Expected {expected_path}, got {url}"


class TestConfluenceV2AdapterComments:
    """Tests for v2 adapter comment operations."""

    @pytest.fixture
    def mock_session(self):
        """Create a mock session."""
        return MagicMock(spec=requests.Session)

    @pytest.fixture
    def v2_adapter(self, mock_session):
        """Create a ConfluenceV2Adapter instance."""
        return ConfluenceV2Adapter(
            session=mock_session, base_url="https://example.atlassian.net/wiki"
        )

    def test_get_inline_comments_includes_nested_replies(
        self, v2_adapter, mock_session
    ):
        """Cloud inline reads traverse descendants without duplicating cycles."""

        def comment(comment_id: str) -> dict:
            return {
                "id": comment_id,
                "status": "current",
                "body": {
                    "storage": {
                        "value": f"<p>{comment_id}</p>",
                        "representation": "storage",
                    }
                },
                "version": {"number": 1},
                "_links": {},
            }

        root_response = Mock()
        root_response.json.return_value = {"results": [comment("root")]}
        child_response = Mock()
        child_response.json.return_value = {"results": [comment("child")]}
        grandchild_response = Mock()
        grandchild_response.json.return_value = {"results": [comment("grandchild")]}
        cycle_response = Mock()
        cycle_response.json.return_value = {"results": [comment("root")]}
        mock_session.get.side_effect = [
            root_response,
            child_response,
            grandchild_response,
            cycle_response,
        ]

        result = v2_adapter.get_inline_comments("page-1")

        assert [item["id"] for item in result] == ["root", "child", "grandchild"]
        assert result[1]["parentCommentId"] == "root"
        assert result[2]["parentCommentId"] == "child"
        assert mock_session.get.call_args_list == [
            call(
                "https://example.atlassian.net/wiki/api/v2/pages/page-1/inline-comments",
                params={"body-format": "storage"},
            ),
            call(
                "https://example.atlassian.net/wiki/api/v2/inline-comments/root/children",
                params={"body-format": "storage"},
            ),
            call(
                "https://example.atlassian.net/wiki/api/v2/inline-comments/child/children",
                params={"body-format": "storage"},
            ),
            call(
                "https://example.atlassian.net/wiki/api/v2/inline-comments/"
                "grandchild/children",
                params={"body-format": "storage"},
            ),
        ]

    def test_get_inline_comments_paginates_roots_and_replies(
        self, v2_adapter, mock_session
    ):
        """Cloud root and child collections follow both next-link shapes."""

        def response(results: list[dict], next_url: str | None = None) -> Mock:
            item = Mock()
            item.links = {}
            item.json.return_value = {
                "results": results,
                "_links": {"next": next_url} if next_url else {},
            }
            return item

        def get(url: str, params: dict) -> Mock:
            cursor = params.get("cursor")
            if url.endswith("/pages/page-1/inline-comments"):
                if cursor == "root-next":
                    return response([{"id": "root-2"}])
                return response(
                    [{"id": "root-1"}],
                    "/wiki/api/v2/pages/page-1/inline-comments?cursor=root-next",
                )
            if url.endswith("/inline-comments/root-1/children"):
                if cursor == "child-next":
                    return response([{"id": "child-2"}])
                item = response([{"id": "child-1"}])
                item.links = {
                    "next": {
                        "url": (
                            "https://example.atlassian.net/wiki/api/v2/"
                            "inline-comments/root-1/children?cursor=child-next"
                        )
                    }
                }
                return item
            return response([])

        mock_session.get.side_effect = get

        result = v2_adapter.get_inline_comments("page-1", status="resolved")

        assert [item["id"] for item in result] == [
            "root-1",
            "root-2",
            "child-1",
            "child-2",
        ]
        assert result[2]["parentCommentId"] == "root-1"
        assert result[3]["parentCommentId"] == "root-1"
        assert (
            call(
                "https://example.atlassian.net/wiki/api/v2/pages/page-1/inline-comments",
                params={
                    "body-format": "storage",
                    "status": "resolved",
                    "cursor": "root-next",
                },
            )
            in mock_session.get.call_args_list
        )
        assert (
            call(
                "https://example.atlassian.net/wiki/api/v2/inline-comments/"
                "root-1/children",
                params={"body-format": "storage", "cursor": "child-next"},
            )
            in mock_session.get.call_args_list
        )

    def test_get_inline_comments_fails_when_child_read_fails(
        self, v2_adapter, mock_session
    ):
        """A failed child request does not return a misleading partial tree."""
        root_response = Mock()
        root_response.json.return_value = {"results": [{"id": "root"}]}
        error_response = Mock(status_code=500, text="server error")
        error_response.raise_for_status.side_effect = HTTPError(response=error_response)
        mock_session.get.side_effect = [root_response, error_response]

        with pytest.raises(ValueError, match="Failed to get inline comments"):
            v2_adapter.get_inline_comments("page-1")

    def test_create_footer_comment_both_params_raises(self, v2_adapter):
        """T11a: Passing both page_id and parent_comment_id raises ValueError."""
        with pytest.raises(ValueError, match="mutually exclusive"):
            v2_adapter.create_footer_comment(
                page_id="12345",
                parent_comment_id="67890",
                body="<p>Test</p>",
            )

    def test_get_inline_comments_preserves_review_metadata(
        self, v2_adapter, mock_session
    ):
        """Cloud v2 anchor, resolution, and thread fields survive conversion."""
        root_response = Mock()
        root_response.json.return_value = {
            "results": [
                {
                    "id": "comment-1",
                    "status": "current",
                    "properties": {
                        "inlineMarkerRef": "marker-ref-123",
                        "inlineOriginalSelection": "selected text",
                    },
                    "resolutionStatus": "open",
                    "body": {
                        "storage": {
                            "value": "<p>Review comment</p>",
                            "representation": "storage",
                        }
                    },
                    "version": {"createdAt": "2024-01-03T10:00:00.000Z"},
                }
            ]
        }
        child_response = Mock()
        child_response.json.return_value = {
            "results": [
                {
                    "id": "comment-2",
                    "status": "current",
                    "parentCommentId": "comment-1",
                    "body": {"storage": {"value": "<p>Reply</p>"}},
                }
            ]
        }
        empty_response = Mock()
        empty_response.json.return_value = {"results": []}
        mock_session.get.side_effect = [
            root_response,
            child_response,
            empty_response,
        ]

        result = v2_adapter.get_inline_comments("12345")

        assert [comment["id"] for comment in result] == ["comment-1", "comment-2"]
        assert result[0]["properties"]["inlineMarkerRef"] == "marker-ref-123"
        assert result[0]["resolutionStatus"] == "open"
        assert result[1]["parentCommentId"] == "comment-1"

    def test_create_footer_comment_neither_param_raises(self, v2_adapter):
        """T11b: Passing neither page_id nor parent_comment_id raises ValueError."""
        with pytest.raises(ValueError, match="Either"):
            v2_adapter.create_footer_comment(body="<p>Test</p>")

    def test_create_footer_comment_reply(self, v2_adapter, mock_session):
        """T12: Create reply with parentCommentId sends correct POST payload."""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "id": "222333444",
            "status": "current",
            "title": "Re: Comment",
            "parentCommentId": "456789123",
            "pageId": "12345",
            "body": {
                "storage": {
                    "value": "<p>Reply content</p>",
                    "representation": "storage",
                },
            },
            "version": {"number": 1},
            "_links": {},
        }
        mock_session.post.return_value = mock_response

        result = v2_adapter.create_footer_comment(
            parent_comment_id="456789123",
            body="<p>Reply content</p>",
        )

        # Verify POST was called with correct URL and payload
        mock_session.post.assert_called_once()
        call_args = mock_session.post.call_args
        assert call_args[0][0] == (
            "https://example.atlassian.net/wiki/api/v2/footer-comments"
        )
        payload = call_args[1]["json"]
        assert payload["parentCommentId"] == "456789123"
        assert "pageId" not in payload

        # Verify the result is in v1-compatible format with body.view
        assert result["id"] == "222333444"
        assert result["body"]["view"]["value"] == "<p>Reply content</p>"
        assert result["extensions"]["location"] == "footer"
        mock_session.get.assert_not_called()

    def test_create_footer_comment_refreshes_missing_body(
        self, v2_adapter, mock_session
    ):
        """A create response without body content is refreshed once."""
        create_response = Mock()
        create_response.json.return_value = {
            "id": "222333444",
            "status": "current",
            "title": "Re: Comment",
            "parentCommentId": "456789123",
            "version": {"number": 1},
            "_links": {},
        }
        refresh_response = Mock()
        refresh_response.json.return_value = {
            "id": "222333444",
            "status": "current",
            "title": "Re: Comment",
            "parentCommentId": "456789123",
            "body": {
                "storage": {
                    "value": "<p>Refreshed reply</p>",
                    "representation": "storage",
                },
            },
            "version": {"number": 1},
            "_links": {},
        }
        mock_session.post.return_value = create_response
        mock_session.get.return_value = refresh_response

        result = v2_adapter.create_footer_comment(
            parent_comment_id="456789123",
            body="<p>Reply content</p>",
        )

        mock_session.get.assert_called_once_with(
            "https://example.atlassian.net/wiki/api/v2/footer-comments/222333444",
            params={"body-format": "storage"},
        )
        assert result["body"]["view"]["value"] == "<p>Refreshed reply</p>"

    def test_create_footer_comment_keeps_create_response_when_refresh_fails(
        self, v2_adapter, mock_session
    ):
        """A refresh failure doesn't discard a successful create response."""
        create_response = Mock()
        create_response.json.return_value = {
            "id": "222333444",
            "status": "current",
            "title": "Re: Comment",
            "parentCommentId": "456789123",
            "version": {"number": 1},
            "_links": {},
        }
        mock_session.post.return_value = create_response
        mock_session.get.side_effect = requests.RequestException("refresh failed")

        result = v2_adapter.create_footer_comment(
            parent_comment_id="456789123",
            body="<p>Reply content</p>",
        )

        assert result["id"] == "222333444"
        assert result["body"]["view"]["value"] == ""
        mock_session.get.assert_called_once()

    def test_create_footer_comment_top_level(self, v2_adapter, mock_session):
        """Create top-level comment with pageId sends correct payload."""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "id": "333444555",
            "status": "current",
            "title": "New Comment",
            "pageId": "12345",
            "body": {
                "storage": {
                    "value": "<p>Top-level comment</p>",
                    "representation": "storage",
                },
            },
            "version": {"number": 1},
            "_links": {},
        }
        mock_session.post.return_value = mock_response

        result = v2_adapter.create_footer_comment(
            page_id="12345",
            body="<p>Top-level comment</p>",
        )

        # Verify payload
        call_args = mock_session.post.call_args
        payload = call_args[1]["json"]
        assert payload["pageId"] == "12345"
        assert "parentCommentId" not in payload
        assert result["id"] == "333444555"


class TestConfluenceV2AdapterPageByVersion:
    """Tests for ConfluenceV2Adapter.get_page_by_version.

    The versions listing carries a ``number`` but no id, and ``/versions/{n}``
    returns metadata without a body, so the page is fetched at the version
    with ``GET /pages/{id}?version={n}``.
    """

    @pytest.fixture
    def mock_session(self):
        """Create a mock session."""
        return MagicMock(spec=requests.Session)

    @pytest.fixture
    def v2_adapter(self, mock_session):
        """Create a ConfluenceV2Adapter instance."""
        return ConfluenceV2Adapter(
            session=mock_session, base_url="https://example.atlassian.net/wiki"
        )

    @staticmethod
    def _response(payload):
        response = Mock()
        response.status_code = 200
        response.json.return_value = payload
        return response

    def test_fetches_page_at_version(self, v2_adapter, mock_session):
        """One page fetch with the version parameter, body included."""
        mock_session.get.side_effect = [
            self._response(
                {
                    "id": "1310359554",
                    "status": "current",
                    "title": "Scratch",
                    "spaceId": "120193605",
                    "authorId": "author-1",
                    "createdAt": "2026-10-20T20:25:55.662Z",
                    "version": {
                        "number": 1,
                        "message": "",
                        "createdAt": "2026-10-20T20:25:55.662Z",
                        "authorId": "author-1",
                    },
                    "body": {
                        "storage": {
                            "value": "<p>Version one of the body.</p>",
                            "representation": "storage",
                        }
                    },
                }
            ),
            self._response({"id": "120193605", "key": "~me", "name": "Me"}),
        ]

        result = v2_adapter.get_page_by_version("1310359554", 1)

        assert mock_session.get.call_args_list[0] == call(
            "https://example.atlassian.net/wiki/api/v2/pages/1310359554",
            params={"body-format": "storage", "version": 1},
        )
        assert result["id"] == "1310359554"
        assert result["version"]["number"] == 1
        assert result["body"]["storage"]["value"] == "<p>Version one of the body.</p>"
        assert result["space"] == {"key": "~me", "id": "120193605"}

    def test_version_mismatch_is_not_found(self, v2_adapter, mock_session):
        """A response for another version number is reported as not found."""
        mock_session.get.return_value = self._response(
            {
                "id": "1",
                "title": "Scratch",
                "spaceId": "120193605",
                "version": {"number": 2},
                "body": {"storage": {"value": ""}},
            }
        )

        with pytest.raises(ValueError, match="Version 1 not found for page '1'"):
            v2_adapter.get_page_by_version("1", 1)

    def test_http_error_is_reported(self, v2_adapter, mock_session):
        """An HTTP error becomes a ValueError naming the page and version."""
        response = Mock()
        response.status_code = 404
        response.text = "Not found"
        response.raise_for_status.side_effect = HTTPError(response=response)
        mock_session.get.return_value = response

        with pytest.raises(ValueError, match="Failed to get page '1' version 7"):
            v2_adapter.get_page_by_version("1", 7)


class TestConfluenceV2AdapterSpacePagesForTree:
    """Tests for ConfluenceV2Adapter.get_space_pages_for_tree."""

    @pytest.fixture
    def mock_session(self):
        """Create a mock session."""
        return MagicMock(spec=requests.Session)

    @pytest.fixture
    def v2_adapter(self, mock_session):
        """Create a ConfluenceV2Adapter instance."""
        return ConfluenceV2Adapter(
            session=mock_session, base_url="https://example.atlassian.net/wiki"
        )

    @staticmethod
    def _response(payload):
        response = Mock()
        response.status_code = 200
        response.links = {}
        response.json.return_value = payload
        return response

    def test_reads_pages_across_cursors(self, v2_adapter, mock_session):
        """The space id is resolved, then every cursor page is read."""
        mock_session.get.side_effect = [
            self._response({"results": [{"id": "120193605", "key": "FDE"}]}),
            self._response(
                {
                    "results": [
                        {"id": 1, "title": "Root", "parentId": None, "position": 2},
                        {"id": 2, "title": "Child", "parentId": 1, "position": 1},
                    ],
                    "_links": {"next": "/wiki/api/v2/spaces/120193605/pages?cursor=c2"},
                }
            ),
            self._response(
                {
                    "results": [
                        {"id": 3, "title": "", "parentId": 2, "position": None}
                    ],
                    "_links": {},
                }
            ),
        ]

        result = v2_adapter.get_space_pages_for_tree("FDE", limit=10)

        assert mock_session.get.call_args_list[0] == call(
            "https://example.atlassian.net/wiki/api/v2/spaces", params={"keys": "FDE"}
        )
        assert mock_session.get.call_args_list[1] == call(
            "https://example.atlassian.net/wiki/api/v2/spaces/120193605/pages",
            params={"status": "current", "limit": 10},
        )
        assert mock_session.get.call_args_list[2] == call(
            "https://example.atlassian.net/wiki/api/v2/spaces/120193605/pages",
            params={"status": "current", "limit": 8, "cursor": "c2"},
        )
        assert result["has_more"] is False
        assert result["pages"] == [
            {"id": "1", "title": "Root", "parent_id": None, "position": 2},
            {"id": "2", "title": "Child", "parent_id": "1", "position": 1},
            {"id": "3", "title": "Untitled", "parent_id": "2", "position": None},
        ]

    def test_stops_at_limit_and_reports_more(self, v2_adapter, mock_session):
        """Reaching the limit with a cursor left sets has_more."""
        mock_session.get.side_effect = [
            self._response({"results": [{"id": "120193605", "key": "FDE"}]}),
            self._response(
                {
                    "results": [
                        {"id": 1, "title": "A", "parentId": None, "position": 0},
                        {"id": 2, "title": "B", "parentId": None, "position": 1},
                    ],
                    "_links": {"next": "/wiki/api/v2/spaces/120193605/pages?cursor=c2"},
                }
            ),
        ]

        result = v2_adapter.get_space_pages_for_tree("FDE", limit=2)

        assert mock_session.get.call_count == 2
        assert result["has_more"] is True
        assert [p["id"] for p in result["pages"]] == ["1", "2"]

    def test_unknown_space_is_an_error(self, v2_adapter, mock_session):
        """A space key that resolves to nothing raises ValueError."""
        mock_session.get.return_value = self._response({"results": []})

        with pytest.raises(ValueError, match="Failed to list pages for space 'NOPE'"):
            v2_adapter.get_space_pages_for_tree("NOPE", limit=5)


class TestConfluenceV2AdapterFooterComments:
    """Tests for ConfluenceV2Adapter.get_footer_comments."""

    @pytest.fixture
    def mock_session(self):
        """Create a mock session."""
        return MagicMock(spec=requests.Session)

    @pytest.fixture
    def v2_adapter(self, mock_session):
        """Create a ConfluenceV2Adapter instance."""
        return ConfluenceV2Adapter(
            session=mock_session, base_url="https://example.atlassian.net/wiki"
        )

    @staticmethod
    def _response(results, next_link=None):
        response = Mock()
        response.status_code = 200
        response.links = {}
        links = {"next": next_link} if next_link else {}
        response.json.return_value = {"results": results, "_links": links}
        return response

    def test_get_footer_comments_reads_threads_and_replies(
        self, v2_adapter, mock_session
    ):
        """Roots come from the page endpoint, replies from each thread."""
        mock_session.get.side_effect = [
            self._response(
                [
                    {
                        "id": "10",
                        "status": "current",
                        "title": "Re: Page",
                        "body": {"storage": {"value": "<p>Root</p>"}},
                        "version": {"number": 1, "createdAt": "2026-10-19T11:45:01Z"},
                    }
                ]
            ),
            self._response(
                [
                    {
                        "id": "11",
                        "status": "current",
                        "title": "Re: Page",
                        "body": {"storage": {"value": "<p>Reply</p>"}},
                        "version": {"number": 1, "createdAt": "2026-10-19T12:00:00Z"},
                    }
                ]
            ),
            self._response([]),
        ]

        result = v2_adapter.get_footer_comments("1")

        assert mock_session.get.call_args_list[0] == call(
            "https://example.atlassian.net/wiki/api/v2/pages/1/footer-comments",
            params={"body-format": "storage"},
        )
        assert mock_session.get.call_args_list[1] == call(
            "https://example.atlassian.net/wiki/api/v2/footer-comments/10/children",
            params={"body-format": "storage"},
        )
        assert [c["id"] for c in result] == ["10", "11"]
        assert result[0]["body"]["view"]["value"] == "<p>Root</p>"
        assert result[0]["extensions"] == {"location": "footer"}
        assert result[1]["parentCommentId"] == "10"

    def test_get_footer_comments_http_error(self, v2_adapter, mock_session):
        """An HTTP error is reported as a ValueError."""
        response = Mock()
        response.status_code = 410
        response.text = "Gone"
        response.raise_for_status.side_effect = HTTPError(response=response)
        mock_session.get.return_value = response

        with pytest.raises(ValueError, match="Failed to get footer comments"):
            v2_adapter.get_footer_comments("1")


class TestConfluenceV2AdapterSpaces:
    """Tests for ConfluenceV2Adapter.get_spaces."""

    URL = "https://example.atlassian.net/wiki/api/v2/spaces"

    @pytest.fixture
    def mock_session(self):
        """Create a mock session."""
        return MagicMock(spec=requests.Session)

    @pytest.fixture
    def v2_adapter(self, mock_session):
        """Create a ConfluenceV2Adapter instance."""
        return ConfluenceV2Adapter(
            session=mock_session, base_url="https://example.atlassian.net/wiki"
        )

    @staticmethod
    def _response(keys, next_cursor=None):
        response = Mock()
        response.status_code = 200
        response.links = {}
        links = {"next": f"/wiki/api/v2/spaces?cursor={next_cursor}"}
        response.json.return_value = {
            "results": [
                {
                    "id": str(100 + index),
                    "key": key,
                    "name": f"Space {key}",
                    "type": "global",
                    "status": "current",
                    "homepageId": str(900 + index),
                    "_links": {"webui": f"/spaces/{key}"},
                }
                for index, key in enumerate(keys)
            ],
            "_links": links if next_cursor else {},
        }
        return response

    def test_get_spaces_returns_v1_shape(self, v2_adapter, mock_session):
        """Spaces come back in the v1 listing shape."""
        mock_session.get.return_value = self._response(["ENG", "OPS"])

        result = v2_adapter.get_spaces(start=0, limit=10)

        mock_session.get.assert_called_once_with(self.URL, params={"limit": 10})
        assert result["start"] == 0
        assert result["limit"] == 10
        assert result["size"] == 2
        assert "next" not in result["_links"]
        assert result["results"][0] == {
            "id": 100,
            "key": "ENG",
            "name": "Space ENG",
            "type": "global",
            "status": "current",
            "homepage": {"id": "900"},
            "_links": {"webui": "/spaces/ENG"},
        }

    def test_get_spaces_applies_start_across_cursor_pages(
        self, v2_adapter, mock_session
    ):
        """``start`` is an offset into the cursor-paged listing."""
        mock_session.get.side_effect = [
            self._response(["A", "B"], next_cursor="c1"),
            self._response(["C"], next_cursor="c2"),
        ]

        result = v2_adapter.get_spaces(start=1, limit=2)

        assert [space["key"] for space in result["results"]] == ["B", "C"]
        assert mock_session.get.call_args_list == [
            call(self.URL, params={"limit": 3}),
            call(self.URL, params={"limit": 1, "cursor": "c1"}),
        ]
        assert result["_links"]["next"] == "/rest/api/space?start=3&limit=2"

    def test_get_spaces_start_past_the_end(self, v2_adapter, mock_session):
        """An offset beyond the last space gives an empty page, not an error."""
        mock_session.get.return_value = self._response(["A"])

        result = v2_adapter.get_spaces(start=5, limit=10)

        assert result["results"] == []
        assert result["size"] == 0
        assert "next" not in result["_links"]

    def test_get_spaces_stops_on_repeated_cursor(self, v2_adapter, mock_session):
        """A cursor that repeats does not loop forever."""
        mock_session.get.side_effect = [
            self._response(["A"], next_cursor="same"),
            self._response(["B"], next_cursor="same"),
        ]

        result = v2_adapter.get_spaces(start=0, limit=10)

        assert [space["key"] for space in result["results"]] == ["A", "B"]
        assert mock_session.get.call_count == 2

    def test_get_spaces_http_error(self, v2_adapter, mock_session):
        """An HTTP error is reported as a ValueError."""
        response = Mock()
        response.status_code = 401
        response.text = "scope does not match"
        response.raise_for_status.side_effect = HTTPError(response=response)
        mock_session.get.return_value = response

        with pytest.raises(ValueError, match="Failed to list spaces"):
            v2_adapter.get_spaces()


class TestConfluenceV2AdapterLabels:
    """Tests for ConfluenceV2Adapter.get_page_labels."""

    @pytest.fixture
    def mock_session(self):
        """Create a mock session."""
        return MagicMock(spec=requests.Session)

    @pytest.fixture
    def v2_adapter(self, mock_session):
        """Create a ConfluenceV2Adapter instance."""
        return ConfluenceV2Adapter(
            session=mock_session, base_url="https://example.atlassian.net/wiki"
        )

    def test_get_page_labels_returns_v1_shape(self, v2_adapter, mock_session):
        """Labels come back in the v1 results shape with ``label`` mirrored."""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.links = {}
        mock_response.json.return_value = {
            "results": [
                {"id": "1311178753", "name": "scratch", "prefix": "global"},
                {"id": "1311178754", "name": "draft", "prefix": "my"},
            ],
            "_links": {"base": "https://example.atlassian.net/wiki"},
        }
        mock_session.get.return_value = mock_response

        result = v2_adapter.get_page_labels("1310359554")

        mock_session.get.assert_called_once_with(
            "https://example.atlassian.net/wiki/api/v2/pages/1310359554/labels",
            params={"limit": 250},
        )
        assert result["size"] == 2
        assert result["results"][0] == {
            "id": "1311178753",
            "prefix": "global",
            "name": "scratch",
            "label": "scratch",
        }
        assert result["results"][1]["prefix"] == "my"

    def test_get_page_labels_follows_cursor(self, v2_adapter, mock_session):
        """Every cursor page is read."""
        first = Mock()
        first.status_code = 200
        first.links = {}
        first.json.return_value = {
            "results": [{"id": "1", "name": "a", "prefix": "global"}],
            "_links": {"next": "/wiki/api/v2/pages/1/labels?cursor=abc"},
        }
        second = Mock()
        second.status_code = 200
        second.links = {}
        second.json.return_value = {
            "results": [{"id": "2", "name": "b", "prefix": "global"}],
            "_links": {},
        }
        mock_session.get.side_effect = [first, second]

        result = v2_adapter.get_page_labels("1")

        assert [label["name"] for label in result["results"]] == ["a", "b"]
        assert mock_session.get.call_args_list[1] == call(
            "https://example.atlassian.net/wiki/api/v2/pages/1/labels",
            params={"limit": 250, "cursor": "abc"},
        )

    def test_get_page_labels_http_error(self, v2_adapter, mock_session):
        """An HTTP error is reported as a ValueError."""
        mock_response = Mock()
        mock_response.status_code = 410
        mock_response.text = "Gone"
        mock_response.raise_for_status.side_effect = HTTPError(response=mock_response)
        mock_session.get.return_value = mock_response

        with pytest.raises(ValueError, match="Failed to get labels for page '1'"):
            v2_adapter.get_page_labels("1")


class TestConfluenceV2AdapterSpaceIdLookup:
    """The space ID lookup returns only the space whose key was requested."""

    @staticmethod
    def _adapter(results: list[dict[str, str]]) -> ConfluenceV2Adapter:
        session = MagicMock(spec=requests.Session)
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"results": results}
        session.get.return_value = response
        return ConfluenceV2Adapter(
            session=session, base_url="https://example.atlassian.net/wiki"
        )

    def test_returns_id_of_matching_key(self) -> None:
        adapter = self._adapter(
            [{"id": "77", "key": "SECRET"}, {"id": "12", "key": "ALLOWED"}]
        )
        assert adapter._get_space_id("ALLOWED") == "12"

    @pytest.mark.parametrize("space_key", ["", "  ", "ALLOWED"])
    def test_rejects_when_no_result_has_the_key(self, space_key: str) -> None:
        adapter = self._adapter([{"id": "77", "key": "SECRET"}])
        with pytest.raises(ValueError):
            adapter._get_space_id(space_key)


def _endless_cursor_session(*, repeat: bool = False) -> MagicMock:
    """Session whose every page is empty and points to a new (or same) cursor."""
    session = MagicMock(spec=requests.Session)
    calls = {"n": 0}

    def get(url, params=None, **kwargs):
        calls["n"] += 1
        if calls["n"] > 1000:
            raise AssertionError("unbounded read")
        response = MagicMock()
        response.links = {}
        cursor = "same" if repeat else f"c{calls['n']}"
        response.json.return_value = {
            "results": [],
            "_links": {"next": f"{url}?cursor={cursor}"},
        }
        return response

    session.get.side_effect = get
    session.calls = calls
    return session


@pytest.mark.parametrize("repeat", [False, True])
def test_get_spaces_stops_endless_cursor(repeat: bool) -> None:
    from mcp_atlassian.confluence.v2_adapter import MAX_CURSOR_PAGES

    session = _endless_cursor_session(repeat=repeat)
    adapter = ConfluenceV2Adapter(session=session, base_url="https://x.test/wiki")

    result = adapter.get_spaces(limit=10)

    assert session.calls["n"] <= MAX_CURSOR_PAGES
    assert result["results"] == []
    # No next link that would repeat the same start; the reason is reported.
    assert "next" not in result["_links"]
    assert result["truncated"] is True
    assert result["hint"]


@pytest.mark.parametrize("repeat", [False, True])
def test_get_space_pages_for_tree_stops_endless_cursor(repeat: bool) -> None:
    from mcp_atlassian.confluence.v2_adapter import MAX_CURSOR_PAGES

    session = _endless_cursor_session(repeat=repeat)
    adapter = ConfluenceV2Adapter(session=session, base_url="https://x.test/wiki")

    with patch.object(adapter, "_get_space_id", return_value="9"):
        result = adapter.get_space_pages_for_tree("SP", limit=10)

    assert session.calls["n"] <= MAX_CURSOR_PAGES
    assert result == {"pages": [], "has_more": True}


def test_cursor_read_marks_repeated_cursor_as_unverified() -> None:
    from mcp_atlassian.confluence.v2_adapter import ReadBudget
    from mcp_atlassian.utils.truncation import is_truncated, more_certainly_exist

    session = _endless_cursor_session(repeat=True)
    adapter = ConfluenceV2Adapter(session=session, base_url="https://x.test/wiki")
    budget = ReadBudget()

    results = adapter._get_all_cursor_results(
        "https://x.test/wiki/api/v2/pages/1/footer-comments", params={}, budget=budget
    )

    assert session.calls["n"] == 2
    assert is_truncated(results) and not more_certainly_exist(results)
    assert budget.unverified and not budget.truncated


def _single_page_session(count: int, *, next_page: bool = False) -> MagicMock:
    session = MagicMock(spec=requests.Session)

    def get(url, params=None, **kwargs):
        response = MagicMock()
        response.links = {}
        cursor = (params or {}).get("cursor")
        if cursor:
            items = [{"id": "extra"}]
            data: dict = {"results": items}
        else:
            data = {"results": [{"id": str(i)} for i in range(count)]}
            if next_page:
                data["_links"] = {"next": f"{url}?cursor=2"}
        response.json.return_value = data
        return response

    session.get.side_effect = get
    return session


@pytest.mark.parametrize(
    ("count", "next_page", "truncated", "certain"),
    [
        (200, False, False, False),
        (199, False, False, False),
        (200, True, True, True),
        (201, False, True, True),
    ],
)
def test_cursor_read_marks_only_real_truncation(
    count: int, next_page: bool, truncated: bool, certain: bool
) -> None:
    """Exactly the limit with no next page is not truncation."""
    from mcp_atlassian.confluence.v2_adapter import ReadBudget
    from mcp_atlassian.utils.truncation import is_truncated, more_certainly_exist

    adapter = ConfluenceV2Adapter(
        session=_single_page_session(count, next_page=next_page),
        base_url="https://x.test/wiki",
    )
    results = adapter._get_all_cursor_results(
        "https://x.test/wiki/api/v2/x", params={}, budget=ReadBudget()
    )

    assert len(results) == min(count, 200)
    assert is_truncated(results) is truncated
    assert more_certainly_exist(results) is certain


def _response(status_code: int = 200, json_data: dict | None = None) -> Mock:
    """Build a mock HTTP response whose raise_for_status mirrors requests."""
    response = Mock()
    response.status_code = status_code
    response.json.return_value = json_data or {}
    response.text = ""
    if status_code >= 400:
        response.raise_for_status.side_effect = HTTPError(
            f"{status_code} error", response=response
        )
    return response


class TestConfluenceV2AdapterPageProperties:
    """Tests for v2 page content property handling (page width, emoji)."""

    BASE = "https://example.atlassian.net/wiki/api/v2/pages/123/properties"

    @pytest.fixture
    def mock_session(self):
        return MagicMock(spec=requests.Session)

    @pytest.fixture
    def v2_adapter(self, mock_session):
        return ConfluenceV2Adapter(
            session=mock_session, base_url="https://example.atlassian.net/wiki"
        )

    @staticmethod
    def _prop(key: str, value: object, version: int, prop_id: str = "900") -> dict:
        return {
            "id": prop_id,
            "key": key,
            "value": value,
            "version": {"number": version},
        }

    def test_get_property_looks_up_by_key_query(self, v2_adapter, mock_session):
        """The single-property path takes a numeric ID, so lookup filters by key."""
        prop = self._prop("content-appearance-published", "full-width", 1)
        mock_session.get.return_value = _response(200, {"results": [prop]})

        assert v2_adapter._get_property("123", "content-appearance-published") == prop
        mock_session.get.assert_called_once_with(
            self.BASE, params={"key": "content-appearance-published"}
        )

    def test_set_page_width_creates_missing_properties(self, v2_adapter, mock_session):
        """Missing width properties are created with POST and a plain string value."""
        mock_session.get.return_value = _response(200, {"results": []})
        mock_session.post.return_value = _response(200)

        assert v2_adapter.set_page_width("123", "full-width") is True

        assert mock_session.post.call_args_list == [
            call(
                self.BASE,
                json={"key": "content-appearance-published", "value": "full-width"},
            ),
            call(
                self.BASE,
                json={"key": "content-appearance-draft", "value": "full-width"},
            ),
        ]
        mock_session.put.assert_not_called()

    def test_set_page_width_updates_existing_property_by_id(
        self, v2_adapter, mock_session
    ):
        """Existing properties are updated via PUT on their ID with version + 1."""
        published = self._prop("content-appearance-published", "default", 3, "11")
        draft = self._prop("content-appearance-draft", "default", 5, "12")
        mock_session.get.side_effect = [
            _response(200, {"results": [published]}),
            _response(200, {"results": [draft]}),
        ]
        mock_session.put.return_value = _response(200)

        assert v2_adapter.set_page_width("123", "full-width") is True

        assert mock_session.put.call_args_list == [
            call(
                f"{self.BASE}/11",
                json={
                    "key": "content-appearance-published",
                    "value": "full-width",
                    "version": {"number": 4},
                },
            ),
            call(
                f"{self.BASE}/12",
                json={
                    "key": "content-appearance-draft",
                    "value": "full-width",
                    "version": {"number": 6},
                },
            ),
        ]
        mock_session.post.assert_not_called()

    def test_set_page_property_conflict_retries_as_update(
        self, v2_adapter, mock_session
    ):
        """A 409 on create re-reads the property and updates it instead."""
        existing = self._prop("content-appearance-published", "default", 1, "77")
        mock_session.get.side_effect = [
            _response(200, {"results": []}),
            _response(200, {"results": [existing]}),
        ]
        mock_session.post.return_value = _response(409)
        mock_session.put.return_value = _response(200)

        result = v2_adapter._set_page_property(
            "123", "content-appearance-published", "full-width"
        )

        assert result is True
        mock_session.put.assert_called_once_with(
            f"{self.BASE}/77",
            json={
                "key": "content-appearance-published",
                "value": "full-width",
                "version": {"number": 2},
            },
        )

    def test_set_page_property_conflict_without_property_fails(
        self, v2_adapter, mock_session
    ):
        """A 409 that cannot be resolved by re-reading is reported as failure."""
        mock_session.get.return_value = _response(200, {"results": []})
        mock_session.post.return_value = _response(409)

        result = v2_adapter._set_page_property(
            "123", "content-appearance-published", "full-width"
        )

        assert result is False
        mock_session.put.assert_not_called()

    def test_set_page_property_lookup_error_does_not_create(
        self, v2_adapter, mock_session
    ):
        """A failed lookup must not be mistaken for a missing property."""
        mock_session.get.return_value = _response(500)

        result = v2_adapter._set_page_property(
            "123", "content-appearance-published", "full-width"
        )

        assert result is False
        mock_session.post.assert_not_called()
        mock_session.put.assert_not_called()

    def test_set_page_width_remove_deletes_by_id(self, v2_adapter, mock_session):
        """Removing the width deletes existing properties by ID, skips absent ones."""
        published = self._prop("content-appearance-published", "full-width", 2, "31")
        mock_session.get.side_effect = [
            _response(200, {"results": [published]}),
            _response(200, {"results": []}),
        ]
        mock_session.delete.return_value = _response(204)

        assert v2_adapter.set_page_width("123", None) is True

        mock_session.delete.assert_called_once_with(f"{self.BASE}/31")

    def test_set_page_width_remove_reports_denied_delete(
        self, v2_adapter, mock_session
    ):
        """A delete that is refused is reported as failure."""
        published = self._prop("content-appearance-published", "full-width", 2, "31")
        mock_session.get.return_value = _response(200, {"results": [published]})
        mock_session.delete.return_value = _response(403)

        assert v2_adapter.set_page_width("123", None) is False

    @pytest.mark.parametrize(
        ("published", "draft", "expected"),
        [
            ("full-width", None, "full-width"),
            ({"value": "max"}, None, "max"),
            (None, "default", "default"),
            (None, None, None),
        ],
    )
    def test_get_page_width(self, v2_adapter, mock_session, published, draft, expected):
        """Width is read from the published property, falling back to draft."""

        def fake_get(url, params):
            value = {
                "content-appearance-published": published,
                "content-appearance-draft": draft,
            }[params["key"]]
            if value is None:
                return _response(200, {"results": []})
            return _response(200, {"results": [self._prop(params["key"], value, 1)]})

        mock_session.get.side_effect = fake_get

        assert v2_adapter.get_page_width("123") == expected

    def test_get_page_width_error_returns_none(self, v2_adapter, mock_session):
        """Lookup errors are swallowed and reported as no width."""
        mock_session.get.return_value = _response(500)

        assert v2_adapter.get_page_width("123") is None

    def test_set_page_emoji_updates_existing_property_by_id(
        self, v2_adapter, mock_session
    ):
        """Emoji properties share the same lookup/update path."""
        existing = self._prop("emoji-title-published", "1f600", 4, "41")
        mock_session.get.side_effect = [
            _response(200, {"results": [existing]}),
            _response(200, {"results": []}),
        ]
        mock_session.put.return_value = _response(200)
        mock_session.post.return_value = _response(200)

        assert v2_adapter.set_page_emoji("123", "🚀") is True

        put_url = mock_session.put.call_args.args[0]
        put_body = mock_session.put.call_args.kwargs["json"]
        assert put_url == f"{self.BASE}/41"
        assert put_body["version"] == {"number": 5}
        mock_session.post.assert_called_once()
