"""Confluence FastMCP server instance and tool definitions."""

import base64
import binascii
import json
import logging
import re
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import parse_qs, urlsplit

from fastmcp import Context
from mcp.types import BlobResourceContents, EmbeddedResource, ImageContent, TextContent
from pydantic import BeforeValidator, Field

from mcp_atlassian.confluence import ConfluenceFetcher
from mcp_atlassian.confluence.attachments import (
    ATTACHMENT_ID_PATTERN,
    validate_attachment_id,
)
from mcp_atlassian.exceptions import MCPAtlassianAuthenticationError
from mcp_atlassian.models.confluence import ConfluenceAttachment
from mcp_atlassian.servers.async_utils import run_fetcher_call
from mcp_atlassian.servers.dependencies import get_confluence_fetcher
from mcp_atlassian.servers.error_handling import ErrorPreservingFastMCP
from mcp_atlassian.servers.scope_guard import CONFLUENCE_SCOPE_POLICY, ToolScopeGuard
from mcp_atlassian.utils.decorators import (
    check_write_access,
)
from mcp_atlassian.utils.io import open_confined, validate_safe_path
from mcp_atlassian.utils.media import (
    ATTACHMENT_MAX_BYTES,
    AttachmentBudget,
    AttachmentTooLargeError,
    fetch_and_encode_attachment,
    guess_attachment_type,
    is_image_attachment,
)
from mcp_atlassian.utils.truncation import is_truncated, more_certainly_exist
from mcp_atlassian.utils.urls import path_segment

logger = logging.getLogger(__name__)


_CONFLUENCE_TINY_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,11}")
_PAGE_ID_PATH_PATTERN = re.compile(r"(?:^|/)pages/([0-9]+)(?:/|$)")
_TINY_LINK_PATH_PATTERN = re.compile(r"(?:^|/)x/([A-Za-z0-9_-]+)(?:/|$)")
_MAX_CONFLUENCE_PAGE_ID = (1 << 63) - 1


def _template_description(template: dict[str, object]) -> str:
    """Normalize Cloud template descriptions across API response variants."""
    description = template.get("description")
    if isinstance(description, str):
        return description
    if isinstance(description, dict):
        value = description.get("value")
        return value if isinstance(value, str) else ""
    return ""


def _template_storage_body(template: dict[str, object]) -> str:
    """Extract a storage-format body from a Cloud template response."""
    body = template.get("body")
    storage = body.get("storage") if isinstance(body, dict) else None
    value = storage.get("value") if isinstance(storage, dict) else None
    return value if isinstance(value, str) else ""


def _encode_confluence_tiny_id(page_id: int) -> str:
    """Encode a page ID using Confluence's tiny-link representation."""
    encoded = base64.b64encode(page_id.to_bytes(8, byteorder="little"))
    return (
        encoded.decode("ascii")
        .rstrip("=")
        .rstrip("A")
        .replace("/", "-")
        .replace("+", "_")
    )


def _decode_confluence_tiny_id(encoded: str) -> int | None:
    """Decode a Confluence tiny-link identifier to a numeric page ID.

    Confluence encodes a little-endian 64-bit page ID with base64, substitutes
    URL-safe characters, and removes padding and trailing zero-byte markers.

    Args:
        encoded: Identifier from the path segment after ``/x/``.

    Returns:
        The positive page ID, or ``None`` when the identifier is invalid.
    """
    if _CONFLUENCE_TINY_ID_PATTERN.fullmatch(encoded) is None:
        return None

    standard_base64 = encoded.replace("-", "/").replace("_", "+")
    padded = standard_base64.ljust(11, "A") + "="
    try:
        decoded = base64.b64decode(padded, validate=True)
    except (binascii.Error, ValueError):
        return None

    if len(decoded) != 8:
        return None

    page_id = int.from_bytes(decoded, byteorder="little")
    if not 0 < page_id <= _MAX_CONFLUENCE_PAGE_ID:
        return None
    if _encode_confluence_tiny_id(page_id) != encoded:
        return None
    return page_id


def _resolve_page_id(page_reference: str) -> str:
    """Resolve a page ID from a numeric ID, full URL, or tiny link.

    Args:
        page_reference: Numeric ID, page URL, or tiny-link URL/path.

    Returns:
        The resolved numeric ID, or the original value when it is not a
        supported page reference.
    """
    if re.fullmatch(r"[0-9]+", page_reference):
        return page_reference

    parsed = urlsplit(page_reference)
    page_match = _PAGE_ID_PATH_PATTERN.search(parsed.path)
    if page_match:
        return page_match.group(1)

    query_page_ids = parse_qs(parsed.query).get("pageId", [])
    if len(query_page_ids) == 1 and re.fullmatch(r"[0-9]+", query_page_ids[0]):
        return query_page_ids[0]

    tiny_match = _TINY_LINK_PATH_PATTERN.search(parsed.path)
    if tiny_match:
        encoded = tiny_match.group(1)
        resolved = _decode_confluence_tiny_id(encoded)
        if resolved is not None:
            logger.info("Resolved tiny link 'x/%s' to page ID %s", encoded, resolved)
            return str(resolved)
        logger.warning("Could not decode tiny link 'x/%s'", encoded)

    return page_reference


def _resolve_page_content(
    content: str | None,
    content_file: str | None,
    content_base64: str | None = None,
) -> str:
    """Resolve page body from an inline string, a file path, or base64.

    Exactly one of ``content`` / ``content_file`` / ``content_base64`` must be
    supplied. ``content_file`` exists so callers (especially MCP clients
    transporting large bodies over stdio JSON) can hand off content via the
    filesystem instead of marshalling it as a tool-call argument.
    ``content_base64`` serves the same purpose for remote deployments (SSE /
    streamable-http, Docker/Helm), where ``content_file`` resolves against the
    server's filesystem and a client-side path can never work.

    Args:
        content: Inline page body (any supported content_format).
        content_file: Filesystem path to read the body from (UTF-8). Must
            resolve inside the current working directory (workspace), the same
            confinement contract as attachment paths.
        content_base64: Base64-encoded page body (UTF-8 after decoding).

    Returns:
        The resolved page body as a string.

    Raises:
        ValueError: If zero or more than one of the three arguments are
            supplied, if the file does not exist / is not a regular file, if
            the path escapes the workspace, if ``content_base64`` is not
            valid base64, or if it does not decode to valid UTF-8.
        OSError: If the file exists but cannot be read.
    """
    has_content = content is not None
    has_file = content_file is not None and content_file != ""
    # Unlike content_file, an empty string is a valid explicit content_base64
    # (an empty body), the same way content="" is already accepted — matches
    # the existing content_base64 convention on the attachment-upload tools.
    has_base64 = content_base64 is not None

    if has_base64:
        if has_content or has_file:
            raise ValueError(
                "Provide exactly one of 'content', 'content_file' or 'content_base64'."
            )
        try:
            raw = base64.b64decode(content_base64, validate=True)
        except binascii.Error as exc:
            raise ValueError(f"Invalid base64 in 'content_base64': {exc}") from exc
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(
                f"'content_base64' does not decode to valid UTF-8: {exc}"
            ) from exc

    # Legacy two-way validation, unchanged except the "neither" message now
    # also names content_base64 as a third valid option.
    if has_content and has_file:
        raise ValueError("Provide either 'content' or 'content_file', not both.")
    if not has_content and not has_file:
        raise ValueError(
            "One of 'content', 'content_file', or 'content_base64' must be provided."
        )
    if has_content:
        return content
    if content_file is None or content_file == "":
        raise ValueError("One of 'content' or 'content_file' must be provided.")

    # Confine the read to the workspace, same contract as attachment paths — an
    # unconfined caller-supplied path is an arbitrary-file-read primitive (the
    # file body is echoed back through the created/updated page).
    path = validate_safe_path(Path(content_file).expanduser())
    if not path.is_file():
        msg = f"content_file does not exist or is not a regular file: {path}"
        raise ValueError(msg)
    with open_confined(path, "rb") as f:
        return f.read().decode("utf-8")


def _comments_truncated_message(comments: list[Any]) -> str:
    """Say why a comment read stopped early, and whether more certainly exist."""
    if more_certainly_exist(comments):
        return (
            "Results truncated at the comment read limit; the page has more "
            "comments or replies than one call returns."
        )
    return (
        "Stopped at the comment read limit before every page or reply was "
        "checked; the page may have more comments or replies."
    )


def _get_attachment_metadata(
    confluence_fetcher: ConfluenceFetcher, attachment_id: str
) -> dict[str, Any]:
    """Read one attachment's metadata (blocking; run it off the event loop)."""
    v2_adapter = confluence_fetcher._v2_adapter
    if v2_adapter:
        return v2_adapter.get_attachment_by_id(attachment_id)
    base_url = confluence_fetcher.config.url.rstrip("/")
    url = f"{base_url}/rest/api/content/{path_segment(attachment_id)}"
    resp_meta = confluence_fetcher.confluence._session.get(url)
    resp_meta.raise_for_status()
    return resp_meta.json()


async def _scope_fetcher(ctx: Context) -> Any:
    # Looked up at call time so the guard uses the same dependency as the tools.
    return await get_confluence_fetcher(ctx)


confluence_mcp = ErrorPreservingFastMCP(
    name="Confluence MCP Service",
    instructions="Provides tools for interacting with Atlassian Confluence.",
    tool_guard=ToolScopeGuard(CONFLUENCE_SCOPE_POLICY, _scope_fetcher),
)


