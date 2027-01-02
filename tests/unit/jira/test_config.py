"""Tests for the Jira config module."""

import dataclasses
import logging
import os
from unittest.mock import patch

import pytest

from mcp_atlassian.jira.config import JiraConfig
from mcp_atlassian.utils.oauth import OAuthConfig
from mcp_atlassian.utils.proxy import DEFAULT_PROXY_WPAD_URL


def test_from_env_basic_auth():
    """Test that from_env correctly loads basic auth configuration."""
    with patch.dict(
        os.environ,
        {
            "JIRA_URL": "https://test.atlassian.net",
            "JIRA_USERNAME": "test_username",
            "JIRA_API_TOKEN": "test_token",
        },
        clear=True,
    ):
        config = JiraConfig.from_env()
        assert config.url == "https://test.atlassian.net"
        assert config.auth_type == "basic"
        assert config.username == "test_username"
        assert config.api_token == "test_token"
        assert config.personal_token is None
        assert config.ssl_verify is True


def test_from_env_token_auth():
    """Test that from_env correctly loads token auth configuration."""
    with patch.dict(
        os.environ,
        {
            "JIRA_URL": "https://jira.example.com",
            "JIRA_PERSONAL_TOKEN": "test_personal_token",
            "JIRA_SSL_VERIFY": "false",
        },
        clear=True,
    ):
        config = JiraConfig.from_env()
        assert config.url == "https://jira.example.com"
        assert config.auth_type == "pat"
        assert config.username is None
        assert config.api_token is None
        assert config.personal_token == "test_personal_token"
        assert config.ssl_verify is False


def test_from_env_missing_url():
    """Test that from_env raises ValueError when URL is missing."""
    original_env = os.environ.copy()
    try:
        os.environ.clear()
        with pytest.raises(
            ValueError, match="Missing required JIRA_URL environment variable"
        ):
            JiraConfig.from_env()
    finally:
        # Restore original environment
        os.environ.clear()
        os.environ.update(original_env)


def test_from_env_missing_cloud_auth():
    """Test that from_env raises ValueError when cloud auth credentials are missing."""
    with patch.dict(
        os.environ,
        {
            "JIRA_URL": "https://test.atlassian.net",  # Cloud URL
        },
        clear=True,
    ):
        with pytest.raises(
            ValueError,
            match="Cloud authentication requires JIRA_USERNAME and JIRA_API_TOKEN",
        ):
            JiraConfig.from_env()


def test_from_env_missing_server_auth():
    """Test that from_env raises ValueError when server auth credentials are missing."""
    with patch.dict(
        os.environ,
        {
            "JIRA_URL": "https://jira.example.com",  # Server URL
        },
        clear=True,
    ):
        with pytest.raises(
            ValueError,
            match="Server/Data Center authentication requires JIRA_PERSONAL_TOKEN",
        ):
            JiraConfig.from_env()


def test_is_cloud():
    """Test that is_cloud property returns correct value."""
    # Arrange & Act - Cloud URL
    config = JiraConfig(
        url="https://example.atlassian.net",
        auth_type="basic",
        username="test",
        api_token="test",
    )

    # Assert
    assert config.is_cloud is True

    # Arrange & Act - Server URL
    config = JiraConfig(
        url="https://jira.example.com",
        auth_type="pat",
        personal_token="test",
    )

    # Assert
    assert config.is_cloud is False

    # Arrange & Act - Localhost URL (Data Center/Server)
    config = JiraConfig(
        url="http://localhost:8080",
        auth_type="pat",
        personal_token="test",
    )

    # Assert
    assert config.is_cloud is False

    # Arrange & Act - IP localhost URL (Data Center/Server)
    config = JiraConfig(
        url="http://127.0.0.1:8080",
        auth_type="pat",
        personal_token="test",
    )

    # Assert
    assert config.is_cloud is False


