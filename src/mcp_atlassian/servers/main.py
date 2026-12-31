"""Main FastMCP server setup for Atlassian integration."""

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Literal, Optional
from urllib.parse import urlparse

from fastmcp import FastMCP
from fastmcp import settings as fastmcp_settings
from fastmcp.exceptions import NotFoundError, ValidationError
from fastmcp.server.event_store import EventStore
from fastmcp.server.http import StarletteWithLifespan
from fastmcp.tools import Tool as FastMCPTool
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken as SDKAccessToken
from mcp.types import (
    CallToolRequest,
    CallToolResult,
    ListToolsRequest,
    ListToolsResult,
    ServerResult,
)
from mcp.types import Tool as MCPTool
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mcp_atlassian.confluence.config import ConfluenceConfig
from mcp_atlassian.exceptions import MissingServiceConfigurationError
from mcp_atlassian.jira.config import JiraConfig
from mcp_atlassian.servers import compact
from mcp_atlassian.servers.async_utils import (
    URL_CHECK_BUSY_MESSAGE,
    UrlCheckBusy,
    run_url_check,
)
from mcp_atlassian.utils.credential_command import (
    deferred_pat_outranks,
    get_resolver,
)
from mcp_atlassian.utils.env import is_env_truthy
from mcp_atlassian.utils.environment import (
    get_available_services,
    get_missing_service_settings,
)
from mcp_atlassian.utils.io import (
    configure_file_root_for_transport,
    is_read_only_mode,
)
from mcp_atlassian.utils.oauth import (
    CLOUD_AUTHORIZE_URL,
    CLOUD_TOKEN_URL,
    DC_AUTHORIZE_PATH,
    DC_TOKEN_PATH,
)
from mcp_atlassian.utils.token_verifier import AtlassianOpaqueTokenVerifier
from mcp_atlassian.utils.tools import get_enabled_tools, should_include_tool
from mcp_atlassian.utils.toolsets import (
    get_enabled_toolsets,
    should_include_tool_by_toolset,
)
from mcp_atlassian.utils.urls import is_atlassian_cloud_url

from .client_storage import build_oauth_client_storage_from_env
from .confluence import confluence_mcp
from .context import MainAppContext
from .error_handling import ErrorPreservingFastMCP
from .jira import jira_mcp
from .oauth_proxy import HardenedOAuthProxy, parse_env_list

logger = logging.getLogger("mcp-atlassian.server.main")

DEFAULT_HOST = "0.0.0.0"  # noqa: S104
DEFAULT_ALLOWED_REDIRECT_URIS = [
    "http://localhost:*",
    "http://127.0.0.1:*",
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://chat.openai.com/connector_platform_oauth_redirect",
]
DEFAULT_ALLOWED_GRANT_TYPES = ["authorization_code", "refresh_token"]
OAUTH_PROXY_ENABLE_ENV = "ATLASSIAN_OAUTH_PROXY_ENABLE"


def _sanitize_schema_for_compatibility(tool: MCPTool) -> MCPTool:
    """Sanitize tool inputSchema for AI platform compatibility.

    Collapses simple nullable ``anyOf`` unions that Pydantic v2 generates
    for ``T | None`` into a plain ``{"type": T}`` property.  This fixes
    Vertex AI / Google ADK rejecting ``anyOf`` alongside ``default`` or
    ``description`` fields (issues #640, #733).

    The transform is intentionally conservative — it only flattens nullable
    unions with exactly one non-null branch so that complex multi-type schemas
    are left untouched. FastMCP/Pydantic can emit nested nullable unions on
    Python 3.10, so nullable branches are resolved recursively.

    Note: Only top-level ``properties`` are processed.  Nested schemas
    (e.g. ``items`` of arrays or ``properties`` of sub-objects) are not
    walked.  This is sufficient for current tool definitions; extend if
    nested ``anyOf`` patterns appear in the future.

    Args:
        tool: The MCP tool whose inputSchema will be sanitized in-place.

    Returns:
        The same MCPTool instance (mutated) for chaining convenience.
    """
    schema = tool.inputSchema
    if not schema or not isinstance(schema, dict):
        return tool

    properties = schema.get("properties")
    if not properties or not isinstance(properties, dict):
        return tool

    def resolve_nullable_schema(schema_def: dict[str, Any]) -> dict[str, Any] | None:
        any_of = schema_def.get("anyOf")
        if not any_of or not isinstance(any_of, list):
            return None

        # Only flatten nullable unions with exactly one non-null branch.
        non_null = [v for v in any_of if v != {"type": "null"}]
        null_present = any(v == {"type": "null"} for v in any_of)
        if not null_present or len(non_null) != 1 or not isinstance(non_null[0], dict):
            return None

        candidate = non_null[0]
        nested = resolve_nullable_schema(candidate)
        resolved = nested if nested is not None else candidate
        if "type" not in resolved:
            return None

        return {key: value for key, value in resolved.items() if key != "anyOf"}

    for _prop_name, prop_def in properties.items():
        if not isinstance(prop_def, dict):
            continue

        resolved_schema = resolve_nullable_schema(prop_def)
        if resolved_schema is None:
            continue

        # Collapse: pull the real schema up, drop anyOf, and preserve outer
        # metadata such as description/default when both levels provide it.
        prop_def.pop("anyOf")
        for key, value in resolved_schema.items():
            if key in {"default", "description"} and key in prop_def:
                continue
            prop_def[key] = value

    return tool


