"""Tests for the OAuth setup utilities."""

import io
import json
from pathlib import Path
from unittest.mock import MagicMock, call, patch
from urllib.parse import parse_qs, urlparse

import pytest
import yaml

from mcp_atlassian.utils.oauth_setup import (
    CallbackHandler,
    OAuthSetupArgs,
    parse_redirect_uri,
    run_oauth_flow,
    run_oauth_setup,
)
from tests.utils.assertions import assert_config_contains
from tests.utils.base import BaseAuthTest
from tests.utils.mocks import MockEnvironment, MockOAuthServer


def test_oauth_setup_args_repr_does_not_leak_client_secret():
    """OAuthSetupArgs' client_secret must not appear in its repr/str.

    This dataclass is a prime candidate to end up in a debug log line or an
    uncaught-exception traceback, either of which would otherwise leak a
    real OAuth client secret.
    """
    args = OAuthSetupArgs(
        client_id="client-id",
        client_secret="client-secret-SECRET",
        redirect_uri="http://localhost:8080/callback",
        scope="read:jira-work",
    )

    text = repr(args)

    assert "client-secret-SECRET" not in text
    assert "client-id" in text
    assert "read:jira-work" in text


class TestCallbackHandlerLogic:
    """Tests for URL parsing logic."""

    @pytest.mark.parametrize(
        "path,expected_params",
        [
            (
                "/callback?code=test-auth-code&state=test-state",
                {"code": ["test-auth-code"], "state": ["test-state"]},
            ),
            (
                "/callback?error=access_denied&error_description=User+denied+access",
                {"error": ["access_denied"]},
            ),
            ("/callback?state=test-state", {"state": ["test-state"]}),
            ("/callback", {}),
        ],
    )
    def test_url_parsing(self, path, expected_params):
        """Test URL parsing for various callback scenarios."""
        query = urlparse(path).query
        params = parse_qs(query)

        for key, expected_values in expected_params.items():
            assert key in params
            assert params[key] == expected_values


class TestCallbackHandlerXssRegression:
    """Regression (GHSA-g2r2) — reflected XSS in the OAuth callback page.

    ``CallbackHandler._send_response`` used to interpolate the caller-supplied
    ``message`` straight into the HTML body (``<p>{message}</p>``). For the error
    branch that message is built from the attacker-controlled ``error`` query
    parameter, so a crafted ``?error=<script>…`` rendered executable markup in the
    victim's browser. This test asserts the secure outcome: the payload is
    HTML-escaped in the rendered page.
    """

    @pytest.mark.security_regression
    def test_send_response_escapes_html_in_message(self) -> None:
        """A ``<script>`` payload in the callback message must not be reflected raw."""
        handler = CallbackHandler.__new__(CallbackHandler)
        # _send_response only touches these members — stub them so no real socket
        # I/O happens and we can capture the rendered HTML body.
        handler.wfile = io.BytesIO()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()

        payload = "<script>alert('xss-g2r2')</script>"
        handler._send_response(f"Authorization failed: {payload}")

        body = handler.wfile.getvalue().decode()
        assert payload not in body, (
            "attacker-controlled callback message must be HTML-escaped, "
            "not reflected as raw executable markup"
        )


def _make_handler(path: str) -> CallbackHandler:
    """Build a CallbackHandler for ``path`` without a real socket."""
    handler = CallbackHandler.__new__(CallbackHandler)
    handler.path = path
    handler.wfile = io.BytesIO()
    handler.send_response = MagicMock()
    handler.send_header = MagicMock()
    handler.end_headers = MagicMock()
    return handler


