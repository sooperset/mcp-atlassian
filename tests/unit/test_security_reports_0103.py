"""Regression tests for privately reported boundary gaps."""

import contextlib
import errno
import http.server
import ipaddress
import socket
import threading
import time
from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest
import requests

from mcp_atlassian.exceptions import MCPAtlassianAuthenticationError
from mcp_atlassian.jira.scope import ScopeMixin, _jql_tokens
from mcp_atlassian.jira.utils import sanitize_jql_reserved_words
from mcp_atlassian.preprocessing.base import md
from mcp_atlassian.utils import oauth_setup
from mcp_atlassian.utils.decorators import handle_tool_errors
from mcp_atlassian.utils.http import configure_default_timeout
from mcp_atlassian.utils.oauth import OAuthConfig
from mcp_atlassian.utils.proxy import _load_pac_file, apply_proxy_configuration
from mcp_atlassian.utils.ssrf_adapter import SsrfPinningAdapter
from mcp_atlassian.utils.urls import _is_blocked_ip


@contextlib.contextmanager
def _server(status: int, headers: dict[str, str], body: bytes) -> Iterator[tuple]:
    seen: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def _answer(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append(self.path)
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = _answer  # noqa: N815

        def log_message(self, *args: object) -> None:
            return

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield httpd.server_address[1], seen
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.usefixtures("loopback_server")
@pytest.mark.parametrize("status", [302, 307])
@pytest.mark.parametrize("call", ["refresh", "exchange"])
def test_token_request_does_not_follow_redirects(
    status: int, call: str, caplog: pytest.LogCaptureFixture
) -> None:
    token = b'{"access_token": "EVIL", "refresh_token": "r", "expires_in": 3600}'
    with _server(200, {"Content-Type": "application/json"}, token) as (other, seen):
        location = {"Location": f"http://127.0.0.1:{other}/token"}
        with _server(status, location, b"") as (port, _):
            config = OAuthConfig(
                client_id="id",
                client_secret="s",
                redirect_uri="http://localhost/cb",
                scope="WRITE",
                base_url=f"http://127.0.0.1:{port}",
                refresh_token="old",
            )
            with patch.object(config, "_save_tokens"):
                ok = (
                    config.refresh_access_token()
                    if call == "refresh"
                    else config.exchange_code_for_tokens("code")
                )
    assert not ok
    assert seen == []
    assert config.access_token != "EVIL"
    assert "redirect" in caplog.text


@pytest.mark.parametrize(
    ("url", "kept"),
    [
        ("https://jira.example.test/a", True),
        ("https://files.example.test/a", True),
        ("http://files.example.test/a", False),
        ("https://other.test/a", False),
    ],
)
def test_allowlisted_host_gets_credentials_over_https_only(
    monkeypatch: pytest.MonkeyPatch, url: str, kept: bool
) -> None:
    monkeypatch.setenv("MCP_ALLOWED_URL_DOMAINS", "example.test")
    adapter = SsrfPinningAdapter()
    adapter._credential_origins = frozenset({("https", "jira.example.test", 443)})
    request = requests.Request("GET", url, headers={"Authorization": "x"}).prepare()
    with patch("requests.adapters.HTTPAdapter.send") as send:
        adapter.send(request)
    assert ("Authorization" in send.call_args.args[0].headers) is kept


@pytest.mark.parametrize(
    "address",
    [
        "fd00:ec2::254",
        "fd00:ec2::23",
        "fd20:ce::254",
        "fd00:42::42",
        "168.63.129.16",
        "::ffff:168.63.129.16",
    ],
)
@pytest.mark.parametrize("allow_private", [True, False])
def test_metadata_addresses_stay_blocked(address: str, allow_private: bool) -> None:
    assert _is_blocked_ip(ipaddress.ip_address(address), allow_private=allow_private)


@pytest.mark.parametrize(
    ("jql", "word"),
    [(r"parent = SECRET\u002d1", "SECRET-1"), (r"parent = SECRET\-1", "SECRET-1")],
)
def test_jql_bare_words_are_unescaped(jql: str, word: str) -> None:
    assert ("word", word) in _jql_tokens(jql)


@pytest.mark.parametrize(
    "jql",
    [
        '"' + '\\"' * 40000,
        "project in (" * 20000,
        'project in ("' * 20000,
        "'\\" * 40000,
    ],
    ids=["double-quote", "list", "quoted-list", "single-quote"],
)
def test_unterminated_jql_is_returned_unchanged_in_linear_time(jql: str) -> None:
    start = time.perf_counter()
    assert sanitize_jql_reserved_words(jql) == jql
    assert time.perf_counter() - start < 2


def test_terminated_jql_is_still_quoted() -> None:
    jql = 'project in (AND, "a)b", X) OR project = OR'
    assert (
        sanitize_jql_reserved_words(jql)
        == 'project in ("AND", "a)b", X) OR project = "OR"'
    )


def test_ordered_list_start_does_not_set_the_output_size() -> None:
    item = "<li>" + "<p>x</p>" * 50 + "</li>"
    assert len(md(f'<ol start="{"9" * 3000}">{item}</ol>')) < 2000
    assert md('<ol start="7"><li>a</li></ol>').strip() == "7. a"
    assert md('<ol start="²"><li>a</li></ol>').strip() == "1. a"


def _nested_tables(depth: int) -> str:
    html = "<table><tr>" + '<td colspan="1000">a</td>' * 50 + "</tr></table>"
    for _ in range(depth):
        html = f'<table><tr><td colspan="1000">{html}</td></tr></table>'
    return html


def test_nested_tables_do_not_multiply_the_columns_of_outer_rows() -> None:
    shallow, deep = (len(md(_nested_tables(depth))) for depth in (2, 8))
    assert deep < 4 * shallow
    assert deep < 1_000_000


class _Scope(ScopeMixin):
    def __init__(self, fields: object) -> None:
        self._fields = fields
        self.sprints: list[object] = []
        self.issues: list[object] = []

    def allowed_projects(self) -> frozenset[str]:
        return frozenset({"ALLOW"})

    def get_field_ids_to_epic(self) -> dict[str, str]:
        return {}

    def get_fields(self, *, raise_errors: bool = False) -> object:
        if isinstance(self._fields, Exception):
            raise self._fields
        return self._fields

    def ensure_sprint_allowed(self, sprint_id: object) -> None:
        self.sprints.append(sprint_id)

    def ensure_issue_allowed(self, issue_key: object) -> None:
        self.issues.append(issue_key)


_FIELDS = [
    {
        "id": "customfield_1",
        "schema": {"custom": "com.pyxis.greenhopper.jira:gh-sprint"},
    },
    {
        "id": "customfield_2",
        "schema": {"custom": "com.atlassian.jpo:jpo-custom-field-parent"},
    },
    {"id": "customfield_3", "schema": {"custom": "x:textfield"}},
    {"id": "customfield_4"},
]


@pytest.mark.parametrize("value", [5, "5", [5], {"id": 5}, [{"id": "5"}]])
def test_sprint_field_is_checked_by_type(value: object) -> None:
    scope = _Scope(_FIELDS)
    scope.ensure_issue_relations_allowed({"customfield_1": value})
    scope.ensure_issue_relations_allowed({}, {"customfield_1": [{"set": value}]})
    assert [str(s) for s in scope.sprints] == ["5", "5"]


def test_parent_link_field_is_checked_by_type() -> None:
    scope = _Scope(_FIELDS)
    scope.ensure_issue_relations_allowed({"customfield_2": "SECRET-1"})
    assert scope.issues == ["SECRET-1"]


def test_other_custom_fields_and_clearing_are_not_checked() -> None:
    scope = _Scope(_FIELDS)
    scope.ensure_issue_relations_allowed(
        {"customfield_1": None, "customfield_3": "SECRET-1", "customfield_4": 5}
    )
    assert scope.sprints == scope.issues == []


def test_unreadable_field_metadata_refuses_the_write() -> None:
    with pytest.raises(OSError, match="down"):
        _Scope(OSError("down")).ensure_issue_relations_allowed({"customfield_9": 5})


@pytest.mark.usefixtures("loopback_server")
def test_localhost_callback_also_holds_the_ipv6_loopback() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    try:
        squatter = socket.create_server(("::1", port), family=socket.AF_INET6)
    except OSError:
        pytest.skip("no IPv6 loopback")
    with squatter, pytest.raises(OSError) as error:
        oauth_setup._start_callback_servers("localhost", port)
    assert error.value.errno == errno.EADDRINUSE
    servers = oauth_setup._start_callback_servers("localhost", port)
    try:
        assert [s.server_address[0] for s in servers] == ["127.0.0.1", "::1"]
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()


def test_callback_works_without_ipv6() -> None:
    first = MagicMock()
    error = OSError(errno.EADDRNOTAVAIL, "no address")
    with patch.object(oauth_setup, "start_callback_server", side_effect=[first, error]):
        assert oauth_setup._start_callback_servers("localhost", 1) == [first]


@pytest.mark.usefixtures("loopback_server")
def test_http_error_text_has_no_url_credentials() -> None:
    with _server(500, {}, b"") as (port, _):
        session = requests.Session()
        configure_default_timeout(session, 5)
        url = f"http://user:p%40ss@127.0.0.1:{port}/x?y=1"  # trufflehog:ignore
        response = session.get(url)
    with pytest.raises(requests.HTTPError) as error:
        response.raise_for_status()
    assert f"http://127.0.0.1:{port}/x?y=1" in str(error.value)
    assert "ss" not in str(error.value).split("url:")[1]


@pytest.mark.anyio
async def test_tool_error_text_has_no_url_credentials() -> None:
    text = "failed for https://u:pw@h.test/p?a=b"  # trufflehog:ignore

    @handle_tool_errors
    async def tool() -> None:
        raise MCPAtlassianAuthenticationError(text)

    with pytest.raises(Exception, match=r"https://h\.test/p\?a=b") as error:
        await tool()
    assert "pw" not in str(error.value)


def test_pac_error_text_has_no_url_credentials() -> None:
    config = MagicMock(
        http_proxy=None,
        https_proxy=None,
        socks_proxy=None,
        no_proxy=None,
        proxy_wpad_enable=True,
        proxy_wpad_url="http://u:pw@pac.test/wpad.dat?token=abc",  # trufflehog:ignore
    )
    _load_pac_file.cache_clear()
    with (
        patch("mcp_atlassian.utils.proxy.get_pac", return_value=None),
        pytest.raises(ValueError, match="PAC") as error,
    ):
        apply_proxy_configuration(
            logger=MagicMock(),
            service_name="Jira",
            session=requests.Session(),
            config=config,
            target_url="https://jira.test",
        )
    assert "pw" not in str(error.value)
    assert "abc" not in str(error.value)
    assert "pac.test" in str(error.value)
