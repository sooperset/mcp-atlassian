"""Exercise refresh via the session users actually configure."""

from unittest.mock import patch

import pytest
import requests

from src.mcp_atlassian.utils.oauth import OAuthConfig, configure_oauth_session


@pytest.fixture
def expired_config() -> OAuthConfig:
    return OAuthConfig(
        client_id="test-app",
        client_secret="test-secret",
        redirect_uri="https://client.example.org/oauth",
        scope="read",
        access_token="expired",
        refresh_token="original",
        expires_at=1,
    )


@pytest.mark.parametrize(
    ("base_url", "endpoint"),
    [
        (None, "https://auth.atlassian.com/oauth/token"),
        (
            "https://jira.example.org/jira/",
            "https://jira.example.org/jira/rest/oauth2/latest/token",
        ),
    ],
)
def test_session_refresh_without_rotation(
    expired_config: OAuthConfig,
    base_url: str | None,
    endpoint: str,
) -> None:
    expired_config.base_url = base_url
    with (
        requests.Session() as session,
        patch.object(requests, "post") as post,
    ):
        post.return_value.json.return_value = {
            "access_token": "new",
            "expires_in": 3600,
        }
        assert configure_oauth_session(session, expired_config)
        assert session.headers["Authorization"] == "Bearer new"
        assert expired_config.refresh_token == "original"
        post.assert_called_once_with(
            endpoint,
            data={
                "client_id": "test-app",
                "client_secret": "test-secret",
                "grant_type": "refresh_token",
                "refresh_token": "original",
            },
            timeout=(5, 20),
            allow_redirects=False,
        )


@pytest.mark.parametrize("failure", ["timeout", "invalid_json", "missing_access_token"])
def test_failed_refresh_leaves_session_unauthenticated(
    expired_config: OAuthConfig,
    failure: str,
) -> None:
    with (
        requests.Session() as session,
        patch.object(requests, "post") as post,
    ):
        if failure == "timeout":
            post.side_effect = requests.ReadTimeout("Read timed out")
        elif failure == "invalid_json":
            post.return_value.json.side_effect = requests.exceptions.JSONDecodeError(
                "Expecting value", "<html>", 0
            )
        else:
            post.return_value.json.return_value = {"refresh_token": "replacement"}
        assert not configure_oauth_session(session, expired_config)
        assert "Authorization" not in session.headers
        assert expired_config.refresh_token == "original"
        assert expired_config.access_token == "expired"
        post.assert_called_once()