class TestCallbackHandlerStateBinding:
    """Callbacks that do not carry the running flow's state are ignored."""

    @pytest.fixture(autouse=True)
    def reset_oauth_state(self):
        import mcp_atlassian.utils.oauth_setup as oauth_module

        oauth_module.authorization_code = None
        oauth_module.authorization_state = None
        oauth_module.callback_received = False
        oauth_module.callback_error = None
        oauth_module.expected_state = "expected-state"
        yield
        oauth_module.expected_state = None

    @pytest.mark.parametrize(
        "path",
        [
            "/callback?code=attacker-code&state=wrong",
            "/callback?code=attacker-code",
            "/callback?error=access_denied&state=wrong",
            "/callback?error=access_denied",
        ],
    )
    def test_callback_without_matching_state_is_ignored(self, path) -> None:
        import mcp_atlassian.utils.oauth_setup as oauth_module

        handler = _make_handler(path)
        handler.do_GET()

        handler.send_response.assert_called_once_with(400)
        assert oauth_module.callback_received is False
        assert oauth_module.authorization_code is None
        assert oauth_module.callback_error is None

    def test_callback_with_matching_state_is_recorded(self) -> None:
        import mcp_atlassian.utils.oauth_setup as oauth_module

        handler = _make_handler("/callback?code=real-code&state=expected-state")
        handler.do_GET()

        handler.send_response.assert_called_once_with(200)
        assert oauth_module.callback_received is True
        assert oauth_module.authorization_code == "real-code"
        assert oauth_module.authorization_state == "expected-state"

    def test_callback_is_ignored_when_no_flow_is_running(self) -> None:
        import mcp_atlassian.utils.oauth_setup as oauth_module

        oauth_module.expected_state = None
        handler = _make_handler("/callback?code=real-code&state=expected-state")
        handler.do_GET()

        assert oauth_module.callback_received is False


class TestCallbackServerBinding:
    """The callback server listens on loopback only."""

    @pytest.mark.usefixtures("loopback_server")
    def test_start_callback_server_binds_loopback(self) -> None:
        from mcp_atlassian.utils import oauth_setup

        httpd = oauth_setup.start_callback_server(0)
        try:
            assert httpd.server_address[0] == "127.0.0.1"
        finally:
            httpd.shutdown()
            httpd.server_close()


class TestAuthorizationUrlLogging:
    """The authorization URL carries the CSRF state and stays out of logs."""

    def test_run_oauth_flow_logs_authorization_url_without_query(
        self, caplog, capsys
    ) -> None:
        import mcp_atlassian.utils.oauth_setup as oauth_module

        auth_url = "https://auth.atlassian.com/authorize?client_id=c&state=SECRET-STATE"
        with (
            patch("mcp_atlassian.utils.oauth_setup.OAuthConfig") as mock_config,
            patch("mcp_atlassian.utils.oauth_setup.webbrowser.open"),
            patch(
                "mcp_atlassian.utils.oauth_setup.wait_for_callback",
                return_value=False,
            ),
            patch("mcp_atlassian.utils.oauth_setup.start_callback_server"),
            caplog.at_level("DEBUG", logger="mcp-atlassian.oauth-setup"),
        ):
            mock_config.return_value.get_authorization_url.return_value = auth_url
            assert (
                oauth_module.run_oauth_flow(
                    OAuthSetupArgs(
                        client_id="c",
                        client_secret="s",
                        redirect_uri="http://localhost:8080/callback",
                        scope="read:jira-work",
                    )
                )
                is False
            )

        assert "SECRET-STATE" not in caplog.text
        assert "https://auth.atlassian.com/authorize" in caplog.text
        assert auth_url in capsys.readouterr().err


class TestRedirectUriParsing:
    """Tests for redirect URI parsing functionality."""

    @pytest.mark.parametrize(
        "redirect_uri,expected_hostname,expected_port",
        [
            ("http://localhost:8080/callback", "localhost", 8080),
            ("https://example.com:9443/callback", "example.com", 9443),
            ("http://localhost/callback", "localhost", 80),
            ("https://example.com/callback", "example.com", 443),
            ("http://127.0.0.1:3000/callback", "127.0.0.1", 3000),
            ("https://secure.domain.com:8443/auth", "secure.domain.com", 8443),
        ],
    )
    def test_parse_redirect_uri(self, redirect_uri, expected_hostname, expected_port):
        """Test redirect URI parsing for various formats."""
        hostname, port = parse_redirect_uri(redirect_uri)
        assert hostname == expected_hostname
        assert port == expected_port


