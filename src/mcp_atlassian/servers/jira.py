"""Jira FastMCP server instance and tool definitions."""

import base64
import binascii
import json
import logging
from typing import Annotated, Any, Literal

from fastmcp import Context
from mcp.types import BlobResourceContents, EmbeddedResource, ImageContent, TextContent
from pydantic import AliasChoices, Field
from requests.exceptions import HTTPError

from mcp_atlassian.exceptions import MCPAtlassianAuthenticationError
from mcp_atlassian.jira.constants import (
    DEFAULT_READ_JIRA_FIELDS,
    markup_translation_disabled,
)
from mcp_atlassian.jira.forms_common import convert_datetime_to_timestamp
from mcp_atlassian.models.jira import JiraAttachment
from mcp_atlassian.models.jira.common import JiraUser
from mcp_atlassian.servers.async_utils import run_fetcher_call
from mcp_atlassian.servers.dependencies import get_jira_fetcher
from mcp_atlassian.servers.error_handling import ErrorPreservingFastMCP
from mcp_atlassian.servers.helpers import resolve_transition
from mcp_atlassian.servers.scope_guard import JIRA_SCOPE_POLICY, ToolScopeGuard
from mcp_atlassian.utils.decorators import check_write_access
from mcp_atlassian.utils.env import get_regex_env
from mcp_atlassian.utils.media import (
    ATTACHMENT_MAX_BYTES,
    AttachmentBudget,
    decode_text_attachment,
    fetch_and_encode_attachment,
    is_image_attachment,
)
from mcp_atlassian.utils.truncation import is_truncated

logger = logging.getLogger(__name__)


# Regex patterns for Jira key validation.
# Per Atlassian docs, Cloud project keys are 2-10 chars. Server/Data Center
# allows longer keys (configurable). We accept any length to support both.
# Underscores are also allowed to support non-standard project key formats.
# Server/Data Center may use hyphens between numeric suffix segments
# (e.g., B7-214-68901), but every segment must contain digits.
# A Server/Data Center instance with a custom `jira.projectkey.pattern` can use
# keys the defaults reject (leading digit, single character, lowercase). Such a
# deployment overrides these with JIRA_ISSUE_KEY_PATTERN /
# JIRA_PROJECT_KEY_PATTERN; both are read once at import time, so they must be
# set in the environment (or .env) before the server starts.
ISSUE_KEY_PATTERN = get_regex_env(
    "JIRA_ISSUE_KEY_PATTERN", r"^[A-Z][A-Z0-9_]+-\d+(?:-\d+)*$"
)
PROJECT_KEY_PATTERN = get_regex_env("JIRA_PROJECT_KEY_PATTERN", r"^[A-Z][A-Z0-9_]+$")
# Sub-object IDs are placed in REST paths after the parent the scope guard
# checked, so each must stay one segment of the expected shape.
NUMERIC_ID_PATTERN = r"^\d+$"
FIELD_ID_PATTERN = r"^[A-Za-z0-9_]+$"


async def _scope_fetcher(ctx: Context) -> Any:
    # Looked up at call time so the guard uses the same dependency as the tools.
    return await get_jira_fetcher(ctx)


# With DISABLE_JIRA_MARKUP_TRANSLATION set, text is written to Jira exactly as
# supplied, so on Server/DC the format Jira actually stores is wiki markup, not
# Markdown. The schemas have to say so: the model writes whatever the description
# asks for, and describing these fields as Markdown made it send Markdown that
# was then stored as literal text (#1594). Read once at import time, like the key
# patterns above, so it must be set in the environment (or .env) before start.
_MARKUP_TRANSLATION_DISABLED = markup_translation_disabled()


def _body_format(markdown: str, subject: str, *, brief: bool = False) -> str:
    """Describe the markup format expected for a field written into Jira.

    Args:
        markdown: The existing description, returned unchanged while markup
            translation is on, so the default tool schemas do not shift.
        subject: How the field is named when describing the wiki case,
            e.g. "Comment text".
        brief: Use the shorter pass-through wording, for fields where the
            longer Cloud/ADF note would not earn its space.

    Returns:
        The description for the current translation setting.
    """
    if not _MARKUP_TRANSLATION_DISABLED:
        return markdown
    if brief:
        return (
            f"{subject}. Server/DC: Jira wiki markup, passed through. Cloud: Markdown."
        )
    return (
        f"{subject}. Server/DC: Jira wiki markup, passed through with no "
        "conversion. Cloud: Markdown (converted to ADF)."
    )


# The worked example has to match the format the description just asked for, or
# the model copies the wrong markup into the field. With translation disabled,
# Server/DC stores wiki markup verbatim but Cloud still converts Markdown to ADF,
# so each deployment type gets its own example.
_MARKDOWN_FIELDS_EXAMPLE = (
    '\'{"assignee": "user@example.com", "summary": "New Summary", '
    '"description": "## Updated\\nMarkdown text"}\''
)
_ADF_FIELDS_EXAMPLE = (
    'Cloud ADF example: \'{"description": {"type": "doc", "version": 1, '
    '"content": [{"type": "paragraph", "content": '
    '[{"type": "text", "text": "Exact ADF"}]}]}}\''
)
_UPDATE_FIELDS_EXAMPLE = (
    (
        "Example (Server/DC): "
        '\'{"assignee": "user@example.com", "summary": "New Summary", '
        '"description": "h2. Updated\\nWiki text"}\'. '
        "Example (Cloud): " + _MARKDOWN_FIELDS_EXAMPLE + ". " + _ADF_FIELDS_EXAMPLE
    )
    if _MARKUP_TRANSLATION_DISABLED
    else "Example: " + _MARKDOWN_FIELDS_EXAMPLE + ". " + _ADF_FIELDS_EXAMPLE
)

jira_mcp = ErrorPreservingFastMCP(
    name="Jira MCP Service",
    instructions="Provides tools for interacting with Atlassian Jira.",
    tool_guard=ToolScopeGuard(JIRA_SCOPE_POLICY, _scope_fetcher),
)

_GET_ISSUE_INCLUDE_SECTIONS = frozenset(
    {
        "remote_links",
        "transitions",
        "watchers",
        "changelog",
        "comments",
        "worklogs",
        "epic_summary",
    }
)
_GET_ISSUE_INCLUDE_OUTPUT_KEYS: dict[str, str] = {
    "remote_links": "remote_links",
    "transitions": "transitions",
    "watchers": "watchers",
    "changelog": "changelogs",
    "comments": "comments",
    "worklogs": "worklogs",
    "epic_summary": "epic_summary",
}
_GET_ISSUE_INCLUDE_ALIASES = {
    "comment": "comments",
    "worklog": "worklogs",
}


def _parse_get_issue_include(include: str | None) -> set[str]:
    """Parse jira_get_issue include sections."""
    if not include:
        return set()

    sections: set[str] = set()
    for raw_section in include.split(","):
        section = raw_section.strip().lower()
        if not section:
            continue
        if section == "all":
            sections.update(_GET_ISSUE_INCLUDE_SECTIONS)
            continue

        section = _GET_ISSUE_INCLUDE_ALIASES.get(section, section)
        if section in _GET_ISSUE_INCLUDE_SECTIONS:
            sections.add(section)
        else:
            logger.warning(
                "Ignoring unsupported jira_get_issue include section: %s",
                raw_section.strip(),
            )
    return sections


def _merge_expand(expand: str | None, additions: list[str]) -> str | None:
    """Merge Jira expand values while preserving order."""
    if not additions:
        return expand

    merged: list[str] = []
    seen: set[str] = set()
    if expand:
        for raw_section in expand.split(","):
            section = raw_section.strip()
            if section and section not in seen:
                merged.append(section)
                seen.add(section)

    for section in additions:
        if section not in seen:
            merged.append(section)
            seen.add(section)

    return ",".join(merged) if merged else None


def _parse_visibility(
    visibility: str | None,
    field_name: str = "visibility",
) -> dict[str, str] | None:
    """Parse a visibility JSON string into a dict.

    Args:
        visibility: JSON string like '{"type":"group","value":"jira-users"}', or None.
        field_name: Parameter name for error messages.

    Returns:
        Parsed dict or None.

    Raises:
        ValueError: If the input is not valid JSON or not a dict.
    """
    if visibility is None or not visibility.strip():
        return None
    try:
        parsed = json.loads(visibility)
        if parsed is None:
            return None
        if not isinstance(parsed, dict):
            raise ValueError(
                f"{field_name} must be a valid JSON object, e.g. "
                '{"type":"group","value":"jira-users"}'
            )
        return parsed
    except json.JSONDecodeError as e:
        raise ValueError(
            f"{field_name} must be a valid JSON object, e.g. "
            f'{{"type":"group","value":"jira-users"}}; got error: {e}'
        ) from e


def _merge_named_create_fields(
    params: dict[str, Any],
    components: list[str] | None,
    extra_fields: dict[str, Any],
) -> list[str | dict[str, Any]] | None:
    """Take create_issue's named parameters out of additional_fields.

    The tool passes these parameters by name and spreads additional_fields
    after them, so a repeated key raised ``TypeError: got multiple values for
    keyword argument``. An unset parameter takes the value from
    additional_fields, an equal value is dropped, and a different value is
    rejected. Components from both places are combined.

    Args:
        params: Named parameters other than components. Updated in place.
        components: Component names from the components parameter.
        extra_fields: Parsed additional_fields. Updated in place.

    Returns:
        The components to pass to create_issue, or None if there are none.

    Raises:
        ValueError: If a parameter and additional_fields disagree, or if
            additional_fields has components that are not a list or string.
    """
    for name, current in params.items():
        if name not in extra_fields:
            continue
        value = extra_fields.pop(name)
        if current is None or current == "":
            params[name] = value
        elif value != current:
            raise ValueError(
                f"'{name}' is set both as a parameter and in additional_fields "
                "with different values. Set it in one place."
            )

    if "components" not in extra_fields:
        return list(components) if components else None
    extra_components = extra_fields.pop("components")
    if isinstance(extra_components, str):
        extra_components = [
            comp.strip() for comp in extra_components.split(",") if comp.strip()
        ]
    if not isinstance(extra_components, list):
        raise ValueError(
            "components in additional_fields must be a list or a "
            "comma-separated string."
        )
    merged: list[str | dict[str, Any]] = [*(components or []), *extra_components]
    return merged or None


# Parameter names of JiraFetcher.update_issue, which receives the update
# fields as **kwargs; a field with one of these names cannot be passed on.
_RESERVED_ISSUE_UPDATE_KEYS = frozenset(
    {"self", "issue_key", "fields", "return_fields", "replace_description_media"}
)


def _parse_additional_fields(
    additional_fields: dict[str, Any] | str | None,
    param_name: str = "additional_fields",
) -> dict[str, Any]:
    """Parse additional_fields from dict or JSON string.

    Args:
        additional_fields: Dict, JSON string, or None.
        param_name: Argument name used in error messages.

    Returns:
        Parsed dict of additional fields.

    Raises:
        ValueError: If the input is not valid JSON or not a dict.
    """
    if additional_fields is None:
        return {}
    if isinstance(additional_fields, dict):
        return additional_fields
    if isinstance(additional_fields, str):
        if not additional_fields.strip():
            return {}
        try:
            parsed = json.loads(additional_fields)
            if not isinstance(parsed, dict):
                raise ValueError(f"{param_name} is not a JSON object (dict).")
            return parsed
        except json.JSONDecodeError as e:
            raise ValueError(f"{param_name} is not valid JSON: {e}") from e
    raise ValueError(f"{param_name} must be a dictionary or JSON string.")


def _parse_request_field_values(
    request_field_values: dict[str, Any] | str,
) -> dict[str, Any]:
    """Parse request_field_values from dict or JSON string."""
    if isinstance(request_field_values, str) and not request_field_values.strip():
        raise ValueError(
            "request_field_values is not valid JSON: value must not be blank."
        )
    try:
        return _parse_additional_fields(request_field_values)
    except ValueError as e:
        msg = f"request_field_values is not valid JSON: {e}"
        raise ValueError(msg) from e


def _parse_request_participants(
    request_participants: str | list[str] | None,
) -> list[str] | None:
    """Parse request participants from a JSON array string or comma-separated list."""
    if request_participants is None:
        return None
    if isinstance(request_participants, list):
        return [
            str(value).strip() for value in request_participants if str(value).strip()
        ]
    if isinstance(request_participants, str):
        stripped = request_participants.strip()
        if not stripped:
            return None
        try:
            parsed = json.loads(stripped)
            if not isinstance(parsed, list):
                raise ValueError("request_participants JSON string must be an array.")
            return [str(value).strip() for value in parsed if str(value).strip()]
        except json.JSONDecodeError:
            return [value.strip() for value in stripped.split(",") if value.strip()]

    raise ValueError(
        "request_participants must be a JSON array string, a list of strings, or None."
    )


def _parse_attachments(
    attachments: str | list[dict[str, Any]] | None,
) -> list[dict[str, Any]] | None:
    """Parse customer request attachments from a JSON array string or list.

    Each attachment must be an object with ``filename``, ``mime_type`` and
    base64-encoded ``base64`` content.
    """
    if attachments is None:
        return None
    if isinstance(attachments, str):
        stripped = attachments.strip()
        if not stripped:
            return None
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as e:
            msg = f"attachments is not valid JSON: {e}"
            raise ValueError(msg) from e
    else:
        parsed = attachments

    if not isinstance(parsed, list):
        raise ValueError("attachments must be a JSON array of attachment objects.")
    if not all(isinstance(item, dict) for item in parsed):
        raise ValueError("attachments must be a JSON array of attachment objects.")
    return parsed


def _parse_base64_attachments(
    attachments_base64: str | None,
) -> list[dict[str, Any]]:
    """Parse and decode issue attachments supplied as base64 content.

    Each entry must be an object with a ``filename`` and base64-encoded
    ``content_base64``. Decoding happens here so the client layer only ever
    deals with raw bytes, never with the server's filesystem.

    Args:
        attachments_base64: JSON array string of attachment objects, or None

    Returns:
        A list of ``{"filename": str, "content": bytes}`` dicts, empty if
        nothing was supplied

    Raises:
        ValueError: If the JSON, an entry or a filename is invalid, or if the
            content is undecodable, empty, or over ``ATTACHMENT_MAX_BYTES``
    """
    stripped = (attachments_base64 or "").strip()
    if not stripped:
        return []

    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError as e:
        msg = f"attachments_base64 is not valid JSON: {e}"
        raise ValueError(msg) from e

    if not isinstance(parsed, list):
        raise ValueError(
            "attachments_base64 must be a JSON array of attachment objects."
        )

    decoded: list[dict[str, Any]] = []
    for index, item in enumerate(parsed):
        if not isinstance(item, dict):
            raise ValueError(
                f"attachments_base64[{index}] must be an object with "
                "'filename' and 'content_base64'."
            )

        filename = item.get("filename")
        if not filename or not isinstance(filename, str):
            raise ValueError(f"attachments_base64[{index}] requires a 'filename'.")

        content_base64 = item.get("content_base64")
        if not isinstance(content_base64, str):
            raise ValueError(
                f"attachments_base64[{index}] ({filename}) requires 'content_base64'."
            )

        try:
            content = base64.b64decode(content_base64, validate=True)
        except (binascii.Error, ValueError) as e:
            msg = (
                f"attachments_base64[{index}] ({filename}) has invalid "
                f"base64 content: {e}"
            )
            raise ValueError(msg) from e

        if not content:
            raise ValueError(f"attachments_base64[{index}] ({filename}) is empty.")
        if len(content) > ATTACHMENT_MAX_BYTES:
            raise ValueError(
                f"attachments_base64[{index}] ({filename}) exceeds the "
                f"{ATTACHMENT_MAX_BYTES // (1024 * 1024)} MiB inline limit."
            )

        decoded.append({"filename": filename, "content": content})

    return decoded


