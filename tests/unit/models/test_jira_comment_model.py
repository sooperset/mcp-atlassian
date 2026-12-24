"""
Tests for the JiraComment Pydantic model.
"""

from mcp_atlassian.models.constants import (
    EMPTY_STRING,
    JIRA_DEFAULT_ID,
)
from mcp_atlassian.models.jira import (
    JiraComment,
    JiraUser,
)


class TestJiraComment:
    """Tests for the JiraComment model."""

    def test_from_api_response_with_valid_data(self):
        """Test creating a JiraComment from valid API data."""
        data = {
            "id": "10000",
            "body": "This is a test comment",
            "created": "2024-01-01T12:00:00.000+0000",
            "updated": "2024-01-01T12:00:00.000+0000",
            "author": {
                "accountId": "user123",
                "displayName": "Comment User",
                "active": True,
            },
        }
        comment = JiraComment.from_api_response(data)
        assert comment.id == "10000"
        assert comment.body == "This is a test comment"
        assert comment.created == "2024-01-01T12:00:00.000+0000"
        assert comment.updated == "2024-01-01T12:00:00.000+0000"
        assert comment.author is not None
        assert comment.author.display_name == "Comment User"

    def test_from_api_response_with_empty_data(self):
        """Test creating a JiraComment from empty data."""
        comment = JiraComment.from_api_response({})
        assert comment.id == JIRA_DEFAULT_ID
        assert comment.body == EMPTY_STRING
        assert comment.created == EMPTY_STRING
        assert comment.updated == EMPTY_STRING
        assert comment.author is None

    def test_to_simplified_dict(self):
        """Test converting JiraComment to a simplified dictionary."""
        comment = JiraComment(
            id="10000",
            body="This is a test comment",
            created="2024-01-01T12:00:00.000+0000",
            updated="2024-01-01T12:00:00.000+0000",
            author=JiraUser(account_id="user123", display_name="Comment User"),
        )
        simplified = comment.to_simplified_dict()
        assert isinstance(simplified, dict)
        assert simplified["id"] == "10000"
        assert "body" in simplified
        assert simplified["body"] == "This is a test comment"
        assert "created" in simplified
        assert isinstance(simplified["created"], str)
        assert "author" in simplified
        assert isinstance(simplified["author"], dict)
        assert simplified["author"]["display_name"] == "Comment User"

    def test_to_simplified_dict_default_id(self):
        """Test that default comment ID is included in simplified dict."""
        comment = JiraComment()
        simplified = comment.to_simplified_dict()
        assert simplified["id"] == JIRA_DEFAULT_ID

    def test_to_simplified_dict_no_author(self):
        """Test comment ID present even without optional fields."""
        comment = JiraComment(id="99999", body="text only")
        simplified = comment.to_simplified_dict()
        assert simplified["id"] == "99999"
        assert "author" not in simplified
        assert "parent_comment_id" not in simplified

    def test_from_api_response_with_parent_id(self):
        """Test parsing integer and string parentId into parent_comment_id."""
        int_parent = JiraComment.from_api_response(
            {"id": "10817", "parentId": 10798, "body": "Reply"}
        )
        assert int_parent.parent_comment_id == "10798"
        assert int_parent.to_simplified_dict()["parent_comment_id"] == "10798"

        str_parent = JiraComment.from_api_response(
            {"id": "10818", "parentId": "10798", "body": "Reply 2"}
        )
        assert str_parent.parent_comment_id == "10798"

    def test_from_api_response_with_empty_or_null_parent_id(self):
        """Test missing, None, or empty parentId produces None and is omitted."""
        for raw in (
            {"id": "1"},
            {"id": "1", "parentId": None},
            {"id": "1", "parentId": ""},
        ):
            comment = JiraComment.from_api_response(raw)
            assert comment.parent_comment_id is None
            assert "parent_comment_id" not in comment.to_simplified_dict()