@confluence_mcp.tool(
    tags={"confluence", "read", "toolset:confluence_pages"},
    annotations={"title": "Search Content", "readOnlyHint": True},
)
async def search(
    ctx: Context,
    query: Annotated[
        str,
        Field(
            description=(
                "Search query - can be either a simple text (e.g. 'project documentation') or a CQL query string. "
                "Simple queries use 'siteSearch' by default, to mimic the WebUI search, with an automatic fallback "
                "to 'text' search if not supported. Examples of CQL:\n"
                "- Basic search: 'type=page AND space=DEV'\n"
                "- Personal space search: 'space=\"~username\"' (note: personal space keys starting with ~ must be quoted)\n"
                "- Search by title: 'title~\"Meeting Notes\"'\n"
                "- Use siteSearch: 'siteSearch ~ \"important concept\"'\n"
                "- Use text search: 'text ~ \"important concept\"'\n"
                "- Recent content: 'created >= \"2023-01-01\"'\n"
                "- Content with specific label: 'label=documentation'\n"
                "- Recently modified content: 'lastModified > startOfMonth(\"-1M\")'\n"
                "- Content modified this year: 'creator = currentUser() AND lastModified > startOfYear()'\n"
                "- Content you contributed to recently: 'contributor = currentUser() AND lastModified > startOfWeek()'\n"
                "- Content watched by user: 'watcher = \"user@domain.com\" AND type = page'\n"
                '- Exact phrase in content: \'text ~ "\\"Urgent Review Required\\"" AND label = "pending-approval"\'\n'
                '- Title wildcards: \'title ~ "Minutes*" AND (space = "HR" OR space = "Marketing")\'\n'
                'Note: Special identifiers need proper quoting in CQL: personal space keys (e.g., "~username"), '
                "reserved words, numeric IDs, and identifiers with special characters."
            )
        ),
    ],
    limit: Annotated[
        int,
        Field(
            description="Maximum number of results (1-50)",
            default=10,
            ge=1,
            le=50,
        ),
    ] = 10,
    spaces_filter: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Comma-separated list of space keys to filter results by. "
                "Overrides the environment variable CONFLUENCE_SPACES_FILTER if provided. "
                "Use empty string to disable filtering."
            ),
            default=None,
        ),
    ] = None,
) -> str:
    """Search Confluence content using simple terms or CQL.

    Args:
        ctx: The FastMCP context.
        query: Search query - can be simple text or a CQL query string.
        limit: Maximum number of results (1-50).
        spaces_filter: Comma-separated list of space keys to filter by.

    Returns:
        JSON string representing a list of simplified Confluence page objects.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    # Check if the query is a simple search term or already a CQL query
    if query and not any(
        x in query for x in ["=", "~", ">", "<", " AND ", " OR ", "currentUser()"]
    ):
        # Both operators take the same quoted CQL literal.
        term = query.translate({ord("\\"): "\\\\", ord('"'): '\\"'})
        literal = f'"{term}"'
        try:
            query = f"siteSearch ~ {literal}"
            logger.info(
                f"Converting simple search term to CQL using siteSearch: {query}"
            )
            pages = await run_fetcher_call(
                confluence_fetcher.search,
                query,
                limit=limit,
                spaces_filter=spaces_filter,
            )
        except Exception as e:
            logger.warning(f"siteSearch failed ('{e}'), falling back to text search.")
            query = f"text ~ {literal}"
            logger.info(f"Falling back to text search with CQL: {query}")
            pages = await run_fetcher_call(
                confluence_fetcher.search,
                query,
                limit=limit,
                spaces_filter=spaces_filter,
            )
    else:
        pages = await run_fetcher_call(
            confluence_fetcher.search, query, limit=limit, spaces_filter=spaces_filter
        )
    search_results = [page.to_simplified_dict() for page in pages]
    return json.dumps(search_results, indent=2, ensure_ascii=False)


@confluence_mcp.tool(
    tags={"confluence", "read", "toolset:confluence_pages"},
    annotations={"title": "Get Page", "readOnlyHint": True},
)
async def get_page(
    ctx: Context,
    page_id: Annotated[
        str | None,
        Field(
            description=(
                "Confluence page ID, full page URL, or tiny link. For example: "
                "'123456789', "
                "'https://example.atlassian.net/wiki/spaces/TEAM/pages/"
                "123456789/Page+Title', or "
                "'https://example.atlassian.net/wiki/x/N4CIO'. Provide this OR "
                "both 'title' and 'space_key'. If page_id is provided, title "
                "and space_key will be ignored."
            ),
            default=None,
        ),
        BeforeValidator(lambda x: str(x) if x is not None else None),
    ] = None,
    title: Annotated[
        str | None,
        Field(
            description=(
                "The exact title of the Confluence page. Use this with 'space_key' if 'page_id' is not known."
            ),
            default=None,
        ),
    ] = None,
    space_key: Annotated[
        str | None,
        Field(
            description=(
                "The key of the Confluence space where the page resides (e.g., 'DEV', 'TEAM'). Required if using 'title'."
            ),
            default=None,
        ),
    ] = None,
    include_metadata: Annotated[
        bool,
        Field(
            description="Whether to include page metadata such as creation date, last update, version, and labels.",
            default=True,
        ),
    ] = True,
    convert_to_markdown: Annotated[
        bool,
        Field(
            description=(
                "Whether to convert page to markdown (true) or return raw Confluence "
                "storage XHTML (false). Storage output preserves macros and task "
                "metadata for safe round-tripping, but CAUTION: it significantly "
                "increases token usage in AI responses."
            ),
            default=True,
        ),
    ] = True,
) -> str:
    """Get content of a specific Confluence page by its ID, or by its title and space key.

    Args:
        ctx: The FastMCP context.
        page_id: Confluence page ID, full page URL, or tiny link. If provided,
            'title' and 'space_key' are ignored.
        title: The exact title of the page. Must be used with 'space_key'.
        space_key: The key of the space. Must be used with 'title'.
        include_metadata: Whether to include page metadata.
        convert_to_markdown: Convert content to markdown (true) or return raw
            Confluence storage XHTML (false).

    Returns:
        JSON string representing the page content and/or metadata, or an error if not found or parameters are invalid.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    page_object = None

    if page_id:
        if title or space_key:
            logger.warning(
                "page_id was provided; title and space_key parameters will be ignored."
            )
        try:
            page_id_str = str(page_id)

            # Resolve page ID from URL or tiny link
            page_id_str = _resolve_page_id(page_id_str)

            page_object = await run_fetcher_call(
                confluence_fetcher.get_page_content,
                page_id_str,
                convert_to_markdown=convert_to_markdown,
            )
        except Exception as e:
            logger.error(f"Error fetching page by ID '{page_id}': {e}")
            return json.dumps(
                {"error": f"Failed to retrieve page by ID '{page_id}': {e}"},
                indent=2,
                ensure_ascii=False,
            )
    elif title and space_key:
        page_object = await run_fetcher_call(
            confluence_fetcher.get_page_by_title,
            space_key,
            title,
            convert_to_markdown=convert_to_markdown,
        )
        if not page_object:
            return json.dumps(
                {
                    "error": f"Page with title '{title}' not found in space '{space_key}'."
                },
                indent=2,
                ensure_ascii=False,
            )
    else:
        raise ValueError(
            "Either 'page_id' OR both 'title' and 'space_key' must be provided."
        )

    if not page_object:
        return json.dumps(
            {"error": "Page not found with the provided identifiers."},
            indent=2,
            ensure_ascii=False,
        )

    if include_metadata:
        result = {"metadata": page_object.to_simplified_dict()}
    else:
        result = {"content": {"value": page_object.content}}

    return json.dumps(result, indent=2, ensure_ascii=False)


@confluence_mcp.tool(
    tags={"confluence", "read", "toolset:confluence_pages"},
    annotations={"title": "Get Page Children", "readOnlyHint": True},
)
async def get_page_children(
    ctx: Context,
    parent_id: Annotated[
        str,
        Field(
            description="The ID of the parent page whose children you want to retrieve"
        ),
    ],
    expand: Annotated[
        str,
        Field(
            description=(
                "Fields to expand in the response (e.g., 'version', "
                "'body.storage'). Defaults to 'version,history'."
            ),
            default="version,history",
        ),
    ] = "version,history",
    limit: Annotated[
        int,
        Field(
            description="Maximum number of child items to return (1-50)",
            default=25,
            ge=1,
            le=50,
        ),
    ] = 25,
    include_content: Annotated[
        bool,
        Field(
            description="Whether to include the page content in the response",
            default=False,
        ),
    ] = False,
    convert_to_markdown: Annotated[
        bool,
        Field(
            description="Whether to convert page content to markdown (true) or keep it in raw HTML format (false). Only relevant if include_content is true.",
            default=True,
        ),
    ] = True,
    start: Annotated[
        int,
        Field(description="Starting index for pagination (0-based)", default=0, ge=0),
    ] = 0,
    include_folders: Annotated[
        bool,
        Field(
            description="Whether to include child folders in addition to child pages",
            default=True,
        ),
    ] = True,
) -> str:
    """Get child pages and folders of a specific Confluence page.

    Args:
        ctx: The FastMCP context.
        parent_id: The ID of the parent page.
        expand: Fields to expand.
        limit: Maximum number of child items.
        include_content: Whether to include page content.
        convert_to_markdown: Convert content to markdown if include_content is true.
        start: Starting index for pagination.
        include_folders: Whether to include child folders (default: True).

    Returns:
        JSON string representing a list of child page and folder objects.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    if include_content and "body" not in expand:
        expand = f"{expand},body.storage" if expand else "body.storage"

    try:
        pages = await run_fetcher_call(
            confluence_fetcher.get_page_children,
            page_id=parent_id,
            start=start,
            limit=limit,
            expand=expand,
            convert_to_markdown=convert_to_markdown,
            include_folders=include_folders,
        )
        child_pages = [page.to_simplified_dict() for page in pages]
        result = {
            "parent_id": parent_id,
            "count": len(child_pages),
            "limit_requested": limit,
            "start_requested": start,
            "results": child_pages,
        }
    except MCPAtlassianAuthenticationError:
        raise
    except Exception as e:
        logger.error(
            f"Error getting/processing children for page ID {parent_id}: {e}",
            exc_info=True,
        )
        result = {"error": f"Failed to get child pages: {e}"}

    return json.dumps(result, indent=2, ensure_ascii=False)


@confluence_mcp.tool(
    tags={"confluence", "read", "toolset:confluence_pages"},
    annotations={"title": "Get Space Page Tree", "readOnlyHint": True},
)
async def get_space_page_tree(
    ctx: Context,
    space_key: Annotated[
        str,
        Field(description="Space key"),
    ],
    limit: Annotated[
        int,
        Field(
            description="Max pages to fetch",
            default=100,
            ge=1,
            le=1000,
        ),
    ] = 100,
) -> str:
    """Get page hierarchy for a Confluence space as a flat list.

    Returns pages with parent_id and depth attributes for token-efficient
    processing. Filter by depth to focus on relevant sections, or find
    pages by title. Much more efficient than rendering full ASCII trees.

    Use this to understand space organization before creating/moving pages.

    Args:
        ctx: The FastMCP context.
        space_key: Space key identifier.
        limit: Maximum pages to fetch (start with 100 for faster results).

    Returns:
        JSON with space_key, total_pages, and pages array containing
        {id, title, parent_id, position, depth} for each page.
        Root pages have parent_id: null and depth: 0.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    tree_data = await run_fetcher_call(
        confluence_fetcher.get_space_page_tree, space_key=space_key, limit=limit
    )

    result: dict[str, object] = dict(tree_data)

    # has_more is computed by the fetcher from the API's _links.next signal
    if tree_data.get("has_more"):
        result["hint"] = (
            f"Results truncated at {limit} pages. Increase limit to see more."
        )

    return json.dumps(result, indent=2, ensure_ascii=False)


@confluence_mcp.tool(
    tags={"confluence", "read", "toolset:confluence_comments"},
    annotations={"title": "Get Comments", "readOnlyHint": True},
)
async def get_comments(
    ctx: Context,
    page_id: Annotated[
        str,
        Field(
            description=(
                "Confluence page ID (numeric ID, can be parsed from URL, "
                "e.g. from 'https://example.atlassian.net/wiki/spaces/TEAM/pages/123456789/Page+Title' "
                "-> '123456789')"
            )
        ),
    ],
) -> str:
    """Get comments for a specific Confluence page.

    Replies include their parent comment ID when available. Inline comments also
    include anchor selection, marker reference, and resolution status metadata.

    Args:
        ctx: The FastMCP context.
        page_id: Confluence page ID.

    Returns:
        JSON string representing a list of comment objects.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    comments = await run_fetcher_call(confluence_fetcher.get_page_comments, page_id)
    formatted_comments: list[dict[str, Any]] = [
        comment.to_simplified_dict() for comment in comments
    ]
    if is_truncated(comments):
        formatted_comments.append(
            {"truncated": True, "message": _comments_truncated_message(comments)}
        )
    return json.dumps(formatted_comments, indent=2, ensure_ascii=False)


@confluence_mcp.tool(
    tags={"confluence", "read", "toolset:confluence_labels"},
    annotations={"title": "Get Labels", "readOnlyHint": True},
)
async def get_labels(
    ctx: Context,
    page_id: Annotated[
        str,
        Field(
            description=(
                "Confluence content ID (page, blog post, or attachment). "
                "For pages: numeric ID from URL (e.g., '123456789'). "
                "For attachments: ID with 'att' prefix (e.g., 'att123456789'). "
                "Works with any Confluence content type that supports labels."
            )
        ),
    ],
) -> str:
    """Get labels for Confluence content (pages, blog posts, or attachments).

    Args:
        ctx: The FastMCP context.
        page_id: Confluence content ID (page or attachment).

    Returns:
        JSON string representing a list of label objects.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    labels = await run_fetcher_call(confluence_fetcher.get_page_labels, page_id)
    formatted_labels = [label.to_simplified_dict() for label in labels]
    return json.dumps(formatted_labels, indent=2, ensure_ascii=False)