WORKLOGS_TRUNCATED_MESSAGE = (
    "Worklogs truncated at the worklog read limit; the issue has more worklogs."
)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_users"},
    annotations={"title": "Get User Profile", "readOnlyHint": True},
)
async def get_user_profile(
    ctx: Context,
    user_identifier: Annotated[
        str,
        Field(
            description="Identifier for the user (e.g., email address 'user@example.com', username 'johndoe', account ID 'accountid:...', or key for Server/DC)."
        ),
    ],
    expand: Annotated[
        str | None,
        Field(
            description=(
                "Optional comma-separated sections to include when "
                "user_identifier is 'me', e.g. 'groups' or "
                "'groups,applicationRoles'."
            ),
            default=None,
        ),
    ] = None,
) -> str:
    """
    Retrieve profile information for a Jira user.

    Use ``user_identifier="me"`` to return the account authenticated for the
    current request directly from Jira's ``/myself`` endpoint. This path does
    not require Browse Users permission.

    Args:
        ctx: The FastMCP context.
        user_identifier: User identifier (email, username, key, or account ID).
        expand: Optional sections to include for the ``me`` lookup.

    Returns:
        JSON string representing the Jira user profile object, or an error object if not found.

    Raises:
        ValueError: If the Jira client is not configured or available.
    """
    jira = await get_jira_fetcher(ctx)
    try:
        if user_identifier.lower() == "me":
            result = await run_fetcher_call(
                jira.get_current_user_profile, expand=expand
            )
        else:
            user: JiraUser = await run_fetcher_call(
                jira.get_user_profile_by_identifier, user_identifier
            )
            result = user.to_simplified_dict()
        response_data = {"success": True, "user": result}
    except Exception as e:
        error_message = ""
        log_level = logging.ERROR
        if isinstance(e, ValueError) and "not found" in str(e).lower():
            log_level = logging.WARNING
            error_message = str(e)
        elif isinstance(e, MCPAtlassianAuthenticationError):
            error_message = f"Authentication/Permission Error: {str(e)}"
        elif isinstance(e, OSError | HTTPError):
            error_message = f"Network or API Error: {str(e)}"
        else:
            error_message = (
                "An unexpected error occurred while fetching the user profile."
            )
            logger.exception(
                f"Unexpected error in get_user_profile for '{user_identifier}':"
            )
        error_result = {
            "success": False,
            "error": str(e),
            "user_identifier": user_identifier,
        }
        logger.log(
            log_level,
            f"get_user_profile failed for '{user_identifier}': {error_message}",
        )
        response_data = error_result
    return json.dumps(response_data, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_users"},
    annotations={"title": "Search Assignable Users", "readOnlyHint": True},
)
async def search_assignable_users(
    ctx: Context,
    query: Annotated[
        str,
        Field(
            description=(
                "Free-form text to search Jira users by: display name, "
                "username, or email substring (e.g. 'Smith', 'jane.doe', "
                "'doe@example.com'). Server-side match is case-insensitive "
                "and partial."
            ),
        ),
    ],
    project_key: Annotated[
        str | None,
        Field(
            description=(
                "Project key to scope the search to (e.g. 'DT'). "
                "Required if issue_key is not given."
            ),
            default=None,
        ),
    ] = None,
    issue_key: Annotated[
        str | None,
        Field(
            description=(
                "Issue key to scope the search to (e.g. 'DT-779'). "
                "Required if project_key is not given."
            ),
            default=None,
        ),
    ] = None,
    limit: Annotated[
        int,
        Field(
            description="Maximum number of users to return (default 20).",
            default=20,
            ge=1,
            le=1000,
        ),
    ] = 20,
) -> str:
    """Search Jira users assignable in a given project or issue.

    Use this when you have a display name / partial name / email fragment
    and need a concrete identifier (``name`` / ``key`` for Server/DC,
    ``accountId`` for Cloud) to feed into assignee, reporter, watcher, etc.

    Returns the full result set so the caller can disambiguate when several
    users match — ``get_user_profile`` only resolves one identifier and is
    not designed for human-name search.

    Exactly one of ``project_key`` or ``issue_key`` must be provided — the
    underlying API (``/user/assignable/search``) requires a project or issue
    context and works without the global "Browse Users" permission that bot
    accounts in locked-down DC instances often lack.

    Args:
        ctx: The FastMCP context.
        query: Display name / username / email substring.
        project_key: Project key (e.g. 'DT') to scope the search.
        issue_key: Issue key (e.g. 'DT-779') to scope the search.
        limit: Maximum number of users to return.

    Returns:
        JSON string: {"success": true, "count": N, "users": [...]} on success,
        or an error object on failure.
    """
    jira = await get_jira_fetcher(ctx)
    if bool(project_key) == bool(issue_key):
        return json.dumps(
            {
                "success": False,
                "error": "Exactly one of project_key or issue_key must be provided.",
                "query": query,
            },
            indent=2,
            ensure_ascii=False,
        )
    try:
        users = await run_fetcher_call(
            jira.search_assignable_users,
            query=query,
            project_key=project_key,
            issue_key=issue_key,
            limit=limit,
        )
        result_users = [u.to_simplified_dict() for u in users]
        response_data = {
            "success": True,
            "count": len(result_users),
            "users": result_users,
        }
    except Exception as e:
        error_message = ""
        log_level = logging.ERROR
        if isinstance(e, MCPAtlassianAuthenticationError):
            error_message = f"Authentication/Permission Error: {str(e)}"
        elif isinstance(e, OSError | HTTPError):
            error_message = f"Network or API Error: {str(e)}"
        else:
            error_message = "An unexpected error occurred while searching users."
            logger.exception(
                f"Unexpected error in search_assignable_users for {query!r}:"
            )
        logger.log(
            log_level, f"search_assignable_users failed for {query!r}: {error_message}"
        )
        response_data = {
            "success": False,
            "error": str(e),
            "query": query,
        }
    return json.dumps(response_data, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_watchers"},
    annotations={"title": "Get Issue Watchers", "readOnlyHint": True},
)
async def get_issue_watchers(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description="Jira issue key (e.g., 'PROJ-123')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
) -> str:
    """Get the list of watchers for a Jira issue.

    Args:
        ctx: The FastMCP context.
        issue_key: Jira issue key.

    Returns:
        JSON string with watcher count and list of watchers.

    Raises:
        ValueError: If the Jira client is not configured or available.
    """
    jira = await get_jira_fetcher(ctx)
    result = await run_fetcher_call(jira.get_issue_watchers, issue_key)
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_watchers"},
    annotations={
        "title": "Add Issue Watcher",
        "destructiveHint": False,
    },
)
@check_write_access
async def add_watcher(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description="Jira issue key (e.g., 'PROJ-123')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
    user_identifier: Annotated[
        str,
        Field(
            description=(
                "User to add as watcher. For Jira Cloud, use the"
                " account ID. For Jira Server/DC, use the username."
            ),
        ),
    ],
) -> str:
    """Add a user as a watcher to a Jira issue.

    Args:
        ctx: The FastMCP context.
        issue_key: Jira issue key.
        user_identifier: Account ID (Cloud) or username (Server/DC).

    Returns:
        JSON string with success confirmation.

    Raises:
        ValueError: If the Jira client is not configured or available.
    """
    jira = await get_jira_fetcher(ctx)
    result = await run_fetcher_call(jira.add_watcher, issue_key, user_identifier)
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_watchers"},
    annotations={
        "title": "Remove Issue Watcher",
        "destructiveHint": True,
    },
)
@check_write_access
async def remove_watcher(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description="Jira issue key (e.g., 'PROJ-123')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
    username: Annotated[
        str | None,
        Field(
            description=("Username to remove (for Jira Server/DC)."),
            default=None,
        ),
    ] = None,
    account_id: Annotated[
        str | None,
        Field(
            description=("Account ID to remove (for Jira Cloud)."),
            default=None,
        ),
    ] = None,
) -> str:
    """Remove a user from watching a Jira issue.

    Args:
        ctx: The FastMCP context.
        issue_key: Jira issue key.
        username: Username to remove (Server/DC).
        account_id: Account ID to remove (Cloud).

    Returns:
        JSON string with success confirmation.

    Raises:
        ValueError: If the Jira client is not configured or available.
    """
    jira = await get_jira_fetcher(ctx)
    result = await run_fetcher_call(
        jira.remove_watcher, issue_key, username=username, account_id=account_id
    )
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_issues"},
    annotations={"title": "Get Issue", "readOnlyHint": True},
)
async def get_issue(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description="Jira issue key (e.g., 'PROJ-123', 'ACV2-642')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
    fields: Annotated[
        str,
        Field(
            description=(
                "(Optional) Comma-separated list of fields to return (e.g., 'summary,status,customfield_10010'). "
                "You may also provide a single field as a string (e.g., 'duedate'). "
                "Use '*all' for all fields (including custom fields), or omit for essential fields only."
            ),
            default=",".join(sorted(DEFAULT_READ_JIRA_FIELDS)),
        ),
    ] = ",".join(sorted(DEFAULT_READ_JIRA_FIELDS)),
    expand: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Fields to expand. Examples: 'renderedFields' (for rendered content), "
                "'transitions' (for available status transitions), 'changelog' (for history)"
            ),
            default=None,
        ),
    ] = None,
    comment_limit: Annotated[
        int,
        Field(
            description="Maximum number of comments to include (0 or null for no comments)",
            default=10,
            ge=0,
            le=100,
        ),
    ] = 10,
    properties: Annotated[
        str | None,
        Field(
            description="(Optional) A comma-separated list of issue properties to return",
            default=None,
        ),
    ] = None,
    update_history: Annotated[
        bool,
        Field(
            description=(
                "Whether to update the issue view history for the requesting user"
            ),
            default=True,
        ),
    ] = True,
    include: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Comma-separated sections to inline "
                "in the response, avoiding extra tool calls. "
                "Supported: all, remote_links, transitions, "
                "watchers, changelog, comments, worklogs, epic_summary. "
                "'epic_summary' only applies when the issue is an Epic: "
                "it adds child-issue aggregations (counts by status, "
                "assignee, and type, plus a completion percentage). By "
                "default the summary is aggregate-only; set "
                "'epic_summary_children=true' to also inline a compact "
                "child list. "
                "Note: transitions inlined via include are "
                "lightweight (no required_fields). Use "
                "jira_get_transitions with expand_fields=true "
                "for full field metadata."
            ),
            default=None,
        ),
    ] = None,
    epic_summary_children: Annotated[
        bool,
        Field(
            description=(
                "When true and 'epic_summary' is included on an Epic, also "
                "inline a compact list of child issues (key, status, "
                "assignee) alongside the aggregates. Ignored unless "
                "'epic_summary' is requested and the issue is an Epic."
            ),
            default=False,
        ),
    ] = False,
    max_epic_children: Annotated[
        int,
        Field(
            description=(
                "Maximum number of child issues to aggregate for "
                "'epic_summary' (1-500). If the cap is reached the summary "
                "sets 'truncated': true."
            ),
            default=100,
            ge=1,
            le=500,
        ),
    ] = 100,
    use_display_names: Annotated[
        bool,
        Field(
            description=(
                "When true, custom field keys in the output use human-readable "
                "display names (e.g. 'Story Points') instead of opaque IDs "
                "(e.g. 'customfield_10243'). The 'names' expansion is added "
                "automatically. Standard fields are unaffected."
            ),
            default=False,
        ),
    ] = False,
    description_format: Annotated[
        Literal["text", "adf"],
        Field(
            description=(
                "(Optional, Jira Cloud) How to return the issue description. "
                "'text' (default) is the usual plain/Markdown-ish text. "
                "'adf' returns the native Atlassian Document Format object "
                "for exact round-trips with jira_update_issue. "
                "ADF is Cloud-only; Server/Data Center must use 'text'."
            ),
            default="text",
        ),
    ] = "text",
) -> str:
    """Get details of a specific Jira issue.

    Includes Epic links and relationship information. Use the
    ``include`` parameter to inline enrichments (remote_links,
    transitions, watchers, changelog, comments, worklogs, epic_summary)
    so that separate tool calls are not needed. The ``epic_summary``
    section only applies when the issue is an Epic and adds child-issue
    aggregations (counts by status, assignee, and type, plus a
    completion percentage); it is aggregate-only unless
    ``epic_summary_children`` is set.

    Args:
        ctx: The FastMCP context.
        issue_key: Jira issue key.
        fields: Comma-separated fields to return.
        expand: Optional fields to expand.
        comment_limit: Maximum number of comments.
        properties: Issue properties to return.
        update_history: Whether to update issue view history.
        include: Comma-separated enrichment sections to inline.
        epic_summary_children: Inline a compact child list with
            ``epic_summary`` (aggregate-only by default).
        max_epic_children: Cap on children aggregated for ``epic_summary``.
        use_display_names: Opt into human-readable custom field keys.
        description_format: ``text`` (default) or Cloud ``adf`` for
            native document round-trips.

    Returns:
        JSON string representing the Jira issue object.

    Raises:
        ValueError: If the Jira client is not configured, or if
            ``description_format='adf'`` is used on Server/Data Center.
    """
    jira = await get_jira_fetcher(ctx)
    fields_list: str | list[str] | None = fields
    if fields and fields != "*all":
        fields_list = [f.strip() for f in fields.split(",") if f.strip()]

    include_sections = _parse_get_issue_include(include)
    if "comments" in include_sections and fields_list != "*all":
        if not isinstance(fields_list, list):
            fields_list = []
        if "comment" not in fields_list:
            fields_list.append("comment")

    expand_additions = []
    if "changelog" in include_sections:
        expand_additions.append("changelog")
    if use_display_names:
        expand_additions.append("names")
    expand = _merge_expand(expand, expand_additions)

    # Fetch the issue (with augmented expand) without blocking the event loop.
    issue = await run_fetcher_call(
        jira.get_issue,
        issue_key=issue_key,
        fields=fields_list,
        expand=expand,
        comment_limit=comment_limit,
        properties=properties.split(",") if properties else None,
        update_history=update_history,
    )
    if use_display_names:
        include_output_keys = {
            _GET_ISSUE_INCLUDE_OUTPUT_KEYS[s]
            for s in include_sections
            if s in _GET_ISSUE_INCLUDE_OUTPUT_KEYS
        }
        result = issue.to_display_name_dict(extra_reserved_keys=include_output_keys)
    else:
        result = issue.to_simplified_dict()

    if description_format == "adf":
        if not getattr(jira.config, "is_cloud", False):
            msg = (
                "description_format='adf' is only supported on Jira Cloud. "
                "Use the default 'text' format on Server/Data Center."
            )
            raise ValueError(msg)
        # Prefer ADF captured from the primary get_issue payload (API v3).
        # The atlassian client defaults to API v2, which returns description as
        # a string — then description_adf is None even when a document exists.
        # Fall back to an explicit REST API v3 read in that case.
        description_adf = issue.description_adf
        if description_adf is None:
            description_adf = await run_fetcher_call(
                jira.get_issue_description_adf, issue_key
            )
        if description_adf is not None:
            result["description"] = description_adf
        else:
            # Empty / missing description: match text mode (omit the key).
            result.pop("description", None)

    if "comments" in include_sections:
        result.setdefault("comments", [])
    if "changelog" in include_sections:
        result.setdefault("changelogs", [])

    # Enrichments that require separate API calls
    if "remote_links" in include_sections:
        try:
            result["remote_links"] = await run_fetcher_call(
                jira.get_remote_issue_links, issue_key
            )
        except Exception:  # noqa: BLE001
            result["remote_links"] = []

    if "transitions" in include_sections:
        try:
            result["transitions"] = await run_fetcher_call(
                jira.get_available_transitions, issue_key
            )
        except Exception:  # noqa: BLE001
            result["transitions"] = []

    if "watchers" in include_sections:
        try:
            result["watchers"] = await run_fetcher_call(
                jira.get_issue_watchers, issue_key
            )
        except Exception:  # noqa: BLE001
            result["watchers"] = {}

    if "worklogs" in include_sections:
        try:
            result["worklogs"] = await run_fetcher_call(jira.get_worklogs, issue_key)
        except Exception:  # noqa: BLE001
            result["worklogs"] = []
        if is_truncated(result["worklogs"]):
            result["truncated"] = True
            result["hint"] = WORKLOGS_TRUNCATED_MESSAGE

    if "epic_summary" in include_sections:
        # Gate on the already-fetched issue type: a non-Epic makes ZERO
        # child calls and is reported as not-applicable rather than
        # silently dropping the requested section.
        issue_type_name = issue.issue_type.name if issue.issue_type else ""
        if not await run_fetcher_call(jira._is_epic_issue_type, issue_type_name):
            result["epic_summary"] = {
                "applicable": False,
                "reason": "not_epic",
            }
        else:
            summary = await run_fetcher_call(
                jira.get_epic_summary,
                epic_key=issue_key,
                max_children=max_epic_children,
                include_children=epic_summary_children,
            )
            summary["applicable"] = True
            result["epic_summary"] = summary

    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_issues"},
    annotations={"title": "Search Issues", "readOnlyHint": True},
)
async def search(
    ctx: Context,
    jql: Annotated[
        str,
        Field(
            description=(
                "JQL query string (Jira Query Language). Examples:\n"
                '- Find Epics: "issuetype = Epic AND project = PROJ"\n'
                '- Find issues in Epic: "parent = PROJ-123"\n'
                "- Find by status: \"status = 'In Progress' AND project = PROJ\"\n"
                '- Find by assignee: "assignee = currentUser()"\n'
                '- Find recently updated: "updated >= -7d AND project = PROJ"\n'
                '- Find by label: "labels = frontend AND project = PROJ"\n'
                '- Find by priority: "priority = High AND project = PROJ"'
            )
        ),
    ],
    fields: Annotated[
        str,
        Field(
            description=(
                "(Optional) Comma-separated fields to return in the results. "
                "Use '*all' for all fields, or specify individual fields like 'summary,status,assignee,priority'"
            ),
            default=",".join(sorted(DEFAULT_READ_JIRA_FIELDS)),
        ),
    ] = ",".join(sorted(DEFAULT_READ_JIRA_FIELDS)),
    limit: Annotated[
        int,
        Field(description="Maximum number of results (1-50)", default=10, ge=1),
    ] = 10,
    start_at: Annotated[
        int,
        Field(description="Starting index for pagination (0-based)", default=0, ge=0),
    ] = 0,
    projects_filter: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Comma-separated list of project keys to filter results by. "
                "Overrides the environment variable JIRA_PROJECTS_FILTER if provided."
            ),
            default=None,
        ),
    ] = None,
    expand: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) fields to expand. Examples: 'renderedFields', 'transitions', 'changelog'"
            ),
            default=None,
        ),
    ] = None,
    page_token: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Pagination token from a previous search result. "
                "Cloud only — Server/DC uses start_at for pagination."
            ),
            default=None,
        ),
    ] = None,
    use_display_names: Annotated[
        bool,
        Field(
            description=(
                "When true, custom field keys in the output use human-readable "
                "display names (e.g. 'Story Points') instead of opaque IDs "
                "(e.g. 'customfield_10243'). The 'names' expansion is added "
                "automatically. Standard fields are unaffected."
            ),
            default=False,
        ),
    ] = False,
) -> str:
    """Search Jira issues using JQL (Jira Query Language).

    Args:
        ctx: The FastMCP context.
        jql: JQL query string.
        fields: Comma-separated fields to return.
        limit: Maximum number of results.
        start_at: Starting index for pagination.
        projects_filter: Comma-separated list of project keys to filter by.
        expand: Optional fields to expand.
        page_token: Pagination token from a previous search result (Cloud only).
        use_display_names: Opt into human-readable custom field keys.

    Returns:
        JSON string representing the search results including pagination info.
    """
    jira = await get_jira_fetcher(ctx)
    fields_list: str | list[str] | None = fields
    if fields and fields != "*all":
        fields_list = [f.strip() for f in fields.split(",")]

    if use_display_names:
        expand = _merge_expand(expand, ["names"])

    search_result = await run_fetcher_call(
        jira.search_issues,
        jql=jql,
        fields=fields_list,
        limit=limit,
        start=start_at,
        expand=expand,
        projects_filter=projects_filter,
        page_token=page_token,
    )
    if use_display_names:
        result = search_result.to_display_name_dict()
    else:
        result = search_result.to_simplified_dict()
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_fields"},
    annotations={"title": "Search Fields", "readOnlyHint": True},
)
async def search_fields(
    ctx: Context,
    keyword: Annotated[
        str,
        Field(
            description="Keyword for fuzzy search. If left empty, lists the first 'limit' available fields in their default order.",
            default="",
        ),
    ] = "",
    limit: Annotated[
        int, Field(description="Maximum number of results", default=10, ge=1)
    ] = 10,
    refresh: Annotated[
        bool,
        Field(description="Whether to force refresh the field list", default=False),
    ] = False,
) -> str:
    """Search Jira fields by keyword with fuzzy match.

    Args:
        ctx: The FastMCP context.
        keyword: Keyword for fuzzy search.
        limit: Maximum number of results.
        refresh: Whether to force refresh the field list.

    Returns:
        JSON string representing a list of matching field definitions.
    """
    jira = await get_jira_fetcher(ctx)
    result = await run_fetcher_call(
        jira.search_fields, keyword, limit=limit, refresh=refresh
    )
    return json.dumps(result, indent=2, ensure_ascii=False)


def _matches_contains(option: dict[str, Any], needle: str) -> bool:
    """Check if option value contains needle (case-insensitive).

    Checks both the parent option value and any child option values
    (for cascading select fields).

    Args:
        option: Simplified option dict with 'value' and optional
            'child_options' keys.
        needle: Substring to search for (case-insensitive).

    Returns:
        True if the needle is found in the option or its children.
    """
    lower_needle = needle.lower()
    value = option.get("value", "")
    if isinstance(value, str) and lower_needle in value.lower():
        return True
    # Check children for cascading selects
    for child in option.get("child_options", []):
        child_value = child.get("value", "")
        if isinstance(child_value, str) and lower_needle in child_value.lower():
            return True
    return False


def _apply_option_filters(
    options: list[dict[str, Any]],
    contains: str | None,
    return_limit: int | None,
) -> list[dict[str, Any]]:
    """Apply contains filter and limit to option list.

    Args:
        options: List of simplified option dicts.
        contains: Case-insensitive substring filter (or None to skip).
        return_limit: Maximum number of results (or None for no limit).

    Returns:
        Filtered and/or limited list of option dicts.
    """
    result = options
    if contains:
        result = [opt for opt in result if _matches_contains(opt, contains)]
    if return_limit is not None:
        result = result[:return_limit]
    return result


