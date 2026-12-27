"""Tests for Jira watcher operations."""

import json
from unittest.mock import MagicMock

import pytest
from atlassian import Jira
from requests import Response

from mcp_atlassian.jira.watchers import WatchersMixin


class TestGetIssueWatchers:
    """Tests for get_issue_watchers method."""

    @pytest.fixture
    def watchers_mixin(self, jira_client):
        """Create a WatchersMixin instance with mocked dependencies."""
        mixin = WatchersMixin(config=jira_client.config)
        mixin.jira = jira_client.jira
        return mixin

    def test_get_watchers_returns_watcher_list(self, watchers_mixin):
        """Test getting watchers for an issue."""
        mock_result = {
            "watchCount": 2,
            "isWatching": True,
            "watchers": [
                {
                    "accountId": "abc123",
                    "displayName": "Alice",
                    "emailAddress": "alice@example.com",
                    "avatarUrls": {"48x48": "https://avatar/alice"},
                },
                {
                    "accountId": "def456",
                    "displayName": "Bob",
                    "emailAddress": "bob@example.com",
                    "avatarUrls": {"48x48": "https://avatar/bob"},
                },
            ],
        }
        watchers_mixin.jira.issue_get_watchers.return_value = mock_result

        result = watchers_mixin.get_issue_watchers("TEST-123")

        watchers_mixin.jira.issue_get_watchers.assert_called_once_with("TEST-123")
        assert result["issue_key"] == "TEST-123"
        assert result["watcher_count"] == 2
        assert result["is_watching"] is True
        assert len(result["watchers"]) == 2
        assert result["watchers"][0]["display_name"] == "Alice"
        assert result["watchers"][1]["display_name"] == "Bob"

    def test_get_watchers_uses_jira_user_model(self, watchers_mixin):
        """Test that watchers are processed through JiraUser model."""
        mock_result = {
            "watchCount": 1,
            "isWatching": False,
            "watchers": [
                {
                    "accountId": "abc123",
                    "name": "alice",
                    "displayName": "Alice Smith",
                    "emailAddress": "alice@example.com",
                    "avatarUrls": {"48x48": "https://avatar/alice"},
                },
            ],
        }
        watchers_mixin.jira.issue_get_watchers.return_value = mock_result

        result = watchers_mixin.get_issue_watchers("TEST-123")

        watcher = result["watchers"][0]
        assert watcher["display_name"] == "Alice Smith"
        assert watcher["name"] == "alice"
        assert watcher["email"] == "alice@example.com"
        assert watcher["avatar_url"] == "https://avatar/alice"

    def test_get_watchers_empty_list(self, watchers_mixin):
        """Test getting watchers when no one is watching."""
        mock_result = {
            "watchCount": 0,
            "isWatching": False,
            "watchers": [],
        }
        watchers_mixin.jira.issue_get_watchers.return_value = mock_result

        result = watchers_mixin.get_issue_watchers("TEST-123")

        assert result["issue_key"] == "TEST-123"
        assert result["watcher_count"] == 0
        assert result["is_watching"] is False
        assert result["watchers"] == []

    def test_get_watchers_invalid_response(self, watchers_mixin):
        """Test graceful handling of unexpected response type."""
        watchers_mixin.jira.issue_get_watchers.return_value = "unexpected string"

        result = watchers_mixin.get_issue_watchers("TEST-123")

        assert result["issue_key"] == "TEST-123"
        assert result["watcher_count"] == 0
        assert result["is_watching"] is False
        assert result["watchers"] == []

    def test_get_watchers_count_fallback(self, watchers_mixin):
        """Test that watcher count falls back to len(watchers)."""
        mock_result = {
            "isWatching": False,
            "watchers": [
                {"displayName": "Alice"},
                {"displayName": "Bob"},
            ],
        }
        watchers_mixin.jira.issue_get_watchers.return_value = mock_result

        result = watchers_mixin.get_issue_watchers("TEST-123")

        assert result["watcher_count"] == 2