def test_from_env_proxy_settings():
    """Test that from_env correctly loads proxy environment variables."""
    with patch.dict(
        os.environ,
        {
            "JIRA_URL": "https://test.atlassian.net",
            "JIRA_USERNAME": "test_username",
            "JIRA_API_TOKEN": "test_token",
            "HTTP_PROXY": "http://proxy.example.com:8080",
            "HTTPS_PROXY": "https://proxy.example.com:8443",
            "SOCKS_PROXY": "socks5://user:pass@proxy.example.com:1080",
            "NO_PROXY": "localhost,127.0.0.1",
            "ATLASSIAN_PROXY_WPAD_ENABLE": "true",
        },
        clear=True,
    ):
        config = JiraConfig.from_env()
        assert config.http_proxy == "http://proxy.example.com:8080"
        assert config.https_proxy == "https://proxy.example.com:8443"
        assert config.socks_proxy == "socks5://user:pass@proxy.example.com:1080"
        assert config.no_proxy == "localhost,127.0.0.1"
        assert config.proxy_wpad_enable is True
        assert config.proxy_wpad_url == DEFAULT_PROXY_WPAD_URL

    # Service-specific overrides
    with patch.dict(
        os.environ,
        {
            "JIRA_URL": "https://test.atlassian.net",
            "JIRA_USERNAME": "test_username",
            "JIRA_API_TOKEN": "test_token",
            "JIRA_HTTP_PROXY": "http://jira-proxy.example.com:8080",
            "JIRA_HTTPS_PROXY": "https://jira-proxy.example.com:8443",
            "JIRA_SOCKS_PROXY": "socks5://user:pass@jira-proxy.example.com:1080",
            "JIRA_NO_PROXY": "localhost,127.0.0.1,.internal.example.com",
            "ATLASSIAN_PROXY_WPAD_ENABLE": "true",
            "ATLASSIAN_PROXY_WPAD_URL": "http://global-wpad.example.com/wpad.dat",
            "JIRA_PROXY_WPAD_URL": "http://jira-wpad.example.com/wpad.dat",
        },
        clear=True,
    ):
        config = JiraConfig.from_env()
        assert config.http_proxy == "http://jira-proxy.example.com:8080"
        assert config.https_proxy == "https://jira-proxy.example.com:8443"
        assert config.socks_proxy == "socks5://user:pass@jira-proxy.example.com:1080"
        assert config.no_proxy == "localhost,127.0.0.1,.internal.example.com"
        assert config.proxy_wpad_enable is True
        assert config.proxy_wpad_url == "http://jira-wpad.example.com/wpad.dat"


def test_from_env_service_specific_wpad_disable_overrides_global():
    """Test Jira can opt out of globally enabled WPAD/PAC."""
    with patch.dict(
        os.environ,
        {
            "JIRA_URL": "https://test.atlassian.net",
            "JIRA_USERNAME": "test_username",
            "JIRA_API_TOKEN": "test_token",
            "ATLASSIAN_PROXY_WPAD_ENABLE": "true",
            "JIRA_PROXY_WPAD_ENABLE": "false",
            "ATLASSIAN_PROXY_WPAD_URL": "http://global-wpad.example.com/wpad.dat",
        },
        clear=True,
    ):
        config = JiraConfig.from_env()
        assert config.proxy_wpad_enable is False
        assert config.proxy_wpad_url == "http://global-wpad.example.com/wpad.dat"


def test_from_env_internal_only_projects_unset_is_noop():
    """Unset JIRA_INTERNAL_ONLY_PROJECTS must default to an empty set (no-op)."""
    with patch.dict(
        os.environ,
        {
            "JIRA_URL": "https://test.atlassian.net",
            "JIRA_USERNAME": "test_username",
            "JIRA_API_TOKEN": "test_token",
        },
        clear=True,
    ):
        config = JiraConfig.from_env()
        assert config.internal_only_projects == frozenset()


def test_from_env_internal_only_projects_empty_string_is_noop():
    """An empty JIRA_INTERNAL_ONLY_PROJECTS value must also be a no-op."""
    with patch.dict(
        os.environ,
        {
            "JIRA_URL": "https://test.atlassian.net",
            "JIRA_USERNAME": "test_username",
            "JIRA_API_TOKEN": "test_token",
            "JIRA_INTERNAL_ONLY_PROJECTS": "",
        },
        clear=True,
    ):
        config = JiraConfig.from_env()
        assert config.internal_only_projects == frozenset()


def test_from_env_internal_only_projects_basic():
    """A simple comma-separated list is parsed and upper-cased."""
    with patch.dict(
        os.environ,
        {
            "JIRA_URL": "https://test.atlassian.net",
            "JIRA_USERNAME": "test_username",
            "JIRA_API_TOKEN": "test_token",
            "JIRA_INTERNAL_ONLY_PROJECTS": "CC,help",
        },
        clear=True,
    ):
        config = JiraConfig.from_env()
        assert config.internal_only_projects == frozenset({"CC", "HELP"})


