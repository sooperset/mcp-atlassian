"""Tests for the Jira Search mixin."""

from typing import Any
from unittest.mock import ANY, MagicMock

import pytest
import requests

from mcp_atlassian.jira import JiraFetcher
from mcp_atlassian.jira.constants import DEFAULT_READ_JIRA_FIELDS
from mcp_atlassian.jira.search import SearchMixin
from mcp_atlassian.models.jira import JiraIssue, JiraSearchResult


class TestSearchMixin:
    """Tests for the SearchMixin class."""

    @pytest.fixture
    def search_mixin(self, jira_fetcher: JiraFetcher) -> SearchMixin:
        """Create a SearchMixin instance with mocked dependencies."""
        mixin = jira_fetcher

        # Mock methods that are typically provided by other mixins
        mixin._clean_text = MagicMock(side_effect=lambda text: text if text else "")

        # Set config with is_cloud=False by default (Server/DC)
        mixin.config = MagicMock()
        mixin.config.is_cloud = False
        mixin.config.projects_filter = None
        mixin.config.url = "https://example.atlassian.net"

        return mixin

    @pytest.fixture
    def mock_issues_response(self) -> dict:
        """Create a mock Jira issues response for testing."""
        return {
            "issues": [
                {
                    "id": "10001",
                    "key": "TEST-123",
                    "fields": {
                        "summary": "Test issue",
                        "issuetype": {"name": "Bug"},
                        "status": {"name": "Open"},
                        "description": "Test description",
                        "created": "2024-01-01T10:00:00.000+0000",
                        "updated": "2024-01-01T11:00:00.000+0000",
                    },
                }
            ],
            "total": 1,
            "startAt": 0,
            "maxResults": 50,
        }

    def test_search_issues_calls_v3_api_for_cloud(
        self,
        search_mixin: SearchMixin,
        mock_issues_response,
    ):
        """Test that Cloud uses POST /rest/api/3/search/jql (v3 API)."""
        # Setup: Mock config.is_cloud = True
        search_mixin.config.is_cloud = True
        search_mixin.config.projects_filter = None
        search_mixin.config.url = "https://test.example.com"

        # Setup: Mock v3 API response
        search_mixin.jira.post = MagicMock(return_value=mock_issues_response)
        search_mixin.jira.jql = MagicMock(return_value=mock_issues_response)

        # Act
        jql_query = "project = TEST"
        result = search_mixin.search_issues(jql_query, limit=10, start=0)

        # Assert: Basic result verification
        assert isinstance(result, JiraSearchResult)
        assert len(result.issues) > 0

        # Assert: v3 API (POST) was called for Cloud
        search_mixin.jira.post.assert_called_once()
        call_args = search_mixin.jira.post.call_args
        assert call_args[0][0] == "rest/api/3/search/jql"
        assert call_args[1]["json"]["jql"] == jql_query
        assert call_args[1]["json"]["fields"] == sorted(DEFAULT_READ_JIRA_FIELDS)

        # Assert: v2 API (jql) was NOT called
        search_mixin.jira.jql.assert_not_called()

    def test_search_issues_calls_jql_for_server(
        self,
        search_mixin: SearchMixin,
        mock_issues_response,
    ):
        """Test that Server/DC uses jql method (v2 API)."""
        # Setup: Mock config.is_cloud = False
        search_mixin.config.is_cloud = False
        search_mixin.config.projects_filter = None
        search_mixin.config.url = "https://test.example.com"

        # Setup: Mock response
        search_mixin.jira.post = MagicMock(return_value=mock_issues_response)
        search_mixin.jira.jql = MagicMock(return_value=mock_issues_response)

        # Act
        jql_query = "project = TEST"
        result = search_mixin.search_issues(jql_query, limit=10, start=0)

        # Assert: Basic result verification
        assert isinstance(result, JiraSearchResult)
        assert len(result.issues) > 0

        # Assert: jql method was called for Server/DC
        search_mixin.jira.jql.assert_called_once_with(
            jql_query, fields=ANY, start=0, limit=10, expand=None
        )

        # Assert: v3 API (POST) was NOT called
        search_mixin.jira.post.assert_not_called()

    def test_search_issues_basic(self, search_mixin: SearchMixin):
        """Test basic search functionality."""
        # Setup mock response
        mock_issues = {
            "issues": [
                {
                    "id": "10001",
                    "key": "TEST-123",
                    "fields": {
                        "summary": "Test issue",
                        "issuetype": {"name": "Bug"},
                        "status": {"name": "Open"},
                        "description": "Issue description",
                        "created": "2024-01-01T10:00:00.000+0000",
                        "updated": "2024-01-01T11:00:00.000+0000",
                        "priority": {"name": "High"},
                    },
                }
            ],
            "total": 1,
            "startAt": 0,
            "maxResults": 50,
        }
        search_mixin.jira.jql.return_value = mock_issues

        # Call the method
        result = search_mixin.search_issues("project = TEST")

        # Verify
        search_mixin.jira.jql.assert_called_once_with(
            "project = TEST",
            fields=ANY,
            start=0,
            limit=50,
            expand=None,
        )

        # Verify results
        assert isinstance(result, JiraSearchResult)
        assert len(result.issues) == 1
        assert all(isinstance(issue, JiraIssue) for issue in result.issues)
        assert result.total == 1
        assert result.start_at == 0
        assert result.max_results == 50

        # Check the first issue
        issue = result.issues[0]
        assert issue.key == "TEST-123"
        assert issue.summary == "Test issue"
        assert issue.description == "Issue description"
        assert issue.status is not None
        assert issue.status.name == "Open"
        assert issue.issue_type is not None
        assert issue.issue_type.name == "Bug"
        assert issue.priority is not None
        assert issue.priority.name == "High"

        # Remove backward compatibility checks
        assert "Issue description" in issue.description
        assert issue.key == "TEST-123"

    def test_search_issues_with_empty_description(self, search_mixin: SearchMixin):
        """Test search with issues that have no description."""
        # Setup mock response
        mock_issues = {
            "issues": [
                {
                    "id": "10001",
                    "key": "TEST-123",
                    "fields": {
                        "summary": "Test issue",
                        "issuetype": {"name": "Bug"},
                        "status": {"name": "Open"},
                        "description": None,
                        "created": "2024-01-01T10:00:00.000+0000",
                        "updated": "2024-01-01T11:00:00.000+0000",
                    },
                }
            ],
            "total": 1,
            "startAt": 0,
            "maxResults": 50,
        }
        search_mixin.jira.jql.return_value = mock_issues

        # Call the method
        result = search_mixin.search_issues("project = TEST")

        # Verify results
        assert len(result.issues) == 1
        assert isinstance(result.issues[0], JiraIssue)
        assert result.issues[0].key == "TEST-123"
        assert result.issues[0].description is None
        assert result.issues[0].summary == "Test issue"

        # Update to use direct properties instead of backward compatibility
        assert "Test issue" in result.issues[0].summary

    def test_search_issues_with_missing_fields(self, search_mixin: SearchMixin):
        """Test search with issues missing some fields."""
        # Setup mock response
        mock_issues = {
            "issues": [
                {
                    "key": "TEST-123",
                    "fields": {
                        "summary": "Test issue",
                        # Missing issuetype, status, etc.
                    },
                }
            ],
            "total": 1,
            "startAt": 0,
            "maxResults": 50,
        }
        search_mixin.jira.jql.return_value = mock_issues

        # Call the method
        result = search_mixin.search_issues("project = TEST")

        # Verify results
        assert len(result.issues) == 1
        assert isinstance(result.issues[0], JiraIssue)
        assert result.issues[0].key == "TEST-123"
        assert result.issues[0].summary == "Test issue"
        assert result.issues[0].status is None
        assert result.issues[0].issue_type is None

    def test_search_issues_with_empty_results(self, search_mixin: SearchMixin):
        """Test search with no results."""
        # Setup mock response
        search_mixin.jira.jql.return_value = {"issues": []}

        # Call the method
        result = search_mixin.search_issues("project = NONEXISTENT")

        # Verify results
        assert isinstance(result, JiraSearchResult)
        assert len(result.issues) == 0
        assert result.total == -1

    def test_search_issues_with_error(self, search_mixin: SearchMixin):
        """Test search with API error."""
        # Setup mock to raise exception
        search_mixin.jira.jql.side_effect = Exception("API Error")

        # Call the method and verify it raises the expected exception
        with pytest.raises(Exception, match="Error searching issues"):
            search_mixin.search_issues("project = TEST")

    def test_search_issues_with_projects_filter(self, search_mixin: SearchMixin):
        """Test search with projects filter."""
        # Setup mock response
        mock_issues = {
            "issues": [
                {
                    "id": "10001",
                    "key": "TEST-123",
                    "fields": {
                        "summary": "Test issue",
                        "issuetype": {"name": "Bug"},
                        "status": {"name": "Open"},
                    },
                }
            ],
            "total": 1,
            "startAt": 0,
            "maxResults": 50,
        }
        search_mixin.jira.jql.return_value = mock_issues
        search_mixin.config.url = "https://example.atlassian.net"

        # Test with single project filter (non-reserved keys are not quoted)
        result = search_mixin.search_issues("text ~ 'test'", projects_filter="TEST")
        search_mixin.jira.jql.assert_called_with(
            "(text ~ 'test') AND (project = TEST)",
            fields=ANY,
            start=0,
            limit=50,
            expand=None,
        )
        assert len(result.issues) == 1
        assert result.total == 1

        # Test with multiple project filter
        result = search_mixin.search_issues("text ~ 'test'", projects_filter="TEST,DEV")
        search_mixin.jira.jql.assert_called_with(
            "(text ~ 'test') AND (project IN (TEST, DEV))",
            fields=ANY,
            start=0,
            limit=50,
            expand=None,
        )
        assert len(result.issues) == 1
        assert result.total == 1

    def test_search_issues_with_config_projects_filter(self, search_mixin: SearchMixin):
        """Test search with projects filter from config."""
        # Setup mock response
        mock_issues = {
            "issues": [
                {
                    "id": "10001",
                    "key": "TEST-123",
                    "fields": {
                        "summary": "Test issue",
                        "issuetype": {"name": "Bug"},
                        "status": {"name": "Open"},
                    },
                }
            ],
            "total": 1,
            "startAt": 0,
            "maxResults": 50,
        }
        search_mixin.jira.jql.return_value = mock_issues
        search_mixin.config.url = "https://example.atlassian.net"
        search_mixin.config.projects_filter = "TEST,DEV"

        # Test with config filter (non-reserved keys are not quoted)
        result = search_mixin.search_issues("text ~ 'test'")
        search_mixin.jira.jql.assert_called_with(
            "(text ~ 'test') AND (project IN (TEST, DEV))",
            fields=ANY,
            start=0,
            limit=50,
            expand=None,
        )
        assert len(result.issues) == 1
        assert result.total == 1

        # A projects_filter arg narrows within the config allowlist (hard boundary):
        # the config filter is still ANDed, it cannot be replaced.
        result = search_mixin.search_issues("text ~ 'test'", projects_filter="OVERRIDE")
        search_mixin.jira.jql.assert_called_with(
            "((text ~ 'test') AND (project IN (TEST, DEV))) AND (project = OVERRIDE)",
            fields=ANY,
            start=0,
            limit=50,
            expand=None,
        )
        assert len(result.issues) == 1
        assert result.total == 1

        # Same with a multi-project narrowing arg.
        result = search_mixin.search_issues(
            "text ~ 'test'", projects_filter="OVER1,OVER2"
        )
        search_mixin.jira.jql.assert_called_with(
            "((text ~ 'test') AND (project IN (TEST, DEV))) "
            "AND (project IN (OVER1, OVER2))",
            fields=ANY,
            start=0,
            limit=50,
            expand=None,
        )
        assert len(result.issues) == 1
        assert result.total == 1

    def test_search_issues_with_fields_parameter(self, search_mixin: SearchMixin):
        """Test search with specific fields parameter, including custom fields."""
        # Setup mock response with a custom field
        mock_issues = {
            "issues": [
                {
                    "id": "10001",
                    "key": "TEST-123",
                    "fields": {
                        "summary": "Test issue with custom field",
                        "assignee": {
                            "displayName": "Test User",
                            "emailAddress": "test@example.com",
                            "active": True,
                        },
                        "customfield_10049": "Custom value",
                        "issuetype": {"name": "Bug"},
                        "status": {"name": "Open"},
                        "description": "Issue description",
                        "created": "2024-01-01T10:00:00.000+0000",
                        "updated": "2024-01-01T11:00:00.000+0000",
                        "priority": {"name": "High"},
                    },
                }
            ],
            "total": 1,
            "startAt": 0,
            "maxResults": 50,
        }
        search_mixin.jira.jql.return_value = mock_issues
        search_mixin.config.url = "https://example.atlassian.net"

        # Call the method with specific fields
        result = search_mixin.search_issues(
            "project = TEST", fields="summary,assignee,customfield_10049"
        )

        # Verify the JQL call includes the fields parameter
        search_mixin.jira.jql.assert_called_once_with(
            "project = TEST",
            fields="summary,assignee,customfield_10049",
            start=0,
            limit=50,
            expand=None,
        )

        # Verify results
        assert isinstance(result, JiraSearchResult)
        assert len(result.issues) == 1
        issue = result.issues[0]

        # Convert to simplified dict to check field filtering
        simplified = issue.to_simplified_dict()

        # These fields should be included (plus id and key which are always included)
        assert "id" in simplified
        assert "key" in simplified
        assert "summary" in simplified
        assert "assignee" in simplified
        assert "customfield_10049" in simplified

        assert simplified["customfield_10049"] == {"value": "Custom value"}
        assert "assignee" in simplified
        assert simplified["assignee"]["display_name"] == "Test User"

    def test_get_board_issues(self, search_mixin: SearchMixin):
        """Test get_board_issues method."""
        mock_issues = {
            "issues": [
                {
                    "id": "10001",
                    "key": "TEST-123",
                    "fields": {
                        "summary": "Test issue",
                        "issuetype": {"name": "Bug"},
                        "status": {"name": "Open"},
                        "description": "Issue description",
                        "created": "2024-01-01T10:00:00.000+0000",
                        "updated": "2024-01-01T11:00:00.000+0000",
                        "priority": {"name": "High"},
                    },
                }
            ],
            "total": 1,
            "startAt": 0,
            "maxResults": 50,
        }
        search_mixin.jira.get_issues_for_board.return_value = mock_issues

        # Call the method
        result = search_mixin.get_board_issues("1000", jql="", limit=20)

        search_mixin.jira.get_issues_for_board.assert_called_once_with(
            board_id="1000",
            jql="",
            fields=",".join(sorted(DEFAULT_READ_JIRA_FIELDS)),
            start=0,
            limit=20,
            expand=None,
        )

        # Verify results
        assert isinstance(result, JiraSearchResult)
        assert len(result.issues) == 1
        assert all(isinstance(issue, JiraIssue) for issue in result.issues)
        assert result.total == 1
        assert result.start_at == 0
        assert result.max_results == 50

        # Check the first issue
        issue = result.issues[0]
        assert issue.key == "TEST-123"
        assert issue.summary == "Test issue"
        assert issue.description == "Issue description"
        assert issue.status is not None
        assert issue.status.name == "Open"
        assert issue.issue_type is not None
        assert issue.issue_type.name == "Bug"
        assert issue.priority is not None
        assert issue.priority.name == "High"

        # Remove backward compatibility checks
        assert "Issue description" in issue.description
        assert issue.key == "TEST-123"

    def test_get_board_issues_exception(self, search_mixin: SearchMixin):
        search_mixin.jira.get_issues_for_board.side_effect = Exception("API Error")

        with pytest.raises(Exception) as e:
            search_mixin.get_board_issues("1000", jql="", limit=20)
        assert "API Error" in str(e.value)

    def test_get_board_issues_http_error(self, search_mixin: SearchMixin):
        search_mixin.jira.get_issues_for_board.side_effect = requests.HTTPError(
            response=MagicMock(content="API Error content")
        )

        with pytest.raises(Exception) as e:
            search_mixin.get_board_issues("1000", jql="", limit=20)
        assert "API Error content" in str(e.value)

    def test_get_sprint_issues(self, search_mixin: SearchMixin):
        """Test get_sprint_issues method."""
        mock_issues = {
            "issues": [
                {
                    "id": "10001",
                    "key": "TEST-123",
                    "fields": {
                        "summary": "Test issue",
                        "issuetype": {"name": "Bug"},
                        "status": {"name": "Open"},
                        "description": "Issue description",
                        "created": "2024-01-01T10:00:00.000+0000",
                        "updated": "2024-01-01T11:00:00.000+0000",
                        "priority": {"name": "High"},
                    },
                }
            ],
            "total": 1,
            "startAt": 0,
            "maxResults": 50,
        }

        # Mock search_issues since get_sprint_issues now uses it internally
        search_result = JiraSearchResult.from_api_response(
            mock_issues, base_url=search_mixin.config.url
        )
        search_mixin.search_issues = MagicMock(return_value=search_result)

        # Call the method
        result = search_mixin.get_sprint_issues("10001")

        # Verify that search_issues was called with correct JQL
        search_mixin.search_issues.assert_called_once_with(
            jql="sprint = 10001",
            fields=None,
            start=0,
            limit=50,
        )

        # Verify results
        assert isinstance(result, JiraSearchResult)
        assert len(result.issues) == 1
        assert all(isinstance(issue, JiraIssue) for issue in result.issues)
        assert result.total == 1
        assert result.start_at == 0
        assert result.max_results == 50

        # Check the first issue
        issue = result.issues[0]
        assert issue.key == "TEST-123"
        assert issue.summary == "Test issue"
        assert issue.description == "Issue description"
        assert issue.status is not None
        assert issue.status.name == "Open"
        assert issue.issue_type is not None
        assert issue.issue_type.name == "Bug"
        assert issue.priority is not None
        assert issue.priority.name == "High"

    def test_get_sprint_issues_exception(self, search_mixin: SearchMixin):
        search_mixin.search_issues = MagicMock(side_effect=Exception("API Error"))

        with pytest.raises(Exception) as e:
            search_mixin.get_sprint_issues("10001")
        assert "API Error" in str(e.value)

    def test_get_sprint_issues_http_error(self, search_mixin: SearchMixin):
        search_mixin.search_issues = MagicMock(
            side_effect=requests.HTTPError(
                response=MagicMock(content="API Error content")
            )
        )

        with pytest.raises(Exception) as e:
            search_mixin.get_sprint_issues("10001")
        assert "Error searching issues for sprint" in str(e.value)

    def test_get_sprint_issues_with_fields_parameter(self, search_mixin: SearchMixin):
        """Test get_sprint_issues method properly passes fields parameter to search_issues."""
        mock_issues = {
            "issues": [
                {
                    "id": "10001",
                    "key": "TEST-123",
                    "fields": {
                        "summary": "Test issue with custom field",
                        "assignee": {
                            "displayName": "Test User",
                            "emailAddress": "test@example.com",
                            "active": True,
                        },
                        "customfield_10049": "Custom value",
                        "issuetype": {"name": "Bug"},
                        "status": {"name": "Open"},
                        "description": "Issue description",
                        "created": "2024-01-01T10:00:00.000+0000",
                        "updated": "2024-01-01T11:00:00.000+0000",
                        "priority": {"name": "High"},
                    },
                }
            ],
            "total": 1,
            "startAt": 0,
            "maxResults": 50,
        }

        # Mock search_issues to return a result with requested_fields set
        search_result = JiraSearchResult.from_api_response(
            mock_issues,
            base_url=search_mixin.config.url,
            requested_fields="summary,assignee,customfield_10049",
        )
        search_mixin.search_issues = MagicMock(return_value=search_result)

        # Call the method with specific fields
        result = search_mixin.get_sprint_issues(
            "10001", fields="summary,assignee,customfield_10049"
        )

        # Verify that search_issues was called with correct parameters
        search_mixin.search_issues.assert_called_once_with(
            jql="sprint = 10001",
            fields="summary,assignee,customfield_10049",
            start=0,
            limit=50,
        )

        # Verify results
        assert isinstance(result, JiraSearchResult)
        assert len(result.issues) == 1
        issue = result.issues[0]

        # Convert to simplified dict to check field filtering
        simplified = issue.to_simplified_dict()

        # These fields should be included (plus id and key which are always included)
        assert "id" in simplified
        assert "key" in simplified
        assert "summary" in simplified
        assert "assignee" in simplified
        assert "customfield_10049" in simplified

        assert simplified["customfield_10049"] == {"value": "Custom value"}
        assert "assignee" in simplified
        assert simplified["assignee"]["display_name"] == "Test User"

    @pytest.mark.parametrize("is_cloud", [True, False])
    def test_search_issues_with_projects_filter_jql_construction(
        self, search_mixin: SearchMixin, mock_issues_response, is_cloud
    ):
        """Test that JQL string is correctly constructed when projects_filter is provided."""
        # Setup
        search_mixin.config.is_cloud = is_cloud
        search_mixin.config.projects_filter = (
            None  # Don't use config filter for this test
        )
        search_mixin.config.url = "https://test.example.com"

        # Setup mock response for both API methods
        search_mixin.jira.post = MagicMock(return_value=mock_issues_response)
        search_mixin.jira.jql = MagicMock(return_value=mock_issues_response)

        # Helper to get the JQL from the appropriate mock
        def get_jql_from_call():
            if is_cloud:
                return search_mixin.jira.post.call_args[1]["json"]["jql"]
            else:
                return search_mixin.jira.jql.call_args[0][0]

        # Act: Single project filter (non-reserved keys are not quoted)
        search_mixin.search_issues("text ~ 'test'", projects_filter="TEST")

        # Assert: JQL verification
        assert get_jql_from_call() == "(text ~ 'test') AND (project = TEST)"

        # Reset mocks for next call
        search_mixin.jira.post.reset_mock()
        search_mixin.jira.jql.reset_mock()

        # Act: Multiple projects filter
        search_mixin.search_issues("text ~ 'test'", projects_filter="TEST, DEV")
        # Assert: JQL verification
        assert get_jql_from_call() == "(text ~ 'test') AND (project IN (TEST, DEV))"

        # Reset mocks for next call
        search_mixin.jira.post.reset_mock()
        search_mixin.jira.jql.reset_mock()

        # Act: Call with both JQL and filter — the allowlist is always ANDed, so a
        # caller-supplied project clause cannot escape the configured filter.
        search_mixin.search_issues("project = OTHER", projects_filter="TEST")
        assert get_jql_from_call() == "(project = OTHER) AND (project = TEST)"

    @pytest.mark.parametrize("is_cloud", [True, False])
    def test_search_issues_with_config_projects_filter_jql_construction(
        self, search_mixin: SearchMixin, mock_issues_response, is_cloud
    ):
        """Test that JQL string is correctly constructed when config.projects_filter is used."""
        # Setup
        search_mixin.config.is_cloud = is_cloud
        search_mixin.config.projects_filter = "CONF1,CONF2"  # Set config filter
        search_mixin.config.url = "https://test.example.com"

        # Setup mock response for both API methods
        search_mixin.jira.post = MagicMock(return_value=mock_issues_response)
        search_mixin.jira.jql = MagicMock(return_value=mock_issues_response)

        # Helper to get the JQL from the appropriate mock
        def get_jql_from_call():
            if is_cloud:
                return search_mixin.jira.post.call_args[1]["json"]["jql"]
            else:
                return search_mixin.jira.jql.call_args[0][0]

        # Act: Use config filter (non-reserved keys are not quoted)
        search_mixin.search_issues("text ~ 'test'")
        # Assert: JQL verification
        assert get_jql_from_call() == (
            "(text ~ 'test') AND (project IN (CONF1, CONF2))"
        )

        # Reset mocks for next call
        search_mixin.jira.post.reset_mock()
        search_mixin.jira.jql.reset_mock()

        # Act: a projects_filter arg narrows within the config allowlist; it cannot
        # replace it, so the config filter is still ANDed (hard boundary).
        search_mixin.search_issues("text ~ 'test'", projects_filter="OVERRIDE")
        assert get_jql_from_call() == (
            "((text ~ 'test') AND (project IN (CONF1, CONF2))) AND (project = OVERRIDE)"
        )

    @pytest.mark.parametrize("is_cloud", [True, False])
    def test_search_issues_with_empty_jql_and_projects_filter(
        self, search_mixin: SearchMixin, mock_issues_response, is_cloud
    ):
        """Test that empty JQL correctly prepends project filter without AND."""
        # Setup
        search_mixin.config.is_cloud = is_cloud
        search_mixin.config.projects_filter = None
        search_mixin.config.url = "https://test.example.com"

        # Setup mock response for both API methods
        search_mixin.jira.post = MagicMock(return_value=mock_issues_response)
        search_mixin.jira.jql = MagicMock(return_value=mock_issues_response)

        # Helper to get the JQL from the appropriate mock
        def get_jql_from_call():
            if is_cloud:
                return search_mixin.jira.post.call_args[1]["json"]["jql"]
            else:
                return search_mixin.jira.jql.call_args[0][0]

        # Test 1: Empty string JQL with single project (non-reserved, not quoted)
        search_mixin.search_issues("", projects_filter="PROJ1")
        assert get_jql_from_call() == "project = PROJ1"

        # Reset mocks
        search_mixin.jira.post.reset_mock()
        search_mixin.jira.jql.reset_mock()

        # Test 2: Empty string JQL with multiple projects
        search_mixin.search_issues("", projects_filter="PROJ1,PROJ2")
        assert get_jql_from_call() == "project IN (PROJ1, PROJ2)"

        # Reset mocks
        search_mixin.jira.post.reset_mock()
        search_mixin.jira.jql.reset_mock()

        # Test 3: None JQL with projects filter
        result = search_mixin.search_issues(None, projects_filter="PROJ1")
        assert get_jql_from_call() == "project = PROJ1"
        assert isinstance(result, JiraSearchResult)

    @pytest.mark.parametrize("is_cloud", [True, False])
    def test_search_issues_with_order_by_and_projects_filter(
        self, search_mixin: SearchMixin, mock_issues_response, is_cloud
    ):
        """Test that JQL starting with ORDER BY correctly prepends project filter."""
        # Setup
        search_mixin.config.is_cloud = is_cloud
        search_mixin.config.projects_filter = None
        search_mixin.config.url = "https://test.example.com"

        # Setup mock response for both API methods
        search_mixin.jira.post = MagicMock(return_value=mock_issues_response)
        search_mixin.jira.jql = MagicMock(return_value=mock_issues_response)

        # Helper to get the JQL from the appropriate mock
        def get_jql_from_call():
            if is_cloud:
                return search_mixin.jira.post.call_args[1]["json"]["jql"]
            else:
                return search_mixin.jira.jql.call_args[0][0]

        # Test 1: ORDER BY with single project (non-reserved, not quoted)
        search_mixin.search_issues("ORDER BY created DESC", projects_filter="PROJ1")
        assert get_jql_from_call() == "project = PROJ1 ORDER BY created DESC"

        # Reset mocks
        search_mixin.jira.post.reset_mock()
        search_mixin.jira.jql.reset_mock()

        # Test 2: ORDER BY with multiple projects
        search_mixin.search_issues(
            "ORDER BY created DESC", projects_filter="PROJ1,PROJ2"
        )
        assert get_jql_from_call() == "project IN (PROJ1, PROJ2) ORDER BY created DESC"

        # Reset mocks
        search_mixin.jira.post.reset_mock()
        search_mixin.jira.jql.reset_mock()

        # Test 3: Case insensitive ORDER BY
        search_mixin.search_issues("order by updated ASC", projects_filter="PROJ1")
        assert get_jql_from_call() == "project = PROJ1 order by updated ASC"

        # Reset mocks
        search_mixin.jira.post.reset_mock()
        search_mixin.jira.jql.reset_mock()

        # Test 4: ORDER BY with extra spaces
        search_mixin.search_issues(
            "  ORDER BY priority DESC  ", projects_filter="PROJ1"
        )
        assert get_jql_from_call() == "project = PROJ1 ORDER BY priority DESC"

    @pytest.mark.parametrize("is_cloud", [True, False])
    def test_search_issues_jql_reserved_word_quoted(
        self, search_mixin: SearchMixin, mock_issues_response, is_cloud
    ):
        """Test that reserved JQL words in project keys are auto-quoted."""
        search_mixin.config.is_cloud = is_cloud
        search_mixin.config.projects_filter = None
        search_mixin.config.url = "https://test.example.com"

        search_mixin.jira.post = MagicMock(return_value=mock_issues_response)
        search_mixin.jira.jql = MagicMock(return_value=mock_issues_response)

        def get_jql_from_call():
            if is_cloud:
                return search_mixin.jira.post.call_args[1]["json"]["jql"]
            else:
                return search_mixin.jira.jql.call_args[0][0]

        # project = IF → IF gets quoted
        search_mixin.search_issues("project = IF AND status = Open")
        assert get_jql_from_call() == 'project = "IF" AND status = Open'

        search_mixin.jira.post.reset_mock()
        search_mixin.jira.jql.reset_mock()

        # project IN with reserved words
        search_mixin.search_issues("project IN (IF, AND, TEST)")
        assert get_jql_from_call() == 'project IN ("IF", "AND", TEST)'

        search_mixin.jira.post.reset_mock()
        search_mixin.jira.jql.reset_mock()

        # Non-reserved project key — no change
        search_mixin.search_issues("project = TEST AND status = Open")
        assert get_jql_from_call() == "project = TEST AND status = Open"

        search_mixin.jira.post.reset_mock()
        search_mixin.jira.jql.reset_mock()

        # EMPTY is a JQL keyword, not a project key, so it stays bare
        search_mixin.search_issues("project != EMPTY ORDER BY created DESC")
        assert get_jql_from_call() == "project != EMPTY ORDER BY created DESC"

    @pytest.mark.parametrize("is_cloud", [True, False])
    def test_search_issues_none_jql_with_projects_filter(
        self, search_mixin: SearchMixin, mock_issues_response, is_cloud
    ):
        """Test that jql=None with projects_filter still works after sanitize."""
        search_mixin.config.is_cloud = is_cloud
        search_mixin.config.projects_filter = None
        search_mixin.config.url = "https://test.example.com"

        search_mixin.jira.post = MagicMock(return_value=mock_issues_response)
        search_mixin.jira.jql = MagicMock(return_value=mock_issues_response)

        def get_jql_from_call():
            if is_cloud:
                return search_mixin.jira.post.call_args[1]["json"]["jql"]
            else:
                return search_mixin.jira.jql.call_args[0][0]

        result = search_mixin.search_issues(None, projects_filter="PROJ1")
        assert isinstance(result, JiraSearchResult)
        assert get_jql_from_call() == "project = PROJ1"

    def test_get_board_issues_jql_reserved_word_quoted(self, search_mixin: SearchMixin):
        """Test that reserved JQL words are quoted in get_board_issues JQL."""
        mock_issues = {
            "issues": [
                {
                    "id": "10001",
                    "key": "IF-1",
                    "fields": {
                        "summary": "Test",
                        "issuetype": {"name": "Bug"},
                        "status": {"name": "Open"},
                    },
                }
            ],
            "total": 1,
            "startAt": 0,
            "maxResults": 50,
        }
        search_mixin.jira.get_issues_for_board.return_value = mock_issues

        search_mixin.get_board_issues("1000", jql="project = IF", limit=20)
        call_kwargs = search_mixin.jira.get_issues_for_board.call_args
        assert call_kwargs[1]["jql"] == 'project = "IF"'

    @pytest.mark.parametrize("is_cloud", [True, False])
    def test_search_issues_with_trailing_order_by_and_projects_filter(
        self, search_mixin: SearchMixin, mock_issues_response, is_cloud
    ):
        """Test that JQL with trailing ORDER BY correctly extracts and appends it after project filter."""
        # Setup
        search_mixin.config.is_cloud = is_cloud
        search_mixin.config.projects_filter = None
        search_mixin.config.url = "https://test.example.com"

        # Setup mock response for both API methods
        search_mixin.jira.post = MagicMock(return_value=mock_issues_response)
        search_mixin.jira.jql = MagicMock(return_value=mock_issues_response)

        # Helper to get the JQL from the appropriate mock
        def get_jql_from_call():
            if is_cloud:
                return search_mixin.jira.post.call_args[1]["json"]["jql"]
            else:
                return search_mixin.jira.jql.call_args[0][0]

        # Test 1: Query with trailing ORDER BY - should extract and append after project filter
        search_mixin.search_issues(
            'assignee = "testuser" ORDER BY updated DESC', projects_filter="PROJ1"
        )
        assert (
            get_jql_from_call()
            == '(assignee = "testuser") AND (project = PROJ1) ORDER BY updated DESC'
        )

        # Reset mocks
        search_mixin.jira.post.reset_mock()
        search_mixin.jira.jql.reset_mock()

        # Test 2: Query with trailing ORDER BY and multiple projects
        search_mixin.search_issues(
            'status = "Done" ORDER BY created ASC', projects_filter="PROJ1,PROJ2"
        )
        assert (
            get_jql_from_call() == '(status = "Done") AND (project IN (PROJ1, PROJ2)) '
            "ORDER BY created ASC"
        )

        # Reset mocks
        search_mixin.jira.post.reset_mock()
        search_mixin.jira.jql.reset_mock()

        # Test 3: Query with case-insensitive trailing order by
        search_mixin.search_issues(
            "priority = High order by updated desc", projects_filter="PROJ1"
        )
        assert (
            get_jql_from_call()
            == "(priority = High) AND (project = PROJ1) order by updated desc"
        )

    # Tests for JQL injection prevention in projects filter (PR #949)

    @pytest.mark.parametrize("is_cloud", [True, False])
    def test_projects_filter_cannot_inject_or_outside_config_allowlist(
        self,
        search_mixin: SearchMixin,
        mock_issues_response: dict,
        is_cloud: bool,
    ) -> None:
        """A caller filter must remain one literal inside the configured boundary."""
        search_mixin.config.is_cloud = is_cloud
        search_mixin.config.projects_filter = "ALLOWED"
        search_mixin.config.url = "https://test.example.com"
        search_mixin.jira.post = MagicMock(return_value=mock_issues_response)
        search_mixin.jira.jql = MagicMock(return_value=mock_issues_response)

        search_mixin.search_issues(
            "status = Open", projects_filter="X OR project = OUTSIDE"
        )

        if is_cloud:
            jql = search_mixin.jira.post.call_args.kwargs["json"]["jql"]
        else:
            jql = search_mixin.jira.jql.call_args.args[0]
        assert jql == (
            "((status = Open) AND (project = ALLOWED)) "
            'AND (project = "X OR project = OUTSIDE")'
        )

    @pytest.mark.parametrize(
        "malicious_filter",
        [
            'PROJ") OR 1=1 --',
            "PROJ\\",
            'PROJ\\"injection',
        ],
        ids=[
            "double-quote-injection",
            "backslash-injection",
            "backslash-and-quote-injection",
        ],
    )
    @pytest.mark.parametrize("is_cloud", [True, False])
    def test_search_issues_projects_filter_handles_special_chars(
        self,
        search_mixin: SearchMixin,
        mock_issues_response: dict,
        malicious_filter: str,
        is_cloud: bool,
    ):
        """Regression: projects filter with special chars must not cause errors.

        PR #949 added inline escaping to prevent JQL injection through the
        projects_filter parameter. This test verifies that malicious inputs
        containing backslashes and double-quotes are handled without errors
        and produce a JQL string with a project clause.
        """
        search_mixin.config.is_cloud = is_cloud
        search_mixin.config.projects_filter = None
        search_mixin.config.url = "https://test.example.com"

        search_mixin.jira.post = MagicMock(return_value=mock_issues_response)
        search_mixin.jira.jql = MagicMock(return_value=mock_issues_response)

        def get_jql_from_call() -> str:
            if is_cloud:
                return search_mixin.jira.post.call_args[1]["json"]["jql"]
            else:
                return search_mixin.jira.jql.call_args[0][0]

        # Should not raise any exceptions
        search_mixin.search_issues("status = Open", projects_filter=malicious_filter)
        jql = get_jql_from_call()

        # The JQL should contain a project clause (escaping was applied)
        assert "project" in jql.lower()
        # The original query should still be present
        assert "status = Open" in jql

    def test_search_issues_cloud_with_page_token(
        self,
        search_mixin: SearchMixin,
        mock_issues_response,
    ):
        """Test that page_token is used as the initial nextPageToken on Cloud."""
        search_mixin.config.is_cloud = True
        search_mixin.config.projects_filter = None
        search_mixin.config.url = "https://test.example.com"

        # Return issues without nextPageToken (single page)
        search_mixin.jira.post = MagicMock(return_value=mock_issues_response)

        result = search_mixin.search_issues(
            "project = TEST", limit=10, page_token="initial_token_abc"
        )

        # Verify v3 API was called with the page token
        assert isinstance(result, JiraSearchResult)
        call_args = search_mixin.jira.post.call_args
        request_body = call_args[1]["json"]
        assert request_body["nextPageToken"] == "initial_token_abc"

    def test_search_issues_cloud_exposes_remaining_token(
        self,
        search_mixin: SearchMixin,
    ):
        """Test that remaining nextPageToken is exposed in the result on Cloud."""
        search_mixin.config.is_cloud = True
        search_mixin.config.projects_filter = None
        search_mixin.config.url = "https://test.example.com"

        # First response returns issues + a nextPageToken.
        # The loop should stop because we reach the limit (2 issues >= limit of 2).
        response_page = {
            "issues": [
                {
                    "id": "10001",
                    "key": "TEST-1",
                    "fields": {"summary": "Issue 1", "status": {"name": "Open"}},
                },
                {
                    "id": "10002",
                    "key": "TEST-2",
                    "fields": {"summary": "Issue 2", "status": {"name": "Open"}},
                },
            ],
            "nextPageToken": "remaining_token_xyz",
        }
        search_mixin.jira.post = MagicMock(return_value=response_page)

        result = search_mixin.search_issues("project = TEST", limit=2)

        assert isinstance(result, JiraSearchResult)
        assert result.next_page_token == "remaining_token_xyz"
        assert len(result.issues) == 2

    def test_search_issues_cloud_preserves_names_map(
        self,
        search_mixin: SearchMixin,
    ):
        """Cloud v3 search keeps field display names for custom fields."""
        search_mixin.config.is_cloud = True
        search_mixin.config.projects_filter = None
        search_mixin.config.url = "https://test.example.com"

        response_page = {
            "issues": [
                {
                    "id": "10001",
                    "key": "TEST-1",
                    "fields": {
                        "summary": "Issue 1",
                        "customfield_10001": 13,
                    },
                },
            ],
            "names": {"customfield_10001": "Story Points"},
        }
        search_mixin.jira.post = MagicMock(return_value=response_page)

        result = search_mixin.search_issues(
            "key = TEST-1",
            fields="*all",
            limit=1,
            expand="names",
        )

        assert isinstance(result, JiraSearchResult)
        assert result.issues[0].custom_fields["customfield_10001"]["name"] == (
            "Story Points"
        )
        display_result = result.to_display_name_dict()
        issue = display_result["issues"][0]
        assert issue["Story Points"]["value"] == 13
        assert "customfield_10001" not in issue

    def test_search_issues_cloud_no_remaining_token(
        self,
        search_mixin: SearchMixin,
    ):
        """Test that next_page_token is None when no more pages on Cloud."""
        search_mixin.config.is_cloud = True
        search_mixin.config.projects_filter = None
        search_mixin.config.url = "https://test.example.com"

        # Response without nextPageToken → end of results
        response_page = {
            "issues": [
                {
                    "id": "10001",
                    "key": "TEST-1",
                    "fields": {"summary": "Issue 1", "status": {"name": "Open"}},
                },
            ],
        }
        search_mixin.jira.post = MagicMock(return_value=response_page)

        result = search_mixin.search_issues("project = TEST", limit=10)

        assert isinstance(result, JiraSearchResult)
        assert result.next_page_token is None

    def test_search_issues_cloud_multipage_maxresults_alignment(
        self,
        search_mixin: SearchMixin,
    ):
        """Test that maxResults shrinks on subsequent pages to avoid over-fetching.

        With limit=150 and API max of 100, the second request should ask for
        only 50 (150-100) so the returned nextPageToken aligns with the last
        issue actually returned to the caller.
        """
        search_mixin.config.is_cloud = True
        search_mixin.config.projects_filter = None
        search_mixin.config.url = "https://test.example.com"

        def make_issues(start: int, count: int) -> list[dict[str, Any]]:
            return [
                {
                    "id": str(start + i),
                    "key": f"TEST-{start + i}",
                    "fields": {
                        "summary": f"Issue {start + i}",
                        "status": {"name": "Open"},
                    },
                }
                for i in range(count)
            ]

        page1 = {"issues": make_issues(1, 100), "nextPageToken": "token_page2"}
        page2 = {"issues": make_issues(101, 50), "nextPageToken": "token_page3"}

        # Capture maxResults at call time since request_body dict is mutated
        captured_max_results: list[int] = []

        def capture_post(*args: Any, **kwargs: Any) -> dict[str, Any]:
            captured_max_results.append(kwargs["json"]["maxResults"])
            return [page1, page2][len(captured_max_results) - 1]

        search_mixin.jira.post = MagicMock(side_effect=capture_post)

        result = search_mixin.search_issues("project = TEST", limit=150)

        assert len(result.issues) == 150
        assert result.next_page_token == "token_page3"

        # Verify maxResults per request: first=100, second=50
        assert captured_max_results == [100, 50]

    def test_search_issues_server_ignores_page_token(
        self,
        search_mixin: SearchMixin,
        mock_issues_response,
    ):
        """Test that page_token is ignored on Server/DC."""
        search_mixin.config.is_cloud = False
        search_mixin.config.projects_filter = None
        search_mixin.config.url = "https://test.example.com"

        search_mixin.jira.jql = MagicMock(return_value=mock_issues_response)

        result = search_mixin.search_issues(
            "project = TEST", limit=10, page_token="should_be_ignored"
        )

        # Should use jql (v2 API), not post (v3 API)
        assert isinstance(result, JiraSearchResult)
        search_mixin.jira.jql.assert_called_once_with(
            "project = TEST", fields=ANY, start=0, limit=10, expand=None
        )
        # The result should not have a next_page_token from Server/DC
        assert result.next_page_token is None


