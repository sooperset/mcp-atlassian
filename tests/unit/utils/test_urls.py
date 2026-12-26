"""Tests for the URL utilities module."""

import os
import socket
from unittest.mock import patch

import pytest
import requests

from mcp_atlassian.utils.urls import (
    _check_ip_address,
    is_atlassian_cloud_url,
    make_ssrf_redirect_hook,
    resolve_relative_url,
    validate_url_for_ssrf,
)


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("/login", "https://jira.example.com/login"),
        ("//cdn.example.com/file", "https://cdn.example.com/file"),
    ],
)
def test_redirect_hook_resolves_location_before_validation(
    location: str, expected: str
) -> None:
    """Relative and scheme-relative redirects are validated as absolute URLs."""
    response = requests.Response()
    response.status_code = 302
    response.url = "https://jira.example.com/start"
    response.headers["Location"] = location

    with patch(
        "mcp_atlassian.utils.urls.validate_url_for_ssrf", return_value=None
    ) as validate:
        assert make_ssrf_redirect_hook()(response) is response

    validate.assert_called_once_with(expected)


class TestResolveRelativeUrl:
    """Tests for resolve_relative_url."""

    @pytest.mark.parametrize(
        ("url", "base_url", "expected"),
        [
            # Relative URL gets base prepended
            (
                "/download/attachments/123/file.pdf",
                "https://confluence.example.com",
                "https://confluence.example.com/download/attachments/123/file.pdf",
            ),
            # Absolute URL passes through unchanged
            (
                "https://other.example.com/file.pdf",
                "https://confluence.example.com",
                "https://other.example.com/file.pdf",
            ),
            # Base URL with trailing slash — no double slash
            (
                "/download/file.pdf",
                "https://confluence.example.com/",
                "https://confluence.example.com/download/file.pdf",
            ),
            # Base URL with multiple trailing slashes stripped
            (
                "/path/to/file",
                "https://confluence.example.com//",
                "https://confluence.example.com/path/to/file",
            ),
            # Non-slash relative URL (e.g. bare filename) passes through
            (
                "file.pdf",
                "https://confluence.example.com",
                "file.pdf",
            ),
        ],
        ids=[
            "relative-url-prepended",
            "absolute-url-unchanged",
            "trailing-slash-stripped",
            "multiple-trailing-slashes-stripped",
            "non-slash-relative-unchanged",
        ],
    )
    def test_resolve_relative_url(self, url: str, base_url: str, expected: str) -> None:
        """Parametrized test for resolve_relative_url."""
        assert resolve_relative_url(url, base_url) == expected


def test_is_atlassian_cloud_url_empty():
    """Test that is_atlassian_cloud_url returns False for empty URL."""
    assert is_atlassian_cloud_url("") is False
    assert is_atlassian_cloud_url(None) is False


def test_is_atlassian_cloud_url_cloud():
    """Test that is_atlassian_cloud_url returns True for Atlassian Cloud URLs."""
    # Test standard Atlassian Cloud URLs
    assert is_atlassian_cloud_url("https://example.atlassian.net") is True
    assert is_atlassian_cloud_url("https://company.atlassian.net/wiki") is True
    assert is_atlassian_cloud_url("https://subdomain.atlassian.net/jira") is True
    assert is_atlassian_cloud_url("http://other.atlassian.net") is True

    # Test Jira Cloud specific domains
    assert is_atlassian_cloud_url("https://company.jira.com") is True
    assert is_atlassian_cloud_url("https://team.jira-dev.com") is True


def test_is_atlassian_cloud_url_multi_cloud_oauth():
    """Test that is_atlassian_cloud_url returns True for Multi-Cloud OAuth URLs."""
    # Test api.atlassian.com URLs used by Multi-Cloud OAuth
    assert (
        is_atlassian_cloud_url("https://api.atlassian.com/ex/jira/abc123/rest/api/2/")
        is True
    )
    assert (
        is_atlassian_cloud_url("https://api.atlassian.com/ex/confluence/xyz789/")
        is True
    )
    assert is_atlassian_cloud_url("http://api.atlassian.com/ex/jira/test/") is True
    assert is_atlassian_cloud_url("https://api.atlassian.com") is True


