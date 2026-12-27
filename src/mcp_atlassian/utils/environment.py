"""Utility functions related to environment checking."""

import logging
import os

from .env import get_cloud_id_from_env, is_env_truthy
from .urls import is_atlassian_cloud_url

logger = logging.getLogger("mcp-atlassian.utils.environment")


def _check_service_auth(
    service_name: str,
    service_url: str | None,
    client_id_envs: tuple[str, str],
    client_secret_envs: tuple[str, str],
    access_token_envs: tuple[str, str],
    username_env: str,
    api_env: str,
    pat_env: str,
    client_cert_env: str | None = None,
) -> bool:
    """Detect whether a single Atlassian service is authenticated.

    Args:
        service_name: Human-readable service name (e.g. ``"Confluence"``).
        service_url: URL of the service instance. None means Cloud, reached by
            its Cloud ID.
        client_id_envs: ``(shared_env, service_env)`` pair for OAuth client ID.
        client_secret_envs: ``(shared_env, service_env)`` pair for OAuth client secret.
        access_token_envs: ``(shared_env, service_env)`` pair for OAuth access token.
        username_env: Env var name for the Basic Auth username.
        api_env: Env var name for the Basic Auth API token / password.
        pat_env: Env var name for the Personal Access Token (Server/DC only).
        client_cert_env: Env var name for the client certificate path
            (mTLS, Server/DC only).

    Returns:
        ``True`` when a valid auth configuration is detected, ``False`` otherwise.
    """
    is_cloud = is_atlassian_cloud_url(service_url) if service_url else True

    client_id = os.getenv(client_id_envs[0]) or os.getenv(client_id_envs[1])
    client_secret = os.getenv(client_secret_envs[0]) or os.getenv(client_secret_envs[1])
    access_token = os.getenv(access_token_envs[0]) or os.getenv(access_token_envs[1])
    cloud_id = os.getenv("ATLASSIAN_OAUTH_CLOUD_ID")

    # Cloud OAuth check (needs cloud_id)
    if all([client_id, client_secret, cloud_id]):
        logger.info("Using %s OAuth 2.0 (3LO) authentication (Cloud)", service_name)
        return True

    # DC OAuth check (no cloud_id, but has client credentials + non-cloud URL)
    if not is_cloud and client_id and client_secret:
        logger.info("Using %s OAuth 2.0 authentication (Data Center)", service_name)
        return True

    # Cloud BYO access token
    if all([access_token, cloud_id]):
        logger.info(
            "Using %s OAuth 2.0 (3LO) authentication (Cloud) "
            "with provided access token",
            service_name,
        )
        return True

    # DC BYO access token (no cloud_id, non-cloud URL)
    if not is_cloud and access_token:
        logger.info(
            "Using %s OAuth 2.0 authentication (Data Center) "
            "with provided access token",
            service_name,
        )
        return True

    if is_cloud:  # Cloud non-OAuth
        if os.getenv(username_env) and os.getenv(api_env):
            logger.info("Using %s Cloud Basic Authentication (API Token)", service_name)
            return True
    else:  # Server/Data Center non-OAuth
        if os.getenv(pat_env) or (os.getenv(username_env) and os.getenv(api_env)):
            logger.info(
                "Using %s Server/Data Center authentication (PAT or Basic Auth)",
                service_name,
            )
            return True
        if client_cert_env and os.getenv(client_cert_env):
            logger.info("Using %s mTLS client certificate authentication", service_name)
            return True

    return False


