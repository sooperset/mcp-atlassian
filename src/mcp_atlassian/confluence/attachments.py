"""Attachment operations for Confluence API."""

import logging
import mimetypes
import os
import re
import urllib.parse
from pathlib import Path
from typing import Any

from requests import Response
from requests.exceptions import HTTPError

from ..models.confluence import ConfluenceAttachment
from ..utils.io import (
    deduplicate_filename,
    get_file_root,
    is_in_cwd_root,
    open_confined,
    sanitize_attachment_filename,
    validate_safe_path,
)
from ..utils.media import (
    ATTACHMENT_MAX_BYTES,
    AttachmentTooLargeError,
    read_capped,
)
from ..utils.ssrf_adapter import (
    ensure_attachment_origin,
    loggable_error,
    loggable_url,
)
from ..utils.urls import path_segment, resolve_relative_url
from .client import ConfluenceClient
from .protocols import AttachmentsOperationsProto
from .v2_adapter import ConfluenceV2Adapter

# Configure logging
logger = logging.getLogger("mcp-confluence")

#: Confluence attachment IDs: ``att`` followed by digits, or bare digits.
#: Anything else (``/``, ``..``, ``%2F``, ``?``) would be interpolated into an
#: authenticated REST URL and could reach endpoints the tool never intends.
ATTACHMENT_ID_PATTERN = r"^(att)?\d+$"
_ATTACHMENT_ID_RE = re.compile(ATTACHMENT_ID_PATTERN)

#: How much of an error response body is kept in an upload error message.
_ERROR_BODY_LIMIT = 500


def _raise_for_status_with_body(response: Response) -> None:
    """Raise for an HTTP error status, keeping Confluence's reason in the message.

    ``raise_for_status`` reports the status line only, so the reason Confluence
    gives in the body (for example a rejected comment) would be lost.

    Args:
        response: The response to check.

    Raises:
        HTTPError: If the status is 4xx or 5xx.
    """
    try:
        response.raise_for_status()
    except HTTPError as e:
        body = response.text.strip()
        if not body:
            raise
        msg = f"{e}: {body[:_ERROR_BODY_LIMIT]}"
        raise HTTPError(msg, response=response) from e


#: Media type the draw.io macro looks up its diagram attachment by.
DRAWIO_MEDIA_TYPE = "application/vnd.jgraph.mxfile"

#: How many leading bytes are read to recognise a draw.io diagram.
_SNIFF_BYTES = 256


def _read_head(file_obj: Any) -> bytes:
    """Return the first bytes of an upload without moving its read position.

    Args:
        file_obj: Raw bytes or a seekable file object.

    Returns:
        Up to ``_SNIFF_BYTES`` leading bytes, or ``b""`` if they cannot be read
        without consuming the stream.
    """
    if isinstance(file_obj, bytes | bytearray | memoryview):
        return bytes(file_obj[:_SNIFF_BYTES])
    seekable = getattr(file_obj, "seekable", None)
    if not callable(seekable) or not hasattr(file_obj, "read"):
        return b""
    try:
        if not seekable():
            return b""
        pos = file_obj.tell()
        head = file_obj.read(_SNIFF_BYTES)
        file_obj.seek(pos)
    except (OSError, ValueError):
        return b""
    if isinstance(head, str):
        return head.encode("utf-8", "ignore")
    return bytes(head) if isinstance(head, bytes | bytearray) else b""


def _is_drawio_diagram(head: bytes) -> bool:
    """Tell whether content starts like a draw.io diagram (``<mxfile``).

    Args:
        head: Leading bytes of the content.

    Returns:
        True if the content is a draw.io diagram.
    """
    head = head.removeprefix(b"\xef\xbb\xbf").lstrip()
    if head.startswith(b"<?xml"):
        head = head.partition(b"?>")[2].lstrip()
    return head.startswith(b"<mxfile")


def _guess_attachment_content_type(filename: str, file_obj: Any) -> str:
    """Pick the multipart Content-Type for an attachment upload.

    Confluence Server/DC stores the part's type as the attachment's media
    type. The draw.io macro finds its diagram by
    ``application/vnd.jgraph.mxfile`` and shows "Error: 404" for one stored as
    ``application/octet-stream``. draw.io names a diagram attachment after the
    diagram title, without an extension, so it is recognised by its
    ``<mxfile`` header before the filename is consulted: a title such as
    ``Network.com`` must not be taken for an extension.

    Args:
        filename: Name of the attachment.
        file_obj: Raw bytes or a seekable file object to upload. A file
            object's read position is left unchanged.

    Returns:
        The media type to send, ``application/octet-stream`` if none is known.
    """
    if filename.lower().endswith(".drawio") or _is_drawio_diagram(_read_head(file_obj)):
        return DRAWIO_MEDIA_TYPE
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


