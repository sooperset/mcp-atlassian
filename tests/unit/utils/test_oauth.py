"""Tests for the OAuth utilities."""

import json
import logging
import os
import stat
import sys
import time
import urllib.parse
from pathlib import Path
from typing import IO, Any
from unittest.mock import MagicMock, patch

import pytest
import requests

from mcp_atlassian.utils.oauth import (
    CLOUD_AUTHORIZE_URL,
    CLOUD_TOKEN_URL,
    DC_AUTHORIZE_PATH,
    DC_TOKEN_PATH,
    KEYRING_SERVICE_NAME,
    TOKEN_EXPIRY_MARGIN,
    BYOAccessTokenOAuthConfig,
    OAuthConfig,
    configure_oauth_session,
    get_oauth_config_from_env,
)


class TestOAuthConfig:
    """Tests for the OAuthConfig class."""

    def test_init_with_required_params(self):
        """Test initialization with required parameters."""
        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work write:jira-work",
        )
        assert config.client_id == "test-client-id"
        assert config.client_secret == "test-client-secret"
        assert config.redirect_uri == "https://example.com/callback"
        assert config.scope == "read:jira-work write:jira-work"
        assert config.cloud_id is None
        assert config.refresh_token is None
        assert config.access_token is None
        assert config.expires_at is None

    def test_init_with_all_params(self):
        """Test initialization with all parameters."""
        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work write:jira-work",
            cloud_id="test-cloud-id",
            refresh_token="test-refresh-token",
            access_token="test-access-token",
            expires_at=time.time() + 3600,
        )
        assert config.client_id == "test-client-id"
        assert config.cloud_id == "test-cloud-id"
        assert config.access_token == "test-access-token"
        assert config.refresh_token == "test-refresh-token"
        assert config.expires_at is not None

    def test_is_token_expired_no_token(self):
        """Test is_token_expired when no token is set."""
        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work write:jira-work",
        )
        assert config.is_token_expired is True

    def test_is_token_expired_token_expired(self):
        """Test is_token_expired when token is expired."""
        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work write:jira-work",
            access_token="test-access-token",
            expires_at=time.time() - 100,  # Expired 100 seconds ago
        )
        assert config.is_token_expired is True

    def test_is_token_expired_token_expiring_soon(self):
        """Test is_token_expired when token expires soon."""
        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work write:jira-work",
            access_token="test-access-token",
            expires_at=time.time() + (TOKEN_EXPIRY_MARGIN - 10),  # Expires soon
        )
        assert config.is_token_expired is True

    def test_is_token_expired_token_valid(self):
        """Test is_token_expired when token is valid."""
        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work write:jira-work",
            access_token="test-access-token",
            expires_at=time.time() + 3600,  # Expires in 1 hour
        )
        assert config.is_token_expired is False

    def test_get_authorization_url(self):
        """Test get_authorization_url method."""
        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work write:jira-work",
        )
        url = config.get_authorization_url(state="test-state")

        # Parse the URL to check parameters properly
        parsed_url = urllib.parse.urlparse(url)
        query_params = urllib.parse.parse_qs(parsed_url.query)

        assert (
            parsed_url.scheme + "://" + parsed_url.netloc + parsed_url.path
            == "https://auth.atlassian.com/authorize"
        )
        assert query_params["client_id"] == ["test-client-id"]
        assert query_params["scope"] == ["read:jira-work write:jira-work"]
        assert query_params["redirect_uri"] == ["https://example.com/callback"]
        assert query_params["response_type"] == ["code"]
        assert query_params["state"] == ["test-state"]

    @patch("requests.post")
    def test_exchange_code_for_tokens_success(self, mock_post):
        """Test successful exchange_code_for_tokens."""
        # Mock response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "access_token": "new-access-token",
            "refresh_token": "new-refresh-token",
            "expires_in": 3600,
        }
        mock_post.return_value = mock_response

        # Mock cloud ID retrieval and token saving
        with patch.object(OAuthConfig, "_get_cloud_id") as mock_get_cloud_id:
            with patch.object(OAuthConfig, "_save_tokens") as mock_save_tokens:
                config = OAuthConfig(
                    client_id="test-client-id",
                    client_secret="test-client-secret",
                    redirect_uri="https://example.com/callback",
                    scope="read:jira-work write:jira-work",
                )
                result = config.exchange_code_for_tokens("test-code")

                # Check result
                assert result is True
                assert config.access_token == "new-access-token"
                assert config.refresh_token == "new-refresh-token"
                assert config.expires_at is not None

                # Verify calls
                mock_post.assert_called_once()
                mock_get_cloud_id.assert_called_once()
                mock_save_tokens.assert_called_once()

    @patch("requests.post")
    def test_exchange_code_for_tokens_failure(self, mock_post):
        """Test failed exchange_code_for_tokens."""
        mock_post.side_effect = Exception("API error")

        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work write:jira-work",
        )
        result = config.exchange_code_for_tokens("test-code")

        # Check result
        assert result is False
        assert config.access_token is None
        assert config.refresh_token is None

    @pytest.mark.parametrize(
        ("body", "expected_fragment"),
        [
            (
                '{"error":"invalid_grant","error_description":"bad code",'
                '"access_token":"LEAKED-ACCESS-TOKEN"}',
                "error='invalid_grant'",
            ),
            ("not json LEAKED-ACCESS-TOKEN", "Response body omitted."),
        ],
    )
    @patch("requests.post")
    def test_exchange_code_failure_does_not_log_response_body(
        self, mock_post, body, expected_fragment, caplog
    ):
        """A failed token response is summarized without its raw body."""
        mock_response = MagicMock()
        mock_response.ok = False
        mock_response.status_code = 400
        mock_response.text = body
        mock_response.json.side_effect = lambda: json.loads(body)
        mock_post.return_value = mock_response

        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work",
        )
        with caplog.at_level(logging.DEBUG, logger="mcp-atlassian.oauth"):
            assert config.exchange_code_for_tokens("test-code") is False

        assert "LEAKED-ACCESS-TOKEN" not in caplog.text
        assert expected_fragment in caplog.text

    @patch("requests.post")
    def test_exchange_code_malformed_success_body_is_not_logged(
        self, mock_post, caplog
    ):
        """A 200 response that is not JSON is not echoed into the log."""
        mock_response = MagicMock()
        mock_response.ok = True
        mock_response.status_code = 200
        mock_response.text = "<html>LEAKED-ACCESS-TOKEN</html>"
        mock_response.json.side_effect = json.JSONDecodeError("Expecting value", "", 0)
        mock_post.return_value = mock_response

        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work",
        )
        with caplog.at_level(logging.DEBUG, logger="mcp-atlassian.oauth"):
            assert config.exchange_code_for_tokens("test-code") is False

        assert "LEAKED-ACCESS-TOKEN" not in caplog.text

    @patch("requests.post")
    def test_refresh_adopts_tokens_already_refreshed_by_other_instance(self, mock_post):
        """A stale instance adopts valid stored tokens instead of re-refreshing."""
        stored = {
            "access_token": "rotated-access",
            "refresh_token": "rotated-refresh",
            "expires_at": time.time() + 3600,
        }
        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work",
            access_token="stale-access",
            refresh_token="stale-refresh",
            expires_at=time.time() - 10,
        )
        with patch("keyring.get_password", return_value=json.dumps(stored)):
            assert config.refresh_access_token() is True

        mock_post.assert_not_called()
        assert config.access_token == "rotated-access"
        assert config.refresh_token == "rotated-refresh"
        assert config.expires_at == stored["expires_at"]

    @patch("requests.post")
    def test_refresh_uses_newer_stored_refresh_token(self, mock_post):
        """An expired stored access token still refreshes with the stored refresh token."""
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 3600,
        }
        mock_post.return_value = mock_response
        stored = {
            "access_token": "old-access",
            "refresh_token": "stored-refresh",
            "expires_at": time.time() - 10,
        }
        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work",
            refresh_token="stale-refresh",
            expires_at=time.time() - 7200,
        )
        with (
            patch("keyring.get_password", return_value=json.dumps(stored)),
            patch.object(OAuthConfig, "_save_tokens"),
        ):
            assert config.refresh_access_token() is True

        assert mock_post.call_args.kwargs["data"]["refresh_token"] == "stored-refresh"
        assert config.refresh_token == "new-refresh"

    @patch("requests.post")
    @pytest.mark.parametrize(
        "stored_key, stored_base_url, stored_age",
        [
            # Newer entry of another Data Center instance, under the unscoped key
            ("unscoped", "https://other.example.com", 3600),
            # Same instance, but older than memory (the last save failed)
            ("scoped", "https://jira.example.com", -7200),
        ],
    )
    def test_refresh_ignores_foreign_or_older_stored_tokens(
        self, mock_post, stored_key, stored_base_url, stored_age
    ):
        """Only a newer entry for this same instance replaces the refresh token."""
        mock_post.return_value.json.return_value = {"access_token": "new-access"}
        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="WRITE",
            base_url="https://jira.example.com",
            refresh_token="own-refresh",
            expires_at=time.time() - 10,
        )
        keys = ["oauth-test-client-id"]
        if stored_key == "scoped":
            keys.append(config._get_keyring_username())
        entry = json.dumps(
            {
                "access_token": "stored-access",
                "refresh_token": "stored-refresh",
                "expires_at": time.time() + stored_age,
                "base_url": stored_base_url,
            }
        )
        entries = dict.fromkeys(keys, entry)
        with (
            patch("keyring.get_password", side_effect=lambda _, u: entries.get(u)),
            patch.object(OAuthConfig, "_save_tokens"),
        ):
            assert config.refresh_access_token() is True

        assert mock_post.call_args.kwargs["data"]["refresh_token"] == "own-refresh"

    @patch("requests.post")
    def test_refresh_ignores_token_file_of_another_site(self, mock_post):
        """The file fallback is not scoped by name, so its site must match."""
        mock_post.return_value.json.return_value = {"access_token": "new-access"}
        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work",
            cloud_id="own-site",
            refresh_token="own-refresh",
            expires_at=time.time() - 10,
        )
        other = {
            "access_token": "other-access",
            "refresh_token": "other-refresh",
            "expires_at": time.time() + 3600,
            "cloud_id": "other-site",
        }
        with (
            patch.object(OAuthConfig, "_load_tokens_from_file", return_value=other),
            patch.object(OAuthConfig, "_save_tokens"),
        ):
            assert config.refresh_access_token() is True

        assert mock_post.call_args.kwargs["data"]["refresh_token"] == "own-refresh"

    @patch("requests.post")
    def test_refresh_access_token_success(self, mock_post):
        """Test successful refresh_access_token."""
        # Mock response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "access_token": "new-access-token",
            "refresh_token": "new-refresh-token",
            "expires_in": 3600,
        }
        mock_post.return_value = mock_response

        with patch.object(OAuthConfig, "_save_tokens") as mock_save_tokens:
            config = OAuthConfig(
                client_id="test-client-id",
                client_secret="test-client-secret",
                redirect_uri="https://example.com/callback",
                scope="read:jira-work write:jira-work",
                refresh_token="old-refresh-token",
            )
            result = config.refresh_access_token()

            # Check result
            assert result is True
            assert config.access_token == "new-access-token"
            assert config.refresh_token == "new-refresh-token"
            assert config.expires_at is not None

            # Verify calls
            mock_post.assert_called_once()
            mock_save_tokens.assert_called_once()

    def test_refresh_access_token_no_refresh_token(self):
        """Test refresh_access_token with no refresh token."""
        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work write:jira-work",
        )
        result = config.refresh_access_token()

        # Check result
        assert result is False

    @patch("requests.post")
    def test_ensure_valid_token_already_valid(self, mock_post):
        """Test ensure_valid_token when token is already valid."""
        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work write:jira-work",
            access_token="test-access-token",
            expires_at=time.time() + 3600,  # Expires in 1 hour
        )
        result = config.ensure_valid_token()

        # Check result
        assert result is True
        # Should not have tried to refresh the token
        mock_post.assert_not_called()

    @patch.object(OAuthConfig, "refresh_access_token")
    def test_ensure_valid_token_needs_refresh_success(self, mock_refresh):
        """Test ensure_valid_token when token needs refreshing (success case)."""
        mock_refresh.return_value = True

        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work write:jira-work",
            refresh_token="test-refresh-token",
            access_token="test-access-token",
            expires_at=time.time() - 100,  # Expired 100 seconds ago
        )
        result = config.ensure_valid_token()

        # Check result
        assert result is True
        mock_refresh.assert_called_once()

    @patch.object(OAuthConfig, "refresh_access_token")
    def test_ensure_valid_token_needs_refresh_failure(self, mock_refresh):
        """Test ensure_valid_token when token needs refreshing (failure case)."""
        mock_refresh.return_value = False

        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work write:jira-work",
            refresh_token="test-refresh-token",
            access_token="test-access-token",
            expires_at=time.time() - 100,  # Expired 100 seconds ago
        )
        result = config.ensure_valid_token()

        # Check result
        assert result is False
        mock_refresh.assert_called_once()

    @patch("requests.get")
    def test_get_cloud_id_success(self, mock_get):
        """Test _get_cloud_id success case."""
        # Mock response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = [{"id": "test-cloud-id", "name": "Test Site"}]
        mock_get.return_value = mock_response

        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work write:jira-work",
            access_token="test-access-token",
        )
        config._get_cloud_id()

        # Check result
        assert config.cloud_id == "test-cloud-id"
        mock_get.assert_called_once()
        headers = mock_get.call_args[1]["headers"]
        assert headers["Authorization"] == "Bearer test-access-token"

    @patch("requests.get")
    def test_get_cloud_id_no_access_token(self, mock_get):
        """Test _get_cloud_id with no access token."""
        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work write:jira-work",
        )
        config._get_cloud_id()

        # Should not make API call without token
        mock_get.assert_not_called()
        assert config.cloud_id is None

    def test_get_keyring_username(self):
        """Test _get_keyring_username method."""
        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work write:jira-work",
        )
        username = config._get_keyring_username()

        # Check the keyring username format
        assert username == "oauth-test-client-id"

    @patch("keyring.set_password")
    @patch.object(OAuthConfig, "_save_tokens_to_file")
    def test_save_tokens_keyring_success(self, mock_save_to_file, mock_set_password):
        """Test _save_tokens with successful keyring storage."""
        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work write:jira-work",
            cloud_id="test-cloud-id",
            refresh_token="test-refresh-token",
            access_token="test-access-token",
            expires_at=1234567890,
        )
        config._save_tokens()

        # Verify keyring was used - should be called twice:
        # 1. For context-specific key (oauth-{client_id}-cloud-{cloud_id})
        # 2. For base key (oauth-{client_id}) for load_tokens() compatibility
        assert mock_set_password.call_count == 2

        # Check first call (context-specific key)
        first_call = mock_set_password.call_args_list[0]
        assert first_call[0][0] == KEYRING_SERVICE_NAME
        assert first_call[0][1] == "oauth-test-client-id-cloud-test-cloud-id"
        assert "test-refresh-token" in first_call[0][2]
        assert "test-access-token" in first_call[0][2]

        # Check second call (base key for load_tokens() compatibility)
        second_call = mock_set_password.call_args_list[1]
        assert second_call[0][0] == KEYRING_SERVICE_NAME
        assert second_call[0][1] == "oauth-test-client-id"
        assert "test-refresh-token" in second_call[0][2]
        assert "test-access-token" in second_call[0][2]

        # Verify file backup was created
        mock_save_to_file.assert_called_once()

    @patch("keyring.set_password")
    @patch.object(OAuthConfig, "_save_tokens_to_file")
    def test_save_tokens_keyring_success_dc(self, mock_save_to_file, mock_set_password):
        """Test _save_tokens with successful keyring storage for Data Center."""
        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="WRITE",
            base_url="https://jira.example.com",
            refresh_token="test-refresh-token",
            access_token="test-access-token",
            expires_at=1234567890,
        )
        config._save_tokens()

        # Verify keyring was used - should be called twice:
        # 1. For context-specific key (oauth-{client_id}-dc-{url_hash})
        # 2. For base key (oauth-{client_id}) for load_tokens() compatibility
        assert mock_set_password.call_count == 2

        # Check first call (context-specific DC key)
        first_call = mock_set_password.call_args_list[0]
        assert first_call[0][0] == KEYRING_SERVICE_NAME
        assert first_call[0][1].startswith("oauth-test-client-id-dc-")
        assert "test-refresh-token" in first_call[0][2]
        assert "test-access-token" in first_call[0][2]

        # Check second call (base key for load_tokens() compatibility)
        second_call = mock_set_password.call_args_list[1]
        assert second_call[0][0] == KEYRING_SERVICE_NAME
        assert second_call[0][1] == "oauth-test-client-id"
        assert "test-refresh-token" in second_call[0][2]
        assert "test-access-token" in second_call[0][2]

        # Verify file backup was created
        mock_save_to_file.assert_called_once()

    @patch("keyring.set_password")
    @patch.object(OAuthConfig, "_save_tokens_to_file")
    def test_save_tokens_keyring_failure(self, mock_save_to_file, mock_set_password):
        """Test _save_tokens with keyring failure fallback."""
        # Make keyring fail
        mock_set_password.side_effect = Exception("Keyring error")

        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work write:jira-work",
            cloud_id="test-cloud-id",
            refresh_token="test-refresh-token",
            access_token="test-access-token",
            expires_at=1234567890,
        )
        config._save_tokens()

        # Verify keyring was attempted
        mock_set_password.assert_called_once()

        # Verify fallback to file was used
        mock_save_to_file.assert_called_once()

    def test_save_tokens_to_file(self, tmp_path):
        """Test _save_tokens_to_file writes the token JSON to the fallback file."""
        config = OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work write:jira-work",
            cloud_id="test-cloud-id",
            refresh_token="test-refresh-token",
            access_token="test-access-token",
            expires_at=1234567890,
        )
        with patch("mcp_atlassian.utils.oauth.Path.home", return_value=tmp_path):
            config._save_tokens_to_file()

        token_path = tmp_path / ".mcp-atlassian" / "oauth-test-client-id.json"
        assert token_path.exists()
        saved_data = json.loads(token_path.read_text())
        assert saved_data["refresh_token"] == "test-refresh-token"
        assert saved_data["access_token"] == "test-access-token"
        assert saved_data["expires_at"] == 1234567890
        assert saved_data["cloud_id"] == "test-cloud-id"

    @patch("keyring.get_password")
    @patch.object(OAuthConfig, "_load_tokens_from_file")
    def test_load_tokens_keyring_success(self, mock_load_from_file, mock_get_password):
        """Test load_tokens with successful keyring retrieval."""
        # Setup keyring to return token data
        token_data = {
            "refresh_token": "keyring-refresh-token",
            "access_token": "keyring-access-token",
            "expires_at": 1234567890,
            "cloud_id": "keyring-cloud-id",
        }
        mock_get_password.return_value = json.dumps(token_data)

        result = OAuthConfig.load_tokens("test-client-id")

        # Should have used keyring
        mock_get_password.assert_called_once_with(
            KEYRING_SERVICE_NAME, "oauth-test-client-id"
        )

        # Should not fall back to file
        mock_load_from_file.assert_not_called()

        # Check result contains keyring data
        assert result["refresh_token"] == "keyring-refresh-token"
        assert result["access_token"] == "keyring-access-token"
        assert result["expires_at"] == 1234567890
        assert result["cloud_id"] == "keyring-cloud-id"

    @patch("keyring.get_password")
    @patch.object(OAuthConfig, "_load_tokens_from_file")
    def test_load_tokens_keyring_failure(self, mock_load_from_file, mock_get_password):
        """Test load_tokens with keyring failure fallback."""
        # Make keyring fail
        mock_get_password.side_effect = Exception("Keyring error")

        # Setup file fallback to return token data
        file_token_data = {
            "refresh_token": "file-refresh-token",
            "access_token": "file-access-token",
            "expires_at": 9876543210,
            "cloud_id": "file-cloud-id",
        }
        mock_load_from_file.return_value = file_token_data

        result = OAuthConfig.load_tokens("test-client-id")

        # Should have tried keyring
        mock_get_password.assert_called_once()

        # Should have fallen back to file
        mock_load_from_file.assert_called_once_with("test-client-id")

        # Check result contains file data
        assert result["refresh_token"] == "file-refresh-token"
        assert result["access_token"] == "file-access-token"
        assert result["expires_at"] == 9876543210
        assert result["cloud_id"] == "file-cloud-id"

    @patch("keyring.get_password")
    @patch.object(OAuthConfig, "_load_tokens_from_file")
    def test_load_tokens_keyring_empty(self, mock_load_from_file, mock_get_password):
        """Test load_tokens with empty keyring result."""
        # Setup keyring to return None (no saved token)
        mock_get_password.return_value = None

        # Setup file fallback to return token data
        file_token_data = {
            "refresh_token": "file-refresh-token",
            "access_token": "file-access-token",
            "expires_at": 9876543210,
        }
        mock_load_from_file.return_value = file_token_data

        result = OAuthConfig.load_tokens("test-client-id")

        # Should have tried keyring
        mock_get_password.assert_called_once()

        # Should have fallen back to file
        mock_load_from_file.assert_called_once_with("test-client-id")

        # Check result contains file data
        assert result["refresh_token"] == "file-refresh-token"
        assert result["access_token"] == "file-access-token"
        assert result["expires_at"] == 9876543210

    @patch("pathlib.Path.exists")
    @patch("json.load")
    def test_load_tokens_from_file_success(self, mock_load, mock_exists):
        """Test _load_tokens_from_file success case."""
        mock_exists.return_value = True
        mock_load.return_value = {
            "refresh_token": "test-refresh-token",
            "access_token": "test-access-token",
            "expires_at": 1234567890,
            "cloud_id": "test-cloud-id",
        }

        # Mock open
        mock_open = MagicMock()
        with patch("builtins.open", mock_open):
            result = OAuthConfig._load_tokens_from_file("test-client-id")

            # Check result
            assert result["refresh_token"] == "test-refresh-token"
            assert result["access_token"] == "test-access-token"
            assert result["expires_at"] == 1234567890
            assert result["cloud_id"] == "test-cloud-id"

    @patch("pathlib.Path.exists")
    def test_load_tokens_from_file_not_found(self, mock_exists):
        """Test _load_tokens_from_file when file doesn't exist."""
        mock_exists.return_value = False

        result = OAuthConfig._load_tokens_from_file("test-client-id")

        # Should return empty dict
        assert result == {}

    @patch("os.getenv")
    def test_from_env_success(self, mock_getenv):
        """Test from_env success case."""
        # Mock environment variables
        mock_getenv.side_effect = lambda key, default=None: {
            "ATLASSIAN_OAUTH_CLIENT_ID": "env-client-id",
            "ATLASSIAN_OAUTH_CLIENT_SECRET": "env-client-secret",
            "ATLASSIAN_OAUTH_REDIRECT_URI": "https://example.com/callback",
            "ATLASSIAN_OAUTH_SCOPE": "read:jira-work",
            "ATLASSIAN_OAUTH_CLOUD_ID": "env-cloud-id",
        }.get(key, default)

        # Mock token loading
        with patch.object(
            OAuthConfig,
            "load_tokens",
            return_value={
                "refresh_token": "loaded-refresh-token",
                "access_token": "loaded-access-token",
                "expires_at": 1234567890,
            },
        ):
            config = OAuthConfig.from_env()

            # Check result
            assert config is not None
            assert config.client_id == "env-client-id"
            assert config.client_secret == "env-client-secret"
            assert config.redirect_uri == "https://example.com/callback"
            assert config.scope == "read:jira-work"
            assert config.cloud_id == "env-cloud-id"
            assert config.refresh_token == "loaded-refresh-token"
            assert config.access_token == "loaded-access-token"
            assert config.expires_at == 1234567890

    @patch("os.getenv")
    def test_from_env_missing_required(self, mock_getenv):
        """Test from_env with missing required variables."""
        # Mock environment variables - missing some required ones
        mock_getenv.side_effect = lambda key, default=None: {
            "ATLASSIAN_OAUTH_CLIENT_ID": "env-client-id",
            # Missing client secret
            "ATLASSIAN_OAUTH_REDIRECT_URI": "https://example.com/callback",
            # Missing scope
        }.get(key, default)

        config = OAuthConfig.from_env()

        # Should return None if required variables are missing
        assert config is None

    @patch("os.getenv")
    def test_from_env_minimal_oauth_enabled(self, mock_getenv):
        """Test from_env with minimal OAuth configuration (ATLASSIAN_OAUTH_ENABLE=true)."""
        # Mock environment variables - only ATLASSIAN_OAUTH_ENABLE is set
        mock_getenv.side_effect = lambda key, default=None: {
            "ATLASSIAN_OAUTH_ENABLE": "true",
            "ATLASSIAN_OAUTH_CLOUD_ID": "cloud-id",  # Optional fallback
        }.get(key, default)

        config = OAuthConfig.from_env()

        # Should return minimal config when OAuth is enabled
        assert config is not None
        assert config.client_id == ""
        assert config.client_secret == ""
        assert config.redirect_uri == ""
        assert config.scope == ""
        assert config.cloud_id == "cloud-id"

    @patch("os.getenv")
    def test_from_env_minimal_oauth_disabled(self, mock_getenv):
        """Test from_env with minimal OAuth configuration disabled."""
        # Mock environment variables - ATLASSIAN_OAUTH_ENABLE is false
        mock_getenv.side_effect = lambda key, default=None: {
            "ATLASSIAN_OAUTH_ENABLE": "false",
        }.get(key, default)

        config = OAuthConfig.from_env()

        # Should return None when OAuth is disabled
        assert config is None

    @patch("os.getenv")
    def test_from_env_full_oauth_takes_precedence(self, mock_getenv):
        """Test that full OAuth configuration takes precedence over minimal config."""
        # Mock environment variables - both full OAuth and ATLASSIAN_OAUTH_ENABLE
        mock_getenv.side_effect = lambda key, default=None: {
            "ATLASSIAN_OAUTH_ENABLE": "true",
            "ATLASSIAN_OAUTH_CLIENT_ID": "full-client-id",
            "ATLASSIAN_OAUTH_CLIENT_SECRET": "full-client-secret",
            "ATLASSIAN_OAUTH_REDIRECT_URI": "https://example.com/callback",
            "ATLASSIAN_OAUTH_SCOPE": "read:jira-work",
            "ATLASSIAN_OAUTH_CLOUD_ID": "full-cloud-id",
        }.get(key, default)

        # Mock token loading
        with patch.object(OAuthConfig, "load_tokens", return_value={}):
            config = OAuthConfig.from_env()

            # Should return full config, not minimal
            assert config is not None
            assert config.client_id == "full-client-id"
            assert config.client_secret == "full-client-secret"
            assert config.redirect_uri == "https://example.com/callback"
            assert config.scope == "read:jira-work"
            assert config.cloud_id == "full-cloud-id"