@confluence_mcp.tool(
    tags={"confluence", "write", "toolset:confluence_labels"},
    annotations={"title": "Add Label", "destructiveHint": False},
)
@check_write_access
async def add_label(
    ctx: Context,
    page_id: Annotated[
        str,
        Field(
            description=(
                "Confluence content ID to label. "
                "For pages/blogs: numeric ID (e.g., '123456789'). "
                "For attachments: ID with 'att' prefix (e.g., 'att123456789'). "
                "Use get_attachments to find attachment IDs."
            )
        ),
    ],
    name: Annotated[
        str,
        Field(
            description=(
                "Label name to add (lowercase, no spaces). "
                "Examples: 'draft', 'reviewed', 'confidential', 'v1.0'. "
                "Labels help organize and categorize content."
            )
        ),
    ],
) -> str:
    """Add label to Confluence content (pages, blog posts, or attachments).

    Useful for:
    - Categorizing attachments (e.g., 'screenshot', 'diagram', 'legal-doc')
    - Tracking status (e.g., 'approved', 'needs-review', 'archived')
    - Filtering content by topic or version

    Args:
        ctx: The FastMCP context.
        page_id: Content ID (page or attachment).
        name: Label name to add.

    Returns:
        JSON string representing the updated list of label objects.

    Raises:
        ValueError: If in read-only mode or Confluence client is unavailable.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    labels = await run_fetcher_call(confluence_fetcher.add_page_label, page_id, name)
    formatted_labels = [label.to_simplified_dict() for label in labels]
    return json.dumps(formatted_labels, indent=2, ensure_ascii=False)


@confluence_mcp.tool(
    tags={"confluence", "write", "toolset:confluence_pages"},
    annotations={"title": "Create Page", "destructiveHint": False},
)
@check_write_access
async def create_page(
    ctx: Context,
    space_key: Annotated[
        str,
        Field(
            description="The key of the space to create the page in (usually a short uppercase code like 'DEV', 'TEAM', or 'DOC')"
        ),
    ],
    title: Annotated[str, Field(description="The title of the page")],
    content: Annotated[
        str | None,
        Field(
            description=(
                "The content of the page. Format depends on content_format "
                "parameter. Can be Markdown (default), wiki markup, storage "
                "format, or XHTML storage format. Exactly one of 'content', "
                "'content_file', or 'content_base64' must be provided."
            ),
            default=None,
        ),
    ] = None,
    parent_id: Annotated[
        str | None,
        Field(
            description="(Optional) parent page ID. If provided, this page will be created as a child of the specified page",
            default=None,
        ),
        BeforeValidator(lambda x: str(x) if x is not None else None),
    ] = None,
    content_format: Annotated[
        str,
        Field(
            description=(
                "(Optional) The format of the content parameter. Options: "
                "'markdown' (default), 'wiki', 'storage', or 'xhtml'. Use "
                "'xhtml' when providing Confluence XHTML storage format "
                "(same as 'storage'). Wiki format uses Confluence wiki "
                "markup syntax"
            ),
            default="markdown",
        ),
    ] = "markdown",
    enable_heading_anchors: Annotated[
        bool,
        Field(
            description="(Optional) Whether to enable automatic heading anchor generation. Only applies when content_format is 'markdown'",
            default=False,
        ),
    ] = False,
    include_content: Annotated[
        bool,
        Field(
            description="(Optional) Whether to include page content in the response. Defaults to false since callers already have the content at create time",
            default=False,
        ),
    ] = False,
    emoji: Annotated[
        str | None,
        Field(
            description="(Optional) Page title emoji (icon shown in navigation). Can be any emoji character like '📝', '🚀', '📚'. Set to null/None to remove.",
            default=None,
        ),
    ] = None,
    content_file: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Absolute or relative filesystem path to read the "
                "page body from (UTF-8). Use this instead of 'content' when "
                "the body is too large to pass comfortably as a tool "
                "argument. Resolves against the server's filesystem, so it "
                "only works when the server can read the caller's path (e.g. "
                "local stdio deployments). Mutually exclusive with 'content' "
                "and 'content_base64'."
            ),
            default=None,
        ),
    ] = None,
    content_base64: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Base64-encoded page body (UTF-8 after decoding). "
                "Use this instead of 'content_file' for deployments where "
                "the server cannot read client-side file paths (remote / SSE "
                "/ streamable-http, Docker/Helm). Mutually exclusive with "
                "'content' and 'content_file'."
            ),
            default=None,
        ),
    ] = None,
    page_width: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Page layout width. Options: 'full-width', "
                "'default'. Defaults to null (Confluence default)."
            ),
            default=None,
        ),
    ] = None,
    table_layout: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Table width preset applied to all markdown tables. "
                "Options: 'full-width' (1800 px), 'wide' (960 px), "
                "'default' (760 px). Only applies when content_format is "
                "'markdown'."
            ),
            default=None,
        ),
    ] = None,
    subtype: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Confluence page subtype. Use 'live' to create a "
                "Confluence Live Doc. Only supported for Confluence Cloud."
            ),
            default=None,
        ),
    ] = None,
) -> str:
    """Create a new Confluence page.

    Args:
        ctx: The FastMCP context.
        space_key: The key of the space.
        title: The title of the page.
        content: The content of the page (format depends on content_format).
            Exactly one of content, content_file, or content_base64 must be
            supplied.
        content_file: Filesystem path to read the page body from (UTF-8).
            Useful for bodies too large to pass as an inline tool argument.
            Resolves against the server's filesystem.
        content_base64: Base64-encoded page body (UTF-8 after decoding).
            Use for remote deployments where the server cannot read
            client-side file paths.
        parent_id: Optional parent page ID.
        content_format: The format of the content ('markdown', 'wiki',
            'storage', or 'xhtml').
        enable_heading_anchors: Whether to enable heading anchors (markdown only).
        include_content: Whether to include page content in the response.
        emoji: Optional page title emoji (icon shown in navigation).
        page_width: Optional page layout width ('full-width' or 'default').
        table_layout: Optional table width preset ('full-width', 'wide', 'default').
        subtype: Optional page subtype. Use "live" to create a Confluence Live Doc.

    Returns:
        JSON string representing the created page object.

    Raises:
        ValueError: If in read-only mode, Confluence client is unavailable, or invalid content_format.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)

    # Validate content_format
    if content_format not in ["markdown", "wiki", "storage", "xhtml"]:
        raise ValueError(
            f"Invalid content_format: {content_format}. Must be "
            "'markdown', 'wiki', 'storage', or 'xhtml'"
        )

    resolved_content = _resolve_page_content(content, content_file, content_base64)

    # Determine parameters based on content format
    if content_format == "markdown":
        is_markdown = True
        content_representation = None  # Will be converted to storage
    else:
        is_markdown = False
        # Map 'xhtml' to 'storage' (both use storage format)
        content_representation = (
            "storage" if content_format == "xhtml" else content_format
        )

    page = await run_fetcher_call(
        confluence_fetcher.create_page,
        space_key=space_key,
        title=title,
        body=resolved_content,
        parent_id=parent_id,
        is_markdown=is_markdown,
        enable_heading_anchors=enable_heading_anchors
        if content_format == "markdown"
        else False,
        content_representation=content_representation,
        emoji=emoji,
        subtype=subtype,
        page_width=page_width,
        table_layout=table_layout if content_format == "markdown" else None,
    )
    result = page.to_simplified_dict()
    if not include_content:
        result.pop("content", None)
    return json.dumps(
        {"message": "Page created successfully", "page": result},
        indent=2,
        ensure_ascii=False,
    )