def test_is_atlassian_cloud_url_us_gov():
    """Test that is_atlassian_cloud_url returns True for US Government Cloud URLs."""
    # Test US Government Moderate (FedRAMP) Cloud URLs
    assert is_atlassian_cloud_url("https://company.atlassian-us-gov-mod.net") is True
    assert (
        is_atlassian_cloud_url("https://company.atlassian-us-gov-mod.net/wiki") is True
    )
    assert (
        is_atlassian_cloud_url("https://subdomain.atlassian-us-gov-mod.net/jira")
        is True
    )
    assert is_atlassian_cloud_url("http://other.atlassian-us-gov-mod.net") is True

    # Test US Government (FedRAMP) Cloud URLs
    assert is_atlassian_cloud_url("https://company.atlassian-us-gov.net") is True
    assert is_atlassian_cloud_url("https://company.atlassian-us-gov.net/wiki") is True


def test_is_atlassian_cloud_url_server():
    """Test that is_atlassian_cloud_url returns False for Atlassian Server/Data Center URLs."""
    # Test with various server/data center domains
    assert is_atlassian_cloud_url("https://jira.example.com") is False
    assert is_atlassian_cloud_url("https://confluence.company.org") is False
    assert is_atlassian_cloud_url("https://jira.internal") is False


def test_is_atlassian_cloud_url_localhost():
    """Test that is_atlassian_cloud_url returns False for localhost URLs."""
    # Test with localhost
    assert is_atlassian_cloud_url("http://localhost") is False
    assert is_atlassian_cloud_url("http://localhost:8080") is False
    assert is_atlassian_cloud_url("https://localhost/jira") is False


def test_is_atlassian_cloud_url_ip_addresses():
    """Test that is_atlassian_cloud_url returns False for IP-based URLs."""
    # Test with IP addresses
    assert is_atlassian_cloud_url("http://127.0.0.1") is False
    assert is_atlassian_cloud_url("http://127.0.0.1:8080") is False
    assert is_atlassian_cloud_url("https://192.168.1.100") is False
    assert is_atlassian_cloud_url("https://10.0.0.1") is False
    assert is_atlassian_cloud_url("https://172.16.0.1") is False
    assert is_atlassian_cloud_url("https://172.31.255.254") is False


def test_is_atlassian_cloud_url_with_protocols():
    """Test that is_atlassian_cloud_url works with different protocols."""
    # Test with different protocols
    assert is_atlassian_cloud_url("https://example.atlassian.net") is True
    assert is_atlassian_cloud_url("http://example.atlassian.net") is True
    assert (
        is_atlassian_cloud_url("ftp://example.atlassian.net") is True
    )  # URL parsing still works