class TestBYOAccessTokenOAuthConfig:
    """Tests for the BYOAccessTokenOAuthConfig class."""

    def test_init_with_required_params(self):
        """Test initialization with required parameters."""
        config = BYOAccessTokenOAuthConfig(
            cloud_id="byo-cloud-id", access_token="byo-access-token"
        )
        assert config.cloud_id == "byo-cloud-id"
        assert config.access_token == "byo-access-token"
        assert config.refresh_token is None
        assert config.expires_at is None

    @patch("os.getenv")
    def test_from_env_success(self, mock_getenv):
        """Test from_env success for BYOAccessTokenOAuthConfig."""
        mock_getenv.side_effect = lambda key, default=None: {
            "ATLASSIAN_OAUTH_CLOUD_ID": "env-byo-cloud-id",
            "ATLASSIAN_OAUTH_ACCESS_TOKEN": "env-byo-access-token",
        }.get(key, default)

        config = BYOAccessTokenOAuthConfig.from_env()

        assert config is not None
        assert config.cloud_id == "env-byo-cloud-id"
        assert config.access_token == "env-byo-access-token"
        mock_getenv.assert_any_call("ATLASSIAN_OAUTH_CLOUD_ID")
        mock_getenv.assert_any_call("ATLASSIAN_OAUTH_ACCESS_TOKEN")

    @patch("os.getenv")
    def test_from_env_missing_cloud_id(self, mock_getenv):
        """Test from_env with missing cloud_id for BYOAccessTokenOAuthConfig."""
        mock_getenv.side_effect = lambda key, default=None: {
            "ATLASSIAN_OAUTH_ACCESS_TOKEN": "env-byo-access-token",
        }.get(key, default)

        config = BYOAccessTokenOAuthConfig.from_env()
        assert config is None

    @patch("os.getenv")
    def test_from_env_missing_access_token(self, mock_getenv):
        """Test from_env with missing access_token for BYOAccessTokenOAuthConfig."""
        mock_getenv.side_effect = lambda key, default=None: {
            "ATLASSIAN_OAUTH_CLOUD_ID": "env-byo-cloud-id",
        }.get(key, default)

        config = BYOAccessTokenOAuthConfig.from_env()
        assert config is None

    @patch("os.getenv")
    def test_from_env_missing_both(self, mock_getenv):
        """Test from_env with both missing for BYOAccessTokenOAuthConfig."""
        mock_getenv.return_value = None  # Covers all calls returning None
        config = BYOAccessTokenOAuthConfig.from_env()
        assert config is None


