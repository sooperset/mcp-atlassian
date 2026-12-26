"""Attachment operations for Jira API."""

import logging
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

from ..exceptions import MCPAtlassianAuthenticationError
from ..models.jira import JiraAttachment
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
    AttachmentBudget,
    AttachmentTooLargeError,
    guess_attachment_type,
    read_capped,
)
from ..utils.ssrf_adapter import (
    ensure_attachment_origin,
    loggable_error,
    loggable_url,
    url_origin,
)
from ..utils.urls import make_ssrf_redirect_hook, path_segment
from .client import JiraClient
from .protocols import AttachmentsOperationsProto

# Configure logging
logger = logging.getLogger("mcp-jira")

# Jira Cloud's attachment-content endpoint redirects to the Media Services
# download URL (e.g. ``https://api.media.atlassian.com/file/{uuid}/binary``).
# The media file UUID is the path segment after ``/file/``. Match on that
# fragment only — the host varies (api.media.atlassian.com, api-private.*, and
# outbound proxies all appear), so anchoring on the host is fragile.
_MEDIA_FILE_UUID_RE = re.compile(
    r"/file/([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)

_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_MAX_HOPS = 5
_LOGIN_ERROR = (
    "Jira refused the attachment download with a login page. On Jira Server/Data "
    "Center a personal access token may not be accepted for /secure/attachment "
    "URLs; Basic authentication has worked for them."
)
_OFF_HOST_ERROR = "The attachment host refused the download."
_SNIFF_BYTES = 8192
_STRIP_AUTH: dict[str, str | None] = {
    "Authorization": None,
    "Cookie": None,
    "Proxy-Authorization": None,
}


class _Peeked:
    """A streamed body whose first bytes were already read to sniff it.

    Replays those bytes, then streams the rest, so the body is never held in
    memory in full.
    """

    def __init__(self, response: Any, chunks: Any, head: bytes) -> None:
        self._response = response
        self._chunks = chunks
        self._head = head

    def iter_content(self, chunk_size: int = 8192) -> Any:
        if self._head:
            yield self._head
        yield from self._chunks

    def raise_for_status(self) -> None:
        return None

    def close(self) -> None:
        self._response.close()


def _status(response: Any) -> int | None:
    status = getattr(response, "status_code", None)
    if isinstance(status, bool) or not isinstance(status, int):
        return None
    return status


def _header(response: Any, name: str) -> str:
    headers = getattr(response, "headers", None)
    getter = getattr(headers, "get", None)
    value = getter(name) if callable(getter) else ""
    return value if isinstance(value, str) else ""


def _is_login_url(url: str) -> bool:
    path = urlsplit(url).path.lower().rstrip("/")
    return path.endswith(("/login.jsp", "/login", "/secure/dashboard.jspa"))


_LOGIN_FIELD = re.compile(rb"""name\s*=\s*["']?os_username\b""", re.IGNORECASE)


def _is_login_html(data: bytes) -> bool:
    """Whether *data* is Jira's login form.

    The form field itself is required. A link to ``/login.jsp`` is not enough:
    a saved Jira or Confluence page carries one in its header.
    """
    return _LOGIN_FIELD.search(data[:_SNIFF_BYTES]) is not None


def _rest_content_url(url: str, *, cloud: bool) -> str | None:
    """Return Jira Cloud's REST content URL for a /secure/attachment/ URL.

    Only Cloud documents ``/rest/api/3/attachment/content/{id}``. Jira Server
    and Data Center list no such endpoint, so there is no fallback there.
    """
    if not cloud:
        return None
    parsed = urlsplit(url)
    match = re.match(r"^(.*?)/secure/attachment/([0-9]+)(?:/|$)", parsed.path)
    if match is None:
        return None
    path = f"{match.group(1)}/rest/api/3/attachment/content/{match.group(2)}"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "redirect=false", ""))


def _attachment_id(response: Any) -> str | None:
    """Return the created attachment's id from Jira's response.

    The attachment endpoint answers with a JSON array of created attachments
    (one entry per uploaded file); a single object is also accepted defensively.
    """
    if isinstance(response, dict):
        return response.get("id")
    if isinstance(response, list) and response:
        first = response[0]
        return first.get("id") if isinstance(first, dict) else None
    return None