def test_from_env_internal_only_projects_malformed_tolerated():
    """Whitespace, blank entries (double/trailing commas), and mixed case
    must not raise and must be normalized away."""
    with patch.dict(
        os.environ,
        {
            "JIRA_URL": "https://test.atlassian.net",
            "JIRA_USERNAME": "test_username",
            "JIRA_API_TOKEN": "test_token",
            "JIRA_INTERNAL_ONLY_PROJECTS": "  cc , ,Help,, support ,cc",
        },
        clear=True,
    ):
        config = JiraConfig.from_env()
        assert config.internal_only_projects == frozenset({"CC", "HELP", "SUPPORT"})


@pytest.mark.parametrize(
    "raw",
    [
        "CC​",  # zero-width space
        "﻿CC",  # BOM
        "C‍C",  # zero-width joiner inside the key
        "⁠CC‌",  # word-joiner + zero-width non-joiner
    ],
    ids=["zwsp", "bom", "zwj", "wj-zwnj"],
)
def test_from_env_internal_only_projects_strips_invisible_chars(raw):
    """An invisible character must not silently leave the project unguarded.

    str.strip() does not remove these, so a key pasted from a browser or
    spreadsheet would never match its issues — and the guard would fail open
    while the operator believed the project was protected.
    """
    with patch.dict(
        os.environ,
        {
            "JIRA_URL": "https://test.atlassian.net",
            "JIRA_USERNAME": "test_username",
            "JIRA_API_TOKEN": "test_token",
            "JIRA_INTERNAL_ONLY_PROJECTS": raw,
        },
        clear=True,
    ):
        config = JiraConfig.from_env()
        assert config.internal_only_projects == frozenset({"CC"})


def test_from_env_internal_only_projects_warns_on_invalid_key(caplog):
    """An entry that cannot match any issue is surfaced, not silently dropped."""
    with patch.dict(
        os.environ,
        {
            "JIRA_URL": "https://test.atlassian.net",
            "JIRA_USERNAME": "test_username",
            "JIRA_API_TOKEN": "test_token",
            "JIRA_INTERNAL_ONLY_PROJECTS": "CC,not a key!",
        },
        clear=True,
    ):
        with caplog.at_level(logging.WARNING):
            config = JiraConfig.from_env()

    assert "CC" in config.internal_only_projects
    assert "not a key!" in caplog.text
    assert "NOT guarded" in caplog.text


def test_is_cloud_oauth_with_cloud_id():
    """Test that is_cloud returns True for OAuth with cloud_id regardless of URL."""
    from mcp_atlassian.utils.oauth import BYOAccessTokenOAuthConfig

    # OAuth with cloud_id and no URL - should be Cloud
    oauth_config = BYOAccessTokenOAuthConfig(
        cloud_id="test-cloud-id", access_token="test-token"
    )
    config = JiraConfig(
        url=None,  # URL can be None in Multi-Cloud OAuth mode
        auth_type="oauth",
        oauth_config=oauth_config,
    )
    assert config.is_cloud is True

    # OAuth with cloud_id and server URL - should still be Cloud
    config = JiraConfig(
        url="https://jira.example.com",  # Server-like URL
        auth_type="oauth",
        oauth_config=oauth_config,
    )
    assert config.is_cloud is True


def test_from_env_pat_priority_over_oauth(caplog):
    """Test that PAT takes priority over OAuth for Server/DC (fixes #824)."""
    with patch.dict(
        os.environ,
        {
            "JIRA_URL": "https://jira.example.com",  # Server/DC URL
            "JIRA_PERSONAL_TOKEN": "test_pat",
            "ATLASSIAN_OAUTH_ENABLE": "true",  # OAuth also enabled
        },
        clear=True,
    ):
        config = JiraConfig.from_env()
        assert config.auth_type == "pat"
        assert config.personal_token == "test_pat"
        # Verify warning is logged when both are configured
        assert "Both PAT and OAuth configured for Server/DC. Using PAT." in caplog.text


