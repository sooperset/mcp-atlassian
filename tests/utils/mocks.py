"""Reusable mock utilities and fixtures for MCP Atlassian tests."""

import os
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, Mock, patch

from .factories import AuthConfigFactory, ConfluencePageFactory, JiraIssueFactory


def setup_api3_passthrough_mocks(mixin: Any) -> None:
    """Set up _post_api3/_put_api3 passthrough mocks on a Jira mixin.

    Cloud ADF paths delegate to _post_api3/_put_api3. This helper routes
    those calls back to jira.create_issue / jira.update_issue so existing
    mocks continue to work.

    Args:
        mixin: A JiraFetcher or mixin instance with a ``jira`` attribute.
    """

    def _mock_post_api3(resource: str, data: dict) -> dict:
        if resource == "issue":
            return mixin.jira.create_issue(fields=data.get("fields", data))
        if resource == "issue/bulk":
            return mixin.jira.create_issues(data["issueUpdates"])
        return mixin.jira.post(resource, data=data)

    def _mock_put_api3(resource: str, data: dict) -> dict:
        if resource.startswith("issue/"):
            return mixin.jira.update_issue(
                issue_key=resource.split("/")[1], update=data
            )
        return mixin.jira.put(resource, data=data)

    mixin._post_api3 = Mock(side_effect=_mock_post_api3)
    mixin._put_api3 = Mock(side_effect=_mock_put_api3)


class MockEnvironment:
    """Utility for mocking environment variables."""

    @staticmethod
    @contextmanager
    def oauth_env():
        """Context manager for OAuth environment variables."""
        oauth_vars = AuthConfigFactory.create_oauth_config()
        env_vars = {
            "ATLASSIAN_OAUTH_CLIENT_ID": oauth_vars["client_id"],
            "ATLASSIAN_OAUTH_CLIENT_SECRET": oauth_vars["client_secret"],
            "ATLASSIAN_OAUTH_REDIRECT_URI": oauth_vars["redirect_uri"],
            "ATLASSIAN_OAUTH_SCOPE": oauth_vars["scope"],
            "ATLASSIAN_OAUTH_CLOUD_ID": oauth_vars["cloud_id"],
        }
        with patch.dict(os.environ, env_vars, clear=False):
            yield env_vars

    @staticmethod
    @contextmanager
    def basic_auth_env():
        """Context manager for basic auth environment variables."""
        auth_config = AuthConfigFactory.create_basic_auth_config()
        env_vars = {
            "JIRA_URL": auth_config["url"],
            "JIRA_USERNAME": auth_config["username"],
            "JIRA_API_TOKEN": auth_config["api_token"],
            "CONFLUENCE_URL": f"{auth_config['url']}/wiki",
            "CONFLUENCE_USERNAME": auth_config["username"],
            "CONFLUENCE_API_TOKEN": auth_config["api_token"],
        }
        with patch.dict(os.environ, env_vars, clear=False):
            yield env_vars

    @staticmethod
    @contextmanager
    def clean_env():
        """Context manager with no authentication environment variables."""
        auth_vars = [
            "JIRA_URL",
            "JIRA_USERNAME",
            "JIRA_API_TOKEN",
            "JIRA_API_TOKEN_COMMAND",
            "JIRA_PERSONAL_TOKEN",
            "JIRA_PERSONAL_TOKEN_COMMAND",
            "JIRA_CLIENT_CERT",
            "JIRA_CLIENT_KEY",
            "JIRA_CLIENT_KEY_PASSWORD",
            "CONFLUENCE_URL",
            "CONFLUENCE_USERNAME",
            "CONFLUENCE_API_TOKEN",
            "CONFLUENCE_API_TOKEN_COMMAND",
            "CONFLUENCE_PERSONAL_TOKEN",
            "CONFLUENCE_PERSONAL_TOKEN_COMMAND",
            "CONFLUENCE_CLIENT_CERT",
            "CONFLUENCE_CLIENT_KEY",
            "CONFLUENCE_CLIENT_KEY_PASSWORD",
            "CREDENTIAL_COMMAND_TIMEOUT",
            "ATLASSIAN_OAUTH_CLIENT_ID",
            "ATLASSIAN_OAUTH_CLIENT_SECRET",
            "ATLASSIAN_OAUTH_REDIRECT_URI",
            "ATLASSIAN_OAUTH_SCOPE",
            "ATLASSIAN_OAUTH_CLOUD_ID",
            "ATLASSIAN_OAUTH_ENABLE",
            "ATLASSIAN_CLOUD_ID",
            "JIRA_CLOUD_ID",
            "CONFLUENCE_CLOUD_ID",
        ]

        # Remove auth vars from environment
        with patch.dict(os.environ, {}, clear=False) as env_dict:
            for var in auth_vars:
                env_dict.pop(var, None)
            yield env_dict


