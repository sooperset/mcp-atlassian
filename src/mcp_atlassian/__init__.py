import asyncio
import logging
import os
import ssl
import sys
import threading
from importlib.metadata import PackageNotFoundError, version

from dotenv import dotenv_values, load_dotenv

# Inject truststore BEFORE any requests/urllib3 imports to ensure the
# OS-native trust store (e.g. Windows Certificate Store) is used for
# SSL verification instead of the bundled certifi CA certificates.
# This must happen before 'requests.adapters' is imported because that
# module creates a preloaded SSLContext at import time.
# Read from .env via dotenv_values() since load_dotenv() hasn't run yet.
if os.getenv(
    "MCP_ATLASSIAN_USE_SYSTEM_TRUSTSTORE",
    dotenv_values().get("MCP_ATLASSIAN_USE_SYSTEM_TRUSTSTORE") or "true",
).lower() not in ("false", "0", "no"):
    try:
        import truststore

        truststore.inject_into_ssl()
    except Exception:
        logging.getLogger("mcp-atlassian").warning(
            "Failed to inject OS trust store; falling back to bundled certificates",
            exc_info=True,
        )

import click
from fastmcp import settings as fastmcp_settings

# Fix high CPU usage on Windows - use SelectorEventLoop instead of ProactorEventLoop
# ProactorEventLoop uses IOCP which can cause busy-waiting when combined with
# synchronous libraries (like requests) that use select() for socket operations.
# This reduces idle CPU usage from ~3-5% per process to near zero.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from mcp_atlassian.exceptions import MissingServiceConfigurationError
from mcp_atlassian.utils.env import is_env_truthy
from mcp_atlassian.utils.lifecycle import (
    ensure_clean_exit,
    setup_signal_handlers,
    wait_for_shutdown_request,
)
from mcp_atlassian.utils.logging import setup_logging

try:
    __version__ = version("mcp-atlassian")
except PackageNotFoundError:
    # package is not installed
    __version__ = "0.0.0"

# Whether truststore.inject_into_ssl() (in the MCP_ATLASSIAN_USE_SYSTEM_TRUSTSTORE
# block at the top of this module) actually replaced the stdlib ssl.SSLContext.
# The HTTPS-listener guard in main() depends on this: truststore's context is
# client-side only and would reject every inbound TLS handshake.
_TRUSTSTORE_INJECTED = ssl.SSLContext.__module__.startswith("truststore")

# Cipher suites for the server's own HTTPS listener. uvicorn's default cipher
# group ("TLSv1") contains NULL-encryption and anonymous suites and no AEAD
# suites; pin modern AEAD suites instead. TLS 1.0/1.1 have no AEAD suites, so
# this also excludes them; TLS 1.3 suites are configured separately by OpenSSL
# and remain enabled.
_TLS_LISTENER_CIPHERS = "ECDHE+AESGCM:ECDHE+CHACHA20:!aNULL:!eNULL:!MD5"

# How long a stdio server may take to unwind after a shutdown request before
# the process exits anyway.
_STDIO_SHUTDOWN_GRACE_SECONDS = 5.0

# Initialize logging with appropriate level
logging_level = logging.WARNING
if is_env_truthy("MCP_VERBOSE"):
    logging_level = logging.DEBUG

# Set up logging to STDOUT if MCP_LOGGING_STDOUT is set to true
logging_stream = sys.stdout if is_env_truthy("MCP_LOGGING_STDOUT") else sys.stderr

# Set up logging using the utility function
logger = setup_logging(logging_level, logging_stream)


async def _watch_parent_exit(stop_event: threading.Event) -> None:
    parent_pid = os.getppid()
    loop = asyncio.get_running_loop()

    def _poll_parent_alive() -> None:
        while not stop_event.wait(5):
            current_ppid = os.getppid()
            # On Unix, when the parent dies the child is reparented (ppid changes)
            if current_ppid != parent_pid:
                logger.info(
                    "Parent process %d exited (reparented to %d). "
                    "Shutting down STDIO server.",
                    parent_pid,
                    current_ppid,
                )
                return

    await loop.run_in_executor(None, _poll_parent_alive)