#: Key under which ``_send_attachment_request`` reports, on the attachment it
#: returns, that the file was stored but its comment was not.
_COMMENT_WARNING_KEY = "mcp_comment_warning"


def _comment_warning(attachment: Any) -> dict[str, str]:
    """Return the ``warning`` entry for an upload result, if there is one."""
    warning = (
        attachment.get(_COMMENT_WARNING_KEY) if isinstance(attachment, dict) else None
    )
    return {"warning": warning} if warning else {}


def validate_attachment_id(attachment_id: str) -> str:
    """Return *attachment_id* if it is a well-formed Confluence attachment ID.

    Args:
        attachment_id: The caller-supplied attachment ID.

    Returns:
        The attachment ID unchanged.

    Raises:
        ValueError: If the ID is not ``att<digits>`` or ``<digits>``.
    """
    if not isinstance(attachment_id, str) or not _ATTACHMENT_ID_RE.fullmatch(
        attachment_id
    ):
        msg = (
            f"Invalid attachment ID {attachment_id!r}: expected 'att' followed "
            "by digits (e.g. 'att123456789')"
        )
        raise ValueError(msg)
    return attachment_id


class AttachmentsMixin(ConfluenceClient, AttachmentsOperationsProto):
    """Mixin for Confluence attachment operations."""

    @property
    def _v2_adapter(self) -> ConfluenceV2Adapter | None:
        """Get v2 API adapter for OAuth authentication.

        Returns:
            ConfluenceV2Adapter instance if OAuth is configured, None otherwise
        """
        if self.config.auth_type == "oauth" and self.config.is_cloud:
            return ConfluenceV2Adapter(
                session=self.confluence._session, base_url=self.confluence.url
            )
        return None

    def _rest_base_url(self) -> str:
        """Return the base URL for direct attachment REST API calls.

        Cloud OAuth uses the Atlassian API gateway URL on the underlying client,
        while other authentication methods use the configured site URL. The
        shared helper also adds the Cloud ``/wiki`` prefix when needed.

        Returns:
            The base URL to use for direct REST API calls.
        """
        return self._v1_rest_base_url()

    def _ensure_same_origin(self, url: str) -> None:
        """Reject an attachment URL that points away from the Confluence host.

        The session sends the configured credentials with every request, so a
        download link naming another host would forward them there.

        Args:
            url: The absolute URL about to be fetched.

        Raises:
            ValueError: If *url* is not on the Confluence origin or under
                MCP_ALLOWED_URL_DOMAINS.
        """
        ensure_attachment_origin(
            url, (self.config.url, getattr(self.confluence, "url", None))
        )

    def _resolve_attachment_download_url(
        self,
        download_url: str | None,
        attachment_id: str | None = None,
        content_id: str | None = None,
    ) -> str:
        """Resolve an attachment's download URL to an absolute URL.

        Confluence Cloud removed the legacy ``/download/attachments/{cid}/{file}``
        endpoint that the attachment's ``_links.download`` still points to; it now
        returns 401 for API-token / scoped-token auth (while metadata endpoints
        keep working). Depending on ``config.attachment_download_use_v1`` this
        rewrites the link to the v1 REST endpoint
        ``/rest/api/content/{cid}/child/attachment/{aid}/download`` (which still
        authenticates correctly):

        - ``None`` (default): auto — v1 on Cloud, the legacy link on Server/DC.
        - ``True``: always use v1.
        - ``False``: always use the legacy link.

        Args:
            download_url: The (possibly relative) download link from the API.
            attachment_id: The attachment ID (e.g. ``att123``); required for v1.
            content_id: The parent content ID. If omitted, it is parsed from the
                legacy download link.

        Returns:
            An absolute URL to fetch the attachment binary from, or an empty
            string when ``download_url`` is falsy.
        """
        resolved = (
            resolve_relative_url(download_url, self._rest_base_url())
            if download_url
            else ""
        )
        use_v1 = self.config.attachment_download_use_v1
        if use_v1 is None:
            # Auto: Cloud removed the legacy endpoint, so default to v1 there;
            # Server/DC keeps the legacy link.
            use_v1 = self.config.is_cloud
        if not (use_v1 and attachment_id and download_url):
            return resolved

        parsed = urllib.parse.urlsplit(download_url)
        if not content_id:
            # Legacy path form: /download/attachments/{content_id}/{filename}
            # (match with or without a leading slash on the path).
            marker = "download/attachments/"
            if marker not in parsed.path:
                logger.debug(
                    "Could not derive content_id from download URL %s; "
                    "falling back to the original link",
                    download_url,
                )
                return resolved
            content_id = parsed.path.split(marker, 1)[1].split("/", 1)[0]

        base = self._rest_base_url()
        # v1 "Get attachment download" endpoint — not part of the deprecated
        # /download/attachments/... paths. See:
        # https://developer.atlassian.com/cloud/confluence/rest/v1/api-group-content---attachments/
        v1_url = (
            f"{base}/rest/api/content/{path_segment(content_id)}"
            f"/child/attachment/{path_segment(attachment_id)}/download"
        )
        # Keep only the documented ``version`` query param (the endpoint honours
        # it) so a version-specific link still resolves to that version; drop the
        # other legacy params (api / cacheVersion / modificationDate).
        version = urllib.parse.parse_qs(parsed.query).get("version", [None])[0]
        if version:
            v1_url = f"{v1_url}?{urllib.parse.urlencode({'version': version})}"
        return v1_url

    def upload_attachment(
        self,
        content_id: str,
        file_path: str,
        comment: str | None = None,
        minor_edit: bool = True,
    ) -> dict[str, Any]:
        """
        Upload a single attachment to Confluence content.

        Args:
            content_id: The Confluence content ID
            file_path: The path to the file to upload
            comment: Optional comment for the attachment
            minor_edit: Whether this is a minor edit (default: True)

        Returns:
            A dictionary with upload result information
        """
        if not content_id:
            logger.error("No content ID provided for attachment upload")
            return {"success": False, "error": "No content ID provided"}

        if not file_path:
            logger.error("No file path provided for attachment upload")
            return {"success": False, "error": "No file path provided"}

        try:
            # Confine the upload source to the workspace before it is read: reject
            # traversal/absolute paths that escape CWD (arbitrary file read /
            # exfiltration via a caller-supplied file_path).
            file_path = str(validate_safe_path(file_path))

            # Check if file exists
            if not os.path.exists(file_path):
                logger.error(f"File not found: {file_path}")
                return {"success": False, "error": f"File not found: {file_path}"}

            logger.info(
                f"Uploading attachment from {file_path} to content {content_id} (minor_edit={minor_edit})"
            )

            # Use direct REST API call to support minorEdit parameter
            filename = os.path.basename(file_path)
            attachment = self._upload_attachment_direct(
                content_id, file_path, filename, comment, minor_edit
            )

            if attachment:
                file_size = os.path.getsize(file_path)
                logger.info(
                    f"Successfully uploaded attachment {filename} to content {content_id} (size: {file_size} bytes)"
                )
                return {
                    "success": True,
                    "content_id": content_id,
                    "filename": filename,
                    "size": file_size,
                    "id": attachment.get("id")
                    if isinstance(attachment, dict)
                    else None,
                    **_comment_warning(attachment),
                }
            else:
                logger.error(
                    f"Failed to upload attachment {filename} to content {content_id}"
                )
                return {
                    "success": False,
                    "error": f"Failed to upload attachment {filename} to content {content_id}",
                }

        except Exception as e:
            error_msg = str(e)
            logger.error(f"Error uploading attachment: {error_msg}")
            return {"success": False, "error": error_msg}

    def upload_attachments(
        self,
        content_id: str,
        file_paths: list[str],
        comment: str | None = None,
        minor_edit: bool = True,
    ) -> dict[str, Any]:
        """
        Upload multiple attachments to Confluence content.

        Args:
            content_id: The Confluence content ID
            file_paths: List of paths to files to upload
            comment: Optional comment for the attachments
            minor_edit: Whether this is a minor edit (default: True)

        Returns:
            A dictionary with upload results
        """
        if not content_id:
            logger.error("No content ID provided for attachment upload")
            return {"success": False, "error": "No content ID provided"}

        if not file_paths:
            logger.error("No file paths provided for attachment upload")
            return {"success": False, "error": "No file paths provided"}

        logger.info(f"Uploading {len(file_paths)} attachments to content {content_id}")

        # Upload each attachment
        uploaded = []
        failed = []

        for file_path in file_paths:
            result = self.upload_attachment(content_id, file_path, comment, minor_edit)

            if result.get("success"):
                entry = {
                    "filename": result.get("filename"),
                    "size": result.get("size"),
                    "id": result.get("id"),
                }
                if warning := result.get("warning"):
                    entry["warning"] = warning
                uploaded.append(entry)
            else:
                failed.append(
                    {
                        "filename": os.path.basename(file_path),
                        "error": result.get("error"),
                    }
                )

        return {
            "success": bool(uploaded),
            "content_id": content_id,
            "total": len(file_paths),
            "uploaded": uploaded,
            "failed": failed,
        }

    def upload_attachment_from_content(
        self,
        content_id: str,
        filename: str,
        content: bytes,
        comment: str | None = None,
        minor_edit: bool = True,
    ) -> dict[str, Any]:
        """
        Upload a single attachment from in-memory bytes.

        This is the filesystem-free counterpart to ``upload_attachment``. It is
        intended for deployments where the server cannot read host file paths
        (for example, a remote or containerized MCP server): the caller provides
        the raw file content directly instead of a path.

        Args:
            content_id: The Confluence content ID
            filename: Name of the attachment (determines title and file type)
            content: Raw file bytes to upload
            comment: Optional comment for the attachment
            minor_edit: Whether this is a minor edit (default: True)

        Returns:
            A dictionary with upload result information
        """
        if not content_id:
            logger.error("No content ID provided for attachment upload")
            return {"success": False, "error": "No content ID provided"}

        if not filename:
            logger.error("No filename provided for attachment upload")
            return {"success": False, "error": "No filename provided"}

        if content is None:
            logger.error("No file content provided for attachment upload")
            return {"success": False, "error": "No file content provided"}

        try:
            logger.info(
                f"Uploading attachment {filename} ({len(content)} bytes) to "
                f"content {content_id} (minor_edit={minor_edit})"
            )

            attachment = self._upload_attachment_from_bytes(
                content_id, filename, content, comment, minor_edit
            )

            if attachment:
                logger.info(
                    f"Successfully uploaded attachment {filename} to content "
                    f"{content_id} (size: {len(content)} bytes)"
                )
                return {
                    "success": True,
                    "content_id": content_id,
                    "filename": filename,
                    "size": len(content),
                    "id": attachment.get("id")
                    if isinstance(attachment, dict)
                    else None,
                    **_comment_warning(attachment),
                }

            logger.error(
                f"Failed to upload attachment {filename} to content {content_id}"
            )
            return {
                "success": False,
                "error": (
                    f"Failed to upload attachment {filename} to content {content_id}"
                ),
            }

        except Exception as e:
            error_msg = str(e)
            logger.error(f"Error uploading attachment from content: {error_msg}")
            return {"success": False, "error": error_msg}

    def fetch_attachment_content(self, url: str) -> bytes | None:
        """Fetch attachment content into memory.

        Args:
            url: The URL of the attachment to download.

        Returns:
            The raw bytes of the attachment, or None on failure.

        Raises:
            AttachmentTooLargeError: The body passed the inline size limit.
        """
        if not url:
            logger.error("No URL provided for attachment fetch")
            return None

        try:
            self._ensure_same_origin(url)
            logger.info(f"Fetching attachment from {loggable_url(url)}")
            response = self.confluence._session.get(url, stream=True)
            try:
                response.raise_for_status()

                data = read_capped(response, ATTACHMENT_MAX_BYTES)
                logger.info(
                    f"Successfully fetched attachment from {loggable_url(url)} "
                    f"(size: {len(data)} bytes)"
                )
                return data
            finally:
                response.close()

        except AttachmentTooLargeError:
            logger.warning(
                f"Attachment from {loggable_url(url)} is larger than "
                f"{ATTACHMENT_MAX_BYTES} bytes; stopped reading"
            )
            raise
        except Exception as e:
            logger.error(f"Error fetching attachment: {loggable_error(e)}")
            return None

    def download_attachment(self, url: str, target_path: str) -> bool:
        """
        Download a Confluence attachment to the specified path.

        Args:
            url: The URL of the attachment to download
            target_path: The path where the attachment should be saved

        Returns:
            True if successful, False otherwise
        """
        if not url:
            logger.error("No URL provided for attachment download")
            return False

        try:
            # Relative paths resolve against the configured file root (the
            # working directory unless MCP_ATLASSIAN_FILES_DIR or a remote
            # transport sets another one).
            if not os.path.isabs(target_path):
                target_path = os.path.normpath(
                    os.path.join(get_file_root(), target_path)
                )

            # Guard against path traversal (resolves symlinks)
            validate_safe_path(target_path)

            # Do not write into the working-directory root itself: a file landing
            # there could overwrite an importable module and gain code execution
            # on import. Same guard as the Jira download path.
            if is_in_cwd_root(target_path):
                logger.error(
                    f"Refusing to download into the working-directory root: {target_path}"
                )
                return False

            self._ensure_same_origin(url)
            logger.info(
                f"Downloading attachment from {loggable_url(url)} to {target_path}"
            )

            # Create the directory if it doesn't exist
            os.makedirs(os.path.dirname(target_path), exist_ok=True)

            # Use the Confluence session to download the file
            response = self.confluence._session.get(url, stream=True)
            try:
                response.raise_for_status()

                # Write the file to disk. open_confined re-checks the boundary
                # on the descriptor it opens, so a symlink swapped in since the
                # validation above cannot redirect the write.
                with open_confined(target_path, "wb") as f:
                    for chunk in response.iter_content(chunk_size=8192):
                        f.write(chunk)
            finally:
                response.close()

            # Verify the file was created
            if os.path.exists(target_path):
                file_size = os.path.getsize(target_path)
                logger.info(
                    f"Successfully downloaded attachment to {target_path} (size: {file_size} bytes)"
                )
                return True
            else:
                logger.error(f"File was not created at {target_path}")
                return False

        except Exception as e:
            logger.error(f"Error downloading attachment: {loggable_error(e)}")
            return False

    def download_content_attachments(
        self, content_id: str, target_dir: str
    ) -> dict[str, Any]:
        """
        Download all attachments for Confluence content.

        Args:
            content_id: The Confluence content ID
            target_dir: The directory where attachments should be saved

        Returns:
            A dictionary with download results
        """
        # Relative paths resolve against the configured file root (the
        # working directory unless MCP_ATLASSIAN_FILES_DIR or a remote
        # transport sets another one).
        if not os.path.isabs(target_dir):
            target_dir = os.path.normpath(os.path.join(get_file_root(), target_dir))

        # Guard against path traversal (resolves symlinks)
        validate_safe_path(target_dir)

        logger.info(
            f"Downloading attachments for content {content_id} to directory: {target_dir}"
        )

        # Create the target directory if it doesn't exist
        target_path = Path(target_dir)
        target_path.mkdir(parents=True, exist_ok=True)

        # Get the attachments
        logger.info(f"Fetching attachments for content {content_id}")
        attachments_result = self.get_content_attachments(content_id)

        if not attachments_result.get("success"):
            return attachments_result

        attachment_data = attachments_result.get("attachments", [])

        if not attachment_data:
            return {
                "success": True,
                "message": f"No attachments found for content {content_id}",
                "downloaded": [],
                "failed": [],
            }

        # Create ConfluenceAttachment objects for each attachment
        attachments = []
        for attachment in attachment_data:
            if isinstance(attachment, dict):
                attachments.append(ConfluenceAttachment.from_api_response(attachment))

        # Download each attachment
        downloaded = []
        failed = []
        used_filenames: set[str] = set()

        for attachment in attachments:
            if not attachment.download_url:
                logger.warning(f"No download URL for attachment {attachment.title}")
                failed.append(
                    {
                        "filename": attachment.title,
                        "error": "No download URL available",
                    }
                )
                continue

            # Create a safe filename, disambiguating two different attachment
            # titles that happen to sanitize to the same one (e.g. a literal
            # colon vs. an underscore in otherwise-identical names) so the
            # second download doesn't silently overwrite the first.
            safe_filename = deduplicate_filename(
                sanitize_attachment_filename(attachment.title), used_filenames
            )
            file_path = target_path / safe_filename

            # Resolve to an absolute URL (and optionally the v1 endpoint)
            download_url = self._resolve_attachment_download_url(
                attachment.download_url,
                attachment_id=attachment.id,
                content_id=content_id,
            )

            # Download the attachment
            success = self.download_attachment(download_url, str(file_path))

            if success:
                downloaded.append(
                    {
                        "filename": attachment.title,
                        "path": str(file_path),
                        "size": attachment.file_size,
                    }
                )
            else:
                failed.append(
                    {"filename": attachment.title, "error": "Download failed"}
                )

        return {
            "success": True,
            "content_id": content_id,
            "total": len(attachments),
            "downloaded": downloaded,
            "failed": failed,
        }

    def get_content_attachments(
        self,
        content_id: str,
        start: int = 0,
        limit: int = 50,
        filename: str | None = None,
        media_type: str | None = None,
    ) -> dict[str, Any]:
        """
        Get all attachments for Confluence content.

        Args:
            content_id: The Confluence content ID
            start: Starting index for pagination
            limit: Maximum number of results to return
            filename: Optional filename filter (exact match)
            media_type: Optional MIME type filter (exact match)

        Returns:
            A dictionary with attachment information
        """
        if not content_id:
            logger.error("No content ID provided for getting attachments")
            return {"success": False, "error": "No content ID provided"}

        try:
            logger.info(f"Fetching attachments for content {content_id}")

            # Use v2 API for OAuth authentication, v1 API for token/basic auth
            v2_adapter = self._v2_adapter
            if v2_adapter:
                logger.debug(
                    f"Using v2 API for OAuth authentication to get attachments for '{content_id}'"
                )
                # V2 API supports server-side filtering
                response = v2_adapter.get_page_attachments(
                    page_id=content_id,
                    start=start,
                    limit=limit,
                    filename=filename,
                    media_type=media_type,
                )
            else:
                logger.debug(
                    f"Using v1 API for token/basic authentication to get attachments for '{content_id}'"
                )
                # V1 API doesn't support filtering - fetch all, then filter client-side
                response = self.confluence.get_attachments_from_content(
                    path_segment(content_id), start=start, limit=limit
                )

            attachments = response.get("results", [])
            total = response.get("size", 0)

            # Apply client-side filtering for V1 API when filters are specified
            if not v2_adapter and (filename or media_type):
                filtered = []
                for att in attachments:
                    # Filter by filename (exact match)
                    if filename and att.get("title") != filename:
                        continue
                    # Filter by media_type (exact match)
                    if media_type and att.get("mediaType") != media_type:
                        continue
                    filtered.append(att)

                attachments = filtered
                total = len(filtered)
                logger.debug(
                    f"Client-side filtering: {len(filtered)} of {response.get('size', 0)} attachments matched"
                )

            logger.info(
                f"Retrieved {len(attachments)} attachments for content {content_id}"
            )

            return {
                "success": True,
                "content_id": content_id,
                "attachments": attachments,
                "total": total,
                "start": start,
                "limit": limit,
            }

        except Exception as e:
            error_msg = str(e)
            logger.error(f"Error getting attachments: {error_msg}")
            return {"success": False, "error": error_msg}

    def _upload_attachment_direct(
        self,
        content_id: str,
        file_path: str,
        filename: str,
        comment: str | None,
        minor_edit: bool,
    ) -> dict[str, Any] | None:
        """
        Upload attachment using direct REST API call.

        This method uses the Confluence REST API directly to support
        the minorEdit parameter, which is not available in the
        atlassian-python-api library's attach_file() method.

        Args:
            content_id: The Confluence content ID
            file_path: Full path to the file
            filename: Name of the file
            comment: Optional comment for the attachment
            minor_edit: Whether this is a minor edit

        Returns:
            Attachment metadata dict if successful, None otherwise
        """
        try:
            with open_confined(file_path, "rb") as file_handle:
                return self._send_attachment_request(
                    content_id, filename, file_handle, comment, minor_edit
                )
        except Exception as e:
            logger.error(
                f"Direct API upload failed: {type(e).__name__}: {e}", exc_info=True
            )
            # Propagate error details instead of swallowing them
            raise

    def _upload_attachment_from_bytes(
        self,
        content_id: str,
        filename: str,
        content: bytes,
        comment: str | None,
        minor_edit: bool,
    ) -> dict[str, Any] | None:
        """
        Upload attachment from in-memory bytes using a direct REST API call.

        Unlike ``_upload_attachment_direct`` this never touches the filesystem,
        which is required when the server cannot read host file paths (for
        example when running inside a container).

        Args:
            content_id: The Confluence content ID
            filename: Name of the file (determines the attachment title/type)
            content: Raw file bytes to upload
            comment: Optional comment for the attachment
            minor_edit: Whether this is a minor edit

        Returns:
            Attachment metadata dict if successful, None otherwise
        """
        try:
            return self._send_attachment_request(
                content_id, filename, content, comment, minor_edit
            )
        except Exception as e:
            logger.error(
                f"In-memory API upload failed: {type(e).__name__}: {e}",
                exc_info=True,
            )
            raise

    def _find_attachments_by_filename(
        self,
        content_id: str,
        filename: str,
        *,
        list_url: str,
        headers: dict[str, str],
    ) -> list[dict[str, Any]]:
        """Find the attachments on ``content_id`` whose title is ``filename``.

        Replacing an existing attachment needs its id. Under Cloud OAuth the v1
        list endpoint answers 410 Gone, so ask the v2 API there and keep the v1
        GET for token, basic, and Server/DC auth.
        """
        v2_adapter = self._v2_adapter
        if v2_adapter:
            try:
                results = v2_adapter.get_page_attachments(
                    content_id, filename=filename
                ).get("results", [])
                return [r for r in results if isinstance(r, dict)]
            except Exception as e:
                logger.warning(
                    f"v2 attachment lookup for '{filename}' on {content_id} "
                    f"failed, falling back to v1: {e}"
                )

        encoded_filename = urllib.parse.quote(filename, safe="")
        att_list = self.confluence._session.get(
            f"{list_url}?filename={encoded_filename}",
            headers=headers,
        )
        att_list.raise_for_status()
        return att_list.json().get("results", [])

    def _send_attachment_request(
        self,
        content_id: str,
        filename: str,
        file_obj: Any,
        comment: str | None,
        minor_edit: bool,
    ) -> dict[str, Any]:
        """
        Send the multipart attachment upload request to the Confluence REST API.

        This uses the REST API directly to support the ``minorEdit`` parameter,
        which is not available in the atlassian-python-api library's
        ``attach_file()`` method. ``file_obj`` may be any value accepted by the
        ``requests`` library as multipart content (an open file handle or raw
        ``bytes``).

        Args:
            content_id: The Confluence content ID
            filename: Name of the file
            file_obj: File-like object or raw bytes to upload
            comment: Optional comment for the attachment
            minor_edit: Whether this is a minor edit

        Returns:
            Attachment metadata dict.
        """

        def make_files(
            content: Any, part_comment: str | None, part_type: str | None = None
        ) -> dict[str, Any]:
            # Confluence Cloud rejects a file part without a Content-Type (HTTP 415
            # on /child/attachment/{id}/data), so always send one. Server/DC keeps
            # it as the attachment's media type, which the draw.io macro relies on.
            mime_type = part_type or _guess_attachment_content_type(filename, file_obj)
            files: dict[str, Any] = {"file": (filename, content, mime_type)}
            if part_comment:
                files["comment"] = (None, part_comment, "text/plain; charset=utf-8")
            return files

        # Confluence Cloud reads the create endpoint's comment field as a
        # comma-separated list with one entry per file, and answers HTTP 400
        # ("Must be same number of attachment files and comments") when a
        # single comment contains a comma. No escaping is accepted. The
        # new-version endpoint and the properties update take the text as it
        # is, so such a comment is left out of the create and set afterwards.
        deferred_comment = (
            comment if comment and "," in comment and self.config.is_cloud else None
        )

        base_url = self._rest_base_url()
        url = f"{base_url}/rest/api/content/{path_segment(content_id)}/child/attachment"

        # Server/DC requires "no-check" (with hyphen) to bypass XSRF validation.
        headers = {"X-Atlassian-Token": "no-check"}

        data: dict[str, str] = {}
        if minor_edit is not None:
            data["minorEdit"] = str(minor_edit).lower()

        # Use POST to create a new attachment on Server/DC. PUT on the list
        # endpoint is not supported by Confluence Server/DC.
        response = self.confluence._session.post(
            url,
            headers=headers,
            files=make_files(file_obj, None if deferred_comment else comment),
            data=data,
        )
        created = True

        # Server/DC returns HTTP 400 for an existing attachment name. Look up the
        # attachment ID and POST to its /data endpoint to create a new version.
        if response.status_code == 400 and "same file name" in response.text:
            logger.debug(
                f"Attachment '{filename}' already exists on content {content_id}, "
                "updating existing attachment version"
            )
            att_results = self._find_attachments_by_filename(
                content_id, filename, list_url=url, headers=headers
            )
            if att_results:
                if hasattr(file_obj, "seek"):
                    file_obj.seek(0)
                att_id = att_results[0]["id"]
                update_url = (
                    f"{base_url}/rest/api/content/{path_segment(content_id)}"
                    f"/child/attachment/{path_segment(att_id)}/data"
                )
                response = self.confluence._session.post(
                    update_url,
                    headers=headers,
                    files=make_files(file_obj, comment),
                    data=data,
                )
                # Cloud rejects some otherwise correct part types when the
                # upload creates a new version of an existing attachment
                # (HTTP 415, see CONFCLOUD-85383); application/octet-stream is
                # the documented workaround, so the version POST is retried
                # once with it. The create POST keeps the guessed type.
                if response.status_code == 415 and self.config.is_cloud:
                    logger.debug(
                        f"Attachment '{filename}' new version rejected with 415, "
                        "retrying the file part as application/octet-stream"
                    )
                    if hasattr(file_obj, "seek"):
                        file_obj.seek(0)
                    response = self.confluence._session.post(
                        update_url,
                        headers=headers,
                        files=make_files(
                            file_obj, comment, part_type="application/octet-stream"
                        ),
                        data=data,
                    )
                created = False

        _raise_for_status_with_body(response)

        # Parse response
        result = response.json()

        # Return first result if it's a list
        if isinstance(result, dict) and "results" in result:
            results = result.get("results", [])
            attachment = results[0] if results else result
        else:
            attachment = result

        if deferred_comment and created:
            warning = self._set_attachment_comment(
                content_id, attachment, deferred_comment, minor_edit
            )
            if warning:
                attachment[_COMMENT_WARNING_KEY] = warning
        return attachment

    def _set_attachment_comment(
        self,
        content_id: str,
        attachment: dict[str, Any],
        comment: str,
        minor_edit: bool,
    ) -> str | None:
        """Set the comment of a just-created attachment through its properties.

        The properties update does not create a new attachment version.

        Args:
            content_id: The ID of the content the attachment belongs to.
            attachment: The attachment as returned by the create request.
            comment: The comment text.
            minor_edit: Whether this is a minor edit.

        Returns:
            ``None`` when the comment was set, otherwise why it was not.
        """
        attachment_id = attachment.get("id")
        try:
            validate_attachment_id(str(attachment_id))
            response = self.confluence._session.put(
                f"{self._rest_base_url()}/rest/api/content/{path_segment(content_id)}"
                f"/child/attachment/{path_segment(attachment_id)}",
                json={
                    "id": attachment_id,
                    "type": "attachment",
                    # The current version number: only a new file needs the next.
                    "version": {
                        "number": (attachment.get("version") or {}).get("number", 1),
                        "minorEdit": minor_edit,
                    },
                    "metadata": {"comment": comment},
                },
            )
            _raise_for_status_with_body(response)
        except Exception as e:
            logger.warning(
                f"Attachment {attachment_id} was uploaded to content {content_id} "
                f"but its comment could not be set: {e}"
            )
            return f"The attachment was uploaded but its comment was not set: {e}"
        return None

    def delete_attachment(self, attachment_id: str) -> dict[str, Any]:
        """
        Delete an attachment by ID.

        Args:
            attachment_id: The Confluence attachment ID

        Returns:
            A dictionary with deletion result
        """
        if not attachment_id:
            logger.error("No attachment ID provided for deletion")
            return {"success": False, "error": "No attachment ID provided"}

        try:
            validate_attachment_id(attachment_id)
            logger.info(f"Deleting attachment {attachment_id}")

            # Use v2 API for OAuth authentication, v1 API for token/basic auth
            v2_adapter = self._v2_adapter
            if v2_adapter:
                logger.debug(
                    f"Using v2 API for OAuth authentication to delete attachment '{attachment_id}'"
                )
                v2_adapter.delete_attachment(attachment_id)
            else:
                logger.debug(
                    f"Using v1 API for token/basic authentication to delete attachment '{attachment_id}'"
                )
                # Use v1 API endpoint for deletion
                base_url = self._rest_base_url()
                url = f"{base_url}/rest/api/content/{path_segment(attachment_id)}"
                response = self.confluence._session.delete(url)
                response.raise_for_status()

            logger.info(f"Successfully deleted attachment {attachment_id}")

            return {
                "success": True,
                "attachment_id": attachment_id,
                "message": "Attachment deleted successfully",
            }

        except Exception as e:
            error_msg = str(e)
            logger.error(f"Error deleting attachment: {error_msg}")
            return {"success": False, "error": error_msg}
