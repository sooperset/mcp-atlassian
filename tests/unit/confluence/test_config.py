"""Unit tests for the ConfluenceConfig class."""

import dataclasses
import os
from unittest.mock import patch

import pytest

from mcp_atlassian.confluence.config import ConfluenceConfig
from mcp_atlassian.utils.oauth import OAuthConfig
from mcp_atlassian.utils.proxy import DEFAULT_PROXY_WPAD_URL


def test_from_env_success():
    """Test that from_env successfully creates a config from environment variables."""
    # Need to clear and reset the environment for this test
    with patch.dict(
        "os.environ",
        {
            "CONFLUENCE_URL": "https://test.atlassian.net/wiki",
            "CONFLUENCE_USERNAME": "test_username",
            "CONFLUENCE_API_TOKEN": "test_token",
        },
        clear=True,  # Clear existing environment variables
    ):
        config = ConfluenceConfig.from_env()
        assert config.url == "https://test.atlassian.net/wiki"
        assert config.username == "test_username"
        assert config.api_token == "test_token"


def test_from_env_attachment_download_use_v1_tristate():
    """unset/empty -> None (auto); only an explicit value forces True/False."""
    base = {
        "CONFLUENCE_URL": "https://test.atlassian.net/wiki",
        "CONFLUENCE_USERNAME": "test_username",
        "CONFLUENCE_API_TOKEN": "test_token",
    }
    with patch.dict("os.environ", base, clear=True):
        assert ConfluenceConfig.from_env().attachment_download_use_v1 is None
    # Present-but-empty (e.g. injected as "") must stay auto, not force legacy.
    for empty in ("", "   "):
        with patch.dict(
            "os.environ",
            {**base, "CONFLUENCE_ATTACHMENT_DOWNLOAD_USE_V1": empty},
            clear=True,
        ):
            assert ConfluenceConfig.from_env().attachment_download_use_v1 is None
    with patch.dict(
        "os.environ",
        {**base, "CONFLUENCE_ATTACHMENT_DOWNLOAD_USE_V1": "true"},
        clear=True,
    ):
        assert ConfluenceConfig.from_env().attachment_download_use_v1 is True
    with patch.dict(
        "os.environ",
        {**base, "CONFLUENCE_ATTACHMENT_DOWNLOAD_USE_V1": "false"},
        clear=True,
    ):
        assert ConfluenceConfig.from_env().attachment_download_use_v1 is False


def test_from_env_missing_url():
    """Test that from_env raises ValueError when URL is missing."""
    original_env = os.environ.copy()
    try:
        os.environ.clear()
        with pytest.raises(
            ValueError, match="Missing required CONFLUENCE_URL environment variable"
        ):
            ConfluenceConfig.from_env()
    finally:
        # Restore original environment
        os.environ.clear()
        os.environ.update(original_env)


def test_from_env_missing_cloud_auth():
    """Test that from_env raises ValueError when cloud auth credentials are missing."""
    with patch.dict(
        os.environ,
        {
            "CONFLUENCE_URL": "https://test.atlassian.net",  # Cloud URL
        },
        clear=True,
    ):
        with pytest.raises(
            ValueError,
            match="Cloud authentication requires CONFLUENCE_USERNAME and CONFLUENCE_API_TOKEN",
        ):
            ConfluenceConfig.from_env()


def test_from_env_missing_server_auth():
    """Test that from_env raises ValueError when server auth credentials are missing."""
    with patch.dict(
        os.environ,
        {
            "CONFLUENCE_URL": "https://confluence.example.com",  # Server URL
        },
        clear=True,
    ):
        with pytest.raises(
            ValueError,
            match="Server/Data Center authentication requires CONFLUENCE_PERSONAL_TOKEN",
        ):
            ConfluenceConfig.from_env()