class TestValidateUrlForSsrf:
    """Tests for validate_url_for_ssrf."""

    def test_valid_cloud_url(self) -> None:
        """Atlassian Cloud URL passes validation."""
        with patch("mcp_atlassian.utils.urls.socket.getaddrinfo") as mock_dns:
            mock_dns.return_value = [(2, 1, 6, "", ("104.192.141.1", 0))]
            assert validate_url_for_ssrf("https://company.atlassian.net") is None

    def test_valid_server_url(self) -> None:
        """Server/DC URL passes validation."""
        with patch("mcp_atlassian.utils.urls.socket.getaddrinfo") as mock_dns:
            mock_dns.return_value = [(2, 1, 6, "", ("8.8.8.8", 0))]
            assert validate_url_for_ssrf("https://jira.example.com") is None

    def test_empty_url(self) -> None:
        """Empty URL is rejected."""
        result = validate_url_for_ssrf("")
        assert result is not None
        assert "Empty" in result

    def test_ftp_scheme(self) -> None:
        """FTP scheme is rejected."""
        result = validate_url_for_ssrf("ftp://evil.com")
        assert result is not None
        assert "scheme" in result.lower()

    def test_file_scheme(self) -> None:
        """file:// scheme is rejected."""
        result = validate_url_for_ssrf("file:///etc/passwd")
        assert result is not None
        assert "scheme" in result.lower()

    def test_localhost(self) -> None:
        """localhost is rejected."""
        result = validate_url_for_ssrf("http://localhost:8080")
        assert result is not None
        assert "localhost" in result.lower() or "Blocked" in result

    def test_loopback_ip(self) -> None:
        """127.0.0.1 is rejected."""
        result = validate_url_for_ssrf("http://127.0.0.1")
        assert result is not None

    def test_private_10(self) -> None:
        """10.x.x.x is rejected."""
        result = validate_url_for_ssrf("http://10.0.0.1")
        assert result is not None

    def test_private_172(self) -> None:
        """172.16.x.x is rejected."""
        result = validate_url_for_ssrf("http://172.16.0.1")
        assert result is not None

    def test_private_192(self) -> None:
        """192.168.x.x is rejected."""
        result = validate_url_for_ssrf("http://192.168.1.100")
        assert result is not None

    def test_carrier_grade_nat(self) -> None:
        """100.64.x.x (CGNAT) is rejected."""
        result = validate_url_for_ssrf("http://100.64.0.1")
        assert result is not None

    def test_cloud_metadata(self) -> None:
        """169.254.169.254 (cloud metadata) is rejected."""
        result = validate_url_for_ssrf("http://169.254.169.254")
        assert result is not None

    def test_ipv6_loopback(self) -> None:
        """IPv6 loopback ::1 is rejected."""
        result = validate_url_for_ssrf("http://[::1]")
        assert result is not None

    def test_dns_resolves_private(self) -> None:
        """Hostname resolving to private IP is rejected."""
        with patch("mcp_atlassian.utils.urls.socket.getaddrinfo") as mock_dns:
            mock_dns.return_value = [(2, 1, 6, "", ("10.0.0.1", 0))]
            result = validate_url_for_ssrf("https://evil.example.com")
            assert result is not None
            assert "non-global" in result.lower()

    def test_dns_unresolvable(self) -> None:
        """Unresolvable hostname is rejected."""
        with patch("mcp_atlassian.utils.urls.socket.getaddrinfo") as mock_dns:
            mock_dns.side_effect = socket.gaierror("Name resolution failed")
            result = validate_url_for_ssrf("https://nonexistent.invalid")
            assert result is not None
            assert "DNS" in result

    def test_allowlist_exact_match(self) -> None:
        """Domain allowlist allows exact match."""
        with patch.dict(
            os.environ,
            {"MCP_ALLOWED_URL_DOMAINS": "corp.com"},
        ):
            with patch("mcp_atlassian.utils.urls.socket.getaddrinfo") as mock_dns:
                mock_dns.return_value = [(2, 1, 6, "", ("8.8.8.8", 0))]
                assert validate_url_for_ssrf("https://corp.com") is None

    def test_allowlist_subdomain_match(self) -> None:
        """Domain allowlist allows subdomain match."""
        with patch.dict(
            os.environ,
            {"MCP_ALLOWED_URL_DOMAINS": "atlassian.net"},
        ):
            with patch("mcp_atlassian.utils.urls.socket.getaddrinfo") as mock_dns:
                mock_dns.return_value = [(2, 1, 6, "", ("104.192.141.1", 0))]
                assert validate_url_for_ssrf("https://company.atlassian.net") is None

    def test_allowlist_reject(self) -> None:
        """Domain allowlist rejects non-matching hostname."""
        with patch.dict(
            os.environ,
            {"MCP_ALLOWED_URL_DOMAINS": "atlassian.net"},
        ):
            result = validate_url_for_ssrf("https://evil.com")
            assert result is not None
            assert "not in allowed" in result.lower()

    def test_metadata_google_internal(self) -> None:
        """GCP metadata endpoint is rejected."""
        result = validate_url_for_ssrf("http://metadata.google.internal")
        assert result is not None
        assert "Blocked hostname" in result

    def test_allowlist_subdomain_private_ip(self) -> None:
        """Allowlisted subdomain resolving to private IP is accepted."""
        with (
            patch.dict(
                os.environ,
                {"MCP_ALLOWED_URL_DOMAINS": "corp.example.com"},
            ),
            patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.1", 0))]),
        ):
            assert validate_url_for_ssrf("https://jira.corp.example.com") is None

    def test_allowlist_exact_private_ip(self) -> None:
        """Allowlisted exact domain resolving to private IP is accepted."""
        with (
            patch.dict(
                os.environ,
                {"MCP_ALLOWED_URL_DOMAINS": "internal.company.com"},
            ),
            patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.1", 0))]),
        ):
            assert validate_url_for_ssrf("https://internal.company.com") is None

    def test_allowlist_rejects_non_matching_private_ip(self) -> None:
        """Non-allowlisted domain resolving to private IP is still rejected."""
        with patch.dict(
            os.environ,
            {"MCP_ALLOWED_URL_DOMAINS": "corp.example.com"},
        ):
            result = validate_url_for_ssrf("https://evil.com")
            assert result is not None
            assert "not in allowed" in result.lower()

    def test_no_allowlist_private_ip_rejected(self) -> None:
        """Without allowlist, hostname resolving to private IP is rejected."""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MCP_ALLOWED_URL_DOMAINS", None)
            with patch("mcp_atlassian.utils.urls.socket.getaddrinfo") as mock_dns:
                mock_dns.return_value = [(2, 1, 6, "", ("10.0.0.1", 0))]
                result = validate_url_for_ssrf("https://some.host")
                assert result is not None
                assert "non-global" in result.lower()

    def test_allowlist_bypasses_dns_failure(self) -> None:
        """Allowlisted domain is accepted even when DNS resolution fails."""
        with patch.dict(
            os.environ,
            {"MCP_ALLOWED_URL_DOMAINS": "corp.example.com"},
        ):
            with patch("mcp_atlassian.utils.urls.socket.getaddrinfo") as mock_dns:
                mock_dns.side_effect = socket.gaierror("Name resolution failed")
                assert validate_url_for_ssrf("https://jira.corp.example.com") is None

    def test_ipv4_mapped_ipv6(self) -> None:
        """IPv4-mapped IPv6 loopback is rejected."""
        result = validate_url_for_ssrf("http://[::ffff:127.0.0.1]")
        assert result is not None