async def _run_stdio_with_stdin_guard(run_kwargs: dict[str, object]) -> None:
    from mcp_atlassian.servers import main_mcp

    watch_stop = threading.Event()
    server_task = asyncio.create_task(main_mcp.run_async(**run_kwargs))
    parent_task = asyncio.create_task(_watch_parent_exit(watch_stop))
    # SIGTERM is how MCP clients and `docker stop` ask a stdio server to go
    # away. setup_signal_handlers() only records the request, so without this
    # watcher the handler swallows the signal and the process is orphaned.
    signal_task = asyncio.create_task(wait_for_shutdown_request(watch_stop))

    done, pending = await asyncio.wait(
        {server_task, parent_task, signal_task},
        return_when=asyncio.FIRST_COMPLETED,
    )
    watch_stop.set()

    stopping = not server_task.done()
    if stopping:
        if signal_task in done:
            logger.info("Shutdown signal received. Shutting down STDIO server.")
        else:
            logger.info("Parent process exited. Shutting down STDIO server.")
        server_task.cancel()

    for task in (parent_task, signal_task):
        task.cancel()
    await asyncio.gather(parent_task, signal_task, return_exceptions=True)

    if stopping:
        # The stdio transport reads stdin from a worker thread, so a blocked
        # read swallows the cancellation and awaiting the task here would hang
        # forever — which is how the process ends up orphaned. Give the server
        # a bounded moment to unwind, then leave.
        await asyncio.wait({server_task}, timeout=_STDIO_SHUTDOWN_GRACE_SECONDS)
        if not server_task.done():
            logger.warning(
                "STDIO server did not stop within %ss of the shutdown request; "
                "exiting now.",
                _STDIO_SHUTDOWN_GRACE_SECONDS,
            )
            ensure_clean_exit()
            os._exit(0)
            return

    server_result = await asyncio.gather(server_task, return_exceptions=True)
    if (
        server_result
        and isinstance(server_result[0], Exception)
        and not isinstance(server_result[0], asyncio.CancelledError)
    ):
        raise server_result[0]


def _preflight_tls_certificates(certfile: str, keyfile: str) -> None:
    """Fail fast if the TLS certificate/key pair cannot be loaded.

    uvicorn only loads the pair deep inside server startup, after the
    "Starting server" log line, so a mismatched pair, non-PEM content, or an
    unreadable file would otherwise surface as an opaque late error. The
    empty-string password callable turns an encrypted key (unsupported) into a
    clean error instead of an interactive passphrase prompt from OpenSSL.
    """
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(
            certfile, keyfile, password=lambda: ""
        )
    except OSError as exc:  # ssl.SSLError is an OSError subclass
        logger.error(f"TLS certificate/key could not be loaded: {exc}")
        sys.exit(1)


# CLI options that take a secret value, mapped to the environment variable
# that should be used instead. Values on the command line are readable by other
# local users through the process argument list (for example /proc/PID/cmdline).
SECRET_CLI_OPTIONS: dict[str, tuple[str, str]] = {
    "confluence_token": ("--confluence-token", "CONFLUENCE_API_TOKEN"),
    "confluence_personal_token": (
        "--confluence-personal-token",
        "CONFLUENCE_PERSONAL_TOKEN",
    ),
    "jira_token": ("--jira-token", "JIRA_API_TOKEN"),
    "jira_personal_token": ("--jira-personal-token", "JIRA_PERSONAL_TOKEN"),
    "oauth_client_secret": ("--oauth-client-secret", "ATLASSIAN_OAUTH_CLIENT_SECRET"),
    "oauth_access_token": ("--oauth-access-token", "ATLASSIAN_OAUTH_ACCESS_TOKEN"),
}