@confluence_mcp.tool(
    tags={"confluence", "write", "toolset:confluence_pages"},
    annotations={"title": "Update Page", "destructiveHint": True},
)
@check_write_access
async def update_page(
    ctx: Context,
    page_id: Annotated[str, Field(description="The ID of the page to update")],
    title: Annotated[str, Field(description="The new title of the page")],
    content: Annotated[
        str | None,
        Field(
            description=(
                "The new content of the page. Format depends on "
                "content_format parameter and may be Markdown (default), wiki "
                "markup, storage format, or XHTML storage format. Exactly one "
                "of 'content', 'content_file', or 'content_base64' must be "
                "provided."
            ),
            default=None,
        ),
    ] = None,
    is_minor_edit: Annotated[
        bool, Field(description="Whether this is a minor edit", default=False)
    ] = False,
    version_comment: Annotated[
        str | None, Field(description="Optional comment for this version", default=None)
    ] = None,
    parent_id: Annotated[
        str | None,
        Field(description="Optional the new parent page ID", default=None),
        BeforeValidator(lambda x: str(x) if x is not None else None),
    ] = None,
    content_format: Annotated[
        str,
        Field(
            description=(
                "(Optional) The format of the content parameter. Options: "
                "'markdown' (default), 'wiki', 'storage', or 'xhtml'. Use "
                "'xhtml' when providing Confluence XHTML storage format "
                "(same as 'storage'). Wiki format uses Confluence wiki "
                "markup syntax"
            ),
            default="markdown",
        ),
    ] = "markdown",
    enable_heading_anchors: Annotated[
        bool,
        Field(
            description="(Optional) Whether to enable automatic heading anchor generation. Only applies when content_format is 'markdown'",
            default=False,
        ),
    ] = False,
    include_content: Annotated[
        bool,
        Field(
            description="(Optional) Whether to include page content in the response. Defaults to false since callers already have the content at update time",
            default=False,
        ),
    ] = False,
    emoji: Annotated[
        str | None,
        Field(
            description="(Optional) Page title emoji (icon shown in navigation). Can be any emoji character like '📝', '🚀', '📚'. Set to null/None to remove.",
            default=None,
        ),
    ] = None,
    content_file: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Absolute or relative filesystem path to read the "
                "new page body from (UTF-8). Use this instead of 'content' "
                "when the body is too large to pass comfortably as a tool "
                "argument. Resolves against the server's filesystem, so it "
                "only works when the server can read the caller's path (e.g. "
                "local stdio deployments). Mutually exclusive with 'content' "
                "and 'content_base64'."
            ),
            default=None,
        ),
    ] = None,
    content_base64: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Base64-encoded new page body (UTF-8 after "
                "decoding). Use this instead of 'content_file' for "
                "deployments where the server cannot read client-side file "
                "paths (remote / SSE / streamable-http, Docker/Helm). "
                "Mutually exclusive with 'content' and 'content_file'."
            ),
            default=None,
        ),
    ] = None,
    page_width: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Page layout width. Options: 'full-width', "
                "'default'. Defaults to null (preserve existing)."
            ),
            default=None,
        ),
    ] = None,
    table_layout: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Table width preset applied to all markdown tables. "
                "Options: 'full-width' (1800 px), 'wide' (960 px), "
                "'default' (760 px). Only applies when content_format is "
                "'markdown'."
            ),
            default=None,
        ),
    ] = None,
) -> str:
    """Update an existing Confluence page.

    Args:
        ctx: The FastMCP context.
        page_id: The ID of the page to update.
        title: The new title of the page.
        content: The new content of the page (format depends on
            content_format). Exactly one of content, content_file, or
            content_base64 must be supplied.
        content_file: Filesystem path to read the new page body from
            (UTF-8). Useful for bodies too large to pass as an inline tool
            argument. Resolves against the server's filesystem.
        content_base64: Base64-encoded new page body (UTF-8 after decoding).
            Use for remote deployments where the server cannot read
            client-side file paths.
        is_minor_edit: Whether this is a minor edit.
        version_comment: Optional comment for this version.
        parent_id: Optional new parent page ID.
        content_format: The format of the content ('markdown', 'wiki',
            'storage', or 'xhtml').
        enable_heading_anchors: Whether to enable heading anchors (markdown only).
        include_content: Whether to include page content in the response.
        emoji: Optional page title emoji (icon shown in navigation).
        page_width: Optional page layout width ('full-width' or 'default').
        table_layout: Optional table width preset ('full-width', 'wide', 'default').

    Returns:
        JSON string representing the updated page object.

    Raises:
        ValueError: If Confluence client is not configured, available, or invalid content_format.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)

    # Validate content_format
    if content_format not in ["markdown", "wiki", "storage", "xhtml"]:
        raise ValueError(
            f"Invalid content_format: {content_format}. Must be "
            "'markdown', 'wiki', 'storage', or 'xhtml'"
        )

    resolved_content = _resolve_page_content(content, content_file, content_base64)

    # Determine parameters based on content format
    if content_format == "markdown":
        is_markdown = True
        content_representation = None  # Will be converted to storage
    else:
        is_markdown = False
        # Map 'xhtml' to 'storage' (both use storage format)
        content_representation = (
            "storage" if content_format == "xhtml" else content_format
        )

    updated_page = await run_fetcher_call(
        confluence_fetcher.update_page,
        page_id=page_id,
        title=title,
        body=resolved_content,
        is_minor_edit=is_minor_edit,
        version_comment=version_comment,
        is_markdown=is_markdown,
        parent_id=parent_id,
        enable_heading_anchors=enable_heading_anchors
        if content_format == "markdown"
        else False,
        content_representation=content_representation,
        emoji=emoji,
        page_width=page_width,
        table_layout=table_layout if content_format == "markdown" else None,
    )
    page_data = updated_page.to_simplified_dict()
    if not include_content:
        page_data.pop("content", None)
    return json.dumps(
        {"message": "Page updated successfully", "page": page_data},
        indent=2,
        ensure_ascii=False,
    )


@confluence_mcp.tool(
    tags={"confluence", "write", "toolset:confluence_pages"},
    annotations={"title": "Update Page Section", "destructiveHint": True},
)
@check_write_access
async def update_page_section(
    ctx: Context,
    page_id: Annotated[str, Field(description="The ID of the page to update")],
    heading_text: Annotated[
        str,
        Field(
            description=(
                "Exact text of the heading that starts the section to replace. "
                "Matching is case-sensitive. The page title is not a section: "
                "passing it is refused so the whole page is not overwritten. "
                "Use confluence_get_page with convert_to_markdown=false to "
                "inspect exact heading text when unsure."
            )
        ),
    ],
    new_content: Annotated[
        str,
        Field(
            description=(
                "Replacement content for the section body. "
                "Do NOT include the heading itself — only the body beneath it. "
                "Format is controlled by content_format."
            )
        ),
    ],
    *,
    content_format: Annotated[
        str,
        Field(
            description=(
                "(Optional) Format of new_content. "
                "Options: 'markdown' (default) or 'storage' "
                "(raw Confluence storage XML). Use 'storage' to insert "
                "macros or elements that markdown cannot express."
            ),
            default="markdown",
        ),
    ] = "markdown",
    is_minor_edit: Annotated[
        bool, Field(description="Whether this is a minor edit", default=False)
    ] = False,
    version_comment: Annotated[
        str | None,
        Field(description="Optional comment for this version", default=None),
    ] = None,
) -> str:
    """Update a single section of a Confluence page without affecting the rest.

    Replaces only the content beneath a named heading, leaving all other
    sections, macros, layouts, and Confluence-specific elements completely
    intact. A following excerpt, expand, or layout that contains a heading of
    the same or higher level ends the section — that wrapper is not replaced.
    This avoids the data loss that occurs when a full page is downloaded as
    Markdown, edited, and re-uploaded.

    Args:
        ctx: The FastMCP context.
        page_id: The ID of the page to update.
        heading_text: Exact heading text identifying the section to replace.
        new_content: New body content for the section (heading not included).
        content_format: Format of new_content ('markdown' or 'storage').
        is_minor_edit: Whether to flag this as a minor edit.
        version_comment: Optional version comment.

    Returns:
        JSON string representing the updated page metadata.

    Raises:
        ValueError: If Confluence client is not configured, heading is not
            found, or content_format is invalid.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)

    if content_format not in ("markdown", "storage"):
        error_msg = (
            f"Invalid content_format '{content_format}'. Must be "
            "'markdown' or 'storage'."
        )
        raise ValueError(error_msg)

    updated_page = await run_fetcher_call(
        confluence_fetcher.update_page_section,
        page_id=page_id,
        heading_text=heading_text,
        new_content=new_content,
        content_format=content_format,
        is_minor_edit=is_minor_edit,
        version_comment=version_comment or "",
    )

    page_data = updated_page.to_simplified_dict()
    page_data.pop("content", None)
    return json.dumps(
        {
            "message": f"Section '{heading_text}' updated successfully",
            "page": page_data,
        },
        indent=2,
        ensure_ascii=False,
    )


@confluence_mcp.tool(
    tags={"confluence", "write", "toolset:confluence_pages"},
    annotations={"title": "Delete Page", "destructiveHint": True},
)
@check_write_access
async def delete_page(
    ctx: Context,
    page_id: Annotated[str, Field(description="The ID of the page to delete")],
) -> str:
    """Delete an existing Confluence page.

    Args:
        ctx: The FastMCP context.
        page_id: The ID of the page to delete.

    Returns:
        JSON string indicating success or failure.

    Raises:
        ValueError: If Confluence client is not configured or available.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    try:
        result = await run_fetcher_call(confluence_fetcher.delete_page, page_id=page_id)
        if result:
            response = {
                "success": True,
                "message": f"Page {page_id} deleted successfully",
            }
        else:
            response = {
                "success": False,
                "message": f"Unable to delete page {page_id}. API request completed but deletion unsuccessful.",
            }
    except MCPAtlassianAuthenticationError:
        raise
    except Exception as e:
        logger.error(f"Error deleting Confluence page {page_id}: {str(e)}")
        response = {
            "success": False,
            "message": f"Error deleting page {page_id}",
            "error": str(e),
        }

    return json.dumps(response, indent=2, ensure_ascii=False)


@confluence_mcp.tool(
    tags={"confluence", "write", "toolset:confluence_pages"},
    annotations={"title": "Move Page", "destructiveHint": True},
)
@check_write_access
async def move_page(
    ctx: Context,
    page_id: Annotated[str, Field(description="ID of the page to move")],
    target_parent_id: Annotated[
        str | None,
        Field(
            description=(
                "Target parent page ID. If omitted with target_space_key, "
                "moves to space root."
            ),
            default=None,
        ),
    ] = None,
    target_space_key: Annotated[
        str | None,
        Field(
            description="Target space key for cross-space moves",
            default=None,
        ),
    ] = None,
    position: Annotated[
        Literal["append", "above", "below", "before", "after"],
        Field(
            description=(
                "Position: 'append' (default, move as child of target), "
                "'above' or 'before' (move before target as sibling), "
                "or 'below' or 'after' (move after target as sibling)"
            ),
            default="append",
        ),
    ] = "append",
) -> str:
    """Move a Confluence page to a new parent or space.

    Args:
        ctx: The FastMCP context.
        page_id: The ID of the page to move.
        target_parent_id: Target parent page ID.
        target_space_key: Target space key for cross-space moves.
        position: Position relative to target ('append', 'above'/'before',
            or 'below'/'after').

    Returns:
        JSON string representing the moved page object.

    Raises:
        ValueError: If neither target_parent_id nor target_space_key
            is provided, or if Confluence client is not configured.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    moved_page = await run_fetcher_call(
        confluence_fetcher.move_page,
        page_id=page_id,
        target_parent_id=target_parent_id,
        target_space_key=target_space_key,
        position=position,
    )
    page_data = moved_page.to_simplified_dict()
    return json.dumps(
        {"message": "Page moved successfully", "page": page_data},
        indent=2,
        ensure_ascii=False,
    )


@confluence_mcp.tool(
    tags={"confluence", "write", "toolset:confluence_comments"},
    annotations={"title": "Add Comment", "destructiveHint": False},
)
@check_write_access
async def add_comment(
    ctx: Context,
    page_id: Annotated[
        str, Field(description="The ID of the page to add a comment to")
    ],
    body: Annotated[
        str,
        Field(
            description="The comment content. Markdown unless content_format says otherwise"
        ),
    ],
    content_format: Annotated[
        str,
        Field(
            description=(
                "(Optional) Format of body. "
                "Options: 'markdown' (default) or 'storage' "
                "(raw Confluence storage XML). Use 'storage' to insert "
                "macros or elements that markdown cannot express."
            ),
            default="markdown",
        ),
    ] = "markdown",
) -> str:
    """Add a comment to a Confluence page.

    Args:
        ctx: The FastMCP context.
        page_id: The ID of the page to add a comment to.
        body: The comment content (format depends on content_format).
        content_format: Format of body ('markdown' or 'storage').

    Returns:
        JSON string representing the created comment.

    Raises:
        ValueError: If in read-only mode or Confluence client is unavailable.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    try:
        comment = await run_fetcher_call(
            confluence_fetcher.add_comment,
            page_id=page_id,
            content=body,
            content_format=content_format,
        )
        if comment:
            comment_data = comment.to_simplified_dict()
            response = {
                "success": True,
                "message": "Comment added successfully",
                "comment": comment_data,
            }
        else:
            response = {
                "success": False,
                "message": f"Unable to add comment to page {page_id}. API request completed but comment creation unsuccessful.",
            }
    except MCPAtlassianAuthenticationError:
        raise
    except Exception as e:
        logger.error(f"Error adding comment to Confluence page {page_id}: {str(e)}")
        response = {
            "success": False,
            "message": f"Error adding comment to page {page_id}",
            "error": str(e),
        }

    return json.dumps(response, indent=2, ensure_ascii=False)


@confluence_mcp.tool(
    tags={"confluence", "write", "toolset:confluence_comments"},
    annotations={"title": "Reply to Comment", "destructiveHint": False},
)
@check_write_access
async def reply_to_comment(
    ctx: Context,
    comment_id: Annotated[
        str, Field(description="The ID of the parent comment to reply to")
    ],
    body: Annotated[
        str,
        Field(
            description="The reply content. Markdown unless content_format says otherwise"
        ),
    ],
    content_format: Annotated[
        str,
        Field(
            description=(
                "(Optional) Format of body. "
                "Options: 'markdown' (default) or 'storage' "
                "(raw Confluence storage XML). Use 'storage' to insert "
                "macros or elements that markdown cannot express."
            ),
            default="markdown",
        ),
    ] = "markdown",
) -> str:
    """Reply to an existing comment thread on a Confluence page.

    Args:
        ctx: The FastMCP context.
        comment_id: The ID of the parent comment to reply to.
        body: The reply content (format depends on content_format).
        content_format: Format of body ('markdown' or 'storage').

    Returns:
        JSON string representing the created reply comment.

    Raises:
        ValueError: If in read-only mode or Confluence client is unavailable.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    try:
        comment = await run_fetcher_call(
            confluence_fetcher.reply_to_comment,
            comment_id=comment_id,
            content=body,
            content_format=content_format,
        )
        if comment:
            comment_data = comment.to_simplified_dict()
            response = {
                "success": True,
                "message": "Reply added successfully",
                "comment": comment_data,
            }
        else:
            response = {
                "success": False,
                "message": f"Unable to reply to comment {comment_id}. API request completed but reply creation unsuccessful.",
            }
    except MCPAtlassianAuthenticationError:
        raise
    except Exception as e:
        logger.error(f"Error replying to comment {comment_id}: {str(e)}")
        response = {
            "success": False,
            "message": f"Error replying to comment {comment_id}",
            "error": str(e),
        }

    return json.dumps(response, indent=2, ensure_ascii=False)