@pytest.mark.security_regression
class TestSsrfEmbeddedIpv4Regression:
    """IPv6 transition forms must be judged by the IPv4 address they carry.

    ``ipaddress`` reports NAT64 (64:ff9b::/96) and IPv4-compatible (::/96)
    addresses as global whatever IPv4 they wrap, and 6to4 depends on the
    Python version, so decoding only IPv4-mapped forms let internal and
    metadata targets through all three guard layers.
    """

    @pytest.mark.parametrize(
        "ip",
        [
            "64:ff9b::a9fe:a9fe",  # NAT64 -> 169.254.169.254
            "64:ff9b::7f00:1",  # NAT64 -> 127.0.0.1
            "64:ff9b::a00:5",  # NAT64 -> 10.0.0.5
            "64:ff9b:1::a9fe:a9fe",  # NAT64 local-use prefix
            "2002:a9fe:a9fe::",  # 6to4 -> 169.254.169.254
            "2002:7f00:1::",  # 6to4 -> 127.0.0.1
            "::a9fe:a9fe",  # IPv4-compatible -> 169.254.169.254
            "::7f00:1",  # IPv4-compatible -> 127.0.0.1
            "::ffff:a9fe:a9fe",  # IPv4-mapped (already handled)
        ],
    )
    def test_embedded_internal_ipv4_is_blocked(self, ip: str) -> None:
        assert _check_ip_address(ip) is not None
        assert validate_url_for_ssrf(f"http://[{ip}]/") is not None

    @pytest.mark.parametrize(
        "ip", ["64:ff9b::a9fe:a9fe", "2002:a9fe:a9fe::", "::a9fe:a9fe"]
    )
    def test_dns_answer_with_embedded_internal_ipv4_is_blocked(self, ip: str) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MCP_ALLOWED_URL_DOMAINS", None)
            with patch("mcp_atlassian.utils.urls.socket.getaddrinfo") as mock_dns:
                mock_dns.return_value = [(10, 1, 6, "", (ip, 0, 0, 0))]
                result = validate_url_for_ssrf("https://aaaa.attacker.test")
        assert result is not None
        assert "non-global" in result

    @pytest.mark.parametrize(
        "ip", ["64:ff9b::808:808", "2002:808:808::", "2606:4700:4700::1111"]
    )
    def test_embedded_or_native_public_address_is_allowed(self, ip: str) -> None:
        assert _check_ip_address(ip) is None

    @pytest.mark.parametrize("ip", ["::", "::1"])
    def test_unspecified_and_loopback_stay_blocked(self, ip: str) -> None:
        assert _check_ip_address(ip) is not None

    @pytest.mark.parametrize("ip", ["::ffff:0:a9fe:a9fe", "::ffff:0:7f00:1"])
    def test_translated_embedded_internal_ipv4_is_blocked(self, ip: str) -> None:
        assert _check_ip_address(ip) is not None

    def test_translated_embedded_public_ipv4_is_allowed(self) -> None:
        assert _check_ip_address("::ffff:0:808:808") is None

    @pytest.mark.parametrize(
        "ip", ["224.0.0.1", "239.1.1.1", "ff02::1", "ff0e::1", "::ffff:224.0.0.1"]
    )
    def test_multicast_is_blocked(self, ip: str) -> None:
        """ipaddress reports some multicast ranges as global; block them first."""
        assert _check_ip_address(ip) is not None
        assert _check_ip_address(ip, allow_private=True) is not None


