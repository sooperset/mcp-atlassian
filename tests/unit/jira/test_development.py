"""Tests for Jira development information operations."""

from typing import Any
from unittest.mock import MagicMock, Mock

import pytest
from requests import Response
from requests.exceptions import HTTPError

from mcp_atlassian.jira.development import DevelopmentMixin


class TestDevelopmentMixin:
    @pytest.fixture
    def development_mixin(self, mock_config, mock_atlassian_jira):
        mixin = DevelopmentMixin(config=mock_config)
        mixin.jira = mock_atlassian_jira
        return mixin

    @pytest.fixture
    def mock_dev_status_response(self):
        """Mock response from dev-status API with PRs."""
        return {
            "detail": [
                {
                    "_instance": {
                        "name": "Bitbucket Server",
                        "baseUrl": "https://stash.example.com",
                    },
                    "pullRequests": [
                        {
                            "id": "123",
                            "name": "[TEST-123] Fix bug in login",
                            "status": "MERGED",
                            "url": "https://stash.example.com/projects/PROJ/repos/app/pull-requests/123",
                            "source": {
                                "branch": "bugfix/TEST-123-login-fix",
                                "repository": {
                                    "name": "app",
                                    "url": "https://stash.example.com/projects/PROJ/repos/app",
                                },
                            },
                            "destination": {"branch": "develop"},
                            "author": {"name": "John Doe"},
                            "reviewers": [{"name": "Jane Smith"}],
                            "lastUpdate": "2024-01-15T10:30:00.000Z",
                        }
                    ],
                    "branches": [
                        {
                            "name": "bugfix/TEST-123-login-fix",
                            "url": "https://stash.example.com/projects/PROJ/repos/app/browse?at=bugfix/TEST-123-login-fix",
                            "createPullRequestUrl": "https://stash.example.com/projects/PROJ/repos/app/pull-requests?create&sourceBranch=bugfix/TEST-123-login-fix",
                        }
                    ],
                    "repositories": [],
                }
            ]
        }

    @pytest.fixture
    def mock_dev_status_with_commits(self):
        """Mock response with commits in repositories."""
        return {
            "detail": [
                {
                    "_instance": {
                        "name": "Bitbucket Server",
                        "baseUrl": "https://stash.example.com",
                    },
                    "pullRequests": [],
                    "branches": [],
                    "repositories": [
                        {
                            "name": "app",
                            "url": "https://stash.example.com/projects/PROJ/repos/app",
                            "avatar": "https://stash.example.com/avatar.png",
                            "commits": [
                                {
                                    "id": "abc123def456",
                                    "displayId": "abc123d",
                                    "message": "TEST-123: Fix login bug",
                                    "author": {"name": "John Doe"},
                                    "authorTimestamp": "2024-01-15T09:00:00.000Z",
                                    "url": "https://stash.example.com/projects/PROJ/repos/app/commits/abc123def456",
                                }
                            ],
                        }
                    ],
                }
            ]
        }

    @pytest.mark.parametrize(
        ("label", "kind", "expected_types"),
        [
            ("GitHub", None, ["pullrequest", "branch", "repository"]),
            ("github", "pullrequest", ["pullrequest"]),
            ("CLOUD-GH", "pullrequest", ["pullrequest"]),
        ],
    )
    def test_explicit_connector_uses_registered_key(
        self,
        development_mixin: DevelopmentMixin,
        label: str,
        kind: str | None,
        expected_types: list[str],
    ) -> None:
        """A display name can refer to an app with a different wire key."""
        api = development_mixin.jira
        api.get_issue.return_value = {"id": "70"}
        apps = {
            "cloud-gh": {"count": 1, "name": "GitHub"},
            "other": {"count": 7, "name": "GitLab"},
        }
        summary = Mock(status_code=200)
        summary.json.return_value = {
            "summary": {"pullrequest": {"byInstanceType": apps}}
        }
        found = Mock(status_code=200)
        found.json.return_value = {"detail": [{"pullRequests": [{"id": "67"}]}]}
        empty = Mock(status_code=200)
        empty.json.return_value = {"detail": []}
        api._session.get.side_effect = [summary, found, empty, empty]

        result = development_mixin.get_issue_development_info("DEV-8", label, kind)

        first, *details = api._session.get.call_args_list
        assert first.args[0].endswith("/summary")
        assert [call.kwargs["params"] for call in details] == [
            {"issueId": "70", "applicationType": "cloud-gh", "dataType": value}
            for value in expected_types
        ]
        assert [pr["id"] for pr in result["pullRequests"]] == ["67"]

    def test_discovery_limits_explicit_lookup_to_matching_connectors(
        self, development_mixin: DevelopmentMixin
    ) -> None:
        """Match all active instances and preserve an unknown key verbatim."""
        apps = {
            "one": {"name": "GitHub", "count": 2},
            "two": {"name": "GitHub", "count": 0},
            "three": {"name": "GitHub", "count": 8},
        }
        response = development_mixin.jira._session.get.return_value
        response.json.return_value = {
            "summary": {
                "branch": {"byInstanceType": apps},
                "pullrequest": {"byInstanceType": {"one": {"count": 1}}},
            }
        }
        discover = development_mixin._discover_application_types
        assert discover("DEV-8", "70", requested="GitHub") == ["one", "three"]
        assert discover("DEV-8", "70", "pullrequest", requested="GitHub") == ["one"]
        assert discover("DEV-8", "70", requested="Private") == ["Private"]
        response.status_code = 404
        assert discover("DEV-8", "70", requested="Private") == ["Private"]

    def test_get_issue_development_info_success(
        self, development_mixin, mock_dev_status_response
    ):
        """Test successful retrieval of development info."""
        # Mock get_issue to return issue with ID
        development_mixin.jira.get_issue.return_value = {
            "id": "12345",
            "key": "TEST-123",
        }

        # Mock the session.get call
        mock_response = MagicMock()
        mock_response.json.return_value = mock_dev_status_response
        mock_response.raise_for_status = MagicMock()
        development_mixin.jira._session.get.return_value = mock_response

        result = development_mixin.get_issue_development_info(
            "TEST-123", application_type="stash", data_type="pullrequest"
        )

        assert result["issue_key"] == "TEST-123"
        assert len(result["pullRequests"]) == 1
        assert result["pullRequests"][0]["name"] == "[TEST-123] Fix bug in login"
        assert result["pullRequests"][0]["status"] == "MERGED"
        assert result["pullRequests"][0]["author"] == "John Doe"
        assert len(result["branches"]) == 1
        assert result["branches"][0]["name"] == "bugfix/TEST-123-login-fix"

    def test_get_issue_development_info_with_commits(
        self, development_mixin, mock_dev_status_with_commits
    ):
        """Test retrieval of development info with commits."""
        development_mixin.jira.get_issue.return_value = {
            "id": "12345",
            "key": "TEST-123",
        }

        mock_response = MagicMock()
        mock_response.json.return_value = mock_dev_status_with_commits
        mock_response.raise_for_status = MagicMock()
        development_mixin.jira._session.get.return_value = mock_response

        result = development_mixin.get_issue_development_info(
            "TEST-123", application_type="stash", data_type="repository"
        )

        assert result["issue_key"] == "TEST-123"
        assert len(result["commits"]) == 1
        assert result["commits"][0]["message"] == "TEST-123: Fix login bug"
        assert result["commits"][0]["author"] == "John Doe"
        assert len(result["repositories"]) == 1
        assert result["repositories"][0]["name"] == "app"

    def test_get_issue_development_info_empty_response(self, development_mixin):
        """Test handling of empty development info response."""
        development_mixin.jira.get_issue.return_value = {
            "id": "12345",
            "key": "TEST-123",
        }

        mock_response = MagicMock()
        mock_response.json.return_value = {"detail": []}
        mock_response.raise_for_status = MagicMock()
        development_mixin.jira._session.get.return_value = mock_response

        result = development_mixin.get_issue_development_info(
            "TEST-123", application_type="stash", data_type="pullrequest"
        )

        assert result["issue_key"] == "TEST-123"
        assert result["pullRequests"] == []
        assert result["branches"] == []
        assert result["commits"] == []

    def test_get_issue_development_info_issue_not_found(self, development_mixin):
        """Test error when issue is not found."""
        development_mixin.jira.get_issue.return_value = {"key": "TEST-123"}

        with pytest.raises(Exception, match="Could not get issue ID"):
            development_mixin.get_issue_development_info(
                "TEST-123", application_type="stash", data_type="pullrequest"
            )

    def test_get_issue_development_info_api_error(self, development_mixin):
        """Test handling of API errors."""
        development_mixin.jira.get_issue.return_value = {
            "id": "12345",
            "key": "TEST-123",
        }

        mock_response = MagicMock()
        mock_response.raise_for_status.side_effect = HTTPError(
            response=Mock(status_code=500)
        )
        development_mixin.jira._session.get.return_value = mock_response

        with pytest.raises(Exception, match="Error retrieving development info"):
            development_mixin.get_issue_development_info(
                "TEST-123", application_type="stash", data_type="pullrequest"
            )

    def test_get_issue_development_info_auto_discovery(self, development_mixin):
        """Test empty discovery avoids unnecessary detail requests."""
        development_mixin.jira.get_issue.return_value = {
            "id": "12345",
            "key": "TEST-123",
        }

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "summary": {
                "pullrequest": {"byInstanceType": {}},
                "branch": {"byInstanceType": {}},
                "repository": {"byInstanceType": {}},
            }
        }
        mock_response.raise_for_status = MagicMock()
        development_mixin.jira._session.get.return_value = mock_response

        result = development_mixin.get_issue_development_info("TEST-123")

        assert development_mixin.jira._session.get.call_count == 1
        assert result["issue_key"] == "TEST-123"
        assert result["pullRequests"] == []

    def test_get_issue_development_info_uses_discovered_types_and_data_filter(
        self, development_mixin
    ):
        """Test discovery uses custom types, known casing, and the data filter."""
        development_mixin.jira.get_issue.return_value = {
            "id": "12345",
            "key": "TEST-123",
        }

        summary_response = MagicMock(status_code=200)
        summary_response.json.return_value = {
            "summary": {
                "pullrequest": {
                    "byInstanceType": {
                        "github": {"count": 2},
                        "githube": {"count": 1},
                        "unused": {"count": 0},
                    }
                }
            }
        }
        detail_response = MagicMock(status_code=200)
        detail_response.json.return_value = {"detail": []}
        development_mixin.jira._session.get.side_effect = [
            summary_response,
            detail_response,
            detail_response,
        ]

        development_mixin.get_issue_development_info(
            "TEST-123", data_type="pullrequest"
        )

        request_params = [
            call.kwargs["params"]
            for call in development_mixin.jira._session.get.call_args_list
        ]

        assert request_params == [
            {"issueId": "12345"},
            {
                "issueId": "12345",
                "applicationType": "GitHub",
                "dataType": "pullrequest",
            },
            {
                "issueId": "12345",
                "applicationType": "githube",
                "dataType": "pullrequest",
            },
        ]

    @pytest.mark.parametrize(
        "url", ["https://example.atlassian.net", "https://dc.example.com"]
    )
    def test_get_issues_development_info_success(
        self,
        development_mixin: DevelopmentMixin,
        mock_dev_status_response: dict[str, Any],
        url: str,
    ) -> None:
        """Test batch retrieval of development info for multiple issues."""
        development_mixin.config.url = url
        development_mixin.jira.url = url
        development_mixin.jira.get_issue.return_value = {
            "id": "12345",
            "key": "TEST-123",
        }

        mock_response = MagicMock()
        mock_response.json.return_value = mock_dev_status_response
        mock_response.raise_for_status = MagicMock()
        development_mixin.jira._session.get.return_value = mock_response

        results = development_mixin.get_issues_development_info(
            ["TEST-123", "TEST-456"], application_type="stash", data_type="pullrequest"
        )

        assert len(results) == 2
        assert development_mixin.jira._session.get.call_args.args[0] == (
            f"{url}/rest/dev-status/1.0/issue/detail"
        )
        # Each result has its own issue_key from the input list
        assert results[0]["issue_key"] == "TEST-123"
        assert results[1]["issue_key"] == "TEST-456"
        # Both should have PRs from the mock response
        assert len(results[0]["pullRequests"]) == 1
        assert len(results[1]["pullRequests"]) == 1

    def test_get_issues_development_info_partial_failure(self, development_mixin):
        """Test batch retrieval with some failures."""
        # First call succeeds, second fails
        development_mixin.jira.get_issue.side_effect = [
            {"id": "12345", "key": "TEST-123"},
            Exception("Issue not found"),
        ]

        mock_response = MagicMock()
        mock_response.json.return_value = {"detail": []}
        mock_response.raise_for_status = MagicMock()
        development_mixin.jira._session.get.return_value = mock_response

        results = development_mixin.get_issues_development_info(
            ["TEST-123", "TEST-456"], application_type="stash", data_type="pullrequest"
        )

        assert len(results) == 2
        assert results[0]["issue_key"] == "TEST-123"
        assert "error" in results[1]
        assert results[1]["pullRequests"] == []

    def test_get_issue_development_info_plugin_not_found(self, development_mixin):
        """Test 404 response returns descriptive error message without raising."""
        development_mixin.jira.get_issue.return_value = {
            "id": "12345",
            "key": "TEST-123",
        }

        mock_response = MagicMock()
        mock_response.status_code = 404
        development_mixin.jira._session.get.return_value = mock_response

        result = development_mixin.get_issue_development_info(
            "TEST-123", application_type="stash", data_type="pullrequest"
        )

        assert "error" in result
        assert "dev-status plugin" in result["error"]
        assert result["pullRequests"] == []
        assert result["branches"] == []
        assert result["commits"] == []

    def test_get_issue_development_info_access_denied(self, development_mixin):
        """Test 403 response returns descriptive error message without raising."""
        development_mixin.jira.get_issue.return_value = {
            "id": "12345",
            "key": "TEST-123",
        }

        mock_response = MagicMock()
        mock_response.status_code = 403
        development_mixin.jira._session.get.return_value = mock_response

        result = development_mixin.get_issue_development_info(
            "TEST-123", application_type="stash", data_type="pullrequest"
        )

        assert "error" in result
        assert "Access denied" in result["error"]
        assert result["pullRequests"] == []
        assert result["branches"] == []
        assert result["commits"] == []

    def test_get_issue_development_info_unauthorized(self, development_mixin):
        """Test 401 response returns an authentication error without raising."""
        development_mixin.jira.get_issue.return_value = {
            "id": "12345",
            "key": "TEST-123",
        }

        mock_response = MagicMock()
        mock_response.status_code = 401
        mock_response.raise_for_status.side_effect = HTTPError(
            "401 Client Error: Unauthorized"
        )
        development_mixin.jira._session.get.return_value = mock_response

        result = development_mixin.get_issue_development_info(
            "TEST-123", application_type="GitHub", data_type="pullrequest"
        )

        assert "error" in result
        assert "Authentication failed" in result["error"]
        assert result["pullRequests"] == []

    def test_get_issue_development_info_auto_discovery_401(self, development_mixin):
        """Test a 401 during auto-discovery surfaces an error, not empty success."""
        development_mixin.jira.get_issue.return_value = {
            "id": "12345",
            "key": "TEST-123",
        }

        mock_response = MagicMock()
        mock_response.status_code = 401
        mock_response.raise_for_status.side_effect = HTTPError(
            "401 Client Error: Unauthorized"
        )
        development_mixin.jira._session.get.return_value = mock_response

        result = development_mixin.get_issue_development_info("TEST-123")

        assert "error" in result
        assert "Authentication failed" in result["error"]
        assert result["pullRequests"] == []

    def test_get_issue_development_info_all_fetches_fail(self, development_mixin):
        """Test that failing every detail fetch sets an error on the result."""
        development_mixin.jira.get_issue.return_value = {
            "id": "12345",
            "key": "TEST-123",
        }

        summary_response = MagicMock(status_code=200)
        summary_response.json.return_value = {
            "summary": {"pullrequest": {"byInstanceType": {"github": {"count": 1}}}}
        }
        detail_response = MagicMock(status_code=500)
        detail_response.raise_for_status.side_effect = HTTPError(
            "500 Server Error: Internal Server Error"
        )
        development_mixin.jira._session.get.side_effect = [
            summary_response,
            detail_response,
        ]

        result = development_mixin.get_issue_development_info(
            "TEST-123", data_type="pullrequest"
        )

        assert "500 Server Error" in result["error"]
        assert result["pullRequests"] == []

    def test_get_issue_development_info_partial_fetch_failure(
        self, development_mixin, mock_dev_status_response
    ):
        """Test that data is returned without an error when some fetches succeed."""
        development_mixin.jira.get_issue.return_value = {
            "id": "12345",
            "key": "TEST-123",
        }

        summary_response = MagicMock(status_code=200)
        summary_response.json.return_value = {
            "summary": {
                "pullrequest": {
                    "byInstanceType": {"github": {"count": 1}, "stash": {"count": 1}}
                }
            }
        }
        failed_response = MagicMock(status_code=500)
        failed_response.raise_for_status.side_effect = HTTPError("500 Server Error")
        ok_response = MagicMock(status_code=200)
        ok_response.json.return_value = mock_dev_status_response
        development_mixin.jira._session.get.side_effect = [
            summary_response,
            failed_response,
            ok_response,
        ]

        result = development_mixin.get_issue_development_info(
            "TEST-123", data_type="pullrequest"
        )

        assert "error" not in result
        assert len(result["pullRequests"]) == 1

    @pytest.mark.parametrize("connector", [None, "GitHub"])
    def test_development_authentication_error_in_batch(
        self, development_mixin: DevelopmentMixin, connector: str | None
    ) -> None:
        """Both discovery and detail must use the OAuth client's API base."""
        api = development_mixin.jira
        api.url = "https://api.atlassian.com/ex/jira/cloud-id/"
        api.get_issue.return_value = {"id": "41"}
        key = "oAuth-com.github.integration.production"
        apps = {key: {"name": "GitHub", "count": 2}}
        summary = Mock(status_code=200)
        summary.json.return_value = {
            "summary": {"pullrequest": {"byInstanceType": apps}}
        }
        unauthorized = Response()
        unauthorized.status_code = 401
        api._session.get.side_effect = [summary, unauthorized]

        (result,) = development_mixin.get_issues_development_info(
            ["APP-4"], application_type=connector
        )

        assert result["issue_key"] == "APP-4"
        assert "401" in result["error"]
        assert not result["pullRequests"]
        discovery, detail = api._session.get.call_args_list
        assert discovery.args[0] == api.url + "rest/dev-status/1.0/issue/summary"
        assert detail.args[0] == api.url + "rest/dev-status/1.0/issue/detail"
        assert detail.kwargs["params"]["applicationType"] == key

    def test_summary_401_stops_before_fallback(
        self, development_mixin: DevelopmentMixin
    ) -> None:
        api = development_mixin.jira
        api.url = "https://dc.example.org/jira"
        api.get_issue.return_value = {"id": "41"}
        api._session.get.return_value = Mock(status_code=401)

        result = development_mixin.get_issue_development_info("APP-4")

        assert "401" in result["error"]
        assert not result["pullRequests"]
        api._session.get.assert_called_once_with(
            api.url + "/rest/dev-status/1.0/issue/summary", params={"issueId": "41"}
        )

    def test_auth_failure_after_a_detail_exception(
        self, development_mixin: DevelopmentMixin
    ) -> None:
        """A previous request error must not mask a subsequent 401."""
        api = development_mixin.jira
        api.get_issue.return_value = {"id": "41"}
        api._session.get.side_effect = [
            Mock(status_code=404),
            HTTPError("unavailable"),
            Mock(status_code=401),
        ]
        result = development_mixin.get_issue_development_info("APP-4")
        assert "401" in result["error"]
        assert api._session.get.call_count == 3

    @pytest.mark.parametrize("successful_reads", [0, 1])
    def test_all_failed_vs_empty_development_details(
        self, development_mixin: DevelopmentMixin, successful_reads: int
    ) -> None:
        """One successful empty response differs from every request failing."""
        api = development_mixin.jira
        api.get_issue.return_value = {"id": "41"}
        empty = Mock(status_code=200)
        empty.json.return_value = {"detail": []}
        api._session.get.side_effect = [
            Mock(status_code=404),
            *[empty] * successful_reads,
            *[HTTPError("unavailable")] * (4 - successful_reads),
        ]
        result = development_mixin.get_issue_development_info(
            "APP-4", data_type="branch"
        )
        assert ("error" in result) == (successful_reads == 0)

    def test_get_issue_development_info_auto_discovery_404(self, development_mixin):
        """Test a missing summary endpoint falls back to common types."""
        development_mixin.jira.get_issue.return_value = {
            "id": "12345",
            "key": "TEST-123",
        }

        mock_response = MagicMock()
        mock_response.status_code = 404
        development_mixin.jira._session.get.return_value = mock_response

        result = development_mixin.get_issue_development_info("TEST-123")

        assert "error" in result
        assert "dev-status plugin" in result["error"]
        # One summary request, then the first fallback detail request.
        assert development_mixin.jira._session.get.call_count == 2

    def test_discover_application_types_returns_sorted_list(self, development_mixin):
        """Test discovery returns deterministic, case-correct application types."""
        development_mixin.config.url = "https://dc.example.com"
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {
            "summary": {
                "pullrequest": {
                    "byInstanceType": {
                        "githube": {"count": 1},
                        "github": {"count": 2},
                    }
                },
                "branch": {"byInstanceType": {"bitbucket": {"count": 1}}},
                "repository": {"byInstanceType": {}},
            }
        }
        development_mixin.jira._session.get.return_value = mock_response

        result = development_mixin._discover_application_types("TEST-123", "12345")

        assert result == ["GitHub", "bitbucket", "githube"]
        assert isinstance(result, list)

    def test_discover_application_types_limits_summary_to_data_type(
        self, development_mixin
    ):
        """Test a data type filter excludes connectors from other sections."""
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {
            "summary": {
                "pullrequest": {"byInstanceType": {"githube": {"count": 1}}},
                "branch": {"byInstanceType": {"bitbucket": {"count": 1}}},
            }
        }
        development_mixin.jira._session.get.return_value = mock_response

        result = development_mixin._discover_application_types(
            "TEST-123", "12345", "pullrequest"
        )

        assert result == ["githube"]

    @pytest.mark.parametrize("status_code", [403, 404])
    def test_discover_application_types_falls_back_when_unavailable(
        self, development_mixin, status_code
    ):
        """Test unsupported summary endpoints use common connector types."""
        development_mixin.jira._session.get.return_value = MagicMock(
            status_code=status_code
        )

        result = development_mixin._discover_application_types("TEST-123", "12345")

        assert result == ["stash", "bitbucket", "GitHub", "GitLab"]

    def test_discover_application_types_falls_back_on_request_error(
        self, development_mixin
    ):
        """Test request failures use common connector types."""
        mock_response = MagicMock(status_code=500)
        mock_response.raise_for_status.side_effect = HTTPError("server error")
        development_mixin.jira._session.get.return_value = mock_response

        result = development_mixin._discover_application_types("TEST-123", "12345")

        assert result == ["stash", "bitbucket", "GitHub", "GitLab"]

    @pytest.mark.parametrize(
        "response",
        [
            [],
            {"detail": []},
            {"summary": {"pullrequest": []}},
            {"summary": {"pullrequest": {"byInstanceType": []}}},
        ],
    )
    def test_discover_application_types_falls_back_on_malformed_response(
        self, development_mixin, response
    ):
        """Test malformed summary payloads cannot suppress fallback queries."""
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = response
        development_mixin.jira._session.get.return_value = mock_response

        result = development_mixin._discover_application_types(
            "TEST-123", "12345", "pullrequest"
        )

        assert result == ["stash", "bitbucket", "GitHub", "GitLab"]

    def test_parse_development_info_with_reviewers(self, development_mixin):
        """Test parsing of PR reviewers."""
        response = {
            "detail": [
                {
                    "_instance": {"name": "Bitbucket", "baseUrl": "https://bb.com"},
                    "pullRequests": [
                        {
                            "id": "1",
                            "name": "Test PR",
                            "status": "OPEN",
                            "url": "https://bb.com/pr/1",
                            "source": {"branch": "feature", "repository": {}},
                            "destination": {"branch": "main"},
                            "author": {"name": "Author"},
                            "reviewers": [
                                {"name": "Reviewer1"},
                                {"name": "Reviewer2"},
                            ],
                            "lastUpdate": "2024-01-01",
                        }
                    ],
                    "branches": [],
                    "repositories": [],
                }
            ]
        }

        result = development_mixin._parse_development_info(response, "TEST-1")

        assert len(result["pullRequests"]) == 1
        assert result["pullRequests"][0]["reviewers"] == ["Reviewer1", "Reviewer2"]

    def test_parse_development_info_missing_fields(self, development_mixin):
        """Test parsing handles missing optional fields gracefully."""
        response = {
            "detail": [
                {
                    "_instance": {},
                    "pullRequests": [
                        {
                            "id": "1",
                            "name": "Minimal PR",
                            "status": "OPEN",
                            "url": "https://example.com/pr/1",
                        }
                    ],
                    "branches": [],
                    "repositories": [],
                }
            ]
        }

        result = development_mixin._parse_development_info(response, "TEST-1")

        assert len(result["pullRequests"]) == 1
        pr = result["pullRequests"][0]
        assert pr["name"] == "Minimal PR"
        assert pr["source"] == ""
        assert pr["destination"] == ""
        assert pr["author"] == ""
        assert pr["reviewers"] == []

    def testdev_status_get_omits_verify(
        self, development_mixin, mock_dev_status_response
    ):
        """A per-call verify bool would override the session's configured SSL
        verification (SSLIgnoreAdapter or an explicit CA bundle); the session
        default must govern."""
        development_mixin.jira.get_issue.return_value = {
            "id": "12345",
            "key": "TEST-123",
        }
        mock_response = MagicMock()
        mock_response.json.return_value = mock_dev_status_response
        mock_response.raise_for_status = MagicMock()
        development_mixin.jira._session.get.return_value = mock_response

        development_mixin.get_issue_development_info(
            "TEST-123", application_type="stash", data_type="pullrequest"
        )
        # Also drive the summary/discovery call site.
        development_mixin._discover_application_types("TEST-123", "12345")

        assert development_mixin.jira._session.get.call_count >= 2
        for call in development_mixin.jira._session.get.call_args_list:
            assert "verify" not in call.kwargs