def test_is_cloud():
    """Test that is_cloud property returns correct value."""
    # Arrange & Act - Cloud URL
    config = ConfluenceConfig(
        url="https://example.atlassian.net/wiki",
        auth_type="basic",
        username="test",
        api_token="test",
    )

    # Assert
    assert config.is_cloud is True

    # Arrange & Act - Server URL
    config = ConfluenceConfig(
        url="https://confluence.example.com",
        auth_type="pat",
        personal_token="test",
    )

    # Assert
    assert config.is_cloud is False

    # Arrange & Act - Localhost URL (Data Center/Server)
    config = ConfluenceConfig(
        url="http://localhost:8090",
        auth_type="pat",
        personal_token="test",
    )

    # Assert
    assert config.is_cloud is False

    # Arrange & Act - IP localhost URL (Data Center/Server)
    config = ConfluenceConfig(
        url="http://127.0.0.1:8090",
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
            "CONFLUENCE_URL": "https://test.atlassian.net/wiki",
            "CONFLUENCE_USERNAME": "test_username",
            "CONFLUENCE_API_TOKEN": "test_token",
            "HTTP_PROXY": "http://proxy.example.com:8080",
            "HTTPS_PROXY": "https://proxy.example.com:8443",
            "SOCKS_PROXY": "socks5://user:pass@proxy.example.com:1080",
            "NO_PROXY": "localhost,127.0.0.1",
            "ATLASSIAN_PROXY_WPAD_ENABLE": "true",
        },
        clear=True,
    ):
        config = ConfluenceConfig.from_env()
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
            "CONFLUENCE_URL": "https://test.atlassian.net/wiki",
            "CONFLUENCE_USERNAME": "test_username",
            "CONFLUENCE_API_TOKEN": "test_token",
            "CONFLUENCE_HTTP_PROXY": "http://confluence-proxy.example.com:8080",
            "CONFLUENCE_HTTPS_PROXY": "https://confluence-proxy.example.com:8443",
            "CONFLUENCE_SOCKS_PROXY": "socks5://user:pass@confluence-proxy.example.com:1080",
            "CONFLUENCE_NO_PROXY": "localhost,127.0.0.1,.internal.example.com",
            "ATLASSIAN_PROXY_WPAD_ENABLE": "true",
            "ATLASSIAN_PROXY_WPAD_URL": "http://global-wpad.example.com/wpad.dat",
            "CONFLUENCE_PROXY_WPAD_URL": "http://confluence-wpad.example.com/wpad.dat",
        },
        clear=True,
    ):
        config = ConfluenceConfig.from_env()
        assert config.http_proxy == "http://confluence-proxy.example.com:8080"
        assert config.https_proxy == "https://confluence-proxy.example.com:8443"
        assert (
            config.socks_proxy == "socks5://user:pass@confluence-proxy.example.com:1080"
        )
        assert config.no_proxy == "localhost,127.0.0.1,.internal.example.com"
        assert config.proxy_wpad_enable is True
        assert config.proxy_wpad_url == "http://confluence-wpad.example.com/wpad.dat"


def test_from_env_service_specific_wpad_disable_overrides_global():
    """Test Confluence can opt out of globally enabled WPAD/PAC."""
    with patch.dict(
        os.environ,
        {
            "CONFLUENCE_URL": "https://test.atlassian.net/wiki",
            "CONFLUENCE_USERNAME": "test_username",
            "CONFLUENCE_API_TOKEN": "test_token",
            "ATLASSIAN_PROXY_WPAD_ENABLE": "true",
            "CONFLUENCE_PROXY_WPAD_ENABLE": "false",
            "ATLASSIAN_PROXY_WPAD_URL": "http://global-wpad.example.com/wpad.dat",
        },
        clear=True,
    ):
        config = ConfluenceConfig.from_env()
        assert config.proxy_wpad_enable is False
        assert config.proxy_wpad_url == "http://global-wpad.example.com/wpad.dat"


def test_is_cloud_oauth_with_cloud_id():
    """Test that is_cloud returns True for OAuth with cloud_id regardless of URL."""
    from mcp_atlassian.utils.oauth import BYOAccessTokenOAuthConfig

    # OAuth with cloud_id and no URL - should be Cloud
    oauth_config = BYOAccessTokenOAuthConfig(
        cloud_id="test-cloud-id", access_token="test-token"
    )
    config = ConfluenceConfig(
        url=None,  # URL can be None in Multi-Cloud OAuth mode
        auth_type="oauth",
        oauth_config=oauth_config,
    )
    assert config.is_cloud is True

    # OAuth with cloud_id and server URL - should still be Cloud
    config = ConfluenceConfig(
        url="https://confluence.example.com",  # Server-like URL
        auth_type="oauth",
        oauth_config=oauth_config,
    )
    assert config.is_cloud is True