@patch("mcp_atlassian.utils.oauth.BYOAccessTokenOAuthConfig.from_env")
@patch("mcp_atlassian.utils.oauth.OAuthConfig.from_env")
def test_get_oauth_config_prefers_byo_when_both_present(
    mock_oauth_from_env, mock_byo_from_env
):
    """Test get_oauth_config_from_env prefers BYOAccessTokenOAuthConfig when both are configured."""
    mock_byo_config = MagicMock(spec=BYOAccessTokenOAuthConfig)
    mock_byo_from_env.return_value = mock_byo_config
    mock_oauth_config = MagicMock(spec=OAuthConfig)
    mock_oauth_from_env.return_value = mock_oauth_config  # This shouldn't be returned

    result = get_oauth_config_from_env()
    assert result == mock_byo_config
    mock_byo_from_env.assert_called_once()
    mock_oauth_from_env.assert_not_called()  # Standard OAuth should not be called if BYO is found


@patch("mcp_atlassian.utils.oauth.BYOAccessTokenOAuthConfig.from_env")
@patch("mcp_atlassian.utils.oauth.OAuthConfig.from_env")
def test_get_oauth_config_falls_back_to_standard_oauth_config(
    mock_oauth_from_env, mock_byo_from_env
):
    """Test get_oauth_config_from_env falls back to OAuthConfig if BYO is not configured."""
    mock_byo_from_env.return_value = None  # BYO not configured
    mock_oauth_config = MagicMock(spec=OAuthConfig)
    mock_oauth_from_env.return_value = mock_oauth_config

    result = get_oauth_config_from_env()
    assert result == mock_oauth_config  # Should be standard OAuth
    mock_byo_from_env.assert_called_once()
    mock_oauth_from_env.assert_called_once()