def test_from_env_with_client_cert():
    """Test loading config with client certificate settings from environment."""
    with patch.dict(
        "os.environ",
        {
            "JIRA_URL": "https://jira.example.com",
            "JIRA_PERSONAL_TOKEN": "test_pat",
            "JIRA_CLIENT_CERT": "/path/to/cert.pem",
            "JIRA_CLIENT_KEY": "/path/to/key.pem",
            "JIRA_CLIENT_KEY_PASSWORD": "secret",
        },
        clear=True,
    ):
        config = JiraConfig.from_env()

        assert config.url == "https://jira.example.com"
        assert config.client_cert == "/path/to/cert.pem"
        assert config.client_key == "/path/to/key.pem"
        assert config.client_key_password == "secret"


def test_from_env_without_client_cert():
    """Test loading config without client certificate settings."""
    with patch.dict(
        "os.environ",
        {
            "JIRA_URL": "https://jira.example.com",
            "JIRA_PERSONAL_TOKEN": "test_pat",
        },
        clear=True,
    ):
        config = JiraConfig.from_env()

        assert config.url == "https://jira.example.com"
        assert config.client_cert is None
        assert config.client_key is None
        assert config.client_key_password is None


def test_jira_config_timeout_from_env():
    """Test that timeout is read from JIRA_TIMEOUT env var."""
    with patch.dict(
        os.environ,
        {
            "JIRA_URL": "https://jira.example.com",
            "JIRA_PERSONAL_TOKEN": "test_pat",
            "JIRA_TIMEOUT": "120",
        },
        clear=True,
    ):
        config = JiraConfig.from_env()
        assert config.timeout == 120


def test_jira_config_timeout_default():
    """Test that timeout defaults to 75 when no env var is set."""
    with patch.dict(
        os.environ,
        {
            "JIRA_URL": "https://jira.example.com",
            "JIRA_PERSONAL_TOKEN": "test_pat",
        },
        clear=True,
    ):
        config = JiraConfig.from_env()
        assert config.timeout == 75


def test_jira_config_is_cloud_false_for_dc_oauth():
    """Test is_cloud returns False when DC OAuth is configured."""
    dc_oauth = OAuthConfig(
        client_id="c",
        client_secret="s",
        redirect_uri="r",
        scope="sc",
        base_url="https://jira.corp.com",
    )
    config = JiraConfig(
        url="https://jira.corp.com",
        auth_type="oauth",
        oauth_config=dc_oauth,
    )
    assert config.is_cloud is False


def test_jira_config_is_cloud_true_for_cloud_oauth():
    """Test is_cloud returns True when Cloud OAuth is configured."""
    cloud_oauth = OAuthConfig(
        client_id="c",
        client_secret="s",
        redirect_uri="r",
        scope="sc",
        cloud_id="cloud-123",
    )
    config = JiraConfig(
        url="https://test.atlassian.net",
        auth_type="oauth",
        oauth_config=cloud_oauth,
    )
    assert config.is_cloud is True


def test_jira_config_is_auth_configured_dc_oauth():
    """Test is_auth_configured returns True for DC OAuth with client_id + secret."""
    dc_oauth = OAuthConfig(
        client_id="c",
        client_secret="s",
        redirect_uri="r",
        scope="sc",
        base_url="https://jira.corp.com",
    )
    config = JiraConfig(
        url="https://jira.corp.com",
        auth_type="oauth",
        oauth_config=dc_oauth,
    )
    assert config.is_auth_configured() is True


def test_from_env_oauth_enable_no_url():
    """Test BYOT OAuth mode — ATLASSIAN_OAUTH_ENABLE=true without URL."""
    with patch.dict(
        os.environ,
        {"ATLASSIAN_OAUTH_ENABLE": "true"},
        clear=True,
    ):
        config = JiraConfig.from_env()
        assert config.auth_type == "oauth"
        assert config.url == ""
        assert config.is_cloud is False


def test_from_env_oauth_enable_no_url_with_cloud_id():
    """Test BYOT OAuth mode — ATLASSIAN_OAUTH_ENABLE=true with cloud_id but no URL."""
    with patch.dict(
        os.environ,
        {
            "ATLASSIAN_OAUTH_ENABLE": "true",
            "ATLASSIAN_OAUTH_CLOUD_ID": "test-cloud-id",
        },
        clear=True,
    ):
        config = JiraConfig.from_env()
        assert config.auth_type == "oauth"
        assert config.is_cloud is True