def test_from_env_pat_priority_over_oauth(caplog):
    """Test that PAT takes priority over OAuth for Server/DC (fixes #824)."""
    with patch.dict(
        os.environ,
        {
            "CONFLUENCE_URL": "https://confluence.example.com",  # Server/DC URL
            "CONFLUENCE_PERSONAL_TOKEN": "test_pat",
            "ATLASSIAN_OAUTH_ENABLE": "true",  # OAuth also enabled
        },
        clear=True,
    ):
        config = ConfluenceConfig.from_env()
        assert config.auth_type == "pat"
        assert config.personal_token == "test_pat"
        # Verify warning is logged when both are configured
        assert "Both PAT and OAuth configured for Server/DC. Using PAT." in caplog.text


def test_from_env_with_client_cert():
    """Test loading config with client certificate settings from environment."""
    with patch.dict(
        "os.environ",
        {
            "CONFLUENCE_URL": "https://confluence.example.com",
            "CONFLUENCE_PERSONAL_TOKEN": "test_pat",
            "CONFLUENCE_CLIENT_CERT": "/path/to/cert.pem",
            "CONFLUENCE_CLIENT_KEY": "/path/to/key.pem",
            "CONFLUENCE_CLIENT_KEY_PASSWORD": "secret",
        },
        clear=True,
    ):
        config = ConfluenceConfig.from_env()

        assert config.url == "https://confluence.example.com"
        assert config.client_cert == "/path/to/cert.pem"
        assert config.client_key == "/path/to/key.pem"
        assert config.client_key_password == "secret"


def test_from_env_without_client_cert():
    """Test loading config without client certificate settings."""
    with patch.dict(
        "os.environ",
        {
            "CONFLUENCE_URL": "https://confluence.example.com",
            "CONFLUENCE_PERSONAL_TOKEN": "test_pat",
        },
        clear=True,
    ):
        config = ConfluenceConfig.from_env()

        assert config.url == "https://confluence.example.com"
        assert config.client_cert is None
        assert config.client_key is None
        assert config.client_key_password is None


def test_confluence_config_timeout_from_env():
    """Test that timeout is read from CONFLUENCE_TIMEOUT env var."""
    with patch.dict(
        os.environ,
        {
            "CONFLUENCE_URL": "https://confluence.example.com",
            "CONFLUENCE_PERSONAL_TOKEN": "test_pat",
            "CONFLUENCE_TIMEOUT": "120",
        },
        clear=True,
    ):
        config = ConfluenceConfig.from_env()
        assert config.timeout == 120


def test_confluence_config_timeout_default():
    """Test that timeout defaults to 75 when no env var is set."""
    with patch.dict(
        os.environ,
        {
            "CONFLUENCE_URL": "https://confluence.example.com",
            "CONFLUENCE_PERSONAL_TOKEN": "test_pat",
        },
        clear=True,
    ):
        config = ConfluenceConfig.from_env()
        assert config.timeout == 75


def test_from_env_oauth_enable_no_url():
    """Test BYOT OAuth mode — ATLASSIAN_OAUTH_ENABLE=true without URL."""
    with patch.dict(
        os.environ,
        {"ATLASSIAN_OAUTH_ENABLE": "true"},
        clear=True,
    ):
        config = ConfluenceConfig.from_env()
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
        config = ConfluenceConfig.from_env()
        assert config.auth_type == "oauth"
        assert config.is_cloud is True


def test_from_env_oauth_enable_with_cloud_url():
    """Test BYOT OAuth mode — ATLASSIAN_OAUTH_ENABLE=true with Cloud URL."""
    with patch.dict(
        os.environ,
        {
            "ATLASSIAN_OAUTH_ENABLE": "true",
            "CONFLUENCE_URL": "https://test.atlassian.net/wiki",
        },
        clear=True,
    ):
        config = ConfluenceConfig.from_env()
        assert config.url == "https://test.atlassian.net/wiki"
        assert config.auth_type == "oauth"
        assert config.is_cloud is True