@patch("mcp_atlassian.utils.oauth.BYOAccessTokenOAuthConfig.from_env")
@patch("mcp_atlassian.utils.oauth.OAuthConfig.from_env")
def test_get_oauth_config_returns_none_if_both_unavailable(
    mock_oauth_from_env, mock_byo_from_env
):
    """Test get_oauth_config_from_env returns None if neither is available."""
    mock_oauth_from_env.return_value = None
    mock_byo_from_env.return_value = None

    result = get_oauth_config_from_env()
    assert result is None
    mock_oauth_from_env.assert_called_once()
    mock_byo_from_env.assert_called_once()


def test_configure_oauth_session_success_with_oauth_config():
    """Test successful configure_oauth_session with OAuthConfig."""
    session = requests.Session()
    # Explicitly use OAuthConfig and mock its specific methods/attributes
    oauth_config = MagicMock(spec=OAuthConfig)
    oauth_config.access_token = "test-access-token"
    oauth_config.refresh_token = "test-refresh-token"  # Crucial for this path
    oauth_config.ensure_valid_token.return_value = True

    result = configure_oauth_session(session, oauth_config)

    assert result is True
    assert session.headers["Authorization"] == "Bearer test-access-token"
    oauth_config.ensure_valid_token.assert_called_once()


def test_configure_oauth_session_failure_with_oauth_config():
    """Test failed configure_oauth_session with OAuthConfig (token refresh fails)."""
    session = requests.Session()
    oauth_config = MagicMock(spec=OAuthConfig)
    oauth_config.access_token = None  # Start with no access token initially
    oauth_config.refresh_token = "test-refresh-token"  # Has a refresh token
    oauth_config.ensure_valid_token.return_value = False  # Refresh fails

    result = configure_oauth_session(session, oauth_config)

    assert result is False
    assert "Authorization" not in session.headers
    oauth_config.ensure_valid_token.assert_called_once()


