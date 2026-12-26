"""Tests for the Jira Comments mixin."""

import struct
import time
from copy import deepcopy
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest
from requests.exceptions import HTTPError

from mcp_atlassian.jira import JiraConfig, JiraFetcher
from mcp_atlassian.jira.comments import CommentsMixin
from mcp_atlassian.utils.io import open_confined
from mcp_atlassian.utils.media import ATTACHMENT_MAX_BYTES
from src.mcp_atlassian.models.jira.adf import markdown_to_adf
from src.mcp_atlassian.preprocessing.base import MAX_USER_LOOKUPS_PER_CALL


def _issue_in_own_project(issue_key: str, fields: str | None = None) -> dict:
    """Answer the internal-only project lookup with the key's own project."""
    return {
        "id": "10",
        "key": issue_key,
        "fields": {"project": {"key": issue_key.split("-")[0]}},
    }


def test_cloud_comment_mention_survives_an_edit(jira_fetcher: JiraFetcher) -> None:
    """Issue and list reads must both preserve the mention on writeback."""
    api = jira_fetcher.jira
    api.get_issue.return_value = {
        "id": "42",
        "key": "OPS-7",
        "fields": {"comment": {}},
    }
    api.issue_get_comments.side_effect = lambda key: {
        "comments": [{"id": "9", "body": "See [~accountid:77:a-b]."}]
    }
    api.user.return_value = {"displayName": "Lee_A_B"}

    issue = jira_fetcher.get_issue("OPS-7", fields="comment")
    listed = jira_fetcher.get_issue_comments("OPS-7")[0]
    text = issue.to_simplified_dict()["comments"][0]["body"]
    assert listed["body"] == text == "See @[Lee_A_B](accountid:77:a-b)."
    assert api.user.call_count == 2
    api.user.assert_called_with(account_id="77:a-b")
    inline = markdown_to_adf(text)["content"][0]["content"]
    assert inline[1] == {
        "type": "mention",
        "attrs": {"id": "77:a-b", "text": "@Lee_A_B"},
    }


def test_cloud_adf_comment_keeps_code_mentions_and_visibility(
    jira_fetcher: JiraFetcher,
) -> None:
    text = "Ask @[Lee_A_B](accountid:77:a-b) about `read_config_file`."
    audience = {"type": "group", "value": "support"}
    record = {"id": "9", "body": markdown_to_adf(text), "visibility": audience}
    api = jira_fetcher.jira
    api.get_issue.return_value = {
        "id": "42",
        "key": "OPS-7",
        "fields": {"comment": {}},
    }
    api.issue_get_comments.return_value = {"comments": [record]}
    jira_fetcher._post_api3 = Mock(return_value=record)
    jira_fetcher._put_api3 = Mock(return_value=record)
    issue = jira_fetcher.get_issue("OPS-7", fields="comment")
    for comment in (
        issue.to_simplified_dict()["comments"][0],
        jira_fetcher.get_issue_comments("OPS-7")[0],
        jira_fetcher.add_comment("OPS-7", text),
        jira_fetcher.edit_comment("OPS-7", "9", text),
    ):
        assert comment["body"] == text
        assert comment["visibility"] == audience
    api.user.assert_not_called()


def test_wiki_comment_skips_mentions_in_code(jira_fetcher: JiraFetcher) -> None:
    api = jira_fetcher.jira
    api.user.return_value = {"displayName": "Lee"}
    api.issue_get_comments.return_value = {
        "comments": [
            {"body": "Use {{[~accountid:example]}} for [~accountid:real]."},
            {"body": "{code}sample [~accountid:another]{code}"},
        ]
    }
    inline, block = jira_fetcher.get_issue_comments("OPS-7")
    assert inline["body"] == "Use `[~accountid:example]` for @[Lee](accountid:real)."
    assert "[~accountid:another]" in block["body"]
    api.user.assert_called_once_with(account_id="real")


def test_mention_lookup_limit_applies_across_comments(
    jira_fetcher: JiraFetcher,
) -> None:
    """Unresolved users keep their account IDs once the read budget is spent."""
    api = jira_fetcher.jira
    api.user.return_value = {"displayName": "Jo"}
    api.issue_get_comments.return_value = {
        "comments": [
            {"body": "[~accountid:0]"},
            {
                "body": " ".join(
                    f"[~accountid:{i}]" for i in range(MAX_USER_LOOKUPS_PER_CALL)
                )
            },
            {"body": "[~accountid:extra] [~accountid:0]"},
        ]
    }
    comments = jira_fetcher.get_issue_comments("OPS-7")
    assert api.user.call_count == MAX_USER_LOOKUPS_PER_CALL
    assert comments[-1]["body"] == "User:extra @[Jo](accountid:0)"


def test_unavailable_comment_profile_keeps_identifier(
    jira_fetcher: JiraFetcher,
) -> None:
    """Lookup failure leaves both occurrences readable."""
    api = jira_fetcher.jira
    api.user.side_effect = HTTPError("Forbidden")
    api.issue_get_comments.return_value = {
        "comments": [{"body": "[~accountid:42] / [~accountid:42]"}]
    }
    assert jira_fetcher.get_issue_comments("P-5")[0]["body"] == "User:42 / User:42"
    api.user.assert_called_once_with(account_id="42")


def test_server_comment_does_not_query_cloud_users(jira_fetcher: JiraFetcher) -> None:
    """Server/DC continues to use the offline comment conversion."""
    jira_fetcher.config.url = "https://jira.example.org"
    api = jira_fetcher.jira
    api.issue_get_comments.return_value = {"comments": [{"body": "[~accountid:12]"}]}
    assert jira_fetcher.get_issue_comments("P-5")[0]["body"] == "User:12"
    api.user.assert_not_called()