def _warn_secret_cli_options(ctx: click.Context) -> None:
    """Warn when a secret was passed as a command-line argument.

    Args:
        ctx: The Click context of the running command.
    """
    for param_name, (option, env_var) in SECRET_CLI_OPTIONS.items():
        if (
            ctx.get_parameter_source(param_name)
            != click.core.ParameterSource.COMMANDLINE
        ):
            continue
        logger.warning(
            f"{option} puts a secret in the process argument list, which other "
            f"local users can read. Set {env_var} in the environment or an "
            "--env-file instead. This option will be removed in a future release."
        )


def _warn_unrestricted_header_urls() -> None:
    """Warn once when HTTP transport accepts request-supplied URLs unrestricted.

    Over HTTP, callers can name their own Jira/Confluence URL through
    ``X-Atlassian-Jira-Url`` / ``X-Atlassian-Confluence-Url`` (header-based
    PAT). Without ``MCP_ALLOWED_URL_DOMAINS`` any public host is accepted.
    A later minor release will make the allowlist mandatory.
    """
    if os.getenv("MCP_ALLOWED_URL_DOMAINS", "").strip():
        return
    logger.warning(
        "MCP_ALLOWED_URL_DOMAINS is not set: HTTP clients may send "
        "X-Atlassian-Jira-Url / X-Atlassian-Confluence-Url headers pointing at "
        "any public host. Set it to the domains your users connect to, e.g. "
        "MCP_ALLOWED_URL_DOMAINS=atlassian.net,jira.example.com. It will be "
        "required for HTTP transports with header-based URLs in a later minor "
        "release."
    )