def test_configure_oauth_session_success_with_byo_config():
    """Test successful configure_oauth_session with BYOAccessTokenOAuthConfig."""
    session = requests.Session()
    byo_config = BYOAccessTokenOAuthConfig(
        cloud_id="byo-cloud-id", access_token="byo-valid-token"
    )
    # Ensure ensure_valid_token is not called on BYOAccessTokenOAuthConfig if it were a MagicMock
    # by not creating it as a MagicMock or by not setting ensure_valid_token if it were.

    result = configure_oauth_session(session, byo_config)

    assert result is True
    assert session.headers["Authorization"] == "Bearer byo-valid-token"


@patch("mcp_atlassian.utils.oauth.logger")
def test_configure_oauth_session_byo_config_empty_token_logs_warning(mock_logger):
    """Test configure_oauth_session with BYO config and empty token returns False."""
    session = requests.Session()
    # BYO config with an effectively invalid (empty) access token
    byo_config = BYOAccessTokenOAuthConfig(cloud_id="byo-cloud-id", access_token="")

    result = configure_oauth_session(session, byo_config)

    assert result is False
    assert "Authorization" not in session.headers
    # Empty access_token hits the early return (#858) with a warning
    mock_logger.warning.assert_called_once()


@patch("mcp_atlassian.utils.oauth.logger")
def test_configure_oauth_session_byo_config_no_refresh_token_direct_use(mock_logger):
    """Test BYO config (with access_token, no refresh_token) uses token directly."""
    session = requests.Session()
    oauth_config = BYOAccessTokenOAuthConfig(
        cloud_id="test_cloud_id", access_token="my_access_token"
    )

    # We don't need to mock ensure_valid_token because it shouldn't be called.
    # The actual BYOAccessTokenOAuthConfig instance does not have this method.

    result = configure_oauth_session(session, oauth_config)

    assert result is True
    assert session.headers["Authorization"] == "Bearer my_access_token"
    # Check that the specific log message for direct use is present
    mock_logger.info.assert_any_call(
        "configure_oauth_session: Using provided OAuth access token directly (no refresh_token)."
    )