class TestCommentsMixin:
    """Tests for the CommentsMixin class."""

    @pytest.mark.parametrize("operation", ["get", "add", "edit"])
    @pytest.mark.parametrize("is_cloud", [True, False])
    @pytest.mark.parametrize(
        "stored_visibility",
        [
            {"type": "group", "value": "stored-group", "identifier": "group-id"},
            {"type": "role", "value": "Administrators"},
            None,
        ],
        ids=["group", "role", "unrestricted"],
    )
    def test_comment_responses_preserve_stored_visibility(
        self,
        comments_mixin: CommentsMixin,
        server_comments_mixin: CommentsMixin,
        operation: str,
        is_cloud: bool,
        stored_visibility: dict[str, str] | None,
    ) -> None:
        """Read/write responses report Jira's restriction, not the request value."""
        mixin = comments_mixin if is_cloud else server_comments_mixin
        response = {
            "id": "10001",
            "body": "Stored comment",
            "author": {"displayName": "Test User"},
        }
        if stored_visibility is not None:
            response["visibility"] = stored_visibility
        original = deepcopy(response)
        mixin.jira.issue_get_comments.return_value = {"comments": [response]}
        mixin.jira.issue_add_comment.return_value = response
        mixin.jira.issue_edit_comment.return_value = response
        mixin._post_api3 = Mock(return_value=response)
        mixin._put_api3 = Mock(return_value=response)
        requested_visibility = {"type": "group", "value": "requested-group"}

        if operation == "get":
            output = mixin.get_issue_comments("TEST-123")[0]
            mixin.jira.issue_get_comments.assert_called_once_with("TEST-123")
        elif operation == "add":
            output = mixin.add_comment(
                "TEST-123", "Comment", visibility=requested_visibility
            )
            if is_cloud:
                mixin._post_api3.assert_called_once()
            else:
                mixin.jira.issue_add_comment.assert_called_once()
        else:
            output = mixin.edit_comment(
                "TEST-123", "10001", "Comment", visibility=requested_visibility
            )
            if is_cloud:
                mixin._put_api3.assert_called_once()
            else:
                mixin.jira.issue_edit_comment.assert_called_once()

        if stored_visibility is None:
            assert "visibility" not in output
        else:
            assert output["visibility"] == stored_visibility
        assert output["body"] == "Stored comment"
        assert response == original

    @pytest.fixture
    def comments_mixin(self, jira_client):
        """Create a CommentsMixin instance with mocked dependencies."""
        mixin = CommentsMixin(config=jira_client.config)
        mixin.jira = jira_client.jira

        # Set up a mock preprocessor with markdown_to_jira method
        mixin.preprocessor = Mock()
        mixin.preprocessor.markdown_to_jira = Mock(
            return_value="*This* is _Jira_ formatted"
        )

        # Mock the clean_text method
        mixin._clean_text = Mock(side_effect=lambda x: x)

        return mixin

    def test_get_issue_comments_basic(self, comments_mixin):
        """Test get_issue_comments with basic data."""
        # Setup mock response
        comments_mixin.jira.issue_get_comments.return_value = {
            "comments": [
                {
                    "id": "10001",
                    "body": "This is a comment",
                    "created": "2024-01-01T10:00:00.000+0000",
                    "updated": "2024-01-01T11:00:00.000+0000",
                    "author": {"displayName": "John Doe"},
                }
            ]
        }

        # Call the method
        result = comments_mixin.get_issue_comments("TEST-123")

        # Verify
        comments_mixin.jira.issue_get_comments.assert_called_once_with("TEST-123")
        assert len(result) == 1
        assert result[0]["id"] == "10001"
        assert result[0]["body"] == "This is a comment"
        assert result[0]["created"] == "2024-01-01 10:00:00+00:00"  # Parsed date
        assert result[0]["author"] == "John Doe"

    def test_get_issue_comments_with_limit(self, comments_mixin):
        """Test get_issue_comments with limit parameter."""
        # Setup mock response with multiple comments
        comments_mixin.jira.issue_get_comments.return_value = {
            "comments": [
                {
                    "id": "10001",
                    "body": "First comment",
                    "created": "2024-01-01T10:00:00.000+0000",
                    "author": {"displayName": "John Doe"},
                },
                {
                    "id": "10002",
                    "body": "Second comment",
                    "created": "2024-01-02T10:00:00.000+0000",
                    "author": {"displayName": "Jane Smith"},
                },
                {
                    "id": "10003",
                    "body": "Third comment",
                    "created": "2024-01-03T10:00:00.000+0000",
                    "author": {"displayName": "Bob Johnson"},
                },
            ]
        }

        # Call the method with limit=2
        result = comments_mixin.get_issue_comments("TEST-123", limit=2)

        # Verify
        comments_mixin.jira.issue_get_comments.assert_called_once_with("TEST-123")
        assert len(result) == 2  # Only 2 comments should be returned
        assert result[0]["id"] == "10001"
        assert result[1]["id"] == "10002"
        # Third comment shouldn't be included due to limit

    def test_get_issue_comments_with_missing_fields(self, comments_mixin):
        """Test get_issue_comments with missing fields in the response."""
        # Setup mock response with missing fields
        comments_mixin.jira.issue_get_comments.return_value = {
            "comments": [
                {
                    "id": "10001",
                    # Missing body field
                    "created": "2024-01-01T10:00:00.000+0000",
                    # Missing author field
                },
                {
                    # Missing id field
                    "body": "Second comment",
                    # Missing created field
                    "author": {},  # Empty author object
                },
                {
                    "id": "10003",
                    "body": "Third comment",
                    "created": "2024-01-03T10:00:00.000+0000",
                    "author": {"name": "user123"},  # Using name instead of displayName
                },
            ]
        }

        # Call the method
        result = comments_mixin.get_issue_comments("TEST-123")

        # Verify
        assert len(result) == 3
        assert result[0]["id"] == "10001"
        assert result[0]["body"] == ""  # Should default to empty string
        assert result[0]["author"] == "Unknown"  # Should default to Unknown

        assert (
            "id" not in result[1] or not result[1]["id"]
        )  # Should be missing or empty
        assert result[1]["author"] == "Unknown"  # Should default to Unknown

        assert (
            result[2]["author"] == "Unknown"
        )  # Should use Unknown when only name is available

    def test_get_issue_comments_with_empty_response(self, comments_mixin):
        """Test get_issue_comments with an empty response."""
        # Setup mock response with no comments
        comments_mixin.jira.issue_get_comments.return_value = {"comments": []}

        # Call the method
        result = comments_mixin.get_issue_comments("TEST-123")

        # Verify
        assert len(result) == 0  # Should return an empty list

    def test_get_issue_comments_with_error(self, comments_mixin):
        """Test get_issue_comments with an error response."""
        # Setup mock to raise exception
        comments_mixin.jira.issue_get_comments.side_effect = Exception("API Error")

        # Verify it raises the wrapped exception
        with pytest.raises(Exception, match="Error getting comments"):
            comments_mixin.get_issue_comments("TEST-123")

    def test_get_issue_comments_adf_body(self, comments_mixin):
        """Only legacy comment strings should pass through wiki conversion."""
        comments_mixin.jira.issue_get_comments.return_value = {
            "comments": [
                {
                    "id": "10001",
                    "body": {
                        "type": "doc",
                        "version": 1,
                        "content": [
                            {
                                "type": "paragraph",
                                "content": [
                                    {
                                        "type": "text",
                                        "text": "Hello from ADF",
                                    }
                                ],
                            }
                        ],
                    },
                    "created": "2024-01-01T10:00:00.000+0000",
                    "updated": "2024-01-01T11:00:00.000+0000",
                    "author": {"displayName": "John Doe"},
                },
                {
                    "id": "10002",
                    # Plain string body must still work unchanged
                    "body": "This is a plain text comment",
                    "created": "2024-01-02T10:00:00.000+0000",
                    "updated": "2024-01-02T11:00:00.000+0000",
                    "author": {"displayName": "Jane Smith"},
                },
            ]
        }

        result = comments_mixin.get_issue_comments("TEST-123")

        assert len(result) == 2
        comments_mixin._clean_text.assert_called_once_with(
            "This is a plain text comment"
        )
        assert "Hello from ADF" in result[0]["body"]
        assert "doc" not in result[0]["body"]
        assert result[1]["body"] == "This is a plain text comment"

    def test_cloud_comment_keeps_inline_identifiers(self, comments_mixin: Any) -> None:
        def echo(path: str, data: dict[str, Any]) -> dict[str, Any]:
            assert path == "issue/TEST-123/comment"
            return {"body": data["body"], "created": "2024-01-01T10:00:00.000+0000"}

        comments_mixin._post_api3 = Mock(side_effect=echo)
        message = "Call `read_config_file` before `init_log_dir`."
        posted = comments_mixin.add_comment("TEST-123", message)
        assert posted["body"] == message
        comments_mixin._clean_text.assert_not_called()

    def test_add_comment_basic(self, comments_mixin):
        """Test add_comment with basic data (Cloud → ADF via v3 API)."""
        # Setup mock response for v3 API path
        mock_response = {
            "id": "10001",
            "body": "This is a comment",
            "created": "2024-01-01T10:00:00.000+0000",
            "author": {"displayName": "John Doe"},
        }
        comments_mixin._post_api3 = Mock(return_value=mock_response)

        # Call the method
        result = comments_mixin.add_comment("TEST-123", "Test comment")

        # On Cloud, ADF goes through _post_api3 (not issue_add_comment)
        comments_mixin._post_api3.assert_called_once()
        call_args = comments_mixin._post_api3.call_args
        assert call_args[0][0] == "issue/TEST-123/comment"
        adf_body = call_args[0][1]["body"]
        assert isinstance(adf_body, dict)
        assert adf_body["version"] == 1
        assert adf_body["type"] == "doc"
        # preprocessor.markdown_to_jira should NOT be called on Cloud
        comments_mixin.preprocessor.markdown_to_jira.assert_not_called()
        assert result["id"] == "10001"
        assert result["body"] == "This is a comment"
        assert result["created"] == "2024-01-01 10:00:00+00:00"
        assert result["author"] == "John Doe"

    def test_add_comment_with_markdown_conversion(self, comments_mixin):
        """Test add_comment with markdown conversion (Cloud → ADF via v3)."""
        # Setup mock response for v3 API path
        mock_response = {
            "id": "10001",
            "body": "Heading and content",
            "created": "2024-01-01T10:00:00.000+0000",
            "author": {"displayName": "John Doe"},
        }
        comments_mixin._post_api3 = Mock(return_value=mock_response)

        markdown_comment = "# Heading 1\n\nThis is **bold** text."

        # Call the method
        result = comments_mixin.add_comment("TEST-123", markdown_comment)

        # On Cloud, should produce ADF via v3 API, not call preprocessor
        call_args = comments_mixin._post_api3.call_args
        adf_body = call_args[0][1]["body"]
        assert isinstance(adf_body, dict)
        assert adf_body["version"] == 1
        comments_mixin.preprocessor.markdown_to_jira.assert_not_called()
        assert result["body"] == "Heading and content"

    def test_add_comment_with_accountid_mention_uses_adf_node(
        self, comments_mixin: CommentsMixin
    ) -> None:
        """Test [~accountid:...] comments become ADF mention nodes on Cloud."""
        mock_response = {
            "id": "10001",
            "body": "Mention comment",
            "created": "2024-01-01T10:00:00.000+0000",
            "author": {"displayName": "John Doe"},
        }
        comments_mixin._post_api3 = Mock(return_value=mock_response)

        account_id = "712020:1cfc6d16-950f-4096-8e57-f2c6c60d8ffa"
        comments_mixin.add_comment("TEST-123", f"Hello [~accountid:{account_id}]")

        call_args = comments_mixin._post_api3.call_args
        adf_body = call_args[0][1]["body"]
        assert adf_body["content"][0]["content"] == [
            {"type": "text", "text": "Hello "},
            {"type": "mention", "attrs": {"id": account_id}},
        ]
        comments_mixin.preprocessor.markdown_to_jira.assert_not_called()

    def test_add_comment_with_empty_comment(self, comments_mixin):
        """Test add_comment with an empty comment (Cloud → minimal ADF)."""
        # Setup mock response for v3 API path
        mock_response = {
            "id": "10001",
            "body": "",
            "created": "2024-01-01T10:00:00.000+0000",
            "author": {"displayName": "John Doe"},
        }
        comments_mixin._post_api3 = Mock(return_value=mock_response)

        # Call the method with empty comment
        result = comments_mixin.add_comment("TEST-123", "")

        # On Cloud, empty string produces a minimal ADF dict via v3 API
        call_args = comments_mixin._post_api3.call_args
        adf_body = call_args[0][1]["body"]
        assert isinstance(adf_body, dict)
        assert adf_body["version"] == 1
        comments_mixin.preprocessor.markdown_to_jira.assert_not_called()
        assert result["body"] == ""

    def test_add_comment_with_restricted_visibility(self, comments_mixin):
        """Test add_comment with visibility set (Cloud → ADF via v3)."""
        # Setup mock response for v3 API path
        mock_response = {
            "id": "10001",
            "body": "This is a comment",
            "created": "2024-01-01T10:00:00.000+0000",
            "author": {"displayName": "John Doe"},
        }
        comments_mixin._post_api3 = Mock(return_value=mock_response)

        # Call the method
        result = comments_mixin.add_comment(
            "TEST-123", "Test comment", {"type": "group", "value": "restricted"}
        )

        # Verify ADF via v3 API with visibility
        call_args = comments_mixin._post_api3.call_args
        assert call_args[0][0] == "issue/TEST-123/comment"
        payload = call_args[0][1]
        assert isinstance(payload["body"], dict)
        assert payload["body"]["version"] == 1
        assert payload["visibility"] == {"type": "group", "value": "restricted"}
        comments_mixin.preprocessor.markdown_to_jira.assert_not_called()
        assert result["id"] == "10001"
        assert result["body"] == "This is a comment"
        assert result["created"] == "2024-01-01 10:00:00+00:00"
        assert result["author"] == "John Doe"

    def test_add_comment_with_role_visibility(self, comments_mixin):
        """Test add_comment with role visibility set (Cloud → ADF via v3)."""
        mock_response = {
            "id": "10002",
            "body": "Admin-only comment",
            "created": "2024-01-01T10:00:00.000+0000",
            "author": {"displayName": "Jane Smith"},
        }
        comments_mixin._post_api3 = Mock(return_value=mock_response)

        result = comments_mixin.add_comment(
            "TEST-456",
            "Admin-only comment",
            visibility={"type": "role", "value": "Administrators"},
        )

        call_args = comments_mixin._post_api3.call_args
        assert call_args[0][0] == "issue/TEST-456/comment"
        payload = call_args[0][1]
        assert isinstance(payload["body"], dict)
        assert payload["body"]["version"] == 1
        assert payload["visibility"] == {"type": "role", "value": "Administrators"}
        comments_mixin.preprocessor.markdown_to_jira.assert_not_called()
        assert result["id"] == "10002"
        assert result["body"] == "Admin-only comment"
        assert result["created"] == "2024-01-01 10:00:00+00:00"
        assert result["author"] == "Jane Smith"

    def test_add_comment_with_error(self, comments_mixin):
        """Test add_comment with an error response."""
        # Setup mock to raise exception (Cloud uses _post_api3)
        comments_mixin._post_api3 = Mock(side_effect=Exception("API Error"))

        # Verify it raises the wrapped exception
        with pytest.raises(Exception, match="Error adding comment"):
            comments_mixin.add_comment("TEST-123", "Test comment")

    def test_edit_comment_basic(self, comments_mixin):
        """Test edit_comment with basic data (Cloud → ADF via v3)."""
        # Setup mock response for v3 API path
        mock_response = {
            "id": "10001",
            "body": "This is an updated comment",
            "updated": "2024-01-01T12:00:00.000+0000",
            "author": {"displayName": "John Doe"},
        }
        comments_mixin._put_api3 = Mock(return_value=mock_response)

        # Call the method
        result = comments_mixin.edit_comment("TEST-123", "10001", "Updated comment")

        # On Cloud, ADF goes through _put_api3
        comments_mixin._put_api3.assert_called_once()
        call_args = comments_mixin._put_api3.call_args
        assert call_args[0][0] == "issue/TEST-123/comment/10001"
        adf_body = call_args[0][1]["body"]
        assert isinstance(adf_body, dict)
        assert adf_body["version"] == 1
        comments_mixin.preprocessor.markdown_to_jira.assert_not_called()
        assert result["id"] == "10001"
        assert result["body"] == "This is an updated comment"
        assert result["updated"] == "2024-01-01 12:00:00+00:00"
        assert result["author"] == "John Doe"

    def test_edit_comment_with_markdown_conversion(self, comments_mixin):
        """Test edit_comment with markdown conversion (Cloud → ADF via v3)."""
        # Setup mock response for v3 API path
        mock_response = {
            "id": "10001",
            "body": "Updated content",
            "updated": "2024-01-01T12:00:00.000+0000",
            "author": {"displayName": "John Doe"},
        }
        comments_mixin._put_api3 = Mock(return_value=mock_response)

        markdown_comment = "# Updated Heading\n\nThis is **updated** text."

        # Call the method
        result = comments_mixin.edit_comment("TEST-123", "10001", markdown_comment)

        # On Cloud, should produce ADF via v3 API
        call_args = comments_mixin._put_api3.call_args
        adf_body = call_args[0][1]["body"]
        assert isinstance(adf_body, dict)
        assert adf_body["version"] == 1
        comments_mixin.preprocessor.markdown_to_jira.assert_not_called()
        assert result["body"] == "Updated content"

    def test_edit_comment_with_empty_comment(self, comments_mixin):
        """Test edit_comment with an empty comment (Cloud → minimal ADF)."""
        # Setup mock response for v3 API path
        mock_response = {
            "id": "10001",
            "body": "",
            "updated": "2024-01-01T12:00:00.000+0000",
            "author": {"displayName": "John Doe"},
        }
        comments_mixin._put_api3 = Mock(return_value=mock_response)

        # Call the method with empty comment
        result = comments_mixin.edit_comment("TEST-123", "10001", "")

        # On Cloud, empty string produces a minimal ADF dict via v3 API
        call_args = comments_mixin._put_api3.call_args
        adf_body = call_args[0][1]["body"]
        assert isinstance(adf_body, dict)
        assert adf_body["version"] == 1
        comments_mixin.preprocessor.markdown_to_jira.assert_not_called()
        assert result["body"] == ""

    def test_edit_comment_with_restricted_visibility(self, comments_mixin):
        """Test edit_comment with visibility set (Cloud → ADF via v3)."""
        # Setup mock response for v3 API path
        mock_response = {
            "id": "10001",
            "body": "This is an updated comment",
            "updated": "2024-01-01T12:00:00.000+0000",
            "author": {"displayName": "John Doe"},
        }
        comments_mixin._put_api3 = Mock(return_value=mock_response)

        # Call the method
        result = comments_mixin.edit_comment(
            "TEST-123",
            "10001",
            "Updated comment",
            {"type": "group", "value": "restricted"},
        )

        # Verify ADF via v3 API with visibility
        call_args = comments_mixin._put_api3.call_args
        assert call_args[0][0] == "issue/TEST-123/comment/10001"
        payload = call_args[0][1]
        assert isinstance(payload["body"], dict)
        assert payload["body"]["version"] == 1
        assert payload["visibility"] == {"type": "group", "value": "restricted"}
        comments_mixin.preprocessor.markdown_to_jira.assert_not_called()
        assert result["id"] == "10001"
        assert result["body"] == "This is an updated comment"
        assert result["updated"] == "2024-01-01 12:00:00+00:00"
        assert result["author"] == "John Doe"

    def test_edit_comment_with_error(self, comments_mixin):
        """Test edit_comment with an error response."""
        # Setup mock to raise exception (Cloud uses _put_api3)
        comments_mixin._put_api3 = Mock(side_effect=Exception("API Error"))

        # Verify it raises the wrapped exception
        with pytest.raises(Exception, match="Error editing comment"):
            comments_mixin.edit_comment("TEST-123", "10001", "Updated comment")

    def test_edit_comment_preserves_existing_media(self, comments_mixin):
        """Editing a comment keeps the images it already had."""
        media_node = {
            "type": "mediaSingle",
            "attrs": {"layout": "center"},
            "content": [
                {
                    "type": "media",
                    "attrs": {"id": "uuid-1", "type": "file", "collection": "jira"},
                }
            ],
        }
        comments_mixin.jira.get = Mock(
            return_value={
                "id": "10001",
                "body": {
                    "version": 1,
                    "type": "doc",
                    "content": [
                        {
                            "type": "paragraph",
                            "content": [{"type": "text", "text": "old"}],
                        },
                        media_node,
                    ],
                },
            }
        )
        comments_mixin._put_api3 = Mock(
            return_value={
                "id": "10001",
                "body": "new text",
                "updated": "2024-01-01T12:00:00.000+0000",
                "author": {"displayName": "John Doe"},
            }
        )

        comments_mixin.edit_comment("TEST-123", "10001", "new text")

        sent_body = comments_mixin._put_api3.call_args[0][1]["body"]
        assert media_node in sent_body["content"]
        comments_mixin.jira.get.assert_called_once_with(
            "rest/api/3/issue/TEST-123/comment/10001"
        )

    def test_edit_comment_media_lookup_failure_still_edits(self, comments_mixin):
        """A failed lookup does not block the edit."""
        comments_mixin.jira.get = Mock(side_effect=ValueError("boom"))
        comments_mixin._put_api3 = Mock(
            return_value={
                "id": "10001",
                "body": "new text",
                "updated": "2024-01-01T12:00:00.000+0000",
                "author": {"displayName": "John Doe"},
            }
        )

        result = comments_mixin.edit_comment("TEST-123", "10001", "new text")

        assert result["id"] == "10001"
        comments_mixin._put_api3.assert_called_once()

    def test_markdown_to_jira_cloud(self, comments_mixin):
        """Test _markdown_to_jira returns ADF dict on Cloud."""
        result = comments_mixin._markdown_to_jira("Markdown text")
        # Cloud config → ADF dict
        assert isinstance(result, dict)
        assert result["version"] == 1
        assert result["type"] == "doc"
        comments_mixin.preprocessor.markdown_to_jira.assert_not_called()

    def test_markdown_to_jira_cloud_links_issue_keys(self, comments_mixin):
        """Cloud ADF links bare Jira issue keys to the configured Jira site."""
        result = comments_mixin._markdown_to_jira("Blocked by PROJ-123.")
        assert isinstance(result, dict)
        para = result["content"][0]
        link_node = next(n for n in para["content"] if n.get("text") == "PROJ-123")
        link_mark = next(m for m in link_node["marks"] if m["type"] == "link")
        assert (
            link_mark["attrs"]["href"] == "https://test.atlassian.net/browse/PROJ-123"
        )

    def test_markdown_to_jira_cloud_empty(self, comments_mixin):
        """Test _markdown_to_jira with empty text on Cloud returns ADF."""
        result = comments_mixin._markdown_to_jira("")
        assert isinstance(result, dict)
        assert result["version"] == 1
        comments_mixin.preprocessor.markdown_to_jira.assert_not_called()

    # --- Server/DC path tests ---

    @pytest.fixture
    def server_comments_mixin(self, jira_config_factory):
        """Create a CommentsMixin configured for Server/DC."""
        config = jira_config_factory(url="https://jira.example.com")
        mixin = CommentsMixin(config=config)
        mixin.jira = Mock()
        mixin.preprocessor = Mock()
        mixin.preprocessor.markdown_to_jira = Mock(return_value="h1. Hello")
        mixin._clean_text = Mock(side_effect=lambda x: x)
        return mixin

    def test_markdown_to_jira_server_returns_string(self, server_comments_mixin):
        """Server/DC path returns wiki markup string."""
        result = server_comments_mixin._markdown_to_jira("# Hello")
        assert isinstance(result, str)
        assert result == "h1. Hello"
        server_comments_mixin.preprocessor.markdown_to_jira.assert_called_once()

    def test_add_comment_server_sends_string(self, server_comments_mixin):
        """Server/DC add_comment sends wiki markup string to API."""
        server_comments_mixin.jira.issue_add_comment.return_value = {
            "id": "10001",
            "body": "h1. Hello",
            "created": "2024-01-01T10:00:00.000+0000",
            "author": {"displayName": "Test User"},
        }
        result = server_comments_mixin.add_comment("TEST-123", "# Hello")
        call_args = server_comments_mixin.jira.issue_add_comment.call_args
        comment_arg = call_args[0][1]
        assert isinstance(comment_arg, str)
        assert result["body"] == "h1. Hello"

    def test_edit_comment_server_sends_string(self, server_comments_mixin):
        """Server/DC edit_comment sends wiki markup string to API."""
        server_comments_mixin.jira.issue_edit_comment.return_value = {
            "id": "10001",
            "body": "h1. Updated",
            "updated": "2024-01-01T11:00:00.000+0000",
            "author": {"displayName": "Test User"},
        }
        server_comments_mixin.preprocessor.markdown_to_jira.return_value = "h1. Updated"
        result = server_comments_mixin.edit_comment("TEST-123", "10001", "# Updated")
        call_args = server_comments_mixin.jira.issue_edit_comment.call_args
        comment_arg = call_args[0][2]
        assert isinstance(comment_arg, str)
        assert result["body"] == "h1. Updated"

    # --- ServiceDesk API (internal/public comments) tests ---

    SERVICEDESK_COMMENT_RESPONSE = {
        "id": 10001,
        "body": "Test comment",
        "public": True,
        "created": {
            "iso8601": "2024-01-01T10:00:00.000+0000",
            "jira": "2024-01-01T10:00:00.000+0000",
            "friendly": "Today 10:00 AM",
            "epochMillis": 1704099600000,
        },
        "author": {
            "accountId": "test-id",
            "displayName": "Test User",
        },
    }

    def test_add_comment_servicedesk_public(self, comments_mixin):
        """public=True routes through ServiceDesk API."""
        response = {**self.SERVICEDESK_COMMENT_RESPONSE, "public": True}
        comments_mixin.jira.post.return_value = response

        result = comments_mixin.add_comment("TEST-123", "Test comment", public=True)

        comments_mixin.jira.post.assert_called_once()
        call_args = comments_mixin.jira.post.call_args
        assert "rest/servicedeskapi/request/TEST-123/comment" in str(call_args)
        assert call_args[1]["data"] == {
            "body": "Test comment",
            "public": True,
        }
        # Verify experimental header is included
        headers = call_args[1]["headers"]
        assert headers["X-ExperimentalApi"] == "opt-in"
        assert result["public"] is True
        assert result["id"] == "10001"
        assert result["author"] == "Test User"

    def test_add_comment_servicedesk_internal(self, comments_mixin):
        """public=False routes through ServiceDesk API as internal."""
        response = {**self.SERVICEDESK_COMMENT_RESPONSE, "public": False}
        comments_mixin.jira.post.return_value = response

        result = comments_mixin.add_comment("TEST-123", "Internal note", public=False)

        call_args = comments_mixin.jira.post.call_args
        assert call_args[1]["data"] == {
            "body": "Internal note",
            "public": False,
        }
        assert result["public"] is False

    def test_add_comment_servicedesk_cloud(self, comments_mixin):
        """public=True on Cloud uses ServiceDesk API, not ADF/v3."""
        response = {**self.SERVICEDESK_COMMENT_RESPONSE}
        comments_mixin.jira.post.return_value = response
        comments_mixin._post_api3 = Mock()

        comments_mixin.add_comment("TEST-123", "Test", public=True)

        # ServiceDesk path should use jira.post, NOT _post_api3
        comments_mixin.jira.post.assert_called_once()
        comments_mixin._post_api3.assert_not_called()

    def test_add_comment_servicedesk_403(self, comments_mixin):
        """public=True on non-JSM project gives clear 403 error."""
        comments_mixin.jira.post.side_effect = Exception("403 Client Error: Forbidden")

        with pytest.raises(Exception, match="not a JSM service desk issue"):
            comments_mixin.add_comment("TEST-123", "Test", public=True)

    def test_add_servicedesk_comment_404_is_strict(self, comments_mixin):
        """The ServiceDesk helper keeps raising its 404 error."""
        comments_mixin.config.url = "https://dc.example.com"
        comments_mixin.jira.post.side_effect = Exception("404 Client Error: Not Found")

        with pytest.raises(Exception, match="not a JSM service desk issue"):
            comments_mixin._add_servicedesk_comment("TEST-123", "Test", public=True)

    def test_add_comment_servicedesk_failure_never_reaches_jira(self, comments_mixin):
        """A failed internal-comment request must not become an ordinary one.

        Falling through to the normal Jira comment path could publish the text to
        the customer portal, so the request has to fail instead.
        """
        comments_mixin.jira.post.side_effect = HTTPError(response=Mock(status_code=404))
        comments_mixin._post_api3 = Mock()
        comments_mixin.jira.issue_add_comment = Mock()

        with pytest.raises(Exception, match="ServiceDesk|JSM service desk"):
            comments_mixin.add_comment("TEST-123", "Internal note", public=False)

        comments_mixin._post_api3.assert_not_called()
        comments_mixin.jira.issue_add_comment.assert_not_called()

    def test_add_comment_public_with_visibility_raises(self, comments_mixin):
        """public + visibility together raises ValueError."""
        with pytest.raises(ValueError, match="Cannot use both"):
            comments_mixin.add_comment(
                "TEST-123",
                "Test",
                visibility={"type": "group", "value": "jira-users"},
                public=True,
            )

    def test_add_comment_public_none_uses_jira_api(self, comments_mixin):
        """public=None (default) uses normal Jira API path."""
        mock_response = {
            "id": "10001",
            "body": "Normal comment",
            "created": "2024-01-01T10:00:00.000+0000",
            "author": {"displayName": "John Doe"},
        }
        comments_mixin._post_api3 = Mock(return_value=mock_response)

        result = comments_mixin.add_comment("TEST-123", "Normal comment")

        # Should go through normal Jira path (ADF on Cloud)
        comments_mixin._post_api3.assert_called_once()
        # ServiceDesk post should NOT be called
        comments_mixin.jira.post.assert_not_called()
        assert result["id"] == "10001"