@click.version_option(__version__, prog_name="mcp-atlassian")
@click.command()
@click.option(
    "-v",
    "--verbose",
    count=True,
    help="Increase verbosity (can be used multiple times)",
)
@click.option(
    "--env-file", type=click.Path(exists=True, dir_okay=False), help="Path to .env file"
)
@click.option(
    "--oauth-setup",
    is_flag=True,
    help="Run OAuth 2.0 setup wizard for Atlassian Cloud",
)
@click.option(
    "--check",
    is_flag=True,
    help="Check the Jira and Confluence credentials, then exit",
)
@click.option(
    "--transport",
    type=click.Choice(["stdio", "sse", "streamable-http"]),
    default="stdio",
    help="Transport type (stdio, sse, or streamable-http)",
)
@click.option(
    "--stateless",
    is_flag=True,
    help="Whether the server should be stateless (streamable-http only)",
)
@click.option(
    "--port",
    default=8000,
    help="Port to listen on for SSE or Streamable HTTP transport",
)
@click.option(
    "--host",
    default="0.0.0.0",  # noqa: S104
    help="Host to bind to for SSE or Streamable HTTP transport (default: 0.0.0.0)",
)
@click.option(
    "--path",
    default="/mcp",
    help="Path for Streamable HTTP transport (e.g., /mcp).",
)
@click.option(
    "--confluence-url",
    help="Confluence URL (e.g., https://your-domain.atlassian.net/wiki)",
)
@click.option("--confluence-username", help="Confluence username/email")
@click.option(
    "--confluence-token",
    help="Confluence API token."
    " Deprecated: visible to other local users, set CONFLUENCE_API_TOKEN instead.",
)
@click.option(
    "--confluence-personal-token",
    help="Confluence Personal Access Token (for Confluence Server/Data Center)."
    " Deprecated: visible to other local users, set CONFLUENCE_PERSONAL_TOKEN"
    " instead.",
)
@click.option(
    "--confluence-ssl-verify/--no-confluence-ssl-verify",
    default=True,
    help="Verify SSL certificates for Confluence Server/Data Center (default: verify)",
)
@click.option(
    "--confluence-spaces-filter",
    help="Comma-separated list of Confluence space keys to filter search results",
)
@click.option(
    "--jira-url",
    help="Jira URL (e.g., https://your-domain.atlassian.net or https://jira.your-company.com)",
)
@click.option("--jira-username", help="Jira username/email (for Jira Cloud)")
@click.option(
    "--jira-token",
    help="Jira API token (for Jira Cloud)."
    " Deprecated: visible to other local users, set JIRA_API_TOKEN instead.",
)
@click.option(
    "--jira-personal-token",
    help="Jira Personal Access Token (for Jira Server/Data Center)."
    " Deprecated: visible to other local users, set JIRA_PERSONAL_TOKEN instead.",
)
@click.option(
    "--jira-ssl-verify/--no-jira-ssl-verify",
    default=True,
    help="Verify SSL certificates for Jira Server/Data Center (default: verify)",
)
@click.option(
    "--jira-projects-filter",
    help="Comma-separated list of Jira project keys to filter search results",
)
@click.option(
    "--read-only",
    is_flag=True,
    help="Run in read-only mode (disables all write operations)",
)
@click.option(
    "--enabled-tools",
    help="Comma-separated list of tools to enable (enables all if not specified)",
)
@click.option(
    "--toolsets",
    help="Comma-separated toolset names to enable (all/default/specific names)",
)
@click.option(
    "--oauth-client-id",
    help="OAuth 2.0 client ID for Atlassian Cloud",
)
@click.option(
    "--oauth-client-secret",
    help="OAuth 2.0 client secret for Atlassian Cloud."
    " Deprecated: visible to other local users, set ATLASSIAN_OAUTH_CLIENT_SECRET"
    " instead.",
)
@click.option(
    "--oauth-redirect-uri",
    help="OAuth 2.0 redirect URI for Atlassian Cloud",
)
@click.option(
    "--oauth-scope",
    help="OAuth 2.0 scopes (space-separated) for Atlassian Cloud",
)
@click.option(
    "--oauth-cloud-id",
    help="Atlassian Cloud ID for OAuth 2.0 authentication",
)
@click.option(
    "--oauth-access-token",
    help="Atlassian Cloud OAuth 2.0 access token (if you have your own you'd like to "
    "use for the session.)"
    " Deprecated: visible to other local users, set ATLASSIAN_OAUTH_ACCESS_TOKEN"
    " instead.",
)
@click.option(
    "--ssl-certfile",
    default=None,
    help="Path to the TLS certificate (PEM) for the server's own HTTPS "
    "listener (sse/streamable-http transports). This terminates TLS at the "
    "MCP server itself; it is unrelated to the client-side *_CLIENT_CERT "
    "mTLS options used when connecting to Atlassian. Not validated at parse "
    "time: stdio ignores it, and the HTTP transports validate it at startup.",
)
@click.option(
    "--ssl-keyfile",
    default=None,
    help="Path to the TLS private key (PEM) for the server's own HTTPS "
    "listener. Must be provided together with --ssl-certfile.",
)
def main(
    verbose: int,
    env_file: str | None,
    oauth_setup: bool,
    check: bool,
    transport: str,
    stateless: bool,
    port: int,
    host: str,
    path: str | None,
    confluence_url: str | None,
    confluence_username: str | None,
    confluence_token: str | None,
    confluence_personal_token: str | None,
    confluence_ssl_verify: bool,
    confluence_spaces_filter: str | None,
    jira_url: str | None,
    jira_username: str | None,
    jira_token: str | None,
    jira_personal_token: str | None,
    jira_ssl_verify: bool,
    jira_projects_filter: str | None,
    read_only: bool,
    enabled_tools: str | None,
    toolsets: str | None,
    oauth_client_id: str | None,
    oauth_client_secret: str | None,
    oauth_redirect_uri: str | None,
    oauth_scope: str | None,
    oauth_cloud_id: str | None,
    oauth_access_token: str | None,
    ssl_certfile: str | None,
    ssl_keyfile: str | None,
) -> None:
    """MCP Atlassian Server - Jira and Confluence functionality for MCP

    Supports both Atlassian Cloud and Jira Server/Data Center deployments.
    Authentication methods supported:
    - Username and API token (Cloud and Server/Data Center)
    - Personal Access Token (Server/Data Center)
    - OAuth 2.0 (Cloud and Data Center)
    """
    # Logging level logic
    if verbose == 1:
        current_logging_level = logging.INFO
    elif verbose >= 2:  # -vv or more
        current_logging_level = logging.DEBUG
    else:
        # Default to DEBUG if MCP_VERY_VERBOSE is set, else INFO if MCP_VERBOSE is set, else WARNING
        if is_env_truthy("MCP_VERY_VERBOSE", "false"):
            current_logging_level = logging.DEBUG
        elif is_env_truthy("MCP_VERBOSE", "false"):
            current_logging_level = logging.INFO
        else:
            current_logging_level = logging.WARNING

    # Set up logging to STDOUT if MCP_LOGGING_STDOUT is set to true
    logging_stream = sys.stdout if is_env_truthy("MCP_LOGGING_STDOUT") else sys.stderr

    global logger
    logger = setup_logging(current_logging_level, logging_stream)
    logger.debug(f"Logging level set to: {logging.getLevelName(current_logging_level)}")
    logger.debug(
        f"Logging stream set to: {'stdout' if logging_stream is sys.stdout else 'stderr'}"
    )

    def was_option_provided(ctx: click.Context, param_name: str) -> bool:
        return (
            ctx.get_parameter_source(param_name)
            != click.core.ParameterSource.DEFAULT_MAP
            and ctx.get_parameter_source(param_name)
            != click.core.ParameterSource.DEFAULT
        )

    if env_file:
        logger.debug(f"Loading environment from file: {env_file}")
        load_dotenv(env_file, override=True)
    else:
        logger.debug(
            "Attempting to load environment from default .env file if it exists"
        )
        load_dotenv(override=True)

    if oauth_setup:
        logger.info("Starting OAuth 2.0 setup wizard")
        try:
            from .utils.oauth_setup import run_oauth_setup

            sys.exit(run_oauth_setup())
        except ImportError:
            logger.error("Failed to import OAuth setup module.")
            sys.exit(1)

    click_ctx = click.get_current_context(silent=True)
    if click_ctx:
        _warn_secret_cli_options(click_ctx)

    # Transport precedence
    final_transport = os.getenv("TRANSPORT", "stdio").lower()
    if click_ctx and was_option_provided(click_ctx, "transport"):
        final_transport = transport
    if final_transport not in ["stdio", "sse", "streamable-http"]:
        logger.warning(
            f"Invalid transport '{final_transport}' from env/default, using 'stdio'."
        )
        final_transport = "stdio"
    logger.debug(f"Final transport determined: {final_transport}")

    # Stateless precedence
    final_stateless = is_env_truthy("STATELESS", "false")
    if click_ctx and was_option_provided(click_ctx, "stateless"):
        final_stateless = stateless
    logger.debug(f"Final stateless determined: {final_stateless}")

    # Validate stateless is only used with streamable-http
    if final_stateless and final_transport != "streamable-http":
        logger.error(
            "--stateless flag is only supported with streamable-http transport"
        )
        sys.exit(1)

    # Port precedence
    final_port = 8000
    if os.getenv("PORT") and os.getenv("PORT").isdigit():
        final_port = int(os.getenv("PORT"))
    if click_ctx and was_option_provided(click_ctx, "port"):
        final_port = port
    logger.debug(f"Final port for HTTP transports: {final_port}")

    # Host precedence
    final_host = os.getenv("HOST", "0.0.0.0")  # noqa: S104
    if click_ctx and was_option_provided(click_ctx, "host"):
        final_host = host
    logger.debug(f"Final host for HTTP transports: {final_host}")

    # Path precedence
    final_path: str | None = os.getenv("STREAMABLE_HTTP_PATH", None)
    if click_ctx and was_option_provided(click_ctx, "path"):
        final_path = path
    logger.debug(
        f"Final path for Streamable HTTP: {final_path if final_path else 'FastMCP default'}"
    )

    # TLS for the server's own HTTPS listener (sse/streamable-http).
    def resolve_tls_path(
        env_name: str, cli_name: str, cli_value: str | None
    ) -> str | None:
        """CLI wins over env, mirroring host/port/path above. A value that is
        set but blank (e.g. templated config rendering an unset value as "")
        is a configuration error, not "TLS off" — checked on the selected
        source only, so a provided CLI flag overrides a blank env var."""
        if cli_value is not None:
            if not cli_value.strip():
                logger.error(f"{cli_name} is set but empty; provide a file path.")
                sys.exit(1)
            return cli_value
        env_value = os.getenv(env_name)
        if env_value is not None and not env_value.strip():
            logger.error(
                f"{env_name} is set but empty; provide a file path or unset "
                "the variable."
            )
            sys.exit(1)
        return env_value

    tls_cli_certfile = (
        ssl_certfile
        if click_ctx and was_option_provided(click_ctx, "ssl_certfile")
        else None
    )
    tls_cli_keyfile = (
        ssl_keyfile
        if click_ctx and was_option_provided(click_ctx, "ssl_keyfile")
        else None
    )
    final_ssl_certfile: str | None = None
    final_ssl_keyfile: str | None = None
    final_ssl_enabled = False
    if final_transport == "stdio":
        # No network listener: the TLS options are ignored entirely — no
        # validation, just one warning so the operator isn't silently ignored.
        if (
            tls_cli_certfile is not None
            or tls_cli_keyfile is not None
            or os.getenv("MCP_SSL_CERTFILE") is not None
            or os.getenv("MCP_SSL_KEYFILE") is not None
        ):
            logger.warning(
                "TLS certificate configured but transport is 'stdio'; the "
                "options are ignored because stdio has no network listener."
            )
    else:
        final_ssl_certfile = resolve_tls_path(
            "MCP_SSL_CERTFILE", "--ssl-certfile", tls_cli_certfile
        )
        final_ssl_keyfile = resolve_tls_path(
            "MCP_SSL_KEYFILE", "--ssl-keyfile", tls_cli_keyfile
        )

        # A half-configured listener fails obscurely deep in uvicorn startup,
        # so require both or neither and fail fast with a clear message.
        if bool(final_ssl_certfile) != bool(final_ssl_keyfile):
            logger.error(
                "--ssl-certfile and --ssl-keyfile (env MCP_SSL_CERTFILE / "
                "MCP_SSL_KEYFILE) must be provided together."
            )
            sys.exit(1)
        final_ssl_enabled = bool(final_ssl_certfile) and bool(final_ssl_keyfile)
        # The OS trust store injection replaces ssl.SSLContext globally with
        # truststore's client-side-only context, whose post-handshake
        # peer-cert verification rejects every INBOUND TLS connection (a
        # server's peer sends no certificate). uvicorn builds its listener
        # context from ssl.SSLContext, so the two features cannot coexist in
        # one process; fail fast with the remediation rather than serving a
        # listener that resets every connection. This is a static
        # incompatibility, so check it before the per-deployment file checks.
        if final_ssl_enabled and _TRUSTSTORE_INJECTED:
            logger.error(
                "The HTTPS listener (--ssl-certfile/--ssl-keyfile) cannot be "
                "used while the OS trust store is injected. Set "
                "MCP_ATLASSIAN_USE_SYSTEM_TRUSTSTORE=false as a process "
                "environment variable or in the default .env file (--env-file "
                "is loaded too late to affect trust store injection). Outbound "
                "SSL verification then uses the bundled certifi CAs; for a "
                "private CA set both REQUESTS_CA_BUNDLE and SSL_CERT_FILE "
                "(see the HTTP transport docs)."
            )
            sys.exit(1)
        # Neither source is existence-checked at parse time (click must not
        # reject paths that stdio would ignore), so check the selected values
        # here: a missing file fails fast with a clear message instead of an
        # opaque uvicorn error after the listener log line.
        if final_ssl_certfile and not os.path.isfile(final_ssl_certfile):
            logger.error(
                "TLS certificate file not found or not a regular file: "
                f"{final_ssl_certfile!r}"
            )
            sys.exit(1)
        if final_ssl_keyfile and not os.path.isfile(final_ssl_keyfile):
            logger.error(
                "TLS private key file not found or not a regular file: "
                f"{final_ssl_keyfile!r}"
            )
            sys.exit(1)
        if final_ssl_certfile and final_ssl_keyfile:
            _preflight_tls_certificates(final_ssl_certfile, final_ssl_keyfile)
    logger.debug(f"Final TLS for HTTP listener: enabled={final_ssl_enabled}")

    # Set env vars for downstream config
    if click_ctx and was_option_provided(click_ctx, "enabled_tools"):
        os.environ["ENABLED_TOOLS"] = enabled_tools
    if click_ctx and was_option_provided(click_ctx, "toolsets"):
        os.environ["TOOLSETS"] = toolsets
    if click_ctx and was_option_provided(click_ctx, "confluence_url"):
        os.environ["CONFLUENCE_URL"] = confluence_url
    if click_ctx and was_option_provided(click_ctx, "confluence_username"):
        os.environ["CONFLUENCE_USERNAME"] = confluence_username
    if click_ctx and was_option_provided(click_ctx, "confluence_token"):
        os.environ["CONFLUENCE_API_TOKEN"] = confluence_token
    if click_ctx and was_option_provided(click_ctx, "confluence_personal_token"):
        os.environ["CONFLUENCE_PERSONAL_TOKEN"] = confluence_personal_token
    if click_ctx and was_option_provided(click_ctx, "jira_url"):
        os.environ["JIRA_URL"] = jira_url
    if click_ctx and was_option_provided(click_ctx, "jira_username"):
        os.environ["JIRA_USERNAME"] = jira_username
    if click_ctx and was_option_provided(click_ctx, "jira_token"):
        os.environ["JIRA_API_TOKEN"] = jira_token
    if click_ctx and was_option_provided(click_ctx, "jira_personal_token"):
        os.environ["JIRA_PERSONAL_TOKEN"] = jira_personal_token
    if click_ctx and was_option_provided(click_ctx, "oauth_client_id"):
        os.environ["ATLASSIAN_OAUTH_CLIENT_ID"] = oauth_client_id
    if click_ctx and was_option_provided(click_ctx, "oauth_client_secret"):
        os.environ["ATLASSIAN_OAUTH_CLIENT_SECRET"] = oauth_client_secret
    if click_ctx and was_option_provided(click_ctx, "oauth_redirect_uri"):
        os.environ["ATLASSIAN_OAUTH_REDIRECT_URI"] = oauth_redirect_uri
    if click_ctx and was_option_provided(click_ctx, "oauth_scope"):
        os.environ["ATLASSIAN_OAUTH_SCOPE"] = oauth_scope
    if click_ctx and was_option_provided(click_ctx, "oauth_cloud_id"):
        os.environ["ATLASSIAN_OAUTH_CLOUD_ID"] = oauth_cloud_id
    if click_ctx and was_option_provided(click_ctx, "oauth_access_token"):
        os.environ["ATLASSIAN_OAUTH_ACCESS_TOKEN"] = oauth_access_token
    if click_ctx and was_option_provided(click_ctx, "read_only"):
        os.environ["READ_ONLY_MODE"] = str(read_only).lower()
    if click_ctx and was_option_provided(click_ctx, "confluence_ssl_verify"):
        os.environ["CONFLUENCE_SSL_VERIFY"] = str(confluence_ssl_verify).lower()
    if click_ctx and was_option_provided(click_ctx, "confluence_spaces_filter"):
        os.environ["CONFLUENCE_SPACES_FILTER"] = confluence_spaces_filter
    if click_ctx and was_option_provided(click_ctx, "jira_ssl_verify"):
        os.environ["JIRA_SSL_VERIFY"] = str(jira_ssl_verify).lower()
    if click_ctx and was_option_provided(click_ctx, "jira_projects_filter"):
        os.environ["JIRA_PROJECTS_FILTER"] = jira_projects_filter

    if check:
        from mcp_atlassian.check import run_check

        if current_logging_level > logging.INFO:
            # The report already says what failed. Use -v to see the log too.
            logging.disable(logging.CRITICAL)
        sys.exit(run_check())

    from mcp_atlassian.utils.io import configure_file_root_for_transport

    try:
        configure_file_root_for_transport(final_transport)
    except ValueError as e:
        logger.error(f"Refusing to start: {e}")
        sys.exit(1)

    from mcp_atlassian.servers import main_mcp

    run_kwargs = {
        "transport": final_transport,
    }

    if final_transport == "stdio":
        logger.info("Starting server with STDIO transport.")
    elif final_transport in ["sse", "streamable-http"]:
        run_kwargs["host"] = final_host
        run_kwargs["port"] = final_port
        run_kwargs["log_level"] = logging.getLevelName(current_logging_level).lower()

        if final_path is not None:
            run_kwargs["path"] = final_path

        log_display_path = final_path
        if log_display_path is None:
            if final_transport == "sse":
                log_display_path = fastmcp_settings.sse_path or "/sse"
            else:
                log_display_path = fastmcp_settings.streamable_http_path or "/mcp"

        run_kwargs["stateless_http"] = final_stateless
        _warn_unrestricted_header_urls()

        if final_ssl_enabled:
            run_kwargs["uvicorn_config"] = {
                "ssl_certfile": final_ssl_certfile,
                "ssl_keyfile": final_ssl_keyfile,
                "ssl_ciphers": _TLS_LISTENER_CIPHERS,
            }

        scheme = "https" if final_ssl_enabled else "http"
        logger.info(
            f"Starting server with {final_transport.upper()} transport on "
            f"{scheme}://{final_host}:{final_port}{log_display_path}"
        )
    else:
        logger.error(
            f"Invalid transport type '{final_transport}' determined. Cannot start server."
        )
        sys.exit(1)

    # Set up signal handlers for graceful shutdown
    setup_signal_handlers()

    # For STDIO transport, also handle EOF detection
    if final_transport == "stdio":
        logger.debug("STDIO transport detected, setting up stdin monitoring")

    try:
        logger.debug("Starting asyncio event loop...")

        if final_transport == "stdio":
            asyncio.run(_run_stdio_with_stdin_guard(run_kwargs))
        else:
            # For HTTP transports (SSE, streamable-http), don't use stdin monitoring
            # as it causes premature shutdown when the client closes stdin
            # The server should only rely on OS signals for shutdown
            logger.debug(
                f"Running server for {final_transport} transport without stdin monitoring"
            )
            asyncio.run(main_mcp.run_async(**run_kwargs))
    except MissingServiceConfigurationError as e:
        raise click.ClickException(str(e)) from e
    except (KeyboardInterrupt, SystemExit) as e:
        logger.info(f"Server shutdown initiated: {type(e).__name__}")
    except Exception as e:
        logger.error(f"Server encountered an error: {e}", exc_info=True)
        sys.exit(1)
    finally:
        ensure_clean_exit()


__all__ = ["main", "__version__"]

if __name__ == "__main__":
    main()