def get_missing_service_settings(
    service: str, *, site_alone_is_incomplete: bool = True
) -> list[str]:
    """Name the settings a skipped service still needs.

    Args:
        service: Service name (``"jira"`` or ``"confluence"``).
        site_alone_is_incomplete: Whether a URL or Cloud ID without any
            credential counts as incomplete. Pass ``False`` when clients can
            send their own credentials with each request.

    Returns:
        Environment variable names, never their values, for the login method
        that is closest to complete. Empty when the service is left unset,
        receives its credentials later, or has no setting missing.
    """
    if is_env_truthy("ATLASSIAN_OAUTH_ENABLE") or is_env_truthy(
        "ATLASSIAN_EXTERNAL_AUTH_ENABLE"
    ):
        return []

    prefix = service.upper()

    # Each setting lists the names that can provide it. The first is reported.
    def oauth(name: str) -> tuple[str, ...]:
        return (f"ATLASSIAN_OAUTH_{name}", f"{prefix}_OAUTH_{name}")

    username = (f"{prefix}_USERNAME",)
    api_token = (f"{prefix}_API_TOKEN", f"{prefix}_API_TOKEN_COMMAND")
    personal_token = (f"{prefix}_PERSONAL_TOKEN", f"{prefix}_PERSONAL_TOKEN_COMMAND")
    client_cert = (f"{prefix}_CLIENT_CERT",)
    oauth_client = [oauth("CLIENT_ID"), oauth("CLIENT_SECRET")]
    oauth_app = [oauth("REDIRECT_URI"), oauth("SCOPE")]
    access_token = oauth("ACCESS_TOKEN")
    oauth_cloud_id = ("ATLASSIAN_OAUTH_CLOUD_ID",)

    def is_set(names: tuple[str, ...]) -> bool:
        return any(os.getenv(name) for name in names)

    url = os.getenv(f"{prefix}_URL")
    url_setting = (f"{prefix}_URL",)
    cloud_id = get_cloud_id_from_env(service)
    # Login methods as (credentials, other required settings), default first.
    methods: list[tuple[list[tuple[str, ...]], list[tuple[str, ...]]]]
    if is_atlassian_cloud_url(url) if url else cloud_id:
        methods = [
            ([username, api_token], []),
            (oauth_client, [*oauth_app, oauth_cloud_id]),
            ([access_token], [oauth_cloud_id]),
        ]
        if not url:
            # A Cloud ID can't stand in for the URL of a Server/DC login.
            methods += [
                ([personal_token], [url_setting]),
                ([client_cert], [url_setting]),
            ]
        if all(map(is_set, (*oauth_client, *oauth_app))):
            # Config loading picks OAuth here, even without the cloud ID.
            methods = [(oauth_client, [oauth_cloud_id])]
    else:
        methods = [
            ([personal_token], []),
            ([username, api_token], []),
            (oauth_client, []),
            ([access_token], []),
            ([client_cert], []),
        ]

    # Shared settings alone may belong to the other service.
    has_own_credential = any(
        os.getenv(name)
        for names in (
            username,
            api_token,
            personal_token,
            client_cert,
            *oauth_client,
            access_token,
        )
        for name in names
        if name.startswith(prefix)
    )
    started = [method for method in methods if any(map(is_set, method[0]))]
    if url or os.getenv(f"{prefix}_CLOUD_ID", "").strip():
        if not (started or has_own_credential or site_alone_is_incomplete):
            return []
    elif not has_own_credential:
        return []

    missing = min(
        (
            [names[0] for names in (*credentials, *others) if not is_set(names)]
            for credentials, others in started or methods[:1]
        ),
        key=len,
    )
    return missing if url or cloud_id else [*url_setting, *missing]


