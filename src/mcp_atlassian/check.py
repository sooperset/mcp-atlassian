"""Check the configured Jira and Confluence credentials for ``--check``."""

import os
from collections.abc import Callable
from typing import Any

import click
import requests

from mcp_atlassian.utils.credential_command import (
    deferred_pat_outranks,
    get_resolver,
)
from mcp_atlassian.utils.env import get_cloud_id_from_env
from mcp_atlassian.utils.ssrf_adapter import redact_url_text


def _config(service: str, config_class: Any) -> Any:
    """Pick the credentials the server would use, running *_COMMAND helpers.

    Mirrors ``main_lifespan`` and ``get_*_fetcher``: a deferred command runs only
    when nothing loaded eagerly or when its personal token outranks what did,
    and a failing command falls back to the eagerly loaded configuration.
    """
    resolver = get_resolver()
    deferred = resolver.has_deferred_credentials(service)
    loaded = None
    try:
        config = config_class.from_env()
        if config.is_auth_configured():
            loaded = config
    except ValueError:
        if not deferred:
            raise
    if deferred and (
        loaded is None
        or deferred_pat_outranks(
            service, is_cloud=loaded.is_cloud, auth_type=loaded.auth_type
        )
    ):
        try:
            resolver.resolve(service)
        except ValueError:
            if loaded is None:
                raise
        else:
            return config_class.from_env()
    return loaded if loaded is not None else config_class.from_env()


def _jira_user() -> dict[str, Any]:
    from mcp_atlassian.jira import JiraConfig, JiraFetcher

    return JiraFetcher(config=_config("jira", JiraConfig)).jira.myself()


def _confluence_user() -> dict[str, Any]:
    from mcp_atlassian.confluence import ConfluenceConfig, ConfluenceFetcher

    config = _config("confluence", ConfluenceConfig)
    return ConfluenceFetcher(config=config).get_current_user_info()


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
        # The text of these errors quotes the rejected header value or URL.
        if isinstance(cause, requests.exceptions.InvalidHeader):
            return (
                "a token or custom header cannot be sent. Check it for line breaks "
                "and leading spaces."
            )
        if isinstance(
            cause,
            requests.exceptions.InvalidURL
            | requests.exceptions.InvalidSchema
            | requests.exceptions.MissingSchema,
        ):
            return (
                "the site or proxy URL is not valid. Check that it starts with "
                "https:// or http:// and that its host and port are right."
            )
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
        return redact_url_text(str(error))
    return f"unexpected {type(error).__name__}. Run again with -vv for details."


def _shown_url(url: str) -> str:
    """Return ``url`` without user info, query or fragment."""
    shown = redact_url_text(url)
    # An "@" that is left belongs to user info in a malformed URL.
    return "the configured URL" if "@" in shown else shown


def _site(service: str) -> str | None:
    """Name the site a service is set up for, or None when it is not set up.

    A shared Cloud ID alone does not say which services are wanted, so it counts
    only for a service that also has a username.
    """
    prefix = service.upper()
    if url := os.getenv(f"{prefix}_URL"):
        return _shown_url(url)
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