def _to_values_only_payload(options: list[dict[str, Any]]) -> list[Any]:
    """Extract values only from options, preserving cascading structure.

    For simple options: returns ``["value1", "value2"]``
    For cascading: returns
    ``[{"value": "parent", "children": ["child1", "child2"]}]``

    Args:
        options: List of simplified option dicts.

    Returns:
        Compact list of values or value/children structures.
    """
    result: list[Any] = []
    for opt in options:
        value = opt.get("value", "")
        children = opt.get("child_options", [])
        if children:
            result.append(
                {
                    "value": value,
                    "children": [c.get("value", "") for c in children],
                }
            )
        else:
            result.append(value)
    return result


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_fields"},
    annotations={"title": "Get Field Options", "readOnlyHint": True},
)
async def get_field_options(
    ctx: Context,
    field_id: Annotated[
        str,
        Field(
            description="Custom field ID (e.g., 'customfield_10001'). "
            "Use jira_search_fields to find field IDs.",
            pattern=FIELD_ID_PATTERN,
        ),
    ],
    context_id: Annotated[
        str | None,
        Field(
            description="Field context ID (Cloud only). "
            "If omitted, auto-resolves to the global context.",
            default=None,
            pattern=NUMERIC_ID_PATTERN,
        ),
    ] = None,
    project_key: Annotated[
        str | None,
        Field(
            description="Project key (required for Server/DC). Example: 'PROJ'",
            default=None,
        ),
    ] = None,
    issue_type: Annotated[
        str | None,
        Field(
            description="Issue type name (required for Server/DC). Example: 'Bug'",
            default=None,
        ),
    ] = None,
    contains: Annotated[
        str | None,
        Field(
            description="Case-insensitive substring filter on option "
            "values. Also matches child values in cascading selects.",
            default=None,
        ),
    ] = None,
    return_limit: Annotated[
        int | None,
        Field(
            description="Maximum number of results to return "
            "(applied after filtering).",
            default=None,
            ge=1,
        ),
    ] = None,
    values_only: Annotated[
        bool,
        Field(
            description="If true, return only value strings in a "
            "compact JSON format instead of full option objects.",
            default=False,
        ),
    ] = False,
) -> str:
    """Get allowed option values for a custom field.

    Returns the list of valid options for select, multi-select, radio,
    checkbox, and cascading select custom fields.

    Cloud: Uses the Field Context Option API. If context_id is not provided,
    automatically resolves to the global context.

    Server/DC: Uses createmeta to get allowedValues. Requires project_key
    and issue_type parameters.

    Args:
        ctx: The FastMCP context.
        field_id: The custom field ID.
        context_id: Field context ID (Cloud only, auto-resolved if omitted).
        project_key: Project key (required for Server/DC).
        issue_type: Issue type name (required for Server/DC).
        contains: Case-insensitive substring filter on option values.
        return_limit: Cap on number of results after filtering.
        values_only: Return compact format with only value strings.

    Returns:
        JSON string with the list of available options.
    """
    jira = await get_jira_fetcher(ctx)
    options = await run_fetcher_call(
        jira.get_field_options,
        field_id=field_id,
        context_id=context_id,
        project_key=project_key,
        issue_type=issue_type,
    )
    result = [opt.to_simplified_dict() for opt in options]
    result = _apply_option_filters(result, contains, return_limit)
    if values_only:
        return json.dumps(
            _to_values_only_payload(result),
            indent=2,
            ensure_ascii=False,
        )
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_issues"},
    annotations={"title": "Get Project Issues", "readOnlyHint": True},
)
async def get_project_issues(
    ctx: Context,
    project_key: Annotated[
        str,
        Field(
            description="Jira project key (e.g., 'PROJ', 'ACV2')",
            pattern=PROJECT_KEY_PATTERN,
        ),
    ],
    limit: Annotated[
        int,
        Field(description="Maximum number of results (1-50)", default=10, ge=1, le=50),
    ] = 10,
    start_at: Annotated[
        int,
        Field(description="Starting index for pagination (0-based)", default=0, ge=0),
    ] = 0,
) -> str:
    """Get all issues for a specific Jira project.

    Args:
        ctx: The FastMCP context.
        project_key: The project key.
        limit: Maximum number of results.
        start_at: Starting index for pagination.

    Returns:
        JSON string representing the search results including pagination info.
    """
    jira = await get_jira_fetcher(ctx)
    search_result = await run_fetcher_call(
        jira.get_project_issues, project_key=project_key, start=start_at, limit=limit
    )
    result = search_result.to_simplified_dict()
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_transitions"},
    annotations={"title": "Get Transitions", "readOnlyHint": True},
)
async def get_transitions(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description="Jira issue key (e.g., 'PROJ-123', 'ACV2-642')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
    expand_fields: Annotated[
        bool,
        Field(
            description=(
                "Whether to expand transition field metadata. When true, "
                "requests required field details (allowed values, schema) "
                "for each transition. Defaults to false (lightweight)."
            ),
        ),
    ] = False,
) -> str:
    """Get available status transitions for a Jira issue.

    Args:
        ctx: The FastMCP context.
        issue_key: Jira issue key.
        expand_fields: Whether to include required field metadata.

    Returns:
        JSON string representing a list of available transitions.
    """
    jira = await get_jira_fetcher(ctx)
    transitions = await run_fetcher_call(
        jira.get_available_transitions, issue_key, expand_fields=expand_fields
    )
    return json.dumps(transitions, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_worklog"},
    annotations={"title": "Get Worklog", "readOnlyHint": True},
)
async def get_worklog(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description="Jira issue key (e.g., 'PROJ-123', 'ACV2-642')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
) -> str:
    """Get worklog entries for a Jira issue.

    Args:
        ctx: The FastMCP context.
        issue_key: Jira issue key.

    Returns:
        JSON string representing the worklog entries.
    """
    jira = await get_jira_fetcher(ctx)
    worklogs = await run_fetcher_call(jira.get_worklogs, issue_key)
    result: dict[str, Any] = {"worklogs": worklogs}
    if is_truncated(worklogs):
        result["truncated"] = True
        result["hint"] = WORKLOGS_TRUNCATED_MESSAGE
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_attachments"},
    annotations={"title": "Download Attachments", "readOnlyHint": True},
)
async def download_attachments(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description="Jira issue key (e.g., 'PROJ-123', 'ACV2-642')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
    decode_text: Annotated[
        bool,
        Field(
            description=(
                "Set to true to return UTF-8 or ASCII text attachments as readable "
                "text with a filename header. Defaults to false (Base64)."
            ),
        ),
    ] = False,
) -> list[TextContent | EmbeddedResource]:
    """Download attachments from a Jira issue.

    Set ``decode_text`` to true to read UTF-8 or ASCII attachments such as
    Markdown or CSV directly. Decoded attachments start with a filename header
    followed by a blank line and the file contents. By default, images are
    returned as ``EmbeddedResource`` blobs and other files as base64 in JSON
    ``TextContent``. Binary files and files that cannot be decoded keep those
    formats when decoding is enabled.

    Args:
        ctx: The FastMCP context.
        issue_key: Jira issue key.
        decode_text: Return readable text for supported text attachments.

    Returns:
        A text summary followed by one content block per downloaded attachment.
    """
    jira = await get_jira_fetcher(ctx)
    result = await run_fetcher_call(
        jira.get_issue_attachment_contents, issue_key=issue_key
    )

    contents: list[TextContent | EmbeddedResource] = []

    if not result.get("success"):
        contents.append(
            TextContent(
                type="text",
                text=json.dumps(result, indent=2, ensure_ascii=False),
            )
        )
        return contents

    attachments = result.get("attachments", [])
    failed = result.get("failed", [])
    downloaded = 0

    for attachment in attachments:
        # Release each raw body from the result as its content block is built.
        data_bytes: bytes = attachment.pop("data")
        filename = attachment["filename"]

        if len(data_bytes) > ATTACHMENT_MAX_BYTES:
            failed.append(
                {
                    "filename": filename,
                    "error": (
                        f"Attachment '{filename}' is {len(data_bytes)} bytes"
                        " which exceeds the 50 MB inline limit."
                        " Retrieve it directly from Jira."
                    ),
                }
            )
            continue

        mime_type = attachment.get("content_type", "application/octet-stream")
        downloaded += 1

        is_image, resolved_mime_type = is_image_attachment(mime_type, filename)
        if decode_text and not is_image:
            text = decode_text_attachment(data_bytes, mime_type, filename)
            if text is not None:
                contents.append(
                    TextContent(type="text", text=f"Attachment: {filename}\n\n{text}")
                )
                continue

        encoded = base64.b64encode(data_bytes).decode("ascii")
        if is_image:
            contents.append(
                EmbeddedResource(
                    type="resource",
                    resource=BlobResourceContents(
                        uri=f"attachment:///{issue_key}/{filename}",
                        mimeType=resolved_mime_type,
                        blob=encoded,
                    ),
                )
            )
        else:
            # Many MCP clients only forward EmbeddedResource blobs whose
            # mimeType is a recognized image format, rejecting anything
            # else (e.g. .zip) with "returned an image in an unsupported
            # format" and dropping the attachment (#1419). TextContent is
            # reliably forwarded, so non-image attachments carry their
            # base64 payload there instead.
            contents.append(
                TextContent(
                    type="text",
                    text=json.dumps(
                        {
                            "success": True,
                            "issue_key": issue_key,
                            "filename": filename,
                            "mime_type": mime_type,
                            "encoding": "base64",
                            "content": encoded,
                        },
                        indent=2,
                        ensure_ascii=False,
                    ),
                )
            )

    summary: dict[str, Any] = {
        "success": True,
        "issue_key": result.get("issue_key", issue_key),
        "total": result.get("total", 0),
        "downloaded": downloaded,
        "failed": failed,
    }

    if not attachments and not failed:
        summary["message"] = result.get(
            "message", f"No attachments found for issue {issue_key}"
        )

    # Insert summary text at the beginning
    contents.insert(
        0,
        TextContent(
            type="text",
            text=json.dumps(summary, indent=2, ensure_ascii=False),
        ),
    )

    return contents


@jira_mcp.tool(
    tags={"jira", "read", "attachments", "toolset:jira_attachments"},
    annotations={"title": "Get Issue Images", "readOnlyHint": True},
)
async def get_issue_images(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description=(
                "Jira issue key (e.g., 'PROJ-123'). Returns image "
                "attachments as inline ImageContent for LLM vision."
            ),
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
) -> list[TextContent | ImageContent]:
    """Get all images attached to a Jira issue as inline image content.

    Filters attachments to images only (PNG, JPEG, GIF, WebP, SVG, BMP)
    and returns them as base64-encoded ImageContent that clients can
    render directly. Non-image attachments are excluded.

    Files with ambiguous MIME types (application/octet-stream) are
    detected by filename extension as a fallback. Images larger than
    50 MB are skipped with an error entry in the summary.

    Args:
        ctx: The FastMCP context.
        issue_key: Jira issue key.

    Returns:
        A list with a text summary followed by one ImageContent per
        successfully downloaded image.
    """
    jira = await get_jira_fetcher(ctx)
    contents: list[TextContent | ImageContent] = []

    attachments = await run_fetcher_call(jira.get_issue_attachments, issue_key)

    # Filter to image attachments
    image_attachments: list[tuple[JiraAttachment, str]] = []
    for att in attachments:
        is_img, resolved_mime = is_image_attachment(att.content_type, att.filename)
        if is_img:
            image_attachments.append((att, resolved_mime))

    if not image_attachments:
        contents.append(
            TextContent(
                type="text",
                text=json.dumps(
                    {
                        "success": True,
                        "issue_key": issue_key,
                        "total_images": 0,
                        "downloaded": 0,
                        "failed": [],
                        "message": "No image attachments found",
                    },
                    indent=2,
                    ensure_ascii=False,
                ),
            )
        )
        return contents

    fetched: list[dict[str, object]] = []
    failed: list[dict[str, object]] = []
    budget = AttachmentBudget()

    for att, resolved_mime in image_attachments:
        filename = att.filename or "unknown"

        if refusal := budget.refusal(att.size):
            failed.append({"filename": filename, "error": f"Image is {refusal}"})
            continue

        if not att.url:
            failed.append({"filename": filename, "error": "No download URL"})
            continue

        encoded, _, fetched_bytes = await run_fetcher_call(
            fetch_and_encode_attachment,
            fetch_fn=jira.fetch_attachment_content,
            url=att.url,
            filename=filename,
            mime_type=resolved_mime,
            max_bytes=budget.remaining,
        )
        if encoded is None:
            if fetched_bytes > 0:
                error_msg = f"Downloaded size is {budget.refusal(fetched_bytes)}"
            else:
                error_msg = "Fetch failed"
            failed.append({"filename": filename, "error": error_msg})
            continue

        budget.spend(fetched_bytes)
        fetched.append({"filename": filename, "size": fetched_bytes})
        contents.append(
            ImageContent(
                type="image",
                data=encoded,
                mimeType=resolved_mime,
            )
        )

    summary: dict[str, object] = {
        "success": True,
        "issue_key": issue_key,
        "total_images": len(image_attachments),
        "downloaded": len(fetched),
        "failed": failed,
    }
    contents.insert(
        0,
        TextContent(
            type="text",
            text=json.dumps(summary, indent=2, ensure_ascii=False),
        ),
    )
    return contents


