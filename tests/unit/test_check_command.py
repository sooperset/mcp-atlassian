"""``mcp-atlassian --check`` signs in once per service and reports the result."""

import base64
import json
import logging
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest
import requests
from click.testing import CliRunner

from mcp_atlassian import main
from mcp_atlassian.utils.credential_command import CredentialCommandResolver

USERS = {"good-token": {"displayName": "Ada", "name": "ada", "key": "ada"}}


class _Site(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        token = self.headers.get("Authorization", "").removeprefix("Bearer ")
        if self.path.startswith("/rest/api/user/current") and token == "expired":
            # Confluence can answer a request without a valid login this way.
            status, body = 200, {"type": "anonymous", "displayName": "Anonymous"}
        elif token in USERS:
            status, body = 200, USERS[token]
        else:
            status, body = 401, {"message": "secret-detail"}
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


@pytest.fixture
def site():
    server = HTTPServer(("127.0.0.1", 0), _Site)
    Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def check(clean_environment, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)

    def run(**settings):
        for name in ("JIRA_URL", "CONFLUENCE_URL", "ATLASSIAN_CLOUD_ID"):
            monkeypatch.delenv(name, raising=False)
        for name, value in settings.items():
            monkeypatch.setenv(name, value)
        try:
            return CliRunner().invoke(main, ["--check"])
        finally:
            logging.disable(logging.NOTSET)

    return run


def test_names_the_user_for_each_configured_service(check, site):
    result = check(
        JIRA_URL=site,
        JIRA_PERSONAL_TOKEN="good-token",
        CONFLUENCE_URL=site,
        CONFLUENCE_PERSONAL_TOKEN="good-token",
    )
    assert result.exit_code == 0
    assert f"Jira: OK, connected to {site} as Ada" in result.output
    assert f"Confluence: OK, connected to {site} as Ada" in result.output


def test_one_refused_service_fails_the_check_but_both_are_reported(check, site):
    result = check(
        JIRA_URL=site,
        JIRA_PERSONAL_TOKEN="wrong-token",
        CONFLUENCE_URL=site,
        CONFLUENCE_PERSONAL_TOKEN="good-token",
    )
    assert result.exit_code == 1
    assert "Jira: FAILED" in result.output and "401" in result.output
    assert "Confluence: OK" in result.output
    assert "wrong-token" not in result.output
    assert "secret-detail" not in result.output


def test_anonymous_answer_is_not_a_login(check, site):
    result = check(CONFLUENCE_URL=site, CONFLUENCE_PERSONAL_TOKEN="expired")
    assert result.exit_code == 1
    assert "Confluence: FAILED" in result.output


def test_missing_token_names_the_variable(check):
    result = check(JIRA_URL="https://example.atlassian.net", JIRA_USERNAME="ada")
    assert result.exit_code == 1
    assert "JIRA_API_TOKEN" in result.output


def test_unreachable_site_and_empty_configuration(check):
    result = check(JIRA_URL="http://127.0.0.1:9", JIRA_PERSONAL_TOKEN="good-token")
    assert result.exit_code == 1
    assert "could not be reached" in result.output
    result = check()
    assert result.exit_code == 1
    assert "JIRA_URL" in result.output


def test_cloud_id_without_a_site_url_checks_the_services_with_a_username(
    check, monkeypatch
):
    """A scoped token needs only the Cloud ID. The gateway must be asked."""
    seen: list[str] = []

    def request(self, method, url, **kwargs):
        seen.append(url)
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"displayName": "Bot"}'
        return response

    monkeypatch.setattr(requests.Session, "request", request)
    result = check(
        ATLASSIAN_CLOUD_ID="cloud-1",
        JIRA_USERNAME="bot@example.com",
        JIRA_API_TOKEN="scoped-token",
    )
    assert result.exit_code == 0, result.output
    assert "Jira: OK, connected to Cloud ID cloud-1 as Bot" in result.output
    assert "Confluence" not in result.output
    assert seen
    assert all(
        url.startswith("https://api.atlassian.com/ex/jira/cloud-1/") for url in seen
    )


def test_cloud_id_with_a_missing_token_names_the_variable(check):
    result = check(ATLASSIAN_CLOUD_ID="cloud-1", JIRA_USERNAME="bot@example.com")
    assert result.exit_code == 1
    assert "JIRA_API_TOKEN" in result.output


@pytest.mark.parametrize(
    "settings",
    [
        {"JIRA_PERSONAL_TOKEN": "good\rsecret"},
        {"JIRA_PERSONAL_TOKEN": "good-token", "JIRA_CUSTOM_HEADERS": "X-Key=a\rsecret"},
    ],
    ids=["token", "custom-header"],
)
def test_rejected_header_value_is_not_printed(check, settings):
    result = check(JIRA_URL="http://127.0.0.1:9", **settings)
    assert result.exit_code == 1
    assert "secret" not in result.output
    assert "line breaks" in result.output