@confluence_mcp.tool(
    tags={"confluence", "read", "toolset:confluence_comments"},
    annotations={"title": "Get Inline Comments", "readOnlyHint": True},
)
async def get_inline_comments(
    ctx: Context,
    page_id: Annotated[
        str, Field(description="The ID of the page to get inline comments from")
    ],
) -> str:
    """Get all inline comments for a Confluence page.

    Results include parent comment IDs plus anchor selection, marker reference,
    and resolution status metadata when Confluence provides those fields.

    Args:
        ctx: The FastMCP context.
        page_id: The ID of the page to get inline comments from.

    Returns:
        JSON string with a list of inline comments.

    Raises:
        ValueError: If Confluence client is unavailable.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    try:
        comments = await run_fetcher_call(
            confluence_fetcher.get_inline_comments, page_id
        )
        response = {
            "success": True,
            "page_id": page_id,
            "count": len(comments),
            "comments": [c.to_simplified_dict() for c in comments],
        }
        if is_truncated(comments):
            response["truncated"] = True
            response["hint"] = _comments_truncated_message(comments)
    except MCPAtlassianAuthenticationError:
        raise
    except Exception as e:
        logger.error(
            f"Error getting inline comments for Confluence page {page_id}: {str(e)}"
        )
        response = {
            "success": False,
            "message": f"Error getting inline comments for page {page_id}",
            "error": str(e),
        }

    return json.dumps(response, indent=2, ensure_ascii=False)


@confluence_mcp.tool(
    tags={"confluence", "write", "toolset:confluence_comments"},
    annotations={"title": "Add Inline Comment", "destructiveHint": True},
)
@check_write_access
async def add_inline_comment(
    ctx: Context,
    page_id: Annotated[
        str, Field(description="The ID of the page to add the inline comment to")
    ],
    body: Annotated[
        str,
        Field(
            description="The comment content. Markdown unless content_format says otherwise"
        ),
    ],
    text_selection: Annotated[
        str,
        Field(
            description=(
                "The exact text on the page to anchor the inline comment to. "
                "Must match text that exists in the page content."
            )
        ),
    ],
    text_selection_match_count: Annotated[
        int,
        Field(
            description=(
                "Total number of times the selected text appears on the page. "
                "Defaults to 1."
            ),
            ge=1,
        ),
    ] = 1,
    text_selection_match_index: Annotated[
        int,
        Field(
            description=(
                "Zero-based index of which occurrence of the text to anchor to. "
                "Defaults to 0 (first occurrence)."
            ),
            ge=0,
        ),
    ] = 0,
    content_format: Annotated[
        str,
        Field(
            description=(
                "(Optional) Format of body. "
                "Options: 'markdown' (default) or 'storage' "
                "(raw Confluence storage XML). Use 'storage' to insert "
                "macros or elements that markdown cannot express."
            ),
            default="markdown",
        ),
    ] = "markdown",
) -> str:
    """Add an inline comment anchored to a text selection on a page.

    Args:
        ctx: The FastMCP context.
        page_id: The ID of the page to add the inline comment to.
        body: The comment content (format depends on content_format).
        text_selection: The exact text on the page to anchor the comment to.
        text_selection_match_count: Total occurrences of the selected text on the
            page.
        text_selection_match_index: Zero-based index of which occurrence to anchor
            to.
        content_format: Format of body ('markdown' or 'storage').

    Returns:
        JSON string representing the created inline comment.

    Raises:
        ValueError: If in read-only mode or Confluence client is unavailable.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    try:
        comment = await run_fetcher_call(
            confluence_fetcher.add_inline_comment,
            page_id=page_id,
            content=body,
            text_selection=text_selection,
            text_selection_match_count=text_selection_match_count,
            text_selection_match_index=text_selection_match_index,
            content_format=content_format,
        )
        if comment:
            response = {
                "success": True,
                "message": "Inline comment added successfully",
                "comment": comment.to_simplified_dict(),
            }
        else:
            response = {
                "success": False,
                "message": (
                    f"Unable to add inline comment to page {page_id}. "
                    "API request completed but comment creation unsuccessful."
                ),
            }
    except MCPAtlassianAuthenticationError:
        raise
    except Exception as e:
        logger.error(
            f"Error adding inline comment to Confluence page {page_id}: {str(e)}"
        )
        response = {
            "success": False,
            "message": f"Error adding inline comment to page {page_id}",
            "error": str(e),
        }

    return json.dumps(response, indent=2, ensure_ascii=False)


@confluence_mcp.tool(
    tags={"confluence", "read", "toolset:confluence_users"},
    annotations={"title": "Search User", "readOnlyHint": True},
)
async def search_user(
    ctx: Context,
    query: Annotated[
        str,
        Field(
            description=(
                "Search query - a CQL query string for user search. "
                "Examples of CQL:\n"
                "- Basic user lookup by full name: 'user.fullname ~ \"First Last\"'\n"
                'Note: Special identifiers need proper quoting in CQL: personal space keys (e.g., "~username"), '
                "reserved words, numeric IDs, and identifiers with special characters."
            )
        ),
    ],
    limit: Annotated[
        int,
        Field(
            description="Maximum number of results (1-50)",
            default=10,
            ge=1,
            le=50,
        ),
    ] = 10,
    group_name: Annotated[
        str,
        Field(
            description=(
                "Group to search within on Server/DC instances "
                "(default: 'confluence-users'). "
                "Ignored on Cloud."
            ),
            default="confluence-users",
        ),
    ] = "confluence-users",
) -> str:
    """Search Confluence users using CQL (Cloud) or group member API (Server/DC).

    Args:
        ctx: The FastMCP context.
        query: Search query - a CQL query string for user search.
        limit: Maximum number of results (1-50).
        group_name: Group to search within on Server/DC.

    Returns:
        JSON string representing a list of simplified Confluence user search result objects.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)

    # If the query doesn't look like CQL, wrap it as a user fullname search
    if query and not any(
        x in query for x in ["=", "~", ">", "<", " AND ", " OR ", "user."]
    ):
        # Simple search term - search by fullname
        query = f'user.fullname ~ "{query}"'
        logger.info(f"Converting simple search term to user CQL: {query}")

    try:
        user_results = await run_fetcher_call(
            confluence_fetcher.search_user, query, limit=limit, group_name=group_name
        )
        search_results = [user.to_simplified_dict() for user in user_results]
        return json.dumps(search_results, indent=2, ensure_ascii=False)
    except MCPAtlassianAuthenticationError as e:
        logger.error(f"Authentication error during user search: {e}", exc_info=False)
        return json.dumps(
            {
                "error": "Authentication failed. Please check your credentials.",
                "details": str(e),
            },
            indent=2,
            ensure_ascii=False,
        )
    except Exception as e:
        logger.error(f"Error searching users: {str(e)}")
        return json.dumps(
            {
                "error": f"An unexpected error occurred while searching for users: {str(e)}"
            },
            indent=2,
            ensure_ascii=False,
        )


@confluence_mcp.tool(
    tags={"confluence", "read", "toolset:confluence_pages"},
    annotations={"title": "Get Page History", "readOnlyHint": True},
)
async def get_page_history(
    ctx: Context,
    page_id: Annotated[
        str,
        Field(
            description=(
                "Confluence page ID (numeric ID, can be found in the page URL). "
                "For example, in 'https://example.atlassian.net/wiki/spaces/TEAM/pages/123456789/Page+Title', "
                "the page ID is '123456789'."
            )
        ),
    ],
    version: Annotated[
        int,
        Field(
            description="The version number of the page to retrieve",
            ge=1,
        ),
    ],
    convert_to_markdown: Annotated[
        bool,
        Field(
            description=(
                "Convert page to markdown (true) or return unchanged Confluence "
                "storage XHTML for editing (false). "
                "Raw HTML can reveal macros (like dates) not visible in markdown, but CAUTION: "
                "using HTML significantly increases token usage in AI responses."
            ),
            default=True,
        ),
    ] = True,
) -> str:
    """Get a historical version of a specific Confluence page.

    Args:
        ctx: The FastMCP context.
        page_id: Confluence page ID.
        version: The version number to retrieve.
        convert_to_markdown: Convert to markdown (true) or return unchanged
            Confluence storage XHTML (false).

    Returns:
        JSON string representing the page content at the specified version.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    try:
        page = await run_fetcher_call(
            confluence_fetcher.get_page_history,
            page_id=page_id,
            version=version,
            convert_to_markdown=convert_to_markdown,
        )
        result = page.to_simplified_dict()
        return json.dumps(result, indent=2, ensure_ascii=False)
    except MCPAtlassianAuthenticationError as e:
        logger.error(f"Authentication error getting page history: {e}")
        return json.dumps(
            {
                "error": "Authentication failed. Please check your credentials.",
                "details": str(e),
            },
            indent=2,
            ensure_ascii=False,
        )
    except Exception as e:
        logger.error(
            f"Error getting page history for page {page_id} version {version}: {e}"
        )
        return json.dumps(
            {
                "error": f"Failed to get page history: {e}",
                "page_id": page_id,
                "version": version,
            },
            indent=2,
            ensure_ascii=False,
        )


@confluence_mcp.tool(
    tags={"confluence", "read", "toolset:confluence_pages"},
    annotations={"title": "Get Page Version Diff", "readOnlyHint": True},
)
async def get_page_diff(
    ctx: Context,
    page_id: Annotated[
        str,
        Field(
            description=(
                "Confluence page ID (numeric ID, can be found in the page URL). "
                "For example, in 'https://example.atlassian.net/wiki/spaces/TEAM/"
                "pages/123456789/Page+Title', the page ID is '123456789'."
            )
        ),
    ],
    from_version: Annotated[
        int,
        Field(
            description="Source version number",
            ge=1,
        ),
    ],
    to_version: Annotated[
        int,
        Field(
            description="Target version number",
            ge=1,
        ),
    ],
) -> str:
    """Get a unified diff between two versions of a Confluence page.

    Args:
        ctx: The FastMCP context.
        page_id: Confluence page ID.
        from_version: Source version number.
        to_version: Target version number.

    Returns:
        JSON string with page info and unified diff.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    try:
        result = await run_fetcher_call(
            confluence_fetcher.get_page_version_diff,
            page_id=page_id,
            from_version=from_version,
            to_version=to_version,
        )
        return json.dumps(result, indent=2, ensure_ascii=False)
    except MCPAtlassianAuthenticationError as e:
        logger.error(f"Authentication error getting page diff: {e}")
        return json.dumps(
            {
                "error": "Authentication failed. Please check your credentials.",
                "details": str(e),
            },
            indent=2,
            ensure_ascii=False,
        )
    except Exception as e:
        logger.error(
            f"Error getting diff for page {page_id} "
            f"(v{from_version} -> v{to_version}): {e}"
        )
        return json.dumps(
            {
                "error": f"Failed to get page diff: {e}",
                "page_id": page_id,
                "from_version": from_version,
                "to_version": to_version,
            },
            indent=2,
            ensure_ascii=False,
        )


@confluence_mcp.tool(
    tags={"confluence", "read", "analytics", "toolset:confluence_analytics"},
    annotations={"title": "Get Page Views", "readOnlyHint": True},
)
async def get_page_views(
    ctx: Context,
    page_id: Annotated[
        str,
        Field(
            description=(
                "Confluence page ID (numeric ID, can be found in the page URL). "
                "For example, in 'https://example.atlassian.net/wiki/spaces/TEAM/pages/123456789/Page+Title', "
                "the page ID is '123456789'."
            )
        ),
    ],
    include_title: Annotated[
        bool,
        Field(description="Whether to fetch and include the page title"),
    ] = True,
) -> str:
    """Get view statistics for a Confluence page.

    Note: This tool is only available for Confluence Cloud. Server/Data Center
    instances do not support the Analytics API.

    Args:
        ctx: The FastMCP context.
        page_id: The Confluence page ID.
        include_title: Whether to include the page title in the response.

    Returns:
        JSON string with page view statistics including total views and last viewed date.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    try:
        result = await run_fetcher_call(
            confluence_fetcher.get_page_views,
            page_id=page_id,
            include_title=include_title,
        )
        return json.dumps(result.to_simplified_dict(), indent=2, ensure_ascii=False)
    except MCPAtlassianAuthenticationError as e:
        logger.error(f"Authentication error getting page views: {e}")
        return json.dumps(
            {
                "error": "Authentication failed. Please check your credentials.",
                "details": str(e),
            },
            indent=2,
            ensure_ascii=False,
        )
    except ValueError as e:
        logger.error(f"Error getting page views for {page_id}: {e}")
        return json.dumps(
            {"error": str(e), "page_id": page_id},
            indent=2,
            ensure_ascii=False,
        )
    except Exception as e:
        logger.error(f"Unexpected error getting page views for {page_id}: {e}")
        return json.dumps(
            {"error": f"Failed to get page views: {e}", "page_id": page_id},
            indent=2,
            ensure_ascii=False,
        )