class TestInternalCommentPublicParam:
    """Regression tests for add_comment public parameter (internal comments).

    Regression for https://github.com/sooperset/mcp-atlassian/issues/716
    Feature was requested: make comment internal (public: false) via JSM API.
    Already implemented: add_comment(public=False) routes through
    _add_servicedesk_comment which posts to rest/servicedeskapi/request/.../comment.
    """

    SERVICEDESK_COMMENT_RESPONSE = {
        "id": 10001,
        "body": "Test comment",
        "public": True,
        "created": {
            "iso8601": "2024-01-01T10:00:00.000+0000",
            "jira": "2024-01-01T10:00:00.000+0000",
            "friendly": "Today 10:00 AM",
            "epochMillis": 1704099600000,
        },
        "author": {
            "accountId": "test-id",
            "displayName": "Test User",
        },
    }

    @pytest.fixture
    def comments_mixin(self, jira_client):
        """Create a CommentsMixin instance with mocked dependencies."""
        mixin = CommentsMixin(config=jira_client.config)
        mixin.jira = jira_client.jira
        mixin.preprocessor = Mock()
        mixin.preprocessor.markdown_to_jira = Mock(
            return_value="*This* is _Jira_ formatted"
        )
        mixin._clean_text = Mock(side_effect=lambda x: x)
        return mixin

    def test_public_false_calls_servicedesk_comment(self, comments_mixin):
        """add_comment(public=False) routes through _add_servicedesk_comment."""
        captured: list[tuple] = []
        original = comments_mixin._add_servicedesk_comment

        def spy(*args, **kwargs):
            captured.append((args, kwargs))
            return original(*args, **kwargs)

        comments_mixin._add_servicedesk_comment = spy
        response = {**self.SERVICEDESK_COMMENT_RESPONSE, "public": False}
        comments_mixin.jira.post.return_value = response

        comments_mixin.add_comment("ISSUE-1", "Internal note", public=False)

        assert len(captured) == 1
        assert captured[0][0] == ("ISSUE-1", "Internal note", False)  # noqa: FBT003

    def test_public_true_calls_servicedesk_comment(self, comments_mixin):
        """add_comment(public=True) routes through _add_servicedesk_comment."""
        captured: list[tuple] = []
        original = comments_mixin._add_servicedesk_comment

        def spy(*args, **kwargs):
            captured.append((args, kwargs))
            return original(*args, **kwargs)

        comments_mixin._add_servicedesk_comment = spy
        response = {**self.SERVICEDESK_COMMENT_RESPONSE, "public": True}
        comments_mixin.jira.post.return_value = response

        comments_mixin.add_comment("ISSUE-1", "Customer reply", public=True)

        assert len(captured) == 1
        assert captured[0][0] == ("ISSUE-1", "Customer reply", True)  # noqa: FBT003

    def test_public_none_does_not_call_servicedesk_comment(self, comments_mixin):
        """add_comment(public=None default) does NOT call _add_servicedesk_comment."""
        captured: list[tuple] = []

        def spy(*args, **kwargs):
            captured.append((args, kwargs))

        comments_mixin._add_servicedesk_comment = spy
        mock_response = {
            "id": "10001",
            "body": "Normal comment",
            "created": "2024-01-01T10:00:00.000+0000",
            "author": {"displayName": "John Doe"},
        }
        comments_mixin._post_api3 = Mock(return_value=mock_response)

        comments_mixin.add_comment("ISSUE-1", "text")

        assert len(captured) == 0