class TestSearchFilterAndInjectionRegression:
    """Regression — project/space filter bypass (GHSA-w66g, GHSA-rqwg) and JQL
    injection (GHSA-6rrj) for Jira search.

    Filter bypass: ``search_issues`` applies ``config.projects_filter``, but
    ``get_board_issues`` never did — board issues escaped the project allowlist.
    JQL injection: ``get_sprint_issues`` interpolated ``sprint_id`` straight into
    JQL (``f"sprint = {sprint_id}"``), so a non-numeric value injected JQL.

    Assertions follow the weakest fix-agnostic invariant: the filter tests assert
    the project key appears *somewhere* in the outgoing JQL (not an exact string);
    the injection test asserts a non-numeric sprint_id is rejected (numeric-only
    contract), with ``search_issues`` mocked so the only thing that can reject it
    is sprint_id validation.
    """

    @pytest.fixture
    def search_mixin(self, jira_fetcher: JiraFetcher) -> SearchMixin:
        """SearchMixin with a mocked Jira client and config (Server/DC default)."""
        mixin = jira_fetcher
        mixin._clean_text = MagicMock(side_effect=lambda text: text if text else "")
        mixin.config = MagicMock()
        mixin.config.is_cloud = False
        mixin.config.projects_filter = None
        mixin.config.url = "https://example.atlassian.net"
        return mixin

    @pytest.mark.security_regression
    def test_get_board_issues_applies_projects_filter(
        self,
        search_mixin: SearchMixin,
        mock_issues_response: dict,
    ) -> None:
        """Board issues must be restricted to the configured projects_filter."""
        search_mixin.config.projects_filter = "SECPROJ"
        search_mixin.jira.get_issues_for_board.return_value = mock_issues_response

        search_mixin.get_board_issues("123", jql="status = Open")

        sent_jql = search_mixin.jira.get_issues_for_board.call_args.kwargs.get(
            "jql", ""
        )
        assert "SECPROJ" in sent_jql, (
            "board issues must be constrained to the configured projects_filter; "
            f"outgoing JQL was {sent_jql!r}"
        )

    @pytest.fixture
    def mock_issues_response(self) -> dict:
        """Minimal valid Jira board response so from_api_response succeeds."""
        return {
            "issues": [],
            "total": 0,
            "startAt": 0,
            "maxResults": 50,
        }

    @pytest.mark.security_regression
    def test_get_sprint_issues_rejects_non_numeric_sprint_id(
        self,
        search_mixin: SearchMixin,
    ) -> None:
        """A non-numeric sprint_id (injection payload) must be rejected."""
        # search_issues is mocked, so the ONLY thing that can reject the payload is
        # validation of sprint_id itself — pinning fix-7b's numeric-only contract.
        search_mixin.search_issues = MagicMock(return_value=MagicMock())

        with pytest.raises(Exception):
            search_mixin.get_sprint_issues("1 OR project = SECRET")

    @pytest.mark.security_regression
    def test_projects_filter_not_bypassed_by_caller_project_clause(
        self, search_mixin: SearchMixin, mock_issues_response: dict
    ) -> None:
        """A caller-supplied project clause must not escape the config allowlist.

        The old code skipped adding the filter when the query already named a
        project, so `project = EVIL` bypassed JIRA_PROJECTS_FILTER entirely.
        """
        search_mixin.config.projects_filter = "SECPROJ"
        search_mixin.jira.jql.return_value = mock_issues_response

        search_mixin.search_issues("project = EVIL")

        sent_jql = search_mixin.jira.jql.call_args[0][0]
        assert "SECPROJ" in sent_jql, (
            "config projects_filter must be ANDed even when the caller already "
            f"names a project; JQL was {sent_jql!r}"
        )

    @pytest.mark.security_regression
    def test_projects_filter_param_cannot_replace_config_allowlist(
        self, search_mixin: SearchMixin, mock_issues_response: dict
    ) -> None:
        """The projects_filter tool arg may narrow, not replace, the config allowlist.

        Previously ``projects_filter or config.projects_filter`` let a caller pass
        projects_filter="SECRET" to drop the operator's allowlist entirely.
        """
        search_mixin.config.projects_filter = "SECPROJ"
        search_mixin.jira.jql.return_value = mock_issues_response

        search_mixin.search_issues("text ~ 'x'", projects_filter="SECRET")

        sent_jql = search_mixin.jira.jql.call_args[0][0]
        assert "SECPROJ" in sent_jql, (
            "config allowlist must still be applied even when a projects_filter arg "
            f"is supplied; JQL was {sent_jql!r}"
        )