async def health_check(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


def _skipped_services_notice(
    skipped_services: list[str], *, is_stdio: bool
) -> str | None:
    """Tell the client which services lack settings, by name and without values."""
    notices = []
    for service in skipped_services:
        # Over HTTP a site alone can be deliberate: clients send credentials later.
        missing = get_missing_service_settings(
            service, site_alone_is_incomplete=is_stdio
        )
        if missing:
            notices.append(
                f"{service.title()} was skipped at startup because its "
                f"configuration is incomplete. Missing: {', '.join(missing)}."
            )
    if not notices:
        return None
    notices.append(
        "Add what is missing to the MCP server's environment and restart it."
    )
    return " ".join(notices)


@asynccontextmanager
async def main_lifespan(app: FastMCP[MainAppContext]) -> AsyncIterator[dict[str, Any]]:
    logger.info("Main Atlassian MCP server lifespan starting...")
    services = get_available_services()
    resolver = get_resolver()
    has_deferred_jira_auth = resolver.has_deferred_credentials("jira")
    has_deferred_confluence_auth = resolver.has_deferred_credentials("confluence")
    read_only = is_read_only_mode()
    enabled_tools = get_enabled_tools()
    enabled_toolsets = get_enabled_toolsets()
    profile = os.getenv("TOOL_LIST_PROFILE", "").strip().lower()
    if profile and profile != "compact":
        logger.warning("Unknown TOOL_LIST_PROFILE, listing all permitted tools.")

    loaded_jira_config: JiraConfig | None = None
    loaded_confluence_config: ConfluenceConfig | None = None

    if services.get("jira"):
        try:
            jira_config = JiraConfig.from_env()
            if jira_config.is_auth_configured():
                loaded_jira_config = jira_config
                logger.info(
                    "Jira configuration loaded and authentication is configured."
                )
            else:
                logger.warning(
                    "Jira URL found, but authentication is not fully configured. Jira tools will be unavailable."
                )
        except ValueError as e:
            if has_deferred_jira_auth:
                logger.info("Jira credential resolution deferred until first use.")
            else:
                logger.error(f"Failed to load Jira configuration: {e}", exc_info=True)
        except Exception as e:
            logger.error(f"Failed to load Jira configuration: {e}", exc_info=True)

    if services.get("confluence"):
        try:
            confluence_config = ConfluenceConfig.from_env()
            if confluence_config.is_auth_configured():
                loaded_confluence_config = confluence_config
                logger.info(
                    "Confluence configuration loaded and authentication is configured."
                )
            else:
                logger.warning(
                    "Confluence URL found, but authentication is not fully configured. Confluence tools will be unavailable."
                )
        except ValueError as e:
            if has_deferred_confluence_auth:
                logger.info(
                    "Confluence credential resolution deferred until first use."
                )
            else:
                logger.error(
                    f"Failed to load Confluence configuration: {e}", exc_info=True
                )
        except Exception as e:
            logger.error(f"Failed to load Confluence configuration: {e}", exc_info=True)

    # A deferred credential wins when nothing loaded eagerly, or when it would
    # have outranked what did load (Server/DC personal tokens beat Basic and
    # OAuth in from_env, but a deferred one is invisible to it at startup).
    deferred_jira_wins = has_deferred_jira_auth and (
        loaded_jira_config is None
        or deferred_pat_outranks(
            "jira",
            is_cloud=loaded_jira_config.is_cloud,
            auth_type=loaded_jira_config.auth_type,
        )
    )
    deferred_confluence_wins = has_deferred_confluence_auth and (
        loaded_confluence_config is None
        or deferred_pat_outranks(
            "confluence",
            is_cloud=loaded_confluence_config.is_cloud,
            auth_type=loaded_confluence_config.auth_type,
        )
    )

    app_context = MainAppContext(
        full_jira_config=loaded_jira_config,
        full_confluence_config=loaded_confluence_config,
        has_deferred_jira_auth=deferred_jira_wins,
        has_deferred_confluence_auth=deferred_confluence_wins,
        read_only=read_only,
        enabled_tools=enabled_tools,
        enabled_toolsets=enabled_toolsets,
        compact_tool_list=profile == "compact",
    )
    logger.info(f"Read-only mode: {'ENABLED' if read_only else 'DISABLED'}")
    logger.info(f"Enabled tools filter: {enabled_tools or 'All tools enabled'}")
    logger.info(f"Enabled toolsets filter: {sorted(enabled_toolsets)}")

    skipped_services = []
    if loaded_jira_config is None and not has_deferred_jira_auth:
        skipped_services.append("jira")
    if loaded_confluence_config is None and not has_deferred_confluence_auth:
        skipped_services.append("confluence")
    notice = _skipped_services_notice(
        skipped_services, is_stdio=getattr(app, "_is_stdio", False) is True
    )
    original_instructions = app.instructions
    if notice:
        logger.warning(notice)
        app.instructions = (
            f"{original_instructions}\n\n{notice}" if original_instructions else notice
        )

    try:
        yield {"app_lifespan_context": app_context}
    except Exception as e:
        logger.error(f"Error during lifespan: {e}", exc_info=True)
        raise
    finally:
        app.instructions = original_instructions
        logger.info("Main Atlassian MCP server lifespan shutting down...")
        # Perform any necessary cleanup here
        try:
            # Close any open connections if needed
            if loaded_jira_config:
                logger.debug("Cleaning up Jira resources...")
            if loaded_confluence_config:
                logger.debug("Cleaning up Confluence resources...")
        except Exception as e:
            logger.error(f"Error during cleanup: {e}", exc_info=True)
        logger.info("Main Atlassian MCP server lifespan shutdown complete.")


class AtlassianMCP(ErrorPreservingFastMCP[MainAppContext]):
    """Custom FastMCP server class for Atlassian integration with tool filtering."""

    _active_streamable_http_path: str | None = None
    _is_stdio: bool = False

    async def run_stdio_async(
        self,
        show_banner: bool = True,
        log_level: str | None = None,
        stateless: bool = False,
    ) -> None:
        """Require a service on stdio, where clients cannot send HTTP auth headers."""
        if not any(get_available_services().values()):
            raise MissingServiceConfigurationError(
                "Set JIRA_URL or CONFLUENCE_URL (or ATLASSIAN_CLOUD_ID for a scoped "
                "API token) and the corresponding credentials."
            )
        self._is_stdio = True
        await super().run_stdio_async(show_banner, log_level, stateless)

    @staticmethod
    def _normalize_http_path(path: str) -> str:
        normalized_path = path.strip()
        if not normalized_path:
            return "/"
        if not normalized_path.startswith("/"):
            normalized_path = f"/{normalized_path}"
        normalized_path = normalized_path.rstrip("/")
        return normalized_path or "/"

    def get_streamable_http_path(self) -> str:
        if self._active_streamable_http_path:
            return self._active_streamable_http_path
        return self._normalize_http_path(fastmcp_settings.streamable_http_path)

    def _app_context(self) -> MainAppContext | None:
        lifespan = self._mcp_server.request_context.lifespan_context
        return (
            lifespan.get("app_lifespan_context") if isinstance(lifespan, dict) else None
        )

    def _tool_filter_context(self) -> dict[str, Any] | None:
        """Gather the per-request tool-enablement context (read-only mode, enabled
        tools/toolsets, service availability) from the lifespan/request context.

        Returns None when the lifespan context is unavailable.
        """
        req_context = self._mcp_server.request_context
        if req_context is None or req_context.lifespan_context is None:
            return None

        app_lifespan_state = self._app_context()
        read_only = (
            getattr(app_lifespan_state, "read_only", False)
            if app_lifespan_state
            else False
        )
        enabled_tools_filter = (
            getattr(app_lifespan_state, "enabled_tools", None)
            if app_lifespan_state
            else None
        )
        enabled_toolsets_filter: set[str] | None = (
            getattr(app_lifespan_state, "enabled_toolsets", None)
            if app_lifespan_state
            else None
        )

        header_based_services = {"jira": False, "confluence": False}
        service_headers: dict[str, str] = {}
        request = getattr(req_context, "request", None)
        if request is not None:
            request_service_headers = getattr(
                request.state, "atlassian_service_headers", {}
            )
            if isinstance(request_service_headers, dict) and request_service_headers:
                service_headers = request_service_headers
                header_based_services = get_available_services(service_headers)

        jira_config = (
            app_lifespan_state.full_jira_config if app_lifespan_state else None
        )
        jira_url_header = service_headers.get("X-Atlassian-Jira-Url")
        jira_is_cloud: bool | None = None
        if jira_url_header:
            jira_is_cloud = is_atlassian_cloud_url(jira_url_header)
        elif jira_config is not None:
            jira_is_cloud = bool(jira_config.is_cloud)

        return {
            "read_only": read_only,
            "enabled_tools_filter": enabled_tools_filter,
            "enabled_toolsets_filter": enabled_toolsets_filter,
            "app_lifespan_state": app_lifespan_state,
            "header_based_services": header_based_services,
            "jira_is_cloud": jira_is_cloud,
        }

    def _is_tool_authorized(
        self, registered_name: str, tool_obj: FastMCPTool, ctx: dict[str, Any]
    ) -> bool:
        """Authorization boundaries enforced at BOTH listing and call time: the
        ENABLED_TOOLS allowlist, the enabled toolsets, and read-only mode.

        These are security boundaries — a tool excluded here must not be invocable
        by name. (Service availability, below, is a listing-only UX filter: an
        unavailable-service tool simply fails naturally if called.)
        """
        tool_tags = tool_obj.tags
        if not should_include_tool_by_toolset(
            tool_tags, ctx["enabled_toolsets_filter"]
        ):
            return False
        if not should_include_tool(registered_name, ctx["enabled_tools_filter"]):
            return False
        if ctx["read_only"] and "write" in tool_tags:
            return False
        return True

    @staticmethod
    def _is_tool_supported_on_deployment(
        tool_obj: FastMCPTool, ctx: dict[str, Any]
    ) -> bool:
        """Return whether a tool is supported by the configured deployment."""
        tool_tags = tool_obj.tags
        if "cloud_only" in tool_tags and "jira" in tool_tags:
            return ctx["jira_is_cloud"] is not False
        return True

    def _is_tool_enabled(
        self, registered_name: str, tool_obj: FastMCPTool, ctx: dict[str, Any]
    ) -> bool:
        """Listing filter: the tool is authorized AND its backing service is
        configured/available (the latter is a listing-only graceful-hide)."""
        if not self._is_tool_authorized(registered_name, tool_obj, ctx):
            return False
        if not self._is_tool_supported_on_deployment(tool_obj, ctx):
            return False

        app_lifespan_state = ctx["app_lifespan_state"]
        header_based_services = ctx["header_based_services"]
        tool_tags = tool_obj.tags

        is_jira_tool = "jira" in tool_tags
        is_confluence_tool = "confluence" in tool_tags
        if app_lifespan_state:
            jira_available = (
                app_lifespan_state.full_jira_config is not None
                or app_lifespan_state.has_deferred_jira_auth
            ) or header_based_services.get("jira", False)
            confluence_available = (
                app_lifespan_state.full_confluence_config is not None
                or app_lifespan_state.has_deferred_confluence_auth
            ) or header_based_services.get("confluence", False)
            if is_jira_tool and not jira_available:
                return False
            if is_confluence_tool and not confluence_available:
                return False
        elif is_jira_tool or is_confluence_tool:
            if is_jira_tool and not header_based_services.get("jira", False):
                return False
            if is_confluence_tool and not header_based_services.get(
                "confluence", False
            ):
                return False
        return True

    def _setup_handlers(self) -> None:
        """Shorten the wire response after the SDK has cached all target schemas."""
        super()._setup_handlers()
        handlers = self._mcp_server.request_handlers
        list_all = handlers[ListToolsRequest]

        async def list_tools(request: ListToolsRequest | None) -> ServerResult:
            result = await list_all(request)
            # The SDK also calls this handler with None on a schema cache miss.
            if request is not None and isinstance(result.root, ListToolsResult):
                state = self._app_context()
                if state and state.compact_tool_list:
                    tools = result.root.tools
                    permitted = [t for t in tools if t.name not in compact.HELPERS]
                    visible = compact.PINNED | compact.HELPERS
                    short = [t for t in tools if t.name in visible]
                    # When filters leave few tools, the helpers would make the
                    # list no shorter. List the tools themselves instead.
                    # Clients that cached the helpers can still call them.
                    result.root.tools = (
                        short if len(short) < len(permitted) else permitted
                    )
            return result

        handlers[ListToolsRequest] = list_tools

    async def _permitted_tools(self, ctx: dict[str, Any]) -> list[FastMCPTool]:
        all_tools = await self.list_tools()
        logger.debug(
            f"Aggregated {len(all_tools)} tools before filtering: "
            f"{[tool.name for tool in all_tools]}"
        )
        allowed = []
        for tool in all_tools:
            if self._is_tool_enabled(tool.name, tool, ctx):
                allowed.append(tool)
            else:
                logger.debug(f"Excluding tool '{tool.name}' (filtered)")
        return allowed

    @staticmethod
    def _describe(tool: FastMCPTool) -> MCPTool:
        # The sanitizer edits nested properties. Keep the mounted schema intact.
        descriptor = tool.to_mcp_tool(name=tool.name).model_copy(deep=True)
        return _sanitize_schema_for_compatibility(descriptor)

    async def _list_tools_mcp(self) -> list[MCPTool]:  # type: ignore[override]
        # Use the SDK's list return type so a refresh replaces the schema cache.
        ctx = self._tool_filter_context()
        if ctx is None:
            logger.warning(
                "Lifespan context not available during _list_tools_mcp call."
            )
            return []

        allowed = await self._permitted_tools(ctx)
        filtered_tools = [self._describe(t) for t in allowed]
        state = ctx["app_lifespan_state"]
        if state and state.compact_tool_list:
            permitted = {t.name for t in allowed}
            for descriptor in filtered_tools:
                compact.restrict_references(descriptor, permitted)
            filtered_tools.extend(compact.helpers(allowed, filtered_tools))

        logger.debug(
            f"_list_tools_mcp: Total tools after filtering: {len(filtered_tools)}"
        )
        return filtered_tools

    async def _call_tool_mcp(self, key: str, arguments: dict[str, Any]) -> Any:
        # Enforce the same enablement filter at call time as at listing time, so a
        # tool hidden from the listing (read-only mode, not in ENABLED_TOOLS, toolset
        # disabled, or deployment-incompatible) cannot be invoked directly by name.
        # Under an active filter context, denials and genuinely unknown tools raise
        # byte-identical messages here (no exists-but-disabled leak), decoupled from
        # upstream's error format (FastMCP uses a repr-quoted name).
        ctx = self._tool_filter_context()
        if ctx is None:
            return await super()._call_tool_mcp(key, arguments)
        state = ctx["app_lifespan_state"]
        if key in compact.HELPERS and state and state.compact_tool_list:
            allowed = await self._permitted_tools(ctx)
            if key == compact.SEARCH:
                return await compact.search(allowed, arguments, self._describe)
            # Reuse the SDK's validation and result handling for the target
            # without creating a new session or changing the request context.
            request = compact.resolve(allowed, key, arguments, self._describe)
            if isinstance(request, CallToolResult):
                return request
            handler = self._mcp_server.request_handlers[CallToolRequest]
            return (await handler(request)).root

        tool_obj = await self.get_tool(key)
        if (
            tool_obj is None
            or not self._is_tool_authorized(key, tool_obj, ctx)
            or not self._is_tool_supported_on_deployment(tool_obj, ctx)
        ):
            message = f"Unknown tool: {key}"
            raise NotFoundError(message)
        try:
            return await super()._call_tool_mcp(key, arguments)
        except ValidationError as exc:
            # The SDK turns exceptions into text at the call boundary. Handle
            # argument validation here, while it is distinct from service errors.
            if not state or not state.compact_tool_list:
                raise
            permitted = {t.name for t in await self._permitted_tools(ctx)}
            if key not in permitted:
                raise
            descriptor = compact.restrict_references(
                self._describe(tool_obj), permitted
            )
            return compact.argument_error(descriptor, str(exc))

    def http_app(
        self,
        path: str | None = None,
        middleware: list[Middleware] | None = None,
        json_response: bool | None = None,
        stateless_http: bool | None = None,
        transport: Literal["http", "streamable-http", "sse"] = "streamable-http",
        event_store: EventStore | None = None,
        retry_interval: int | None = None,
        host_origin_protection: bool | Literal["auto"] | None = None,
        allowed_hosts: list[str] | None = None,
        allowed_origins: list[str] | None = None,
    ) -> StarletteWithLifespan:
        # The CLI sets the file-path boundary before starting, but an ASGI
        # server that imports this app directly (``uvicorn module:app``) never
        # runs the CLI. Every HTTP app serves remote callers, so set the
        # remote boundary here as well; it raises on a root/home directory.
        configure_file_root_for_transport(
            "sse" if transport == "sse" else "streamable-http"
        )
        host_origin_protection, allowed_origins = _host_origin_defaults(
            host_origin_protection, allowed_origins
        )
        final_path = path
        auth_paths: frozenset[str]
        auth_mounts: frozenset[str] = frozenset()
        if transport in ("http", "streamable-http"):
            configured_path = path or fastmcp_settings.streamable_http_path
            final_path = self._normalize_http_path(configured_path)
            self._active_streamable_http_path = final_path
            auth_paths = frozenset({final_path})
        else:
            sse_path = self._normalize_http_path(path or fastmcp_settings.sse_path)
            message_path = self._normalize_http_path(fastmcp_settings.message_path)
            auth_paths = frozenset({sse_path})
            # FastMCP serves the SSE message endpoint through a Starlette Mount,
            # which accepts every method and every sub-path.
            auth_mounts = frozenset({message_path})

        user_token_mw = Middleware(
            UserTokenMiddleware,
            mcp_server_ref=self,
            auth_paths=auth_paths,
            auth_mounts=auth_mounts,
        )
        final_middleware_list = [user_token_mw]
        if middleware:
            final_middleware_list.extend(middleware)
        app = super().http_app(
            path=final_path,
            middleware=final_middleware_list,
            json_response=json_response,
            stateless_http=stateless_http,
            transport=transport,
            event_store=event_store,
            retry_interval=retry_interval,
            host_origin_protection=host_origin_protection,
            allowed_hosts=allowed_hosts,
            allowed_origins=allowed_origins,
        )
        return app


# Browser origins on this machine. "[[]" is fnmatch for a literal "[".
_LOCAL_ORIGINS = (
    "http://localhost:*",
    "https://localhost:*",
    "http://127.0.0.1:*",
    "https://127.0.0.1:*",
    "http://[[]::1]:*",
    "https://[[]::1]:*",
)


def _host_origin_defaults(
    requested: bool | Literal["auto"] | None,
    allowed_origins: list[str] | None,
) -> tuple[bool | Literal["auto"] | None, list[str] | None]:
    """Return the Host/Origin protection and origin allowlist for an HTTP app.

    FastMCP checks Host and Origin only when asked to. When header-less
    requests are served with the operator's global credentials
    (``ALLOW_GLOBAL_CRED_FALLBACK`` or ``IGNORE_HEADER_AUTH``), a page in a
    browser that can reach the listener could act with those credentials.
    There the default becomes FastMCP's ``"auto"`` mode with an explicit
    origin allowlist: a request that carries an ``Origin`` header must come
    from a local origin or one the operator listed, on every address, while
    the ``Host`` check stays on loopback requests so a proxied or container
    bind keeps working. Requests without ``Origin`` (MCP clients, proxies)
    are unaffected. An explicit ``FASTMCP_HTTP_HOST_ORIGIN_PROTECTION`` or a
    protection value other than the off default is kept as given.

    Args:
        requested: The protection passed to ``http_app``. ``run_async`` passes
            the resolved FastMCP setting, so ``False`` can mean "not set".
        allowed_origins: The origin allowlist passed to ``http_app``.

    Returns:
        The protection and origin allowlist to pass to FastMCP.
    """
    if requested not in (None, False):
        return requested, allowed_origins
    if "http_host_origin_protection" in fastmcp_settings.model_fields_set:
        return requested, allowed_origins
    if not (
        is_env_truthy("ALLOW_GLOBAL_CRED_FALLBACK")
        or is_env_truthy("IGNORE_HEADER_AUTH")
    ):
        return requested, allowed_origins
    configured = (
        allowed_origins
        if allowed_origins is not None
        else fastmcp_settings.http_allowed_origins
    )
    return "auto", [*(configured or []), *_LOCAL_ORIGINS]


def _route_path(scope: Scope) -> str:
    """Return the path the Starlette router matches for ``scope``.

    Starlette strips ``root_path`` (set by ``uvicorn --root-path`` or a parent
    ``Mount``) from ``path`` before routing, so the auth gate must compare the
    same stripped path; otherwise ``/prefix/mcp`` is routed to ``/mcp`` while
    the gate sees ``/prefix/mcp`` and lets it through. This mirrors
    ``starlette._utils.get_route_path``.
    """
    path: str = scope.get("path", "")
    root_path: str = scope.get("root_path", "") or ""
    if not root_path or not path.startswith(root_path):
        return path
    if path == root_path:
        return ""
    if path[len(root_path)] == "/":
        return path[len(root_path) :]
    return path


# Keys the session-owner fingerprint of header credentials. Sessions live in
# this process only, so a per-process key is enough.
_PRINCIPAL_KEY = secrets.token_bytes(32)


def _header_principal(state: dict[str, Any]) -> AuthenticatedUser | None:
    """Return the caller that a request's header credentials identify.

    The MCP SDK records ``scope["user"]`` when a transport session opens and
    answers "session not found" to any later request whose user differs, so
    one caller cannot end or post into another caller's session. Header
    credentials are not checked here (the upstream checks them), so the
    identity is a keyed fingerprint of the secrets themselves, never the
    secrets. URLs and the cloud ID are routing, not identity, and are left out.
    """
    auth_type = state.get("user_atlassian_auth_type")
    if not auth_type:
        return None
    service = state.get("atlassian_service_headers") or {}
    material = json.dumps(
        [
            auth_type,
            state.get("user_atlassian_token"),
            state.get("user_atlassian_email"),
            state.get("user_atlassian_api_token"),
            service.get("X-Atlassian-Jira-Personal-Token"),
            service.get("X-Atlassian-Confluence-Personal-Token"),
        ]
    )
    subject = hmac.new(_PRINCIPAL_KEY, material.encode(), hashlib.sha256).hexdigest()
    return AuthenticatedUser(
        SDKAccessToken(
            token="",  # noqa: S106 - no token is exposed through the user
            client_id="mcp-atlassian-header",
            scopes=[],
            subject=subject,
        )
    )


# Atlassian cloud IDs are UUIDs. Allow letters, digits and hyphens only, so a
# header value cannot add path segments, a query or a fragment to the API URL.
_CLOUD_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,127}")