def test_from_env_oauth_enable_with_cloud_url():
    """Test BYOT OAuth mode — ATLASSIAN_OAUTH_ENABLE=true with Cloud URL."""
    with patch.dict(
        os.environ,
        {
            "ATLASSIAN_OAUTH_ENABLE": "true",
            "JIRA_URL": "https://test.atlassian.net",
        },
        clear=True,
    ):
        config = JiraConfig.from_env()
        assert config.url == "https://test.atlassian.net"
        assert config.auth_type == "oauth"
        assert config.is_cloud is True


def test_from_env_oauth_enable_with_server_url():
    """Test BYOT OAuth mode — ATLASSIAN_OAUTH_ENABLE=true with Server URL."""
    with patch.dict(
        os.environ,
        {
            "ATLASSIAN_OAUTH_ENABLE": "true",
            "JIRA_URL": "https://jira.example.com",
        },
        clear=True,
    ):
        config = JiraConfig.from_env()
        assert config.url == "https://jira.example.com"
        assert config.auth_type == "oauth"
        assert config.is_cloud is False


# ---------------------------------------------------------------------------
# mTLS client certificate auth tests
# ---------------------------------------------------------------------------


def test_from_env_cert_auth_server():
    """Test cert auth type detected when JIRA_CLIENT_CERT is set on Server/DC."""
    with patch.dict(
        os.environ,
        {
            "JIRA_URL": "https://jira.example.com",
            "JIRA_CLIENT_CERT": "/path/to/cert.pem",
        },
        clear=True,
    ):
        config = JiraConfig.from_env()
        assert config.auth_type == "cert"
        assert config.client_cert == "/path/to/cert.pem"
        assert config.is_cloud is False


def test_from_env_cert_auth_precedence():
    """PAT takes precedence over cert auth."""
    with patch.dict(
        os.environ,
        {
            "JIRA_URL": "https://jira.example.com",
            "JIRA_PERSONAL_TOKEN": "test_pat",
            "JIRA_CLIENT_CERT": "/path/to/cert.pem",
        },
        clear=True,
    ):
        config = JiraConfig.from_env()
        assert config.auth_type == "pat"


def test_is_auth_configured_cert():
    """is_auth_configured returns True for cert auth with client_cert set."""
    config = JiraConfig(
        url="https://jira.example.com",
        auth_type="cert",
        client_cert="/path/to/cert.pem",
    )
    assert config.is_auth_configured() is True


def test_is_auth_configured_cert_missing():
    """is_auth_configured returns False for cert auth without client_cert."""
    config = JiraConfig(
        url="https://jira.example.com",
        auth_type="cert",
    )
    assert config.is_auth_configured() is False


@pytest.mark.parametrize("method_name", ["from_env", "is_auth_configured"])
def test_config_methods_do_not_shadow_module_logger(method_name):
    """No method may rebind `logger` as a local.

    The module already binds `logger` to the same logger name, so a local
    `logger = logging.getLogger(...)` inside a method is redundant — and it
    makes the name local to the *entire* method, so any `logger` call that
    executes before the rebind raises UnboundLocalError. That stayed
    invisible only because the single call sat on the line right after the
    rebind; adding a second one anywhere earlier in the method broke it
    immediately.
    """
    method = getattr(JiraConfig, method_name)
    code = getattr(method, "__func__", method).__code__
    assert "logger" not in code.co_varnames, (
        f"JiraConfig.{method_name} rebinds `logger` as a local; use the "
        "module-level logger so earlier calls in the method cannot raise "
        "UnboundLocalError"
    )


# ---------------------------------------------------------------------------
# Service account (cloud_id) tests
# ---------------------------------------------------------------------------


GATEWAY = "https://api.atlassian.com/ex/jira/cloud-1"
BASIC_ENV = {"JIRA_USERNAME": "bot@example.com", "JIRA_API_TOKEN": "token"}


def test_cloud_id_is_keyword_only() -> None:
    """Calls that pass every older field by position keep their meaning."""
    fields = dataclasses.fields(JiraConfig)
    values = [f"value-{f.name}" for f in fields if not f.kw_only]

    config = JiraConfig(*values)  # type: ignore[arg-type]

    assert [f.name for f in fields if f.kw_only] == ["cloud_id"]
    assert config.internal_only_projects == "value-internal_only_projects"
    assert config.cloud_id is None
    with pytest.raises(TypeError):
        JiraConfig(*values, "cloud-1")  # type: ignore[misc]


