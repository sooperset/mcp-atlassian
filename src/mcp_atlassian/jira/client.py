"""Base client module for Jira API interactions."""

import logging
import os
from collections.abc import Callable
from typing import Any, Literal
from urllib.parse import unquote

from atlassian import Jira
from atlassian.errors import ApiError
from requests import Session
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import RequestException

from mcp_atlassian.exceptions import MCPAtlassianAuthenticationError
from mcp_atlassian.utils.http import (
    configure_circuit_breaker,
    configure_concurrency,
    configure_default_timeout,
    configure_rate_limit,
    configure_retry,
)
from mcp_atlassian.utils.logging import (
    get_masked_session_headers,
    log_config_param,
)
from mcp_atlassian.utils.oauth import configure_oauth_session
from mcp_atlassian.utils.proxy import apply_proxy_configuration
from mcp_atlassian.utils.ssl import configure_ssl_verification
from mcp_atlassian.utils.ssrf_adapter import (
    bind_credentials_to_host,
    mount_ssrf_pinning,
)
from mcp_atlassian.utils.truncation import mark_truncated
from mcp_atlassian.utils.urls import make_ssrf_redirect_hook, path_segment
from mcp_atlassian.utils.user_agent import get_default_user_agent

from ..models.jira.adf import adf_to_markdown, markdown_to_adf
from ..preprocessing.base import MAX_USER_LOOKUPS_PER_CALL
from ..preprocessing.jira import JiraPreprocessor
from .config import JiraConfig, normalize_project_key

# Configure logging
logger = logging.getLogger("mcp-jira")

# A paged (nextPageToken) read stops after this many requests.
MAX_PAGED_REQUESTS = 100