class UserTokenMiddleware:
    """ASGI-compliant middleware to extract Atlassian user tokens/credentials.

    Based on PR #700 by @isaacpalomero - fixes ASGI protocol violations that caused
    server crashes when MCP clients disconnect during HTTP requests.
    """

    def __init__(
        self,
        app: ASGIApp,
        mcp_server_ref: Optional["AtlassianMCP"] = None,
        auth_paths: frozenset[str] | None = None,
        auth_mounts: frozenset[str] | None = None,
    ) -> None:
        """Initialize the middleware.

        Args:
            app: The downstream ASGI application.
            mcp_server_ref: The MCP server, used to resolve the transport path.
            auth_paths: Transport paths that require authentication for every
                HTTP method. Defaults to the streamable HTTP path.
            auth_mounts: Transport mount points that require authentication for
                every HTTP method on the mount path and all of its sub-paths.
        """
        self.app = app
        self.mcp_server_ref = mcp_server_ref
        self.auth_paths = auth_paths
        self.auth_mounts = auth_mounts or frozenset()
        if not self.mcp_server_ref:
            logger.warning(
                "UserTokenMiddleware initialized without mcp_server_ref. "
                "Path matching for MCP endpoint might fail if settings are needed."
            )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Pass through non-HTTP requests directly per ASGI spec
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # According to ASGI spec, middleware should copy scope when modifying it
        scope_copy: Scope = dict(scope)

        # Ensure state exists in scope - this is where Starlette stores request state
        if "state" not in scope_copy:
            scope_copy["state"] = {}

        # Initialize default authentication state (only initialize fields that should always exist)
        # Note: user_atlassian_token and user_atlassian_auth_type are NOT initialized
        # They are only set when present, so hasattr() checks work correctly
        scope_copy["state"]["user_atlassian_email"] = None
        scope_copy["state"]["user_atlassian_cloud_id"] = None
        scope_copy["state"]["auth_validation_error"] = None

        logger.debug(
            f"UserTokenMiddleware: Processing {scope_copy.get('method', 'UNKNOWN')} "
            f"{scope_copy.get('path', 'UNKNOWN')}"
        )

        # Skip auth header processing if IGNORE_HEADER_AUTH is set
        # (useful for GCP Cloud Run / AWS ALB that inject Authorization headers)
        ignore_header_auth = is_env_truthy("IGNORE_HEADER_AUTH")

        # Only process authentication for our MCP endpoint
        if (
            not ignore_header_auth
            and self.mcp_server_ref
            and self._should_process_auth(scope_copy)
        ):
            await self._process_authentication_headers(scope_copy)

        # Create wrapped send function to handle client disconnections gracefully
        async def safe_send(message: Message) -> None:
            try:
                await send(message)
            except (ConnectionResetError, BrokenPipeError, OSError) as e:
                # Client disconnected - log but don't propagate to avoid ASGI violations
                logger.debug(
                    f"Client disconnected during response: {type(e).__name__}: {e}"
                )
                # Don't re-raise - this prevents the ASGI protocol violation
                return
            except Exception:
                # Re-raise unexpected errors
                raise

        # Address-check capacity is a server limit, not an auth failure: a 401
        # could make a client drop its stored credentials.
        if scope_copy["state"].get("url_check_busy"):
            await self._send_json_error_response(
                safe_send,
                503,
                URL_CHECK_BUSY_MESSAGE,
                extra_headers=[(b"retry-after", b"1")],
            )
            return

        # Check for auth errors and return 401 before calling app
        auth_error = scope_copy["state"].get("auth_validation_error")
        if auth_error:
            logger.warning(f"Authentication failed: {auth_error}")
            await self._send_json_error_response(safe_send, 401, auth_error)
            return  # Don't call self.app - request is rejected

        # Without an OAuth provider, reject unauthenticated MCP requests at the
        # transport boundary so the downstream handler cannot fall back to the
        # operator's global credentials. When a provider is attached, defer to
        # FastMCP so it can return the RFC 9728 OAuth discovery challenge.
        if (
            not ignore_header_auth
            and self.mcp_server_ref
            and self._should_process_auth(scope_copy)
            and not scope_copy["state"].get("user_atlassian_auth_type")
            and self.mcp_server_ref.auth is None
            and not is_env_truthy("ALLOW_GLOBAL_CRED_FALLBACK")
        ):
            logger.warning(
                "UserTokenMiddleware: rejecting unauthenticated MCP request "
                "(no user identity and ALLOW_GLOBAL_CRED_FALLBACK is off)"
            )
            await self._send_json_error_response(
                safe_send,
                401,
                "Authentication required: no Atlassian credentials were provided.",
            )
            return  # Don't call self.app - request is rejected

        # Bind transport sessions to the header credential. With an OAuth
        # provider the user comes from its verified token only: a header
        # identity must never stand in for a token the provider refused.
        if (
            not ignore_header_auth
            and "user" not in scope_copy
            and self.mcp_server_ref is not None
            and getattr(self.mcp_server_ref, "auth", None) is None
        ):
            principal = _header_principal(scope_copy["state"])
            if principal is not None:
                scope_copy["user"] = principal

        # Call the next application with modified scope and safe send wrapper
        try:
            await self.app(scope_copy, receive, safe_send)
        finally:
            self._close_request_fetchers(scope_copy["state"])

    def _close_request_fetchers(self, state: dict[str, Any]) -> None:
        """Close request-scoped Jira/Confluence fetchers after the response."""
        # close() only releases the connection pool; dropping the fetcher from
        # state releases the Session that still holds its auth and headers.
        for state_key in ("jira_fetcher", "confluence_fetcher"):
            fetcher = state.pop(state_key, None)
            close = getattr(fetcher, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    logger.debug(
                        f"Error closing {state_key} after request", exc_info=True
                    )

    async def _send_json_error_response(
        self,
        send: Send,
        status_code: int,
        error_message: str,
        extra_headers: list[tuple[bytes, bytes]] | None = None,
    ) -> None:
        """Send a JSON error response via ASGI protocol.

        Args:
            send: ASGI send callable (should be safe_send wrapper).
            status_code: HTTP status code (e.g., 401).
            error_message: Error message to include in JSON body.
            extra_headers: Additional response headers.
        """
        body = json.dumps({"error": error_message}).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status_code,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    *(extra_headers or []),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    def _should_process_auth(self, scope: Scope) -> bool:
        """Check if this request targets an MCP transport endpoint.

        The check is by path only. Every HTTP method the transport routes accept
        (GET, HEAD, POST, PUT, DELETE, OPTIONS, ...) is authenticated the same way.
        """
        if not self.mcp_server_ref:
            return False

        try:
            request_path = AtlassianMCP._normalize_http_path(_route_path(scope))
            auth_paths = self.auth_paths
            if auth_paths is None:
                auth_paths = frozenset({self.mcp_server_ref.get_streamable_http_path()})
            if request_path in auth_paths:
                return True
            return any(
                request_path == mount
                or request_path.startswith(f"{mount.rstrip('/')}/")
                for mount in self.auth_mounts
            )
        except (AttributeError, ValueError) as e:
            logger.warning(f"Error checking auth path: {e}")
            return False

    async def _process_authentication_headers(self, scope: Scope) -> None:
        """Process authentication headers and store in scope state.

        URL headers are checked only when the request carries a credential,
        and their DNS check runs in a worker thread, off the event loop.
        """
        try:
            # Parse headers from scope (headers are byte tuples per ASGI spec)
            headers = dict(scope.get("headers", []))
            auth_header = headers.get(b"authorization")
            cloud_id_header = headers.get(b"x-atlassian-cloud-id")

            # Convert bytes to strings (ASGI headers are always bytes)
            auth_header_str = auth_header.decode("latin-1") if auth_header else None
            cloud_id_str = (
                cloud_id_header.decode("latin-1") if cloud_id_header else None
            )

            # Extract additional Atlassian service headers for service availability detection
            jira_token_header = headers.get(b"x-atlassian-jira-personal-token")
            jira_url_header = headers.get(b"x-atlassian-jira-url")
            confluence_token_header = headers.get(
                b"x-atlassian-confluence-personal-token"
            )
            confluence_url_header = headers.get(b"x-atlassian-confluence-url")

            # Convert service header bytes to strings
            jira_token_str = (
                jira_token_header.decode("latin-1") if jira_token_header else None
            )
            jira_url_str = (
                jira_url_header.decode("latin-1") if jira_url_header else None
            )
            confluence_token_str = (
                confluence_token_header.decode("latin-1")
                if confluence_token_header
                else None
            )
            confluence_url_str = (
                confluence_url_header.decode("latin-1")
                if confluence_url_header
                else None
            )

            # A URL header is used only together with a credential. Without
            # one the request is rejected below, so skip its DNS check.
            if not (auth_header_str or jira_token_str or confluence_token_str):
                jira_url_str = confluence_url_str = None

            # Reject a malformed Authorization header before any lookup.
            if auth_header_str:
                self._parse_auth_header(auth_header_str, scope)
                if scope["state"].get("auth_validation_error"):
                    return

            # Validate URLs to prevent SSRF
            if jira_url_str:
                ssrf_error = await run_url_check(jira_url_str)
                if ssrf_error:
                    scope["state"]["auth_validation_error"] = (
                        f"Forbidden: Invalid Jira URL - {ssrf_error}"
                    )
                    return

            if confluence_url_str:
                ssrf_error = await run_url_check(confluence_url_str)
                if ssrf_error:
                    scope["state"]["auth_validation_error"] = (
                        f"Forbidden: Invalid Confluence URL - {ssrf_error}"
                    )
                    return

            # Build service headers dict
            service_headers = {}
            if jira_token_str:
                service_headers["X-Atlassian-Jira-Personal-Token"] = jira_token_str
            if jira_url_str:
                service_headers["X-Atlassian-Jira-Url"] = jira_url_str
            if confluence_token_str:
                service_headers["X-Atlassian-Confluence-Personal-Token"] = (
                    confluence_token_str
                )
            if confluence_url_str:
                service_headers["X-Atlassian-Confluence-Url"] = confluence_url_str

            scope["state"]["atlassian_service_headers"] = service_headers
            if service_headers:
                logger.debug(
                    f"UserTokenMiddleware: Extracted service headers: {list(service_headers.keys())}"
                )

            logger.debug(
                f"UserTokenMiddleware: Processing auth for {scope.get('path')}, "
                f"AuthHeader present: {bool(auth_header_str)}, "
                f"CloudId present: {bool(cloud_id_str)}"
            )

            # Process Cloud ID. It is interpolated into the Atlassian API path,
            # so only accept the characters a cloud ID can contain.
            if cloud_id_str and cloud_id_str.strip():
                if not _CLOUD_ID_PATTERN.fullmatch(cloud_id_str.strip()):
                    scope["state"]["auth_validation_error"] = (
                        "Unauthorized: Invalid X-Atlassian-Cloud-Id header"
                    )
                    return
                scope["state"]["user_atlassian_cloud_id"] = cloud_id_str.strip()
                logger.debug(
                    f"UserTokenMiddleware: Extracted cloudId: {cloud_id_str.strip()}"
                )

            # The Authorization header was parsed above.
            if not auth_header_str:
                logger.debug("UserTokenMiddleware: No Authorization header provided")
                # If service headers are present without Authorization header, set PAT auth type
                if service_headers and (
                    (jira_token_str and jira_url_str)
                    or (confluence_token_str and confluence_url_str)
                ):
                    scope["state"]["user_atlassian_auth_type"] = "pat"
                    scope["state"]["user_atlassian_email"] = None
                    logger.debug(
                        "UserTokenMiddleware: Header-based authentication detected. Setting PAT auth type."
                    )

        except UrlCheckBusy:
            logger.warning("UserTokenMiddleware: URL header check capacity is full")
            scope["state"]["url_check_busy"] = True
        except Exception as e:
            logger.error(f"Error processing authentication headers: {e}", exc_info=True)
            scope["state"]["auth_validation_error"] = "Authentication processing error"

    def _parse_auth_header(self, auth_header: str, scope: Scope) -> None:
        """Parse the Authorization header and store credentials in scope state."""
        # Check prefix BEFORE stripping to preserve "Bearer " / "Token " matching
        if auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()  # Remove "Bearer " prefix and strip token
            if not token:
                scope["state"]["auth_validation_error"] = (
                    "Unauthorized: Empty Bearer token"
                )
            else:
                scope["state"]["user_atlassian_token"] = token
                scope["state"]["user_atlassian_auth_type"] = "oauth"
                logger.debug(
                    f"UserTokenMiddleware: Bearer token extracted (length {len(token)})"
                )

        elif auth_header.startswith("Token "):
            token = auth_header[6:].strip()  # Remove "Token " prefix and strip token
            if not token:
                scope["state"]["auth_validation_error"] = (
                    "Unauthorized: Empty Token (PAT)"
                )
            else:
                scope["state"]["user_atlassian_token"] = token
                scope["state"]["user_atlassian_auth_type"] = "pat"
                logger.debug(
                    f"UserTokenMiddleware: PAT token extracted (length {len(token)})"
                )

        elif auth_header.startswith("Basic "):
            encoded = auth_header[6:].strip()
            if not encoded:
                scope["state"]["auth_validation_error"] = (
                    "Unauthorized: Empty Basic auth credentials"
                )
                return
            try:
                decoded = base64.b64decode(encoded).decode("utf-8")
            except (ValueError, UnicodeDecodeError) as e:
                logger.warning(f"Failed to decode Basic auth: {e}")
                scope["state"]["auth_validation_error"] = (
                    "Unauthorized: Invalid Basic auth encoding"
                )
                return
            if ":" not in decoded:
                scope["state"]["auth_validation_error"] = (
                    "Unauthorized: Invalid Basic auth format. "
                    "Expected 'email:api_token'"
                )
                return
            email, api_token = decoded.split(":", 1)
            if not email or not api_token:
                scope["state"]["auth_validation_error"] = (
                    "Unauthorized: Email or API token is empty"
                )
                return
            scope["state"]["user_atlassian_email"] = email
            scope["state"]["user_atlassian_api_token"] = api_token
            scope["state"]["user_atlassian_auth_type"] = "basic"
            scope["state"]["user_atlassian_token"] = None
            logger.debug(
                f"UserTokenMiddleware: Basic auth extracted for email: {email}"
            )

        elif auth_header.strip():
            # Non-empty but unsupported auth type
            auth_value = auth_header.strip()
            if " " in auth_value:
                auth_type = auth_value.split(" ", 1)[0]
            else:
                # No space means no type prefix — likely a raw token.
                # Redact to avoid leaking credentials in logs.
                auth_type = "<redacted>"
            logger.warning(f"Unsupported Authorization type: {auth_type}")
            scope["state"]["auth_validation_error"] = (
                "Unauthorized: Only 'Bearer <OAuthToken>', "
                "'Token <PAT>', or 'Basic <base64(email:api_token)>' "
                "types are supported."
            )
        else:
            # Empty or whitespace-only
            scope["state"]["auth_validation_error"] = (
                "Unauthorized: Empty Authorization header"
            )


def _get_allowed_redirect_uris() -> list[str] | None:
    raw = os.getenv("ATLASSIAN_OAUTH_ALLOWED_CLIENT_REDIRECT_URIS")
    parsed = parse_env_list(raw)
    if parsed is None:
        return DEFAULT_ALLOWED_REDIRECT_URIS
    return parsed


def _get_allowed_grant_types() -> list[str]:
    raw = os.getenv("ATLASSIAN_OAUTH_ALLOWED_GRANT_TYPES")
    parsed = parse_env_list(raw)
    if parsed is None:
        return DEFAULT_ALLOWED_GRANT_TYPES
    if not parsed:
        logger.warning(
            "ATLASSIAN_OAUTH_ALLOWED_GRANT_TYPES is empty; defaulting to %s",
            DEFAULT_ALLOWED_GRANT_TYPES,
        )
        return DEFAULT_ALLOWED_GRANT_TYPES
    return parsed


def _resolve_upstream_oauth_endpoints(instance_url: str) -> tuple[str, str]:
    parsed_host = (urlparse(instance_url).hostname or "").lower()
    is_cloud = (
        is_atlassian_cloud_url(instance_url) or parsed_host == "auth.atlassian.com"
    )

    if is_cloud:
        return CLOUD_AUTHORIZE_URL, CLOUD_TOKEN_URL

    base_url = instance_url.rstrip("/")
    return f"{base_url}{DC_AUTHORIZE_PATH}", f"{base_url}{DC_TOKEN_PATH}"


def _is_cloud_instance(instance_url: str) -> bool:
    parsed_host = (urlparse(instance_url).hostname or "").lower()
    return is_atlassian_cloud_url(instance_url) or parsed_host == "auth.atlassian.com"


def _build_auth_provider() -> HardenedOAuthProxy | None:
    """Create an opt-in OAuth proxy auth provider with DCR + discovery support."""
    if not is_env_truthy(OAUTH_PROXY_ENABLE_ENV, "false"):
        logger.info(
            "OAuth proxy auth provider disabled; set %s=true to enable DCR/proxy routes.",
            OAUTH_PROXY_ENABLE_ENV,
        )
        return None

    instance_url = (
        os.getenv("ATLASSIAN_OAUTH_INSTANCE_URL")
        or os.getenv("JIRA_URL")
        or os.getenv("CONFLUENCE_URL")
    )
    client_id = (
        os.getenv("ATLASSIAN_OAUTH_CLIENT_ID")
        or os.getenv("JIRA_OAUTH_CLIENT_ID")
        or os.getenv("CONFLUENCE_OAUTH_CLIENT_ID")
    )
    client_secret = (
        os.getenv("ATLASSIAN_OAUTH_CLIENT_SECRET")
        or os.getenv("JIRA_OAUTH_CLIENT_SECRET")
        or os.getenv("CONFLUENCE_OAUTH_CLIENT_SECRET")
    )
    redirect_uri = os.getenv("ATLASSIAN_OAUTH_REDIRECT_URI")
    scope_env = os.getenv("ATLASSIAN_OAUTH_SCOPE", "")

    missing = [
        name
        for name, value in (
            (
                "instance URL (ATLASSIAN_OAUTH_INSTANCE_URL, JIRA_URL or CONFLUENCE_URL)",
                instance_url,
            ),
            (
                "client ID (ATLASSIAN_OAUTH_CLIENT_ID, JIRA_OAUTH_CLIENT_ID or "
                "CONFLUENCE_OAUTH_CLIENT_ID)",
                client_id,
            ),
            (
                "client secret (ATLASSIAN_OAUTH_CLIENT_SECRET, "
                "JIRA_OAUTH_CLIENT_SECRET or CONFLUENCE_OAUTH_CLIENT_SECRET)",
                client_secret,
            ),
            ("ATLASSIAN_OAUTH_REDIRECT_URI", redirect_uri),
        )
        if not value
    ]
    if missing:
        # Fail closed: starting without the proxy would serve every tool
        # with no authentication while the operator believes OAuth is on.
        raise ValueError(
            f"{OAUTH_PROXY_ENABLE_ENV} is true but the OAuth proxy cannot be "
            f"configured; missing: {', '.join(missing)}"
        )

    scopes = [s for part in scope_env.replace(",", " ").split() if (s := part)]
    is_cloud = _is_cloud_instance(instance_url)
    upstream_authorize, upstream_token = _resolve_upstream_oauth_endpoints(instance_url)

    parsed_redirect = urlparse(redirect_uri)
    raw_redirect_path = parsed_redirect.path or "/callback"

    base_url = os.getenv("PUBLIC_BASE_URL")
    if not base_url and parsed_redirect.scheme and parsed_redirect.netloc:
        redirect_dir = raw_redirect_path.rsplit("/", 1)[0]
        base_url = f"{parsed_redirect.scheme}://{parsed_redirect.netloc}{redirect_dir}"

    if not base_url:
        host = os.getenv("HOST", DEFAULT_HOST)
        port = os.getenv("PORT", "3000")
        host_for_url = "localhost" if host in (DEFAULT_HOST, "127.0.0.1") else host
        base_url = f"http://{host_for_url}:{port}"

    base_path = urlparse(base_url).path.rstrip("/")
    redirect_path = raw_redirect_path
    if base_path:
        if redirect_path == base_path:
            redirect_path = "/"
        elif redirect_path.startswith(base_path + "/"):
            redirect_path = redirect_path[len(base_path) :]

    if not redirect_path.startswith("/"):
        redirect_path = f"/{redirect_path}"

    allowed_client_redirect_uris = _get_allowed_redirect_uris()
    allowed_grant_types = _get_allowed_grant_types()
    require_consent = is_env_truthy("ATLASSIAN_OAUTH_REQUIRE_CONSENT", "true")
    enable_cimd = is_env_truthy("ATLASSIAN_OAUTH_ENABLE_CIMD", "true")
    verifier = AtlassianOpaqueTokenVerifier(required_scopes=scopes)

    return HardenedOAuthProxy(
        upstream_authorization_endpoint=upstream_authorize,
        upstream_token_endpoint=upstream_token,
        upstream_client_id=client_id,
        upstream_client_secret=client_secret,
        token_verifier=verifier,
        base_url=base_url,
        redirect_path=redirect_path,
        allowed_client_redirect_uris=allowed_client_redirect_uris,
        valid_scopes=scopes or None,
        allowed_grant_types=allowed_grant_types,
        forced_scopes=scopes or None,
        # Atlassian rejects the RFC 8707 resource indicator with
        # "invalid_target: Incorrect resource parameters". The proxy still
        # checks that a client's resource matches this server.
        forward_resource=False,
        token_endpoint_auth_method="client_secret_post",  # noqa: S106
        extra_authorize_params=(
            {"audience": "api.atlassian.com", "prompt": "consent"} if is_cloud else None
        ),
        client_storage=build_oauth_client_storage_from_env(),
        require_authorization_consent=require_consent,
        # Restricted-egress deployments can't fetch a client's CIMD URL (and
        # FastMCP blocks fetching one hosted on a private address anyway), so
        # advertising CIMD support there only breaks clients that try it
        # before falling back to DCR. Disabling it leaves DCR unaffected.
        enable_cimd=enable_cimd,
    )


main_mcp = AtlassianMCP(
    name="Atlassian MCP",
    lifespan=main_lifespan,
    auth=_build_auth_provider(),
)
main_mcp.mount(jira_mcp, namespace="jira")
main_mcp.mount(confluence_mcp, namespace="confluence")


@main_mcp.custom_route("/healthz", methods=["GET"], include_in_schema=False)
async def _health_check_route(request: Request) -> JSONResponse:
    return await health_check(request)


logger.info("Added /healthz endpoint for Kubernetes probes")
