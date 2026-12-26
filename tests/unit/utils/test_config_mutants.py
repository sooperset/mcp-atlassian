"""Boundary cases for service selection, OAuth routing and pagination."""

from unittest.mock import patch

import pytest

from mcp_atlassian.utils.environment import get_available_services
from mcp_atlassian.utils.oauth import (
    TOKEN_EXPIRY_MARGIN,
    BYOAccessTokenOAuthConfig,
    OAuthConfig,
)
from mcp_atlassian.utils.pagination import clamp_limit
from mcp_atlassian.utils.toolsets import should_include_tool_by_toolset
from mcp_atlassian.utils.urls import is_atlassian_cloud_url, resolve_relative_url


def test_smallest_positive_pagination_cap_is_enforced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ATLASSIAN_MAX_PAGINATION_LIMIT", "1")
    assert clamp_limit(2) == 1


def test_a_single_toolset_tag_can_exclude_a_tool() -> None:
    assert not should_include_tool_by_toolset({"toolset:jira_worklog"}, {"jira_fields"})


def test_context_path_keeps_its_final_underscore() -> None:
    assert resolve_relative_url("/teams", "https://wiki.example/org_/") == (
        "https://wiki.example/org_/teams"
    )


def test_loopback_prefix_takes_precedence_over_cloud_suffix() -> None:
    assert not is_atlassian_cloud_url("https://127.0.0.1.jira.com")


def test_cloud_base_url_still_uses_central_oauth_endpoints() -> None:
    config = OAuthConfig(
        "client",
        "secret",
        "https://app.example",
        "read",
        base_url="https://demo.atlassian.net",
    )
    assert config.token_url == "https://auth.atlassian.com/oauth/token"
    assert config.authorize_url == "https://auth.atlassian.com/authorize"


def test_data_center_oauth_preserves_context_path() -> None:
    config = OAuthConfig(
        "client",
        "secret",
        "https://app.example",
        "read",
        base_url="https://jira.example/team_/",
    )
    assert config.token_url == "https://jira.example/team_/rest/oauth2/latest/token"
    assert (
        config.authorize_url
        == "https://jira.example/team_/rest/oauth2/latest/authorize"
    )


def test_expiry_requires_a_token_and_includes_the_refresh_boundary() -> None:
    config = OAuthConfig(
        "client",
        "secret",
        "https://app.example",
        "read",
        expires_at=1000 + TOKEN_EXPIRY_MARGIN + 1,
    )
    with patch("mcp_atlassian.utils.oauth.time.time", return_value=1000):
        assert config.is_token_expired
        config.access_token = "example"
        assert not config.is_token_expired
        config.expires_at = 1000 + TOKEN_EXPIRY_MARGIN
        assert config.is_token_expired


def test_service_specific_oauth_token_overrides_the_shared_one() -> None:
    values = {
        "ATLASSIAN_OAUTH_ACCESS_TOKEN": "shared",
        "JIRA_OAUTH_ACCESS_TOKEN": "local",
    }
    with patch.dict("os.environ", values, clear=True):
        config = BYOAccessTokenOAuthConfig.from_env("https://jira.example", "jira")
    assert config and config.access_token == "local"


@pytest.mark.parametrize("field", ["JIRA_USERNAME", "JIRA_API_TOKEN"])
def test_partial_basic_auth_does_not_enable_server(field: str) -> None:
    with patch.dict(
        "os.environ", {"JIRA_URL": "https://jira.example", field: "test"}, clear=True
    ):
        assert get_available_services()["jira"] is False


def test_external_auth_enables_both_services_without_local_accounts() -> None:
    with patch.dict(
        "os.environ", {"ATLASSIAN_EXTERNAL_AUTH_ENABLE": "true"}, clear=True
    ):
        assert get_available_services() == {"confluence": True, "jira": True}