class TestInternalOnlyProjectsGuard:
    """Tests for the JIRA_INTERNAL_ONLY_PROJECTS server-side guard.

    Covers issue #1: add_comment must reject anything but an explicit
    public=False on a listed project, and edit_comment must reject edits
    to a currently-public comment on a listed project. The env var is
    opt-in: an unlisted project (or the default empty config used by the
    `comments_mixin`/`mixin` fixtures elsewhere in this file) must see
    zero behavior change.
    """

    @pytest.fixture
    def guarded_mixin(self, jira_config_factory):
        """CommentsMixin with 'CC' configured as an internal-only project."""
        config = jira_config_factory(internal_only_projects=frozenset({"CC"}))
        mixin = CommentsMixin(config=config)
        mixin.jira = Mock()
        mixin.jira.issue.side_effect = _issue_in_own_project
        mixin.jira.issue_get_comment.side_effect = lambda key, cid: {
            "self": f"https://jira.example.test/rest/api/2/issue/10/comment/{cid}"
        }
        mixin.jira.default_headers = {}
        mixin.preprocessor = Mock()
        mixin.preprocessor.markdown_to_jira = Mock(return_value="formatted")
        mixin._clean_text = Mock(side_effect=lambda x: x)
        return mixin

    # --- add_comment ---

    def test_add_comment_unlisted_project_unaffected(self, guarded_mixin):
        """A project not in JIRA_INTERNAL_ONLY_PROJECTS sees no behavior
        change: public=None (the API default, i.e. public) still goes
        through normally."""
        guarded_mixin._post_api3 = Mock(
            return_value={
                "id": "1",
                "body": "hi",
                "created": "2024-01-01T10:00:00.000+0000",
                "author": {"displayName": "A"},
            }
        )
        result = guarded_mixin.add_comment("TEST-123", "hi")
        guarded_mixin._post_api3.assert_called_once()
        guarded_mixin.jira.post.assert_not_called()
        assert result["id"] == "1"

    def test_add_comment_internal_only_rejects_public_true(self, guarded_mixin):
        """Listed project + public=True is rejected."""
        with pytest.raises(ValueError, match="internal-only"):
            guarded_mixin.add_comment("CC-1", "Client update", public=True)
        guarded_mixin.jira.post.assert_not_called()

    def test_add_comment_internal_only_rejects_public_absent(self, guarded_mixin):
        """Listed project + public omitted (defaults to public) is rejected."""
        with pytest.raises(ValueError, match="internal-only"):
            guarded_mixin.add_comment("CC-1", "Client update")
        guarded_mixin.jira.post.assert_not_called()

    def test_add_comment_internal_only_accepts_public_false(self, guarded_mixin):
        """Listed project + public=False passes through untouched."""
        guarded_mixin.jira.post.return_value = {
            "id": 1,
            "body": "Internal note",
            "public": False,
            "created": {"iso8601": "2024-01-01T10:00:00.000+0000"},
            "author": {"displayName": "A"},
        }
        result = guarded_mixin.add_comment("CC-1", "Internal note", public=False)
        guarded_mixin.jira.post.assert_called_once()
        assert result["public"] is False

    @pytest.mark.parametrize("status_code", [403, 404, 500])
    def test_add_comment_internal_only_failure_never_reaches_jira(
        self, guarded_mixin, status_code
    ):
        """An internal comment must never be downgraded to an ordinary one.

        Whatever the ServiceDesk API answers, falling through to the normal Jira
        comment path could publish the text to the customer portal, so the
        request has to fail instead.
        """
        guarded_mixin.jira.post.side_effect = HTTPError(
            response=Mock(status_code=status_code)
        )
        guarded_mixin._post_api3 = Mock()
        guarded_mixin.jira.issue_add_comment = Mock()

        with pytest.raises(Exception, match="ServiceDesk|JSM service desk"):
            guarded_mixin.add_comment("CC-1", "Internal note", public=False)

        guarded_mixin.jira.post.assert_called_once()
        guarded_mixin._post_api3.assert_not_called()
        guarded_mixin.jira.issue_add_comment.assert_not_called()

    def test_add_comment_internal_only_case_insensitive_project_match(
        self, guarded_mixin
    ):
        """Project key matching is case-insensitive on both sides."""
        with pytest.raises(ValueError, match="internal-only"):
            guarded_mixin.add_comment("cc-1", "Client update", public=True)

    @pytest.mark.parametrize(
        "padded_key",
        [
            " CC-1",  # leading space
            "\tCC-1",  # leading tab
            "CC -1",  # space before the dash
            " cc-1 ",  # padded + lowercase
            "C\u200bC-1",  # zero-width space inside the project key
            "\ufeffCC-1",  # BOM before the project key
        ],
    )
    def test_add_comment_internal_only_whitespace_padded_key_still_guarded(
        self, guarded_mixin, padded_key
    ):
        """Whitespace-padded issue keys must NOT bypass the guard.

        The guard normalizes its own input: config keys are stripped at
        parse time, and the issue key is normalized (around the whole key
        AND around the extracted project segment) at check time. Pins
        the whitespace and invisible-character bypass classes.
        """
        with pytest.raises(ValueError, match="internal-only"):
            guarded_mixin.add_comment(padded_key, "Client update", public=True)

    @pytest.mark.parametrize("issue_key", [" CC-1", "CC%2D1", "%43C-1"])
    def test_edit_comment_internal_only_noncanonical_key_still_guarded(
        self, guarded_mixin, issue_key
    ):
        """The edit guard accounts for input and request URL normalization."""
        guarded_mixin.jira.get.return_value = {"id": "5", "public": True}
        guarded_mixin._put_api3 = Mock()
        with pytest.raises(ValueError, match="PUBLIC"):
            guarded_mixin.edit_comment(issue_key, "5", "Updated text")
        guarded_mixin.jira.get.assert_called_once()
        guarded_mixin._put_api3.assert_not_called()

    # --- edit_comment ---

    def test_edit_comment_unlisted_project_skips_visibility_fetch(self, guarded_mixin):
        """An unlisted project never pays the extra ServiceDesk lookup."""
        guarded_mixin._put_api3 = Mock(
            return_value={
                "id": "1",
                "body": "updated",
                "updated": "2024-01-01T10:00:00.000+0000",
                "author": {"displayName": "A"},
            }
        )
        result = guarded_mixin.edit_comment("TEST-1", "1", "updated")
        # The media-preservation read is expected; the ServiceDesk lookup is not.
        assert not [
            call
            for call in guarded_mixin.jira.get.call_args_list
            if "servicedeskapi" in str(call)
        ]
        guarded_mixin._put_api3.assert_called_once()
        assert result["id"] == "1"

    def test_edit_comment_internal_only_rejects_public_comment(self, guarded_mixin):
        """Listed project + currently-public target comment is rejected."""
        guarded_mixin.config.url = "https://dc.example.com"
        guarded_mixin.jira.get.return_value = {"id": "5", "public": True}
        with pytest.raises(ValueError, match="PUBLIC"):
            guarded_mixin.edit_comment("CC-1", "5", "Updated text")
        guarded_mixin.jira.get.assert_called_once()
        call_args = guarded_mixin.jira.get.call_args
        assert "rest/servicedeskapi/request/CC-1/comment/5" in str(call_args)

    def test_edit_comment_internal_only_accepts_internal_comment(self, guarded_mixin):
        """Listed project + currently-internal target comment passes through."""
        guarded_mixin.jira.get.return_value = {"id": "5", "public": False}
        guarded_mixin._put_api3 = Mock(
            return_value={
                "id": "5",
                "body": "updated",
                "updated": "2024-01-01T10:00:00.000+0000",
                "author": {"displayName": "A"},
            }
        )
        result = guarded_mixin.edit_comment("CC-1", "5", "Updated text")
        servicedesk_calls = [
            call
            for call in guarded_mixin.jira.get.call_args_list
            if "servicedeskapi" in str(call)
        ]
        assert len(servicedesk_calls) == 1
        guarded_mixin._put_api3.assert_called_once()
        assert result["id"] == "5"

    def test_edit_comment_internal_only_visibility_lookup_fails_closed(
        self, guarded_mixin
    ):
        """If the ServiceDesk visibility lookup errors, the edit is refused
        rather than silently allowed through (fail closed)."""
        guarded_mixin.jira.get.side_effect = Exception("500 Server Error")
        with pytest.raises(Exception, match="Could not verify"):
            guarded_mixin.edit_comment("CC-1", "5", "Updated text")

    @pytest.mark.parametrize("public", [None, 0, 1, "false", []])
    def test_edit_comment_internal_only_non_boolean_visibility_fails_closed(
        self, guarded_mixin, public
    ):
        """Only a real boolean false proves that a comment is internal."""
        response = {"id": "5"}
        if public is not None:
            response["public"] = public
        guarded_mixin.jira.get.return_value = response
        with pytest.raises(ValueError, match="PUBLIC"):
            guarded_mixin.edit_comment("CC-1", "5", "Updated text")

    # --- delete_comment ---

    def test_delete_comment_internal_only_rejects_public_comment(self, guarded_mixin):
        """Removing a customer-visible comment changes the portal view too."""
        guarded_mixin.jira.get.return_value = {"id": "5", "public": True}
        guarded_mixin._delete_api3 = Mock()
        with pytest.raises(ValueError, match="PUBLIC"):
            guarded_mixin.delete_comment("CC-1", "5")
        guarded_mixin._delete_api3.assert_not_called()

    def test_delete_comment_internal_only_accepts_internal_comment(self, guarded_mixin):
        """An internal note in a guarded project may still be deleted."""
        guarded_mixin.jira.get.return_value = {"id": "5", "public": False}
        guarded_mixin._delete_api3 = Mock(return_value=None)
        assert guarded_mixin.delete_comment("CC-1", "5") is True
        guarded_mixin._delete_api3.assert_called_once_with("issue/CC-1/comment/5")

    def test_delete_comment_unlisted_project_unaffected(self, guarded_mixin):
        """An unlisted project pays no ServiceDesk round-trip and deletes."""
        guarded_mixin._delete_api3 = Mock(return_value=None)
        assert guarded_mixin.delete_comment("TEST-1", "5") is True
        guarded_mixin.jira.get.assert_not_called()

    # --- add_comment_with_media ---

    def test_media_comment_internal_only_is_rejected(self, guarded_mixin):
        """Inline-media comments post as customer-visible ADF, so the guard
        must block them on a listed project before anything is uploaded."""
        guarded_mixin.upload_attachment_from_content = Mock()
        with pytest.raises(ValueError, match="internal-only"):
            guarded_mixin.add_comment_with_media(
                "CC-1", "see ![shot](media:0)", [{"filename": "s.png", "content": b"x"}]
            )
        guarded_mixin.upload_attachment_from_content.assert_not_called()

    def test_media_comment_unlisted_project_unaffected(self, guarded_mixin):
        """An unlisted project keeps working exactly as before."""
        guarded_mixin.upload_attachment_from_content = Mock(
            return_value={"success": True, "id": "42"}
        )
        guarded_mixin.get_attachment_media_id = Mock(return_value="uuid-1")
        guarded_mixin._post_api3 = Mock(
            return_value={
                "id": "1",
                "body": {"version": 1, "type": "doc", "content": []},
                "created": "2024-01-01T10:00:00.000+0000",
                "author": {"displayName": "A"},
            }
        )
        result = guarded_mixin.add_comment_with_media(
            "TEST-1", "see ![shot](media:0)", [{"filename": "s.png", "content": b"x"}]
        )
        assert result["embedded"][0]["media_id"] == "uuid-1"

    def test_media_comment_on_guarded_non_request_is_marked_internal(
        self, guarded_mixin
    ):
        """An issue that is no JSM request takes the comment, marked internal,
        as add_comment does when public is omitted."""
        guarded_mixin.jira.get.side_effect = HTTPError(response=Mock(status_code=404))
        guarded_mixin.upload_attachment_from_content = Mock(
            return_value={"success": True, "id": "42"}
        )
        guarded_mixin.get_attachment_media_id = Mock(return_value="uuid-1")
        guarded_mixin._post_api3 = Mock(return_value={"id": "1", "author": {}})

        guarded_mixin.add_comment_with_media(
            "CC-1", "see ![shot](media:0)", [{"filename": "s.png", "content": b"x"}]
        )

        assert guarded_mixin._post_api3.call_args.args[1]["properties"] == [
            {"key": "sd.public.comment", "value": {"internal": True}}
        ]

    def test_media_edit_internal_only_rejects_public_comment(self, guarded_mixin):
        """Editing a public comment with media hits the same guard as
        edit_comment, before anything is uploaded."""
        guarded_mixin.jira.get.return_value = {"id": "5", "public": True}
        guarded_mixin.upload_attachment_from_content = Mock()
        with pytest.raises(ValueError, match="PUBLIC"):
            guarded_mixin.add_comment_with_media(
                "CC-1",
                "see ![shot](media:0)",
                [{"filename": "s.png", "content": b"x"}],
                comment_id="5",
            )
        guarded_mixin.upload_attachment_from_content.assert_not_called()

    def test_media_edit_puts_to_the_existing_comment(self, guarded_mixin):
        """With comment_id the ADF body replaces that comment via PUT."""
        guarded_mixin.upload_attachment_from_content = Mock(
            return_value={"success": True, "id": "42"}
        )
        guarded_mixin.get_attachment_media_id = Mock(return_value="uuid-1")
        guarded_mixin._post_api3 = Mock()
        guarded_mixin._put_api3 = Mock(
            return_value={
                "id": "5",
                "body": {"version": 1, "type": "doc", "content": []},
                "updated": "2024-01-01T10:00:00.000+0000",
                "author": {"displayName": "A"},
            }
        )
        result = guarded_mixin.add_comment_with_media(
            "TEST-1",
            "see ![shot](media:0)",
            [{"filename": "s.png", "content": b"x"}],
            comment_id="5",
        )
        assert guarded_mixin._put_api3.call_args.args[0] == "issue/TEST-1/comment/5"
        guarded_mixin._post_api3.assert_not_called()
        assert result["comment"]["id"] == "5"
        assert "updated" in result["comment"]