def test_from_env_oauth_enable_with_server_url():
    """Test BYOT OAuth mode — ATLASSIAN_OAUTH_ENABLE=true with Server URL."""
    with patch.dict(
        os.environ,
        {
            "ATLASSIAN_OAUTH_ENABLE": "true",
            "CONFLUENCE_URL": "https://confluence.example.com",
        },
        clear=True,
    ):
        config = ConfluenceConfig.from_env()
        assert config.url == "https://confluence.example.com"
        assert config.auth_type == "oauth"
        assert config.is_cloud is False


# ---------------------------------------------------------------------------
# mTLS client certificate auth tests
# ---------------------------------------------------------------------------


def test_from_env_cert_auth_server():
    """Test cert auth type detected when CONFLUENCE_CLIENT_CERT is set on Server/DC."""
    with patch.dict(
        os.environ,
        {
            "CONFLUENCE_URL": "https://confluence.example.com",
            "CONFLUENCE_CLIENT_CERT": "/path/to/cert.pem",
        },
        clear=True,
    ):
        config = ConfluenceConfig.from_env()
        assert config.auth_type == "cert"
        assert config.client_cert == "/path/to/cert.pem"
        assert config.is_cloud is False


def test_from_env_cert_auth_precedence():
    """PAT takes precedence over cert auth."""
    with patch.dict(
        os.environ,
        {
            "CONFLUENCE_URL": "https://confluence.example.com",
            "CONFLUENCE_PERSONAL_TOKEN": "test_pat",
            "CONFLUENCE_CLIENT_CERT": "/path/to/cert.pem",
        },
        clear=True,
    ):
        config = ConfluenceConfig.from_env()
        assert config.auth_type == "pat"


def test_is_auth_configured_cert():
    """is_auth_configured returns True for cert auth with client_cert set."""
    config = ConfluenceConfig(
        url="https://confluence.example.com",
        auth_type="cert",
        client_cert="/path/to/cert.pem",
    )
    assert config.is_auth_configured() is True