class JiraClient:
    """Base client for Jira API interactions."""

    _field_ids_cache: list[dict[str, Any]] | None
    _current_user_account_id: str | None

    config: JiraConfig
    preprocessor: JiraPreprocessor

    def __init__(self, config: JiraConfig | None = None) -> None:
        """Initialize the Jira client with configuration options.

        Args:
            config: Optional configuration object (will use env vars if not provided)

        Raises:
            ValueError: If configuration is invalid or required credentials are missing
            MCPAtlassianAuthenticationError: If OAuth authentication fails
        """
        # Load configuration from environment variables if not provided
        self.config = config or JiraConfig.from_env()
        transport_url = self.config.url
        # Fixed, code-built gateway URLs that may keep the deployment proxy.
        # ``config.url`` can come from a request header, so it is never added.
        proxy_trusted_urls: list[str] = []

        # Initialize the Jira client based on auth type
        if self.config.auth_type == "oauth":
            if not self.config.oauth_config:
                error_msg = "OAuth authentication requires oauth_config"
                raise ValueError(error_msg)

            # Determine Cloud vs Data Center OAuth
            is_dc_oauth = (
                getattr(self.config.oauth_config, "is_data_center", False) is True
            )

            if not is_dc_oauth and not self.config.oauth_config.cloud_id:
                error_msg = "Cloud OAuth authentication requires a valid cloud_id"
                raise ValueError(error_msg)

            # Create a session for OAuth
            session = Session()

            # Configure the session with OAuth authentication
            if not configure_oauth_session(session, self.config.oauth_config):
                error_msg = "Failed to configure OAuth session"
                raise MCPAtlassianAuthenticationError(error_msg)

            if is_dc_oauth:
                # Data Center: use the instance URL directly
                api_url = self.config.url
                is_cloud = False
            else:
                # Cloud: use the Atlassian Cloud API URL
                api_url = f"https://api.atlassian.com/ex/jira/{self.config.oauth_config.cloud_id}"
                is_cloud = True
            transport_url = api_url
            if not is_dc_oauth:
                proxy_trusted_urls.append(api_url)

            # Initialize Jira with the session
            self.jira = Jira(
                url=api_url,
                session=session,
                cloud=is_cloud,
                verify_ssl=self.config.ssl_verify,
                timeout=self.config.timeout,
            )
        elif self.config.auth_type == "pat":
            logger.debug(
                f"Initializing Jira client with Token (PAT) auth. "
                f"URL: {self.config.url}, "
                f"Token length: {len(str(self.config.personal_token))}"
            )
            self.jira = Jira(
                url=self.config.url,
                token=self.config.personal_token,
                cloud=self.config.is_cloud,
                verify_ssl=self.config.ssl_verify,
                timeout=self.config.timeout,
            )
        elif self.config.auth_type == "cert":
            logger.debug(
                f"Initializing Jira client with mTLS certificate auth. "
                f"URL: {self.config.url}, "
                f"Cert configured: {bool(self.config.client_cert)}"
            )
            self.jira = Jira(
                url=self.config.url,
                cloud=self.config.is_cloud,
                verify_ssl=self.config.ssl_verify,
                timeout=self.config.timeout,
            )
            self.jira._session.trust_env = False
        elif self.config.auth_type == "external":
            logger.debug(
                f"Initializing Jira client in external auth passthrough mode. "
                f"URL: {self.config.url}"
            )
            session = Session()
            session.trust_env = False
            self.jira = Jira(
                url=self.config.url,
                session=session,
                cloud=self.config.is_cloud,
                verify_ssl=self.config.ssl_verify,
                timeout=self.config.timeout,
            )
            # Ensure no Authorization header is carried over from defaults
            self.jira._session.headers.pop("Authorization", None)
        else:  # basic auth
            if self.config.uses_cloud_gateway is True:
                # Only the operator sets this Cloud ID, never a request.
                transport_url = self.config.api_url
                proxy_trusted_urls.append(transport_url)
            logger.debug(
                f"Initializing Jira client with Basic auth. "
                f"URL: {transport_url}, Username: {self.config.username}, "
                f"API Token present: {bool(self.config.api_token)}, "
                f"Is Cloud: {self.config.is_cloud}"
            )
            self.jira = Jira(
                url=transport_url,
                username=self.config.username,
                password=self.config.api_token,
                cloud=self.config.is_cloud,
                verify_ssl=self.config.ssl_verify,
                timeout=self.config.timeout,
            )
            logger.debug(
                f"Jira client initialized. Session headers (Authorization masked): "
                f"{get_masked_session_headers(dict(self.jira._session.headers))}"
            )

        # Disable trust_env for PAT and OAuth to prevent .netrc from overriding
        # explicit credentials (#860). Basic auth can safely use .netrc.
        if self.config.auth_type in ("pat", "oauth"):
            self.jira._session.trust_env = False

        if self.config.no_proxy and isinstance(self.config.no_proxy, str):
            os.environ["NO_PROXY"] = self.config.no_proxy
            log_config_param(logger, "Jira", "NO_PROXY", self.config.no_proxy)

        # Configure SSL verification using the shared utility
        effective_verify = configure_ssl_verification(
            service_name="Jira",
            url=transport_url,
            session=self.jira._session,
            ssl_verify=self.config.ssl_verify,
            client_cert=self.config.client_cert,
            client_key=self.config.client_key,
            client_key_password=self.config.client_key_password,
            no_proxy=self.config.no_proxy,
        )
        # atlassian-python-api passes verify=self.verify_ssl on every request,
        # which overrides session.verify; keep the wrapper in sync so an
        # operator CA bundle applies to normal API calls too.
        self.jira.verify_ssl = effective_verify

        # Validate redirects for SSRF on every outbound call from this session
        # (covers direct _session.get() paths and global/stdio fetchers, not just
        # the per-user HTTP path).
        self.jira._session.hooks["response"].append(make_ssrf_redirect_hook())
        # Pin DNS resolution against rebinding: resolve+validate once and connect
        # to that address, closing the validate→reconnect TOCTOU. Preserves TLS SNI.
        mount_ssrf_pinning(self.jira._session, *proxy_trusted_urls)

        # atlassian-python-api's built-in retry_with_header performs an UNBOUNDED,
        # header-driven retry (``time.sleep(int(Retry-After)); retry``). It melts
        # down when a gateway returns ``Retry-After: 0`` — endless zero-delay retries
        # that the server then treats as anonymous, surfacing a spurious 401 — and it
        # now overlaps with configure_retry() below. Disable it so the bounded
        # urllib3 Retry policy is the single source of retry truth.
        self.jira.retry_with_header = False

        # Apply HTTP hardening (bounded read retries by default, the rest opt-in)
        # after SSL setup and after the pinning adapter is mounted: these
        # wrappers patch send() in place on whatever adapters are mounted now,
        # so mounting the pinning adapter later would silently drop them.
        configure_retry(self.jira._session, service="Jira")
        configure_concurrency(self.jira._session, service="Jira")
        configure_rate_limit(self.jira._session, service="Jira")
        configure_circuit_breaker(self.jira._session, service="Jira")
        configure_default_timeout(
            self.jira._session, self.config.timeout, service="Jira"
        )

        self.jira._session = apply_proxy_configuration(
            logger=logger,
            service_name="Jira",
            session=self.jira._session,
            config=self.config,
            target_url=transport_url,
        )

        # Set an explicit User-Agent so requests aren't blocked by WAFs that
        # reject the default ``python-requests/X.Y`` header. User-supplied
        # custom headers below can still override this.
        self.jira._session.headers["User-Agent"] = get_default_user_agent()

        # Apply custom headers if configured
        if self.config.custom_headers:
            self._apply_custom_headers()
        # Credentials and custom headers belong to the service host only.
        custom_headers = self.config.custom_headers
        bind_credentials_to_host(
            self.jira._session,
            transport_url,
            list(custom_headers) if isinstance(custom_headers, dict) else [],
        )

        # Initialize the text preprocessor for text processing capabilities
        self.preprocessor = JiraPreprocessor(
            base_url=self.config.url,
            disable_translation=self.config.disable_jira_markup_translation,
        )
        self._field_ids_cache = None
        self._current_user_account_id = None

        # Test authentication during initialization (in debug mode only)
        if logger.isEnabledFor(logging.DEBUG) and self.config.auth_type != "external":
            try:
                self._validate_authentication()
            except MCPAtlassianAuthenticationError:
                logger.warning(
                    "Authentication validation failed during client initialization - "
                    "continuing anyway"
                )

    def close(self) -> None:
        """Close the underlying requests session and release pooled connections."""
        session = getattr(self.jira, "_session", None)
        if session is not None:
            session.close()

    def _validate_authentication(self) -> None:
        """Validate authentication by making a simple API call."""
        try:
            logger.debug(
                "Testing Jira authentication by retrieving current user info..."
            )
            current_user = self.jira.myself()
            if current_user:
                logger.info(
                    f"Jira authentication successful. "
                    f"Current user: {current_user.get('displayName', 'Unknown')} "
                    f"({current_user.get('emailAddress', 'No email')})"
                )
            else:
                logger.warning(
                    "Jira authentication test returned empty user info - "
                    "this may indicate an issue"
                )
        except RequestsConnectionError as e:
            error_msg = (
                f"Could not connect to Jira at {self.config.api_url}. "
                "Check that JIRA_URL is correct and the instance is reachable."
            )
            logger.error(error_msg)
            raise MCPAtlassianAuthenticationError(error_msg) from e
        except Exception as e:
            error_msg = f"Jira authentication validation failed: {e}"
            logger.error(error_msg)
            logger.debug(
                f"Authentication headers during failure: "
                f"{get_masked_session_headers(dict(self.jira._session.headers))}"
            )
            raise MCPAtlassianAuthenticationError(error_msg) from e

    def _apply_custom_headers(self) -> None:
        """Apply custom headers to the Jira session."""
        if not self.config.custom_headers:
            return

        logger.debug(
            f"Applying {len(self.config.custom_headers)} custom headers to Jira session"
        )
        for header_name, header_value in self.config.custom_headers.items():
            self.jira._session.headers[header_name] = header_value
            logger.debug(f"Applied custom header: {header_name}")

    def _lookup_mention(self, account_id: str) -> str | None:
        """Resolve a Cloud account without failing a comment read on a miss."""
        try:
            profile = self.jira.user(account_id=account_id)
        except (ApiError, RequestException, ValueError):
            return None
        name = profile.get("displayName") if isinstance(profile, dict) else None
        return name if isinstance(name, str) else None

    def _comment_cleaner(self) -> Callable[[str], str]:
        """Share a bounded set of lookups across one batch of Cloud comments."""
        if not self.config.is_cloud:
            return self._clean_text
        names: dict[str, str | None] = {}

        def resolve(account: str) -> str | None:
            if account not in names and len(names) < MAX_USER_LOOKUPS_PER_CALL:
                names[account] = self._lookup_mention(account)
            return names.get(account)

        def clean(text: str) -> str:
            if "[~accountid:" not in text:
                return self._clean_text(text)
            return self.preprocessor.clean_jira_text(text, mention_resolver=resolve)

        return clean

    def _clean_text(self, text: str) -> str:
        """Clean text content by:
        1. Processing user mentions and links
        2. Converting HTML/wiki markup to markdown

        Args:
            text: Text to clean

        Returns:
            Cleaned text
        """
        if not text:
            return ""

        # Otherwise create a temporary one
        _ = self.config.url if hasattr(self, "config") else ""
        return self.preprocessor.clean_jira_text(text)

    def _body_to_markdown(self, body: Any) -> str:
        """Convert a Jira rich-text body to Markdown.

        REST v3 returns ADF dicts, which convert directly. Strings are wiki
        markup or HTML from REST v2 and go through :meth:`_clean_text`.

        Args:
            body: ADF dict, wiki markup string, or None

        Returns:
            Markdown text
        """
        if isinstance(body, dict):
            return adf_to_markdown(body) or ""
        return self._clean_text(body or "")

    def _markdown_to_jira(self, markdown_text: str) -> str | dict[str, Any]:
        """Convert Markdown to Jira format (ADF for Cloud, wiki markup for Server).

        Args:
            markdown_text: Text in Markdown format

        Returns:
            ADF dict for Cloud, wiki markup string for Server/DC
        """
        if not markdown_text:
            return markdown_to_adf("") if self.config.is_cloud else ""

        if self.config.is_cloud:
            try:
                return markdown_to_adf(markdown_text, jira_base_url=self.config.url)
            except Exception as e:
                logger.warning(f"Error converting markdown to ADF: {e}")
                return {
                    "version": 1,
                    "type": "doc",
                    "content": [
                        {
                            "type": "paragraph",
                            "content": [{"type": "text", "text": markdown_text}],
                        }
                    ],
                }

        try:
            return self.preprocessor.markdown_to_jira(markdown_text)
        except Exception as e:
            logger.warning(f"Error converting markdown to Jira format: {str(e)}")
            return markdown_text

    @staticmethod
    def _project_key_from_issue_key(issue_key: str) -> str:
        """Extract the project key from an issue key (e.g. 'CC-123' -> 'CC').

        Normalizes its own input the same way the configured keys are
        normalized (surrounding whitespace and invisible characters, on the
        issue key AND on the extracted key) so that padded inputs like
        ' CC-1', '\\tCC-1' or 'CC -1' cannot slip past callers that
        compare the result against a set of clean project keys. A
        defense-in-depth check must not rely on the downstream API to
        reject whitespace-padded keys, and both sides of the comparison have
        to normalize identically or the guard silently stops matching.
        """
        # requests decodes percent-encoded unreserved characters while
        # preparing URLs. Match the representation that downstream reads and
        # writes can reach, so CC%2D1 or %43C-1 cannot evade a CC project guard.
        request_key = unquote(issue_key)
        return normalize_project_key(
            normalize_project_key(request_key).split("-", 1)[0]
        )

    def _is_internal_only_project(self, issue_key: str) -> bool:
        """Check whether issue_key's project is in JIRA_INTERNAL_ONLY_PROJECTS.

        Returns False (no-op) whenever the env var is unset/empty, which is
        the default for every deployment that hasn't opted in.
        """
        return self._internal_only_issue_key(issue_key) is not None

    def _internal_only_issue_key(self, issue_key: str) -> str | None:
        """Return the key to act on if issue_key is in an internal-only project.

        The key prefix is checked first. Otherwise the issue is looked up,
        because Jira still accepts the old key of a moved issue or a renamed
        project; for such an alias the issue's current key is returned so
        that probes and writes target it. A lookup that fails counts as
        internal-only.

        Returns:
            None when the issue is not in JIRA_INTERNAL_ONLY_PROJECTS,
            otherwise the caller's key (prefix match) or the current key.
        """
        guarded = self.config.internal_only_projects
        if not guarded:
            return None
        if self._project_key_from_issue_key(issue_key) in guarded:
            return issue_key
        try:
            issue = self.jira.issue(path_segment(issue_key), fields="project")
            project = issue["fields"]["project"]["key"]
            current_key = issue["key"]
            if not isinstance(project, str) or not isinstance(current_key, str):
                raise TypeError("issue response has no project or key")
        except Exception as e:  # noqa: BLE001 - any failure keeps the guard
            logger.warning(
                f"Could not resolve the project of {issue_key!r}; treating it "
                f"as internal-only: {e}"
            )
            return issue_key
        if normalize_project_key(project) in guarded:
            return current_key
        return None

    def _post_api3(
        self,
        resource: str,
        data: dict[str, Any],
        params: dict[str, str] | None = None,
    ) -> Any:
        """POST to Jira REST API v3 (required for ADF payloads on Cloud).

        The atlassian-python-api library defaults to /rest/api/2/ which
        expects description/body as plain strings. ADF dicts require v3.
        Callers are responsible for choosing v2 vs v3 based on payload type.
        """
        url = self.jira.resource_url(resource, api_version="3")
        return self.jira.post(url, data=data, params=params)

    def _put_api3(self, resource: str, data: dict[str, Any]) -> Any:
        """PUT to Jira REST API v3 (required for ADF payloads on Cloud)."""
        url = self.jira.resource_url(resource, api_version="3")
        return self.jira.put(url, data=data)

    def _delete_api3(self, resource: str, params: dict[str, str] | None = None) -> Any:
        """DELETE against Jira REST API v3.

        Mirrors ``_post_api3`` / ``_put_api3`` so deletions on Cloud target the
        v3 endpoint consistently with the rest of the client.
        """
        url = self.jira.resource_url(resource, api_version="3")
        return self.jira.delete(url, params=params)

    def get_paged(
        self,
        method: Literal["get", "post"],
        url: str,
        params_or_json: dict | None = None,
        *,
        absolute: bool = False,
    ) -> list[dict]:
        """
        Repeatly fetch paged data from Jira API using `nextPageToken` to paginate.

        Args:
            method: The HTTP method to use
            url: The URL to retrieve data from
            params_or_json: Optional query parameters or JSON data to send
            absolute: Whether to use absolute URL

        Returns:
            List of requested json data

        Raises:
            ValueError: If using paged request on non-cloud Jira
        """

        if not self.config.is_cloud:
            raise ValueError(
                "Paged requests are only available for Jira Cloud platform"
            )

        all_results: list[dict] = []
        current_data = params_or_json or {}
        seen_tokens: set[str] = set()

        for _ in range(MAX_PAGED_REQUESTS):
            if method == "get":
                api_result = self.jira.get(
                    path=url, params=current_data, absolute=absolute
                )
            else:
                api_result = self.jira.post(
                    path=url, json=current_data, absolute=absolute
                )

            if not isinstance(api_result, dict):
                error_message = f"API result is not a dictionary: {api_result}"
                logger.error(error_message)
                raise ValueError(error_message)

            # Extract values from response
            all_results.append(api_result)

            # Check if this is the last page
            next_token = api_result.get("nextPageToken")
            if next_token is None:
                break
            if str(next_token) in seen_tokens:
                logger.warning("Stopping pagination after repeated nextPageToken")
                return mark_truncated(all_results, certain=False)
            seen_tokens.add(str(next_token))

            # Update for next iteration
            current_data["nextPageToken"] = next_token
        else:
            logger.warning("Stopping pagination of %s at the page limit", url)
            return mark_truncated(all_results, certain=False)

        return all_results

    def create_version(
        self,
        project: str,
        name: str,
        start_date: str | None = None,
        release_date: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        """
        Create a new version in a Jira project.

        Args:
            project: The project key (e.g., 'PROJ')
            name: The name of the version
            start_date: The start date (YYYY-MM-DD, optional)
            release_date: The release date (YYYY-MM-DD, optional)
            description: Description of the version (optional)

        Returns:
            The created version object as returned by Jira
        """
        payload = {"project": project, "name": name}
        if start_date:
            payload["startDate"] = start_date
        if release_date:
            payload["releaseDate"] = release_date
        if description:
            payload["description"] = description
        logger.info(f"Creating Jira version: {payload}")
        result = self.jira.post("/rest/api/2/version", json=payload)
        if not isinstance(result, dict):
            error_message = f"Unexpected response from Jira API: {result}"
            raise ValueError(error_message)
        return result

    def update_version(
        self,
        version_id: str,
        name: str | None = None,
        description: str | None = None,
        start_date: str | None = None,
        release_date: str | None = None,
        archived: bool | None = None,
        released: bool | None = None,
    ) -> dict[str, Any]:
        """
        Update an existing version in a Jira project.

        Only fields that are not None are sent in the request, so callers can
        toggle a single attribute (e.g. archived) without touching the others.

        Args:
            version_id: The numeric ID of the version to update.
            name: New name for the version (optional).
            description: New description for the version (optional).
            start_date: New start date (YYYY-MM-DD, optional).
            release_date: New release date (YYYY-MM-DD, optional).
            archived: Archived flag (optional).
            released: Released flag (optional).

        Returns:
            The updated version object as returned by Jira.
        """
        payload: dict[str, Any] = {}
        if name is not None:
            payload["name"] = name
        if description is not None:
            payload["description"] = description
        if start_date is not None:
            payload["startDate"] = start_date
        if release_date is not None:
            payload["releaseDate"] = release_date
        if archived is not None:
            payload["archived"] = archived
        if released is not None:
            payload["released"] = released
        if not payload:
            raise ValueError("update_version requires at least one field to update")
        logger.info(f"Updating Jira version {version_id}: {payload}")
        result = self.jira.put(
            f"/rest/api/2/version/{path_segment(version_id)}", data=payload
        )
        if not isinstance(result, dict):
            error_message = f"Unexpected response from Jira API: {result}"
            raise ValueError(error_message)
        return result