class MockAtlassianClient:
    """Factory for creating mock Atlassian clients."""

    @staticmethod
    def create_jira_client(**response_overrides):
        """Create a mock Jira client with common responses."""
        client = MagicMock()

        # Default responses
        default_responses = {
            "issue": JiraIssueFactory.create(),
            "search_issues": {
                "issues": [
                    JiraIssueFactory.create("TEST-1"),
                    JiraIssueFactory.create("TEST-2"),
                ],
                "total": 2,
            },
            "projects": [{"key": "TEST", "name": "Test Project"}],
            "fields": [{"id": "summary", "name": "Summary"}],
        }

        # Merge with overrides
        responses = {**default_responses, **response_overrides}

        # Set up mock methods
        client.issue.return_value = responses["issue"]
        client.search_issues.return_value = responses["search_issues"]
        client.projects.return_value = responses["projects"]
        client.fields.return_value = responses["fields"]

        return client

    @staticmethod
    def create_confluence_client(**response_overrides):
        """Create a mock Confluence client with common responses."""
        client = MagicMock()

        # Default responses
        default_responses = {
            "get_page_by_id": ConfluencePageFactory.create(),
            "get_all_pages_from_space": {
                "results": [
                    ConfluencePageFactory.create("123"),
                    ConfluencePageFactory.create("456"),
                ]
            },
            "get_all_spaces": {"results": [{"key": "TEST", "name": "Test Space"}]},
        }

        # Merge with overrides
        responses = {**default_responses, **response_overrides}

        # Set up mock methods
        client.get_page_by_id.return_value = responses["get_page_by_id"]
        client.get_all_pages_from_space.return_value = responses[
            "get_all_pages_from_space"
        ]
        client.get_all_spaces.return_value = responses["get_all_spaces"]

        return client


class MockOAuthServer:
    """Utility for mocking OAuth server interactions."""

    @staticmethod
    @contextmanager
    def mock_oauth_flow():
        """Context manager for mocking complete OAuth flow."""
        with (
            patch("http.server.HTTPServer") as mock_server,
            patch("webbrowser.open") as mock_browser,
            patch("secrets.token_urlsafe") as mock_token,
        ):
            # Configure mocks
            mock_token.return_value = "test-state-token"
            mock_server_instance = MagicMock()
            mock_server.return_value = mock_server_instance

            yield {
                "server": mock_server,
                "server_instance": mock_server_instance,
                "browser": mock_browser,
                "token": mock_token,
            }


class MockFastMCP:
    """Utility for mocking FastMCP components."""

    @staticmethod
    def create_request(state_data: dict[str, Any] | None = None):
        """Create a mock FastMCP request."""
        request = MagicMock()
        request.state = MagicMock()

        if state_data:
            for key, value in state_data.items():
                setattr(request.state, key, value)

        return request

    @staticmethod
    def create_context():
        """Create a mock FastMCP context."""
        return MagicMock()


class MockPreprocessor:
    """Utility for mocking content preprocessors."""

    @staticmethod
    def create_html_to_markdown():
        """Create a mock HTML to Markdown preprocessor."""
        preprocessor = MagicMock()
        preprocessor.process.return_value = "# Markdown Content"
        return preprocessor

    @staticmethod
    def create_markdown_to_html():
        """Create a mock Markdown to HTML preprocessor."""
        preprocessor = MagicMock()
        preprocessor.process.return_value = "<h1>HTML Content</h1>"
        return preprocessor


class MockConfluenceClient:
    """Mock Confluence client for testing user lookups.

    Provides both Cloud (account ID) and Server/DC (username) user
    detail methods so tests can exercise either code path.
    """

    def get_user_details_by_accountid(self, account_id: str) -> dict[str, str]:
        """Mock user details by account ID (Cloud)."""
        return {
            "displayName": f"Test User {account_id}",
            "accountType": "atlassian",
            "accountStatus": "active",
        }

    def get_user_details_by_username(self, username: str) -> dict[str, str]:
        """Mock user details by username (Server/DC)."""
        return {
            "displayName": f"Test User {username}",
            "accountType": "atlassian",
            "accountStatus": "active",
        }

    def get_user_details_by_userkey(self, userkey: str) -> dict[str, str]:
        """Mock user details by userkey (Server/DC)."""
        return {
            "displayName": f"Test User {userkey}",
            "accountType": "atlassian",
            "accountStatus": "active",
        }