@pytest.mark.security_regression
class TestAllowlistedHostAddressRegression:
    """An allowlisted domain may sit on a private network, nothing more.

    Request-supplied URLs can match an ``MCP_ALLOWED_URL_DOMAINS`` pattern, so
    a subdomain an attacker can point at loopback or a metadata service must
    not inherit the domain's trust.
    """

    @pytest.mark.parametrize(
        "ip",
        ["127.0.0.1", "169.254.169.254", "fd00:ec2::254", "::1", "0.0.0.0"],
    )
    def test_allowlisted_host_resolving_to_loopback_or_metadata_is_blocked(
        self, ip: str
    ) -> None:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        with patch.dict(os.environ, {"MCP_ALLOWED_URL_DOMAINS": "corp.example.com"}):
            with patch("mcp_atlassian.utils.urls.socket.getaddrinfo") as mock_dns:
                mock_dns.return_value = [(family, 1, 6, "", (ip, 0))]
                result = validate_url_for_ssrf("https://evil.corp.example.com")
        assert result is not None
        assert "non-global" in result

    @pytest.mark.parametrize("ip", ["10.0.0.5", "192.168.1.10", "fd12:3456::1"])
    def test_allowlisted_host_resolving_to_private_network_is_allowed(
        self, ip: str
    ) -> None:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        with patch.dict(os.environ, {"MCP_ALLOWED_URL_DOMAINS": "corp.example.com"}):
            with patch("mcp_atlassian.utils.urls.socket.getaddrinfo") as mock_dns:
                mock_dns.return_value = [(family, 1, 6, "", (ip, 0))]
                assert validate_url_for_ssrf("https://jira.corp.example.com") is None


class TestSsrfBackslashBypassRegression:
    """Regression (GHSA-hgcf) — backslash authority-confusion SSRF bypass.

    ``validate_url_for_ssrf`` extracts the host via ``urlparse().hostname``
    (``urls.py:92``), but ``requests`` (and browsers) parse a backslash in the
    authority differently: ``urlparse("http://localhost\\@evil.com/").hostname`` is
    ``"evil.com"`` (external, so validation passes), while ``requests`` connects to
    ``localhost`` / ``127.0.0.1`` — the validator would approve a URL that
    actually targets an internal host. These tests assert the secure outcome: the
    backslash-confusion URL is blocked.
    """

    @pytest.mark.security_regression
    @pytest.mark.parametrize(
        "url",
        ["http://localhost\\@evil.com/", "http://127.0.0.1\\@evil.com/"],
        ids=["localhost-backslash", "loopback-ip-backslash"],
    )
    @patch.dict(os.environ, {"MCP_ALLOWED_URL_DOMAINS": ""})
    @patch("mcp_atlassian.utils.urls.socket.getaddrinfo")
    def test_backslash_authority_confusion_is_blocked(
        self, mock_getaddrinfo, url: str
    ) -> None:
        """A URL whose parsed host disagrees with its connection target is blocked."""
        # DNS mock: evil.com resolves to a GLOBAL IP, so the *bare* host is "safe".
        # This isolates the block to backslash normalization, not a DNS failure.
        mock_getaddrinfo.return_value = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))
        ]
        # Sanity: the external host on its own passes validation under this mock.
        assert validate_url_for_ssrf("http://evil.com/") is None
        # The backslash-confusion URL parses to evil.com but really targets internal.
        result = validate_url_for_ssrf(url)
        assert result is not None, (
            "URL with backslash authority confusion must be blocked — the parsed "
            "host disagrees with the real connection target"
        )