class TestDataCenterOAuth:
    """Tests for Data Center OAuth support."""

    DC_BASE_URL = "https://jira.corp.example.com"

    def _make_dc_config(self, **kwargs: object) -> OAuthConfig:
        """Create a DC OAuthConfig with sensible defaults."""
        defaults = {
            "client_id": "dc-client",
            "client_secret": "dc-secret",
            "redirect_uri": "http://localhost:8080/callback",
            "scope": "WRITE",
            "base_url": self.DC_BASE_URL,
        }
        defaults.update(kwargs)
        return OAuthConfig(**defaults)

    def _make_cloud_config(self, **kwargs: object) -> OAuthConfig:
        """Create a Cloud OAuthConfig with sensible defaults."""
        defaults = {
            "client_id": "cloud-client",
            "client_secret": "cloud-secret",
            "redirect_uri": "https://example.com/callback",
            "scope": "read:jira-work",
            "cloud_id": "cloud-123",
        }
        defaults.update(kwargs)
        return OAuthConfig(**defaults)

    # --- is_data_center property ---

    def test_is_data_center_with_base_url(self):
        """DC config with base_url returns is_data_center=True."""
        config = self._make_dc_config()
        assert config.is_data_center is True

    def test_is_data_center_false_with_cloud_id(self):
        """Cloud config with cloud_id returns is_data_center=False."""
        config = self._make_cloud_config()
        assert config.is_data_center is False

    def test_is_data_center_false_without_base_url(self):
        """Config with neither base_url nor cloud_id returns is_data_center=False."""
        config = OAuthConfig(
            client_id="c",
            client_secret="s",
            redirect_uri="r",
            scope="sc",
        )
        assert config.is_data_center is False

    # --- Mutual exclusivity: cloud_id + base_url ---

    def test_mutual_exclusivity_cloud_id_and_dc_base_url(self):
        """Cannot set both cloud_id and non-Cloud base_url."""
        with pytest.raises(ValueError, match="cannot have both cloud_id and base_url"):
            OAuthConfig(
                client_id="c",
                client_secret="s",
                redirect_uri="r",
                scope="sc",
                cloud_id="cloud-123",
                base_url="https://jira.corp.com",
            )

    def test_cloud_base_url_cleared_when_cloud_id_set(self):
        """Cloud base_url is cleared when cloud_id is also set (cloud_id wins)."""
        config = OAuthConfig(
            client_id="c",
            client_secret="s",
            redirect_uri="r",
            scope="sc",
            cloud_id="cloud-123",
            base_url="https://test.atlassian.net",
        )
        assert config.cloud_id == "cloud-123"
        assert config.base_url is None

    # --- Dynamic token_url and authorize_url ---

    def test_dc_token_url(self):
        """DC config token_url uses base_url + DC_TOKEN_PATH."""
        config = self._make_dc_config()
        expected = f"{self.DC_BASE_URL}{DC_TOKEN_PATH}"
        assert config.token_url == expected

    def test_dc_authorize_url(self):
        """DC config authorize_url uses base_url + DC_AUTHORIZE_PATH."""
        config = self._make_dc_config()
        expected = f"{self.DC_BASE_URL}{DC_AUTHORIZE_PATH}"
        assert config.authorize_url == expected

    def test_cloud_token_url(self):
        """Cloud config token_url uses the Cloud endpoint."""
        config = self._make_cloud_config()
        assert config.token_url == CLOUD_TOKEN_URL

    def test_cloud_authorize_url(self):
        """Cloud config authorize_url uses the Cloud endpoint."""
        config = self._make_cloud_config()
        assert config.authorize_url == CLOUD_AUTHORIZE_URL

    def test_dc_token_url_strips_trailing_slash(self):
        """DC base_url with trailing slash produces clean URL."""
        config = self._make_dc_config(base_url="https://jira.corp.com/")
        assert "//" not in config.token_url.replace("https://", "")

    # --- Keyring username namespacing ---

    def test_keyring_username_dc(self):
        """DC config keyring username includes dc-{url_hash}."""
        config = self._make_dc_config()
        username = config._get_keyring_username()
        assert username.startswith("oauth-dc-client-dc-")
        assert len(username) > len("oauth-dc-client-dc-")

    def test_keyring_username_cloud(self):
        """Cloud config keyring username includes cloud-{cloud_id}."""
        config = self._make_cloud_config()
        username = config._get_keyring_username()
        assert username == "oauth-cloud-client-cloud-cloud-123"

    def test_keyring_username_no_context(self):
        """Config without cloud_id or base_url uses simple format."""
        config = OAuthConfig(
            client_id="orphan",
            client_secret="s",
            redirect_uri="r",
            scope="sc",
        )
        assert config._get_keyring_username() == "oauth-orphan"

    # --- authorization URL ---

    def test_dc_authorization_url_no_audience(self):
        """DC authorization URL should not include audience or prompt params."""
        config = self._make_dc_config()
        url = config.get_authorization_url(state="test-state")
        parsed = urllib.parse.urlparse(url)
        params = urllib.parse.parse_qs(parsed.query)
        assert "audience" not in params
        assert "prompt" not in params
        assert params["client_id"] == ["dc-client"]
        assert params["state"] == ["test-state"]

    def test_cloud_authorization_url_has_audience(self):
        """Cloud authorization URL includes audience and prompt."""
        config = self._make_cloud_config()
        url = config.get_authorization_url(state="test-state")
        parsed = urllib.parse.urlparse(url)
        params = urllib.parse.parse_qs(parsed.query)
        assert params["audience"] == ["api.atlassian.com"]
        assert params["prompt"] == ["consent"]

    # --- Token exchange (DC vs Cloud) ---

    @patch("mcp_atlassian.utils.oauth.requests.post")
    def test_dc_token_exchange_no_refresh_required(self, mock_post):
        """DC token exchange succeeds without refresh_token in response."""
        mock_response = MagicMock()
        mock_response.ok = True
        mock_response.json.return_value = {
            "access_token": "dc-access-token",
            "expires_in": 3600,
            # No refresh_token — DC doesn't require offline_access
        }
        mock_response.status_code = 200
        mock_response.headers = {}
        mock_response.text = '{"access_token":"dc-access-token","expires_in":3600}'
        mock_post.return_value = mock_response

        config = self._make_dc_config()
        with patch.object(config, "_save_tokens"):
            result = config.exchange_code_for_tokens("auth-code")

        assert result is True
        assert config.access_token == "dc-access-token"
        assert config.refresh_token is None

    @patch("mcp_atlassian.utils.oauth.requests.post")
    def test_cloud_token_exchange_requires_refresh(self, mock_post):
        """Cloud token exchange fails without refresh_token in response."""
        mock_response = MagicMock()
        mock_response.ok = True
        mock_response.json.return_value = {
            "access_token": "cloud-access-token",
            "expires_in": 3600,
            # No refresh_token
        }
        mock_response.status_code = 200
        mock_response.headers = {}
        mock_response.text = '{"access_token":"cloud-access-token","expires_in":3600}'
        mock_post.return_value = mock_response

        config = self._make_cloud_config()
        result = config.exchange_code_for_tokens("auth-code")

        assert result is False  # Should fail without refresh_token

    # --- from_env with service-specific env vars ---

    def test_from_env_service_specific_vars_override_global(self):
        """JIRA_OAUTH_CLIENT_ID overrides ATLASSIAN_OAUTH_CLIENT_ID."""
        env = {
            "ATLASSIAN_OAUTH_CLIENT_ID": "global-id",
            "ATLASSIAN_OAUTH_CLIENT_SECRET": "global-secret",
            "ATLASSIAN_OAUTH_REDIRECT_URI": "https://example.com/callback",
            "ATLASSIAN_OAUTH_SCOPE": "read:jira-work",
            "ATLASSIAN_OAUTH_CLOUD_ID": "cloud-123",
            "JIRA_OAUTH_CLIENT_ID": "jira-specific-id",
        }
        with patch.dict("os.environ", env, clear=False):
            config = OAuthConfig.from_env(
                service_url="https://test.atlassian.net",
                service_type="jira",
            )
        assert config is not None
        assert config.client_id == "jira-specific-id"

    def test_from_env_dc_detection(self):
        """DC service URL sets base_url instead of cloud_id."""
        env = {
            "ATLASSIAN_OAUTH_CLIENT_ID": "dc-client",
            "ATLASSIAN_OAUTH_CLIENT_SECRET": "dc-secret",
        }
        with patch.dict("os.environ", env, clear=False):
            config = OAuthConfig.from_env(
                service_url="https://jira.corp.com",
                service_type="jira",
            )
        assert config is not None
        assert config.is_data_center is True
        assert config.base_url == "https://jira.corp.com"
        assert config.cloud_id is None

    def test_from_env_dc_defaults_redirect_and_scope(self):
        """DC from_env provides default redirect_uri and scope."""
        env = {
            "ATLASSIAN_OAUTH_CLIENT_ID": "dc-client",
            "ATLASSIAN_OAUTH_CLIENT_SECRET": "dc-secret",
        }
        with patch.dict("os.environ", env, clear=False):
            config = OAuthConfig.from_env(
                service_url="https://jira.corp.com",
                service_type="jira",
            )
        assert config is not None
        assert config.redirect_uri == "http://localhost:8080/callback"
        assert config.scope == "WRITE"

    # --- BYOAccessTokenOAuthConfig DC support ---

    def test_byo_dc_config(self):
        """BYO config with non-cloud URL is DC."""
        config = BYOAccessTokenOAuthConfig(
            access_token="dc-token",
            base_url="https://jira.corp.com",
        )
        assert config.is_data_center is True
        assert config.cloud_id is None

    def test_byo_dc_from_env(self):
        """BYO from_env detects DC."""
        env = {
            "ATLASSIAN_OAUTH_ACCESS_TOKEN": "my-token",
        }
        with patch.dict("os.environ", env, clear=False):
            config = BYOAccessTokenOAuthConfig.from_env(
                service_url="https://jira.corp.com",
                service_type="jira",
            )
        assert config is not None
        assert config.is_data_center is True
        assert config.base_url == "https://jira.corp.com"

    # --- configure_oauth_session: no tokens early return (#858) ---

    @patch("mcp_atlassian.utils.oauth.logger")
    def test_configure_oauth_session_no_tokens_returns_false(self, mock_logger):
        """configure_oauth_session returns False when no tokens are available."""
        session = requests.Session()
        config = OAuthConfig(
            client_id="c",
            client_secret="s",
            redirect_uri="r",
            scope="sc",
            cloud_id="cloud-123",
        )
        # No access_token and no refresh_token

        result = configure_oauth_session(session, config)

        assert result is False
        mock_logger.warning.assert_called_once()
        assert "No access_token or refresh_token" in str(mock_logger.warning.call_args)

    @patch("mcp_atlassian.utils.oauth.logger")
    def test_configure_oauth_session_minimal_oauth_no_tokens(self, mock_logger):
        """Regression: minimal OAuth config (ATLASSIAN_OAUTH_ENABLE=true) with no
        tokens should return False with clear warning, not crash (#858)."""
        session = requests.Session()
        # Minimal config: empty client_id/secret, as created by ATLASSIAN_OAUTH_ENABLE=true
        config = OAuthConfig(
            client_id="",
            client_secret="",
            redirect_uri="",
            scope="",
        )

        result = configure_oauth_session(session, config)

        assert result is False
        assert "Authorization" not in session.headers
        mock_logger.warning.assert_called_once()
        assert "per-request auth" in str(mock_logger.warning.call_args)

    # --- _save_tokens includes base_url ---

    @patch("keyring.set_password")
    @patch.object(OAuthConfig, "_save_tokens_to_file")
    def test_save_tokens_includes_base_url(self, mock_save_file, mock_set_pw):
        """DC config _save_tokens includes base_url in stored data."""
        config = self._make_dc_config(
            access_token="tok",
            refresh_token="ref",
            expires_at=999.0,
        )
        config._save_tokens()

        token_json = mock_set_pw.call_args[0][2]
        data = json.loads(token_json)
        assert data["base_url"] == self.DC_BASE_URL


