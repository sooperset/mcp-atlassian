import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from functools import wraps
from inspect import getdoc
from typing import Any, TypeVar

import requests
from fastmcp import Context
from fastmcp.decorators import get_fastmcp_meta
from fastmcp.exceptions import ToolError
from fastmcp.tools.function_tool import ToolMeta
from requests.exceptions import HTTPError

from mcp_atlassian.exceptions import MCPAtlassianAuthenticationError
from mcp_atlassian.utils.http import ResponseTooLargeError
from mcp_atlassian.utils.ssrf_adapter import redact_url_userinfo
from mcp_atlassian.utils.toolsets import TOOLSET_TAG_PREFIX

logger = logging.getLogger(__name__)


F = TypeVar("F", bound=Callable[..., Awaitable[Any]])
_warned_deprecated_tools: set[str] = set()
_DEPRECATED_TOOL_MARKER = "__mcp_atlassian_deprecated_tool__"
_DEPRECATED_TOOL_REGISTRATION_HOOK = (
    "__mcp_atlassian_deprecated_tool_registration_hook__"
)


def deprecated_tool(
    replacement: str, *, toolset_tag: str = "legacy"
) -> Callable[[F], F]:
    """Mark a tool as deprecated and direct callers to its replacement.

    Args:
        replacement: Name of the replacement outcome-oriented tool.
        toolset_tag: Toolset that should contain the deprecated tool.
    """

    def decorator(func: F) -> F:
        metadata = get_fastmcp_meta(func)
        tool_name = (
            metadata.name
            if isinstance(metadata, ToolMeta) and metadata.name
            else func.__name__
        )
        original_description = (
            metadata.description
            if isinstance(metadata, ToolMeta) and metadata.description is not None
            else getdoc(func)
        )
        description = f"DEPRECATED: use {replacement}."
        if original_description:
            description = f"{description} {original_description}"
        existing_tags = (
            metadata.tags or set() if isinstance(metadata, ToolMeta) else set()
        )
        tags = {tag for tag in existing_tags if not tag.startswith(TOOLSET_TAG_PREFIX)}
        tags.add(f"{TOOLSET_TAG_PREFIX}{toolset_tag}")

        @wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            if tool_name not in _warned_deprecated_tools:
                logger.warning(
                    "Tool '%s' is deprecated; use '%s' instead.",
                    tool_name,
                    replacement,
                )
                _warned_deprecated_tools.add(tool_name)
            return await func(*args, **kwargs)

        wrapper.__doc__ = description
        setattr(wrapper, _DEPRECATED_TOOL_MARKER, True)
        updated_metadata = (
            replace(metadata, description=description, tags=tags)
            if isinstance(metadata, ToolMeta)
            else ToolMeta(description=description, tags=tags)
        )
        wrapper.__fastmcp__ = updated_metadata  # type: ignore[attr-defined]

        registration_hook = getattr(func, _DEPRECATED_TOOL_REGISTRATION_HOOK, None)
        if registration_hook is not None:
            registration_hook(wrapper, updated_metadata)
            delattr(wrapper, _DEPRECATED_TOOL_REGISTRATION_HOOK)

        return wrapper  # type: ignore

    return decorator


def format_http_error(error: HTTPError) -> str:
    """Format an HTTPError, preserving Jira field-level error keys.

    ``atlassian-python-api``'s ``RestClient.raise_for_status`` drops the keys
    from Jira's JSON ``errors`` dict and only joins ``errors.values()``
    (see ``atlassian-api/atlassian-python-api#1580``). When ``error.response``
    contains a JSON object with a non-empty ``errors`` dict, format each entry
    as ``<field>: <message>`` alongside any ``errorMessages``. Otherwise fall
    back to ``str(error)``.

    Args:
        error: The HTTPError to format.

    Returns:
        Formatted error message string.
    """
    fallback = str(error).strip() or type(error).__name__
    response = error.response
    if response is None:
        return fallback

    try:
        payload = response.json()
    except (ValueError, TypeError, AttributeError):
        return fallback

    if not isinstance(payload, dict):
        return fallback

    errors = payload.get("errors")
    if not isinstance(errors, dict) or not errors:
        return fallback

    parts: list[str] = []
    raw_messages = payload.get("errorMessages")
    if isinstance(raw_messages, list):
        parts.extend(str(msg).strip() for msg in raw_messages if str(msg).strip())

    for field, message in errors.items():
        field_str = str(field).strip()
        msg_str = str(message).strip()
        if field_str and msg_str:
            parts.append(f"{field_str}: {msg_str}")
        elif msg_str:
            parts.append(msg_str)
        elif field_str:
            parts.append(field_str)

    return "; ".join(parts) if parts else fallback


def _format_exception_detail(exc: Exception) -> str:
    """Format an exception for MCP tool errors, enriching wrapped HTTPErrors."""
    if isinstance(exc, HTTPError):
        return format_http_error(exc)

    detail = str(exc).strip() or type(exc).__name__
    cause = exc.__cause__
    if isinstance(cause, HTTPError):
        cause_raw = str(cause).strip()
        cause_formatted = format_http_error(cause)
        if cause_formatted != (cause_raw or type(cause).__name__):
            if cause_raw and cause_raw in detail and cause_formatted not in detail:
                detail = detail.replace(cause_raw, cause_formatted, 1)
            elif cause_formatted not in detail:
                detail = f"{detail} ({cause_formatted})"
    return detail