# ===== Attachment Operations =====


@confluence_mcp.tool(
    tags={"confluence", "write", "attachments", "toolset:confluence_attachments"},
    annotations={"title": "Upload Attachment", "destructiveHint": True},
)
@check_write_access
async def upload_attachment(
    ctx: Context,
    content_id: Annotated[
        str,
        Field(
            description=(
                "The ID of the Confluence content (page or blog post) to attach the file to. "
                "Page IDs can be found in the page URL or by using the search/get_page tools. "
                "Example: '123456789'"
            )
        ),
    ],
    file_path: Annotated[
        str | None,
        Field(
            description=(
                "Full path to the file to upload. Can be absolute (e.g., '/home/user/document.pdf' or 'C:\\Users\\name\\file.docx') "
                "or relative to the current working directory (e.g., './uploads/document.pdf'). "
                "If a file with the same name already exists, a new version will be created. "
                "Requires the server to be able to read the path; for remote or "
                "containerized servers use 'content_base64' instead. Provide either "
                "'file_path' or 'content_base64', not both."
            ),
            default=None,
        ),
    ] = None,
    content_base64: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Base64-encoded file content to upload directly, without "
                "the server reading from disk. Use this when the server cannot access "
                "host file paths (e.g. a remote or containerized MCP server). "
                "Requires 'filename'. Provide either 'file_path' or 'content_base64', "
                "not both."
            ),
            default=None,
        ),
    ] = None,
    filename: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Attachment filename, including extension (e.g. "
                "'report.pdf'). Required when using 'content_base64'; it determines "
                "the attachment title and file type. Ignored when 'file_path' is used."
            ),
            default=None,
        ),
    ] = None,
    comment: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) A comment describing this attachment or version. "
                "Visible in the attachment history. Example: 'Updated Q4 2024 figures'"
            ),
            default=None,
        ),
    ] = None,
    minor_edit: Annotated[
        bool,
        Field(
            description=(
                "(Optional) Whether this is a minor edit. If true, watchers are not notified. "
                "Default is false."
            ),
            default=False,
        ),
    ] = False,
) -> str:
    """Upload an attachment to Confluence content (page or blog post).

    Provide the file either as a server-readable path ('file_path') or as
    base64-encoded content ('content_base64' together with 'filename'). The
    base64 form is intended for remote or containerized servers that cannot
    read host file paths. Exactly one of the two must be supplied.

    If the attachment already exists (same filename), a new version is created.
    This is useful for:
    - Attaching documents, images, or files to a page
    - Updating existing attachments with new versions
    - Adding supporting materials to documentation

    Args:
        ctx: The FastMCP context.
        content_id: The ID of the content to attach to.
        file_path: Path to the file to upload (server-readable).
        content_base64: Base64-encoded file content (filesystem-free upload).
        filename: Attachment filename, required with content_base64.
        comment: Optional comment for the attachment.
        minor_edit: Whether this is a minor edit (no notifications).

    Returns:
        JSON string with upload confirmation and attachment metadata.
    """
    has_file_path = file_path is not None and file_path != ""
    has_content = content_base64 is not None
    if has_file_path == has_content:
        raise ValueError("Provide exactly one of 'file_path' or 'content_base64'.")

    confluence_fetcher = await get_confluence_fetcher(ctx)

    if has_content:
        if not filename:
            raise ValueError("'filename' is required when using 'content_base64'.")
        if content_base64 is None:
            raise ValueError("Provide exactly one of 'file_path' or 'content_base64'.")
        try:
            content = base64.b64decode(content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(f"Invalid base64 content: {exc}") from exc

        result = await run_fetcher_call(
            confluence_fetcher.upload_attachment_from_content,
            content_id=content_id,
            filename=filename,
            content=content,
            comment=comment,
            minor_edit=minor_edit,
        )
    else:
        if not file_path:
            raise ValueError("Provide exactly one of 'file_path' or 'content_base64'.")
        result = await run_fetcher_call(
            confluence_fetcher.upload_attachment,
            content_id=content_id,
            file_path=file_path,
            comment=comment,
            minor_edit=minor_edit,
        )

    uploaded = bool(result.get("success")) if isinstance(result, dict) else bool(result)
    message = (
        "Attachment uploaded successfully" if uploaded else "Attachment upload failed"
    )
    return json.dumps(
        {"message": message, "attachment": result},
        indent=2,
        ensure_ascii=False,
    )


@confluence_mcp.tool(
    tags={"confluence", "write", "attachments", "toolset:confluence_attachments"},
    annotations={"title": "Upload Multiple Attachments", "destructiveHint": True},
)
@check_write_access
async def upload_attachments(
    ctx: Context,
    content_id: Annotated[
        str,
        Field(
            description=(
                "The ID of the Confluence content (page or blog post) to attach files to. "
                "Example: '123456789'. If uploading multiple files with the same names, "
                "new versions will be created automatically."
            )
        ),
    ],
    file_paths: Annotated[
        str,
        Field(
            description=(
                "Comma-separated list of file paths to upload. Can be absolute or relative paths. "
                "Examples: './file1.pdf,./file2.png' or 'C:\\docs\\report.docx,D:\\image.jpg'. "
                "All files uploaded with same comment/minor_edit settings."
            )
        ),
    ],
    comment: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Comment for all uploaded attachments. Visible in version history. "
                "Example: 'Q4 2024 batch upload'"
            ),
            default=None,
        ),
    ] = None,
    minor_edit: Annotated[
        bool,
        Field(
            description=(
                "(Optional) Whether this is a minor edit. If true, watchers are not notified. "
                "Default is false."
            ),
            default=False,
        ),
    ] = False,
) -> str:
    """Upload multiple attachments to Confluence content in a single operation.

    More efficient than calling upload_attachment multiple times. If files with the
    same names exist, new versions are created automatically.

    Useful for:
    - Bulk uploading documentation assets (diagrams, screenshots, etc.)
    - Adding multiple related files to a page at once
    - Batch updating existing attachments with new versions

    Args:
        ctx: The FastMCP context.
        content_id: The ID of the content to attach to.
        file_paths: List of file paths to upload.
        comment: Optional comment for the attachments.
        minor_edit: Whether this is a minor edit.

    Returns:
        JSON string with upload results for each file.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)

    paths_list = [p.strip() for p in file_paths.split(",") if p.strip()]

    results = await run_fetcher_call(
        confluence_fetcher.upload_attachments,
        content_id=content_id,
        file_paths=paths_list,
        comment=comment,
        minor_edit=minor_edit,
    )

    uploaded = len(results.get("uploaded", []))
    failed = len(results.get("failed", []))
    if failed:
        message = (
            f"Uploaded {uploaded} of {uploaded + failed} attachment(s); {failed} failed"
        )
    elif results.get("success"):
        message = f"Uploaded {uploaded} attachment(s) successfully"
    else:
        message = "Attachment upload failed"
    return json.dumps(
        {
            "message": message,
            "attachments": results,
        },
        indent=2,
        ensure_ascii=False,
    )


@confluence_mcp.tool(
    tags={"confluence", "read", "attachments", "toolset:confluence_attachments"},
    annotations={"title": "Get Content Attachments", "readOnlyHint": True},
)
async def get_attachments(
    ctx: Context,
    content_id: Annotated[
        str,
        Field(
            description=(
                "The ID of the Confluence content (page or blog post) to list attachments for. "
                "Example: '123456789'"
            )
        ),
    ],
    start: Annotated[
        int,
        Field(
            description=(
                "(Optional) Starting index for pagination. Use 0 for the first page. "
                "To get the next page, add the 'limit' value to 'start'. Default: 0"
            ),
            default=0,
        ),
    ] = 0,
    limit: Annotated[
        int,
        Field(
            description=(
                "(Optional) Maximum number of attachments to return per request (1-100). "
                "Use pagination (start/limit) for large attachment lists. Default: 50"
            ),
            default=50,
            ge=1,
            le=100,
        ),
    ] = 50,
    filename: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Filter results to only attachments matching this filename. "
                "Exact match only. Example: 'report.pdf'"
            ),
            default=None,
        ),
    ] = None,
    media_type: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Filter by MIME type. "
                "**Note**: Confluence API returns 'application/octet-stream' for most binary files "
                "(PNG, JPG, PDF) instead of specific MIME types like 'image/png'. "
                "For more reliable filtering, use the 'filename' parameter. "
                "Examples: 'application/octet-stream' (binary files), 'application/pdf', "
                "'application/vnd.openxmlformats-officedocument.wordprocessingml.document' (for .docx)"
            ),
            default=None,
        ),
    ] = None,
) -> str:
    """List all attachments for a Confluence content item (page or blog post).

    Returns metadata about attachments including:
    - Attachment ID, title, and file type
    - File size and download URL
    - Creation/modification dates
    - Version information

    **Important**: Confluence API returns 'application/octet-stream' as the media type
    for most binary files (PNG, JPG, PDF) instead of specific types like 'image/png'.
    For filtering by file type, using the 'filename' parameter is more reliable
    (e.g., filename='*.png' pattern matching if supported, or exact filename).

    Useful for:
    - Discovering what files are attached to a page
    - Getting attachment IDs for download operations
    - Checking if a specific file exists
    - Listing images/documents for processing

    Args:
        ctx: The FastMCP context.
        content_id: The ID of the content.
        start: Starting index for pagination.
        limit: Maximum number of results (1-100).
        filename: Optional exact filename filter.
        media_type: Optional MIME type filter (note: most binaries return 'application/octet-stream').

    Returns:
        JSON string with list of attachments and metadata.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)

    result = await run_fetcher_call(
        confluence_fetcher.get_content_attachments,
        content_id=content_id,
        start=start,
        limit=limit,
        filename=filename,
        media_type=media_type,
    )

    return json.dumps(result, indent=2, ensure_ascii=False)