class TestOAuthFlow:
    """Tests for OAuth flow orchestration."""

    @pytest.fixture(autouse=True)
    def reset_oauth_state(self):
        """Reset OAuth global state before each test."""
        import mcp_atlassian.utils.oauth_setup as oauth_module

        oauth_module.authorization_code = None
        oauth_module.authorization_state = None
        oauth_module.callback_received = False
        oauth_module.callback_error = None

    def test_run_oauth_flow_success_localhost(self):
        """Test successful OAuth flow with localhost redirect."""
        with MockOAuthServer.mock_oauth_flow() as mocks:
            with (
                patch(
                    "mcp_atlassian.utils.oauth_setup.OAuthConfig"
                ) as mock_oauth_config,
                patch("mcp_atlassian.utils.oauth_setup.wait_for_callback") as mock_wait,
                patch(
                    "mcp_atlassian.utils.oauth_setup.start_callback_server"
                ) as mock_start_server,
            ):
                # Setup global state after callback
                def setup_callback_state():
                    import mcp_atlassian.utils.oauth_setup as oauth_module

                    oauth_module.authorization_code = "test-auth-code"
                    oauth_module.authorization_state = "test-state-token"
                    return True

                mock_wait.side_effect = setup_callback_state
                mock_httpd = MagicMock()
                mock_start_server.return_value = mock_httpd

                # Setup OAuth config mock
                mock_config = MagicMock()
                mock_config.exchange_code_for_tokens.return_value = True
                mock_config.client_id = "test-client-id"
                mock_config.client_secret = "test-client-secret"
                mock_config.redirect_uri = "http://localhost:8080/callback"
                mock_config.scope = "read:jira-work"
                mock_config.cloud_id = "test-cloud-id"
                mock_config.access_token = "test-access-token"
                mock_config.refresh_token = "test-refresh-token"
                mock_oauth_config.return_value = mock_config

                args = OAuthSetupArgs(
                    client_id="test-client-id",
                    client_secret="test-client-secret",
                    redirect_uri="http://localhost:8080/callback",
                    scope="read:jira-work",
                )

                result = run_oauth_flow(args)

                assert result is True
                assert mock_start_server.call_args_list == [
                    call(8080),
                    call(8080, "::1"),
                ]
                mocks["browser"].assert_called_once()
                mock_config.exchange_code_for_tokens.assert_called_once_with(
                    "test-auth-code"
                )
                assert mock_httpd.shutdown.call_count == 2

    def test_run_oauth_flow_success_external_redirect(self):
        """Test successful OAuth flow with external redirect URI."""
        with MockOAuthServer.mock_oauth_flow() as mocks:
            with (
                patch(
                    "mcp_atlassian.utils.oauth_setup.OAuthConfig"
                ) as mock_oauth_config,
                patch("mcp_atlassian.utils.oauth_setup.wait_for_callback") as mock_wait,
                patch(
                    "mcp_atlassian.utils.oauth_setup.start_callback_server"
                ) as mock_start_server,
            ):
                # Setup callback state
                def setup_callback_state():
                    import mcp_atlassian.utils.oauth_setup as oauth_module

                    oauth_module.authorization_code = "test-auth-code"
                    oauth_module.authorization_state = "test-state-token"
                    return True

                mock_wait.side_effect = setup_callback_state

                mock_config = MagicMock()
                mock_config.exchange_code_for_tokens.return_value = True
                mock_config.client_id = "test-client-id"
                mock_config.client_secret = "test-client-secret"
                mock_config.redirect_uri = "https://example.com/callback"
                mock_config.scope = "read:jira-work"
                mock_config.cloud_id = "test-cloud-id"
                mock_config.access_token = "test-access-token"
                mock_config.refresh_token = "test-refresh-token"
                mock_oauth_config.return_value = mock_config

                args = OAuthSetupArgs(
                    client_id="test-client-id",
                    client_secret="test-client-secret",
                    redirect_uri="https://example.com/callback",
                    scope="read:jira-work",
                )

                result = run_oauth_flow(args)

                assert result is True
                mock_start_server.assert_not_called()  # No local server for external redirect
                mocks["browser"].assert_called_once()
                mock_config.exchange_code_for_tokens.assert_called_once_with(
                    "test-auth-code"
                )

    def test_run_oauth_flow_server_start_failure(self):
        """Test OAuth flow when server fails to start."""
        with MockOAuthServer.mock_oauth_flow() as mocks:
            with patch(
                "mcp_atlassian.utils.oauth_setup.start_callback_server"
            ) as mock_start_server:
                mock_start_server.side_effect = OSError("Port already in use")

                args = OAuthSetupArgs(
                    client_id="test-client-id",
                    client_secret="test-client-secret",
                    redirect_uri="http://localhost:8080/callback",
                    scope="read:jira-work",
                )

                result = run_oauth_flow(args)
                assert result is False
                mocks["browser"].assert_not_called()

    @pytest.mark.parametrize(
        "failure_condition,expected_result",
        [
            ("timeout", False),
            ("state_mismatch", False),
            ("token_exchange_failure", False),
        ],
    )
    def test_run_oauth_flow_failures(self, failure_condition, expected_result):
        """Test OAuth flow failure scenarios."""
        with MockOAuthServer.mock_oauth_flow() as mocks:
            with (
                patch(
                    "mcp_atlassian.utils.oauth_setup.OAuthConfig"
                ) as mock_oauth_config,
                patch("mcp_atlassian.utils.oauth_setup.wait_for_callback") as mock_wait,
                patch(
                    "mcp_atlassian.utils.oauth_setup.start_callback_server"
                ) as mock_start_server,
            ):
                mock_httpd = MagicMock()
                mock_start_server.return_value = mock_httpd
                mock_config = MagicMock()
                mock_oauth_config.return_value = mock_config

                if failure_condition == "timeout":
                    mock_wait.return_value = False
                elif failure_condition == "state_mismatch":

                    def setup_mismatched_state():
                        import mcp_atlassian.utils.oauth_setup as oauth_module

                        oauth_module.authorization_code = "test-auth-code"
                        oauth_module.authorization_state = "wrong-state"
                        return True

                    mock_wait.side_effect = setup_mismatched_state
                elif failure_condition == "token_exchange_failure":

                    def setup_callback_state():
                        import mcp_atlassian.utils.oauth_setup as oauth_module

                        oauth_module.authorization_code = "test-auth-code"
                        oauth_module.authorization_state = "test-state-token"
                        return True

                    mock_wait.side_effect = setup_callback_state
                    mock_config.exchange_code_for_tokens.return_value = False

                args = OAuthSetupArgs(
                    client_id="test-client-id",
                    client_secret="test-client-secret",
                    redirect_uri="http://localhost:8080/callback",
                    scope="read:jira-work",
                )

                result = run_oauth_flow(args)
                assert result == expected_result
                assert mock_httpd.shutdown.call_count == 2


