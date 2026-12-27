"""Check the configured Jira and Confluence credentials for ``--check``."""

import os
from collections.abc import Callable
from typing import Any

import click
import requests


def _jira_user() -> dict[str, Any]:
    from mcp_atlassian.jira import JiraFetcher

    return JiraFetcher().jira.myself()


def _confluence_user() -> dict[str, Any]:
    from mcp_atlassian.confluence import ConfluenceFetcher

    return ConfluenceFetcher().get_current_user_info()


def _describe(error: BaseException) -> str:
    """Explain a failure without repeating response bodies or credentials."""
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, requests.exceptions.SSLError):
            return "the TLS certificate could not be verified."
        if isinstance(cause, requests.exceptions.ConnectionError):
            return "the site could not be reached. Check the URL and the network."
        if isinstance(cause, requests.exceptions.Timeout):
            return "the site did not answer in time."
        response = getattr(cause, "response", None)
        status = getattr(response, "status_code", None)
        if status == 401:
            return "HTTP 401. The site refused the username or token."
        if status == 403:
            return "HTTP 403. The token is wrong or the account has no access."
        if status:
            return f"HTTP {status}. Check the URL."
        cause = cause.__cause__ or cause.__context__
    if isinstance(error, ValueError):
        # Configuration errors name the variables to set.
        return str(error)
    return f"unexpected {type(error).__name__}. Run again with -vv for details."


def run_check() -> int:
    """Sign in to each configured service once and report who the user is.

    Returns:
        0 when every configured service accepted the credentials, 1 otherwise.
    """
    services: dict[str, tuple[str | None, Callable[[], dict[str, Any]]]] = {
        "Jira": (os.getenv("JIRA_URL"), _jira_user),
        "Confluence": (os.getenv("CONFLUENCE_URL"), _confluence_user),
    }
    configured = {name: item for name, item in services.items() if item[0]}
    if not configured:
        click.echo("No service configured. Set JIRA_URL, CONFLUENCE_URL or both.")
        return 1

    failed = False
    for name, (url, get_user) in configured.items():
        try:
            user = get_user()
        except Exception as error:  # noqa: BLE001 - report every failure and go on
            failed = True
            click.echo(f"{name}: FAILED for {url}: {_describe(error)}")
            continue
        who = user.get("displayName") if isinstance(user, dict) else None
        # Confluence answers a request without valid credentials as "Anonymous".
        if not who or user.get("type") == "anonymous":
            failed = True
            click.echo(f"{name}: FAILED for {url}: the site did not name a user.")
            continue
        click.echo(f"{name}: OK, connected to {url} as {who}")
    return 1 if failed else 0