@confluence_mcp.tool(
    tags={"confluence", "read", "attachments", "toolset:confluence_attachments"},
    annotations={"title": "Download Attachment", "readOnlyHint": True},
)
async def download_attachment(
    ctx: Context,
    attachment_id: Annotated[
        str,
        Field(
            description=(
                "The ID of the attachment to download (e.g., 'att123456789'). "
                "Find attachment IDs using get_attachments tool. "
                "Example workflow: get_attachments(content_id) → use returned ID here."
            ),
            pattern=ATTACHMENT_ID_PATTERN,
        ),
    ],
) -> TextContent | EmbeddedResource:
    """Download an attachment from Confluence as an embedded resource.

    Returns the attachment content as a base64-encoded embedded resource so
    that it is available over the MCP protocol without requiring filesystem
    access on the server. Files larger than 50 MB are not downloaded inline;
    a descriptive error message is returned instead.

    Args:
        ctx: The FastMCP context.
        attachment_id: The ID of the attachment.

    Returns:
        An EmbeddedResource with base64-encoded content, or a TextContent
        with an error or size-exceeded message.
    """

    confluence_fetcher = await get_confluence_fetcher(ctx)

    try:
        validate_attachment_id(attachment_id)
        attachment_data = await run_fetcher_call(
            _get_attachment_metadata, confluence_fetcher, attachment_id
        )

        download_url = attachment_data.get("_links", {}).get("download")
        if not download_url:
            return TextContent(
                type="text",
                text=json.dumps(
                    {
                        "success": False,
                        "error": (
                            f"Could not find download URL for attachment {attachment_id}"
                        ),
                    },
                    indent=2,
                    ensure_ascii=False,
                ),
            )

        download_url = await run_fetcher_call(
            confluence_fetcher._resolve_attachment_download_url,
            download_url,
            attachment_id=attachment_id,
        )

        filename = attachment_data.get("title") or attachment_id
        mime_type = attachment_data.get("extensions", {}).get(
            "mediaType"
        ) or guess_attachment_type(filename)
        file_size = attachment_data.get("extensions", {}).get("fileSize")

        if file_size is not None and file_size > ATTACHMENT_MAX_BYTES:
            return TextContent(
                type="text",
                text=json.dumps(
                    {
                        "success": False,
                        "attachment_id": attachment_id,
                        "filename": filename,
                        "file_size": file_size,
                        "error": (
                            f"Attachment '{filename}' is {file_size} bytes which exceeds "
                            "the 50 MB inline limit. Retrieve it directly from Confluence."
                        ),
                    },
                    indent=2,
                    ensure_ascii=False,
                ),
            )

        try:
            data_bytes = await run_fetcher_call(
                confluence_fetcher.fetch_attachment_content, download_url
            )
        except AttachmentTooLargeError as exc:
            return TextContent(
                type="text",
                text=json.dumps(
                    {
                        "success": False,
                        "attachment_id": attachment_id,
                        "filename": filename,
                        "bytes_read": exc.bytes_read,
                        "error": (
                            f"Attachment '{filename}' is larger than the 50 MB "
                            "inline limit. Retrieve it directly from Confluence."
                        ),
                    },
                    indent=2,
                    ensure_ascii=False,
                ),
            )
        if data_bytes is None:
            return TextContent(
                type="text",
                text=json.dumps(
                    {
                        "success": False,
                        "error": (f"Failed to download attachment {attachment_id}"),
                    },
                    indent=2,
                    ensure_ascii=False,
                ),
            )

        if len(data_bytes) > ATTACHMENT_MAX_BYTES:
            return TextContent(
                type="text",
                text=json.dumps(
                    {
                        "success": False,
                        "attachment_id": attachment_id,
                        "filename": filename,
                        "file_size": len(data_bytes),
                        "error": (
                            f"Attachment '{filename}' is {len(data_bytes)} bytes which "
                            "exceeds the 50 MB inline limit. Retrieve it directly from "
                            "Confluence."
                        ),
                    },
                    indent=2,
                    ensure_ascii=False,
                ),
            )

        encoded = base64.b64encode(data_bytes).decode("ascii")
        return EmbeddedResource(
            type="resource",
            resource=BlobResourceContents(
                uri=f"attachment:///{attachment_id}/{filename}",
                mimeType=mime_type,
                blob=encoded,
            ),
        )

    except Exception as e:
        return TextContent(
            type="text",
            text=json.dumps(
                {
                    "success": False,
                    "error": f"Error downloading attachment: {str(e)}",
                },
                indent=2,
                ensure_ascii=False,
            ),
        )