class TestInternalOnlyNonRequestIssues:
    """A guarded project may also hold issues that are not JSM requests.

    JIRA_INTERNAL_ONLY_PROJECTS names a project, but only a customer
    request has a portal view. An agent-created Task or Sub-task in the
    same project has none while it stays a non-request, and the ServiceDesk
    comment API does not exist for it — so enforcing the guard there left
    no way to comment on it at all.
    """

    @pytest.fixture
    def guarded_mixin(self, jira_config_factory):
        """CommentsMixin with 'CC' configured as an internal-only project."""
        config = jira_config_factory(internal_only_projects=frozenset({"CC"}))
        mixin = CommentsMixin(config=config)
        mixin.jira = Mock()
        mixin.jira.issue.side_effect = _issue_in_own_project
        mixin.jira.issue_get_comment.side_effect = lambda key, cid: {
            "self": f"https://jira.example.test/rest/api/2/issue/10/comment/{cid}"
        }
        mixin.jira.default_headers = {}
        mixin.preprocessor = Mock()
        mixin.preprocessor.markdown_to_jira = Mock(return_value="formatted")
        mixin._clean_text = Mock(side_effect=lambda x: x)
        mixin._post_api3 = Mock(
            return_value={
                "id": "1",
                "body": "note",
                "created": "2024-01-01T10:00:00.000+0000",
                "author": {"displayName": "A"},
            }
        )
        return mixin

    @staticmethod
    def _not_a_request(guarded_mixin) -> None:
        """Make the request lookup answer 404 (definitely not a request)."""
        guarded_mixin.jira.get.side_effect = HTTPError(response=Mock(status_code=404))

    @pytest.mark.parametrize("public", [None, False])
    def test_non_request_issue_posts_via_ordinary_path(self, guarded_mixin, public):
        """A non-request issue takes an internal note through the ordinary path.

        The ServiceDesk comment API does not exist for a non-request, so the
        comment posts as an ordinary one carrying the internal-note property
        (see TestInternalNoteOnNonRequest). Before the exemption an omitted
        public was rejected outright, while public=False failed against the
        missing ServiceDesk endpoint — leaving no way in.
        """
        self._not_a_request(guarded_mixin)
        result = guarded_mixin.add_comment("CC-1", "note", public=public)
        guarded_mixin._post_api3.assert_called_once()
        guarded_mixin.jira.post.assert_not_called()
        assert result["id"] == "1"

    def test_non_request_public_true_is_rejected(self, guarded_mixin):
        """public=True asks for a customer-visible comment, which the project
        forbids; failing is clearer than posting it internal or public."""
        self._not_a_request(guarded_mixin)
        with pytest.raises(ValueError, match="internal-only"):
            guarded_mixin.add_comment("CC-1", "note", public=True)
        guarded_mixin._post_api3.assert_not_called()
        guarded_mixin.jira.post.assert_not_called()

    def test_restricted(self, guarded_mixin):
        """A non-request issue can use ordinary Jira visibility restrictions."""
        self._not_a_request(guarded_mixin)
        visibility = {"type": "group", "value": "jira-users"}

        result = guarded_mixin.add_comment("CC-1", "note", visibility=visibility)

        guarded_mixin._post_api3.assert_called_once()
        data = guarded_mixin._post_api3.call_args.args[1]
        assert data["visibility"] == visibility
        assert data["properties"] == INTERNAL_NOTE_PROPERTIES
        guarded_mixin.jira.post.assert_not_called()
        assert result["id"] == "1"

    def test_request_issue_still_guarded(self, guarded_mixin):
        """A genuine customer request keeps the guard."""
        guarded_mixin.jira.get.return_value = {"issueId": "10001"}
        with pytest.raises(ValueError, match="internal-only"):
            guarded_mixin.add_comment("CC-1", "Client update", public=True)
        guarded_mixin._post_api3.assert_not_called()
        guarded_mixin.jira.post.assert_not_called()

    @pytest.mark.parametrize("status_code", [401, 403, 429, 500, 503])
    def test_lookup_failure_keeps_guard(self, guarded_mixin, status_code):
        """Anything short of a definite 404 fails closed."""
        guarded_mixin.jira.get.side_effect = HTTPError(
            response=Mock(status_code=status_code)
        )
        with pytest.raises(ValueError, match="internal-only"):
            guarded_mixin.add_comment("CC-1", "Client update", public=True)
        guarded_mixin._post_api3.assert_not_called()

    def test_lookup_non_http_error_keeps_guard(self, guarded_mixin):
        """A transport error is not evidence that the issue is unguarded."""
        guarded_mixin.jira.get.side_effect = Exception("connection reset")
        with pytest.raises(ValueError, match="internal-only"):
            guarded_mixin.add_comment("CC-1", "Client update", public=True)

    @pytest.mark.parametrize("response", [{}, {"issueId": None}, "not a dict", None])
    def test_lookup_unexpected_body_keeps_guard(self, guarded_mixin, response):
        """An unrecognisable response is not proof of a non-request."""
        guarded_mixin.jira.get.return_value = response
        with pytest.raises(ValueError, match="internal-only"):
            guarded_mixin.add_comment("CC-1", "Client update", public=True)

    @pytest.mark.parametrize(
        "issue_key",
        [
            " CC-1",
            "\tCC-1",
            "CC -1",
            " cc-1 ",
            "C\u200bC-1",
            "\ufeffCC-1",
            "CC-1-2",
            "CC-1/../../PROJ-2",
            "CC-1?comment=public",
            "CC-1#comment",
            "CC%2D1",
            "%43C-1",
            "%43%43%2D1",
        ],
    )
    @pytest.mark.parametrize("public", [None, True, False])
    def test_noncanonical_guarded_key_never_uses_404_fallback(
        self, guarded_mixin, issue_key, public
    ):
        """A 404 for a malformed spelling cannot relax the project guard."""
        self._not_a_request(guarded_mixin)
        guarded_mixin.jira.issue_add_comment = Mock()

        with pytest.raises(ValueError, match="not canonical"):
            guarded_mixin.add_comment(issue_key, "note", public=public)

        guarded_mixin.jira.get.assert_not_called()
        guarded_mixin._post_api3.assert_not_called()
        guarded_mixin.jira.post.assert_not_called()
        guarded_mixin.jira.issue_add_comment.assert_not_called()

    def test_unlisted_project_pays_no_lookup(self, guarded_mixin):
        """Projects outside the setting never pay the extra round-trip."""
        guarded_mixin.add_comment("TEST-1", "note")
        guarded_mixin.jira.get.assert_not_called()


class TestPublicOnUnlistedProjects:
    """`public` on a project outside JIRA_INTERNAL_ONLY_PROJECTS.

    Since #1748 an explicit `public` always routed to the ServiceDesk API,
    so on an issue that is not a JSM customer request the call errored where
    it used to post an ordinary comment. A definite non-request takes the
    ordinary path (public=False adds the internal-note property, see
    TestInternalNoteOnNonRequest); anything else keeps the ServiceDesk path
    with no fallback.
    """

    ORDINARY_RESPONSE = {
        "id": "1",
        "body": "note",
        "created": "2024-01-01T10:00:00.000+0000",
        "author": {"displayName": "A"},
    }

    @pytest.fixture
    def mixin(self, jira_config_factory):
        mixin = CommentsMixin(config=jira_config_factory())
        mixin.jira = Mock()
        mixin.jira.default_headers = {}
        mixin.jira.issue_add_comment = Mock()
        mixin.preprocessor = Mock()
        mixin.preprocessor.markdown_to_jira = Mock(return_value="formatted")
        mixin._clean_text = Mock(side_effect=lambda x: x)
        mixin._post_api3 = Mock(return_value=self.ORDINARY_RESPONSE)
        return mixin

    @staticmethod
    def _lookup_url(mixin) -> str:
        return mixin.jira.get.call_args.args[0]

    @pytest.mark.parametrize("public", [True, False])
    def test_non_request_posts_ordinary_comment(self, mixin, public):
        """A definite 404 drops `public` and uses the ordinary path."""
        mixin.jira.get.side_effect = HTTPError(response=Mock(status_code=404))

        result = mixin.add_comment("TEST-1", "note", public=public)

        mixin.jira.get.assert_called_once()
        assert self._lookup_url(mixin) == "rest/servicedeskapi/request/TEST-1"
        mixin._post_api3.assert_called_once()
        mixin.jira.post.assert_not_called()
        assert result["id"] == "1"

    def test_non_request_applies_visibility(self, mixin):
        """With `public` dropped, `visibility` restricts the ordinary comment."""
        mixin.jira.get.side_effect = HTTPError(response=Mock(status_code=404))
        visibility = {"type": "role", "value": "Developers"}

        mixin.add_comment("TEST-1", "note", visibility=visibility, public=False)

        mixin._post_api3.assert_called_once()
        assert mixin._post_api3.call_args.args[1]["visibility"] == visibility
        mixin.jira.post.assert_not_called()

    def test_request_public_false_uses_servicedesk(self, mixin):
        """A confirmed request keeps the ServiceDesk path."""
        mixin.jira.get.return_value = {"issueId": "10001"}
        mixin.jira.post.return_value = {
            "id": 7,
            "body": "Internal note",
            "public": False,
            "created": {"iso8601": "2024-01-01T10:00:00.000+0000"},
            "author": {"displayName": "A"},
        }

        result = mixin.add_comment("TEST-1", "Internal note", public=False)

        mixin.jira.post.assert_called_once()
        assert mixin.jira.post.call_args.args[0] == (
            "rest/servicedeskapi/request/TEST-1/comment"
        )
        assert mixin.jira.post.call_args.kwargs["data"] == {
            "body": "Internal note",
            "public": False,
        }
        mixin._post_api3.assert_not_called()
        assert result["public"] is False

    @pytest.mark.parametrize("status_code", [403, 404, 500])
    def test_request_servicedesk_failure_never_falls_back(self, mixin, status_code):
        """A failed ServiceDesk call on a request never becomes ordinary."""
        mixin.jira.get.return_value = {"issueId": "10001"}
        mixin.jira.post.side_effect = HTTPError(response=Mock(status_code=status_code))

        with pytest.raises(Exception, match="ServiceDesk|JSM service desk"):
            mixin.add_comment("TEST-1", "Internal note", public=False)

        mixin._post_api3.assert_not_called()
        mixin.jira.issue_add_comment.assert_not_called()

    def test_request_public_with_visibility_still_raises(self, mixin):
        """The public + visibility conflict is unchanged for real requests."""
        mixin.jira.get.return_value = {"issueId": "10001"}
        with pytest.raises(ValueError, match="Cannot use both"):
            mixin.add_comment(
                "TEST-1",
                "note",
                visibility={"type": "group", "value": "jira-users"},
                public=False,
            )
        mixin.jira.post.assert_not_called()
        mixin._post_api3.assert_not_called()

    @pytest.mark.parametrize(
        "lookup_error",
        [
            HTTPError(response=Mock(status_code=403)),
            HTTPError(response=Mock(status_code=500)),
            Exception("connection reset"),
        ],
    )
    def test_inconclusive_lookup_fails_closed(self, mixin, lookup_error):
        """Anything short of a definite 404 keeps the ServiceDesk path."""
        mixin.jira.get.side_effect = lookup_error
        mixin.jira.post.side_effect = HTTPError(response=Mock(status_code=404))

        with pytest.raises(Exception, match="ServiceDesk|JSM service desk"):
            mixin.add_comment("TEST-1", "Internal note", public=False)

        mixin.jira.post.assert_called_once()
        mixin._post_api3.assert_not_called()
        mixin.jira.issue_add_comment.assert_not_called()

    @pytest.mark.parametrize("response", [{}, {"issueId": None}, "not a dict", None])
    def test_unexpected_lookup_body_fails_closed(self, mixin, response):
        """An unrecognisable lookup response is not proof of a non-request."""
        mixin.jira.get.return_value = response
        mixin.jira.post.side_effect = HTTPError(response=Mock(status_code=404))

        with pytest.raises(Exception, match="ServiceDesk|JSM service desk"):
            mixin.add_comment("TEST-1", "Internal note", public=False)

        mixin._post_api3.assert_not_called()

    @pytest.mark.parametrize("issue_key", ["test-1", " TEST-1", "TEST%2D1"])
    def test_noncanonical_key_skips_lookup_and_keeps_servicedesk(
        self, mixin, issue_key
    ):
        """A 404 for a non-canonical spelling would not prove a non-request,
        so such keys are not probed and keep the ServiceDesk routing."""
        mixin.jira.post.side_effect = HTTPError(response=Mock(status_code=404))

        with pytest.raises(Exception, match="ServiceDesk|JSM service desk"):
            mixin.add_comment(issue_key, "Internal note", public=False)

        mixin.jira.get.assert_not_called()
        mixin._post_api3.assert_not_called()

    def test_public_none_pays_no_lookup(self, mixin):
        """An ordinary comment never makes the extra request lookup."""
        result = mixin.add_comment("TEST-1", "note")

        mixin.jira.get.assert_not_called()
        mixin.jira.post.assert_not_called()
        mixin._post_api3.assert_called_once()
        assert result["id"] == "1"


INTERNAL_NOTE_PROPERTIES = [{"key": "sd.public.comment", "value": {"internal": True}}]