class TestAddWatcher:
    """Tests for add_watcher method."""

    @pytest.fixture
    def watchers_mixin(self, jira_client):
        """Create a WatchersMixin instance with mocked dependencies."""
        mixin = WatchersMixin(config=jira_client.config)
        mixin.jira = jira_client.jira
        return mixin

    @pytest.mark.parametrize("lookup", ["Jean Park", "JEAN@example.org", "name=Jean"])
    def test_cloud_add_posts_matching_account(
        self, watchers_mixin: WatchersMixin, lookup: str
    ) -> None:
        watchers_mixin.jira.user_find_by_user_string.return_value = [
            {"displayName": "Jean Parker", "accountId": "other"},
            {
                "displayName": "Jean" if lookup == "name=Jean" else "Jean Park",
                "emailAddress": "jean@example.org",
                "accountId": "target",
            },
        ]
        result = watchers_mixin.add_watcher("OPS-7", lookup)
        watchers_mixin.jira.user_find_by_user_string.assert_called_once_with(
            query=lookup.removeprefix("name="), start=0, limit=50
        )
        assert result["user"] == lookup
        watchers_mixin.jira.issue_add_watcher.assert_called_once_with("OPS-7", "target")

    @pytest.mark.parametrize(
        "names",
        [[], ["Jean Park"], ["Jean", "Jean"], ["Jean"] + ["Jean Park"] * 49],
    )
    def test_cloud_requires_one_exact_match(
        self, watchers_mixin: WatchersMixin, names: list[str]
    ) -> None:
        watchers_mixin.jira.user_find_by_user_string.return_value = [
            {"displayName": name, "accountId": str(i)} for i, name in enumerate(names)
        ]
        with pytest.raises(ValueError, match="account ID"):
            watchers_mixin.add_watcher("OPS-7", "name=Jean")
        watchers_mixin.jira.issue_add_watcher.assert_not_called()

    def test_cloud_incomplete_exact_match_is_ambiguous(
        self, watchers_mixin: WatchersMixin
    ) -> None:
        watchers_mixin.jira.user_find_by_user_string.return_value = [
            {"displayName": "Jean", "accountId": "one"},
            {"displayName": "Jean"},
        ]
        with pytest.raises(ValueError, match="account ID"):
            watchers_mixin.add_watcher("OPS-7", "name=Jean")
        watchers_mixin.jira.issue_add_watcher.assert_not_called()

    @pytest.mark.parametrize(
        "identifier", [" ", "name= ", "x@example.org", "Jean Park"]
    )
    def test_cloud_unresolved_id_is_never_posted(
        self, watchers_mixin: WatchersMixin, identifier: str
    ) -> None:
        watchers_mixin.jira.user_find_by_user_string.return_value = []
        with pytest.raises(ValueError, match="account ID"):
            watchers_mixin.add_watcher("OPS-7", identifier)
        watchers_mixin.jira.issue_add_watcher.assert_not_called()

    @pytest.mark.parametrize(
        "account",
        [
            "1a" * 12,
            "712020:f653aab5-cc61-4c57-8fa8-f7d73b94499d",
            "qm:12345:customer-7",
            "name:123",
            "accountid:123",
            "5b10a2844c20165700ede21g",
            "user-id-789",
            "Jean",
        ],
    )
    def test_cloud_id_needs_no_search(
        self, watchers_mixin: WatchersMixin, account: str
    ) -> None:
        session = MagicMock()
        watchers_mixin.jira = Jira(
            "https://example.atlassian.net", cloud=True, session=session
        )
        response = Response()
        response.status_code = 204
        response._content = b""
        session.request.return_value = response
        watchers_mixin.add_watcher("OPS-7", account)
        session.request.assert_called_once()
        sent = session.request.call_args.kwargs
        assert sent["method"] == "POST"
        assert sent["url"].endswith("/rest/api/2/issue/OPS-7/watchers")
        assert json.loads(sent["data"]) == account

    def test_add_watcher_success(self, watchers_mixin):
        """Test adding a watcher to an issue."""
        watchers_mixin.config.url = "https://dc.example.org"
        watchers_mixin.jira.issue_add_watcher.return_value = None

        result = watchers_mixin.add_watcher("TEST-123", "abc123")

        watchers_mixin.jira.user_find_by_user_string.assert_not_called()
        watchers_mixin.jira.issue_add_watcher.assert_called_once_with(
            "TEST-123", "abc123"
        )
        assert result["success"] is True
        assert result["issue_key"] == "TEST-123"
        assert result["user"] == "abc123"
        assert "abc123" in result["message"]

    def test_add_watcher_calls_correct_api(self, watchers_mixin):
        """Test that issue_add_watcher is called with correct args."""
        watchers_mixin.jira.issue_add_watcher.return_value = None

        watchers_mixin.add_watcher("PROJ-456", "user-id-789")

        watchers_mixin.jira.issue_add_watcher.assert_called_once_with(
            "PROJ-456", "user-id-789"
        )