@pytest.mark.parametrize(
    "url, expected",
    [
        ("http://ada:secret@{host}", "for http://{host}: HTTP 401"),
        ("http://{host}/jira?token=secret", "for http://{host}/jira: HTTP 401"),
        ("ada:secret@jira.example.invalid", "URL is not valid"),
        ("https://ada:sec/secret@jira.example.invalid", "URL is not valid"),
        ("https://{login}@jira\u2100.invalid", "invalid characters"),
    ],
    ids=["user-info", "query", "no-scheme", "slash-in-password", "host-characters"],
)
def test_credentials_in_the_url_are_not_printed(check, site, url, expected):
    host = site.removeprefix("http://")
    # a literal login in every URL would trip the secret scan
    url = url.format(host=host, login="ada:secret")
    result = check(JIRA_URL=url, JIRA_PERSONAL_TOKEN="wrong-token")
    assert result.exit_code == 1
    assert "secret" not in result.output
    assert "ada" not in result.output
    assert expected.format(host=host) in result.output


def test_credentials_in_the_url_are_not_printed_on_success(check, site, monkeypatch):
    login = "Basic " + base64.b64encode(b"ada:secret").decode()
    monkeypatch.setitem(USERS, login, {"displayName": "Ada"})
    result = check(
        JIRA_URL=site.replace("http://", "http://ada:secret@"),
        JIRA_PERSONAL_TOKEN="good-token",
    )
    assert result.exit_code == 0
    assert f"Jira: OK, connected to {site} as Ada" in result.output


def test_url_without_a_scheme_is_named(check):
    result = check(JIRA_URL="jira.example.invalid", JIRA_PERSONAL_TOKEN="good-token")
    assert result.exit_code == 1
    assert "for jira.example.invalid: " in result.output
    assert "https://" in result.output


def _token_command(token: str) -> str:
    return f'"{sys.executable}" -c "print(\'{token}\')"'


def test_token_command_is_run_before_signing_in(check, site, monkeypatch):
    """The server runs *_TOKEN_COMMAND on first use, so --check must too."""
    monkeypatch.setattr(
        "mcp_atlassian.check.get_resolver", lambda: CredentialCommandResolver()
    )
    result = check(
        JIRA_URL=site, JIRA_PERSONAL_TOKEN_COMMAND=_token_command("good-token")
    )
    assert result.exit_code == 0, result.output
    assert f"Jira: OK, connected to {site} as Ada" in result.output


def test_failing_token_command_is_reported(check, site, monkeypatch):
    monkeypatch.setattr(
        "mcp_atlassian.check.get_resolver", lambda: CredentialCommandResolver()
    )
    result = check(
        JIRA_URL=site,
        JIRA_PERSONAL_TOKEN_COMMAND=f'"{sys.executable}" -c "raise SystemExit(3)"',
    )
    assert result.exit_code == 1
    assert "JIRA_PERSONAL_TOKEN_COMMAND" in result.output
    assert "exit code 3" in result.output


def test_failing_lower_priority_command_does_not_hide_a_working_token(
    check, site, monkeypatch
):
    """With a static PAT the server never runs the API-token command."""
    monkeypatch.setattr(
        "mcp_atlassian.check.get_resolver", lambda: CredentialCommandResolver()
    )
    result = check(
        JIRA_URL=site,
        JIRA_PERSONAL_TOKEN="good-token",
        JIRA_USERNAME="ada",
        JIRA_API_TOKEN_COMMAND=f'"{sys.executable}" -c "raise SystemExit(3)"',
    )
    assert result.exit_code == 0, result.output
    assert "Jira: OK" in result.output


def test_failing_outranking_command_falls_back_like_the_server(
    check, site, monkeypatch
):
    """A failing PAT command falls back to the Basic credentials that loaded."""
    monkeypatch.setattr(
        "mcp_atlassian.check.get_resolver", lambda: CredentialCommandResolver()
    )
    seen: list[str] = []
    original = _Site.do_GET

    def do_get(self):
        seen.append(self.headers.get("Authorization", ""))
        original(self)

    monkeypatch.setattr(_Site, "do_GET", do_get)
    result = check(
        JIRA_URL=site,
        JIRA_USERNAME="ada",
        JIRA_API_TOKEN="basic-secret",
        JIRA_PERSONAL_TOKEN_COMMAND=f'"{sys.executable}" -c "raise SystemExit(3)"',
    )
    assert seen and all(h.startswith("Basic ") for h in seen)
    assert "JIRA_PERSONAL_TOKEN_COMMAND" not in result.output