class TestInternalNoteOnNonRequest:
    """Which comments on a non-request carry the internal-note property.

    Jira stores an ordinary comment with jsdPublic true, so in a JSM project
    it shows on the portal once the issue gets a request type. The
    sd.public.comment property keeps an intended-internal comment internal.
    """

    ORDINARY_RESPONSE = TestPublicOnUnlistedProjects.ORDINARY_RESPONSE

    @pytest.fixture
    def mixin(self, jira_config_factory):
        mixin = CommentsMixin(config=jira_config_factory())
        mixin.jira = Mock()
        mixin.jira.default_headers = {}
        mixin.jira.get.side_effect = HTTPError(response=Mock(status_code=404))
        mixin.jira.issue_add_comment = Mock()
        mixin.preprocessor = Mock()
        mixin.preprocessor.markdown_to_jira = Mock(return_value="formatted")
        mixin._clean_text = Mock(side_effect=lambda x: x)
        mixin._post_api3 = Mock(return_value=self.ORDINARY_RESPONSE)
        return mixin

    @pytest.fixture
    def server_mixin(self, jira_config_factory):
        mixin = CommentsMixin(
            config=jira_config_factory(url="https://jira.example.com")
        )
        mixin.jira = Mock()
        mixin.jira.default_headers = {}
        mixin.jira.get.side_effect = HTTPError(response=Mock(status_code=404))
        mixin.jira.post.return_value = self.ORDINARY_RESPONSE
        mixin.jira.issue_add_comment = Mock(return_value=self.ORDINARY_RESPONSE)
        mixin.preprocessor = Mock()
        mixin.preprocessor.markdown_to_jira = Mock(return_value="*formatted*")
        mixin._clean_text = Mock(side_effect=lambda x: x)
        mixin._post_api3 = Mock()
        return mixin

    def test_cloud_public_false_posts_internal_property(self, mixin):
        """The v3 ADF comment carries the internal-note property."""
        mixin.add_comment("TEST-1", "**note**", public=False)

        mixin._post_api3.assert_called_once()
        resource, data = mixin._post_api3.call_args.args
        assert resource == "issue/TEST-1/comment"
        assert data["properties"] == INTERNAL_NOTE_PROPERTIES
        assert data["body"]["type"] == "doc"
        mixin.jira.post.assert_not_called()

    def test_cloud_public_false_keeps_visibility(self, mixin):
        visibility = {"type": "role", "value": "Developers"}

        mixin.add_comment("TEST-1", "note", visibility=visibility, public=False)

        data = mixin._post_api3.call_args.args[1]
        assert data["visibility"] == visibility
        assert data["properties"] == INTERNAL_NOTE_PROPERTIES

    @pytest.mark.parametrize("public", [None, True])
    def test_public_true_or_omitted_sends_no_property(self, mixin, public):
        """Outside a guarded project, only public=False marks it internal."""
        mixin.add_comment("TEST-1", "note", public=public)

        assert "properties" not in mixin._post_api3.call_args.args[1]

    def test_server_public_false_posts_internal_property(self, server_mixin):
        """Server/DC posts wiki markup to v2 with the property."""
        result = server_mixin.add_comment("TEST-1", "**note**", public=False)

        server_mixin.jira.post.assert_called_once()
        assert server_mixin.jira.post.call_args.args[0] == (
            "rest/api/2/issue/TEST-1/comment"
        )
        assert server_mixin.jira.post.call_args.kwargs["data"] == {
            "body": "*formatted*",
            "properties": INTERNAL_NOTE_PROPERTIES,
        }
        server_mixin.jira.issue_add_comment.assert_not_called()
        server_mixin._post_api3.assert_not_called()
        assert result["id"] == "1"

    def test_server_public_true_keeps_ordinary_path(self, server_mixin):
        server_mixin.add_comment("TEST-1", "note", public=True)

        server_mixin.jira.issue_add_comment.assert_called_once_with(
            "TEST-1", "*formatted*", None
        )
        server_mixin.jira.post.assert_not_called()

    def test_property_post_failure_is_not_retried_without_it(self, mixin):
        """A rejected internal note must not be re-sent as a public comment."""
        mixin._post_api3.side_effect = HTTPError(response=Mock(status_code=400))

        with pytest.raises(Exception, match="Error adding comment"):
            mixin.add_comment("TEST-1", "note", public=False)

        mixin._post_api3.assert_called_once()
        mixin.jira.post.assert_not_called()
        mixin.jira.issue_add_comment.assert_not_called()

    def test_server_property_post_failure_is_not_retried(self, server_mixin):
        server_mixin.jira.post.side_effect = HTTPError(response=Mock(status_code=400))

        with pytest.raises(Exception, match="Error adding comment"):
            server_mixin.add_comment("TEST-1", "note", public=False)

        server_mixin.jira.post.assert_called_once()
        server_mixin.jira.issue_add_comment.assert_not_called()
        server_mixin._post_api3.assert_not_called()

    def test_server_public_false_keeps_visibility(self, server_mixin):
        visibility = {"type": "role", "value": "Developers"}

        server_mixin.add_comment("TEST-1", "note", visibility=visibility, public=False)

        data = server_mixin.jira.post.call_args.kwargs["data"]
        assert data["visibility"] == visibility
        assert data["properties"] == INTERNAL_NOTE_PROPERTIES

    @pytest.fixture
    def guarded_mixin(self, jira_config_factory):
        config = jira_config_factory(internal_only_projects=frozenset({"CC"}))
        mixin = CommentsMixin(config=config)
        mixin.jira = Mock()
        mixin.jira.issue.side_effect = _issue_in_own_project
        mixin.jira.default_headers = {}
        mixin.jira.get.side_effect = HTTPError(response=Mock(status_code=404))
        mixin._clean_text = Mock(side_effect=lambda x: x)
        mixin._post_api3 = Mock(return_value=self.ORDINARY_RESPONSE)
        return mixin

    @pytest.mark.parametrize("public", [False, None])
    def test_guarded_project_posts_internal_property(self, guarded_mixin, public):
        """JIRA_INTERNAL_ONLY_PROJECTS: the non-request exemption marks the
        comment internal when public is False or omitted. The guard treats an
        omitted public as customer-visible, so it must not post as one."""
        guarded_mixin.add_comment("CC-1", "note", public=public)

        data = guarded_mixin._post_api3.call_args.args[1]
        assert data["properties"] == INTERNAL_NOTE_PROPERTIES
        guarded_mixin.jira.post.assert_not_called()

    def test_guarded_project_server_omitted_public_posts_internal_property(
        self, jira_config_factory
    ):
        config = jira_config_factory(
            url="https://jira.example.com",
            internal_only_projects=frozenset({"CC"}),
        )
        mixin = CommentsMixin(config=config)
        mixin.jira = Mock()
        mixin.jira.issue.side_effect = _issue_in_own_project
        mixin.jira.default_headers = {}
        mixin.jira.get.side_effect = HTTPError(response=Mock(status_code=404))
        mixin.jira.post.return_value = self.ORDINARY_RESPONSE
        mixin.jira.issue_add_comment = Mock()
        mixin.preprocessor = Mock()
        mixin.preprocessor.markdown_to_jira = Mock(return_value="*formatted*")
        mixin._clean_text = Mock(side_effect=lambda x: x)

        mixin.add_comment("CC-1", "note")

        assert mixin.jira.post.call_args.kwargs["data"]["properties"] == (
            INTERNAL_NOTE_PROPERTIES
        )
        mixin.jira.issue_add_comment.assert_not_called()

    def test_guarded_project_public_true_is_rejected(self, guarded_mixin):
        """An explicit public=True gets the same refusal as on a request."""
        with pytest.raises(ValueError, match="internal-only"):
            guarded_mixin.add_comment("CC-1", "note", public=True)

        guarded_mixin._post_api3.assert_not_called()
        guarded_mixin.jira.post.assert_not_called()


class TestServiceDeskErrorStatusDetection:
    """Status classification must not depend on the exception's text.

    An HTTPError raised for a response with an empty body stringifies to
    "", so the 403/404 branches that matched on str(e) never fired and the
    caller got the generic message with nothing after the colon.
    """

    @pytest.fixture
    def comments_mixin(self, jira_config_factory):
        mixin = CommentsMixin(config=jira_config_factory())
        mixin.jira = Mock()
        mixin.jira.default_headers = {}
        mixin._clean_text = Mock(side_effect=lambda x: x)
        return mixin

    @pytest.mark.parametrize(
        ("status_code", "expected"),
        [(403, "lack permission"), (404, "does not exist")],
    )
    def test_empty_message_still_classified(
        self, comments_mixin, status_code, expected
    ):
        """The status on the exception is used when the message is empty."""
        comments_mixin.jira.post.side_effect = HTTPError(
            response=Mock(status_code=status_code)
        )
        with pytest.raises(Exception, match=expected):
            comments_mixin._add_servicedesk_comment("TEST-1", "note", public=False)

    def test_generic_failure_names_the_exception_type(self, comments_mixin):
        """An unclassified failure still says something after the colon."""
        comments_mixin.jira.post.side_effect = HTTPError(response=Mock(status_code=500))
        with pytest.raises(Exception, match="HTTPError"):
            comments_mixin._add_servicedesk_comment("TEST-1", "note", public=False)


def _strong_text_nodes(adf: dict) -> list[str]:
    """Collect the text of every node carrying a `strong` mark in an ADF doc."""
    out: list[str] = []

    def walk(node: dict) -> None:
        marks = [m.get("type") for m in node.get("marks", [])]
        if node.get("type") == "text" and "strong" in marks:
            out.append(node.get("text", ""))
        for child in node.get("content", []):
            walk(child)

    walk(adf)
    return out


def _node_types(adf: dict) -> list[str]:
    """Flatten all node `type` values in an ADF doc (depth-first)."""
    out: list[str] = []

    def walk(node: dict) -> None:
        if "type" in node:
            out.append(node["type"])
        for child in node.get("content", []):
            walk(child)

    walk(adf)
    return out


class TestAddEditConversionParity:
    """Regression guard: add_comment must not double-convert markdown.

    The bug: the ADD path applied an extra markdown→jira-wiki-ish
    transformation before markdown_to_adf, so `**bold**` reached the
    converter as `****bold****` (stray `*` text nodes around the strong
    mark) and `## Heading` was turned into a numbered/ordered list.
    The EDIT path never did this. These tests pin add_comment's posted
    body to be byte-identical to edit_comment's for the same markdown,
    and assert the conversion happens exactly once with the output
    posted unmodified.
    """

    @pytest.fixture
    def mixin(self, jira_client):
        mixin = CommentsMixin(config=jira_client.config)
        mixin.jira = jira_client.jira
        mixin.preprocessor = Mock()
        mixin.preprocessor.markdown_to_jira = Mock(
            return_value="should-not-be-used-on-cloud"
        )
        mixin._clean_text = Mock(side_effect=lambda x: x)
        return mixin

    MARKDOWN = "## Heading\n\nThis is **bold** and `code_x` text.\n\n- one\n- two"

    def _add_body(self, mixin) -> dict:
        mixin._post_api3 = Mock(
            return_value={
                "id": "1",
                "body": {},
                "created": "2024-01-01T10:00:00.000+0000",
                "author": {"displayName": "A"},
            }
        )
        mixin.add_comment("TEST-1", self.MARKDOWN)
        return mixin._post_api3.call_args[0][1]["body"]

    def _edit_body(self, mixin) -> dict:
        mixin._put_api3 = Mock(
            return_value={
                "id": "1",
                "body": {},
                "updated": "2024-01-01T10:00:00.000+0000",
                "author": {"displayName": "A"},
            }
        )
        mixin.edit_comment("TEST-1", "1", self.MARKDOWN)
        return mixin._put_api3.call_args[0][1]["body"]

    def test_add_body_equals_edit_body(self, mixin):
        """add_comment and edit_comment produce identical ADF for same markdown."""
        assert self._add_body(mixin) == self._edit_body(mixin)

    def test_add_body_is_clean_adf(self, mixin):
        """The ADD body has clean marks: no stray '*', heading lvl2, code mark."""
        body = self._add_body(mixin)
        # bold renders as a strong-marked node with text exactly "bold"
        # (not "*bold*" / "**bold**" which is the double-conversion signature)
        assert _strong_text_nodes(body) == ["bold"]
        types = _node_types(body)
        # "## Heading" is a heading, NOT an ordered list
        assert "heading" in types
        assert "orderedList" not in types
        # heading level is 2
        heading = next(n for n in body["content"] if n.get("type") == "heading")
        assert heading["attrs"]["level"] == 2
        # `code_x` carries a code mark
        assert "code" in [m for n in _node_types_with_marks(body) for m in n]

    def test_add_calls_markdown_to_jira_once_and_posts_unmodified(self, mixin):
        """_markdown_to_jira is invoked exactly once; its output is posted as-is."""
        sentinel = {"version": 1, "type": "doc", "content": [{"type": "x"}]}
        mixin._markdown_to_jira = Mock(return_value=sentinel)
        mixin._post_api3 = Mock(
            return_value={
                "id": "1",
                "body": {},
                "created": "2024-01-01T10:00:00.000+0000",
                "author": {"displayName": "A"},
            }
        )
        mixin.add_comment("TEST-1", self.MARKDOWN)
        mixin._markdown_to_jira.assert_called_once_with(self.MARKDOWN)
        # posted body is the exact object returned by _markdown_to_jira
        assert mixin._post_api3.call_args[0][1]["body"] is sentinel
        # and the Cloud ADD path must not touch the wiki preprocessor
        mixin.preprocessor.markdown_to_jira.assert_not_called()


def _node_types_with_marks(adf: dict) -> list[list[str]]:
    """For every node, return its list of mark types (for code-mark checks)."""
    out: list[list[str]] = []

    def walk(node: dict) -> None:
        out.append([m.get("type") for m in node.get("marks", [])])
        for child in node.get("content", []):
            walk(child)

    walk(adf)
    return out