class TestTokenFilePermissionsRegression:
    """Only the account saving the fallback file may read it."""

    @pytest.mark.security_regression
    def test_saved_token_file_is_not_group_or_world_readable(self, tmp_path) -> None:
        config = TestTokenFileAtomicWrite._config("refresh-token")
        with patch("mcp_atlassian.utils.oauth.Path.home", return_value=tmp_path):
            old_umask = os.umask(0o022)
            try:
                config._save_tokens_to_file()
            finally:
                os.umask(old_umask)

        path = tmp_path / ".mcp-atlassian" / "oauth-test-client-id.json"
        assert path.is_file()
        if os.name != "nt":
            assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            return

        import win32api
        import win32security as security

        token = security.OpenProcessToken(
            win32api.GetCurrentProcess(), security.TOKEN_QUERY
        )
        try:
            user, _ = security.GetTokenInformation(token, security.TokenUser)
        finally:
            token.Close()
        descriptor = security.GetNamedSecurityInfo(
            str(path), security.SE_FILE_OBJECT, security.DACL_SECURITY_INFORMATION
        )
        assert descriptor.GetSecurityDescriptorControl()[0] & security.SE_DACL_PROTECTED
        acl = descriptor.GetSecurityDescriptorDacl()
        assert acl.GetAceCount() == 1
        (kind, flags), _, trustee = acl.GetAce(0)
        assert kind == security.ACCESS_ALLOWED_ACE_TYPE
        assert flags == 0
        assert trustee == user

    @pytest.mark.security_regression
    @pytest.mark.parametrize(
        "problem", [None, "unprotected", "missing", "extra", "wrong_user"]
    )
    def test_windows_checks_acl_before_write(self, tmp_path, problem):
        """A filesystem ignoring the DACL must never receive token bytes."""
        from mcp_atlassian.utils import oauth

        modules = {
            name: MagicMock()
            for name in ("msvcrt", "win32api", "win32con", "win32file", "win32security")
        }
        security = modules["win32security"]
        security.GetTokenInformation.return_value = ("user", 0)
        security.ConvertSidToStringSid.return_value = "S-1-5-21-123"
        security.SE_DACL_PROTECTED = 0x1000
        security.ACCESS_ALLOWED_ACE_TYPE = 0
        descriptor = security.GetSecurityInfo.return_value
        descriptor.GetSecurityDescriptorControl.return_value = (
            0 if problem == "unprotected" else security.SE_DACL_PROTECTED,
            1,
        )
        if problem == "missing":
            descriptor.GetSecurityDescriptorDacl.return_value = None
        else:
            acl = descriptor.GetSecurityDescriptorDacl.return_value
            acl.GetAceCount.return_value = 2 if problem == "extra" else 1
            trustee = "other" if problem == "wrong_user" else "user"
            acl.GetAce.return_value = ((0, 0), 0, trustee)

        directory = tmp_path / ".mcp-atlassian"
        directory.mkdir()
        previous = directory / "oauth-test-client-id.json"
        previous.write_text("previous")
        config = TestTokenFileAtomicWrite._config("new")
        handle = modules["win32file"].CreateFile.return_value
        if problem is None:

            def open_verified_file(*args):
                path = modules["win32file"].CreateFile.call_args.args[0]
                return os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)

            modules["msvcrt"].open_osfhandle.side_effect = open_verified_file
        with (
            patch.dict(sys.modules, modules),
            patch.object(oauth.Path, "home", return_value=tmp_path),
            patch.object(oauth, "os", wraps=os) as windows,
            patch.object(oauth.json, "dump", wraps=json.dump) as dump,
        ):
            windows.name = "nt"
            windows.O_BINARY = 0
            config._save_tokens_to_file()
        security.ConvertStringSecurityDescriptorToSecurityDescriptor.assert_called_once_with(
            "O:S-1-5-21-123D:P(A;;FA;;;S-1-5-21-123)", security.SDDL_REVISION_1
        )
        if problem is None:
            handle.Detach.assert_called_once()
            assert json.loads(previous.read_text())["refresh_token"] == "new"
        else:
            handle.Close.assert_called_once()
            modules["msvcrt"].open_osfhandle.assert_not_called()
            dump.assert_not_called()
            assert previous.read_text() == "previous"
        assert list(directory.iterdir()) == [previous]


