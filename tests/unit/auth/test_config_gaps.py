"""Jira and Confluence should recognize the same authentication modes."""

from typing import Any

import pytest

from src.mcp_atlassian.confluence import ConfluenceConfig
from src.mcp_atlassian.jira import JiraConfig
from src.mcp_atlassian.utils.oauth import BYOAccessTokenOAuthConfig, OAuthConfig

CLOUD = "https://team.atlassian.net"
DC = "https://team.example.org"
CALLBACK = "https://client.example.org/callback"

pytestmark = pytest.mark.parametrize("service", [JiraConfig, ConfluenceConfig])


@pytest.mark.parametrize(
    ("oauth", "configured"),
    [
        (None, False),
        (OAuthConfig("", "", "", ""), True),
        (OAuthConfig("app", "secret", CALLBACK, "read", cloud_id="site"), True),
        (OAuthConfig("app", "secret", CALLBACK, "read"), False),
        (OAuthConfig("app", "", CALLBACK, "read", cloud_id="site"), False),
        (OAuthConfig("app", "secret", "", "read", cloud_id="site"), False),
        (OAuthConfig("app", "secret", CALLBACK, "", cloud_id="site"), False),
        (OAuthConfig("app", "secret", CALLBACK, "read", base_url=DC), True),
        (OAuthConfig("app", "", CALLBACK, "read", base_url=DC), False),
        (BYOAccessTokenOAuthConfig("token", base_url=DC), True),
        (BYOAccessTokenOAuthConfig("token", cloud_id="site"), True),
        (BYOAccessTokenOAuthConfig("token"), False),
        (BYOAccessTokenOAuthConfig("", cloud_id="site"), False),
    ],
)
def test_oauth_requirements(
    service: type[JiraConfig] | type[ConfluenceConfig],
    oauth: OAuthConfig | BYOAccessTokenOAuthConfig | None,
    *,
    configured: bool,
) -> None:
    url = DC if oauth and oauth.base_url else CLOUD
    config = service(url=url, auth_type="oauth", oauth_config=oauth)
    assert config.is_auth_configured() is configured
    assert config.is_cloud is (url == CLOUD)


@pytest.mark.parametrize(
    ("auth_type", "options", "configured"),
    [
        ("cert", {}, False),
        ("cert", {"client_cert": "client.pem"}, True),
        ("pat", {}, False),
        ("basic", {"username": "test"}, False),
        ("external", {}, True),
        ("unknown", {}, False),
    ],
)
def test_other_auth_modes(
    service: type[JiraConfig] | type[ConfluenceConfig],
    auth_type: Any,
    options: dict[str, Any],
    *,
    configured: bool,
) -> None:
    config = service(url=DC, auth_type=auth_type, **options)
    assert config.is_auth_configured() is configured
