"""Check the configured Jira and Confluence credentials for ``--check``."""

import os
import re
from collections.abc import Callable
from typing import Any

import click
import requests

from mcp_atlassian.utils.env import get_cloud_id_from_env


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
    if isinstance(error, requests.exceptions.RequestException):
        # The message can quote a header or the URL, credentials included.
        return (
            f"the request could not be sent ({type(error).__name__}). Check the URL "
            "and look for stray characters in the token."
        )
    if isinstance(error, ValueError):
        # Configuration errors name the variables to set.
        return str(error)
    return f"unexpected {type(error).__name__}. Run again with -vv for details."


def _without_login(url: str) -> str:
    """Drop any ``user:password@`` from a URL before printing it."""
    return re.sub(r"^([A-Za-z][A-Za-z0-9+.-]*://)?[^/?#]*@", r"\1", url)


def _site(service: str) -> str | None:
    """Name the site a service is set up for, or None when it is not set up.

    A shared Cloud ID alone does not say which services are wanted, so it counts
    only for a service that also has a username.
    """
    prefix = service.upper()
    if url := os.getenv(f"{prefix}_URL"):
        return _without_login(url)
    cloud_id = get_cloud_id_from_env(service)
    if cloud_id and os.getenv(f"{prefix}_USERNAME"):
        return f"Cloud ID {cloud_id}"
    return None


def run_check() -> int:
    """Sign in to each configured service once and report who the user is.

    Returns:
        0 when every configured service accepted the credentials, 1 otherwise.
    """
    services: dict[str, tuple[str | None, Callable[[], dict[str, Any]]]] = {
        "Jira": (_site("jira"), _jira_user),
        "Confluence": (_site("confluence"), _confluence_user),
    }
    configured = {name: item for name, item in services.items() if item[0]}
    if not configured:
        click.echo(
            "No service configured. Set JIRA_URL, CONFLUENCE_URL or both, or a "
            "Cloud ID with the service's username and API token."
        )
        return 1

    failed = False
    for name, (site, get_user) in configured.items():
        try:
            user = get_user()
        except Exception as error:  # noqa: BLE001 - report every failure and go on
            failed = True
            click.echo(f"{name}: FAILED for {site}: {_describe(error)}")
            continue
        who = user.get("displayName") if isinstance(user, dict) else None
        # Confluence answers a request without valid credentials as "Anonymous".
        if not who or user.get("type") == "anonymous":
            failed = True
            click.echo(f"{name}: FAILED for {site}: the site did not name a user.")
            continue
        click.echo(f"{name}: OK, connected to {site} as {who}")
    return 1 if failed else 0