class TestInteractiveSetup(BaseAuthTest):
    """Tests for the interactive OAuth setup wizard."""

    @pytest.mark.parametrize(
        "env_scope",
        [
            None,
            "",
            "  ",
            "read:jira-work offline_access",
            "read:confluence-user search:confluence read:page:confluence "
            "read:space:confluence offline_access",
        ],
    )
    def test_authorization_preserves_scopes(self, env_scope: str | None) -> None:
        inputs = ["id", "secret", "https://example.org/cb", ""]
        with (
            MockEnvironment.clean_env() as env,
            patch("builtins.input", side_effect=inputs),
            patch("mcp_atlassian.utils.oauth_setup.webbrowser.open") as browser,
            patch(
                "mcp_atlassian.utils.oauth_setup.wait_for_callback", return_value=False
            ),
        ):
            if env_scope is not None:
                env["ATLASSIAN_OAUTH_SCOPE"] = env_scope
            run_oauth_setup()
            query = parse_qs(urlparse(browser.call_args.args[0]).query)
            expected = (env_scope or "").strip() or (
                "read:jira-work write:jira-work "
                "read:confluence-space.summary offline_access"
            )
            assert query["scope"] == [expected]

    def test_helm_keeps_existing_scopes(self) -> None:
        values = Path(__file__).resolve().parents[3] / "helm" / "values.yaml"
        scope = yaml.safe_load(values.read_text(encoding="utf-8"))["oauth"]["scope"]
        assert scope.split() == [
            "read:jira-work",
            "write:jira-work",
            "read:confluence-content.all",
            "write:confluence-content",
            "offline_access",
        ]

    def test_run_oauth_setup_with_env_vars(self):
        """Test interactive setup using environment variables."""
        with MockEnvironment.oauth_env() as env_vars:
            with (
                patch("builtins.input", side_effect=["", "", "", ""]),
                patch(
                    "mcp_atlassian.utils.oauth_setup.run_oauth_flow", return_value=True
                ) as mock_flow,
            ):
                result = run_oauth_setup()

                assert result == 0
                mock_flow.assert_called_once()
                args = mock_flow.call_args[0][0]
                assert_config_contains(
                    vars(args),
                    client_id=env_vars["ATLASSIAN_OAUTH_CLIENT_ID"],
                    client_secret=env_vars["ATLASSIAN_OAUTH_CLIENT_SECRET"],
                    scope=env_vars["ATLASSIAN_OAUTH_SCOPE"],
                )

    @pytest.mark.parametrize(
        "input_values,expected_result",
        [
            (
                [
                    "user-client-id",
                    "user-secret",
                    "http://localhost:9000/callback",
                    "read:jira-work",
                ],
                0,
            ),
            (["", "client-secret", "", ""], 1),  # Missing client ID
            (["client-id", "", "", ""], 1),  # Missing client secret
        ],
    )
    def test_run_oauth_setup_user_input(self, input_values, expected_result):
        """Test interactive setup with various user inputs."""
        with MockEnvironment.clean_env():
            with (
                patch("builtins.input", side_effect=input_values),
                patch(
                    "mcp_atlassian.utils.oauth_setup.run_oauth_flow", return_value=True
                ) as mock_flow,
            ):
                result = run_oauth_setup()
                assert result == expected_result

                if expected_result == 0:
                    mock_flow.assert_called_once()
                    assert mock_flow.call_args.args[0].scope == input_values[-1]
                else:
                    mock_flow.assert_not_called()

    def test_run_oauth_setup_flow_failure(self):
        """Test interactive setup when OAuth flow fails."""
        with MockEnvironment.clean_env():
            with (
                patch(
                    "builtins.input", side_effect=["client-id", "client-secret", "", ""]
                ),
                patch(
                    "mcp_atlassian.utils.oauth_setup.run_oauth_flow", return_value=False
                ),
            ):
                result = run_oauth_setup()
                assert result == 1


class TestOAuthSetupArgs:
    """Tests for the OAuthSetupArgs dataclass."""

    def test_oauth_setup_args_creation(self):
        """Test OAuthSetupArgs dataclass creation."""
        args = OAuthSetupArgs(
            client_id="test-id",
            client_secret="test-secret",
            redirect_uri="http://localhost:8080/callback",
            scope="read:jira-work",
        )

        expected_config = {
            "client_id": "test-id",
            "client_secret": "test-secret",
            "redirect_uri": "http://localhost:8080/callback",
            "scope": "read:jira-work",
        }
        assert_config_contains(vars(args), **expected_config)


class TestConfigurationGeneration:
    """Tests for configuration output functionality."""

    def test_configuration_serialization(self):
        """Test JSON configuration serialization."""
        test_config = {
            "client_id": "test-id",
            "client_secret": "test-secret",
            "redirect_uri": "http://localhost:8080/callback",
            "scope": "read:jira-work",
            "cloud_id": "test-cloud-id",
        }

        json_str = json.dumps(test_config, indent=4)
        assert "test-id" in json_str
        assert "test-cloud-id" in json_str

        # Verify it can be parsed back
        parsed = json.loads(json_str)
        assert_config_contains(parsed, **test_config)