def get_available_services(
    headers: dict[str, str] | None = None,
) -> dict[str, bool | None]:
    """Determine which services are available based on environment variables and optional headers."""
    headers = headers or {}

    confluence_url = os.getenv("CONFLUENCE_URL")
    confluence_is_setup = False
    if confluence_url or get_cloud_id_from_env("confluence"):
        confluence_is_setup = _check_service_auth(
            service_name="Confluence",
            service_url=confluence_url,
            client_id_envs=("ATLASSIAN_OAUTH_CLIENT_ID", "CONFLUENCE_OAUTH_CLIENT_ID"),
            client_secret_envs=(
                "ATLASSIAN_OAUTH_CLIENT_SECRET",
                "CONFLUENCE_OAUTH_CLIENT_SECRET",
            ),
            access_token_envs=(
                "ATLASSIAN_OAUTH_ACCESS_TOKEN",
                "CONFLUENCE_OAUTH_ACCESS_TOKEN",
            ),
            username_env="CONFLUENCE_USERNAME",
            api_env="CONFLUENCE_API_TOKEN",
            pat_env="CONFLUENCE_PERSONAL_TOKEN",
            client_cert_env="CONFLUENCE_CLIENT_CERT",
        )

    if not confluence_is_setup and os.getenv("ATLASSIAN_OAUTH_ENABLE", "").lower() in (
        "true",
        "1",
        "yes",
    ):
        confluence_is_setup = True
        logger.info(
            "Using Confluence minimal OAuth configuration "
            "- expecting user-provided tokens via headers"
        )

    if not confluence_is_setup and is_env_truthy("ATLASSIAN_EXTERNAL_AUTH_ENABLE"):
        confluence_is_setup = True
        logger.info(
            "Using Confluence external auth passthrough mode "
            "- auth headers injected by upstream proxy"
        )

    if not confluence_is_setup:
        from mcp_atlassian.utils.credential_command import get_resolver

        if get_resolver().has_deferred_credentials("confluence"):
            confluence_is_setup = True
            logger.info(
                "Confluence has deferred credential commands configured "
                "- credentials will be resolved on first use"
            )

    if not confluence_is_setup:
        confluence_token = headers.get("X-Atlassian-Confluence-Personal-Token")
        confluence_url_header = headers.get("X-Atlassian-Confluence-Url")

        if confluence_token and confluence_url_header:
            confluence_is_setup = True
            logger.info("Using Confluence authentication from header personal token")

    jira_url = os.getenv("JIRA_URL")
    jira_is_setup = False
    if jira_url or get_cloud_id_from_env("jira"):
        jira_is_setup = _check_service_auth(
            service_name="Jira",
            service_url=jira_url,
            client_id_envs=("ATLASSIAN_OAUTH_CLIENT_ID", "JIRA_OAUTH_CLIENT_ID"),
            client_secret_envs=(
                "ATLASSIAN_OAUTH_CLIENT_SECRET",
                "JIRA_OAUTH_CLIENT_SECRET",
            ),
            access_token_envs=(
                "ATLASSIAN_OAUTH_ACCESS_TOKEN",
                "JIRA_OAUTH_ACCESS_TOKEN",
            ),
            username_env="JIRA_USERNAME",
            api_env="JIRA_API_TOKEN",
            pat_env="JIRA_PERSONAL_TOKEN",
            client_cert_env="JIRA_CLIENT_CERT",
        )

    if not jira_is_setup and os.getenv("ATLASSIAN_OAUTH_ENABLE", "").lower() in (
        "true",
        "1",
        "yes",
    ):
        jira_is_setup = True
        logger.info(
            "Using Jira minimal OAuth configuration "
            "- expecting user-provided tokens via headers"
        )

    if not jira_is_setup and is_env_truthy("ATLASSIAN_EXTERNAL_AUTH_ENABLE"):
        jira_is_setup = True
        logger.info(
            "Using Jira external auth passthrough mode "
            "- auth headers injected by upstream proxy"
        )

    if not jira_is_setup:
        from mcp_atlassian.utils.credential_command import get_resolver as _get_resolver

        if _get_resolver().has_deferred_credentials("jira"):
            jira_is_setup = True
            logger.info(
                "Jira has deferred credential commands configured "
                "- credentials will be resolved on first use"
            )

    if not jira_is_setup:
        jira_token = headers.get("X-Atlassian-Jira-Personal-Token")
        jira_url_header = headers.get("X-Atlassian-Jira-Url")

        if jira_token and jira_url_header:
            jira_is_setup = True
            logger.info("Using Jira authentication from header personal token")

    if not confluence_is_setup:
        logger.info(
            "Confluence is not configured or required environment variables are missing."
        )
    if not jira_is_setup:
        logger.info(
            "Jira is not configured or required environment variables are missing."
        )

    return {"confluence": confluence_is_setup, "jira": jira_is_setup}