@pytest.mark.security_regression
@pytest.mark.parametrize(
    ("base", "operator", "source", "location", "address", "allowlist", "allowed"),
    [
        (
            "https://jira.internal",
            "https://jira.internal",
            "https://jira.internal/start",
            "/login",
            "10.0.0.42",
            "",
            True,
        ),
        (
            "https://jira.internal:443",
            "https://JIRA.internal",
            "https://jira.internal/start",
            "/login",
            "10.0.0.42",
            "",
            True,
        ),
        (
            "https://10.0.0.42",
            "https://10.0.0.42",
            "https://10.0.0.42/start",
            "/login",
            "10.0.0.42",
            "",
            True,
        ),
        (
            "https://jira.internal",
            None,
            "https://jira.internal/start",
            "/login",
            "10.0.0.42",
            "",
            False,
        ),
        (
            "https://jira.internal",
            "https://other.internal",
            "https://jira.internal/start",
            "/login",
            "10.0.0.42",
            "",
            False,
        ),
        (
            "https://jira.internal",
            "https://jira.internal",
            "https://outside.example/start",
            "https://jira.internal/login",
            "10.0.0.42",
            "",
            False,
        ),
        (
            "https://jira.internal",
            "https://jira.internal",
            "https://jira.internal/start",
            "https://jira.internal:8443/login",
            "10.0.0.42",
            "",
            False,
        ),
        (
            "https://jira.internal",
            "https://jira.internal",
            "https://jira.internal/start",
            "http://jira.internal/login",
            "10.0.0.42",
            "",
            False,
        ),
        (
            "http://jira.internal",
            "http://jira.internal",
            "http://jira.internal/start",
            "https://jira.internal/login",
            "10.0.0.42",
            "",
            False,
        ),
        (
            "https://jira.internal",
            "https://jira.internal",
            "https://jira.internal/start",
            "https://sub.jira.internal/login",
            "10.0.0.42",
            "",
            False,
        ),
        (
            "https://jira.internal",
            "https://jira.internal",
            "https://jira.internal/start",
            "/login",
            "127.0.0.1",
            "",
            False,
        ),
        (
            "https://jira.internal",
            "https://jira.internal",
            "https://jira.internal/start",
            "/login",
            "169.254.169.254",
            "",
            False,
        ),
        (
            "https://jira.internal",
            "https://jira.internal",
            "https://jira.internal/start",
            "/login",
            "fd00:ec2::254",
            "",
            False,
        ),
        (
            "https://jira.internal",
            "https://jira.internal",
            "https://jira.internal/start",
            "/login",
            "::ffff:0:127.0.0.1",
            "",
            False,
        ),
        (
            "https://jira.internal",
            "https://jira.internal",
            "https://jira.internal/start",
            "/login",
            "10.0.0.42",
            "other.example",
            False,
        ),
        (
            "https://jira.internal",
            "https://jira.internal",
            "https://jira.internal/start",
            "/login",
            "169.254.169.254",
            "jira.internal",
            False,
        ),
        (
            "https://jira.internal",
            None,
            "https://jira.internal/start",
            "/login",
            "10.0.0.42",
            "jira.internal",
            True,
        ),
    ],
)
def test_redirect_own_operator_origin(
    base, operator, source, location, address, allowlist, allowed
):
    """Grant only the scoped private allowance, never the broader old waiver."""
    response = requests.Response()
    response.status_code = 302
    response.url = source
    response.headers["Location"] = location
    response._content_consumed = True
    with (
        patch.dict(os.environ, {"MCP_ALLOWED_URL_DOMAINS": allowlist}),
        patch(
            "mcp_atlassian.utils.urls.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", (address, 0))],
        ),
        patch.object(response, "close") as close,
    ):
        hook = make_ssrf_redirect_hook(base, operator_url=operator)
        if allowed:
            assert hook(response) is response
            close.assert_not_called()
        else:
            with pytest.raises(ValueError, match="Redirect blocked"):
                hook(response)
            close.assert_called_once()