class TestSearchIssuesIncludeTotal:
    """Tests for the opt-in approximate total on Jira Cloud."""

    @pytest.fixture
    def cloud_search(self, jira_fetcher: JiraFetcher) -> SearchMixin:
        """A Cloud SearchMixin whose search and count calls are routed by path."""
        mixin = jira_fetcher
        mixin.config = MagicMock()
        mixin.config.is_cloud = True
        mixin.config.projects_filter = None
        mixin.config.url = "https://example.atlassian.net"
        return mixin

    @staticmethod
    def _search_page() -> dict[str, Any]:
        return {
            "issues": [
                {
                    "id": "10001",
                    "key": "TEST-1",
                    "fields": {"summary": "Issue 1", "status": {"name": "Open"}},
                }
            ],
        }

    def _route_posts(self, mixin: SearchMixin, count_result: Any) -> MagicMock:
        """Route search/jql to one page and approximate-count to count_result."""

        def post(path: str, **kwargs: Any) -> Any:
            if path == "rest/api/3/search/approximate-count":
                if isinstance(count_result, Exception):
                    raise count_result
                return count_result
            return self._search_page()

        mixin.jira.post = MagicMock(side_effect=post)
        return mixin.jira.post

    @staticmethod
    def _http_error(status: int) -> requests.HTTPError:
        response = requests.Response()
        response.status_code = status
        return requests.HTTPError(f"{status} Client Error", response=response)

    def _count_calls(self, post: MagicMock) -> list[Any]:
        return [
            c
            for c in post.call_args_list
            if c.args[0] == "rest/api/3/search/approximate-count"
        ]

    def test_default_does_not_request_count(self, cloud_search: SearchMixin):
        """Without include_total the extra request is never made."""
        post = self._route_posts(cloud_search, {"count": 153})

        result = cloud_search.search_issues("project = TEST", limit=5)

        assert self._count_calls(post) == []
        assert result.total == -1
        simplified = result.to_simplified_dict()
        assert "total_is_approximate" not in simplified
        assert "total_error" not in simplified

    def test_include_total_fills_total(self, cloud_search: SearchMixin):
        """The approximate count becomes the total and is marked approximate."""
        post = self._route_posts(cloud_search, {"count": 153})

        result = cloud_search.search_issues(
            "project = TEST", limit=5, include_total=True
        )

        count_calls = self._count_calls(post)
        assert len(count_calls) == 1
        assert count_calls[0].kwargs["json"] == {"jql": "project = TEST"}
        assert result.total == 153
        assert result.total_is_approximate is True
        assert result.total_error is None
        simplified = result.to_simplified_dict()
        assert simplified["total"] == 153
        assert simplified["total_is_approximate"] is True
        assert "total_error" not in simplified
        assert result.to_display_name_dict()["total_is_approximate"] is True

    def test_include_total_counts_zero(self, cloud_search: SearchMixin):
        """A count of zero is a valid total, not a failure."""
        self._route_posts(cloud_search, {"count": 0})

        result = cloud_search.search_issues(
            "project = TEST", limit=5, include_total=True
        )

        assert result.total == 0
        assert result.total_is_approximate is True
        assert result.total_error is None

    def test_include_total_uses_projects_filter_jql(self, cloud_search: SearchMixin):
        """The count uses the same allowlisted JQL as the search."""
        cloud_search.config.projects_filter = "ALLOWED"
        post = self._route_posts(cloud_search, {"count": 3})

        cloud_search.search_issues("status = Open", limit=5, include_total=True)

        search_jql = next(
            c.kwargs["json"]["jql"]
            for c in post.call_args_list
            if c.args[0] == "rest/api/3/search/jql"
        )
        count_jql = self._count_calls(post)[0].kwargs["json"]["jql"]
        assert count_jql == search_jql
        assert "ALLOWED" in count_jql

    def test_include_total_bad_request_keeps_search(self, cloud_search: SearchMixin):
        """A 400 from the count (e.g. unbounded JQL) does not fail the search."""
        self._route_posts(cloud_search, self._http_error(400))

        result = cloud_search.search_issues(
            "order by created", limit=5, include_total=True
        )

        assert len(result.issues) == 1
        assert result.total == -1
        assert result.total_is_approximate is False
        assert result.total_error is not None
        assert "HTTP 400" in result.total_error
        simplified = result.to_simplified_dict()
        assert simplified["total_error"] == result.total_error
        assert "total_is_approximate" not in simplified

    @pytest.mark.parametrize(
        ("count_result", "expected"),
        [
            (requests.ConnectionError("boom"), "request failed"),
            (requests.HTTPError("no response"), "request failed"),
            ({"unexpected": True}, "unexpected response"),
            ({"count": "153"}, "unexpected response"),
            ({"count": True}, "unexpected response"),
            ({"count": -5}, "unexpected response"),
            (None, "unexpected response"),
        ],
    )
    def test_include_total_other_failures(
        self, cloud_search: SearchMixin, count_result: Any, expected: str
    ):
        """Network errors and malformed responses fall back to -1."""
        self._route_posts(cloud_search, count_result)

        result = cloud_search.search_issues(
            "project = TEST", limit=5, include_total=True
        )

        assert len(result.issues) == 1
        assert result.total == -1
        assert result.total_is_approximate is False
        assert result.total_error is not None
        assert expected in result.total_error

    def test_include_total_server_status_error(self, cloud_search: SearchMixin):
        """Non-400 HTTP errors report their status."""
        self._route_posts(cloud_search, self._http_error(503))

        result = cloud_search.search_issues(
            "project = TEST", limit=5, include_total=True
        )

        assert result.total == -1
        assert result.total_error == "Approximate count unavailable (HTTP 503)"

    def test_include_total_ignored_on_server(self, cloud_search: SearchMixin):
        """Server/DC keeps its exact total and makes no extra request."""
        cloud_search.config.is_cloud = False
        cloud_search.jira.post = MagicMock()
        cloud_search.jira.jql = MagicMock(
            return_value={**self._search_page(), "total": 42, "startAt": 0}
        )

        result = cloud_search.search_issues(
            "project = TEST", limit=5, include_total=True
        )

        cloud_search.jira.post.assert_not_called()
        assert result.total == 42
        assert result.total_is_approximate is False
        assert result.total_error is None