class AttachmentsMixin(JiraClient, AttachmentsOperationsProto):
    """Mixin for Jira attachment operations."""

    def _ensure_same_origin(self, url: str) -> None:
        """Reject an attachment URL that is not on this fetcher's Jira origin.

        Attachment URLs come from the Jira response. Only the fetcher's own
        URL is trusted (not the operator's JIRA_URL or CONFLUENCE_URL), so a
        fetcher for a request-supplied host cannot be sent elsewhere. Hosts
        under MCP_ALLOWED_URL_DOMAINS are also accepted.

        Args:
            url: The absolute URL about to be fetched.

        Raises:
            ValueError: If *url* is on another origin.
        """
        ensure_attachment_origin(
            url, (self.config.url, getattr(self.jira, "url", None))
        )

    def _post_attachment(self, issue_key: str, filename: str, content: Any) -> Any:
        """Post one file to the attachments endpoint of an issue.

        Args:
            issue_key: The Jira issue key (e.g., 'PROJ-123')
            filename: Name of the attachment; also determines its MIME type
            content: The file content as bytes or a binary file object

        Returns:
            Jira's response to the upload
        """
        # Jira stores the Content-Type of the file part as the attachment's
        # mimeType; without one the attachment has no MIME type at all.
        mime_type = guess_attachment_type(filename)
        base_url = self.jira.resource_url("issue")
        return self.jira.post(
            f"{base_url}/{path_segment(issue_key)}/attachments",
            headers=self.jira.no_check_headers,
            files={"file": (filename, content, mime_type)},
        )

    def _own_origins(self) -> set[Any]:
        origins = {
            url_origin(self.config.url),
            url_origin(getattr(self.jira, "url", None)),
        }
        origins.discard(None)
        return origins

    def _redirect_hook(self) -> Any:
        """Return the response hook for one attachment request.

        This code follows redirects itself, so it sees every 3xx. The session's
        SSRF hook would reject a redirect to this Jira's own host (the login
        page of a private-network Data Center) before it gets here. Redirects
        within the Jira origin pass; every other target still goes through the
        session hook's check.
        """
        own = self._own_origins()
        strict = make_ssrf_redirect_hook()

        def hook(response: Any, **kwargs: Any) -> Any:
            if response.is_redirect and own:
                target = urljoin(response.url, response.headers.get("Location", ""))
                # Both ends must be the Jira origin. A redirect that another
                # host sends to Jira still goes through the strict check.
                if url_origin(response.url) in own and url_origin(target) in own:
                    return response
            return strict(response, **kwargs)

        return hook

    def _session_get(self, url: str, headers: dict[str, str | None] | None) -> Any:
        kwargs: dict[str, Any] = {
            "stream": True,
            "allow_redirects": False,
            "hooks": {"response": [self._redirect_hook()]},
        }
        if headers is not None:
            kwargs["headers"] = headers
        if headers is _STRIP_AUTH:
            # Basic auth lives in the session's ``auth``, which requests applies
            # again while preparing the request; ``None`` headers do not stop
            # it. A per-request ``auth`` replaces the session's.
            kwargs["auth"] = lambda request: request
        return self.jira._session.get(url, **kwargs)

    def _via_rest(self, url: str) -> Any:
        rest = _rest_content_url(url, cloud=bool(self.config.is_cloud))
        if rest is None:
            raise MCPAtlassianAuthenticationError(_LOGIN_ERROR)
        self._ensure_same_origin(rest)
        return self._open_attachment(rest, recover=False, seen=set())

    def _open_attachment(
        self,
        url: str,
        *,
        headers: dict[str, str | None] | None = None,
        recover: bool = True,
        off_host: bool = False,
        seen: set[str] | None = None,
    ) -> Any:
        """Open an attachment, following redirects one hop at a time.

        Args:
            url: The attachment URL.
            headers: Per-request headers; ``None`` values drop a header.
            recover: Try the REST content endpoint after a login challenge.
            off_host: *url* is a redirect hop to another host (a CDN). A
                failure there fails this one file with an ``OSError``; it is
                not a Jira authentication error that would abort a batch.
            seen: URLs already requested in this chain.

        Raises:
            MCPAtlassianAuthenticationError: Jira answered with a login page.
            OSError: The attachment could not be fetched.
        """
        if seen is None:
            seen = set()
        if url in seen or len(seen) >= _MAX_HOPS:
            raise OSError("Too many attachment redirects.")
        seen.add(url)

        def refusal() -> Exception:
            if off_host:
                return OSError(_OFF_HOST_ERROR)
            return MCPAtlassianAuthenticationError(_LOGIN_ERROR)

        response = self._session_get(url, headers)
        status = _status(response)
        if status in _REDIRECTS:
            location = _header(response, "Location").strip()
            response.close()
            if not location:
                raise OSError("Attachment redirect had no Location header.")
            target = urljoin(url, location)
            if _is_login_url(target):
                if not recover:
                    raise refusal()
                return self._via_rest(url)
            if off_host and url_origin(target) in self._own_origins():
                # Another host must not aim an authenticated request at Jira.
                raise OSError(_OFF_HOST_ERROR)
            origin = url_origin(url)
            if origin is not None and origin == url_origin(target) and not off_host:
                self._ensure_same_origin(target)
                return self._open_attachment(
                    target, headers=headers, recover=recover, seen=seen
                )
            return self._open_attachment(
                target,
                headers=_STRIP_AUTH,
                recover=False,
                off_host=True,
                seen=seen,
            )
        if status is not None and status >= 400:
            response.close()
            if not recover:
                raise refusal()
            response.raise_for_status()
            raise OSError(f"Attachment request failed with HTTP {status}")
        try:
            response.raise_for_status()
        except Exception:
            response.close()
            raise
        if "text/html" not in _header(response, "Content-Type").lower():
            return response
        # An HTML body is a login page or a real HTML attachment. Sniff the
        # first bytes and stream the rest, so a large HTML file is not read
        # into memory.
        chunks = iter(response.iter_content(chunk_size=_SNIFF_BYTES))
        head = b""
        try:
            while len(head) < _SNIFF_BYTES:
                chunk = next(chunks, None)
                if chunk is None:
                    break
                head += chunk
        except Exception:
            response.close()
            raise
        if _is_login_html(head):
            response.close()
            if not recover:
                raise refusal()
            return self._via_rest(url)
        return _Peeked(response, chunks, head)

    def download_attachment(self, url: str, target_path: str) -> bool:
        """
        Download a Jira attachment to the specified path.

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

            # Do not write into the working-directory root itself: that is where
            # Python resolves imports first, so a download landing there could
            # overwrite an importable module and gain code execution (GHSA-6vmq).
            # Attachments must be saved into a subdirectory.
            if is_in_cwd_root(target_path):
                logger.error(
                    f"Refusing to download into the working-directory root: {target_path}"
                )
                return False

            logger.info(
                f"Downloading attachment from {loggable_url(url)} to {target_path}"
            )

            # Create the directory if it doesn't exist
            os.makedirs(os.path.dirname(target_path), exist_ok=True)

            self._ensure_same_origin(url)
            response = self._open_attachment(url)
            try:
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

        except MCPAtlassianAuthenticationError:
            raise
        except Exception as e:
            logger.error(f"Error downloading attachment: {loggable_error(e)}")
            return False

    def fetch_attachment_content(self, url: str) -> bytes | None:
        """
        Fetch attachment content into memory.

        Args:
            url: The URL of the attachment to download

        Returns:
            The raw bytes of the attachment, or None on failure

        Raises:
            AttachmentTooLargeError: The body passed the inline size limit.
            MCPAtlassianAuthenticationError: The response was a login page.
        """
        if not url:
            logger.error("No URL provided for attachment fetch")
            return None

        try:
            self._ensure_same_origin(url)
            logger.info(f"Fetching attachment from {loggable_url(url)}")
            response = self._open_attachment(url)
            try:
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
        except MCPAtlassianAuthenticationError:
            raise
        except Exception as e:
            logger.error(f"Error fetching attachment: {loggable_error(e)}")
            return None

    def get_issue_attachments(self, issue_key: str) -> list[JiraAttachment]:
        """Return attachment metadata for a Jira issue without downloading.

        Args:
            issue_key: The Jira issue key (e.g., 'PROJ-123').

        Returns:
            A list of JiraAttachment instances.
        """
        logger.info(f"Fetching attachment metadata for {issue_key}")
        issue_data = self.jira.issue(path_segment(issue_key), fields="attachment")

        if not isinstance(issue_data, dict):
            msg = f"Unexpected return value type from `jira.issue`: {type(issue_data)}"
            logger.error(msg)
            raise TypeError(msg)

        if "fields" not in issue_data:
            logger.error(f"Could not retrieve issue {issue_key}")
            return []

        attachment_data = issue_data.get("fields", {}).get("attachment", [])
        return [
            JiraAttachment.from_api_response(item)
            for item in attachment_data
            if isinstance(item, dict)
        ]

    def get_issue_attachment_contents(self, issue_key: str) -> dict[str, Any]:
        """
        Fetch all attachment contents for a Jira issue into memory.

        Unlike download_issue_attachments, this method does not write to
        the filesystem.  Each attachment is returned as raw bytes so the
        caller (e.g. the MCP server layer) can serialise them however it
        needs (base64 embedded resources, etc.).

        Args:
            issue_key: The Jira issue key (e.g., 'PROJ-123')

        Returns:
            A dictionary with:
                success (bool)
                issue_key (str)
                total (int)
                attachments (list[dict]): each dict has 'filename',
                    'content_type', 'size', and 'data' (bytes)
                failed (list[dict]): each dict has 'filename' and 'error'
        """
        logger.info(f"Fetching attachment contents for {issue_key}")

        issue_data = self.jira.issue(path_segment(issue_key), fields="attachment")

        if not isinstance(issue_data, dict):
            msg = f"Unexpected return value type from `jira.issue`: {type(issue_data)}"
            logger.error(msg)
            raise TypeError(msg)

        if "fields" not in issue_data:
            logger.error(f"Could not retrieve issue {issue_key}")
            return {
                "success": False,
                "error": f"Could not retrieve issue {issue_key}",
            }

        attachment_data = issue_data.get("fields", {}).get("attachment", [])

        if not attachment_data:
            return {
                "success": True,
                "message": f"No attachments found for issue {issue_key}",
                "attachments": [],
                "failed": [],
            }

        attachments: list[JiraAttachment] = []
        for item in attachment_data:
            if isinstance(item, dict):
                attachments.append(JiraAttachment.from_api_response(item))

        if not attachments:
            return {
                "success": True,
                "message": f"No attachments found for issue {issue_key}",
                "attachments": [],
                "failed": [],
            }

        fetched: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        budget = AttachmentBudget()

        def too_large(attachment: JiraAttachment, size: int) -> bool:
            refusal = budget.refusal(size)
            if refusal is None:
                return False
            logger.warning(f"Skipping attachment {attachment.filename}: {refusal}")
            failed.append(
                {
                    "filename": attachment.filename,
                    "error": (
                        f"Attachment '{attachment.filename}' is {refusal} "
                        "Retrieve it directly from Jira."
                    ),
                }
            )
            return True

        for attachment in attachments:
            if not attachment.url:
                logger.warning(f"No URL for attachment {attachment.filename}")
                failed.append(
                    {"filename": attachment.filename, "error": "No URL available"}
                )
                continue

            if too_large(attachment, attachment.size):
                continue

            try:
                data = self.fetch_attachment_content(attachment.url)
            except AttachmentTooLargeError:
                failed.append(
                    {
                        "filename": attachment.filename,
                        "error": (
                            f"Attachment '{attachment.filename}' is larger "
                            "than the 50 MB inline limit. Retrieve it "
                            "directly from Jira."
                        ),
                    }
                )
                continue
            if data is not None and too_large(attachment, len(data)):
                continue
            if data is not None:
                budget.spend(len(data))
                content_type = attachment.content_type or guess_attachment_type(
                    attachment.filename
                )
                fetched.append(
                    {
                        "filename": attachment.filename,
                        "content_type": content_type,
                        "size": len(data),
                        "data": data,
                    }
                )
            else:
                failed.append(
                    {"filename": attachment.filename, "error": "Fetch failed"}
                )

        return {
            "success": True,
            "issue_key": issue_key,
            "total": len(attachments),
            "attachments": fetched,
            "failed": failed,
        }

    def download_issue_attachments(
        self, issue_key: str, target_dir: str
    ) -> dict[str, Any]:
        """
        Download all attachments for a Jira issue.

        Args:
            issue_key: The Jira issue key (e.g., 'PROJ-123')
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
            f"Downloading attachments for {issue_key} to directory: {target_dir}"
        )

        # Create the target directory if it doesn't exist
        target_path = Path(target_dir)
        target_path.mkdir(parents=True, exist_ok=True)

        # Get the issue with attachments
        logger.info(f"Fetching issue {issue_key} with attachments")
        issue_data = self.jira.issue(path_segment(issue_key), fields="attachment")

        if not isinstance(issue_data, dict):
            msg = f"Unexpected return value type from `jira.issue`: {type(issue_data)}"
            logger.error(msg)
            raise TypeError(msg)

        if "fields" not in issue_data:
            logger.error(f"Could not retrieve issue {issue_key}")
            return {"success": False, "error": f"Could not retrieve issue {issue_key}"}

        # Process attachments
        attachments = []
        results = []

        # Extract attachments from the API response
        attachment_data = issue_data.get("fields", {}).get("attachment", [])

        if not attachment_data:
            return {
                "success": True,
                "message": f"No attachments found for issue {issue_key}",
                "downloaded": [],
                "failed": [],
            }

        # Create JiraAttachment objects for each attachment
        for attachment in attachment_data:
            if isinstance(attachment, dict):
                attachments.append(JiraAttachment.from_api_response(attachment))

        # Download each attachment
        downloaded = []
        failed = []
        used_filenames: set[str] = set()

        for attachment in attachments:
            if not attachment.url:
                logger.warning(f"No URL for attachment {attachment.filename}")
                failed.append(
                    {"filename": attachment.filename, "error": "No URL available"}
                )
                continue

            # Create a safe filename, disambiguating two different attachment
            # names that happen to sanitize to the same one (e.g. a literal
            # colon vs. an underscore in otherwise-identical names) so the
            # second download doesn't silently overwrite the first.
            safe_filename = deduplicate_filename(
                sanitize_attachment_filename(attachment.filename), used_filenames
            )
            file_path = target_path / safe_filename

            # Download the attachment
            success = self.download_attachment(attachment.url, str(file_path))

            if success:
                downloaded.append(
                    {
                        "filename": attachment.filename,
                        "path": str(file_path),
                        "size": attachment.size,
                    }
                )
            else:
                failed.append(
                    {"filename": attachment.filename, "error": "Download failed"}
                )

        return {
            "success": True,
            "issue_key": issue_key,
            "total": len(attachments),
            "downloaded": downloaded,
            "failed": failed,
        }

    def upload_attachment(self, issue_key: str, file_path: str) -> dict[str, Any]:
        """
        Upload a single attachment to a Jira issue.

        Args:
            issue_key: The Jira issue key (e.g., 'PROJ-123')
            file_path: The path to the file to upload

        Returns:
            A dictionary with upload result information
        """
        if not issue_key:
            logger.error("No issue key provided for attachment upload")
            return {"success": False, "error": "No issue key provided"}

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

            logger.info(f"Uploading attachment from {file_path} to issue {issue_key}")

            # Use the Jira API to upload the file
            filename = os.path.basename(file_path)
            # Upload from the verified descriptor; add_attachment(filename=...)
            # would reopen the path after the check.
            with open_confined(file_path, "rb") as file:
                attachment = self._post_attachment(issue_key, filename, file)

            if attachment:
                file_size = os.path.getsize(file_path)
                logger.info(
                    f"Successfully uploaded attachment {filename} to {issue_key} (size: {file_size} bytes)"
                )
                return {
                    "success": True,
                    "issue_key": issue_key,
                    "filename": filename,
                    "size": file_size,
                    "id": _attachment_id(attachment),
                }
            else:
                logger.error(f"Failed to upload attachment {filename} to {issue_key}")
                return {
                    "success": False,
                    "error": f"Failed to upload attachment {filename} to {issue_key}",
                }

        except Exception as e:
            error_msg = str(e)
            logger.error(f"Error uploading attachment: {error_msg}")
            return {"success": False, "error": error_msg}

    def upload_attachments(
        self, issue_key: str, file_paths: list[str]
    ) -> dict[str, Any]:
        """
        Upload multiple attachments to a Jira issue.

        Args:
            issue_key: The Jira issue key (e.g., 'PROJ-123')
            file_paths: List of paths to files to upload

        Returns:
            A dictionary with upload results
        """
        if not issue_key:
            logger.error("No issue key provided for attachment upload")
            return {"success": False, "error": "No issue key provided"}

        if not file_paths:
            logger.error("No file paths provided for attachment upload")
            return {"success": False, "error": "No file paths provided"}

        logger.info(f"Uploading {len(file_paths)} attachments to issue {issue_key}")

        # Upload each attachment
        uploaded = []
        failed = []

        for file_path in file_paths:
            result = self.upload_attachment(issue_key, file_path)

            if result.get("success"):
                uploaded.append(
                    {
                        "filename": result.get("filename"),
                        "size": result.get("size"),
                        "id": result.get("id"),
                    }
                )
            else:
                failed.append(
                    {
                        "filename": os.path.basename(file_path),
                        "error": result.get("error"),
                    }
                )

        return {
            "success": bool(uploaded),
            "issue_key": issue_key,
            "total": len(file_paths),
            "uploaded": uploaded,
            "failed": failed,
        }

    def upload_attachment_from_content(
        self, issue_key: str, filename: str, content: bytes
    ) -> dict[str, Any]:
        """
        Upload a single attachment to a Jira issue from in-memory bytes.

        This is the filesystem-free counterpart to ``upload_attachment``. It is
        intended for deployments where the server cannot read host file paths
        (for example, a remote or containerized MCP server): the caller provides
        the raw file content directly instead of a path.

        Args:
            issue_key: The Jira issue key (e.g., 'PROJ-123')
            filename: Name of the attachment (determines title and file type)
            content: Raw file bytes to upload

        Returns:
            A dictionary with upload result information
        """
        if not issue_key:
            logger.error("No issue key provided for attachment upload")
            return {"success": False, "error": "No issue key provided"}

        if not filename:
            logger.error("No filename provided for attachment upload")
            return {"success": False, "error": "No filename provided"}

        if not content:
            logger.error("No file content provided for attachment upload")
            return {"success": False, "error": "No file content provided"}

        try:
            logger.info(
                f"Uploading attachment {filename} ({len(content)} bytes) "
                f"to issue {issue_key}"
            )

            attachment = self._post_attachment(issue_key, filename, content)

            if attachment:
                # The REST API answers with a list holding one entry per
                # uploaded file; a single upload therefore yields a 1-item list.
                if isinstance(attachment, list):
                    attachment = attachment[0]

                logger.info(
                    f"Successfully uploaded attachment {filename} to "
                    f"{issue_key} (size: {len(content)} bytes)"
                )
                return {
                    "success": True,
                    "issue_key": issue_key,
                    "filename": filename,
                    "size": len(content),
                    "id": _attachment_id(attachment),
                }

            logger.error(f"Failed to upload attachment {filename} to {issue_key}")
            return {
                "success": False,
                "error": f"Failed to upload attachment {filename} to {issue_key}",
            }

        except Exception as e:
            error_msg = str(e)
            logger.error(f"Error uploading attachment from content: {error_msg}")
            return {"success": False, "error": error_msg}

    def upload_attachments_from_content(
        self, issue_key: str, attachments: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """
        Upload multiple attachments to a Jira issue from in-memory bytes.

        Args:
            issue_key: The Jira issue key (e.g., 'PROJ-123')
            attachments: List of dicts with 'filename' and 'content' (bytes) keys

        Returns:
            A dictionary with upload results, in the same shape as
            ``upload_attachments``
        """
        if not issue_key:
            logger.error("No issue key provided for attachment upload")
            return {"success": False, "error": "No issue key provided"}

        if not attachments:
            logger.error("No attachment content provided for attachment upload")
            return {"success": False, "error": "No attachment content provided"}

        logger.info(f"Uploading {len(attachments)} attachments to issue {issue_key}")

        uploaded = []
        failed = []

        for attachment in attachments:
            filename = attachment.get("filename", "")
            result = self.upload_attachment_from_content(
                issue_key, filename, attachment.get("content", b"")
            )

            if result.get("success"):
                uploaded.append(
                    {
                        "filename": result.get("filename"),
                        "size": result.get("size"),
                        "id": result.get("id"),
                    }
                )
            else:
                failed.append(
                    {
                        "filename": filename,
                        "error": result.get("error"),
                    }
                )

        return {
            "success": bool(uploaded),
            "issue_key": issue_key,
            "total": len(attachments),
            "uploaded": uploaded,
            "failed": failed,
        }

    def delete_attachment(self, attachment_id: str) -> dict[str, Any]:
        """
        Delete a Jira attachment by its ID.

        Args:
            attachment_id: The numeric ID of the attachment to delete

        Returns:
            A dictionary describing the result of the deletion
        """
        if not attachment_id:
            logger.error("No attachment ID provided for deletion")
            return {"success": False, "error": "No attachment ID provided"}

        try:
            logger.info(f"Deleting attachment {attachment_id}")
            self.jira.remove_attachment(path_segment(attachment_id))
            return {
                "success": True,
                "attachment_id": attachment_id,
                "message": f"Attachment {attachment_id} deleted successfully",
            }
        except Exception as e:
            error_msg = str(e)
            logger.error(f"Error deleting attachment {attachment_id}: {error_msg}")
            return {
                "success": False,
                "attachment_id": attachment_id,
                "error": error_msg,
            }

    @staticmethod
    def _extract_media_file_uuid(text: str | None) -> str | None:
        """Return the media file UUID from a media-download URL, if present."""
        if not text:
            return None
        match = _MEDIA_FILE_UUID_RE.search(text)
        return match.group(1) if match else None

    def get_attachment_media_id(self, attachment_id: str) -> str | None:
        """
        Resolve the Media Services file UUID for an uploaded attachment.

        Inline ADF ``media`` nodes require the Media Services UUID, which
        differs from the REST attachment id. Jira Cloud exposes it only
        indirectly: the ``attachment/content/{id}`` endpoint redirects to the
        media download URL (``.../file/{uuid}/binary``), and the UUID is the
        ``/file/`` path segment.

        Redirects are walked one hop at a time (a gateway or proxy may add
        hops), and only the ``Location`` headers are read: the media file itself
        is never requested. As for downloads, credentials are dropped once a hop
        leaves the Jira origin, and another host cannot redirect back to Jira.

        Args:
            attachment_id: The REST attachment id returned when uploading

        Returns:
            The media UUID string, or None if it cannot be resolved
        """
        if not attachment_id:
            return None

        # resource_url may return a path RELATIVE to the API base depending on
        # the atlassian-python-api version, and ``_session.get`` needs an
        # absolute URL or requests raises ``MissingSchema``. Join against the
        # base the library itself uses (``self.jira.url``) so the OAuth gateway
        # host (``api.atlassian.com/ex/jira/{cloudId}``) is honoured too.
        resource = self.jira.resource_url(
            f"attachment/content/{path_segment(attachment_id)}", api_version="3"
        )
        if resource.startswith(("http://", "https://")):
            url = resource
        else:
            url = f"{self.jira.url.rstrip('/')}/{resource.lstrip('/')}"

        own = self._own_origins()
        headers: dict[str, str | None] | None = None
        status: int | None = None
        for _ in range(_MAX_HOPS):
            response = self._session_get(url, headers)
            status = _status(response)
            location = _header(response, "Location").strip()
            response.close()
            media_id = self._extract_media_file_uuid(location)
            if media_id:
                return media_id
            if status not in _REDIRECTS or not location:
                break
            target = urljoin(url, location)
            if url_origin(target) not in own:
                headers = _STRIP_AUTH
            elif headers is not None:
                # Another host must not aim an authenticated request at Jira.
                break
            url = target

        logger.error(
            "Could not resolve the media id for attachment %s: no redirect exposed "
            "a '/file/{uuid}' media URL (stopped at %s with HTTP %s). The instance "
            "may route attachment content through a gateway or proxy that hides "
            "the media URL.",
            attachment_id,
            loggable_url(url),
            status,
        )
        return None