@pytest.mark.security_regression
def test_operator_origin_redirect_dns_failure_is_blocked():
    """An operator-trusted transport must not defer a failed redirect DNS check."""
    base = "https://jira.internal"
    response = requests.Response()
    response.status_code = 302
    response.url = base
    response.headers["Location"] = "/login"
    with (
        patch.dict(os.environ, {"MCP_ALLOWED_URL_DOMAINS": ""}),
        patch(
            "mcp_atlassian.utils.urls.socket.getaddrinfo", side_effect=socket.gaierror()
        ),
        patch.object(response, "close") as close,
        pytest.raises(ValueError, match="DNS resolution failed"),
    ):
        make_ssrf_redirect_hook(base, operator_url=base)(response)
    close.assert_called_once()


def test_malformed_redirect_location_closes_response():
    response = requests.Response()
    response.status_code = 302
    response.url = "https://jira.example.com"
    response.headers["Location"] = "https://[invalid"
    with (
        patch.object(response, "close") as close,
        pytest.raises(ValueError, match="invalid Location"),
    ):
        make_ssrf_redirect_hook()(response)
    close.assert_called_once()


@pytest.mark.security_regression
@pytest.mark.parametrize("service", ["jira", "confluence"])
@pytest.mark.parametrize("operator_configured", [True, False])
def test_real_client_session_redirect_policy(service, operator_configured, monkeypatch):
    """Verify actual Jira/Confluence clients install the scoped response hook."""
    from mcp_atlassian.confluence.client import ConfluenceClient
    from mcp_atlassian.confluence.config import ConfluenceConfig
    from mcp_atlassian.jira.client import JiraClient
    from mcp_atlassian.jira.config import JiraConfig

    service_url = "https://dc.internal"
    monkeypatch.setenv("MCP_ALLOWED_URL_DOMAINS", "")
    if operator_configured:
        monkeypatch.setenv(f"{service.upper()}_URL", service_url)
    else:
        monkeypatch.delenv(f"{service.upper()}_URL", raising=False)

    client_class, config_class = (
        (JiraClient, JiraConfig)
        if service == "jira"
        else (ConfluenceClient, ConfluenceConfig)
    )
    with (
        patch(f"mcp_atlassian.{service}.client.{service.capitalize()}") as mock_api,
        patch(f"mcp_atlassian.{service}.client.configure_ssl_verification"),
        patch(
            "mcp_atlassian.utils.urls.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("10.0.0.42", 0))],
        ),
    ):
        mock_api.return_value._session = requests.Session()
        client = client_class(
            config=config_class(
                url=service_url, auth_type="pat", personal_token="synthetic"
            )
        )
        session = getattr(client, service)._session
        assert session.hooks["response"]
        response = requests.Response()
        response.status_code = 302
        response.url = service_url + "/start"
        response.headers["Location"] = "/login"
        with patch.object(response, "close") as close:
            if operator_configured:
                for hook in session.hooks["response"]:
                    assert hook(response) is response
                close.assert_not_called()
            else:
                with pytest.raises(ValueError, match="Redirect blocked"):
                    for hook in session.hooks["response"]:
                        hook(response)
                close.assert_called_once()
        session.close()


def test_owned_origin_does_not_change_explicit_allowlist_dns_behavior():
    """A configured proxy can still resolve an explicitly allowlisted hostname."""
    base = "https://jira.internal"
    response = requests.Response()
    response.status_code = 302
    response.url = base
    response.headers["Location"] = "/login"
    with (
        patch.dict(os.environ, {"MCP_ALLOWED_URL_DOMAINS": "jira.internal"}),
        patch(
            "mcp_atlassian.utils.urls.socket.getaddrinfo", side_effect=socket.gaierror()
        ),
    ):
        assert make_ssrf_redirect_hook(base, operator_url=base)(response) is response