class TestTokenFileAtomicWrite:
    """The fallback token file is replaced in one step, never rewritten in place.

    ``_save_tokens_to_file`` used to open the existing file with ``O_TRUNC``
    and then write the JSON. A write that failed or was interrupted part way
    left an empty or cut-off file, and ``_load_tokens_from_file`` then found no
    tokens. Atlassian rotates refresh tokens, so the stored one is the only one
    that still works.
    """

    @staticmethod
    def _config(refresh_token: str) -> OAuthConfig:
        return OAuthConfig(
            client_id="test-client-id",
            client_secret="test-client-secret",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work",
            cloud_id="test-cloud-id",
            refresh_token=refresh_token,
            access_token="access-token",
            expires_at=1234567890,
        )

    def test_failed_write_keeps_the_previous_tokens(self, tmp_path: Path) -> None:
        """A write that fails part way leaves the old file intact."""
        token_dir = tmp_path / ".mcp-atlassian"

        def dump_then_fail(data: Any, fp: IO[str], *args: Any, **kwargs: Any) -> None:
            fp.write('{"refresh_token": "new-ref')
            fp.flush()
            raise OSError(28, "No space left on device")

        with patch("mcp_atlassian.utils.oauth.Path.home", return_value=tmp_path):
            self._config("old-refresh-token")._save_tokens_to_file()
            with patch("mcp_atlassian.utils.oauth.json.dump", dump_then_fail):
                self._config("new-refresh-token")._save_tokens_to_file()
            loaded = OAuthConfig._load_tokens_from_file("test-client-id")

        assert loaded["refresh_token"] == "old-refresh-token"
        assert [p.name for p in token_dir.iterdir()] == ["oauth-test-client-id.json"]

    def test_successful_write_replaces_the_tokens(self, tmp_path: Path) -> None:
        """A new save replaces the old tokens and leaves no temporary file."""
        token_dir = tmp_path / ".mcp-atlassian"

        with patch("mcp_atlassian.utils.oauth.Path.home", return_value=tmp_path):
            self._config("old-refresh-token")._save_tokens_to_file()
            self._config("new-refresh-token")._save_tokens_to_file()
            loaded = OAuthConfig._load_tokens_from_file("test-client-id")

        assert loaded["refresh_token"] == "new-refresh-token"
        assert [p.name for p in token_dir.iterdir()] == ["oauth-test-client-id.json"]

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
    def test_saved_file_is_owner_read_write_under_strict_umask(
        self, tmp_path: Path
    ) -> None:
        """A strict umask does not leave the token file unreadable by its owner."""
        token_path = tmp_path / ".mcp-atlassian" / "oauth-test-client-id.json"

        old_umask = os.umask(0o477)
        try:
            with patch("mcp_atlassian.utils.oauth.Path.home", return_value=tmp_path):
                self._config("refresh-token")._save_tokens_to_file()
        finally:
            os.umask(old_umask)

        assert stat.S_IMODE(token_path.stat().st_mode) == 0o600

    def test_file_is_never_truncated_in_place(self, tmp_path: Path) -> None:
        """Readers never see the token file empty while a save is running."""
        token_path = tmp_path / ".mcp-atlassian" / "oauth-test-client-id.json"
        seen_during_write: list[str] = []

        real_dump = json.dump

        def dump_and_peek(data: Any, fp: IO[str], *args: Any, **kwargs: Any) -> None:
            seen_during_write.append(token_path.read_text())
            real_dump(data, fp, *args, **kwargs)

        with patch("mcp_atlassian.utils.oauth.Path.home", return_value=tmp_path):
            self._config("old-refresh-token")._save_tokens_to_file()
            with patch("mcp_atlassian.utils.oauth.json.dump", dump_and_peek):
                self._config("new-refresh-token")._save_tokens_to_file()

        assert len(seen_during_write) == 1
        assert json.loads(seen_during_write[0])["refresh_token"] == (
            "old-refresh-token"
        )
        assert json.loads(token_path.read_text())["refresh_token"] == (
            "new-refresh-token"
        )

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing rules")
    def test_save_waits_for_a_reader_holding_the_file_open(
        self, tmp_path: Path
    ) -> None:
        """On Windows a brief reader no longer makes the new tokens get dropped."""
        import threading

        token_path = tmp_path / ".mcp-atlassian" / "oauth-test-client-id.json"
        reader_has_file = threading.Event()

        def hold_file_open() -> None:
            with open(token_path):
                reader_has_file.set()
                time.sleep(0.15)

        with patch("mcp_atlassian.utils.oauth.Path.home", return_value=tmp_path):
            self._config("old-refresh-token")._save_tokens_to_file()
            reader = threading.Thread(target=hold_file_open)
            reader.start()
            assert reader_has_file.wait(5)
            self._config("new-refresh-token")._save_tokens_to_file()
            reader.join()
            loaded = OAuthConfig._load_tokens_from_file("test-client-id")

        assert loaded["refresh_token"] == "new-refresh-token"

    def test_replace_is_retried_while_windows_reports_the_file_in_use(
        self, tmp_path: Path
    ) -> None:
        """Windows sharing violations are retried before the save gives up."""
        real_replace = os.replace
        calls: list[str] = []

        def busy_twice(src: str, dst: Path) -> None:
            calls.append(src)
            if len(calls) <= 2:
                raise PermissionError(13, "file in use")
            real_replace(src, dst)

        with (
            patch("mcp_atlassian.utils.oauth.Path.home", return_value=tmp_path),
            patch("mcp_atlassian.utils.oauth.sys.platform", "win32"),
            patch("mcp_atlassian.utils.oauth.time.sleep") as sleep,
        ):
            self._config("old-refresh-token")._save_tokens_to_file()
            calls.clear()
            with patch("mcp_atlassian.utils.oauth.os.replace", busy_twice):
                self._config("new-refresh-token")._save_tokens_to_file()
            loaded = OAuthConfig._load_tokens_from_file("test-client-id")

        assert len(calls) == 3
        assert sleep.call_count == 2
        assert loaded["refresh_token"] == "new-refresh-token"

    def test_replace_permission_error_is_not_retried_off_windows(
        self, tmp_path: Path
    ) -> None:
        """Elsewhere a PermissionError is permanent: fail once, keep the old file."""
        token_dir = tmp_path / ".mcp-atlassian"
        replace = MagicMock(side_effect=PermissionError(13, "denied"))

        with (
            patch("mcp_atlassian.utils.oauth.Path.home", return_value=tmp_path),
            patch("mcp_atlassian.utils.oauth.sys.platform", "linux"),
            patch("mcp_atlassian.utils.oauth.time.sleep") as sleep,
        ):
            self._config("old-refresh-token")._save_tokens_to_file()
            with patch("mcp_atlassian.utils.oauth.os.replace", replace):
                self._config("new-refresh-token")._save_tokens_to_file()
            loaded = OAuthConfig._load_tokens_from_file("test-client-id")

        replace.assert_called_once()
        sleep.assert_not_called()
        assert loaded["refresh_token"] == "old-refresh-token"
        assert [p.name for p in token_dir.iterdir()] == ["oauth-test-client-id.json"]


class TestOAuthConfigReprDoesNotLeakSecrets:
    """A config object's default repr/str must not surface its secrets --
    it's a prime candidate to end up in a debug log line, an
    uncaught-exception traceback, or a test-assertion diff."""

    @pytest.mark.security_regression
    def test_oauth_config_repr(self):
        config = OAuthConfig(
            client_id="cid",
            client_secret="oauth-client-secret-SECRET",
            redirect_uri="https://example.com/callback",
            scope="read:jira-work",
            refresh_token="oauth-refresh-token-SECRET",
            access_token="oauth-access-token-SECRET",
        )

        rendered = repr(config)

        assert "oauth-client-secret-SECRET" not in rendered
        assert "oauth-refresh-token-SECRET" not in rendered
        assert "oauth-access-token-SECRET" not in rendered
        # Non-secret fields must still render normally.
        assert "cid" in rendered

    @pytest.mark.security_regression
    def test_byo_access_token_oauth_config_repr(self):
        config = BYOAccessTokenOAuthConfig(
            access_token="byo-access-token-SECRET",
            cloud_id="cloud-id",
        )

        rendered = repr(config)

        assert "byo-access-token-SECRET" not in rendered
        assert "cloud-id" in rendered