@jira_mcp.tool(
    tags={"jira", "read", "cloud_only", "toolset:jira_attachments"},
    annotations={"title": "Get Attachment Reference", "readOnlyHint": True},
)
async def get_attachment_reference(
    ctx: Context,
    attachment_id: Annotated[
        str,
        Field(
            description=(
                "Jira attachment id (numeric string from the issue's attachment "
                "metadata). Returns filename, mime type, and the Media Services "
                "UUID (media_id) needed for ADF media embeds on Jira Cloud."
            ),
        ),
    ],
) -> str:
    """Resolve an existing attachment to its Media Services UUID.

    ADF ``media`` / ``mediaSingle`` nodes identify files by Media Services
    UUID, not by the numeric attachment id. This tool reads the content
    redirect ``Location`` header without downloading the file.

    Args:
        ctx: The FastMCP context.
        attachment_id: Numeric Jira attachment id.

    Returns:
        JSON with attachment metadata and ``media_id`` (may be null if
        resolution failed).
    """
    jira = await get_jira_fetcher(ctx)
    result = await run_fetcher_call(jira.get_attachment_reference, attachment_id)
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "cloud_only", "toolset:jira_attachments"},
    annotations={"title": "Embed Attachment", "readOnlyHint": False},
)
async def embed_attachment(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description="Jira issue key whose description should embed the file",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
    attachment_id: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Existing attachment id. Ignored when "
                "attachments_base64 uploads a new file. Prefer this or "
                "media_id over Markdown image syntax."
            ),
            default=None,
        ),
    ] = None,
    media_id: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Media Services UUID from upload results or "
                "jira_get_attachment_reference. Skips redirect lookup when set."
            ),
            default=None,
        ),
    ] = None,
    attachments_base64: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) JSON array with one {'filename','content_base64'} "
                "object to upload then embed. Prefer this in Docker/containers "
                "instead of host file paths."
            ),
            default=None,
        ),
    ] = None,
    after_heading: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Insert the media block immediately after the first "
                "description heading whose text matches this value "
                "(case-insensitive). Appends at the end when no heading matches."
            ),
            default=None,
        ),
    ] = None,
    replace_same_filename: Annotated[
        bool,
        Field(
            description=(
                "When true, remove existing description media nodes whose alt "
                "matches the embedded filename before inserting."
            ),
            default=False,
        ),
    ] = False,
    layout: Annotated[
        str,
        Field(
            description=(
                "mediaSingle layout: center, align-start, align-end, wrap-left, "
                "wrap-right, wide, or full-width. Default center."
            ),
            default="center",
        ),
    ] = "center",
) -> str:
    """Embed an attachment into a Jira Cloud issue description as ADF media.

    Markdown ``![…](…)`` does not create inline media on Cloud. Use this tool
    after uploading (or pass ``attachments_base64`` to upload and embed in one
    call). Placement: after ``after_heading`` when set, otherwise at the end.

    Args:
        ctx: The FastMCP context.
        issue_key: Issue to update.
        attachment_id: Existing attachment id.
        media_id: Known Media Services UUID.
        attachments_base64: Optional single-file upload payload.
        after_heading: Optional heading text to insert after.
        replace_same_filename: Replace prior embeds of the same filename.
        layout: ADF mediaSingle layout.

    Returns:
        JSON describing the embed result.
    """
    jira = await get_jira_fetcher(ctx)

    resolved_attachment_id = attachment_id
    resolved_media_id = media_id
    resolved_filename: str | None = None

    inline_attachments = _parse_base64_attachments(attachments_base64)
    if inline_attachments:
        upload_result = await run_fetcher_call(
            jira.upload_attachments_from_content,
            issue_key,
            inline_attachments,
        )
        if not upload_result.get("success") or not upload_result.get("uploaded"):
            return json.dumps(
                {
                    "success": False,
                    "error": "Attachment upload failed",
                    "upload": upload_result,
                },
                indent=2,
                ensure_ascii=False,
            )
        first = upload_result["uploaded"][0]
        resolved_attachment_id = first.get("id") or resolved_attachment_id
        resolved_media_id = first.get("media_id") or resolved_media_id
        resolved_filename = first.get("filename")

    if not resolved_attachment_id and not resolved_media_id:
        return json.dumps(
            {
                "success": False,
                "error": (
                    "Provide attachment_id, media_id, or attachments_base64 "
                    "with one file to upload."
                ),
            },
            indent=2,
            ensure_ascii=False,
        )

    result = await run_fetcher_call(
        jira.embed_attachment_in_description,
        issue_key,
        attachment_id=resolved_attachment_id,
        media_id=resolved_media_id,
        filename=resolved_filename,
        after_heading=after_heading,
        replace_same_filename=replace_same_filename,
        layout=layout,
    )
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "cloud_only", "toolset:jira_attachments"},
    annotations={"title": "Remove Description Media", "destructiveHint": True},
)
@check_write_access
async def remove_description_media(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description="Jira issue key whose description media should be removed",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
    filename: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Remove top-level description media whose alt equals "
                "this filename (case-sensitive)."
            ),
            default=None,
        ),
    ] = None,
    media_id: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Remove top-level description media whose Media "
                "Services UUID equals this value."
            ),
            default=None,
        ),
    ] = None,
    remove_all: Annotated[
        bool,
        Field(
            description=(
                "When true, remove every top-level description media node. "
                "Dropping media may cause Jira to delete the underlying "
                "attachment files."
            ),
            default=False,
        ),
    ] = False,
) -> str:
    """Remove media nodes from a Jira Cloud issue description.

    Use this for orphan cleanup when ``replace_same_filename`` on
    ``jira_embed_attachment`` cannot clear a different filename. Provide
    ``filename``, ``media_id``, and/or ``remove_all``. Removing nodes may
    cause Jira to delete orphaned attachment files.

    Args:
        ctx: The FastMCP context.
        issue_key: Issue to update.
        filename: Optional media alt / filename to match.
        media_id: Optional Media Services UUID to match.
        remove_all: Drop every description media node when true.

    Returns:
        JSON describing how many media nodes were removed.
    """
    jira = await get_jira_fetcher(ctx)
    result = await run_fetcher_call(
        jira.remove_description_media,
        issue_key,
        filename=filename,
        media_id=media_id,
        remove_all=remove_all,
    )
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_agile"},
    annotations={"title": "Get Agile Boards", "readOnlyHint": True},
)
async def get_agile_boards(
    ctx: Context,
    board_name: Annotated[
        str | None,
        Field(description="(Optional) The name of board, support fuzzy search"),
    ] = None,
    project_key: Annotated[
        str | None,
        Field(
            description="(Optional) Jira project key (e.g., 'PROJ', 'ACV2')",
            pattern=PROJECT_KEY_PATTERN,
        ),
    ] = None,
    board_type: Annotated[
        str | None,
        Field(
            description="(Optional) The type of jira board (e.g., 'scrum', 'kanban')"
        ),
    ] = None,
    start_at: Annotated[
        int,
        Field(description="Starting index for pagination (0-based)", default=0, ge=0),
    ] = 0,
    limit: Annotated[
        int,
        Field(description="Maximum number of results (1-50)", default=10, ge=1, le=50),
    ] = 10,
) -> str:
    """Get jira agile boards by name, project key, or type.

    Args:
        ctx: The FastMCP context.
        board_name: Name of the board (fuzzy search).
        project_key: Project key.
        board_type: Board type ('scrum' or 'kanban').
        start_at: Starting index.
        limit: Maximum results.

    Returns:
        JSON string representing a list of board objects.
    """
    jira = await get_jira_fetcher(ctx)
    boards = await run_fetcher_call(
        jira.get_all_agile_boards_model,
        board_name=board_name,
        project_key=project_key,
        board_type=board_type,
        start=start_at,
        limit=limit,
    )
    result = [board.to_simplified_dict() for board in boards]
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_agile"},
    annotations={"title": "Get Board Issues", "readOnlyHint": True},
)
async def get_board_issues(
    ctx: Context,
    board_id: Annotated[str, Field(description="The id of the board (e.g., '1001')")],
    jql: Annotated[
        str,
        Field(
            description=(
                "JQL query string (Jira Query Language). Examples:\n"
                '- Find Epics: "issuetype = Epic AND project = PROJ"\n'
                '- Find issues in Epic: "parent = PROJ-123"\n'
                "- Find by status: \"status = 'In Progress' AND project = PROJ\"\n"
                '- Find by assignee: "assignee = currentUser()"\n'
                '- Find recently updated: "updated >= -7d AND project = PROJ"\n'
                '- Find by label: "labels = frontend AND project = PROJ"\n'
                '- Find by priority: "priority = High AND project = PROJ"'
            )
        ),
    ],
    fields: Annotated[
        str,
        Field(
            description=(
                "Comma-separated fields to return in the results. "
                "Use '*all' for all fields, or specify individual "
                "fields like 'summary,status,assignee,priority'"
            ),
            default=",".join(sorted(DEFAULT_READ_JIRA_FIELDS)),
        ),
    ] = ",".join(sorted(DEFAULT_READ_JIRA_FIELDS)),
    start_at: Annotated[
        int,
        Field(description="Starting index for pagination (0-based)", default=0, ge=0),
    ] = 0,
    limit: Annotated[
        int,
        Field(description="Maximum number of results (1-50)", default=10, ge=1, le=50),
    ] = 10,
    expand: Annotated[
        str,
        Field(
            description="Optional fields to expand in the response (e.g., 'changelog').",
            default="version",
        ),
    ] = "version",
) -> str:
    """Get all issues linked to a specific board filtered by JQL.

    Args:
        ctx: The FastMCP context.
        board_id: The ID of the board.
        jql: JQL query string to filter issues.
        fields: Comma-separated fields to return.
        start_at: Starting index for pagination.
        limit: Maximum number of results.
        expand: Optional fields to expand.

    Returns:
        JSON string representing the search results including pagination info.
    """
    jira = await get_jira_fetcher(ctx)
    fields_list: str | list[str] | None = fields
    if fields and fields != "*all":
        fields_list = [f.strip() for f in fields.split(",")]

    search_result = await run_fetcher_call(
        jira.get_board_issues,
        board_id=board_id,
        jql=jql,
        fields=fields_list,
        start=start_at,
        limit=limit,
        expand=expand,
    )
    result = search_result.to_simplified_dict()
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_agile"},
    annotations={"title": "Get Sprints from Board", "readOnlyHint": True},
)
async def get_sprints_from_board(
    ctx: Context,
    board_id: Annotated[str, Field(description="The id of board (e.g., '1000')")],
    state: Annotated[
        str | None,
        Field(description="Sprint state (e.g., 'active', 'future', 'closed')"),
    ] = None,
    start_at: Annotated[
        int,
        Field(description="Starting index for pagination (0-based)", default=0, ge=0),
    ] = 0,
    limit: Annotated[
        int,
        Field(description="Maximum number of results (1-50)", default=10, ge=1, le=50),
    ] = 10,
) -> str:
    """Get jira sprints from board by state.

    Args:
        ctx: The FastMCP context.
        board_id: The ID of the board.
        state: Sprint state ('active', 'future', 'closed'). If None, returns all sprints.
        start_at: Starting index.
        limit: Maximum results.

    Returns:
        JSON string representing a list of sprint objects.
    """
    jira = await get_jira_fetcher(ctx)
    sprints = await run_fetcher_call(
        jira.get_all_sprints_from_board_model,
        board_id=board_id,
        state=state,
        start=start_at,
        limit=limit,
    )
    result = [sprint.to_simplified_dict() for sprint in sprints]
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_agile"},
    annotations={"title": "Get Sprint Issues", "readOnlyHint": True},
)
async def get_sprint_issues(
    ctx: Context,
    sprint_id: Annotated[str, Field(description="The id of sprint (e.g., '10001')")],
    fields: Annotated[
        str,
        Field(
            description=(
                "Comma-separated fields to return in the results. "
                "Use '*all' for all fields, or specify individual "
                "fields like 'summary,status,assignee,priority'"
            ),
            default=",".join(sorted(DEFAULT_READ_JIRA_FIELDS)),
        ),
    ] = ",".join(sorted(DEFAULT_READ_JIRA_FIELDS)),
    start_at: Annotated[
        int,
        Field(description="Starting index for pagination (0-based)", default=0, ge=0),
    ] = 0,
    limit: Annotated[
        int,
        Field(description="Maximum number of results (1-50)", default=10, ge=1, le=50),
    ] = 10,
) -> str:
    """Get jira issues from sprint.

    Args:
        ctx: The FastMCP context.
        sprint_id: The ID of the sprint.
        fields: Comma-separated fields to return.
        start_at: Starting index.
        limit: Maximum results.

    Returns:
        JSON string representing the search results including pagination info.
    """
    jira = await get_jira_fetcher(ctx)
    fields_list: str | list[str] | None = fields
    if fields and fields != "*all":
        fields_list = [f.strip() for f in fields.split(",")]

    search_result = await run_fetcher_call(
        jira.get_sprint_issues,
        sprint_id=sprint_id,
        fields=fields_list,
        start=start_at,
        limit=limit,
    )
    result = search_result.to_simplified_dict()
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_links"},
    annotations={"title": "Get Link Types", "readOnlyHint": True},
)
async def get_link_types(
    ctx: Context,
    name_filter: Annotated[
        str | None,
        Field(
            description="(Optional) Filter link types by name substring (case-insensitive)",
        ),
    ] = None,
) -> str:
    """Get all available issue link types.

    Args:
        ctx: The FastMCP context.
        name_filter: Optional substring to filter link types by name.

    Returns:
        JSON string representing a list of issue link type objects.
    """
    jira = await get_jira_fetcher(ctx)
    link_types = await run_fetcher_call(jira.get_issue_link_types)
    formatted_link_types = [link_type.to_simplified_dict() for link_type in link_types]
    if name_filter:
        name_lower = name_filter.lower()
        formatted_link_types = [
            lt
            for lt in formatted_link_types
            if name_lower in lt.get("name", "").lower()
        ]
    return json.dumps(formatted_link_types, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_issues"},
    annotations={"title": "Create Issue", "destructiveHint": False},
)
@check_write_access
async def create_issue(
    ctx: Context,
    project_key: Annotated[
        str,
        Field(
            description=(
                "The JIRA project key (e.g. 'PROJ', 'DEV', 'ACV2'). "
                "This is the prefix of issue keys in your project. "
                "Never assume what it might be, always ask the user."
            ),
            pattern=PROJECT_KEY_PATTERN,
        ),
    ],
    summary: Annotated[str, Field(description="Summary/title of the issue")],
    issue_type: Annotated[
        str,
        Field(
            description=(
                "Issue type (e.g. 'Task', 'Bug', 'Story', 'Epic', 'Subtask'). "
                "The available types depend on your project configuration. "
                "For subtasks, use 'Subtask' (not 'Sub-task') and include parent in additional_fields."
            ),
        ),
    ],
    assignee: Annotated[
        str | None,
        Field(
            description="(Optional) Assignee's user identifier (string): Email, display name, or account ID (e.g., 'user@example.com', 'John Doe', 'accountid:...')",
            default=None,
        ),
    ] = None,
    description: Annotated[
        str | None,
        Field(
            description=(
                _body_format(
                    "Issue description in Markdown format.", "Issue description"
                )
                + " On Jira Cloud, use "
                "'{expand:Title}...{expand}' for a collapsible section and "
                "'{status:color=green|title=Done}' for an inline status "
                "lozenge."
            ),
            default=None,
        ),
    ] = None,
    components: Annotated[
        str | None,
        Field(
            description="(Optional) Comma-separated list of component names to assign (e.g., 'Frontend,API')",
            default=None,
        ),
    ] = None,
    additional_fields: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) JSON string of additional fields to set. Examples:\n"
                '- Set priority: {"priority": {"name": "High"}}\n'
                '- Add labels: {"labels": ["frontend", "urgent"]}\n'
                '- Link to parent (for any issue type): {"parent": "PROJ-123"}\n'
                '- Link to epic: {"epicKey": "EPIC-123"} or {"epic_link": "EPIC-123"}\n'
                '- Set Fix Version/s: {"fixVersions": [{"id": "10020"}]}\n'
                '- Custom fields: {"customfield_10010": "value"}\n'
                "- Cloud ADF description (exact document; overrides the Markdown "
                "'description' parameter): "
                '{"description": {"type": "doc", "version": 1, "content": [...]}}'
            ),
            default=None,
        ),
    ] = None,
) -> str:
    """Create a new Jira issue with optional Epic link or parent for subtasks.

    Args:
        ctx: The FastMCP context.
        project_key: The JIRA project key.
        summary: Summary/title of the issue.
        issue_type: Issue type (e.g., 'Task', 'Bug', 'Story', 'Epic', 'Subtask').
        assignee: Assignee's user identifier (string): Email, display name, or account ID (e.g., 'user@example.com', 'John Doe', 'accountid:...').
        description: Issue description, in the markup format the parameter schema states.
        components: Comma-separated list of component names.
        additional_fields: JSON string of additional fields.

    Returns:
        JSON string representing the created issue object.

    Raises:
        ValueError: If in read-only mode or Jira client is unavailable.
    """
    jira = await get_jira_fetcher(ctx)
    # Parse components from comma-separated string to list
    components_list = None
    if components and isinstance(components, str):
        components_list = [
            comp.strip() for comp in components.split(",") if comp.strip()
        ]

    extra_fields = dict(_parse_additional_fields(additional_fields))
    params: dict[str, Any] = {
        "project_key": project_key,
        "summary": summary,
        "issue_type": issue_type,
        "description": description,
        "assignee": assignee,
    }
    merged_components = _merge_named_create_fields(
        params, components_list, extra_fields
    )

    issue = await run_fetcher_call(
        jira.create_issue, **params, components=merged_components, **extra_fields
    )
    result = issue.to_simplified_dict()
    return json.dumps(
        {"message": "Issue created successfully", "issue": result},
        indent=2,
        ensure_ascii=False,
    )


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_issues"},
    annotations={"title": "Batch Create Issues", "destructiveHint": False},
)
@check_write_access
async def batch_create_issues(
    ctx: Context,
    issues: Annotated[
        str,
        Field(
            description=(
                "JSON array of issue objects. Each object should contain:\n"
                "- project_key (required): The project key (e.g., 'PROJ')\n"
                "- summary (required): Issue summary/title\n"
                "- issue_type (required): Type of issue (e.g., 'Task', 'Bug')\n"
                "- description (optional): "
                + _body_format(
                    "Issue description in Markdown format",
                    "Issue description",
                    brief=True,
                )
                + "\n"
                "- assignee (optional): Assignee username or email\n"
                "- components (optional): Array of component names\n"
                "Example: [\n"
                '  {"project_key": "PROJ", "summary": "Issue 1", "issue_type": "Task"},\n'
                '  {"project_key": "PROJ", "summary": "Issue 2", "issue_type": "Bug", "components": ["Frontend"]}\n'
                "]"
            )
        ),
    ],
    validate_only: Annotated[
        bool,
        Field(
            description="If true, only validates the issues without creating them",
            default=False,
        ),
    ] = False,
) -> str:
    """Create multiple Jira issues in a batch.

    Args:
        ctx: The FastMCP context.
        issues: JSON array string of issue objects.
        validate_only: If true, only validates without creating.

    Returns:
        JSON string indicating success and listing created issues (or validation result).

    Raises:
        ValueError: If in read-only mode, Jira client unavailable, or invalid JSON.
    """
    jira = await get_jira_fetcher(ctx)
    # Parse issues from JSON string
    try:
        issues_list = json.loads(issues)
        if not isinstance(issues_list, list):
            raise ValueError("Input 'issues' must be a JSON array string.")
    except json.JSONDecodeError:
        raise ValueError("Invalid JSON in issues")
    except Exception as e:
        raise ValueError(f"Invalid input for issues: {e}") from e

    # Create issues in batch
    created_issues = await run_fetcher_call(
        jira.batch_create_issues, issues_list, validate_only=validate_only
    )

    message = (
        "Issues validated successfully"
        if validate_only
        else "Issues created successfully"
    )
    result = {
        "message": message,
        "issues": [issue.to_simplified_dict() for issue in created_issues],
    }
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "cloud_only", "toolset:jira_issues"},
    annotations={"title": "Batch Get Changelogs", "readOnlyHint": True},
)
async def batch_get_changelogs(
    ctx: Context,
    issue_ids_or_keys: Annotated[
        str,
        Field(
            description="Comma-separated list of Jira issue IDs or keys (e.g. 'PROJ-123,PROJ-124')"
        ),
    ],
    fields: Annotated[
        str | None,
        Field(
            description="(Optional) Comma-separated list of fields to filter changelogs by (e.g. 'status,assignee'). Default to None for all fields.",
            default=None,
        ),
    ] = None,
    limit: Annotated[
        int,
        Field(
            description=(
                "Maximum number of changelogs to return in result for each issue. "
                "Default to -1 for all changelogs. "
                "Notice that it only limits the results in the response, "
                "the function will still fetch all the data."
            ),
            default=-1,
        ),
    ] = -1,
) -> str:
    """Get changelogs for multiple Jira issues (Cloud only).

    Args:
        ctx: The FastMCP context.
        issue_ids_or_keys: List of issue IDs or keys.
        fields: List of fields to filter changelogs by. None for all fields.
        limit: Maximum changelogs per issue (-1 for all).

    Returns:
        JSON string representing a list of issues with their changelogs.

    Raises:
        NotImplementedError: If run on Jira Server/Data Center.
        ValueError: If Jira client is unavailable.
    """
    jira = await get_jira_fetcher(ctx)
    # Ensure this runs only on Cloud, as per original function docstring
    if not jira.config.is_cloud:
        raise NotImplementedError(
            "Batch get issue changelogs is only available on Jira Cloud."
        )

    # Parse CSV strings into lists
    keys_list = [k.strip() for k in issue_ids_or_keys.split(",") if k.strip()]
    fields_list: list[str] | None = None
    if fields is not None:
        fields_list = [f.strip() for f in fields.split(",") if f.strip()]

    # Call the underlying method
    issues_with_changelogs = await run_fetcher_call(
        jira.batch_get_changelogs, issue_ids_or_keys=keys_list, fields=fields_list
    )

    # Format the response
    results = []
    limit_val = None if limit == -1 else limit
    for issue in issues_with_changelogs:
        results.append(
            {
                "issue_id": issue.id,
                "changelogs": [
                    changelog.to_simplified_dict()
                    for changelog in issue.changelogs[:limit_val]
                ],
            }
        )
    if is_truncated(issues_with_changelogs):
        results.append(
            {
                "truncated": True,
                "message": (
                    "Stopped at the changelog read limit; some changelogs may "
                    "be missing. Request fewer issues per call to see them all."
                ),
            }
        )
    return json.dumps(results, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_issues"},
    annotations={"title": "Update Issue", "destructiveHint": True},
)
@check_write_access
async def update_issue(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description="Jira issue key (e.g., 'PROJ-123', 'ACV2-642')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
    fields: Annotated[
        str | None,
        Field(
            description=(
                "JSON string of fields to update. For 'assignee', provide a string identifier (email, name, or accountId). "
                + _body_format(
                    "For 'description', provide Markdown text (converted to ADF on "
                    "Cloud) or, on Jira Cloud, an ADF document object "
                    '({"type":"doc","version":1,"content":[...]}) for an exact '
                    "replace with no Markdown conversion; on Jira Cloud, ",
                    "For 'description': provide text, or on Jira Cloud an ADF "
                    "document object for an exact replace; ",
                )
                + ("" if not _MARKUP_TRANSLATION_DISABLED else " On Jira Cloud, ")
                + "use '{expand:Title}...{expand}' for a collapsible section "
                "and '{status:color=green|title=Done}' for an inline status "
                "lozenge. "
                "Markdown image syntax (![…](…)) does not create Cloud inline "
                "media; use jira_embed_attachment after a Markdown text update, "
                "or edit media nodes in the ADF when writing ADF. "
                "Fetch ADF with jira_get_issue description_format='adf'. "
                "On Jira Cloud only, for 'parent', provide an issue key or "
                '{"key": "PROJ-123"} to set the parent, or null to clear it. '
                "On Server/DC, clear an Epic Link by updating its custom field "
                'directly, such as {"customfield_10014": null}. '
                + _UPDATE_FIELDS_EXAMPLE
            ),
            default=None,
        ),
    ] = None,
    additional_fields: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) JSON string of additional fields to update. "
                "Use this for custom fields or more complex updates. "
                'Link to epic: {"epicKey": "EPIC-123"} or {"epic_link": "EPIC-123"}. '
                'On Jira Cloud, set a parent with {"parent": "PROJ-123"} and '
                'clear it with {"parent": null}. On Server/DC, clear an Epic Link '
                "by updating its custom field directly, such as "
                '{"customfield_10014": null}.'
            ),
            default=None,
        ),
    ] = None,
    components: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Comma-separated list of component names "
                "(e.g., 'Frontend,API')"
            ),
            default=None,
        ),
    ] = None,
    attachments: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) JSON string array or comma-separated list of file paths to attach to the issue. "
                "Example: '/path/to/file1.txt,/path/to/file2.txt' or ['/path/to/file1.txt','/path/to/file2.txt']. "
                "Requires the server to be able to read the paths; for remote or "
                "containerized servers use 'attachments_base64' instead."
            ),
            default=None,
        ),
    ] = None,
    attachments_base64: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) JSON string array of files to attach as base64-encoded "
                "content, without the server reading from disk. Use this when the "
                "server cannot access host file paths (e.g. a remote or "
                "containerized MCP server). Each entry needs 'filename' and "
                "'content_base64'. Example: "
                '\'[{"filename": "hello.txt", "content_base64": "SGVsbG8="}]\'. '
                "Can be combined with 'attachments'."
            ),
            default=None,
        ),
    ] = None,
    replace_description_media: Annotated[
        bool,
        Field(
            description=(
                "(Optional, Jira Cloud) When true, a Markdown description update "
                "replaces the description document wholesale and does not "
                "re-append existing inline media. Default false keeps prior "
                "description media (Markdown cannot represent media nodes). "
                "Ignored when 'description' is an ADF document object (exact "
                "replace). Dropping media nodes may cause Jira to delete the "
                "underlying attachment files. Prefer "
                "jira_remove_description_media for surgical orphan cleanup."
            ),
            default=False,
        ),
    ] = False,
    transition: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Transition name or ID. Transition names are resolved "
                "case-insensitively."
            ),
            default=None,
        ),
    ] = None,
    comment: Annotated[
        str | None,
        Field(
            description=_body_format(
                "(Optional) Comment text in Markdown format.",
                "(Optional) Comment text",
                brief=True,
            ),
            default=None,
        ),
    ] = None,
    comment_visibility: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Comment visibility as a JSON string, for example "
                '\'{"type":"group","value":"jira-users"}\'.'
            ),
            default=None,
        ),
    ] = None,
    worklog: Annotated[
        str | None,
        Field(
            description="(Optional) Time spent to log, such as '1h 30m'.",
            default=None,
        ),
    ] = None,
    worklog_started: Annotated[
        str | None,
        Field(
            description="(Optional) ISO datetime when the worklog started.",
            default=None,
        ),
    ] = None,
    return_fields: Annotated[
        str,
        Field(
            description=(
                "(Optional) Controls which fields of the updated issue are returned, "
                "to reduce response size and token usage. Defaults to '*all' (the "
                "complete issue, which can be very large). "
                "TOKEN-SAVING TIP: after an update you usually do NOT need the whole "
                "issue back. Pass a comma-separated list of just the field(s) you care "
                "about (e.g., 'summary,duedate'), or a single light field such as "
                "'status' for a minimal confirmation - this can cut the response by "
                "thousands of tokens. The issue 'key' is always returned regardless. "
                "If you later need other fields, fetch them on demand with "
                "jira_get_issue (which also supports field filtering). "
                "Use '*all' only when you genuinely need the full updated issue."
            ),
            default="*all",
        ),
    ] = "*all",
) -> str:
    """Update an issue and optionally transition, comment, and log work.

    Args:
        ctx: The FastMCP context.
        issue_key: Jira issue key.
        fields: Optional JSON string of fields to update. Text fields like
            'description' use the markup format the parameter schema states. On
            Jira Cloud only, use ``{"parent": null}`` to clear an issue's parent.
            On Server/DC, update the Epic Link custom field directly, such as
            ``{"customfield_10014": null}``.
        additional_fields: Optional JSON string of additional fields. The same
            Cloud-only parent clearing and Server/DC Epic Link guidance applies.
        components: Comma-separated list of component names.
        attachments: Optional JSON array string or comma-separated list of file paths.
        attachments_base64: Optional JSON array string of {'filename',
            'content_base64'} objects uploaded without server filesystem access.
        replace_description_media: When true on Cloud, skip re-appending
            existing description media after a Markdown description rewrite.
        transition: Optional transition name or ID.
        comment: Optional issue comment, in the markup format the parameter schema states.
        comment_visibility: Optional JSON string restricting comment visibility.
        worklog: Optional time spent to log.
        worklog_started: Optional ISO datetime when the worklog started.
        return_fields: Fields to include in the returned issue. Comma-separated list to trim the response and save tokens, or '*all' (default) for the full issue.

    Returns:
        JSON string representing the updated issue object and attachment results.

    Raises:
        ValueError: If in read-only mode or Jira client unavailable, or invalid input.
    """
    jira = await get_jira_fetcher(ctx)
    update_fields = _parse_additional_fields(fields, param_name="fields")

    return_fields_list: str | list[str] | None = return_fields
    if return_fields and return_fields != "*all":
        return_fields_list = [f.strip() for f in return_fields.split(",")]

    # Parse components from comma-separated string to list
    components_list = None
    if components and isinstance(components, str):
        components_list = [
            comp.strip() for comp in components.split(",") if comp.strip()
        ]

    extra_fields = _parse_additional_fields(additional_fields)

    # Parse attachments
    attachment_paths = []
    if attachments:
        if isinstance(attachments, str):
            try:
                parsed = json.loads(attachments)
                if isinstance(parsed, list):
                    attachment_paths = [str(p) for p in parsed]
                else:
                    raise ValueError("attachments JSON string must be an array.")
            except json.JSONDecodeError:
                # Assume comma-separated if not valid JSON array
                attachment_paths = [
                    p.strip() for p in attachments.split(",") if p.strip()
                ]
        else:
            raise ValueError(
                "attachments must be a JSON array string or comma-separated string."
            )

    inline_attachments = _parse_base64_attachments(attachments_base64)

    # Combine fields and additional_fields
    all_updates = {**update_fields, **extra_fields}
    if components_list:
        all_updates["components"] = components_list
    if attachment_paths:
        all_updates["attachments"] = attachment_paths
    if inline_attachments:
        all_updates["attachments_base64"] = inline_attachments

    # Jira handles status changes through transitions. Avoid sending both a
    # status field and a requested transition, which would result in two
    # competing status changes.
    if transition:
        all_updates.pop("status", None)

    # These names are update_issue's own parameters; refuse them up front.
    reserved_update_keys = _RESERVED_ISSUE_UPDATE_KEYS & all_updates.keys()
    if reserved_update_keys:
        raise ValueError(
            "fields/additional_fields cannot set "
            f"{sorted(reserved_update_keys)}: reserved for this tool's own "
            "parameters, not Jira field names."
        )

    visibility = _parse_visibility(comment_visibility) if comment else None
    operations_performed: list[str] = []
    operations_failed: list[str] = []
    issue = None
    attachment_results = None

    if all_updates:
        try:
            issue = await run_fetcher_call(
                jira.update_issue,
                issue_key=issue_key,
                return_fields=return_fields_list,
                replace_description_media=replace_description_media,
                **all_updates,
            )
            if any(
                key not in ("attachments", "attachments_base64") for key in all_updates
            ):
                operations_performed.append("fields_updated")
            if (
                hasattr(issue, "custom_fields")
                and "attachment_results" in issue.custom_fields
            ):
                attachment_results = issue.custom_fields["attachment_results"]
                if attachment_results.get("uploaded"):
                    operations_performed.append("attachments_uploaded")
                for failure in attachment_results.get("failed", []):
                    operations_failed.append(
                        "attachment: "
                        f"{failure.get('filename', 'unknown')}: "
                        f"{failure.get('error', 'upload failed')}"
                    )
        except Exception as e:  # noqa: BLE001 - preserve later operations
            logger.error(
                f"Error updating fields for issue {issue_key}: {str(e)}",
                exc_info=True,
            )
            operations_failed.append(f"fields_updated: {e}")

    if transition:
        try:
            available_transitions = await run_fetcher_call(
                jira.get_available_transitions, issue_key
            )
            transition_id = resolve_transition(available_transitions, transition)
            issue = await run_fetcher_call(
                jira.transition_issue,
                issue_key=issue_key,
                transition_id=transition_id,
                comment=None,
            )
            operations_performed.append(f"transitioned_to:{transition}")
        except Exception as e:  # noqa: BLE001 - preserve later operations
            logger.error(
                f"Error transitioning issue {issue_key}: {str(e)}",
                exc_info=True,
            )
            operations_failed.append(f"transition: {e}")

    if comment:
        try:
            await run_fetcher_call(jira.add_comment, issue_key, comment, visibility)
            operations_performed.append("comment_added")
        except Exception as e:  # noqa: BLE001 - preserve later operations
            logger.error(
                f"Error adding comment to issue {issue_key}: {str(e)}",
                exc_info=True,
            )
            operations_failed.append(f"comment: {e}")

    if worklog:
        try:
            await run_fetcher_call(
                jira.add_worklog,
                issue_key=issue_key,
                time_spent=worklog,
                started=worklog_started,
            )
            operations_performed.append("worklog_added")
        except Exception as e:  # noqa: BLE001 - preserve later operations
            logger.error(
                f"Error adding worklog to issue {issue_key}: {str(e)}",
                exc_info=True,
            )
            operations_failed.append(f"worklog: {e}")

    try:
        issue = await run_fetcher_call(
            jira.get_issue, issue_key, fields=return_fields_list
        )
    except Exception as e:  # noqa: BLE001 - preserve the latest issue result
        logger.error(f"Error re-fetching issue {issue_key}: {str(e)}", exc_info=True)
        operations_failed.append(f"refetch: {e}")

    result = issue.to_simplified_dict() if issue is not None else {"key": issue_key}
    if attachment_results is not None:
        result["attachment_results"] = attachment_results

    if operations_failed:
        message = (
            "Issue update completed with errors"
            if operations_performed
            else "Issue update failed"
        )
    elif operations_performed:
        message = "Issue updated successfully"
    else:
        message = "No issue updates were requested"

    return json.dumps(
        {
            "message": message,
            "issue": result,
            "operations_performed": operations_performed,
            "operations_failed": operations_failed,
        },
        indent=2,
        ensure_ascii=False,
    )


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_issues"},
    annotations={"title": "Assign Issue", "readOnlyHint": False},
)
@check_write_access
async def assign_issue(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description="Jira issue key (e.g., 'PROJ-123', 'ACV2-642')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
    assignee: Annotated[
        str | None,
        Field(
            description=(
                "User identifier (email, display name, account ID, login name, or "
                "JIRAUSER key), or a JSON object string from "
                "jira_search_assignable_users. Pass null or empty string to unassign."
            ),
            default=None,
        ),
    ] = None,
) -> str:
    """Assign a Jira issue to a user using the dedicated assignment endpoint.

    This is more reliable than setting assignee via update_issue, which is
    silently ignored by some Jira configurations. Uses PUT /issue/{key}/assignee.

    On Jira Server/DC the following identifier forms are all accepted:
    login name, email address, display name, or JIRAUSER key. The resolution
    order is: key lookup → email search (with email-as-username fallback) →
    text search → assignable-user search scoped to the issue.

    Args:
        ctx: The FastMCP context.
        issue_key: Jira issue key.
        assignee: User identifier (email, display name, account ID, or login
            name / JIRAUSER key for Server/DC), or a JSON object string from
            jira_search_assignable_users. Pass None or empty string to unassign.

    Returns:
        JSON string representing the updated issue object.

    Raises:
        ValueError: If in read-only mode, Jira client unavailable, or user not found.
    """
    jira = await get_jira_fetcher(ctx)
    try:
        parsed_assignee: str | dict[str, Any] | None = assignee
        if assignee and assignee.strip().startswith("{"):
            try:
                parsed_assignee = json.loads(assignee)
            except json.JSONDecodeError as e:
                raise ValueError(f"assignee is not valid JSON: {e}") from e
            if not isinstance(parsed_assignee, dict):
                raise ValueError("assignee JSON must be an object.")

        issue = await run_fetcher_call(
            jira.assign_issue, issue_key=issue_key, assignee=parsed_assignee
        )
        result = issue.to_simplified_dict()
        return json.dumps(
            {"message": f"Issue {issue_key} assigned successfully", "issue": result},
            indent=2,
            ensure_ascii=False,
        )
    except Exception as e:
        logger.error(f"Error assigning issue {issue_key}: {str(e)}", exc_info=True)
        raise ValueError(f"Failed to assign issue {issue_key}: {str(e)}")


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_issues"},
    annotations={"title": "Delete Issue", "destructiveHint": True},
)
@check_write_access
async def delete_issue(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description="Jira issue key (e.g., 'PROJ-123', 'ACV2-642')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
) -> str:
    """Delete an existing Jira issue.

    Args:
        ctx: The FastMCP context.
        issue_key: Jira issue key.

    Returns:
        JSON string indicating success.

    Raises:
        ValueError: If in read-only mode or Jira client unavailable.
    """
    jira = await get_jira_fetcher(ctx)
    deleted = await run_fetcher_call(jira.delete_issue, issue_key)
    result = {"message": f"Issue {issue_key} has been deleted successfully."}
    # The underlying method raises on failure, so if we reach here, it's success.
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "cloud_only", "toolset:jira_issues"},
    annotations={"title": "Move Issue to Project", "destructiveHint": True},
)
@check_write_access
async def move_issue(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description="Jira issue key to move (e.g., 'PROJ-123')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
    target_project_key: Annotated[
        str,
        Field(
            description=(
                "Key of the target project (e.g., 'OTHERPROJ'). "
                "The issue will keep its current issue type and may receive "
                "a new key in the target project."
            ),
            pattern=PROJECT_KEY_PATTERN,
        ),
    ],
) -> str:
    """Move a Jira issue to a different project (Jira Cloud only).

    Uses Jira Cloud's bulk move API to perform a cross-project move.
    The issue keeps its current issue type and may be assigned a new key in the
    target project (e.g., OLDPROJ-123 becomes NEWPROJ-456).

    The move is processed asynchronously on Jira's side; this tool polls
    until confirmed or times out after 30 seconds.

    Args:
        ctx: The FastMCP context.
        issue_key: Jira issue key of the issue to move.
        target_project_key: Key of the target project.

    Returns:
        JSON string representing the moved issue with its new key and project.

    Raises:
        ValueError: If in read-only mode, Jira client unavailable, or the move fails.
        NotImplementedError: If not running on Jira Cloud.
    """
    jira = await get_jira_fetcher(ctx)

    try:
        result = await run_fetcher_call(jira.move_issue, issue_key, target_project_key)
        return json.dumps(
            {
                "message": (
                    f"Issue moved successfully from {issue_key} "
                    f"to project {target_project_key}"
                ),
                "issue": result.to_simplified_dict(),
            },
            indent=2,
            ensure_ascii=False,
        )
    except (NotImplementedError, ValueError):
        raise
    except Exception as e:
        logger.error(
            f"Error moving issue {issue_key} to project {target_project_key}: {str(e)}",
            exc_info=True,
        )
        raise ValueError(f"Failed to move issue {issue_key}: {str(e)}")


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_comments"},
    annotations={"title": "Add Comment", "destructiveHint": False},
)
@check_write_access
async def add_comment(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description="Jira issue key (e.g., 'PROJ-123', 'ACV2-642')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
    body: Annotated[
        str,
        Field(
            description=_body_format(
                "Comment text in Markdown format", "Comment text", brief=True
            ),
            validation_alias=AliasChoices("body", "comment"),
        ),
    ],
    visibility: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Comment visibility as JSON string "
                '(e.g. \'{"type":"group",'
                '"value":"jira-users"}\')'
            )
        ),
    ] = None,
    public: Annotated[
        bool | None,
        Field(
            description=(
                "(Optional) For JSM customer requests. "
                "Set to true for customer-visible comment, "
                "false for internal agent-only comment. Posted "
                "via the ServiceDesk API as a raw string; Jira "
                "Cloud renders it server-side and stores ADF "
                "(markdown observed to render on Cloud, without "
                "the client-side markdown-to-ADF guarantees of "
                "the regular comment path). Cannot be combined "
                "with visibility on a request. On an issue that "
                "is not a JSM customer request (e.g. a plain "
                "Jira Task) an ordinary comment is posted; "
                "false also marks it internal (comment property "
                "sd.public.comment), so it stays internal if the "
                "issue later becomes a request, unless visibility "
                "is also set, which then applies instead. If the issue's "
                "project is listed in JIRA_INTERNAL_ONLY_PROJECTS, "
                "only public=false is accepted on a request — "
                "public=true or omitting this field is rejected; "
                "on a non-request there, public=true is rejected "
                "too and omitting it marks the comment internal."
            )
        ),
    ] = None,
) -> str:
    """Add a comment to a Jira issue.

    Args:
        ctx: The FastMCP context.
        issue_key: Jira issue key.
        body: Comment text, in the markup format the parameter schema states.
        visibility: (Optional) Comment visibility as JSON string.
        public: (Optional) For JSM requests. True = customer-visible,
            False = internal/agent-only. Uses ServiceDesk API; on an
            issue that is not a JSM customer request the ordinary
            comment path is used, with an internal-note property for
            False (and for an omitted value in an internal-only project,
            where True is refused).

    Returns:
        JSON string representing the added comment object.

    Raises:
        ValueError: If in read-only mode, Jira client unavailable, or
            the issue's project is listed in JIRA_INTERNAL_ONLY_PROJECTS
            and public is not exactly False.
    """
    jira = await get_jira_fetcher(ctx)
    visibility_dict = _parse_visibility(visibility)
    # Preserve the tri-state ``public`` value at the MCP boundary (#1726).
    #
    # Rewriting every bare ``public=False`` to ``None`` for projects outside
    # ``JIRA_INTERNAL_ONLY_PROJECTS`` made an explicit internal JSM comment
    # land as customer-visible. Keep ``False`` so ServiceDesk routing can
    # honor it.
    #
    # One compatibility carve-out remains: some MCP clients auto-fill omitted
    # optional booleans as false. When the caller also supplied a real
    # ``visibility`` restriction, that false is treated as an auto-fill and
    # dropped, because the two are mutually exclusive on the ServiceDesk path
    # and restricted ordinary comments must keep working. On a non-request
    # that also drops the internal-note property. An empty ``{}`` restricts
    # nothing, so it keeps the false.
    public_value = public
    if public is False and visibility_dict:
        public_value = None
    result = await run_fetcher_call(
        jira.add_comment, issue_key, body, visibility_dict, public=public_value
    )
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_comments"},
    annotations={"title": "Edit Comment", "destructiveHint": True},
)
@check_write_access
async def edit_comment(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description="Jira issue key (e.g., 'PROJ-123', 'ACV2-642')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
    comment_id: Annotated[
        str,
        Field(description="The ID of the comment to edit", pattern=NUMERIC_ID_PATTERN),
    ],
    body: Annotated[
        str,
        Field(
            description=_body_format(
                "Updated comment text in Markdown format",
                "Updated comment text",
                brief=True,
            )
        ),
    ],
    visibility: Annotated[
        str | None,
        Field(
            description='(Optional) Comment visibility as JSON string (e.g. \'{"type":"group","value":"jira-users"}\')'
        ),
    ] = None,
) -> str:
    """Edit an existing comment on a Jira issue.

    Args:
        ctx: The FastMCP context.
        issue_key: Jira issue key.
        comment_id: The ID of the comment to edit.
        body: Updated comment text, in the markup format the parameter schema states.
        visibility: (Optional) Comment visibility as JSON string.

    Returns:
        JSON string representing the updated comment object.

    Raises:
        ValueError: If in read-only mode, Jira client unavailable, or
            the issue's project is listed in JIRA_INTERNAL_ONLY_PROJECTS
            and the target comment is currently public (customer-visible)
            — editing public comments there is blocked server-side.
    """
    jira = await get_jira_fetcher(ctx)
    visibility_dict = _parse_visibility(visibility)
    result = await run_fetcher_call(
        jira.edit_comment, issue_key, comment_id, body, visibility_dict
    )
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_worklog"},
    annotations={"title": "Add Worklog", "destructiveHint": True},
)
@check_write_access
async def add_worklog(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description="Jira issue key (e.g., 'PROJ-123', 'ACV2-642')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
    time_spent: Annotated[
        str,
        Field(
            description=(
                "Time spent in Jira format. Examples: "
                "'1h 30m' (1 hour and 30 minutes), '1d' (1 day), '30m' (30 minutes), '4h' (4 hours)"
            )
        ),
    ],
    comment: Annotated[
        str | None,
        Field(
            description=_body_format(
                "(Optional) Comment for the worklog in Markdown format",
                "(Optional) Worklog comment",
                brief=True,
            )
        ),
    ] = None,
    started: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Start time in ISO format. If not provided, the current time will be used. "
                "Example: '2023-08-01T12:00:00.000+0000'"
            )
        ),
    ] = None,
    # Add original_estimate and remaining_estimate as per original tool
    original_estimate: Annotated[
        str | None, Field(description="(Optional) New value for the original estimate")
    ] = None,
    remaining_estimate: Annotated[
        str | None, Field(description="(Optional) New value for the remaining estimate")
    ] = None,
) -> str:
    """Add a worklog entry to a Jira issue.

    Args:
        ctx: The FastMCP context.
        issue_key: Jira issue key.
        time_spent: Time spent in Jira format.
        comment: Optional comment, in the markup format the parameter schema states.
        started: Optional start time in ISO format.
        original_estimate: Optional new original estimate.
        remaining_estimate: Optional new remaining estimate.


    Returns:
        JSON string representing the added worklog object.

    Raises:
        ValueError: If in read-only mode or Jira client unavailable.
    """
    jira = await get_jira_fetcher(ctx)
    # add_worklog returns dict
    worklog_result = await run_fetcher_call(
        jira.add_worklog,
        issue_key=issue_key,
        time_spent=time_spent,
        comment=comment,
        started=started,
        original_estimate=original_estimate,
        remaining_estimate=remaining_estimate,
    )
    result = {"message": "Worklog added successfully", "worklog": worklog_result}
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_links"},
    annotations={"title": "Link to Epic", "destructiveHint": True},
)
@check_write_access
async def link_to_epic(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description="The key of the issue to link (e.g., 'PROJ-123', 'ACV2-642')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
    epic_key: Annotated[
        str,
        Field(
            description="The key of the epic to link to (e.g., 'PROJ-456')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
) -> str:
    """Link an existing issue to an epic.

    Args:
        ctx: The FastMCP context.
        issue_key: The key of the issue to link.
        epic_key: The key of the epic to link to.

    Returns:
        JSON string representing the updated issue object.

    Raises:
        ValueError: If in read-only mode or Jira client unavailable.
    """
    jira = await get_jira_fetcher(ctx)
    issue = await run_fetcher_call(jira.link_issue_to_epic, issue_key, epic_key)
    result = {
        "message": f"Issue {issue_key} has been linked to epic {epic_key}.",
        "issue": issue.to_simplified_dict(),
    }
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_links"},
    annotations={"title": "Create Issue Link", "destructiveHint": False},
)
@check_write_access
async def create_issue_link(
    ctx: Context,
    link_type: Annotated[
        str,
        Field(
            description="The type of link to create (e.g., 'Duplicate', 'Blocks', 'Relates to')"
        ),
    ],
    inward_issue_key: Annotated[
        str,
        Field(
            description="The key of the inward issue (e.g., 'PROJ-123', 'ACV2-642')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
    outward_issue_key: Annotated[
        str,
        Field(
            description="The key of the outward issue (e.g., 'PROJ-456')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
    comment: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Comment to add to the link. Rejected when either "
                "linked issue belongs to a project listed in "
                "JIRA_INTERNAL_ONLY_PROJECTS (a link comment may be "
                "customer-visible on JSM and cannot be forced internal): "
                "create the link without a comment, then post an internal note "
                "with jira_add_comment(public=false) on the relevant issue."
            )
        ),
    ] = None,
    comment_visibility: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Visibility settings for the comment as JSON string "
                '(e.g. \'{"type":"group","value":"jira-users"}\')'
            ),
            default=None,
        ),
    ] = None,
) -> str:
    """Create a link between two Jira issues.

    Args:
        ctx: The FastMCP context.
        link_type: The type of link (e.g., 'Blocks').
        inward_issue_key: The key of the source issue.
        outward_issue_key: The key of the target issue.
        comment: Optional comment text.
        comment_visibility: Optional JSON string for comment visibility.

    Returns:
        JSON string indicating success or failure.

    Raises:
        ValueError: If required fields are missing, invalid input, in read-only
            mode, Jira client unavailable, or a comment is included and either
            linked issue's project is listed in JIRA_INTERNAL_ONLY_PROJECTS.
    """
    jira = await get_jira_fetcher(ctx)
    if not all([link_type, inward_issue_key, outward_issue_key]):
        raise ValueError(
            "link_type, inward_issue_key, and outward_issue_key are required."
        )

    visibility_dict = _parse_visibility(comment_visibility, "comment_visibility")

    link_data = {
        "type": {"name": link_type},
        "inwardIssue": {"key": inward_issue_key},
        "outwardIssue": {"key": outward_issue_key},
    }

    if comment:
        comment_obj: dict[str, Any] = {"body": comment}
        if visibility_dict:
            if "type" in visibility_dict and "value" in visibility_dict:
                comment_obj["visibility"] = visibility_dict
            else:
                logger.warning("Invalid comment_visibility dictionary structure.")
        link_data["comment"] = comment_obj

    result = await run_fetcher_call(jira.create_issue_link, link_data)
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_links"},
    annotations={"title": "Create Remote Issue Link", "destructiveHint": False},
)
@check_write_access
async def create_remote_issue_link(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description="The key of the issue to add the link to (e.g., 'PROJ-123', 'ACV2-642')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
    url: Annotated[
        str,
        Field(
            description="The URL to link to (e.g., 'https://example.com/page' or Confluence page URL)"
        ),
    ],
    title: Annotated[
        str,
        Field(
            description="The title/name of the link (e.g., 'Documentation Page', 'Confluence Page')"
        ),
    ],
    summary: Annotated[
        str | None, Field(description="(Optional) Description of the link")
    ] = None,
    relationship: Annotated[
        str | None,
        Field(
            description="(Optional) Relationship description (e.g., 'causes', 'relates to', 'documentation')"
        ),
    ] = None,
    icon_url: Annotated[
        str | None, Field(description="(Optional) URL to a 16x16 icon for the link")
    ] = None,
) -> str:
    """Create a remote issue link (web link or Confluence link) for a Jira issue.

    This tool allows you to add web links and Confluence links to Jira issues.
    The links will appear in the issue's "Links" section and can be clicked to navigate to external resources.

    Args:
        ctx: The FastMCP context.
        issue_key: The key of the issue to add the link to.
        url: The URL to link to (can be any web page or Confluence page).
        title: The title/name that will be displayed for the link.
        summary: Optional description of what the link is for.
        relationship: Optional relationship description.
        icon_url: Optional URL to a 16x16 icon for the link.

    Returns:
        JSON string indicating success or failure.

    Raises:
        ValueError: If required fields are missing, invalid input, in read-only mode, or Jira client unavailable.
    """
    jira = await get_jira_fetcher(ctx)
    if not issue_key:
        raise ValueError("issue_key is required.")
    if not url:
        raise ValueError("url is required.")
    if not title:
        raise ValueError("title is required.")

    # Build the remote link data structure
    link_object = {
        "url": url,
        "title": title,
    }

    if summary:
        link_object["summary"] = summary

    if icon_url:
        link_object["icon"] = {"url16x16": icon_url, "title": title}

    link_data = {"object": link_object}

    if relationship:
        link_data["relationship"] = relationship

    result = await run_fetcher_call(jira.create_remote_issue_link, issue_key, link_data)
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_links"},
    annotations={"title": "Remove Issue Link", "destructiveHint": True},
)
@check_write_access
async def remove_issue_link(
    ctx: Context,
    link_id: Annotated[
        str, Field(description="The ID of the link to remove", pattern=r"^\d+$")
    ],
) -> str:
    """Remove a link between two Jira issues.

    Args:
        ctx: The FastMCP context.
        link_id: The ID of the link to remove.

    Returns:
        JSON string indicating success.

    Raises:
        ValueError: If link_id is missing, in read-only mode, or Jira client unavailable.
    """
    jira = await get_jira_fetcher(ctx)
    if not link_id:
        raise ValueError("link_id is required")

    result = await run_fetcher_call(
        jira.remove_issue_link, link_id
    )  # Returns dict on success
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_transitions"},
    annotations={"title": "Transition Issue", "destructiveHint": True},
)
@check_write_access
async def transition_issue(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description="Jira issue key (e.g., 'PROJ-123', 'ACV2-642')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
    transition_id: Annotated[
        str,
        Field(
            description=(
                "ID or name of the transition to perform (case-insensitive name match, "
                "e.g. 'In Progress', 'Done'). Use the jira_get_transitions tool first to "
                "see the available transitions for the issue. Example values: '11', '21', "
                "'31', 'In Progress'"
            )
        ),
    ],
    fields: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) JSON string of fields to update during the transition. "
                "Some transitions require specific fields to be set (e.g., resolution). "
                'Example: \'{"resolution": {"name": "Fixed"}}\''
            ),
            default=None,
        ),
    ] = None,
    comment: Annotated[
        str | None,
        Field(
            description=(
                _body_format(
                    "(Optional) Comment to add during the transition in Markdown format.",
                    "(Optional) Transition comment",
                    brief=True,
                )
                + " This will be visible in the issue history. "
                "Rejected for projects "
                "listed in JIRA_INTERNAL_ONLY_PROJECTS (a transition comment may be "
                "customer-visible on JSM and cannot be forced internal): transition "
                "without a comment, then post an internal note with "
                "jira_add_comment(public=false). On Jira Cloud, the workflow "
                "transition's screen must include a Comment field; if Jira omits "
                "the comment, add it separately with jira_add_comment."
            ),
        ),
    ] = None,
    update_data: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) JSON string of Jira update operations to include "
                "in the transition. Use this for worklogs and other "
                "transition-time operations. On Jira Cloud, text in "
                "comment bodies and worklog comments is treated as "
                "Markdown and converted to ADF. Example: "
                '\'{"worklog": [{"add": {"timeSpent": "1h"}}]}\''
            ),
        ),
    ] = None,
) -> str:
    """Transition a Jira issue to a new status.

    Args:
        ctx: The FastMCP context.
        issue_key: Jira issue key.
        transition_id: ID or name of the transition.
        fields: Optional JSON string of fields to update during transition.
        comment: Optional transition comment, in the markup format the parameter schema states.
        update_data: Optional JSON string of Jira update operations
            (e.g., worklog) for the transition.

    Returns:
        JSON string representing the updated issue object.

    Raises:
        ValueError: If required fields missing, invalid input, in read-only mode,
            Jira client unavailable, or a comment is provided for an issue whose
            project is listed in JIRA_INTERNAL_ONLY_PROJECTS.
    """
    jira = await get_jira_fetcher(ctx)
    if not issue_key or not transition_id:
        raise ValueError("issue_key and transition_id are required.")

    # Parse fields from JSON string
    update_fields = _parse_additional_fields(fields, param_name="fields")
    # Parse update_data from JSON string
    update_ops = (
        _parse_additional_fields(update_data, param_name="update_data")
        if update_data
        else None
    )

    available_transitions = await run_fetcher_call(
        jira.get_available_transitions, issue_key
    )
    resolved_transition_id = resolve_transition(available_transitions, transition_id)

    issue = await run_fetcher_call(
        jira.transition_issue,
        issue_key=issue_key,
        transition_id=resolved_transition_id,
        fields=update_fields,
        comment=comment,
        update_data=update_ops,
    )

    result = {
        "message": f"Issue {issue_key} transitioned successfully",
        "issue": issue.to_simplified_dict() if issue else None,
    }
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_agile"},
    annotations={"title": "Create Sprint", "destructiveHint": False},
)
@check_write_access
async def create_sprint(
    ctx: Context,
    board_id: Annotated[str, Field(description="The id of board (e.g., '1000')")],
    name: Annotated[str, Field(description="Name of the sprint (e.g., 'Sprint 1')")],
    start_date: Annotated[
        str, Field(description="Start time for sprint (ISO 8601 format)")
    ],
    end_date: Annotated[
        str, Field(description="End time for sprint (ISO 8601 format)")
    ],
    goal: Annotated[
        str | None, Field(description="(Optional) Goal of the sprint")
    ] = None,
) -> str:
    """Create Jira sprint for a board.

    Args:
        ctx: The FastMCP context.
        board_id: Board ID.
        name: Sprint name.
        start_date: Start date (ISO format).
        end_date: End date (ISO format).
        goal: Optional sprint goal.

    Returns:
        JSON string representing the created sprint object.

    Raises:
        ValueError: If in read-only mode or Jira client unavailable.
    """
    jira = await get_jira_fetcher(ctx)
    sprint = await run_fetcher_call(
        jira.create_sprint,
        board_id=board_id,
        sprint_name=name,
        start_date=start_date,
        end_date=end_date,
        goal=goal,
    )
    return json.dumps(sprint.to_simplified_dict(), indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_agile"},
    annotations={"title": "Update Sprint", "destructiveHint": True},
)
@check_write_access
async def update_sprint(
    ctx: Context,
    sprint_id: Annotated[str, Field(description="The id of sprint (e.g., '10001')")],
    name: Annotated[
        str | None, Field(description="(Optional) New name for the sprint")
    ] = None,
    state: Annotated[
        str | None,
        Field(description="(Optional) New state for the sprint (future|active|closed)"),
    ] = None,
    start_date: Annotated[
        str | None, Field(description="(Optional) New start date for the sprint")
    ] = None,
    end_date: Annotated[
        str | None, Field(description="(Optional) New end date for the sprint")
    ] = None,
    goal: Annotated[
        str | None, Field(description="(Optional) New goal for the sprint")
    ] = None,
) -> str:
    """Update jira sprint.

    Args:
        ctx: The FastMCP context.
        sprint_id: The ID of the sprint.
        name: Optional new name.
        state: Optional new state (future|active|closed).
        start_date: Optional new start date.
        end_date: Optional new end date.
        goal: Optional new goal.

    Returns:
        JSON string representing the updated sprint object or an error message.

    Raises:
        ValueError: If in read-only mode or Jira client unavailable.
    """
    jira = await get_jira_fetcher(ctx)
    sprint = await run_fetcher_call(
        jira.update_sprint,
        sprint_id=sprint_id,
        sprint_name=name,
        state=state,
        start_date=start_date,
        end_date=end_date,
        goal=goal,
    )

    if sprint is None:
        error_payload = {
            "error": f"Failed to update sprint {sprint_id}. Check logs for details."
        }
        return json.dumps(error_payload, indent=2, ensure_ascii=False)
    else:
        return json.dumps(sprint.to_simplified_dict(), indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_agile"},
    annotations={"title": "Add Issues to Sprint", "destructiveHint": True},
)
@check_write_access
async def add_issues_to_sprint(
    ctx: Context,
    sprint_id: Annotated[str, Field(description="Sprint ID to add issues to")],
    issue_keys: Annotated[
        str,
        Field(description="Comma-separated issue keys (e.g., 'PROJ-1,PROJ-2')"),
    ],
) -> str:
    """Add issues to a Jira sprint.

    Args:
        ctx: The FastMCP context.
        sprint_id: The ID of the sprint.
        issue_keys: Comma-separated issue keys.

    Returns:
        JSON string with success message.

    Raises:
        ValueError: If in read-only mode or Jira client unavailable.
    """
    jira = await get_jira_fetcher(ctx)
    keys_list = [k.strip() for k in issue_keys.split(",") if k.strip()]
    await run_fetcher_call(jira.add_issues_to_sprint, sprint_id, keys_list)
    result = {
        "message": f"Successfully added {len(keys_list)} issue(s) to sprint",
        "sprint_id": sprint_id,
        "issue_keys": keys_list,
    }
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_agile"},
    annotations={"title": "Move Issues to Backlog", "readOnlyHint": False},
)
@check_write_access
async def move_issues_to_backlog(
    ctx: Context,
    issue_keys: Annotated[
        str,
        Field(description="Comma-separated issue keys (e.g., 'PROJ-1,PROJ-2')"),
    ],
) -> str:
    """Move issues to the backlog, removing them from any sprint.

    Args:
        ctx: The FastMCP context.
        issue_keys: Comma-separated issue keys.

    Returns:
        JSON string with success message.

    Raises:
        ValueError: If in read-only mode or Jira client unavailable.
    """
    jira = await get_jira_fetcher(ctx)
    keys_list = [k.strip() for k in issue_keys.split(",") if k.strip()]
    await run_fetcher_call(jira.move_issues_to_backlog, keys_list)
    result = {
        "message": f"Successfully moved {len(keys_list)} issue(s) to backlog",
        "issue_keys": keys_list,
    }
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_projects"},
    annotations={"title": "Get Project Issue Types", "readOnlyHint": True},
)
async def get_project_issue_types(
    ctx: Context,
    project_key: Annotated[
        str,
        Field(
            description="Jira project key (e.g., 'PROJ', 'JTEST')",
            pattern=PROJECT_KEY_PATTERN,
        ),
    ],
) -> str:
    """Get available issue types for a Jira project.

    Returns the list of issue types (Bug, Task, Story, Epic, etc.) that can
    be created in the specified project. Use the returned issue type IDs with
    get_create_fields to discover what fields each type requires.

    Args:
        ctx: The FastMCP context.
        project_key: The project key.

    Returns:
        JSON string with list of issue types (id, name, description, subtask).
    """
    jira = await get_jira_fetcher(ctx)
    issue_types = []
    for issue_type in await run_fetcher_call(jira.get_project_issue_types, project_key):
        issue_type_id = issue_type.get("id")
        compact_type = {
            "id": str(issue_type_id) if issue_type_id is not None else "",
            "name": issue_type.get("name", ""),
            "description": issue_type.get("description"),
            "subtask": bool(issue_type.get("subtask", False)),
        }
        untranslated_name = issue_type.get("untranslatedName")
        if untranslated_name:
            compact_type["untranslated_name"] = untranslated_name
        issue_types.append(compact_type)
    return json.dumps(issue_types, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_projects"},
    annotations={"title": "Get Create Fields", "readOnlyHint": True},
)
async def get_create_fields(
    ctx: Context,
    project_key: Annotated[
        str,
        Field(
            description="Jira project key (e.g., 'PROJ', 'JTEST')",
            pattern=PROJECT_KEY_PATTERN,
        ),
    ],
    issue_type_id: Annotated[
        str,
        Field(
            description=(
                "The issue type ID (from get_project_issue_types). "
                "Example: '10002' for Task."
            ),
            pattern=NUMERIC_ID_PATTERN,
        ),
    ],
) -> str:
    """Get fields available for creating an issue of a specific type.

    Returns all fields (required and optional) for the given project and
    issue type, including field names, IDs, whether they're required, and
    their schema. Use jira_get_field_options when a returned field needs its
    allowed values.

    Args:
        ctx: The FastMCP context.
        project_key: The project key.
        issue_type_id: The issue type ID.

    Returns:
        JSON string with list of field metadata (field_id, name, required, schema).
    """
    jira = await get_jira_fetcher(ctx)
    fields = []
    for field in await run_fetcher_call(
        jira.get_create_fields, project_key, issue_type_id
    ):
        field_id = field.get("fieldId") or field.get("key")
        fields.append(
            {
                "field_id": field_id,
                "name": field.get("name", ""),
                "required": bool(field.get("required", False)),
                "schema": field.get("schema") or {},
            }
        )
    return json.dumps(fields, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_projects"},
    annotations={"title": "Get Project Versions", "readOnlyHint": True},
)
async def get_project_versions(
    ctx: Context,
    project_key: Annotated[
        str,
        Field(
            description="Jira project key (e.g., 'PROJ', 'ACV2')",
            pattern=PROJECT_KEY_PATTERN,
        ),
    ],
) -> str:
    """Get all fix versions for a specific Jira project."""
    jira = await get_jira_fetcher(ctx)
    versions = await run_fetcher_call(jira.get_project_versions, project_key)
    return json.dumps(versions, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_projects"},
    annotations={"title": "Get Project Components", "readOnlyHint": True},
)
async def get_project_components(
    ctx: Context,
    project_key: Annotated[
        str,
        Field(
            description="Jira project key (e.g., 'PROJ', 'ACV2')",
            pattern=PROJECT_KEY_PATTERN,
        ),
    ],
) -> str:
    """Get all components for a specific Jira project."""
    jira = await get_jira_fetcher(ctx)
    components = await run_fetcher_call(jira.get_project_components, project_key)
    return json.dumps(components, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_projects"},
    annotations={"title": "Get All Projects", "readOnlyHint": True},
)
async def get_all_projects(
    ctx: Context,
    include_archived: Annotated[
        bool,
        Field(
            description="Whether to include archived projects in the results",
            default=False,
        ),
    ] = False,
) -> str:
    """Get all Jira projects accessible to the current user.

    Args:
        ctx: The FastMCP context.
        include_archived: Whether to include archived projects.

    Returns:
        JSON string representing a list of project objects accessible to the user.
        Project keys are always returned in uppercase.
        If JIRA_PROJECTS_FILTER is configured, only returns projects matching those keys.

    Raises:
        ValueError: If the Jira client is not configured or available.
    """
    try:
        jira = await get_jira_fetcher(ctx)
        projects = await run_fetcher_call(
            jira.get_all_projects, include_archived=include_archived
        )
    except (MCPAtlassianAuthenticationError, HTTPError, OSError, ValueError) as e:
        error_message = ""
        log_level = logging.ERROR
        if isinstance(e, MCPAtlassianAuthenticationError):
            error_message = f"Authentication/Permission Error: {str(e)}"
        elif isinstance(e, OSError | HTTPError):
            error_message = f"Network or API Error: {str(e)}"
        elif isinstance(e, ValueError):
            error_message = f"Configuration Error: {str(e)}"

        error_result = {
            "success": False,
            "error": error_message,
        }
        logger.log(log_level, f"get_all_projects failed: {error_message}")
        return json.dumps(error_result, indent=2, ensure_ascii=False)

    # Ensure all project keys are uppercase
    for project in projects:
        if "key" in project:
            project["key"] = project["key"].upper()

    # Apply project filter if configured
    if jira.config.projects_filter:
        # Split projects filter by commas and handle possible whitespace
        allowed_project_keys = {
            p.strip().upper() for p in jira.config.projects_filter.split(",")
        }
        projects = [
            project
            for project in projects
            if project.get("key") in allowed_project_keys
        ]

    return json.dumps(projects, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_projects"},
    annotations={"title": "Search Projects", "readOnlyHint": True},
)
async def search_projects(
    ctx: Context,
    query: Annotated[
        str,
        Field(
            description="Name or key prefix to search for",
        ),
    ],
    max_results: Annotated[
        int,
        Field(
            description="Maximum number of results to return",
            default=20,
            ge=1,
            le=50,
        ),
    ] = 20,
    current_project_ids: Annotated[
        str | None,
        Field(
            description=("Comma-separated list of project IDs to exclude from results"),
            default=None,
        ),
    ] = None,
) -> str:
    """Search for Jira projects by name or key prefix.

    Uses the projects picker endpoint to return a ranked list of matching
    projects without fetching every visible project on the instance.

    Args:
        ctx: The FastMCP context.
        query: Name or key prefix to search for.
        max_results: Maximum number of results to return.
        current_project_ids: Comma-separated project IDs to exclude.

    Returns:
        JSON string representing a list of matching project objects.
        Project keys are always returned in uppercase.
        If JIRA_PROJECTS_FILTER is configured, only returns projects matching those keys.
    """
    try:
        jira = await get_jira_fetcher(ctx)

        # Parse comma-separated project IDs into list
        parsed_ids: list[str] | None = None
        if current_project_ids:
            parsed_ids = [
                pid.strip() for pid in current_project_ids.split(",") if pid.strip()
            ]

        projects = await run_fetcher_call(
            jira.search_projects,
            query=query,
            max_results=max_results,
            current_project_ids=parsed_ids,
        )
    except (MCPAtlassianAuthenticationError, HTTPError, OSError, ValueError) as e:
        error_message = ""
        log_level = logging.ERROR
        if isinstance(e, MCPAtlassianAuthenticationError):
            error_message = f"Authentication/Permission Error: {str(e)}"
        elif isinstance(e, OSError | HTTPError):
            error_message = f"Network or API Error: {str(e)}"
        elif isinstance(e, ValueError):
            error_message = f"Configuration Error: {str(e)}"

        error_result = {
            "success": False,
            "error": error_message,
        }
        logger.log(log_level, f"search_projects failed: {error_message}")
        return json.dumps(error_result, indent=2, ensure_ascii=False)

    # Ensure all project keys are uppercase
    for project in projects:
        if "key" in project:
            project["key"] = project["key"].upper()

    return json.dumps(projects, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_projects"},
    annotations={"title": "Get Project Fields", "readOnlyHint": True},
)
async def get_project_fields(
    ctx: Context,
    project_key: Annotated[
        str,
        Field(description="The project key, e.g. 'PROJ'."),
    ],
) -> str:
    """Get the fields available on issues of a project (the create schema),
    deduplicated across the project's issue types — i.e. which fields tickets in
    this project have, regardless of whether they are filled.

    Args:
        ctx: The FastMCP context.
        project_key: The project key.

    Returns:
        JSON string with a list of fields: each {field_id, name, required,
        schema_type, custom, issue_types}. Empty list if none / on error.

    Raises:
        ValueError: If the Jira client is not configured or available.
    """
    try:
        jira = await get_jira_fetcher(ctx)
        fields = await run_fetcher_call(jira.get_project_fields, project_key)
    except (MCPAtlassianAuthenticationError, HTTPError, OSError, ValueError) as e:
        error_message = ""
        log_level = logging.ERROR
        if isinstance(e, MCPAtlassianAuthenticationError):
            error_message = f"Authentication/Permission Error: {str(e)}"
        elif isinstance(e, OSError | HTTPError):
            error_message = f"Network or API Error: {str(e)}"
        elif isinstance(e, ValueError):
            error_message = f"Configuration Error: {str(e)}"
        logger.log(
            log_level, f"get_project_fields failed for '{project_key}': {error_message}"
        )
        return json.dumps(
            {"success": False, "error": error_message, "project_key": project_key},
            indent=2,
            ensure_ascii=False,
        )
    return json.dumps(fields, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_service_desk"},
    annotations={
        "title": "Get Service Desk For Project",
        "readOnlyHint": True,
    },
)
async def get_service_desk_for_project(
    ctx: Context,
    project_key: Annotated[
        str,
        Field(
            description="Jira project key (e.g., 'SUP')",
            pattern=PROJECT_KEY_PATTERN,
        ),
    ],
) -> str:
    """
    Get the Jira Service Desk associated with a project key.

    Server/Data Center only. Not available on Jira Cloud.

    Args:
        ctx: The FastMCP context.
        project_key: Jira project key.

    Returns:
        JSON string with project key and service desk data (or null if not found).

    Raises:
        NotImplementedError: If connected to Jira Cloud (Server/DC only).
    """
    jira = await get_jira_fetcher(ctx)
    service_desk = await run_fetcher_call(
        jira.get_service_desk_for_project, project_key=project_key
    )
    result = {
        "project_key": project_key.upper(),
        "service_desk": service_desk.to_simplified_dict() if service_desk else None,
    }
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_service_desk"},
    annotations={"title": "Get Service Desk Queues", "readOnlyHint": True},
)
async def get_service_desk_queues(
    ctx: Context,
    service_desk_id: Annotated[
        str,
        Field(description="Service desk ID (e.g., '4')"),
    ],
    start_at: Annotated[
        int,
        Field(description="Starting index for pagination (0-based)", default=0, ge=0),
    ] = 0,
    limit: Annotated[
        int,
        Field(description="Maximum number of results (1-50)", default=50, ge=1, le=50),
    ] = 50,
) -> str:
    """
    Get queues for a Jira Service Desk.

    Server/Data Center only. Not available on Jira Cloud.

    Args:
        ctx: The FastMCP context.
        service_desk_id: Service desk ID.
        start_at: Starting index for pagination.
        limit: Maximum number of queues to return.

    Returns:
        JSON string with queue list and pagination metadata.

    Raises:
        NotImplementedError: If connected to Jira Cloud (Server/DC only).
    """
    jira = await get_jira_fetcher(ctx)
    result = await run_fetcher_call(
        jira.get_service_desk_queues,
        service_desk_id=service_desk_id,
        start_at=start_at,
        limit=limit,
        include_count=True,
    )
    return json.dumps(result.to_simplified_dict(), indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_service_desk"},
    annotations={"title": "Get Queue Issues", "readOnlyHint": True},
)
async def get_queue_issues(
    ctx: Context,
    service_desk_id: Annotated[
        str,
        Field(description="Service desk ID (e.g., '4')"),
    ],
    queue_id: Annotated[
        str,
        Field(description="Queue ID (e.g., '47')", pattern=NUMERIC_ID_PATTERN),
    ],
    start_at: Annotated[
        int,
        Field(description="Starting index for pagination (0-based)", default=0, ge=0),
    ] = 0,
    limit: Annotated[
        int,
        Field(description="Maximum number of results (1-50)", default=50, ge=1),
    ] = 50,
) -> str:
    """
    Get issues from a Jira Service Desk queue.

    Server/Data Center only. Not available on Jira Cloud.

    Args:
        ctx: The FastMCP context.
        service_desk_id: Service desk ID.
        queue_id: Queue ID.
        start_at: Starting index for pagination.
        limit: Maximum number of issues to return.

    Returns:
        JSON string with queue metadata, issues, and pagination metadata.

    Raises:
        NotImplementedError: If connected to Jira Cloud (Server/DC only).
    """
    jira = await get_jira_fetcher(ctx)
    result = await run_fetcher_call(
        jira.get_queue_issues,
        service_desk_id=service_desk_id,
        queue_id=queue_id,
        start_at=start_at,
        limit=limit,
    )
    return json.dumps(result.to_simplified_dict(), indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_service_desk"},
    annotations={"title": "Get Request Types", "readOnlyHint": True},
)
async def get_request_types(
    ctx: Context,
    service_desk_id: Annotated[
        str,
        Field(description="Service desk ID (e.g., '4')"),
    ],
    start_at: Annotated[
        int,
        Field(description="Starting index for pagination (0-based)", default=0, ge=0),
    ] = 0,
    limit: Annotated[
        int,
        Field(description="Maximum number of results (1-50)", default=50, ge=1, le=50),
    ] = 50,
) -> str:
    """Get request types for a Jira Service Management service desk.

    Args:
        ctx: The FastMCP context.
        service_desk_id: Service desk ID.
        start_at: Starting index for pagination.
        limit: Maximum number of request types to return.

    Returns:
        JSON string with request types and pagination metadata.
    """
    jira = await get_jira_fetcher(ctx)
    result = await run_fetcher_call(
        jira.get_request_types,
        service_desk_id=service_desk_id,
        start_at=start_at,
        limit=limit,
    )
    return json.dumps(result.to_simplified_dict(), indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_service_desk"},
    annotations={"title": "Get Request Type Fields", "readOnlyHint": True},
)
async def get_request_type_fields(
    ctx: Context,
    service_desk_id: Annotated[
        str,
        Field(description="Service desk ID (e.g., '4')"),
    ],
    request_type_id: Annotated[
        str,
        Field(description="Request type ID (e.g., '23')", pattern=NUMERIC_ID_PATTERN),
    ],
) -> str:
    """Get field definitions for a Jira Service Management request type.

    Args:
        ctx: The FastMCP context.
        service_desk_id: Service desk ID.
        request_type_id: Request type ID.

    Returns:
        JSON string with request type field definitions.
    """
    jira = await get_jira_fetcher(ctx)
    result = await run_fetcher_call(
        jira.get_request_type_fields,
        service_desk_id=service_desk_id,
        request_type_id=request_type_id,
    )
    return json.dumps(result.to_simplified_dict(), indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_service_desk"},
    annotations={"title": "Create Customer Request", "destructiveHint": True},
)
@check_write_access
async def create_customer_request(
    ctx: Context,
    service_desk_id: Annotated[
        str,
        Field(description="Service desk ID (e.g., '4')"),
    ],
    request_type_id: Annotated[
        str,
        Field(description="Request type ID (e.g., '23')", pattern=NUMERIC_ID_PATTERN),
    ],
    request_field_values: Annotated[
        str,
        Field(
            description=(
                "JSON string of request field values keyed by field ID. Examples:\n"
                '- Summary and description: {"summary": "Access issue", "description": "Cannot log in"}\n'
                '- Multi-value field: {"customfield_10001": ["alice", "bob"]}'
            )
        ),
    ],
    raise_on_behalf_of: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Jira user identifier for raiseOnBehalfOf. "
                "For Server/DC this is typically username or key; for Cloud use the identifier expected by your JSM instance."
            ),
            default=None,
        ),
    ] = None,
    request_participants: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) JSON array string or comma-separated list of request participants. "
                'Examples: ["user1","user2"] or "user1,user2"'
            ),
            default=None,
        ),
    ] = None,
    attachments: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) JSON array string of files to attach to the created request. "
                "Each object must contain 'filename', 'mime_type', and base64-encoded 'base64' content. "
                'Example: [{"filename": "log.txt", "mime_type": "text/plain", "base64": "aGVsbG8="}]'
            ),
            default=None,
        ),
    ] = None,
    strict_on_behalf: Annotated[
        bool,
        Field(
            description=(
                "If true, fail immediately when raiseOnBehalfOf cannot be applied. "
                "If false, retry without raiseOnBehalfOf and return a fallback warning."
            ),
            default=False,
        ),
    ] = False,
) -> str:
    """Create a Jira Service Management customer request.

    Args:
        ctx: The FastMCP context.
        service_desk_id: Service desk ID.
        request_type_id: Request type ID.
        request_field_values: JSON string of request field values keyed by field ID.
        raise_on_behalf_of: Optional Jira user identifier for raiseOnBehalfOf.
        request_participants: Optional JSON array string or comma-separated list.
        attachments: Optional JSON array string of base64-encoded files to attach.
        strict_on_behalf: Whether to fail instead of retrying without on-behalf mode.

    Returns:
        JSON string representing the created customer request.
    """
    jira = await get_jira_fetcher(ctx)
    parsed_field_values = _parse_request_field_values(request_field_values)
    parsed_request_participants = _parse_request_participants(request_participants)
    parsed_attachments = _parse_attachments(attachments)

    result = await run_fetcher_call(
        jira.create_customer_request,
        service_desk_id=service_desk_id,
        request_type_id=request_type_id,
        request_field_values=parsed_field_values,
        raise_on_behalf_of=raise_on_behalf_of,
        request_participants=parsed_request_participants,
        attachments=parsed_attachments,
        strict_on_behalf=strict_on_behalf,
    )
    return json.dumps(result.to_simplified_dict(), indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_projects"},
    annotations={"title": "Create Version", "destructiveHint": False},
)
@check_write_access
async def create_version(
    ctx: Context,
    project_key: Annotated[
        str,
        Field(
            description="Jira project key (e.g., 'PROJ', 'ACV2')",
            pattern=PROJECT_KEY_PATTERN,
        ),
    ],
    name: Annotated[str, Field(description="Name of the version")],
    start_date: Annotated[
        str | None, Field(description="Start date (YYYY-MM-DD)", default=None)
    ] = None,
    release_date: Annotated[
        str | None, Field(description="Release date (YYYY-MM-DD)", default=None)
    ] = None,
    description: Annotated[
        str | None, Field(description="Description of the version", default=None)
    ] = None,
) -> str:
    """Create a new fix version in a Jira project.

    Args:
        ctx: The FastMCP context.
        project_key: The project key.
        name: Name of the version.
        start_date: Start date (optional).
        release_date: Release date (optional).
        description: Description (optional).

    Returns:
        JSON string of the created version object.
    """
    jira = await get_jira_fetcher(ctx)
    try:
        version = await run_fetcher_call(
            jira.create_project_version,
            project_key=project_key,
            name=name,
            start_date=start_date,
            release_date=release_date,
            description=description,
        )
        return json.dumps(version, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(
            f"Error creating version in project {project_key}: {str(e)}", exc_info=True
        )
        return json.dumps(
            {"success": False, "error": str(e)}, indent=2, ensure_ascii=False
        )


@jira_mcp.tool(
    name="batch_create_versions",
    tags={"jira", "write", "toolset:jira_projects"},
    annotations={"title": "Batch Create Versions", "destructiveHint": False},
)
@check_write_access
async def batch_create_versions(
    ctx: Context,
    project_key: Annotated[
        str,
        Field(
            description="Jira project key (e.g., 'PROJ', 'ACV2')",
            pattern=PROJECT_KEY_PATTERN,
        ),
    ],
    versions: Annotated[
        str,
        Field(
            description=(
                "JSON array of version objects. Each object should contain:\n"
                "- name (required): Name of the version\n"
                "- startDate (optional): Start date (YYYY-MM-DD)\n"
                "- releaseDate (optional): Release date (YYYY-MM-DD)\n"
                "- description (optional): Description of the version\n"
                "Example: [\n"
                '  {"name": "v1.0", "startDate": "2025-01-01", "releaseDate": "2025-02-01", "description": "First release"},\n'
                '  {"name": "v2.0"}\n'
                "]"
            )
        ),
    ],
) -> str:
    """Batch create multiple versions in a Jira project.

    Args:
        ctx: The FastMCP context.
        project_key: The project key.
        versions: JSON array string of version objects.

    Returns:
        JSON array of results, each with success flag, version or error.
    """
    jira = await get_jira_fetcher(ctx)
    try:
        version_list = json.loads(versions)
        if not isinstance(version_list, list):
            raise ValueError("Input 'versions' must be a JSON array string.")
    except json.JSONDecodeError:
        raise ValueError("Invalid JSON in versions")
    except Exception as e:
        raise ValueError(f"Invalid input for versions: {e}") from e

    results = []
    if not version_list:
        return json.dumps(results, indent=2, ensure_ascii=False)

    for idx, v in enumerate(version_list):
        # Defensive: ensure v is a dict and has a name
        if not isinstance(v, dict) or not v.get("name"):
            results.append(
                {
                    "success": False,
                    "error": f"Item {idx}: Each version must be an object with at least a 'name' field.",
                }
            )
            continue
        try:
            version = await run_fetcher_call(
                jira.create_project_version,
                project_key=project_key,
                name=v["name"],
                start_date=v.get("startDate"),
                release_date=v.get("releaseDate"),
                description=v.get("description"),
            )
            results.append({"success": True, "version": version})
        except Exception as e:
            logger.error(
                f"Error creating version in batch for project {project_key}: {str(e)}",
                exc_info=True,
            )
            results.append({"success": False, "error": str(e), "input": v})
    return json.dumps(results, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_projects"},
    annotations={"title": "Update Version", "destructiveHint": True},
)
@check_write_access
async def update_version(
    ctx: Context,
    version_id: Annotated[
        str,
        Field(
            description="Numeric ID of the version to update (e.g. '10001')",
            pattern=NUMERIC_ID_PATTERN,
        ),
    ],
    name: Annotated[
        str | None, Field(description="New name for the version", default=None)
    ] = None,
    description: Annotated[
        str | None,
        Field(description="New description for the version", default=None),
    ] = None,
    start_date: Annotated[
        str | None,
        Field(description="New start date (YYYY-MM-DD)", default=None),
    ] = None,
    release_date: Annotated[
        str | None,
        Field(description="New release date (YYYY-MM-DD)", default=None),
    ] = None,
    archived: Annotated[
        bool | None,
        Field(description="Set archived flag (true to archive)", default=None),
    ] = None,
    released: Annotated[
        bool | None,
        Field(description="Set released flag (true to mark released)", default=None),
    ] = None,
) -> str:
    """Update an existing fix version in a Jira project.

    Only fields explicitly provided are modified; other attributes of the
    version are left untouched. Useful for archiving/unarchiving versions,
    renaming, or shifting release dates without recreating them.

    Args:
        ctx: The FastMCP context.
        version_id: Numeric ID of the version to update.
        name: New name (optional).
        description: New description (optional).
        start_date: New start date YYYY-MM-DD (optional).
        release_date: New release date YYYY-MM-DD (optional).
        archived: Archived flag (optional).
        released: Released flag (optional).

    Returns:
        JSON string of the updated version object.
    """
    jira = await get_jira_fetcher(ctx)
    try:
        version = await run_fetcher_call(
            jira.update_project_version,
            version_id=version_id,
            name=name,
            description=description,
            start_date=start_date,
            release_date=release_date,
            archived=archived,
            released=released,
        )
        return json.dumps(version, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(f"Error updating version {version_id}: {str(e)}", exc_info=True)
        return json.dumps(
            {"success": False, "error": str(e)}, indent=2, ensure_ascii=False
        )


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_forms"},
    annotations={"title": "Get Issue Forms", "readOnlyHint": True},
)
async def get_issue_proforma_forms(
    ctx: Context,
    issue_key: Annotated[str, Field(description="Jira issue key (e.g., 'PROJ-123')")],
) -> str:
    """
    Get all ProForma forms associated with a Jira issue.

    Uses the new Jira Forms REST API. Form IDs are returned as UUIDs.

    Args:
        ctx: The FastMCP context.
        issue_key: The issue key to get forms for.

    Returns:
        JSON string representing the list of ProForma forms, or an error object if failed.
    """
    jira = await get_jira_fetcher(ctx)
    try:
        forms = await run_fetcher_call(jira.get_issue_forms, issue_key)
        forms_data = [form.to_simplified_dict() for form in forms]
        response_data = {"success": True, "forms": forms_data, "count": len(forms)}
    except Exception as e:
        error_message = ""
        log_level = logging.ERROR
        if isinstance(e, ValueError) and "not found" in str(e).lower():
            log_level = logging.WARNING
            error_message = str(e)
        elif isinstance(e, MCPAtlassianAuthenticationError):
            error_message = f"Authentication/Permission Error: {str(e)}"
        elif isinstance(e, OSError | HTTPError):
            error_message = f"Network or API Error: {str(e)}"
        else:
            error_message = (
                "An unexpected error occurred while fetching ProForma forms."
            )
            logger.exception(
                f"Unexpected error in get_issue_proforma_forms for '{issue_key}':"
            )
        error_result = {
            "success": False,
            "error": str(e),
            "issue_key": issue_key,
        }
        logger.log(
            log_level,
            f"get_issue_proforma_forms failed for '{issue_key}': {error_message}",
        )
        response_data = error_result
    return json.dumps(response_data, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_forms"},
    annotations={"title": "Get Form Details", "readOnlyHint": True},
)
async def get_proforma_form_details(
    ctx: Context,
    issue_key: Annotated[str, Field(description="Jira issue key (e.g., 'PROJ-123')")],
    form_id: Annotated[
        str,
        Field(
            description="ProForma form UUID (e.g., '1946b8b7-8f03-4dc0-ac2d-5fac0d960c6a')"
        ),
    ],
) -> str:
    """
    Get detailed information about a specific ProForma form.

    Uses the new Jira Forms REST API. Returns form details including ADF design structure.

    Args:
        ctx: The FastMCP context.
        issue_key: The issue key containing the form.
        form_id: The form UUID identifier.

    Returns:
        JSON string representing the ProForma form details, or an error object if failed.
    """
    jira = await get_jira_fetcher(ctx)
    try:
        form = await run_fetcher_call(jira.get_form_details, issue_key, form_id)
        if form is None:
            response_data = {
                "success": False,
                "error": f"Form {form_id} not found for issue {issue_key}",
                "issue_key": issue_key,
                "form_id": form_id,
            }
        else:
            response_data = {"success": True, "form": form.to_simplified_dict()}
    except Exception as e:
        error_message = ""
        log_level = logging.ERROR
        if isinstance(e, ValueError) and "not found" in str(e).lower():
            log_level = logging.WARNING
            error_message = str(e)
        elif isinstance(e, MCPAtlassianAuthenticationError):
            error_message = f"Authentication/Permission Error: {str(e)}"
        elif isinstance(e, OSError | HTTPError):
            error_message = f"Network or API Error: {str(e)}"
        else:
            error_message = (
                "An unexpected error occurred while fetching ProForma form details."
            )
            logger.exception(
                f"Unexpected error in get_proforma_form_details for '{issue_key}/{form_id}':"
            )
        error_result = {
            "success": False,
            "error": str(e),
            "issue_key": issue_key,
            "form_id": form_id,
        }
        logger.log(
            log_level,
            f"get_proforma_form_details failed for '{issue_key}/{form_id}': {error_message}",
        )
        response_data = error_result
    return json.dumps(response_data, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "write", "toolset:jira_forms"},
    annotations={"title": "Update Form Answers", "destructiveHint": True},
)
@check_write_access
async def update_proforma_form_answers(
    ctx: Context,
    issue_key: Annotated[str, Field(description="Jira issue key (e.g., 'PROJ-123')")],
    form_id: Annotated[
        str,
        Field(
            description="ProForma form UUID (e.g., '1946b8b7-8f03-4dc0-ac2d-5fac0d960c6a')"
        ),
    ],
    answers: Annotated[
        list[dict],
        Field(
            description="List of answer objects. Each answer must have: questionId (string), type (TEXT/NUMBER/SELECT/etc), value (any)"
        ),
    ],
) -> str:
    """
    Update form field answers using the Jira Forms REST API.

    This is the primary method for updating form data. Each answer object
    must specify the question ID, answer type, and value.

    **⚠️ KNOWN LIMITATION - DATETIME fields:**
    The Jira Forms API does NOT properly preserve time components in DATETIME fields.
    Only the date portion is stored; times are reset to midnight (00:00:00).

    **Workaround for DATETIME fields:**
    Use jira_update_issue to directly update the underlying custom fields instead:
    1. Get the custom field ID from the form details (question's "jiraField" property)
    2. Use jira_update_issue with fields like: {"customfield_XXXXX": "2026-01-09T11:50:00-08:00"}

    Example:
    ```python
    # Instead of updating via form (loses time):
    # jira_update_proforma_form_answers(issue_key, form_id, [{"questionId": "91", "type": "DATETIME", "value": "..."}])

    # Use direct field update (preserves time):
    jira_update_issue(issue_key, {"customfield_10542": "2026-01-09T11:50:00-08:00"})
    ```

    **Automatic DateTime Conversion:**
    For DATE and DATETIME fields, you can provide values as:
    - ISO 8601 strings (e.g., "2024-12-17T19:00:00Z", "2024-12-17")
    - Unix timestamps in milliseconds (e.g., 1734465600000)

    The tool automatically converts ISO 8601 strings to Unix timestamps.

    Example answers:
    [
        {"questionId": "q1", "type": "TEXT", "value": "Updated description"},
        {"questionId": "q2", "type": "SELECT", "value": "Product A"},
        {"questionId": "q3", "type": "NUMBER", "value": 42},
        {"questionId": "q4", "type": "DATE", "value": "2024-12-17"}
    ]

    Common answer types:
    - TEXT: String values
    - NUMBER: Numeric values
    - DATE: Date values (ISO 8601 string or Unix timestamp in ms)
    - DATETIME: DateTime values - ⚠️ USE WORKAROUND ABOVE
    - SELECT: Single selection from options
    - MULTI_SELECT: Multiple selections (value as list)
    - CHECKBOX: Boolean values

    Args:
        ctx: The FastMCP context.
        issue_key: The issue key containing the form.
        form_id: The form UUID (get from get_issue_proforma_forms).
        answers: List of answer objects with questionId, type, and value.

    Returns:
        JSON string with operation result.
    """
    jira = await get_jira_fetcher(ctx)
    try:
        # Convert datetime strings to Unix timestamps for DATE/DATETIME fields
        processed_answers = []
        for answer in answers:
            processed_answer = answer.copy()
            if "type" in answer and "value" in answer:
                processed_answer["value"] = convert_datetime_to_timestamp(
                    answer["value"], answer["type"]
                )
            processed_answers.append(processed_answer)

        result = await run_fetcher_call(
            jira.update_form_answers, issue_key, form_id, processed_answers
        )
        response_data = {
            "success": True,
            "message": f"Successfully updated form {form_id} for issue {issue_key}",
            "issue_key": issue_key,
            "form_id": form_id,
            "updated_fields": len(answers),
            "result": result,
        }
    except Exception as e:
        error_message = ""
        log_level = logging.ERROR
        if isinstance(e, ValueError) and "not found" in str(e).lower():
            log_level = logging.WARNING
            error_message = str(e)
        elif isinstance(e, MCPAtlassianAuthenticationError):
            error_message = f"Authentication/Permission Error: {str(e)}"
        elif isinstance(e, OSError | HTTPError):
            error_message = f"Network or API Error: {str(e)}"
        else:
            error_message = (
                "An unexpected error occurred while updating ProForma form answers."
            )
            logger.exception(
                f"Unexpected error in update_proforma_form_answers for '{issue_key}/{form_id}':"
            )
        error_result = {
            "success": False,
            "error": str(e),
            "issue_key": issue_key,
            "form_id": form_id,
        }
        logger.log(
            log_level,
            f"update_proforma_form_answers failed for '{issue_key}/{form_id}': {error_message}",
        )
        response_data = error_result
    return json.dumps(response_data, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "metrics", "toolset:jira_metrics"},
    annotations={"title": "Get Issue Dates", "readOnlyHint": True},
)
async def get_issue_dates(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description="Jira issue key (e.g., 'PROJ-123', 'ACV2-642')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
    include_status_changes: Annotated[
        bool,
        Field(
            description="Include status change history with timestamps and durations"
        ),
    ] = True,
    include_status_summary: Annotated[
        bool,
        Field(description="Include aggregated time spent in each status"),
    ] = True,
) -> str:
    """
    Get date information and status transition history for a Jira issue.

    Returns dates (created, updated, due date, resolution date) and optionally
    status change history with time tracking for workflow analysis.

    Args:
        ctx: The FastMCP context.
        issue_key: The Jira issue key.
        include_status_changes: Whether to include status change history.
        include_status_summary: Whether to include aggregated time per status.

    Returns:
        JSON string with issue dates and optional status tracking data.
    """
    jira = await get_jira_fetcher(ctx)
    try:
        result = await run_fetcher_call(
            jira.get_issue_dates,
            issue_key=issue_key,
            include_created=True,
            include_updated=True,
            include_due_date=True,
            include_resolution_date=True,
            include_status_changes=include_status_changes,
            include_status_summary=include_status_summary,
        )
        return json.dumps(result.to_simplified_dict(), indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(f"Error getting issue dates for {issue_key}: {str(e)}")
        error_result = {"success": False, "error": str(e), "issue_key": issue_key}
        return json.dumps(error_result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "metrics", "sla", "toolset:jira_metrics"},
    annotations={"title": "Get Issue SLA", "readOnlyHint": True},
)
async def get_issue_sla(
    ctx: Context,
    issue_key: Annotated[
        str,
        Field(
            description="Jira issue key (e.g., 'PROJ-123', 'ACV2-642')",
            pattern=ISSUE_KEY_PATTERN,
        ),
    ],
    metrics: Annotated[
        str | None,
        Field(
            description=(
                "Comma-separated list of SLA metrics to calculate. "
                "Available: cycle_time, lead_time, time_in_status, due_date_compliance, "
                "resolution_time, first_response_time. "
                "Defaults to configured metrics or 'cycle_time,time_in_status'."
            )
        ),
    ] = None,
    working_hours_only: Annotated[
        bool | None,
        Field(
            description=(
                "Calculate using working hours only (excludes weekends/non-business hours). "
                "Defaults to value from JIRA_SLA_WORKING_HOURS_ONLY environment variable."
            )
        ),
    ] = None,
    include_raw_dates: Annotated[
        bool,
        Field(description="Include raw date values in the response"),
    ] = False,
) -> str:
    """
    Calculate SLA metrics for a Jira issue.

    Computes various time-based metrics including cycle time, lead time,
    time spent in each status, due date compliance, and more.

    Working hours can be configured via environment variables:
    - JIRA_SLA_WORKING_HOURS_ONLY: Enable working hours filtering (true/false)
    - JIRA_SLA_WORKING_HOURS_START: Start time (e.g., "09:00")
    - JIRA_SLA_WORKING_HOURS_END: End time (e.g., "17:00")
    - JIRA_SLA_WORKING_DAYS: Working days (e.g., "1,2,3,4,5" for Mon-Fri)
    - JIRA_SLA_TIMEZONE: Timezone for calculations (e.g., "America/New_York")

    Args:
        ctx: The FastMCP context.
        issue_key: The Jira issue key.
        metrics: Comma-separated list of metrics to calculate.
        working_hours_only: Use working hours only for calculations.
        include_raw_dates: Include raw date values in response.

    Returns:
        JSON string with calculated SLA metrics.
    """
    jira = await get_jira_fetcher(ctx)
    try:
        # Parse metrics from comma-separated string
        metrics_list = None
        if metrics:
            metrics_list = [m.strip() for m in metrics.split(",") if m.strip()]

        result = await run_fetcher_call(
            jira.get_issue_sla,
            issue_key=issue_key,
            metrics=metrics_list,
            working_hours_only=working_hours_only,
            include_raw_dates=include_raw_dates,
        )
        return json.dumps(result.to_simplified_dict(), indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(f"Error calculating SLA for {issue_key}: {str(e)}")
        error_result = {"success": False, "error": str(e), "issue_key": issue_key}
        return json.dumps(error_result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "development", "toolset:jira_development"},
    annotations={"title": "Get Issue Development Info", "readOnlyHint": True},
)
async def get_issue_development_info(
    ctx: Context,
    issue_key: Annotated[str, Field(description="Jira issue key (e.g., 'PROJ-123')")],
    application_type: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Filter by application type (case-sensitive). "
                "Examples: 'stash' (Bitbucket Server), 'bitbucket', 'GitHub', "
                "'githube' (GitHub Enterprise Server), 'GitLab'. If omitted, "
                "types are discovered automatically."
            )
        ),
    ] = None,
    data_type: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Filter by data type. "
                "Examples: 'pullrequest', 'branch', 'repository'"
            )
        ),
    ] = None,
) -> str:
    """
    Get development information (PRs, commits, branches) linked to a Jira issue.

    This retrieves the development panel information that shows linked
    pull requests, branches, and commits from connected source control systems
    like Bitbucket, GitHub, or GitLab.

    Args:
        ctx: The FastMCP context.
        issue_key: The Jira issue key.
        application_type: Optional filter by source control type.
        data_type: Optional filter by data type (pullrequest, branch, etc.).

    Returns:
        JSON string with development information including:
        - pullRequests: List of linked pull requests with status, author, reviewers
        - branches: List of linked branches
        - commits: List of linked commits
        - repositories: List of repositories involved
    """
    jira = await get_jira_fetcher(ctx)
    try:
        result = await run_fetcher_call(
            jira.get_issue_development_info,
            issue_key=issue_key,
            application_type=application_type,
            data_type=data_type,
        )
        return json.dumps(result, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(f"Error getting development info for {issue_key}: {str(e)}")
        error_result = {"success": False, "error": str(e), "issue_key": issue_key}
        return json.dumps(error_result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "development", "toolset:jira_development"},
    annotations={"title": "Get Issues Development Info", "readOnlyHint": True},
)
async def get_issues_development_info(
    ctx: Context,
    issue_keys: Annotated[
        str,
        Field(
            description="Comma-separated list of Jira issue keys (e.g., 'PROJ-123,PROJ-456')"
        ),
    ],
    application_type: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Filter by application type (case-sensitive). "
                "Examples: 'stash' (Bitbucket Server), 'bitbucket', 'GitHub', "
                "'githube' (GitHub Enterprise Server), 'GitLab'. If omitted, "
                "types are discovered automatically."
            )
        ),
    ] = None,
    data_type: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Filter by data type. "
                "Examples: 'pullrequest', 'branch', 'repository'"
            )
        ),
    ] = None,
) -> str:
    """
    Get development information for multiple Jira issues.

    Batch retrieves development panel information (PRs, commits, branches)
    for multiple issues at once.

    Args:
        ctx: The FastMCP context.
        issue_keys: List of Jira issue keys.
        application_type: Optional filter by source control type.
        data_type: Optional filter by data type.

    Returns:
        JSON string with list of development information for each issue.
    """
    jira = await get_jira_fetcher(ctx)
    # Parse CSV string into list
    keys_list = [k.strip() for k in issue_keys.split(",") if k.strip()]
    try:
        results = await run_fetcher_call(
            jira.get_issues_development_info,
            issue_keys=keys_list,
            application_type=application_type,
            data_type=data_type,
        )
        return json.dumps(results, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(f"Error getting development info for issues: {str(e)}")
        error_result = {"success": False, "error": str(e)}
        return json.dumps(error_result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_project_analysis"},
    annotations={
        "title": "Get Project Epic Hierarchy",
        "readOnlyHint": True,
    },
)
async def get_project_epic_hierarchy(
    ctx: Context,
    project_key: Annotated[
        str,
        Field(
            description="Jira project key (e.g., 'PROJ')",
            pattern=PROJECT_KEY_PATTERN,
        ),
    ],
    max_epics: Annotated[
        int,
        Field(
            description="Maximum number of epics to fetch (1-500)",
            ge=1,
            le=500,
        ),
    ] = 200,
) -> str:
    """Group a project's epics under their cross-project parent issues.

    Fetches all epics in the project, detects their parent issue via
    the parent field or inward issue links, then groups them by parent.
    Epics with no detected parent appear under "Unlinked". Useful for
    understanding how a project's epics roll up to initiatives in
    another project.

    Args:
        ctx: The FastMCP context.
        project_key: The project key.
        max_epics: Max epics to fetch.

    Returns:
        JSON string with grouped epic hierarchy.
    """
    jira = await get_jira_fetcher(ctx)
    result = await run_fetcher_call(
        jira.get_project_epic_hierarchy, project_key=project_key, max_epics=max_epics
    )
    return json.dumps(result, indent=2, ensure_ascii=False)


@jira_mcp.tool(
    tags={"jira", "read", "toolset:jira_project_analysis"},
    annotations={
        "title": "Get Cross-Project Dependencies",
        "readOnlyHint": True,
    },
)
async def get_cross_project_dependencies(
    ctx: Context,
    project_key: Annotated[
        str,
        Field(
            description="Jira project key (e.g., 'PROJ')",
            pattern=PROJECT_KEY_PATTERN,
        ),
    ],
    max_issues: Annotated[
        int,
        Field(
            description="Maximum issues to scan for links (1-500)",
            ge=1,
            le=500,
        ),
    ] = 200,
) -> str:
    """Find all cross-project issue links for a project.

    Scans issues in the project, extracts every issue link whose
    target belongs to a different project, and groups them by target
    project and link type. Useful for dependency analysis across
    multi-project Jira setups.

    Args:
        ctx: The FastMCP context.
        project_key: The project key.
        max_issues: Max issues to scan.

    Returns:
        JSON string with cross-project dependency map.
    """
    jira = await get_jira_fetcher(ctx)
    result = await run_fetcher_call(
        jira.get_cross_project_dependencies,
        project_key=project_key,
        max_issues=max_issues,
    )
    return json.dumps(result, indent=2, ensure_ascii=False)