class TestRemoveWatcher:
    """Tests for remove_watcher method."""

    @pytest.fixture
    def watchers_mixin(self, jira_client):
        """Create a WatchersMixin instance with mocked dependencies."""
        mixin = WatchersMixin(config=jira_client.config)
        mixin.jira = jira_client.jira
        return mixin

    @pytest.mark.parametrize(
        ("url", "wrong"),
        [
            ("https://test.atlassian.net", {"username": "alice"}),
            ("https://jira.example.com", {"account_id": "id123"}),
            ("https://test.atlassian.net", {"account_id": " "}),
            ("https://jira.example.com", {"username": " "}),
        ],
    )
    def test_reject_wrong_watcher_id(
        self, watchers_mixin: WatchersMixin, url: str, wrong: dict[str, str]
    ) -> None:
        watchers_mixin.config.url = url
        with pytest.raises(ValueError):
            watchers_mixin.remove_watcher("TEST-123", **wrong)
        watchers_mixin.jira.issue_delete_watcher.assert_not_called()

    def test_dc_watcher_reports_login(self, watchers_mixin: WatchersMixin) -> None:
        watchers_mixin.config.url = "https://jira.example.com"
        result = watchers_mixin.remove_watcher(
            "TEST-123", username="alice", account_id="id123"
        )
        assert result["user"] == "alice"

    def test_remove_watcher_with_account_id(self, watchers_mixin):
        """Test removing a watcher using account ID (Cloud)."""
        watchers_mixin.jira.issue_delete_watcher.return_value = None

        result = watchers_mixin.remove_watcher("TEST-123", account_id="abc123")

        assert result["success"] is True
        assert result["issue_key"] == "TEST-123"
        assert result["user"] == "abc123"
        watchers_mixin.jira.issue_delete_watcher.assert_called_once_with(
            "TEST-123", user=None, account_id="abc123"
        )

    def test_remove_watcher_with_username(self, watchers_mixin):
        """Test removing a watcher using username (Server/DC)."""
        watchers_mixin.config.url = "https://jira.example.com"
        watchers_mixin.jira.issue_delete_watcher.return_value = None

        result = watchers_mixin.remove_watcher("TEST-123", username="jdoe")

        assert result["success"] is True
        assert result["issue_key"] == "TEST-123"
        assert result["user"] == "jdoe"
        watchers_mixin.jira.issue_delete_watcher.assert_called_once_with(
            "TEST-123", user="jdoe", account_id=None
        )

    def test_remove_watcher_no_identifier_raises_error(self, watchers_mixin):
        """Test that ValueError is raised when no identifier provided."""
        with pytest.raises(
            ValueError, match="Either username or account_id must be provided"
        ):
            watchers_mixin.remove_watcher("TEST-123")

    def test_remove_watcher_prefers_account_id_display(self, watchers_mixin):
        """Test that account_id is used for display when both provided."""
        watchers_mixin.jira.issue_delete_watcher.return_value = None

        result = watchers_mixin.remove_watcher(
            "TEST-123", username="jdoe", account_id="abc123"
        )

        assert result["user"] == "abc123"