class TestInternalOnlyKeyAlias:
    """An old or moved key resolves to the guarded project's current issue."""

    @pytest.fixture
    def mixin(self, jira_config_factory):
        config = jira_config_factory(internal_only_projects=frozenset({"CC"}))
        mixin = CommentsMixin(config=config)
        mixin.jira = Mock()
        mixin.jira.default_headers = {}
        mixin.jira.issue.return_value = {
            "key": "CC-5",
            "fields": {"project": {"key": "CC"}},
        }
        mixin.preprocessor = Mock()
        mixin.preprocessor.markdown_to_jira = Mock(return_value="formatted")
        mixin._clean_text = Mock(side_effect=lambda x: x)
        return mixin

    @pytest.mark.parametrize("public", [None, True])
    def test_add_comment_on_alias_is_refused(self, mixin, public) -> None:
        with pytest.raises(ValueError, match="internal-only"):
            mixin.add_comment("OLD-12", "note", public=public)
        mixin.jira.issue.assert_called_with("OLD-12", fields="project")
        assert not mixin.jira.post.called
        assert not mixin.jira.issue_add_comment.called

    def test_alias_internal_note_posts_to_current_request(self, mixin) -> None:
        """public=False on an alias probes and writes the current key's request."""
        mixin.jira.get.return_value = {"issueKey": "CC-5"}
        mixin.jira.post.return_value = {
            "id": "77",
            "body": "note",
            "public": False,
            "author": {"displayName": "Agent"},
        }

        result = mixin.add_comment("OLD-12", "note", public=False)

        probe_path = mixin.jira.get.call_args.args[0]
        assert probe_path == "rest/servicedeskapi/request/CC-5"
        mixin.jira.post.assert_called_once()
        assert (
            mixin.jira.post.call_args.args[0]
            == "rest/servicedeskapi/request/CC-5/comment"
        )
        assert mixin.jira.post.call_args.kwargs["data"]["public"] is False
        assert result["id"] == "77"
        assert result["public"] is False
        mixin.jira.issue_add_comment.assert_not_called()

    def test_alias_non_request_posts_ordinary_comment_on_current_key(
        self, mixin
    ) -> None:
        """A 404 probe for the current key posts an ordinary comment on it."""
        mixin.jira.get.side_effect = HTTPError(response=Mock(status_code=404))
        # Cloud posts ordinary comments through the v3 API.
        mixin._post_api3 = Mock(
            return_value={
                "id": "78",
                "body": "note",
                "created": "2024-01-01T10:00:00.000+0000",
                "author": {"displayName": "Agent"},
            }
        )

        result = mixin.add_comment("OLD-12", "note", public=False)

        assert mixin.jira.get.call_args.args[0] == "rest/servicedeskapi/request/CC-5"
        mixin._post_api3.assert_called_once()
        assert mixin._post_api3.call_args.args[0] == "issue/CC-5/comment"
        mixin.jira.post.assert_not_called()
        assert result["id"] == "78"

    def test_unresolvable_key_fails_closed(self, mixin) -> None:
        mixin.jira.issue.side_effect = HTTPError(response=Mock(status_code=500))
        assert mixin._is_internal_only_project("OLD-12") is True

    def test_unlisted_project_still_unguarded(self, mixin) -> None:
        mixin.jira.issue.return_value = {
            "key": "PROJ-1",
            "fields": {"project": {"key": "PROJ"}},
        }
        assert mixin._is_internal_only_project("PROJ-1") is False


def _comment_binding_fetcher(**config: Any) -> Any:
    fetcher = JiraFetcher(
        config=JiraConfig(
            url="https://jira.example.test",
            auth_type="pat",
            personal_token="dummy",
            **config,
        )
    )
    backend = MagicMock(spec_set=["issue", "issue_get_comment", "issue_edit_comment"])
    backend.issue.side_effect = lambda key, fields=None: {
        "id": {"A-1": "100", "OTH-1": "300"}.get(key, "999"),
        "key": key,
        "fields": {"project": {"key": key.split("-")[0]}},
    }
    backend.issue_get_comment.return_value = {
        "id": "900",
        "self": "https://jira.example.test/rest/api/2/issue/200/comment/900",
    }
    backend.issue_edit_comment.return_value = {"id": "900", "body": "x"}
    fetcher.jira = backend
    return fetcher


@pytest.mark.security_regression
@pytest.mark.parametrize(
    ("config", "issue_key"),
    [
        ({"projects_filter": "A"}, "A-1"),
        ({"internal_only_projects": frozenset({"CC"})}, "OTH-1"),
    ],
    ids=["projects-filter", "internal-only"],
)
def test_edit_comment_refuses_a_comment_of_another_issue(config, issue_key) -> None:
    fetcher = _comment_binding_fetcher(**config)

    with pytest.raises(Exception, match="not found on issue"):
        fetcher.edit_comment(issue_key, "900", "new text")

    fetcher.jira.issue_edit_comment.assert_not_called()


@pytest.mark.security_regression
@pytest.mark.parametrize(
    ("config", "issue_key"),
    [
        ({"projects_filter": "A"}, "A-1"),
        ({"internal_only_projects": frozenset({"CC"})}, "OTH-1"),
    ],
    ids=["projects-filter", "internal-only"],
)
def test_delete_comment_refuses_a_comment_of_another_issue(config, issue_key) -> None:
    fetcher = _comment_binding_fetcher(**config)
    fetcher.jira.mock_add_spec(["issue", "issue_get_comment", "resource_url", "delete"])

    with pytest.raises(ValueError, match="not found on issue"):
        fetcher.delete_comment(issue_key, "900")

    fetcher.jira.delete.assert_not_called()


@pytest.mark.security_regression
def test_media_edit_refuses_a_comment_of_another_issue(jira_config_factory) -> None:
    """The ownership check runs before anything is uploaded."""
    fetcher = JiraFetcher(config=jira_config_factory(projects_filter="A"))
    fetcher.jira = MagicMock()
    fetcher.jira.issue.return_value = {"id": "100", "key": "A-1"}
    fetcher.jira.issue_get_comment.return_value = {
        "id": "900",
        "self": "https://test.atlassian.net/rest/api/2/issue/200/comment/900",
    }
    fetcher.upload_attachment_from_content = Mock()

    with pytest.raises(ValueError, match="not found on issue"):
        fetcher.add_comment_with_media(
            "A-1", "x", [{"filename": "s.png", "content": b"x"}], comment_id="900"
        )

    fetcher.upload_attachment_from_content.assert_not_called()


def test_edit_comment_on_its_own_issue_still_works() -> None:
    fetcher = _comment_binding_fetcher(projects_filter="A")
    fetcher.jira.issue_get_comment.return_value = {
        "id": "900",
        "self": "https://jira.example.test/rest/api/2/issue/100/comment/900",
    }

    fetcher.edit_comment("A-1", "900", "new text")

    fetcher.jira.issue_edit_comment.assert_called_once()


@pytest.mark.parametrize("restricted", [True, False])
@pytest.mark.parametrize("cloud", [True, False])
def test_stored_audience_in_issue_and_comment_results(
    jira_fetcher: JiraFetcher, *, restricted: bool, cloud: bool
) -> None:
    """A requested restriction is no proof of what Jira saved."""
    expected = {"type": "role", "value": "Support", "identifier": "8"}
    record: dict[str, Any] = {"id": "42", "body": "Update"}
    if restricted:
        record["visibility"] = {**expected, "extra": "ignore"}
    jira_fetcher.jira.get_issue.return_value = {
        "id": "1",
        "key": "OPS-8",
        "fields": {"comment": {}},
    }
    jira_fetcher.jira.issue_get_comments.return_value = {"comments": [record]}
    if cloud:
        jira_fetcher._post_api3 = Mock(return_value=record)
        jira_fetcher._put_api3 = Mock(return_value=record)
    else:
        jira_fetcher.config.url = "https://jira.example.org"
        jira_fetcher.jira.issue_add_comment.return_value = record
        jira_fetcher.jira.issue_edit_comment.return_value = record

    requested = {"type": "group", "value": "Team"}
    issue = jira_fetcher.get_issue("OPS-8", fields="comment")
    for comment in (
        issue.to_simplified_dict()["comments"][0],
        issue.to_display_name_dict()["comments"][0],
        jira_fetcher.get_issue_comments("OPS-8")[0],
        jira_fetcher.add_comment("OPS-8", "Update", visibility=requested),
        jira_fetcher.edit_comment("OPS-8", "42", "Update", visibility=requested),
    ):
        if restricted:
            assert comment["visibility"] == expected
        else:
            assert "visibility" not in comment


def _deployment_comments_mixin(jira_client, config):
    """Build a CommentsMixin for the deletion and media tests.

    ``JiraConfig.is_cloud`` is derived from the URL, so Cloud and Server/DC
    variants are selected by passing a differently-hosted config rather than
    by assigning to the read-only property.
    """
    mixin = CommentsMixin(config=config)
    mixin.jira = jira_client.jira
    mixin._clean_text = Mock(side_effect=lambda x: x)
    return mixin


@pytest.fixture
def cloud_comments_mixin(jira_client, jira_config_factory):
    """A CommentsMixin pointed at a Jira Cloud instance."""
    return _deployment_comments_mixin(
        jira_client, jira_config_factory(url="https://test.atlassian.net")
    )


@pytest.fixture
def server_comments_mixin(jira_client, jira_config_factory):
    """A CommentsMixin pointed at a Jira Server/DC instance."""
    return _deployment_comments_mixin(
        jira_client, jira_config_factory(url="https://jira.example.com")
    )


class TestDeleteComment:
    """Tests for deleting a comment."""

    def test_delete_comment_on_cloud_uses_v3(self, cloud_comments_mixin):
        """Cloud deletions go through the v3 endpoint, like the other writes."""
        cloud_comments_mixin._delete_api3 = Mock(return_value=None)

        assert cloud_comments_mixin.delete_comment("PROJ-123", "10001") is True
        cloud_comments_mixin._delete_api3.assert_called_once_with(
            "issue/PROJ-123/comment/10001"
        )

    def test_delete_comment_on_server_uses_v2(self, server_comments_mixin):
        """Server/DC has no v3 API, so the default resource URL is used."""
        server_comments_mixin.jira.resource_url = Mock(
            return_value="https://jira.local/rest/api/2/issue/PROJ-123/comment/10001"
        )

        assert server_comments_mixin.delete_comment("PROJ-123", "10001") is True
        server_comments_mixin.jira.delete.assert_called_once_with(
            "https://jira.local/rest/api/2/issue/PROJ-123/comment/10001"
        )

    def test_delete_comment_error_is_raised(self, cloud_comments_mixin):
        """A failed deletion raises rather than reporting a silent success."""
        cloud_comments_mixin._delete_api3 = Mock(side_effect=Exception("404 Not Found"))

        with pytest.raises(Exception, match="Error deleting comment"):
            cloud_comments_mixin.delete_comment("PROJ-123", "10001")


class TestAddCommentAdf:
    """Tests for posting a pre-built ADF comment body."""

    @pytest.fixture
    def comments_mixin(self, cloud_comments_mixin):
        return cloud_comments_mixin

    def test_posts_adf_body_to_v3(self, comments_mixin):
        """The ADF document is sent verbatim as the comment body."""
        adf = {"version": 1, "type": "doc", "content": []}
        comments_mixin._post_api3 = Mock(
            return_value={
                "id": "10001",
                "body": {"version": 1, "type": "doc", "content": []},
                "created": "2024-01-01T10:00:00.000+0000",
                "author": {"displayName": "Tester"},
            }
        )

        result = comments_mixin.add_comment_adf("PROJ-123", adf)

        comments_mixin._post_api3.assert_called_once_with(
            "issue/PROJ-123/comment", {"body": adf}
        )
        assert result["id"] == "10001"
        assert result["author"] == "Tester"

    def test_visibility_is_forwarded(self, comments_mixin):
        """A visibility restriction accompanies the ADF body."""
        adf = {"version": 1, "type": "doc", "content": []}
        comments_mixin._post_api3 = Mock(
            return_value={"id": "1", "body": "", "created": None, "author": {}}
        )

        comments_mixin.add_comment_adf(
            "PROJ-123", adf, {"type": "group", "value": "jira-users"}
        )

        payload = comments_mixin._post_api3.call_args.args[1]
        assert payload["visibility"] == {"type": "group", "value": "jira-users"}

    def test_edit_keeps_the_media_the_comment_already_had(self, comments_mixin):
        """Jira deletes the attachment behind a dropped media node."""
        old_media = {
            "type": "mediaSingle",
            "content": [{"type": "media", "attrs": {"id": "old", "type": "file"}}],
        }
        comments_mixin.jira.get = Mock(
            return_value={"body": {"version": 1, "type": "doc", "content": [old_media]}}
        )
        comments_mixin._put_api3 = Mock(return_value={"id": "5", "author": {}})
        new_media = {
            "type": "mediaSingle",
            "content": [{"type": "media", "attrs": {"id": "new", "type": "file"}}],
        }

        comments_mixin.add_comment_adf(
            "PROJ-123",
            {"version": 1, "type": "doc", "content": [new_media]},
            comment_id="5",
        )

        body = comments_mixin._put_api3.call_args.args[1]["body"]
        assert body["content"] == [new_media, old_media]

    def test_rejected_on_server_dc(self, server_comments_mixin):
        """ADF is a Cloud-only payload, so Server/DC is refused up front."""
        server_comments_mixin._post_api3 = Mock()

        with pytest.raises(ValueError, match="Jira Cloud only"):
            server_comments_mixin.add_comment_adf("PROJ-123", {"version": 1})

        server_comments_mixin._post_api3.assert_not_called()