def test_is_auth_configured_cert_missing():
    """is_auth_configured returns False for cert auth without client_cert."""
    config = ConfluenceConfig(
        url="https://confluence.example.com",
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
    method = getattr(ConfluenceConfig, method_name)
    code = getattr(method, "__func__", method).__code__
    assert "logger" not in code.co_varnames, (
        f"ConfluenceConfig.{method_name} rebinds `logger` as a local; use the "
        "module-level logger so earlier calls in the method cannot raise "
        "UnboundLocalError"
    )


# ---------------------------------------------------------------------------
# Service account (cloud_id) tests
# ---------------------------------------------------------------------------


GATEWAY = "https://api.atlassian.com/ex/confluence/cloud-1/wiki"
BASIC_ENV = {"CONFLUENCE_USERNAME": "bot@example.com", "CONFLUENCE_API_TOKEN": "token"}


def test_cloud_id_is_keyword_only() -> None:
    """Calls that pass every older field by position keep their meaning."""
    fields = dataclasses.fields(ConfluenceConfig)
    values = [f"value-{f.name}" for f in fields if not f.kw_only]

    config = ConfluenceConfig(*values)  # type: ignore[arg-type]

    assert [f.name for f in fields if f.kw_only] == ["cloud_id"]
    assert config.attachment_download_use_v1 == "value-attachment_download_use_v1"
    assert config.cloud_id is None
    with pytest.raises(TypeError):
        ConfluenceConfig(*values, "cloud-1")  # type: ignore[misc]


@pytest.mark.parametrize("url", [None, "https://company.atlassian.net/wiki"])
def test_from_env_cloud_id_keeps_site_url(url: str | None) -> None:
    """The gateway carries requests. ``url`` stays the site URL, or empty."""
    env = {**BASIC_ENV, "ATLASSIAN_CLOUD_ID": "cloud-1"}
    if url:
        env["CONFLUENCE_URL"] = url
    with patch.dict(os.environ, env, clear=True):
        config = ConfluenceConfig.from_env()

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
    """CONFLUENCE_CLOUD_ID wins over ATLASSIAN_CLOUD_ID. Blank means unset."""
    env = {**BASIC_ENV, "JIRA_CLOUD_ID": "other-service"}
    if service_id is not None:
        env["CONFLUENCE_CLOUD_ID"] = service_id
    if shared_id is not None:
        env["ATLASSIAN_CLOUD_ID"] = shared_id
    with patch.dict(os.environ, env, clear=True):
        config = ConfluenceConfig.from_env()

    assert config.cloud_id == expected
    assert f"/ex/confluence/{expected}" in config.api_url


@pytest.mark.parametrize("cloud_id", ["", "  "])
def test_from_env_blank_cloud_id_does_not_replace_url(cloud_id: str) -> None:
    """A blank Cloud ID still needs a URL."""
    env = {**BASIC_ENV, "ATLASSIAN_CLOUD_ID": cloud_id}
    with patch.dict(os.environ, env, clear=True):
        with pytest.raises(ValueError, match="CONFLUENCE_URL"):
            ConfluenceConfig.from_env()


@pytest.mark.parametrize(
    ("credentials", "auth_type"),
    [
        (BASIC_ENV, "basic"),
        ({"CONFLUENCE_PERSONAL_TOKEN": "pat"}, "pat"),
        ({"CONFLUENCE_CLIENT_CERT": "client.pem"}, "cert"),
    ],
)
def test_from_env_server_url_ignores_shared_cloud_id(
    credentials: dict[str, str], auth_type: str
) -> None:
    """A Server/DC service keeps its URL and auth next to a Cloud service."""
    url = "https://confluence.example.com"
    env = {**credentials, "CONFLUENCE_URL": url, "ATLASSIAN_CLOUD_ID": "cloud-1"}
    with patch.dict(os.environ, env, clear=True):
        config = ConfluenceConfig.from_env()

    assert config.auth_type == auth_type
    assert config.is_cloud is False
    assert config.uses_cloud_gateway is False
    assert config.api_url == url


@pytest.mark.parametrize("auth_type", ["pat", "oauth", "cert", "external"])
def test_only_basic_auth_uses_cloud_gateway(auth_type: str) -> None:
    """Other auth types do not send requests to the scoped token gateway."""
    url = "https://company.atlassian.net/wiki"
    config = ConfluenceConfig(
        url=url,
        auth_type=auth_type,  # type: ignore[arg-type]
        cloud_id="cloud-1",
    )

    assert config.uses_cloud_gateway is False
    assert config.api_url == url


@pytest.mark.security_regression
def test_repr_does_not_leak_secrets():
    """ConfluenceConfig's secret fields -- including a nested OAuthConfig's
    own secrets -- must not appear in its repr/str. A config object is a
    prime candidate to end up in a debug log line, an uncaught-exception
    traceback, or a test-assertion diff."""
    oauth_config = OAuthConfig(
        client_id="cid",
        client_secret="oauth-client-secret-SECRET",
        redirect_uri="https://example.com/callback",
        scope="read:confluence-space.summary",
        refresh_token="oauth-refresh-token-SECRET",
        access_token="oauth-access-token-SECRET",
    )
    config = ConfluenceConfig(
        url="https://confluence.example.com",
        auth_type="basic",
        api_token="confluence-api-token-SECRET",
        personal_token="confluence-personal-token-SECRET",
        client_key_password="confluence-key-password-SECRET",
        custom_headers={"Authorization": "Bearer confluence-header-SECRET"},
        oauth_config=oauth_config,
    )

    rendered = repr(config)

    assert "confluence-api-token-SECRET" not in rendered
    assert "confluence-personal-token-SECRET" not in rendered
    assert "confluence-key-password-SECRET" not in rendered
    assert "oauth-client-secret-SECRET" not in rendered
    assert "oauth-refresh-token-SECRET" not in rendered
    assert "oauth-access-token-SECRET" not in rendered
    assert "confluence-header-SECRET" not in rendered