@pytest.mark.parametrize("url", [None, "https://company.atlassian.net"])
def test_from_env_cloud_id_keeps_site_url(url: str | None) -> None:
    """The gateway carries requests. ``url`` stays the site URL, or empty."""
    env = {**BASIC_ENV, "ATLASSIAN_CLOUD_ID": "cloud-1"}
    if url:
        env["JIRA_URL"] = url
    with patch.dict(os.environ, env, clear=True):
        config = JiraConfig.from_env()

    assert config.auth_type == "basic"
    assert config.is_cloud is True
    assert config.api_url == GATEWAY
    assert config.url == (url or "")


@pytest.mark.parametrize(
    ("service_id", "shared_id", "expected"),
    [
        ("own", "shared", "own"),
        ("own", None, "own"),
        (None, "shared", "shared"),
        ("  ", " shared ", "shared"),
    ],
)
def test_from_env_service_cloud_id_takes_precedence(
    service_id: str | None, shared_id: str | None, expected: str
) -> None:
    """JIRA_CLOUD_ID wins over ATLASSIAN_CLOUD_ID. Blank means unset."""
    env = {**BASIC_ENV, "CONFLUENCE_CLOUD_ID": "other-service"}
    if service_id is not None:
        env["JIRA_CLOUD_ID"] = service_id
    if shared_id is not None:
        env["ATLASSIAN_CLOUD_ID"] = shared_id
    with patch.dict(os.environ, env, clear=True):
        config = JiraConfig.from_env()

    assert config.cloud_id == expected
    assert f"/ex/jira/{expected}" in config.api_url


@pytest.mark.parametrize("cloud_id", ["", "  "])
def test_from_env_blank_cloud_id_does_not_replace_url(cloud_id: str) -> None:
    """A blank Cloud ID still needs a URL."""
    env = {**BASIC_ENV, "ATLASSIAN_CLOUD_ID": cloud_id}
    with patch.dict(os.environ, env, clear=True):
        with pytest.raises(ValueError, match="JIRA_URL"):
            JiraConfig.from_env()


@pytest.mark.parametrize(
    ("credentials", "auth_type"),
    [
        (BASIC_ENV, "basic"),
        ({"JIRA_PERSONAL_TOKEN": "pat"}, "pat"),
        ({"JIRA_CLIENT_CERT": "client.pem"}, "cert"),
    ],
)
def test_from_env_server_url_ignores_shared_cloud_id(
    credentials: dict[str, str], auth_type: str
) -> None:
    """A Server/DC service keeps its URL and auth next to a Cloud service."""
    url = "https://jira.example.com"
    env = {**credentials, "JIRA_URL": url, "ATLASSIAN_CLOUD_ID": "cloud-1"}
    with patch.dict(os.environ, env, clear=True):
        config = JiraConfig.from_env()

    assert config.auth_type == auth_type
    assert config.is_cloud is False
    assert config.uses_cloud_gateway is False
    assert config.api_url == url


@pytest.mark.parametrize("auth_type", ["pat", "oauth", "cert", "external"])
def test_only_basic_auth_uses_cloud_gateway(auth_type: str) -> None:
    """Other auth types do not send requests to the scoped token gateway."""
    url = "https://company.atlassian.net"
    config = JiraConfig(
        url=url,
        auth_type=auth_type,  # type: ignore[arg-type]
        cloud_id="cloud-1",
    )

    assert config.uses_cloud_gateway is False
    assert config.api_url == url


@pytest.mark.security_regression
def test_repr_does_not_leak_secrets():
    """JiraConfig's secret fields must not appear in its repr/str.

    A config object is a prime candidate to end up in a debug log line, an
    uncaught-exception traceback, or a test-assertion diff -- any of which
    would otherwise leak a real API token, PAT, or private-key password.
    """
    config = JiraConfig(
        url="https://jira.example.com",
        auth_type="basic",
        api_token="jira-api-token-SECRET",
        personal_token="jira-personal-token-SECRET",
        client_key_password="jira-key-password-SECRET",
        custom_headers={"Authorization": "Bearer jira-header-SECRET"},
    )

    rendered = repr(config)

    assert "jira-api-token-SECRET" not in rendered
    assert "jira-personal-token-SECRET" not in rendered
    assert "jira-key-password-SECRET" not in rendered
    assert "jira-header-SECRET" not in rendered
