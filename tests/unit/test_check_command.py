"""``mcp-atlassian --check`` signs in once per service and reports the result."""

import json
import logging
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest
from click.testing import CliRunner

from mcp_atlassian import main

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
        for name in ("JIRA_URL", "CONFLUENCE_URL"):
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