@confluence_mcp.tool(
    tags={"confluence", "read", "attachments", "toolset:confluence_attachments"},
    annotations={"title": "Download All Content Attachments", "readOnlyHint": True},
)
async def download_content_attachments(
    ctx: Context,
    content_id: Annotated[
        str,
        Field(
            description=(
                "The ID of the Confluence content (page or blog post) to download attachments from. "
                "Example: '123456789'"
            )
        ),
    ],
) -> list[TextContent | EmbeddedResource]:
    """Download all attachments for a Confluence content item as embedded resources.

    Returns attachment contents as base64-encoded embedded resources so that
    they are available over the MCP protocol without requiring filesystem
    access on the server. Files larger than 50 MB are skipped with an error
    entry in the summary.

    Args:
        ctx: The FastMCP context.
        content_id: The ID of the content.

    Returns:
        A list with a text summary followed by one EmbeddedResource per
        successfully downloaded attachment.
    """

    confluence_fetcher = await get_confluence_fetcher(ctx)
    contents: list[TextContent | EmbeddedResource] = []

    attachments_result = await run_fetcher_call(
        confluence_fetcher.get_content_attachments, content_id
    )

    if not attachments_result.get("success"):
        contents.append(
            TextContent(
                type="text",
                text=json.dumps(attachments_result, indent=2, ensure_ascii=False),
            )
        )
        return contents

    attachment_data = attachments_result.get("attachments", [])

    if not attachment_data:
        contents.append(
            TextContent(
                type="text",
                text=json.dumps(
                    {
                        "success": True,
                        "content_id": content_id,
                        "message": f"No attachments found for content {content_id}",
                        "downloaded": 0,
                        "failed": [],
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

    for att_dict in attachment_data:
        if not isinstance(att_dict, dict):
            continue
        attachment = ConfluenceAttachment.from_api_response(att_dict)

        if not attachment.download_url:
            failed.append(
                {
                    "filename": attachment.title or "unknown",
                    "error": "No download URL available",
                }
            )
            continue

        filename = attachment.title or "unknown"

        if refusal := budget.refusal(attachment.file_size):
            failed.append({"filename": filename, "error": f"File is {refusal}"})
            continue

        download_url = await run_fetcher_call(
            confluence_fetcher._resolve_attachment_download_url,
            attachment.download_url,
            attachment_id=attachment.id,
            content_id=content_id,
        )

        encoded, mime_type, fetched_bytes = await run_fetcher_call(
            fetch_and_encode_attachment,
            fetch_fn=confluence_fetcher.fetch_attachment_content,
            url=download_url,
            filename=filename,
            mime_type=attachment.media_type,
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
            EmbeddedResource(
                type="resource",
                resource=BlobResourceContents(
                    uri=f"attachment:///{content_id}/{filename}",
                    mimeType=mime_type,
                    blob=encoded,
                ),
            )
        )

    summary: dict[str, object] = {
        "success": True,
        "content_id": content_id,
        "total": len(attachment_data),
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


@confluence_mcp.tool(
    tags={"confluence", "write", "attachments", "toolset:confluence_attachments"},
    annotations={"title": "Delete Attachment", "destructiveHint": True},
)
@check_write_access
async def delete_attachment(
    ctx: Context,
    attachment_id: Annotated[
        str,
        Field(
            description=(
                "The ID of the attachment to delete. Attachment IDs can be found using the "
                "get_attachments tool. Example: 'att123456789'. "
                "**Warning**: This permanently deletes the attachment and all its versions."
            ),
            pattern=ATTACHMENT_ID_PATTERN,
        ),
    ],
) -> str:
    """Permanently delete an attachment from Confluence.

    **Warning**: This action cannot be undone! The attachment and ALL its versions will be
    permanently deleted.

    Use this tool to:
    - Remove outdated or incorrect attachments
    - Clean up duplicate files
    - Delete sensitive information that was accidentally uploaded

    Best practices:
    - Verify the attachment ID before deletion using get_attachments
    - Consider downloading the attachment first as a backup
    - Check with content owners before deleting shared attachments

    Args:
        ctx: The FastMCP context.
        attachment_id: The ID of the attachment to delete.

    Returns:
        JSON string confirming deletion with attachment ID.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)

    outcome = await run_fetcher_call(
        confluence_fetcher.delete_attachment, attachment_id=attachment_id
    )
    if not outcome.get("success"):
        reason = outcome.get("error") or "Deletion was not confirmed"
        msg = f"Could not delete attachment {attachment_id}: {reason}"
        raise ValueError(msg)

    return json.dumps(
        {
            "message": "Attachment deleted successfully",
            "attachment_id": attachment_id,
        },
        indent=2,
        ensure_ascii=False,
    )


@confluence_mcp.tool(
    tags={"confluence", "read", "attachments", "toolset:confluence_attachments"},
    annotations={"title": "Get Page Images", "readOnlyHint": True},
)
async def get_page_images(
    ctx: Context,
    content_id: Annotated[
        str,
        Field(
            description=(
                "The ID of the Confluence page or blog post to retrieve "
                "images from. Example: '123456789'"
            )
        ),
    ],
) -> list[TextContent | ImageContent]:
    """Get all images attached to a Confluence page as inline image content.

    Filters attachments to images only (PNG, JPEG, GIF, WebP, SVG, BMP)
    and returns them as base64-encoded ImageContent that clients can
    render directly. Non-image attachments are excluded.

    Files with ambiguous MIME types (application/octet-stream) are
    detected by filename extension as a fallback. Images larger than
    50 MB are skipped with an error entry in the summary.

    Args:
        ctx: The FastMCP context.
        content_id: The ID of the content.

    Returns:
        A list with a text summary followed by one ImageContent per
        successfully downloaded image.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    contents: list[TextContent | ImageContent] = []

    attachments_result = await run_fetcher_call(
        confluence_fetcher.get_content_attachments, content_id
    )

    if not attachments_result.get("success"):
        contents.append(
            TextContent(
                type="text",
                text=json.dumps(attachments_result, indent=2, ensure_ascii=False),
            )
        )
        return contents

    attachment_data = attachments_result.get("attachments", [])

    # Filter to image attachments
    image_attachments: list[tuple[dict[str, object], str]] = []
    for att_dict in attachment_data:
        if not isinstance(att_dict, dict):
            continue
        media_type = att_dict.get("extensions", {}).get("mediaType") or att_dict.get(
            "metadata", {}
        ).get("mediaType")
        filename = att_dict.get("title")
        is_img, resolved_mime = is_image_attachment(media_type, filename)
        if is_img:
            image_attachments.append((att_dict, resolved_mime))

    if not image_attachments:
        contents.append(
            TextContent(
                type="text",
                text=json.dumps(
                    {
                        "success": True,
                        "content_id": content_id,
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

    for att_dict, resolved_mime in image_attachments:
        attachment = ConfluenceAttachment.from_api_response(att_dict)
        filename = attachment.title or "unknown"

        if refusal := budget.refusal(attachment.file_size):
            failed.append({"filename": filename, "error": f"Image is {refusal}"})
            continue

        download_url = attachment.download_url or ""
        if not download_url:
            failed.append({"filename": filename, "error": "No download URL"})
            continue

        download_url = await run_fetcher_call(
            confluence_fetcher._resolve_attachment_download_url,
            download_url,
            attachment_id=attachment.id,
            content_id=content_id,
        )

        encoded, _, fetched_bytes = await run_fetcher_call(
            fetch_and_encode_attachment,
            fetch_fn=confluence_fetcher.fetch_attachment_content,
            url=download_url,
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
        "content_id": content_id,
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


# ---------------------------------------------------------------------------
# Template tools
# ---------------------------------------------------------------------------


@confluence_mcp.tool(
    tags={"confluence", "read", "toolset:confluence_templates"},
    annotations={"title": "List Page Templates", "readOnlyHint": True},
)
async def list_page_templates(
    ctx: Context,
    space_key: Annotated[
        str | None,
        Field(
            default=None,
            description=(
                "Optional space key to list templates defined in that space. "
                "When omitted, global templates are returned."
            ),
        ),
    ] = None,
    limit: Annotated[
        int,
        Field(
            default=25,
            ge=1,
            le=200,
            description="Maximum number of templates to return.",
        ),
    ] = 25,
) -> str:
    """List Confluence page content templates.

    This operation is only available for Confluence Cloud.
    Returns template metadata (ID, name, description, type) without the
    full body.  Use confluence_get_page_template to fetch a template's body.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)

    try:
        results = await run_fetcher_call(
            confluence_fetcher.list_page_templates, space_key=space_key, limit=limit
        )
        simplified = [
            {
                "templateId": t.get("templateId", ""),
                "name": t.get("name", ""),
                "templateType": t.get("templateType", ""),
                "description": _template_description(t),
            }
            for t in results
        ]
        return json.dumps(
            {"templates": simplified, "total": len(simplified)},
            indent=2,
            ensure_ascii=False,
        )
    except MCPAtlassianAuthenticationError as e:
        logger.error(f"Authentication error listing templates: {e}")
        raise
    except Exception as e:
        logger.error(f"Error listing templates: {e}")
        raise


@confluence_mcp.tool(
    tags={"confluence", "read", "toolset:confluence_templates"},
    annotations={"title": "Get Page Template", "readOnlyHint": True},
)
async def get_page_template(
    ctx: Context,
    template_id: Annotated[
        str,
        Field(description="The ID of the template to retrieve."),
    ],
) -> str:
    """Get a Cloud page template by ID, including its storage-format body."""
    confluence_fetcher = await get_confluence_fetcher(ctx)

    try:
        template = await run_fetcher_call(
            confluence_fetcher.get_page_template, template_id
        )
        return json.dumps(
            {
                "templateId": template.get("templateId", ""),
                "name": template.get("name", ""),
                "templateType": template.get("templateType", ""),
                "description": _template_description(template),
                "body": _template_storage_body(template),
            },
            indent=2,
            ensure_ascii=False,
        )
    except MCPAtlassianAuthenticationError as e:
        logger.error(f"Authentication error fetching template {template_id}: {e}")
        raise
    except Exception as e:
        logger.error(f"Error fetching template {template_id}: {e}")
        raise


@confluence_mcp.tool(
    tags={"confluence", "write", "toolset:confluence_templates"},
    annotations={"title": "Create Page from Template", "destructiveHint": False},
)
@check_write_access
async def create_page_from_template(
    ctx: Context,
    space_key: Annotated[
        str,
        Field(description="Key of the space in which to create the page."),
    ],
    title: Annotated[
        str,
        Field(description="Title for the new page."),
    ],
    template_id: Annotated[
        str,
        Field(description="ID of the template to use as the page body."),
    ],
    parent_id: Annotated[
        str | None,
        Field(
            default=None,
            description="Optional ID of the parent page.",
        ),
        BeforeValidator(lambda x: str(x) if x is not None else None),
    ] = None,
) -> str:
    """Create a new Cloud page pre-populated with a template's body.

    This operation is only available for Confluence Cloud.
    Fetches the named template and creates a page with its storage-format
    content.  The page can be edited afterwards via confluence_update_page.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)

    try:
        result = await run_fetcher_call(
            confluence_fetcher.create_page_from_template,
            space_key=space_key,
            title=title,
            template_id=template_id,
            parent_id=parent_id,
        )
        return json.dumps(result, indent=2, ensure_ascii=False)
    except MCPAtlassianAuthenticationError as e:
        logger.error(f"Authentication error creating page from template: {e}")
        raise
    except Exception as e:
        logger.error(f"Error creating page from template {template_id}: {e}")
        raise


@confluence_mcp.tool(
    tags={"confluence", "read", "toolset:confluence_pages"},
    annotations={"title": "Get Page Restrictions", "readOnlyHint": True},
)
async def get_page_restrictions(
    ctx: Context,
    page_id: Annotated[str, Field(description="The ID of the page")],
) -> str:
    """Get view and edit restrictions for a Confluence page.

    Returns the current restriction lists for the read (view) and update (edit)
    operations.  An empty list means the page is unrestricted for that operation.

    Args:
        ctx: The FastMCP context.
        page_id: The ID of the page.

    Returns:
        JSON string with ``read`` and ``update`` restriction lists, each
        containing ``users`` (account IDs) and ``groups`` (group names).

    Raises:
        ValueError: If Confluence client is not configured or available.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    restrictions = await run_fetcher_call(
        confluence_fetcher.get_page_restrictions, page_id=page_id
    )
    return json.dumps(restrictions, indent=2, ensure_ascii=False)


@confluence_mcp.tool(
    tags={"confluence", "write", "toolset:confluence_pages"},
    annotations={"title": "Set Page Restrictions", "destructiveHint": True},
)
@check_write_access
async def set_page_restrictions(
    ctx: Context,
    page_id: Annotated[str, Field(description="The ID of the page to restrict")],
    read_users: Annotated[
        list[str] | None,
        Field(
            description=(
                "(Optional) Account IDs (Cloud) or usernames (Server/DC) "
                "allowed to view the page. Empty list = unrestricted."
            ),
            default=None,
            json_schema_extra={"items": {"type": "string"}},
        ),
    ] = None,
    read_groups: Annotated[
        list[str] | None,
        Field(
            description="(Optional) Group names allowed to view the page.",
            default=None,
            json_schema_extra={"items": {"type": "string"}},
        ),
    ] = None,
    edit_users: Annotated[
        list[str] | None,
        Field(
            description=(
                "(Optional) Account IDs (Cloud) or usernames (Server/DC) "
                "allowed to edit the page."
            ),
            default=None,
            json_schema_extra={"items": {"type": "string"}},
        ),
    ] = None,
    edit_groups: Annotated[
        list[str] | None,
        Field(
            description="(Optional) Group names allowed to edit the page.",
            default=None,
            json_schema_extra={"items": {"type": "string"}},
        ),
    ] = None,
) -> str:
    """Set view and edit restrictions on a Confluence page.

    Replaces all existing restrictions with the provided lists.  Omitting all
    parameters (or passing empty lists) removes all restrictions.

    Args:
        ctx: The FastMCP context.
        page_id: The ID of the page to restrict.
        read_users: Account IDs / usernames allowed to view the page.
        read_groups: Group names allowed to view the page.
        edit_users: Account IDs / usernames allowed to edit the page.
        edit_groups: Group names allowed to edit the page.

    Returns:
        JSON string with the updated restriction lists.

    Raises:
        ValueError: If Confluence client is not configured or available.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    result = await run_fetcher_call(
        confluence_fetcher.set_page_restrictions,
        page_id=page_id,
        read_users=read_users,
        read_groups=read_groups,
        edit_users=edit_users,
        edit_groups=edit_groups,
    )
    return json.dumps(
        {"message": "Page restrictions updated successfully", "restrictions": result},
        indent=2,
        ensure_ascii=False,
    )


@confluence_mcp.tool(
    tags={"confluence", "write", "toolset:confluence_pages"},
    annotations={"title": "Copy Page", "destructiveHint": True},
)
@check_write_access
async def copy_page(
    ctx: Context,
    source_page_id: Annotated[str, Field(description="The ID of the page to copy")],
    destination_space_key: Annotated[
        str,
        Field(description="Space key for the new page (e.g. 'DEV', 'TEAM')"),
    ],
    new_title: Annotated[str, Field(description="Title for the new copied page")],
    destination_parent_id: Annotated[
        str | None,
        Field(
            description=(
                "(Optional) Parent page ID in the destination space. "
                "When omitted the page is created at the space root."
            ),
            default=None,
        ),
        BeforeValidator(lambda x: str(x) if x is not None else None),
    ] = None,
    copy_attachments: Annotated[
        bool,
        Field(
            description=(
                "(Optional) Whether to copy attachments to the new page. "
                "Defaults to true. Only supported on Confluence Cloud."
            ),
            default=True,
        ),
    ] = True,
) -> str:
    """Copy a Confluence page to a new location.

    On Confluence Cloud the native copy endpoint is used.  On Server/Data Center
    the page body is fetched and a new page is created manually (attachments are
    not copied in the Server/DC path).

    Args:
        ctx: The FastMCP context.
        source_page_id: The ID of the page to copy.
        destination_space_key: Space key for the new page.
        new_title: Title for the new copied page.
        destination_parent_id: Optional parent page ID in the destination space.
        copy_attachments: Whether to copy attachments (Cloud only).

    Returns:
        JSON string representing the new page.

    Raises:
        ValueError: If Confluence client is not configured or available.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    page = await run_fetcher_call(
        confluence_fetcher.copy_page,
        source_page_id=source_page_id,
        destination_space_key=destination_space_key,
        new_title=new_title,
        destination_parent_id=destination_parent_id,
        copy_attachments=copy_attachments,
    )
    return json.dumps(
        {"message": "Page copied successfully", "page": page.to_simplified_dict()},
        indent=2,
        ensure_ascii=False,
    )


@confluence_mcp.tool(
    tags={"confluence", "read", "toolset:confluence_permissions"},
    annotations={"title": "Check Content Permissions", "readOnlyHint": True},
)
async def check_content_permissions(
    ctx: Context,
    content_id: Annotated[
        str,
        Field(
            description=(
                "Confluence content ID (page, blog post, comment, or attachment). "
                "Example: '123456789'"
            )
        ),
    ],
    user_identifier: Annotated[
        str,
        Field(
            description=(
                "Account ID of the user (for subject_type='user') or group ID "
                "(for subject_type='group'). "
                "Example user account ID: '5b10a2844c20165700ede21g'"
            )
        ),
    ],
    operation: Annotated[
        str,
        Field(
            description=(
                "The operation to check. Common values: 'read', 'update', 'delete', "
                "'export', 'purge', 'administer', 'create_or_delete_from_view'."
            )
        ),
    ],
    subject_type: Annotated[
        str,
        Field(
            description=(
                "Whether the subject is a 'user' or a 'group'. Defaults to 'user'."
            ),
            default="user",
        ),
    ] = "user",
) -> str:
    """Check whether a user or group can perform an operation on specific content.

    Wraps POST /wiki/rest/api/content/{id}/permission/check.

    Note: This tool is only available for Confluence Cloud. Server/Data Center
    instances use different permission APIs.

    Returns a JSON object with a 'hasPermission' boolean indicating whether
    the subject has the requested permission on the content.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    result = await run_fetcher_call(
        confluence_fetcher.check_content_permissions,
        content_id=content_id,
        user_identifier=user_identifier,
        operation=operation,
        subject_type=subject_type,
    )
    return json.dumps(result, indent=2, ensure_ascii=False)


@confluence_mcp.tool(
    tags={"confluence", "read", "toolset:confluence_permissions"},
    annotations={"title": "Get Space Permissions", "readOnlyHint": True},
)
async def get_space_permissions(
    ctx: Context,
    space_id: Annotated[
        str,
        Field(
            description=(
                "Numeric ID of the Confluence space. This is the internal space ID, "
                "not the space key. Example: '98304'. You can find the space ID from "
                "the Confluence REST API (GET /wiki/api/v2/spaces) or from the "
                "space URL."
            )
        ),
    ],
    limit: Annotated[
        int,
        Field(
            description=(
                "Maximum number of permission entries to return. Defaults to 25."
            ),
            default=25,
            ge=1,
        ),
    ] = 25,
    cursor: Annotated[
        str | None,
        Field(
            description="Optional pagination cursor from a previous response.",
            default=None,
        ),
    ] = None,
) -> str:
    """List all permission assignments for a Confluence space.

    Wraps GET /wiki/api/v2/spaces/{id}/permissions.

    Note: This tool is only available for Confluence Cloud. Server/Data Center
    instances use different permission APIs.

    Returns a JSON object with a 'results' list of permission assignment objects.
    Each entry contains the principal (user or group), the operation permitted,
    and the target. Use this to audit who has access to a space.
    """
    confluence_fetcher = await get_confluence_fetcher(ctx)
    result = await run_fetcher_call(
        confluence_fetcher.get_space_permissions,
        space_id=space_id,
        limit=limit,
        cursor=cursor,
    )
    return json.dumps(result, indent=2, ensure_ascii=False)