def handle_tool_errors(func: F) -> F:
    """
    Convert tool handler exceptions to ToolError with details preserved.

    Raising ToolError from inside the tool preserves actionable Atlassian API
    errors for MCP clients even when the FastMCP server masks non-ToolError
    exceptions.
    """
    tool_name = func.__name__

    @wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await func(*args, **kwargs)
        except ToolError:
            raise
        except Exception as e:
            detail = redact_url_userinfo(_format_exception_detail(e))
            logger.error(f"Error in tool '{tool_name}': {detail}", exc_info=True)
            message = f"Error calling tool '{tool_name}': {detail}"
            raise ToolError(message) from e

    return wrapper  # type: ignore


def check_write_access(func: F) -> F:
    """
    Decorator for FastMCP tools to check if the application is in read-only mode.
    If in read-only mode, it raises a ToolError.
    Also catches unhandled exceptions and re-raises them as ToolError with
    descriptive error messages.
    Assumes the decorated function is async and has `ctx: Context` as its
    first argument.
    """
    tool_name = func.__name__

    @handle_tool_errors
    @wraps(func)
    async def wrapper(ctx: Context, *args: Any, **kwargs: Any) -> Any:
        lifespan_ctx_dict = ctx.request_context.lifespan_context
        app_lifespan_ctx = (
            lifespan_ctx_dict.get("app_lifespan_context")
            if isinstance(lifespan_ctx_dict, dict)
            else None
        )  # type: ignore

        if app_lifespan_ctx is not None and app_lifespan_ctx.read_only:
            action_description = tool_name.replace(
                "_", " "
            )  # e.g., "create_issue" -> "create issue"
            logger.warning(f"Attempted to call tool '{tool_name}' in read-only mode.")
            message = f"Cannot {action_description} in read-only mode."
            raise ValueError(message)

        return await func(ctx, *args, **kwargs)

    return wrapper  # type: ignore


def handle_auth_errors(
    service_name: str = "Atlassian API",
) -> Callable:
    """Decorator to handle 401/403 HTTPError as auth errors.

    Only catches HTTPError with 401/403 status codes and raises
    MCPAtlassianAuthenticationError. All other exceptions pass
    through unmodified.

    Args:
        service_name: Name of the service for error messages.
    """

    def decorator(func: Callable) -> Callable:
        @wraps(func)
        def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                return func(self, *args, **kwargs)
            except HTTPError as http_err:
                if http_err.response is not None and http_err.response.status_code in [
                    401,
                    403,
                ]:
                    error_msg = (
                        f"Authentication failed for "
                        f"{service_name} "
                        f"({http_err.response.status_code}). "
                        "Token may be expired or invalid. "
                        "Please verify credentials."
                    )
                    logger.error(error_msg)
                    raise MCPAtlassianAuthenticationError(error_msg) from http_err
                raise  # re-raise non-auth HTTPError

        return wrapper

    return decorator


def handle_atlassian_api_errors(service_name: str = "Atlassian API") -> Callable:
    """
    Decorator to handle common Atlassian API exceptions (Jira, Confluence, etc.).

    Args:
        service_name: Name of the service for error logging (e.g., "Jira API").
    """

    def decorator(func: Callable) -> Callable:
        @wraps(func)
        def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                return func(self, *args, **kwargs)
            except HTTPError as http_err:
                if http_err.response is not None and http_err.response.status_code in [
                    401,
                    403,
                ]:
                    error_msg = (
                        f"Authentication failed for {service_name} "
                        f"({http_err.response.status_code}). "
                        "Token may be expired or invalid. Please verify credentials."
                    )
                    logger.error(error_msg)
                    raise MCPAtlassianAuthenticationError(error_msg) from http_err
                else:
                    operation_name = getattr(func, "__name__", "API operation")
                    detail = format_http_error(http_err)
                    logger.error(
                        f"HTTP error during {operation_name}: {detail}",
                        exc_info=False,
                    )
                    if detail != (str(http_err).strip() or type(http_err).__name__):
                        raise HTTPError(
                            detail,
                            request=http_err.request,
                            response=http_err.response,
                        ) from http_err
                    raise http_err
            except KeyError as e:
                operation_name = getattr(func, "__name__", "API operation")
                logger.error(f"Missing key in {operation_name} results: {str(e)}")
                message = (
                    f"{operation_name} returned an unexpected response from "
                    f"{service_name}: missing key {e}"
                )
                raise ValueError(message) from e
            except ResponseTooLargeError as e:
                operation_name = getattr(func, "__name__", "API operation")
                logger.error(f"Response too large in {operation_name}: {str(e)}")
                message = (
                    f"{service_name} response to {operation_name} is too large: {e}"
                )
                raise ValueError(message) from e
            except requests.RequestException as e:
                operation_name = getattr(func, "__name__", "API operation")
                logger.error(f"Network error during {operation_name}: {str(e)}")
                message = f"Network error during {operation_name}: {e}"
                raise ValueError(message) from e
            except (ValueError, TypeError) as e:
                operation_name = getattr(func, "__name__", "API operation")
                logger.error(f"Error processing {operation_name} results: {str(e)}")
                message = f"Error processing {operation_name} results: {e}"
                raise ValueError(message) from e
            except Exception as e:  # noqa: BLE001 - Intentional fallback with logging
                operation_name = getattr(func, "__name__", "API operation")
                logger.error(f"Unexpected error during {operation_name}: {str(e)}")
                logger.debug(
                    f"Full exception details for {operation_name}:", exc_info=True
                )
                message = f"Unexpected error during {operation_name}: {e}"
                raise RuntimeError(message) from e

        return wrapper

    return decorator