class TestResolveMediaSources:
    """Tests for validating and reading the images of a media comment."""

    def test_inline_content_passes_through(self):
        resolved = CommentsMixin._resolve_media_sources(
            [{"filename": "shot.png", "content": b"bytes"}]
        )

        assert resolved == [{"filename": "shot.png", "content": b"bytes"}]

    def test_file_path_inside_the_workspace_is_read(self, tmp_path, monkeypatch):
        """A path within the server workspace is read and named by its basename."""
        monkeypatch.chdir(tmp_path)
        image = tmp_path / "screens" / "shot.png"
        image.parent.mkdir()
        image.write_bytes(b"image-bytes")

        resolved = CommentsMixin._resolve_media_sources(
            [{"file_path": "screens/shot.png"}]
        )

        assert resolved == [{"filename": "shot.png", "content": b"image-bytes"}]

    def test_absolute_path_outside_the_workspace_is_rejected(
        self, tmp_path, monkeypatch
    ):
        """An absolute path outside the workspace cannot be attached: that is
        the arbitrary-file-read/exfiltration boundary the upload path enforces."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        monkeypatch.chdir(workspace)
        secret = tmp_path / "secret.png"
        secret.write_bytes(b"not yours")

        with pytest.raises(ValueError, match="Path traversal detected"):
            CommentsMixin._resolve_media_sources([{"file_path": str(secret)}])

    def test_traversing_relative_path_is_rejected(self, tmp_path, monkeypatch):
        """`../` cannot be used to climb out of the workspace either."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        monkeypatch.chdir(workspace)
        (tmp_path / "secret.png").write_bytes(b"not yours")

        with pytest.raises(ValueError, match="Path traversal detected"):
            CommentsMixin._resolve_media_sources([{"file_path": "../secret.png"}])

    def test_missing_file_is_reported(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)

        with pytest.raises(ValueError, match="file not found"):
            CommentsMixin._resolve_media_sources([{"file_path": "absent.png"}])

    def test_both_sources_is_rejected(self):
        with pytest.raises(ValueError, match="not both"):
            CommentsMixin._resolve_media_sources(
                [{"file_path": "a.png", "content": b"x"}]
            )

    def test_no_source_is_rejected(self):
        with pytest.raises(ValueError, match="needs 'file_path' or content"):
            CommentsMixin._resolve_media_sources([{"filename": "a.png"}])

    def test_inline_content_requires_a_filename(self):
        with pytest.raises(ValueError, match="'filename' is required"):
            CommentsMixin._resolve_media_sources([{"content": b"x"}])

    def test_empty_content_is_rejected(self):
        with pytest.raises(ValueError, match="content is empty"):
            CommentsMixin._resolve_media_sources(
                [{"filename": "a.png", "content": b""}]
            )

    def test_oversized_content_is_rejected(self):
        with pytest.raises(ValueError, match="exceeds"):
            CommentsMixin._resolve_media_sources(
                [
                    {
                        "filename": "big.png",
                        "content": b"x" * (ATTACHMENT_MAX_BYTES + 1),
                    }
                ]
            )

    def test_oversized_file_is_not_read_in_full(self, tmp_path, monkeypatch):
        """Only one byte past the limit is read, however large the file is."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("mcp_atlassian.jira.comments.ATTACHMENT_MAX_BYTES", 10)
        (tmp_path / "big.png").write_bytes(b"x" * 1000)
        sizes = []

        def spy(path, mode):
            fh = open_confined(path, mode)
            wrapper = MagicMock(wraps=fh)
            wrapper.__enter__.return_value = wrapper
            wrapper.__exit__.side_effect = lambda *args: fh.close()
            wrapper.read.side_effect = lambda n=-1: sizes.append(n) or fh.read(n)
            return wrapper

        monkeypatch.setattr("mcp_atlassian.jira.comments.open_confined", spy)

        with pytest.raises(ValueError, match="exceeds"):
            CommentsMixin._resolve_media_sources([{"file_path": "big.png"}])

        assert sizes == [11]

    def test_non_object_entry_is_rejected(self):
        with pytest.raises(ValueError, match="must be a JSON object"):
            CommentsMixin._resolve_media_sources(["shot.png"])


class TestPlanMediaComment:
    """Tests for positioning images inside the comment body."""

    def test_index_placeholders_interleave_text_and_media(self):
        plan = CommentsMixin._plan_media_comment(
            "Before\n\n![one](media:0)\n\nAfter\n\n![two](media:1)",
            ["one.png", "two.png"],
        )

        assert [segment["type"] for segment in plan] == [
            "text",
            "media",
            "text",
            "media",
            "text",
        ]
        assert [s["index"] for s in plan if s["type"] == "media"] == [0, 1]
        assert plan[0]["text"].strip() == "Before"
        assert plan[2]["text"].strip() == "After"

    def test_filename_placeholders_are_matched(self):
        plan = CommentsMixin._plan_media_comment(
            "See ![shot](shot.png) here", ["shot.png"]
        )

        assert [segment["type"] for segment in plan] == ["text", "media", "text"]
        assert plan[1]["index"] == 0

    def test_placeholders_may_reorder_the_media(self):
        """The body, not the upload order, decides where each image lands."""
        plan = CommentsMixin._plan_media_comment(
            "![b](media:1) then ![a](media:0)", ["a.png", "b.png"]
        )

        assert [s["index"] for s in plan if s["type"] == "media"] == [1, 0]

    def test_unreferenced_media_is_appended_in_order(self):
        plan = CommentsMixin._plan_media_comment("Just text", ["a.png", "b.png"])

        assert [segment["type"] for segment in plan] == ["text", "media", "media"]
        assert [s["index"] for s in plan if s["type"] == "media"] == [0, 1]

    def test_foreign_image_markdown_is_left_in_the_text(self):
        """An image that is not one of ours stays in the Markdown body."""
        plan = CommentsMixin._plan_media_comment(
            "![logo](https://example.com/logo.png)", ["shot.png"]
        )

        assert plan[0]["text"] == "![logo](https://example.com/logo.png)"
        assert plan[1] == {"type": "media", "index": 0}

    @pytest.mark.parametrize(
        "code",
        [
            "```\n![c](media:0)\n```",
            "```md\n![c](media:9)",
            "`![c](media:0)`",
            "`` ` ![c](media:0) ``",
        ],
        ids=["fence", "open-fence", "inline", "double-backtick"],
    )
    def test_placeholders_in_code_stay_text(self, code):
        plan = CommentsMixin._plan_media_comment(f"Use:\n\n{code}", ["a.png"])

        assert plan == [
            {"type": "text", "text": f"Use:\n\n{code}"},
            {"type": "media", "index": 0},
        ]

    def test_placeholder_after_code_is_still_placed(self):
        plan = CommentsMixin._plan_media_comment(
            "a stray ` here\n\n```\nx\n```\n`y` ![s](media:0) ` end", ["a.png"]
        )

        assert [segment["type"] for segment in plan] == ["text", "media", "text"]

    @pytest.mark.parametrize("unit", ["![x](", "![", '![x](a "'])
    def test_unclosed_image_syntax_is_scanned_quickly(self, unit):
        """The scan holds the GIL, so it must not grow with the square of the body."""
        body = unit * 40_000
        started = time.process_time()

        plan = CommentsMixin._plan_media_comment(body, ["a.png"])

        assert time.process_time() - started < 5
        assert plan[0] == {"type": "text", "text": body}

    def test_placeholder_may_have_a_title(self):
        plan = CommentsMixin._plan_media_comment('![x](media:0 "Title")', ["a.png"])

        assert [segment["type"] for segment in plan] == ["text", "media", "text"]

    def test_out_of_range_index_is_rejected(self):
        with pytest.raises(ValueError, match="only 1 media entries"):
            CommentsMixin._plan_media_comment("![x](media:3)", ["a.png"])

    def test_malformed_index_is_rejected(self):
        with pytest.raises(ValueError, match="expected 'media:<index>'"):
            CommentsMixin._plan_media_comment("![x](media:first)", ["a.png"])

    def test_duplicate_filenames_resolve_to_the_first_entry(self):
        plan = CommentsMixin._plan_media_comment(
            "![x](shot.png)", ["shot.png", "shot.png"]
        )

        assert [s["index"] for s in plan if s["type"] == "media"] == [0, 1]


class TestAddCommentWithMedia:
    """Tests for the inline-media comment flow end to end."""

    @staticmethod
    def _with_attachment_mocks(mixin):
        """Stand in for the AttachmentsMixin half of the composed fetcher."""
        mixin.upload_attachment_from_content = Mock(
            side_effect=lambda key, filename, content: {
                "success": True,
                "id": f"att-{filename}",
                "filename": filename,
            }
        )
        mixin.get_attachment_media_id = Mock(
            side_effect=lambda attachment_id: f"uuid-{attachment_id}"
        )
        mixin.jira.remove_attachment = Mock(return_value=None)
        mixin.add_comment_adf = Mock(return_value={"id": "10001", "body": ""})
        return mixin

    @pytest.fixture
    def comments_mixin(self, cloud_comments_mixin):
        return self._with_attachment_mocks(cloud_comments_mixin)

    @pytest.fixture
    def server_mixin(self, server_comments_mixin):
        return self._with_attachment_mocks(server_comments_mixin)

    def test_body_and_images_are_interleaved_in_order(self, comments_mixin):
        """text -> image -> text -> image is what reaches the ADF builder."""
        result = comments_mixin.add_comment_with_media(
            "PROJ-123",
            "Before\n\n![one](media:0)\n\nAfter\n\n![two](media:1)",
            [
                {"filename": "one.png", "content": b"one"},
                {"filename": "two.png", "content": b"two"},
            ],
        )

        adf = comments_mixin.add_comment_adf.call_args.args[1]
        assert [node["type"] for node in adf["content"]] == [
            "paragraph",
            "mediaSingle",
            "paragraph",
            "mediaSingle",
        ]
        assert result["comment"]["id"] == "10001"
        assert [item["media_id"] for item in result["embedded"]] == [
            "uuid-att-one.png",
            "uuid-att-two.png",
        ]

    def test_image_dimensions_reach_the_media_node(self, comments_mixin):
        """Dimensions are parsed from the bytes, so Cloud renders the image."""
        png = (
            b"\x89PNG\r\n\x1a\n"
            + struct.pack(">I", 13)
            + b"IHDR"
            + struct.pack(">II", 800, 600)
            + b"\x08\x06\x00\x00\x00"
        )

        comments_mixin.add_comment_with_media(
            "PROJ-123", "Look", [{"filename": "shot.png", "content": png}]
        )

        adf = comments_mixin.add_comment_adf.call_args.args[1]
        attrs = adf["content"][1]["content"][0]["attrs"]
        assert (attrs["width"], attrs["height"]) == (800, 600)

    def test_visibility_is_forwarded(self, comments_mixin):
        comments_mixin.add_comment_with_media(
            "PROJ-123",
            "Look",
            [{"filename": "a.png", "content": b"a"}],
            {"type": "group", "value": "jira-users"},
        )

        assert comments_mixin.add_comment_adf.call_args.args[2] == {
            "type": "group",
            "value": "jira-users",
        }

    def test_rejected_on_server_dc(self, server_mixin):
        """Inline ADF media is unavailable on Server/DC; nothing is uploaded."""
        with pytest.raises(ValueError, match="Jira Cloud only"):
            server_mixin.add_comment_with_media(
                "PROJ-123", "Look", [{"filename": "a.png", "content": b"a"}]
            )

        server_mixin.upload_attachment_from_content.assert_not_called()

    def test_empty_media_is_rejected(self, comments_mixin):
        with pytest.raises(ValueError, match="At least one media entry"):
            comments_mixin.add_comment_with_media("PROJ-123", "Look", [])

    def test_invalid_input_uploads_nothing(self, comments_mixin):
        """Sources are validated before any upload, so bad input leaves no
        partially-attached issue behind."""
        with pytest.raises(ValueError, match="only 1 media entries"):
            comments_mixin.add_comment_with_media(
                "PROJ-123",
                "![x](media:5)",
                [{"filename": "a.png", "content": b"a"}],
            )

        comments_mixin.upload_attachment_from_content.assert_not_called()

    def test_failed_comment_rolls_back_every_upload(self, comments_mixin):
        """A failure after upload must not leave orphan attachments."""
        comments_mixin.add_comment_adf = Mock(side_effect=Exception("500 error"))

        with pytest.raises(Exception, match="500 error"):
            comments_mixin.add_comment_with_media(
                "PROJ-123",
                "Look",
                [
                    {"filename": "a.png", "content": b"a"},
                    {"filename": "b.png", "content": b"b"},
                ],
            )

        assert [
            call.args[0]
            for call in comments_mixin.jira.remove_attachment.call_args_list
        ] == ["att-a.png", "att-b.png"]

    def test_unresolvable_media_id_rolls_back_the_upload(self, comments_mixin):
        """The attachment already uploaded is removed before the error surfaces."""
        comments_mixin.get_attachment_media_id = Mock(return_value=None)

        with pytest.raises(ValueError, match="could not resolve the Media Services"):
            comments_mixin.add_comment_with_media(
                "PROJ-123", "Look", [{"filename": "a.png", "content": b"a"}]
            )

        comments_mixin.jira.remove_attachment.assert_called_once_with("att-a.png")

    def test_failed_upload_rolls_back_earlier_uploads(self, comments_mixin):
        """A mid-sequence upload failure still cleans up its predecessors."""
        comments_mixin.upload_attachment_from_content = Mock(
            side_effect=[
                {"success": True, "id": "att-1", "filename": "a.png"},
                {"success": False, "error": "413 Payload Too Large"},
            ]
        )

        with pytest.raises(ValueError, match="413 Payload Too Large"):
            comments_mixin.add_comment_with_media(
                "PROJ-123",
                "Look",
                [
                    {"filename": "a.png", "content": b"a"},
                    {"filename": "b.png", "content": b"b"},
                ],
            )

        comments_mixin.jira.remove_attachment.assert_called_once_with("att-1")

    def test_images_of_a_stored_comment_are_not_rolled_back(self, comments_mixin):
        """Jira accepted the comment, so removing its images would break it."""
        del comments_mixin.add_comment_adf
        comments_mixin._post_api3 = Mock(return_value=None)

        with pytest.raises(Exception, match="was saved"):
            comments_mixin.add_comment_with_media(
                "PROJ-123", "Look", [{"filename": "a.png", "content": b"a"}]
            )

        comments_mixin.jira.remove_attachment.assert_not_called()

    def test_rollback_failure_does_not_mask_the_original_error(self, comments_mixin):
        """Cleanup is best-effort: the cause of the failure still surfaces."""
        comments_mixin.add_comment_adf = Mock(side_effect=Exception("500 error"))
        comments_mixin.jira.remove_attachment = Mock(
            side_effect=Exception("cleanup failed")
        )

        with pytest.raises(Exception, match="500 error"):
            comments_mixin.add_comment_with_media(
                "PROJ-123", "Look", [{"filename": "a.png", "content": b"a"}]
            )
