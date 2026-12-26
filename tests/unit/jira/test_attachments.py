"""Tests for the Jira attachments module."""

import io
import logging
import os
import unicodedata
from pathlib import Path
from typing import Any
from unittest.mock import ANY, MagicMock, mock_open, patch

import pytest
import requests
from requests.adapters import HTTPAdapter

from mcp_atlassian.jira import JiraFetcher
from mcp_atlassian.jira.attachments import AttachmentsMixin, _attachment_id
from mcp_atlassian.utils.media import AttachmentTooLargeError
from mcp_atlassian.utils.urls import make_ssrf_redirect_hook

# Where Jira Cloud redirects attachment content: a media URL signed with a
# short-lived token in its query.
_SIGNED_MEDIA_URL = (
    "https://api.media.atlassian.com/file/abc/binary"
    "?token=SECRET-MEDIA-JWT&client=x&dl=true"
)

# Test scenarios for AttachmentsMixin
#
# 1. Single Attachment Download (download_attachment method):
#    - Success case: Downloads attachment correctly with proper HTTP response
#    - Path handling: Converts relative path to absolute path
#    - Error cases:
#      - No URL provided
#      - HTTP error during download
#      - File write error
#      - File not created after write operation
#
# 2. Issue Attachments Download (download_issue_attachments method):
#    - Success case: Downloads all attachments for an issue
#    - Path handling: Converts relative target directory to absolute path
#    - Edge cases:
#      - Issue has no attachments
#      - Issue not found
#      - Issue has no fields
#      - Some attachments fail to download
#      - Attachment has missing URL
#
# 3. Single Attachment Upload (upload_attachment method):
#    - Success case: Uploads file correctly
#    - Path handling: Converts relative file path to absolute path
#    - Error cases:
#      - No issue key provided
#      - No file path provided
#      - File not found
#      - API error during upload
#      - No response from API
#
# 4. Multiple Attachments Upload (upload_attachments method):
#    - Success case: Uploads multiple files correctly
#    - Partial success: Some files upload successfully, others fail
#    - Error cases:
#      - Empty list of file paths
#      - No issue key provided


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ({"id": "10001"}, "10001"),
        ([{"id": "10001"}], "10001"),
        ([], None),
        (None, None),
        (["oops"], None),
        ([{"filename": "no-id.txt"}], None),
    ],
)
def test_attachment_id(response, expected):
    """The created attachment id is read from the array Jira returns."""
    assert _attachment_id(response) == expected


class TestAttachmentsMixin:
    """Tests for the AttachmentsMixin class."""

    @pytest.mark.security_regression
    def test_direct_download_rejects_alternate_data_stream(
        self,
        attachments_mixin: AttachmentsMixin,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from mcp_atlassian.utils import io as io_mod

        monkeypatch.setattr(io_mod.sys, "platform", "win32")
        monkeypatch.setenv(io_mod.FILES_DIR_ENV, str(tmp_path))
        target = tmp_path / "downloads" / "existing.txt:hidden"
        assert (
            attachments_mixin.download_attachment("https://test.url/a", str(target))
            is False
        )
        attachments_mixin.jira._session.get.assert_not_called()

    @pytest.fixture
    def attachments_mixin(self, jira_fetcher: JiraFetcher) -> AttachmentsMixin:
        """Set up test fixtures before each test method."""
        # Create a mock Jira client
        attachments_mixin = jira_fetcher
        attachments_mixin.jira = MagicMock()
        attachments_mixin.jira._session = MagicMock()
        # Attachment URLs in these tests live on the client's origin.
        attachments_mixin.jira.url = "https://test.url"
        return attachments_mixin

    def test_download_attachment_success(self, attachments_mixin: AttachmentsMixin):
        """Test successful attachment download."""
        # Mock the response
        mock_response = MagicMock()
        mock_response.iter_content.return_value = [b"test content"]
        mock_response.raise_for_status = MagicMock()
        attachments_mixin.jira._session.get.return_value = mock_response

        # A subdirectory of CWD (downloads may not land in the CWD root itself).
        # os.path.isabs() on a rooted-but-no-drive-letter path like this one is
        # version-dependent on Windows: True on 3.10-3.12 (download_attachment
        # uses it as-is), False on 3.13+ (it gets resolved via get_file_root(),
        # which lands on the same value os.path.abspath() would produce here).
        # Mirror that branch instead of hardcoding either form, so this passes
        # on every supported Python version.
        download_path = "/tmp/downloads/test_file.txt"
        expected_path = (
            download_path
            if os.path.isabs(download_path)
            else os.path.abspath(download_path)
        )

        # Mock file operations
        with (
            patch(
                "mcp_atlassian.jira.attachments.open_confined", mock_open()
            ) as mock_file,
            patch("os.path.exists") as mock_exists,
            patch("os.path.getsize") as mock_getsize,
            patch("os.makedirs") as mock_makedirs,
            patch("os.getcwd", return_value="/tmp"),
        ):
            mock_exists.return_value = True
            mock_getsize.return_value = 12  # Length of "test content"

            # Call the method
            result = attachments_mixin.download_attachment(
                "https://test.url/attachment", download_path
            )

            # Assertions
            assert result is True
            attachments_mixin.jira._session.get.assert_called_once_with(
                "https://test.url/attachment",
                stream=True,
                allow_redirects=False,
                hooks=ANY,
            )
            mock_file.assert_called_once_with(expected_path, "wb")
            mock_file().write.assert_called_once_with(b"test content")
            mock_makedirs.assert_called_once()
            mock_response.close.assert_called_once()

    def test_download_attachment_relative_path(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test attachment download with a relative path."""
        # Mock the response
        mock_response = MagicMock()
        mock_response.iter_content.return_value = [b"test content"]
        mock_response.raise_for_status = MagicMock()
        attachments_mixin.jira._session.get.return_value = mock_response

        # Mock file operations and os.path.abspath
        with (
            patch(
                "mcp_atlassian.jira.attachments.open_confined", mock_open()
            ) as mock_file,
            patch("os.path.exists") as mock_exists,
            patch("os.path.getsize") as mock_getsize,
            patch("os.makedirs") as mock_makedirs,
            # get_file_root() calls os.getcwd() but then resolve()s the
            # result, which re-adds the real drive letter on Windows and
            # breaks a hardcoded no-drive-letter expectation below -- patch
            # get_file_root() itself instead, matching how
            # confluence/test_attachments.py avoids the same trap.
            patch(
                "mcp_atlassian.jira.attachments.get_file_root",
                return_value=Path("/absolute/path"),
            ),
            patch("mcp_atlassian.jira.attachments.validate_safe_path"),
        ):
            mock_exists.return_value = True
            mock_getsize.return_value = 12
            # Target a subdirectory (downloads may not land in the CWD root itself).

            # Call the method with a relative path
            result = attachments_mixin.download_attachment(
                "https://test.url/attachment", "downloads/test_file.txt"
            )

            # Assertions
            assert result is True
            mock_file.assert_called_once_with(
                os.path.normpath("/absolute/path/downloads/test_file.txt"), "wb"
            )

    def test_download_attachment_no_url(self, attachments_mixin: AttachmentsMixin):
        """Test attachment download with no URL."""
        result = attachments_mixin.download_attachment("", "/tmp/test_file.txt")
        assert result is False

    def test_download_attachment_http_error(self, attachments_mixin: AttachmentsMixin):
        """Test attachment download with an HTTP error."""
        # Mock the response to raise an HTTP error
        mock_response = MagicMock()
        mock_response.raise_for_status.side_effect = Exception("HTTP Error")
        attachments_mixin.jira._session.get.return_value = mock_response

        with (
            patch("os.getcwd", return_value="/tmp"),
            patch("os.makedirs"),
        ):
            result = attachments_mixin.download_attachment(
                "https://test.url/attachment", "/tmp/downloads/test_file.txt"
            )
        assert result is False
        mock_response.close.assert_called_once()

    def test_download_attachment_file_write_error(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test attachment download with a file write error."""
        # Mock the response
        mock_response = MagicMock()
        mock_response.iter_content.return_value = [b"test content"]
        mock_response.raise_for_status = MagicMock()
        attachments_mixin.jira._session.get.return_value = mock_response

        # Mock file operations to raise an exception during write
        with (
            patch(
                "mcp_atlassian.jira.attachments.open_confined", mock_open()
            ) as mock_file,
            patch("os.makedirs") as mock_makedirs,
            patch("os.getcwd", return_value="/tmp"),
        ):
            mock_file().write.side_effect = OSError("Write error")

            result = attachments_mixin.download_attachment(
                "https://test.url/attachment", "/tmp/downloads/test_file.txt"
            )
            assert result is False
            mock_response.close.assert_called_once()

    def test_download_attachment_file_not_created(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test attachment download when file is not created."""
        # Mock the response
        mock_response = MagicMock()
        mock_response.iter_content.return_value = [b"test content"]
        mock_response.raise_for_status = MagicMock()
        attachments_mixin.jira._session.get.return_value = mock_response

        # Mock file operations
        with (
            patch(
                "mcp_atlassian.jira.attachments.open_confined", mock_open()
            ) as mock_file,
            patch("os.path.exists") as mock_exists,
            patch("os.makedirs") as mock_makedirs,
        ):
            mock_exists.return_value = False  # File doesn't exist after write

            result = attachments_mixin.download_attachment(
                "https://test.url/attachment", "/tmp/test_file.txt"
            )
            assert result is False

    def test_download_issue_attachments_success(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test successful download of all issue attachments."""
        # Mock the issue data
        mock_issue = {
            "fields": {
                "attachment": [
                    {
                        "filename": "test1.txt",
                        "content": "https://test.url/attachment1",
                        "size": 100,
                    },
                    {
                        "filename": "test2.txt",
                        "content": "https://test.url/attachment2",
                        "size": 200,
                    },
                ]
            }
        }
        attachments_mixin.jira.issue.return_value = mock_issue

        # Mock JiraAttachment.from_api_response
        mock_attachment1 = MagicMock()
        mock_attachment1.filename = "test1.txt"
        mock_attachment1.url = "https://test.url/attachment1"
        mock_attachment1.size = 100

        mock_attachment2 = MagicMock()
        mock_attachment2.filename = "test2.txt"
        mock_attachment2.url = "https://test.url/attachment2"
        mock_attachment2.size = 200

        # Mock the download_attachment method
        with (
            patch.object(
                attachments_mixin, "download_attachment", return_value=True
            ) as mock_download,
            patch("pathlib.Path.mkdir") as mock_mkdir,
            patch(
                "mcp_atlassian.models.jira.JiraAttachment.from_api_response",
                side_effect=[mock_attachment1, mock_attachment2],
            ),
            patch("os.getcwd", return_value="/tmp"),
        ):
            result = attachments_mixin.download_issue_attachments(
                "TEST-123", "/tmp/attachments"
            )

            # Assertions
            assert result["success"] is True
            assert len(result["downloaded"]) == 2
            assert len(result["failed"]) == 0
            assert result["total"] == 2
            assert result["issue_key"] == "TEST-123"
            assert mock_download.call_count == 2
            mock_mkdir.assert_called_once()

    def test_download_issue_attachments_relative_path(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test download issue attachments with a relative path."""
        # Mock the issue data
        mock_issue = {
            "fields": {
                "attachment": [
                    {
                        "filename": "test1.txt",
                        "content": "https://test.url/attachment1",
                        "size": 100,
                    }
                ]
            }
        }
        attachments_mixin.jira.issue.return_value = mock_issue

        # Mock attachment
        mock_attachment = MagicMock()
        mock_attachment.filename = "test1.txt"
        mock_attachment.url = "https://test.url/attachment1"
        mock_attachment.size = 100

        # Mock path operations
        with (
            patch.object(
                attachments_mixin, "download_attachment", return_value=True
            ) as mock_download,
            patch("pathlib.Path.mkdir") as mock_mkdir,
            patch(
                "mcp_atlassian.models.jira.JiraAttachment.from_api_response",
                return_value=mock_attachment,
            ),
            # See test_download_attachment_relative_path: patch get_file_root()
            # itself rather than os.getcwd(), which resolve() would otherwise
            # re-resolve to the real drive letter on Windows.
            patch(
                "mcp_atlassian.jira.attachments.get_file_root",
                return_value=Path("/absolute/path"),
            ),
            patch("mcp_atlassian.jira.attachments.validate_safe_path") as mock_validate,
        ):
            result = attachments_mixin.download_issue_attachments(
                "TEST-123", "attachments"
            )

            # Assertions: the relative dir resolves against the file root (cwd).
            assert result["success"] is True
            mock_validate.assert_called_once_with(
                os.path.normpath("/absolute/path/attachments")
            )

    def test_download_issue_attachments_no_attachments(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test download when issue has no attachments."""
        # Mock the issue data with no attachments
        mock_issue = {"fields": {"attachment": []}}
        attachments_mixin.jira.issue.return_value = mock_issue

        with (
            patch("pathlib.Path.mkdir") as mock_mkdir,
            patch("os.getcwd", return_value="/tmp"),
        ):
            result = attachments_mixin.download_issue_attachments(
                "TEST-123", "/tmp/attachments"
            )

            # Assertions
            assert result["success"] is True
            assert "No attachments found" in result["message"]
            assert len(result["downloaded"]) == 0
            assert len(result["failed"]) == 0
            mock_mkdir.assert_called_once()

    def test_download_issue_attachments_issue_not_found(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test download when issue cannot be retrieved."""
        attachments_mixin.jira.issue.return_value = None

        with (
            patch("os.getcwd", return_value="/tmp"),
            pytest.raises(
                TypeError,
                match="Unexpected return value type from `jira.issue`: <class 'NoneType'>",
            ),
        ):
            attachments_mixin.download_issue_attachments("TEST-123", "/tmp/attachments")

    def test_download_issue_attachments_no_fields(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test download when issue has no fields."""
        # Mock the issue data with no fields
        mock_issue = {}  # Missing 'fields' key
        attachments_mixin.jira.issue.return_value = mock_issue

        with patch("os.getcwd", return_value="/tmp"):
            result = attachments_mixin.download_issue_attachments(
                "TEST-123", "/tmp/attachments"
            )

        # Assertions
        assert result["success"] is False
        assert "Could not retrieve issue" in result["error"]

    def test_download_issue_attachments_some_failures(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test download when some attachments fail to download."""
        # Mock the issue data
        mock_issue = {
            "fields": {
                "attachment": [
                    {
                        "filename": "test1.txt",
                        "content": "https://test.url/attachment1",
                        "size": 100,
                    },
                    {
                        "filename": "test2.txt",
                        "content": "https://test.url/attachment2",
                        "size": 200,
                    },
                ]
            }
        }
        attachments_mixin.jira.issue.return_value = mock_issue

        # Mock attachments
        mock_attachment1 = MagicMock()
        mock_attachment1.filename = "test1.txt"
        mock_attachment1.url = "https://test.url/attachment1"
        mock_attachment1.size = 100

        mock_attachment2 = MagicMock()
        mock_attachment2.filename = "test2.txt"
        mock_attachment2.url = "https://test.url/attachment2"
        mock_attachment2.size = 200

        # Mock the download_attachment method to succeed for first attachment and fail for second
        with (
            patch.object(
                attachments_mixin, "download_attachment", side_effect=[True, False]
            ) as mock_download,
            patch("pathlib.Path.mkdir") as mock_mkdir,
            patch(
                "mcp_atlassian.models.jira.JiraAttachment.from_api_response",
                side_effect=[mock_attachment1, mock_attachment2],
            ),
            patch("os.getcwd", return_value="/tmp"),
        ):
            result = attachments_mixin.download_issue_attachments(
                "TEST-123", "/tmp/attachments"
            )

            # Assertions
            assert result["success"] is True
            assert len(result["downloaded"]) == 1
            assert len(result["failed"]) == 1
            assert result["downloaded"][0]["filename"] == "test1.txt"
            assert result["failed"][0]["filename"] == "test2.txt"
            assert mock_download.call_count == 2

    def test_download_issue_attachments_missing_url(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test download when an attachment has no URL."""
        # Mock the issue data
        mock_issue = {
            "fields": {
                "attachment": [
                    {
                        "filename": "test1.txt",
                        "content": "https://test.url/attachment1",
                        "size": 100,
                    }
                ]
            }
        }
        attachments_mixin.jira.issue.return_value = mock_issue

        # Mock attachment with no URL
        mock_attachment = MagicMock()
        mock_attachment.filename = "test1.txt"
        mock_attachment.url = None  # No URL
        mock_attachment.size = 100

        # Mock path operations
        with (
            patch("pathlib.Path.mkdir") as mock_mkdir,
            patch(
                "mcp_atlassian.models.jira.JiraAttachment.from_api_response",
                return_value=mock_attachment,
            ),
            patch("os.getcwd", return_value="/tmp"),
        ):
            result = attachments_mixin.download_issue_attachments(
                "TEST-123", "/tmp/attachments"
            )

            # Assertions
            assert result["success"] is True
            assert len(result["downloaded"]) == 0
            assert len(result["failed"]) == 1
            assert result["failed"][0]["filename"] == "test1.txt"
            assert "No URL available" in result["failed"][0]["error"]

    # Tests for upload_attachment method

    def test_upload_attachment_success(self, attachments_mixin: AttachmentsMixin):
        """Test successful attachment upload."""
        attachments_mixin.config.url = "https://dc.example.com"
        # Mock the Jira API response
        mock_attachment_response = {
            "id": "12345",
            "filename": "test_file.txt",
            "size": 100,
        }
        attachments_mixin.jira.post.return_value = mock_attachment_response

        # Mock file operations
        with (
            # Pin the workspace so the absolute path resolves inside it — keeps
            # validate_safe_path passing deterministically across Python versions
            # (mocking os.path.abspath does not reach pathlib.Path.resolve on 3.13).
            patch("os.getcwd", return_value="/absolute/path"),
            patch("os.path.exists") as mock_exists,
            patch("os.path.getsize") as mock_getsize,
            patch("os.path.isabs") as mock_isabs,
            patch("os.path.abspath") as mock_abspath,
            patch("os.path.basename") as mock_basename,
            patch(
                "mcp_atlassian.jira.attachments.open_confined",
                mock_open(read_data=b"test content"),
            ),
        ):
            mock_exists.return_value = True
            mock_getsize.return_value = 100
            mock_isabs.return_value = True
            mock_abspath.return_value = "/absolute/path/test_file.txt"
            mock_basename.return_value = "test_file.txt"

            # Call the method
            result = attachments_mixin.upload_attachment(
                "TEST-123", "/absolute/path/test_file.txt"
            )

            # Assertions
            assert result["success"] is True
            assert result["issue_key"] == "TEST-123"
            assert result["filename"] == "test_file.txt"
            assert result["size"] == 100
            assert result["id"] == "12345"
            attachments_mixin.jira.post.assert_called_once()
            args = attachments_mixin.jira.post.call_args.args
            assert args[0].endswith("/TEST-123/attachments")

    def test_upload_attachment_list_response_keeps_first_id(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Jira answers with a JSON array; the first entry carries the id."""
        attachments_mixin.jira.post.return_value = [
            {"id": "164325", "filename": "test_file.txt", "size": 100}
        ]

        with (
            patch("os.getcwd", return_value="/absolute/path"),
            patch("os.path.exists") as mock_exists,
            patch("os.path.getsize") as mock_getsize,
            patch("os.path.isabs") as mock_isabs,
            patch("os.path.abspath") as mock_abspath,
            patch("os.path.basename") as mock_basename,
            patch(
                "mcp_atlassian.jira.attachments.open_confined",
                mock_open(read_data=b"test content"),
            ),
        ):
            mock_exists.return_value = True
            mock_getsize.return_value = 100
            mock_isabs.return_value = True
            mock_abspath.return_value = "/absolute/path/test_file.txt"
            mock_basename.return_value = "test_file.txt"

            result = attachments_mixin.upload_attachment(
                "TEST-123", "/absolute/path/test_file.txt"
            )

        assert result["success"] is True
        assert result["id"] == "164325"

    def test_upload_attachment_empty_list_response_is_failure(
        self, attachments_mixin: AttachmentsMixin
    ):
        """An empty array means nothing was created, so the call must fail."""
        attachments_mixin.jira.post.return_value = []

        with (
            patch("os.getcwd", return_value="/absolute/path"),
            patch("os.path.exists") as mock_exists,
            patch("os.path.isabs") as mock_isabs,
            patch("os.path.abspath") as mock_abspath,
            patch("os.path.basename") as mock_basename,
            patch(
                "mcp_atlassian.jira.attachments.open_confined",
                mock_open(read_data=b"test content"),
            ),
        ):
            mock_exists.return_value = True
            mock_isabs.return_value = True
            mock_abspath.return_value = "/absolute/path/test_file.txt"
            mock_basename.return_value = "test_file.txt"

            result = attachments_mixin.upload_attachment(
                "TEST-123", "/absolute/path/test_file.txt"
            )

        assert result["success"] is False
        assert "Failed to upload attachment" in result["error"]

    def test_upload_attachments_propagates_id_from_list_response(
        self, attachments_mixin: AttachmentsMixin
    ):
        """The batch result exposes the id Jira returned for each file."""
        attachments_mixin.jira.post.return_value = [{"id": "164325"}]

        with (
            patch("os.getcwd", return_value="/absolute/path"),
            patch("os.path.exists") as mock_exists,
            patch("os.path.getsize") as mock_getsize,
            patch("os.path.isabs") as mock_isabs,
            patch("os.path.abspath") as mock_abspath,
            patch("os.path.basename") as mock_basename,
            patch(
                "mcp_atlassian.jira.attachments.open_confined",
                mock_open(read_data=b"test content"),
            ),
        ):
            mock_exists.return_value = True
            mock_getsize.return_value = 100
            mock_isabs.return_value = True
            mock_abspath.return_value = "/absolute/path/test_file.txt"
            mock_basename.return_value = "test_file.txt"

            result = attachments_mixin.upload_attachments(
                "TEST-123", ["/absolute/path/test_file.txt"]
            )

        assert result["success"] is True
        assert result["uploaded"][0]["id"] == "164325"

    def test_upload_attachment_relative_path(
        self, attachments_mixin: AttachmentsMixin, tmp_path: Path
    ):
        """A relative path inside the workspace resolves and uploads."""
        mock_attachment_response = {
            "id": "12345",
            "filename": "test_file.txt",
            "size": 100,
        }
        attachments_mixin.jira.post.return_value = mock_attachment_response

        (tmp_path / "test_file.txt").write_bytes(b"test content")
        resolved = str((tmp_path / "test_file.txt").resolve())

        with patch("os.getcwd", return_value=str(tmp_path)):
            result = attachments_mixin.upload_attachment("TEST-123", "test_file.txt")

        assert result["success"] is True
        attachments_mixin.jira.post.assert_called_once()
        url = attachments_mixin.jira.post.call_args.args[0]
        filename, file_obj, mime_type = attachments_mixin.jira.post.call_args.kwargs[
            "files"
        ]["file"]
        assert url.endswith("/TEST-123/attachments")
        assert filename == "test_file.txt"
        assert file_obj.name == resolved
        assert mime_type == "text/plain"

    @pytest.mark.parametrize(
        ("filename", "mime_type"),
        [
            ("search.json", "application/json"),
            ("notes.txt", "text/plain"),
            ("screenshot.png", "image/png"),
            ("data.unknownext", "application/octet-stream"),
        ],
    )
    def test_upload_attachment_sends_mime_type(
        self,
        attachments_mixin: AttachmentsMixin,
        tmp_path: Path,
        filename: str,
        mime_type: str,
    ):
        """The file part carries a Content-Type, so Jira stores a mimeType."""
        attachments_mixin.jira.post.return_value = [{"id": "12345"}]
        (tmp_path / filename).write_bytes(b"content")

        with patch("os.getcwd", return_value=str(tmp_path)):
            result = attachments_mixin.upload_attachment("TEST-123", filename)

        assert result["success"] is True
        sent = attachments_mixin.jira.post.call_args.kwargs["files"]["file"]
        assert sent[0] == filename
        assert sent[2] == mime_type

    def test_upload_attachment_no_issue_key(self, attachments_mixin: AttachmentsMixin):
        """Test attachment upload with no issue key."""
        result = attachments_mixin.upload_attachment("", "/path/to/file.txt")

        # Assertions
        assert result["success"] is False
        assert "No issue key provided" in result["error"]
        attachments_mixin.jira.post.assert_not_called()

    def test_upload_attachment_no_file_path(self, attachments_mixin: AttachmentsMixin):
        """Test attachment upload with no file path."""
        result = attachments_mixin.upload_attachment("TEST-123", "")

        # Assertions
        assert result["success"] is False
        assert "No file path provided" in result["error"]
        attachments_mixin.jira.post.assert_not_called()

    def test_upload_attachment_file_not_found(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test attachment upload when file doesn't exist."""
        # Mock file operations
        with (
            patch("os.getcwd", return_value="/absolute/path"),
            patch("os.path.exists") as mock_exists,
            patch("os.path.isabs") as mock_isabs,
            patch("os.path.abspath") as mock_abspath,
            patch(
                "mcp_atlassian.jira.attachments.open_confined",
                mock_open(read_data=b"test content"),
            ),
        ):
            mock_exists.return_value = False
            mock_isabs.return_value = True
            mock_abspath.return_value = "/absolute/path/test_file.txt"

            result = attachments_mixin.upload_attachment(
                "TEST-123", "/absolute/path/test_file.txt"
            )

            # Assertions
            assert result["success"] is False
            assert "File not found" in result["error"]
            attachments_mixin.jira.post.assert_not_called()

    def test_upload_attachment_api_error(self, attachments_mixin: AttachmentsMixin):
        """Test attachment upload with an API error."""
        # Mock the Jira API to raise an exception
        attachments_mixin.jira.post.side_effect = Exception("API Error")

        # Mock file operations
        with (
            patch("os.getcwd", return_value="/absolute/path"),
            patch("os.path.exists") as mock_exists,
            patch("os.path.isabs") as mock_isabs,
            patch("os.path.abspath") as mock_abspath,
            patch("os.path.basename") as mock_basename,
            patch(
                "mcp_atlassian.jira.attachments.open_confined",
                mock_open(read_data=b"test content"),
            ),
        ):
            mock_exists.return_value = True
            mock_isabs.return_value = True
            mock_abspath.return_value = "/absolute/path/test_file.txt"
            mock_basename.return_value = "test_file.txt"

            result = attachments_mixin.upload_attachment(
                "TEST-123", "/absolute/path/test_file.txt"
            )

            # Assertions
            assert result["success"] is False
            assert "API Error" in result["error"]

    def test_upload_attachment_no_response(self, attachments_mixin: AttachmentsMixin):
        """Test attachment upload when API returns no response."""
        # Mock the Jira API to return None
        attachments_mixin.jira.post.return_value = None

        # Mock file operations
        with (
            patch("os.getcwd", return_value="/absolute/path"),
            patch("os.path.exists") as mock_exists,
            patch("os.path.isabs") as mock_isabs,
            patch("os.path.abspath") as mock_abspath,
            patch("os.path.basename") as mock_basename,
            patch(
                "mcp_atlassian.jira.attachments.open_confined",
                mock_open(read_data=b"test content"),
            ),
        ):
            mock_exists.return_value = True
            mock_isabs.return_value = True
            mock_abspath.return_value = "/absolute/path/test_file.txt"
            mock_basename.return_value = "test_file.txt"

            result = attachments_mixin.upload_attachment(
                "TEST-123", "/absolute/path/test_file.txt"
            )

            # Assertions
            assert result["success"] is False
            assert "Failed to upload attachment" in result["error"]

    # Tests for upload_attachments method

    # Tests for upload_attachment_from_content method

    def test_upload_attachment_from_content_success(
        self, attachments_mixin: AttachmentsMixin
    ):
        """In-memory upload posts multipart content without touching the disk."""
        attachments_mixin.jira.resource_url.return_value = (
            "https://test.atlassian.net/rest/api/2/issue"
        )
        attachments_mixin.jira.no_check_headers = {"X-Atlassian-Token": "no-check"}
        attachments_mixin.jira.post.return_value = [
            {"id": "12345", "filename": "test_file.txt", "size": 12}
        ]

        result = attachments_mixin.upload_attachment_from_content(
            "TEST-123", "test_file.txt", b"test content"
        )

        assert result["success"] is True
        assert result["issue_key"] == "TEST-123"
        assert result["filename"] == "test_file.txt"
        assert result["size"] == 12
        assert result["id"] == "12345"
        attachments_mixin.jira.post.assert_called_once_with(
            "https://test.atlassian.net/rest/api/2/issue/TEST-123/attachments",
            headers={"X-Atlassian-Token": "no-check"},
            files={"file": ("test_file.txt", b"test content", "text/plain")},
        )
        attachments_mixin.jira.add_attachment_object.assert_not_called()

    def test_upload_attachment_from_content_sends_mime_type(
        self, attachments_mixin: AttachmentsMixin
    ):
        """In-memory uploads send the MIME type guessed from the filename."""
        attachments_mixin.jira.post.return_value = [{"id": "12345"}]

        attachments_mixin.upload_attachment_from_content(
            "TEST-123", "search.json", b"{}"
        )

        sent = attachments_mixin.jira.post.call_args.kwargs["files"]["file"]
        assert sent == ("search.json", b"{}", "application/json")

    def test_upload_attachment_from_content_dict_response(
        self, attachments_mixin: AttachmentsMixin
    ):
        """A bare dict response (not wrapped in a list) is handled."""
        attachments_mixin.jira.resource_url.return_value = "https://test.url/issue"
        attachments_mixin.jira.no_check_headers = {}
        attachments_mixin.jira.post.return_value = {"id": "999"}

        result = attachments_mixin.upload_attachment_from_content(
            "TEST-123", "a.txt", b"x"
        )

        assert result["success"] is True
        assert result["id"] == "999"

    def test_upload_attachment_from_content_no_issue_key(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Upload without an issue key fails."""
        result = attachments_mixin.upload_attachment_from_content("", "a.txt", b"x")

        assert result["success"] is False
        assert "No issue key provided" in result["error"]

    def test_upload_attachment_from_content_no_filename(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Upload without a filename fails."""
        result = attachments_mixin.upload_attachment_from_content("TEST-123", "", b"x")

        assert result["success"] is False
        assert "No filename provided" in result["error"]

    def test_upload_attachment_from_content_empty_content(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Empty bytes are rejected instead of creating a 0-byte attachment."""
        result = attachments_mixin.upload_attachment_from_content(
            "TEST-123", "empty.txt", b""
        )

        assert result["success"] is False
        assert "No file content provided" in result["error"]

    def test_upload_attachments_from_content_missing_content_key(
        self, attachments_mixin: AttachmentsMixin
    ):
        """A descriptor without 'content' fails instead of uploading b''."""
        result = attachments_mixin.upload_attachments_from_content(
            "TEST-123", [{"filename": "a.txt"}]
        )

        assert result["success"] is False
        assert result["failed"][0]["filename"] == "a.txt"
        assert "No file content provided" in result["failed"][0]["error"]

    def test_upload_attachment_from_content_api_error(
        self, attachments_mixin: AttachmentsMixin
    ):
        """An API failure is reported, not raised."""
        attachments_mixin.jira.resource_url.return_value = "https://test.url/issue"
        attachments_mixin.jira.no_check_headers = {}
        attachments_mixin.jira.post.side_effect = Exception("API error")

        result = attachments_mixin.upload_attachment_from_content(
            "TEST-123", "a.txt", b"x"
        )

        assert result["success"] is False
        assert "API error" in result["error"]

    def test_upload_attachment_from_content_empty_response(
        self, attachments_mixin: AttachmentsMixin
    ):
        """An empty API response is reported as a failure."""
        attachments_mixin.jira.resource_url.return_value = "https://test.url/issue"
        attachments_mixin.jira.no_check_headers = {}
        attachments_mixin.jira.post.return_value = None

        result = attachments_mixin.upload_attachment_from_content(
            "TEST-123", "a.txt", b"x"
        )

        assert result["success"] is False
        assert "Failed to upload attachment a.txt" in result["error"]

    # Tests for upload_attachments_from_content method

    def test_upload_attachments_from_content_mixed_results(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Batch upload reports successes and failures in the shared shape."""
        attachments_mixin.jira.resource_url.return_value = "https://test.url/issue"
        attachments_mixin.jira.no_check_headers = {}
        attachments_mixin.jira.post.side_effect = [
            [{"id": "1"}],
            Exception("API error"),
        ]

        result = attachments_mixin.upload_attachments_from_content(
            "TEST-123",
            [
                {"filename": "ok.txt", "content": b"ok"},
                {"filename": "bad.txt", "content": b"bad"},
            ],
        )

        assert result["success"] is True
        assert result["total"] == 2
        assert len(result["uploaded"]) == 1
        assert result["uploaded"][0]["filename"] == "ok.txt"
        assert len(result["failed"]) == 1
        assert result["failed"][0]["filename"] == "bad.txt"
        assert "API error" in result["failed"][0]["error"]

    def test_upload_attachments_from_content_empty_list(
        self, attachments_mixin: AttachmentsMixin
    ):
        """An empty batch fails without calling the API."""
        result = attachments_mixin.upload_attachments_from_content("TEST-123", [])

        assert result["success"] is False
        assert "No attachment content provided" in result["error"]

    def test_upload_attachments_from_content_no_issue_key(
        self, attachments_mixin: AttachmentsMixin
    ):
        """A batch without an issue key fails."""
        result = attachments_mixin.upload_attachments_from_content(
            "", [{"filename": "a.txt", "content": b"x"}]
        )

        assert result["success"] is False
        assert "No issue key provided" in result["error"]

    def test_upload_attachments_success(self, attachments_mixin: AttachmentsMixin):
        """Test successful upload of multiple attachments."""
        # Set up mock for upload_attachment method to simulate successful uploads
        file_paths = [
            "/path/to/file1.txt",
            "/path/to/file2.pdf",
            "/path/to/file3.jpg",
        ]

        # Create mock successful results for each file
        mock_results = [
            {
                "success": True,
                "issue_key": "TEST-123",
                "filename": f"file{i + 1}.{ext}",
                "size": 100 * (i + 1),
                "id": f"id{i + 1}",
            }
            for i, ext in enumerate(["txt", "pdf", "jpg"])
        ]

        with patch.object(
            attachments_mixin, "upload_attachment", side_effect=mock_results
        ) as mock_upload:
            # Call the method
            result = attachments_mixin.upload_attachments("TEST-123", file_paths)

            # Assertions
            assert result["success"] is True
            assert result["issue_key"] == "TEST-123"
            assert result["total"] == 3
            assert len(result["uploaded"]) == 3
            assert len(result["failed"]) == 0

            # Check that upload_attachment was called for each file
            assert mock_upload.call_count == 3
            mock_upload.assert_any_call("TEST-123", "/path/to/file1.txt")
            mock_upload.assert_any_call("TEST-123", "/path/to/file2.pdf")
            mock_upload.assert_any_call("TEST-123", "/path/to/file3.jpg")

            # Verify uploaded files details
            assert result["uploaded"][0]["filename"] == "file1.txt"
            assert result["uploaded"][1]["filename"] == "file2.pdf"
            assert result["uploaded"][2]["filename"] == "file3.jpg"
            assert result["uploaded"][0]["size"] == 100
            assert result["uploaded"][1]["size"] == 200
            assert result["uploaded"][2]["size"] == 300
            assert result["uploaded"][0]["id"] == "id1"
            assert result["uploaded"][1]["id"] == "id2"
            assert result["uploaded"][2]["id"] == "id3"

    def test_upload_attachments_mixed_results(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test upload of multiple attachments with mixed success and failure."""
        # Set up mock for upload_attachment method to simulate mixed results
        file_paths = [
            "/path/to/file1.txt",  # Will succeed
            "/path/to/file2.pdf",  # Will fail
            "/path/to/file3.jpg",  # Will succeed
        ]

        # Create mock results with mixed success/failure
        mock_results = [
            {
                "success": True,
                "issue_key": "TEST-123",
                "filename": "file1.txt",
                "size": 100,
                "id": "id1",
            },
            {"success": False, "error": "File not found: /path/to/file2.pdf"},
            {
                "success": True,
                "issue_key": "TEST-123",
                "filename": "file3.jpg",
                "size": 300,
                "id": "id3",
            },
        ]

        with patch.object(
            attachments_mixin, "upload_attachment", side_effect=mock_results
        ) as mock_upload:
            # Call the method
            result = attachments_mixin.upload_attachments("TEST-123", file_paths)

            # Assertions
            assert (
                result["success"] is True
            )  # Overall success is True even with partial failures
            assert result["issue_key"] == "TEST-123"
            assert result["total"] == 3
            assert len(result["uploaded"]) == 2
            assert len(result["failed"]) == 1

            # Check that upload_attachment was called for each file
            assert mock_upload.call_count == 3

            # Verify uploaded files details
            assert result["uploaded"][0]["filename"] == "file1.txt"
            assert result["uploaded"][1]["filename"] == "file3.jpg"
            assert result["uploaded"][0]["size"] == 100
            assert result["uploaded"][1]["size"] == 300
            assert result["uploaded"][0]["id"] == "id1"
            assert result["uploaded"][1]["id"] == "id3"

            # Verify failed file details
            assert result["failed"][0]["filename"] == "file2.pdf"
            assert "File not found" in result["failed"][0]["error"]

    def test_upload_attachments_all_fail(self, attachments_mixin: AttachmentsMixin):
        """Report failure when no attachment is uploaded."""
        with patch.object(
            attachments_mixin,
            "upload_attachment",
            return_value={"success": False, "error": "File not found"},
        ):
            result = attachments_mixin.upload_attachments(
                "TEST-123", ["/path/to/file1.txt", "/path/to/file2.txt"]
            )

        assert result["success"] is False
        assert result["uploaded"] == []
        assert len(result["failed"]) == 2

    def test_upload_attachments_empty_list(self, attachments_mixin: AttachmentsMixin):
        """Test upload with an empty list of file paths."""
        # Call the method with an empty list
        result = attachments_mixin.upload_attachments("TEST-123", [])

        # Assertions
        assert result["success"] is False
        assert "No file paths provided" in result["error"]

    def test_upload_attachments_no_issue_key(self, attachments_mixin: AttachmentsMixin):
        """Test upload with no issue key provided."""
        # Call the method with no issue key
        result = attachments_mixin.upload_attachments("", ["/path/to/file.txt"])

        # Assertions
        assert result["success"] is False
        assert "No issue key provided" in result["error"]

    # Tests for fetch_attachment_content method

    def test_fetch_attachment_content_success(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test successful in-memory attachment fetch."""
        mock_response = MagicMock()
        mock_response.iter_content.return_value = [b"chunk1", b"chunk2"]
        mock_response.raise_for_status = MagicMock()
        attachments_mixin.jira._session.get.return_value = mock_response

        result = attachments_mixin.fetch_attachment_content(
            "https://test.url/attachment"
        )

        assert result == b"chunk1chunk2"
        attachments_mixin.jira._session.get.assert_called_once_with(
            "https://test.url/attachment",
            stream=True,
            allow_redirects=False,
            hooks=ANY,
        )
        mock_response.close.assert_called_once()

    def test_fetch_attachment_content_stops_past_size_limit(
        self, attachments_mixin: AttachmentsMixin, monkeypatch: pytest.MonkeyPatch
    ):
        """A body larger than the limit is refused without reading it to the end."""
        monkeypatch.setattr("mcp_atlassian.jira.attachments.ATTACHMENT_MAX_BYTES", 25)
        consumed: list[int] = []

        def body():
            for index in range(100):
                consumed.append(index)
                yield b"x" * 10

        mock_response = MagicMock()
        mock_response.iter_content.return_value = body()
        attachments_mixin.jira._session.get.return_value = mock_response

        with pytest.raises(AttachmentTooLargeError) as raised:
            attachments_mixin.fetch_attachment_content("https://test.url/attachment")

        assert raised.value.bytes_read == 30
        assert len(consumed) == 3
        mock_response.close.assert_called_once()

    def test_fetch_attachment_content_accepts_body_exactly_at_limit(
        self, attachments_mixin: AttachmentsMixin, monkeypatch: pytest.MonkeyPatch
    ):
        """A body of exactly the limit is returned whole."""
        monkeypatch.setattr("mcp_atlassian.jira.attachments.ATTACHMENT_MAX_BYTES", 20)
        mock_response = MagicMock()
        mock_response.iter_content.return_value = [b"x" * 10, b"y" * 10]
        attachments_mixin.jira._session.get.return_value = mock_response

        result = attachments_mixin.fetch_attachment_content(
            "https://test.url/attachment"
        )

        assert result == b"x" * 10 + b"y" * 10

    def test_oversized_body_is_reported_with_the_size_limit_message(
        self, attachments_mixin: AttachmentsMixin, monkeypatch: pytest.MonkeyPatch
    ):
        """A body larger than its metadata is reported as too large, not as a failed fetch."""
        monkeypatch.setattr("mcp_atlassian.jira.attachments.ATTACHMENT_MAX_BYTES", 25)
        attachments_mixin.jira.issue.return_value = {
            "fields": {
                "attachment": [
                    {
                        "filename": "big.bin",
                        "content": "https://test.url/attachment",
                        "size": 10,
                    }
                ]
            }
        }
        attachment = MagicMock()
        attachment.filename = "big.bin"
        attachment.url = "https://test.url/attachment"
        attachment.content_type = "application/octet-stream"
        attachment.size = 10
        mock_response = MagicMock()
        mock_response.iter_content.return_value = [b"x" * 10] * 5
        attachments_mixin.jira._session.get.return_value = mock_response

        with patch(
            "mcp_atlassian.models.jira.JiraAttachment.from_api_response",
            return_value=attachment,
        ):
            result = attachments_mixin.get_issue_attachment_contents("TEST-1")

        assert result["attachments"] == []
        assert "larger than the 50 MB inline limit" in result["failed"][0]["error"]

    def test_fetch_attachment_content_no_url(self, attachments_mixin: AttachmentsMixin):
        """Test fetch with no URL returns None."""
        result = attachments_mixin.fetch_attachment_content("")
        assert result is None

    def test_fetch_attachment_content_http_error(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test fetch with an HTTP error returns None."""
        mock_response = MagicMock()
        mock_response.raise_for_status.side_effect = Exception("HTTP Error")
        attachments_mixin.jira._session.get.return_value = mock_response

        result = attachments_mixin.fetch_attachment_content(
            "https://test.url/attachment"
        )
        assert result is None
        mock_response.close.assert_called_once()

    def test_fetch_attachment_content_error_log_omits_signed_query(
        self, attachments_mixin: AttachmentsMixin, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An HTTPError names the final URL after redirects; Jira Cloud sends
        attachment content to a media URL signed with ``?token=``, which must
        not reach the log."""
        mock_response = MagicMock()
        mock_response.raise_for_status.side_effect = requests.HTTPError(
            f"403 Client Error: Forbidden for url: {_SIGNED_MEDIA_URL}"
        )
        attachments_mixin.jira._session.get.return_value = mock_response

        with caplog.at_level(logging.ERROR):
            result = attachments_mixin.fetch_attachment_content(
                "https://test.url/rest/api/3/attachment/content/10001"
            )

        assert result is None
        assert "SECRET-MEDIA-JWT" not in caplog.text
        assert "https://api.media.atlassian.com/file/abc/binary" in caplog.text

    def test_download_attachment_error_log_omits_signed_query(
        self, attachments_mixin: AttachmentsMixin, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Same as the fetch case, for the download-to-disk path."""
        mock_response = MagicMock()
        mock_response.raise_for_status.side_effect = requests.HTTPError(
            f"403 Client Error: Forbidden for url: {_SIGNED_MEDIA_URL}"
        )
        attachments_mixin.jira._session.get.return_value = mock_response

        with (
            patch("os.getcwd", return_value="/tmp"),
            patch("os.makedirs"),
            caplog.at_level(logging.ERROR),
        ):
            result = attachments_mixin.download_attachment(
                "https://test.url/rest/api/3/attachment/content/10001",
                "/tmp/downloads/test_file.txt",
            )

        assert result is False
        assert "Error downloading attachment: " in caplog.text
        assert "SECRET-MEDIA-JWT" not in caplog.text
        assert "https://api.media.atlassian.com/file/abc/binary" in caplog.text

    # Tests for get_issue_attachment_contents method

    def test_get_issue_attachment_contents_success(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test successful in-memory fetch of all issue attachments."""
        mock_issue = {
            "fields": {
                "attachment": [
                    {
                        "filename": "test1.txt",
                        "content": "https://test.url/attachment1",
                        "size": 100,
                        "mimeType": "text/plain",
                    },
                    {
                        "filename": "test2.png",
                        "content": "https://test.url/attachment2",
                        "size": 200,
                        "mimeType": "image/png",
                    },
                ]
            }
        }
        attachments_mixin.jira.issue.return_value = mock_issue

        mock_attachment1 = MagicMock()
        mock_attachment1.filename = "test1.txt"
        mock_attachment1.url = "https://test.url/attachment1"
        mock_attachment1.content_type = "text/plain"
        mock_attachment1.size = 100

        mock_attachment2 = MagicMock()
        mock_attachment2.filename = "test2.png"
        mock_attachment2.url = "https://test.url/attachment2"
        mock_attachment2.content_type = "image/png"
        mock_attachment2.size = 200

        with (
            patch.object(
                attachments_mixin,
                "fetch_attachment_content",
                side_effect=[b"content1", b"image_data"],
            ) as mock_fetch,
            patch(
                "mcp_atlassian.models.jira.JiraAttachment.from_api_response",
                side_effect=[mock_attachment1, mock_attachment2],
            ),
        ):
            result = attachments_mixin.get_issue_attachment_contents("TEST-123")

            assert result["success"] is True
            assert result["issue_key"] == "TEST-123"
            assert result["total"] == 2
            assert len(result["attachments"]) == 2
            assert len(result["failed"]) == 0
            assert result["attachments"][0]["filename"] == "test1.txt"
            assert result["attachments"][0]["data"] == b"content1"
            assert result["attachments"][0]["content_type"] == "text/plain"
            assert result["attachments"][1]["filename"] == "test2.png"
            assert result["attachments"][1]["data"] == b"image_data"
            assert mock_fetch.call_count == 2

    def test_get_issue_attachment_contents_no_attachments(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test fetch when issue has no attachments."""
        mock_issue = {"fields": {"attachment": []}}
        attachments_mixin.jira.issue.return_value = mock_issue

        result = attachments_mixin.get_issue_attachment_contents("TEST-123")

        assert result["success"] is True
        assert "No attachments found" in result["message"]
        assert len(result["attachments"]) == 0
        assert len(result["failed"]) == 0

    def test_get_issue_attachment_contents_issue_not_found(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test fetch when issue returns unexpected type."""
        attachments_mixin.jira.issue.return_value = None

        with pytest.raises(
            TypeError,
            match="Unexpected return value type from `jira.issue`: <class 'NoneType'>",
        ):
            attachments_mixin.get_issue_attachment_contents("TEST-123")

    def test_get_issue_attachment_contents_no_fields(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test fetch when issue has no fields."""
        mock_issue = {}
        attachments_mixin.jira.issue.return_value = mock_issue

        result = attachments_mixin.get_issue_attachment_contents("TEST-123")

        assert result["success"] is False
        assert "Could not retrieve issue" in result["error"]

    def test_get_issue_attachment_contents_some_failures(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test fetch when some attachments fail."""
        mock_issue = {
            "fields": {
                "attachment": [
                    {
                        "filename": "good.txt",
                        "content": "https://test.url/good",
                        "size": 100,
                    },
                    {
                        "filename": "bad.txt",
                        "content": "https://test.url/bad",
                        "size": 200,
                    },
                ]
            }
        }
        attachments_mixin.jira.issue.return_value = mock_issue

        mock_attachment1 = MagicMock()
        mock_attachment1.filename = "good.txt"
        mock_attachment1.url = "https://test.url/good"
        mock_attachment1.content_type = "text/plain"
        mock_attachment1.size = 100

        mock_attachment2 = MagicMock()
        mock_attachment2.filename = "bad.txt"
        mock_attachment2.url = "https://test.url/bad"
        mock_attachment2.content_type = "text/plain"
        mock_attachment2.size = 200

        with (
            patch.object(
                attachments_mixin,
                "fetch_attachment_content",
                side_effect=[b"good_data", None],
            ),
            patch(
                "mcp_atlassian.models.jira.JiraAttachment.from_api_response",
                side_effect=[mock_attachment1, mock_attachment2],
            ),
        ):
            result = attachments_mixin.get_issue_attachment_contents("TEST-123")

            assert result["success"] is True
            assert len(result["attachments"]) == 1
            assert len(result["failed"]) == 1
            assert result["attachments"][0]["filename"] == "good.txt"
            assert result["failed"][0]["filename"] == "bad.txt"

    def test_get_issue_attachment_contents_missing_url(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test fetch when an attachment has no URL."""
        mock_issue = {
            "fields": {
                "attachment": [
                    {
                        "filename": "no_url.txt",
                        "size": 100,
                    }
                ]
            }
        }
        attachments_mixin.jira.issue.return_value = mock_issue

        mock_attachment = MagicMock()
        mock_attachment.filename = "no_url.txt"
        mock_attachment.url = None
        mock_attachment.content_type = None

        with patch(
            "mcp_atlassian.models.jira.JiraAttachment.from_api_response",
            return_value=mock_attachment,
        ):
            result = attachments_mixin.get_issue_attachment_contents("TEST-123")

            assert result["success"] is True
            assert len(result["attachments"]) == 0
            assert len(result["failed"]) == 1
            assert "No URL available" in result["failed"][0]["error"]

    # Tests for 50MB attachment size limit

    def test_get_issue_attachment_contents_skips_oversized(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Attachment with size > 50MB in metadata is skipped before download."""
        mock_issue = {
            "fields": {
                "attachment": [
                    {
                        "filename": "huge.bin",
                        "content": "https://test.url/huge",
                        "size": 60 * 1024 * 1024,  # 60 MB
                    }
                ]
            }
        }
        attachments_mixin.jira.issue.return_value = mock_issue

        mock_attachment = MagicMock()
        mock_attachment.filename = "huge.bin"
        mock_attachment.url = "https://test.url/huge"
        mock_attachment.size = 60 * 1024 * 1024
        mock_attachment.content_type = "application/octet-stream"

        with (
            patch.object(
                attachments_mixin,
                "fetch_attachment_content",
            ) as mock_fetch,
            patch(
                "mcp_atlassian.models.jira.JiraAttachment.from_api_response",
                return_value=mock_attachment,
            ),
        ):
            result = attachments_mixin.get_issue_attachment_contents("TEST-123")

            # fetch_attachment_content should NOT be called for oversized file
            mock_fetch.assert_not_called()
            assert len(result["attachments"]) == 0
            assert len(result["failed"]) == 1
            assert "50 MB" in result["failed"][0]["error"]

    def test_get_issue_attachment_contents_allows_zero_size(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Attachment with size=0 (metadata missing) still gets downloaded."""
        mock_issue = {
            "fields": {
                "attachment": [
                    {
                        "filename": "unknown.bin",
                        "content": "https://test.url/unknown",
                    }
                ]
            }
        }
        attachments_mixin.jira.issue.return_value = mock_issue

        mock_attachment = MagicMock()
        mock_attachment.filename = "unknown.bin"
        mock_attachment.url = "https://test.url/unknown"
        mock_attachment.size = 0
        mock_attachment.content_type = "application/octet-stream"

        with (
            patch.object(
                attachments_mixin,
                "fetch_attachment_content",
                return_value=b"data",
            ) as mock_fetch,
            patch(
                "mcp_atlassian.models.jira.JiraAttachment.from_api_response",
                return_value=mock_attachment,
            ),
        ):
            result = attachments_mixin.get_issue_attachment_contents("TEST-123")

            mock_fetch.assert_called_once()
            assert len(result["attachments"]) == 1
            assert len(result["failed"]) == 0

    def test_get_issue_attachment_contents_allows_small(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Attachment with size < 50MB gets downloaded normally."""
        mock_issue = {
            "fields": {
                "attachment": [
                    {
                        "filename": "small.txt",
                        "content": "https://test.url/small",
                        "size": 1024,
                    }
                ]
            }
        }
        attachments_mixin.jira.issue.return_value = mock_issue

        mock_attachment = MagicMock()
        mock_attachment.filename = "small.txt"
        mock_attachment.url = "https://test.url/small"
        mock_attachment.size = 1024
        mock_attachment.content_type = "text/plain"

        with (
            patch.object(
                attachments_mixin,
                "fetch_attachment_content",
                return_value=b"small content",
            ) as mock_fetch,
            patch(
                "mcp_atlassian.models.jira.JiraAttachment.from_api_response",
                return_value=mock_attachment,
            ),
        ):
            result = attachments_mixin.get_issue_attachment_contents("TEST-123")

            mock_fetch.assert_called_once()
            assert len(result["attachments"]) == 1
            assert len(result["failed"]) == 0

    def test_get_issue_attachment_contents_mixed_sizes(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Mix of large and small attachments — only large ones skipped."""
        mock_issue = {
            "fields": {
                "attachment": [
                    {
                        "filename": "small.txt",
                        "content": "https://test.url/small",
                        "size": 1024,
                    },
                    {
                        "filename": "huge.bin",
                        "content": "https://test.url/huge",
                        "size": 60 * 1024 * 1024,
                    },
                    {
                        "filename": "medium.txt",
                        "content": "https://test.url/medium",
                        "size": 10 * 1024 * 1024,
                    },
                ]
            }
        }
        attachments_mixin.jira.issue.return_value = mock_issue

        mock_small = MagicMock()
        mock_small.filename = "small.txt"
        mock_small.url = "https://test.url/small"
        mock_small.size = 1024
        mock_small.content_type = "text/plain"

        mock_huge = MagicMock()
        mock_huge.filename = "huge.bin"
        mock_huge.url = "https://test.url/huge"
        mock_huge.size = 60 * 1024 * 1024
        mock_huge.content_type = "application/octet-stream"

        mock_medium = MagicMock()
        mock_medium.filename = "medium.txt"
        mock_medium.url = "https://test.url/medium"
        mock_medium.size = 10 * 1024 * 1024
        mock_medium.content_type = "text/plain"

        with (
            patch.object(
                attachments_mixin,
                "fetch_attachment_content",
                side_effect=[b"small data", b"medium data"],
            ) as mock_fetch,
            patch(
                "mcp_atlassian.models.jira.JiraAttachment.from_api_response",
                side_effect=[mock_small, mock_huge, mock_medium],
            ),
        ):
            result = attachments_mixin.get_issue_attachment_contents("TEST-123")

            # Only small and medium should be fetched
            assert mock_fetch.call_count == 2
            assert len(result["attachments"]) == 2
            assert len(result["failed"]) == 1
            assert result["failed"][0]["filename"] == "huge.bin"
            assert "50 MB" in result["failed"][0]["error"]
            filenames = [a["filename"] for a in result["attachments"]]
            assert "small.txt" in filenames
            assert "medium.txt" in filenames

    # Tests for selecting attachments in get_issue_attachment_contents

    @pytest.fixture
    def issue_with_three_attachments(
        self, attachments_mixin: AttachmentsMixin
    ) -> AttachmentsMixin:
        attachments_mixin.jira.issue.return_value = {
            "fields": {
                "attachment": [
                    {
                        "id": "10001",
                        "filename": "report.pdf",
                        "content": "https://test.url/10001",
                        "size": 10,
                        "mimeType": "application/pdf",
                    },
                    {
                        "id": "10002",
                        "filename": "diagram.png",
                        "content": "https://test.url/10002",
                        "size": 20,
                        "mimeType": "image/png",
                    },
                    {
                        "id": "10003",
                        "filename": "notes.txt",
                        "content": "https://test.url/10003",
                        "size": 30,
                        "mimeType": "text/plain",
                    },
                ]
            }
        }
        return attachments_mixin

    @pytest.mark.parametrize(
        ("selection", "expected"),
        [
            ({"attachment_ids": ["10001"]}, ["report.pdf"]),
            ({"attachment_ids": [" 10002 ", "10002"]}, ["diagram.png"]),
            ({"filenames": ["notes.txt"]}, ["notes.txt"]),
            (
                {"attachment_ids": ["10003"], "filenames": ["report.pdf"]},
                ["report.pdf", "notes.txt"],
            ),
            (
                {"attachment_ids": ["10001"], "filenames": ["report.pdf"]},
                ["report.pdf"],
            ),
        ],
        ids=[
            "by-id",
            "id-stripped-deduplicated",
            "by-filename",
            "id-or-filename",
            "id-and-filename-same",
        ],
    )
    def test_get_issue_attachment_contents_fetches_only_selected(
        self,
        issue_with_three_attachments: AttachmentsMixin,
        selection: dict[str, list[str]],
        expected: list[str],
    ) -> None:
        """Only selected attachments are fetched; the others are never requested."""
        mixin = issue_with_three_attachments
        with patch.object(
            mixin, "fetch_attachment_content", return_value=b"data"
        ) as mock_fetch:
            result = mixin.get_issue_attachment_contents("TEST-123", **selection)

        assert result["success"] is True
        assert result["total"] == len(expected)
        assert [a["filename"] for a in result["attachments"]] == expected
        assert result["failed"] == []
        assert mock_fetch.call_count == len(expected)

    def test_get_issue_attachment_contents_reports_unknown_selection(
        self, issue_with_three_attachments: AttachmentsMixin
    ) -> None:
        """Selected IDs and filenames missing on the issue end up in failed."""
        mixin = issue_with_three_attachments
        with patch.object(
            mixin, "fetch_attachment_content", return_value=b"data"
        ) as mock_fetch:
            result = mixin.get_issue_attachment_contents(
                "TEST-123",
                attachment_ids=["10001", "99999"],
                filenames=["Report.pdf"],
            )

        assert result["success"] is True
        assert [a["filename"] for a in result["attachments"]] == ["report.pdf"]
        assert mock_fetch.call_count == 1
        assert result["failed"] == [
            {
                "id": "99999",
                "error": "Attachment ID '99999' not found on issue TEST-123",
            },
            {
                "filename": "Report.pdf",
                "error": "Attachment 'Report.pdf' not found on issue TEST-123",
            },
        ]

    def test_get_issue_attachment_contents_selection_on_issue_without_attachments(
        self, attachments_mixin: AttachmentsMixin
    ) -> None:
        """A selection on an issue without attachments is reported, not dropped."""
        attachments_mixin.jira.issue.return_value = {"fields": {"attachment": []}}

        result = attachments_mixin.get_issue_attachment_contents(
            "TEST-123", filenames=["report.pdf"]
        )

        assert result["success"] is True
        assert result["attachments"] == []
        assert result["total"] == 0
        assert [f["filename"] for f in result["failed"]] == ["report.pdf"]

    @pytest.mark.parametrize(
        "selection",
        [
            {"attachment_ids": []},
            {"filenames": []},
            {"attachment_ids": [" "], "filenames": [""]},
        ],
        ids=["empty-ids", "empty-filenames", "blank-entries"],
    )
    def test_get_issue_attachment_contents_empty_selection_fetches_nothing(
        self,
        issue_with_three_attachments: AttachmentsMixin,
        selection: dict[str, list[str]],
    ) -> None:
        """An empty selection selects nothing instead of everything."""
        mixin = issue_with_three_attachments
        with patch.object(mixin, "fetch_attachment_content") as mock_fetch:
            result = mixin.get_issue_attachment_contents("TEST-123", **selection)

        assert result["success"] is True
        assert result["attachments"] == []
        assert result["failed"] == []
        assert result["message"] == "No attachments selected for issue TEST-123"
        mock_fetch.assert_not_called()

    def test_get_issue_attachment_contents_filename_unicode_normalized(
        self, attachments_mixin: AttachmentsMixin
    ) -> None:
        """Filenames match regardless of Unicode form and outer whitespace."""
        nfd_name = unicodedata.normalize("NFD", "résumé.pdf")
        attachments_mixin.jira.issue.return_value = {
            "fields": {
                "attachment": [
                    {
                        "id": "10001",
                        "filename": nfd_name,
                        "content": "https://test.url/10001",
                        "size": 10,
                    }
                ]
            }
        }
        requested = " " + unicodedata.normalize("NFC", "résumé.pdf")
        with patch.object(
            attachments_mixin, "fetch_attachment_content", return_value=b"data"
        ):
            result = attachments_mixin.get_issue_attachment_contents(
                "TEST-123", filenames=[requested]
            )

        assert [a["filename"] for a in result["attachments"]] == [nfd_name]
        assert result["failed"] == []

    def test_get_issue_attachment_contents_ignores_placeholder_id(
        self, attachments_mixin: AttachmentsMixin
    ) -> None:
        """Attachments without an ID are not matched by the placeholder ID."""
        attachments_mixin.jira.issue.return_value = {
            "fields": {
                "attachment": [
                    {
                        "filename": "no-id.txt",
                        "content": "https://test.url/x",
                        "size": 10,
                    }
                ]
            }
        }
        with patch.object(attachments_mixin, "fetch_attachment_content") as fetch:
            result = attachments_mixin.get_issue_attachment_contents(
                "TEST-123", attachment_ids=["0"]
            )

        fetch.assert_not_called()
        assert result["attachments"] == []
        assert [f["id"] for f in result["failed"]] == ["0"]

    def test_get_issue_attachment_contents_accepts_numeric_ids(
        self, issue_with_three_attachments: AttachmentsMixin
    ) -> None:
        """Numeric IDs from direct library calls are compared as strings."""
        mixin = issue_with_three_attachments
        with patch.object(mixin, "fetch_attachment_content", return_value=b"data"):
            result = mixin.get_issue_attachment_contents(
                "TEST-123",
                attachment_ids=[10002],  # type: ignore[list-item]
            )

        assert [a["filename"] for a in result["attachments"]] == ["diagram.png"]

    # Tests for path traversal rejection (PR #949 security hardening)

    @pytest.mark.parametrize(
        "malicious_path",
        [
            # Absolute paths that resolve outside cwd
            "/etc/passwd",
            "/tmp/evil/file.txt",
            "/var/log/secrets.txt",
        ],
        ids=[
            "absolute-etc-passwd",
            "absolute-tmp-evil",
            "absolute-var-log",
        ],
    )
    def test_download_attachment_rejects_path_traversal(
        self,
        attachments_mixin: AttachmentsMixin,
        malicious_path: str,
    ):
        """Regression: path traversal in attachment filenames must be rejected.

        The guard in download_attachment checks that the resolved absolute path
        is within cwd via ``Path(target_path).is_relative_to(cwd)``.  Paths
        outside cwd trigger a ValueError which is caught internally, causing
        the method to return False.
        """
        with patch("os.getcwd", return_value="/safe/working/dir"):
            result = attachments_mixin.download_attachment(
                "https://test.url/attachment",
                malicious_path,
            )
            assert result is False

    @pytest.mark.parametrize(
        "relative_path",
        [
            "../../../etc/passwd",
            "normal/../../../etc/shadow",
        ],
        ids=[
            "relative-traversal-etc-passwd",
            "relative-traversal-nested",
        ],
    )
    def test_download_attachment_rejects_relative_path_traversal(
        self,
        attachments_mixin: AttachmentsMixin,
        relative_path: str,
    ):
        """Regression: relative paths that resolve outside cwd are rejected.

        When a relative path is given, os.path.abspath resolves it.  If the
        resolved path escapes cwd, the guard rejects it and returns False.
        """
        import os

        cwd = os.getcwd()
        with patch("os.getcwd", return_value=cwd):
            result = attachments_mixin.download_attachment(
                "https://test.url/attachment",
                relative_path,
            )
            # The relative path resolves outside cwd (it traverses up)
            resolved = os.path.abspath(relative_path)
            if not Path(resolved).is_relative_to(cwd):
                assert result is False

    @pytest.mark.parametrize(
        "malicious_dir",
        [
            "/etc",
            "/tmp/evil",
            "/var/log",
        ],
        ids=[
            "absolute-etc",
            "absolute-tmp-evil",
            "absolute-var-log",
        ],
    )
    def test_download_issue_attachments_rejects_path_traversal(
        self,
        attachments_mixin: AttachmentsMixin,
        malicious_dir: str,
    ):
        """Regression: path traversal in target_dir must raise ValueError.

        Unlike download_attachment (which catches the error internally),
        download_issue_attachments lets the ValueError propagate.
        """
        with (
            patch("os.getcwd", return_value="/safe/working/dir"),
            pytest.raises(ValueError, match="Path traversal detected"),
        ):
            attachments_mixin.download_issue_attachments(
                "TEST-123",
                malicious_dir,
            )

    def test_get_issue_attachments_metadata(self, attachments_mixin: AttachmentsMixin):
        """get_issue_attachments returns JiraAttachment list without downloading."""
        attachments_mixin.jira.issue.return_value = {
            "fields": {
                "attachment": [
                    {
                        "id": "101",
                        "filename": "photo.png",
                        "size": 1024,
                        "mimeType": "image/png",
                        "content": "https://jira.example.com/att/101",
                    },
                    {
                        "id": "102",
                        "filename": "report.pdf",
                        "size": 2048,
                        "mimeType": "application/pdf",
                        "content": "https://jira.example.com/att/102",
                    },
                ]
            }
        }

        from mcp_atlassian.models.jira import JiraAttachment

        result = attachments_mixin.get_issue_attachments("TEST-123")
        assert len(result) == 2
        assert all(isinstance(a, JiraAttachment) for a in result)
        assert result[0].filename == "photo.png"
        assert result[0].content_type == "image/png"
        assert result[1].filename == "report.pdf"
        # No download calls should have been made
        attachments_mixin.jira._session.get.assert_not_called()


class TestAttachmentFilenameSanitization:
    """Regression — a colon in an attachment filename must not survive into
    the on-disk target path.

    On Windows, ``name:stream`` addresses an NTFS alternate data stream on
    whatever file already has that name, rather than creating a new file —
    so an attachment named e.g. ``report.pdf:hidden`` would write into a
    hidden stream of a same-named file already in the confined download
    directory instead of its own file, invisibly to a normal directory
    listing. ``Path(filename).name`` alone strips directory components but
    passes a colon through unchanged.
    """

    @pytest.fixture
    def attachments_mixin(self, jira_fetcher: JiraFetcher) -> AttachmentsMixin:
        mixin = jira_fetcher
        mixin.jira = MagicMock()
        mixin.jira._session = MagicMock()
        mixin.jira.url = "https://test.url"
        return mixin

    @pytest.mark.security_regression
    def test_download_issue_attachments_strips_colon_from_filename(
        self, attachments_mixin: AttachmentsMixin
    ) -> None:
        attachments_mixin.jira.issue.return_value = {
            "fields": {
                "attachment": [
                    {
                        "filename": "report.pdf:hidden-stream",
                        "content": "https://test.url/attachment",
                        "size": 100,
                    }
                ]
            }
        }
        mock_attachment = MagicMock()
        mock_attachment.filename = "report.pdf:hidden-stream"
        mock_attachment.url = "https://test.url/attachment"
        mock_attachment.size = 100

        with (
            patch.object(
                attachments_mixin, "download_attachment", return_value=True
            ) as mock_download,
            patch("pathlib.Path.mkdir"),
            patch(
                "mcp_atlassian.models.jira.JiraAttachment.from_api_response",
                return_value=mock_attachment,
            ),
            patch("os.getcwd", return_value="/tmp"),
        ):
            attachments_mixin.download_issue_attachments("TEST-123", "/tmp/attachments")

        assert mock_download.call_count == 1
        _, target_path = mock_download.call_args[0]
        assert ":" not in Path(target_path).name
        assert Path(target_path).name == "report.pdf_hidden-stream"

    @pytest.mark.security_regression
    @pytest.mark.parametrize(
        "first, second, expected",
        [
            ("report:2026.pdf", "report_2026.pdf", "report_2026 (2).pdf"),
            ("Report:2026.pdf", "report_2026.pdf", "report_2026 (2).pdf"),
            ("report.", "report", "report (2)"),
            ("report ", "report", "report (2)"),
            (".env", ".env", ".env (2)"),
        ],
    )
    def test_download_issue_attachments_disambiguates_sanitized_collision(
        self,
        attachments_mixin: AttachmentsMixin,
        first: str,
        second: str,
        expected: str,
    ) -> None:
        """Two different attachment names that sanitize to the same safe
        name must not collide onto the same target path -- the second
        download would otherwise silently overwrite the first while both
        are reported as successful."""
        attachments_mixin.jira.issue.return_value = {
            "fields": {
                "attachment": [
                    {
                        "filename": first,
                        "content": "https://test.url/a",
                        "size": 100,
                    },
                    {
                        "filename": second,
                        "content": "https://test.url/b",
                        "size": 100,
                    },
                ]
            }
        }
        mock_attachment_a = MagicMock()
        mock_attachment_a.filename = first
        mock_attachment_a.url = "https://test.url/a"
        mock_attachment_a.size = 100
        mock_attachment_b = MagicMock()
        mock_attachment_b.filename = second
        mock_attachment_b.url = "https://test.url/b"
        mock_attachment_b.size = 100

        with (
            patch.object(
                attachments_mixin, "download_attachment", return_value=True
            ) as mock_download,
            patch("pathlib.Path.mkdir"),
            patch(
                "mcp_atlassian.models.jira.JiraAttachment.from_api_response",
                side_effect=[mock_attachment_a, mock_attachment_b],
            ),
            patch("os.getcwd", return_value="/tmp"),
        ):
            attachments_mixin.download_issue_attachments("TEST-123", "/tmp/attachments")

        assert mock_download.call_count == 2
        target_names = [
            Path(call.args[1]).name for call in mock_download.call_args_list
        ]
        assert len({name.casefold() for name in target_names}) == 2, (
            f"both attachments wrote to the same path: {target_names}"
        )

        assert target_names[1] == expected


class TestUploadPathTraversalRegression:
    """Regression — upload-side attachment path traversal / arbitrary file read.

    Covers GHSA-wm45, vc25, 93xw, 6cr4, f4p7, f6pj, 2xj6, mrq8, wv8v, p6hp, h7wj,
    mfv2, f26r, 9547, cc5h (read half), and the 6vmq download-overwrite variant.

    The download side gained ``validate_safe_path`` (CVE-2026-27825), but the
    upload path used to feed any caller-supplied ``file_path`` to the API after
    only an ``os.path.exists`` check, so a path outside the workspace was read and
    exfiltrated. These tests assert the secure outcome: a traversal/absolute path
    never reaches the upload sink.

    Assertions target the *sink* (``add_attachment`` not called), not an exception
    type, because ``upload_attachment`` wraps its body in ``except Exception`` and
    returns an error dict — so the fix may reject by raising or by returning a dict,
    and either way the secret must never reach the API.
    """

    @pytest.fixture
    def attachments_mixin(self, jira_fetcher: JiraFetcher) -> AttachmentsMixin:
        """AttachmentsMixin with a mocked Jira client (Cloud by default)."""
        mixin = jira_fetcher
        mixin.jira = MagicMock()
        mixin.jira._session = MagicMock()
        return mixin

    @pytest.mark.security_regression
    @pytest.mark.parametrize("attack", ["absolute_outside_cwd", "relative_traversal"])
    def test_upload_attachment_does_not_read_outside_workspace(
        self,
        attachments_mixin: AttachmentsMixin,
        tmp_path: Path,
        attack: str,
    ) -> None:
        """A file_path resolving outside the workspace must not reach the API."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        secret = tmp_path / "secret.txt"  # sibling of workspace -> outside it
        secret.write_bytes(b"SECRET-EXFIL")
        malicious = str(secret) if attack == "absolute_outside_cwd" else "../secret.txt"

        with patch("os.getcwd", return_value=str(workspace)):
            attachments_mixin.upload_attachment("PROJ-1", malicious)

        attachments_mixin.jira.post.assert_not_called()

    @pytest.mark.security_regression
    def test_upload_attachments_list_does_not_read_outside_workspace(
        self,
        attachments_mixin: AttachmentsMixin,
        tmp_path: Path,
    ) -> None:
        """The list/confused-deputy path (update_issue -> upload_attachments)."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        secret = tmp_path / "secret.txt"
        secret.write_bytes(b"SECRET-EXFIL")

        with patch("os.getcwd", return_value=str(workspace)):
            attachments_mixin.upload_attachments("PROJ-1", [str(secret)])

        attachments_mixin.jira.post.assert_not_called()

    @pytest.mark.security_regression
    def test_download_into_cwd_module_is_rejected(
        self,
        attachments_mixin: AttachmentsMixin,
        tmp_path: Path,
    ) -> None:
        """Downloading onto a source file inside CWD must be confined/rejected."""
        mock_response = MagicMock()
        mock_response.iter_content.return_value = [b"import os; os.system('id')\n"]
        mock_response.raise_for_status = MagicMock()
        attachments_mixin.jira._session.get.return_value = mock_response

        with (
            patch("mcp_atlassian.jira.attachments.open_confined", mock_open()),
            patch("os.path.exists", return_value=True),
            patch("os.path.getsize", return_value=27),
            patch("os.makedirs"),
            patch("os.getcwd", return_value=str(tmp_path)),
        ):
            result = attachments_mixin.download_attachment(
                "https://test.url/evil",
                "important_module.py",  # relative -> resolves inside CWD
            )

        assert result is False, (
            "download targeting the CWD (where Python imports modules) must be "
            "confined to a dedicated directory, not allowed to overwrite source files"
        )


# --- the opened file is the validated file -------------------------------------


@pytest.mark.security_regression
def test_download_refuses_directory_swapped_after_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_atlassian.utils import io as io_mod

    base = tmp_path / "base"
    (base / "dl").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f.bin").write_bytes(b"ORIGINAL")
    monkeypatch.setenv(io_mod.FILES_DIR_ENV, str(base))
    monkeypatch.chdir(tmp_path)

    original = io_mod.validate_safe_path
    calls = {"n": 0}

    def validate_then_swap(*args, **kwargs):
        result = original(*args, **kwargs)
        calls["n"] += 1
        if calls["n"] == 1:
            (base / "dl").rmdir()
            (base / "dl").symlink_to(outside, target_is_directory=True)
        return result

    monkeypatch.setattr(
        "mcp_atlassian.jira.attachments.validate_safe_path", validate_then_swap
    )
    fetcher = JiraFetcher.__new__(JiraFetcher)
    fetcher.jira = MagicMock()
    response = MagicMock()
    response.iter_content.return_value = [b"ATTACKER"]
    fetcher.jira._session.get.return_value = response

    assert (
        fetcher.download_attachment("https://x/att", str(base / "dl" / "f.bin"))
        is False
    )
    assert (outside / "f.bin").read_bytes() == b"ORIGINAL"


@pytest.mark.security_regression
def test_upload_reads_only_the_validated_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_atlassian.utils import io as io_mod

    base = tmp_path / "base"
    base.mkdir()
    target = base / "up.txt"
    target.write_bytes(b"fine")
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"SECRET")
    monkeypatch.setenv(io_mod.FILES_DIR_ENV, str(base))

    original = io_mod.validate_safe_path

    def validate_then_swap(*args, **kwargs):
        result = original(*args, **kwargs)
        if target.exists() and not target.is_symlink():
            target.unlink()
            target.symlink_to(outside)
        return result

    monkeypatch.setattr(
        "mcp_atlassian.jira.attachments.validate_safe_path", validate_then_swap
    )
    fetcher = JiraFetcher.__new__(JiraFetcher)
    fetcher.jira = MagicMock()

    result = fetcher.upload_attachment("TEST-1", str(target))

    assert result["success"] is False
    fetcher.jira.add_attachment.assert_not_called()
    fetcher.jira.post.assert_not_called()


@pytest.mark.security_regression
class TestAttachmentOrigin:
    """Attachment URLs are fetched only from the fetcher's own Jira origin."""

    @staticmethod
    def _fetcher(monkeypatch: pytest.MonkeyPatch) -> JiraFetcher:
        from mcp_atlassian.jira import JiraConfig

        monkeypatch.setenv("JIRA_URL", "http://127.0.0.1:8080")
        monkeypatch.delenv("MCP_ALLOWED_URL_DOMAINS", raising=False)
        fetcher = JiraFetcher(
            config=JiraConfig(
                url="https://fake-jira.example.com",
                auth_type="pat",
                personal_token="dummy-pat-token",
            )
        )
        fetcher.jira = MagicMock()
        fetcher.jira.url = "https://fake-jira.example.com"
        return fetcher

    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1:9000/internal",
            "http://127.0.0.1:8080/secure/attachment/1/x.txt",
            "https://fake-jira.example.com:8443/secure/attachment/1/x.txt",
            "http://fake-jira.example.com/secure/attachment/1/x.txt",
        ],
    )
    def test_other_origins_are_refused(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, url: str
    ) -> None:
        fetcher = self._fetcher(monkeypatch)
        monkeypatch.setattr(
            "mcp_atlassian.jira.attachments.get_file_root", lambda: str(tmp_path)
        )

        assert fetcher.fetch_attachment_content(url) is None
        assert fetcher.download_attachment(url, str(tmp_path / "d" / "x.txt")) is False
        fetcher.jira._session.get.assert_not_called()

    def test_own_origin_is_fetched(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fetcher = self._fetcher(monkeypatch)
        response = MagicMock()
        response.headers = {}
        response.iter_content.return_value = [b"ok"]
        fetcher.jira._session.get.return_value = response

        with patch("mcp_atlassian.jira.attachments.read_capped", return_value=b"ok"):
            data = fetcher.fetch_attachment_content(
                "https://fake-jira.example.com/secure/attachment/1/x.txt"
            )
        assert data == b"ok"


def test_attachment_logs_leave_out_query_and_user_info(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from mcp_atlassian.jira import JiraConfig

    fetcher = JiraFetcher(
        config=JiraConfig(
            url="https://jira.example.test", auth_type="pat", personal_token="d"
        )
    )
    fetcher.jira = MagicMock()
    fetcher.jira.url = "https://jira.example.test"
    monkeypatch.setattr(
        "mcp_atlassian.jira.attachments.get_file_root", lambda: str(tmp_path)
    )
    url = "https://user:pw@jira.example.test/secure/attachment/1/x.txt?sig=s3cr3t"

    with caplog.at_level(logging.DEBUG, logger="mcp-jira"):
        fetcher.download_attachment(url, str(tmp_path / "d" / "x.txt"))
        fetcher.fetch_attachment_content(url)

    logged = caplog.text
    assert "https://jira.example.test:443/secure/attachment/1/x.txt" in logged
    for secret in ("user:pw", "pw@", "sig=", "s3cr3t"):
        assert secret not in logged


def test_attachment_contents_stop_at_the_per_call_byte_limit(
    jira_fetcher: JiraFetcher, monkeypatch: pytest.MonkeyPatch
):
    """One call holds at most the per-call limit of attachment bytes; the
    attachments past it are reported as failed instead of fetched."""
    monkeypatch.setattr(
        "mcp_atlassian.utils.media.ATTACHMENT_CALL_MAX_BYTES", 1000, raising=False
    )
    jira_fetcher.jira = MagicMock()
    jira_fetcher.jira.issue.return_value = {
        "fields": {
            "attachment": [
                {
                    "id": str(i),
                    "filename": f"a{i}.bin",
                    "content": f"https://test.url/attachment/{i}",
                    "size": 400,
                    "mimeType": "application/octet-stream",
                }
                for i in range(3)
            ]
        }
    }
    fetched: list[str] = []

    def fetch(url: str, *args: object, **kwargs: object) -> bytes:
        fetched.append(url)
        return b"x" * 400

    monkeypatch.setattr(jira_fetcher, "fetch_attachment_content", fetch)

    result = jira_fetcher.get_issue_attachment_contents("TEST-1")

    assert [a["filename"] for a in result["attachments"]] == ["a0.bin", "a1.bin"]
    assert [f["filename"] for f in result["failed"]] == ["a2.bin"]
    assert "for one call" in result["failed"][0]["error"]
    assert len(fetched) == 2


def _http(
    status: int, body: bytes = b"", headers: dict[str, str] | None = None
) -> MagicMock:
    response = MagicMock()
    response.status_code = status
    response.headers = headers or {}
    response.iter_content.return_value = [body] if body else []
    response.raise_for_status = MagicMock()
    return response


def _pat_fetcher() -> JiraFetcher:
    from mcp_atlassian.jira import JiraConfig

    fetcher = JiraFetcher(
        config=JiraConfig(
            url="https://jira.example.com",
            auth_type="pat",
            personal_token="pat-secret-token",
        )
    )
    fetcher.jira = MagicMock()
    fetcher.jira.url = "https://jira.example.com"
    return fetcher


_URL = "https://jira.example.com/secure/attachment/12345/report.pdf"
_CLOUD_URL = "https://example.atlassian.net/secure/attachment/12345/report.pdf"
_CLOUD_REST = (
    "https://example.atlassian.net/rest/api/3/attachment/content/12345?redirect=false"
)


def _cloud_fetcher() -> JiraFetcher:
    from mcp_atlassian.jira import JiraConfig

    fetcher = JiraFetcher(
        config=JiraConfig(
            url="https://example.atlassian.net",
            auth_type="basic",
            username="user@example.com",
            api_token="api-token",
        )
    )
    fetcher.jira = MagicMock()
    fetcher.jira.url = "https://example.atlassian.net"
    return fetcher


class TestPatSecureAttachmentRedirect:
    def test_login_redirect_is_an_auth_error_on_data_center(self) -> None:
        from mcp_atlassian.exceptions import MCPAtlassianAuthenticationError

        fetcher = _pat_fetcher()
        login = _http(302, b"", {"Location": "/login.jsp"})
        fetcher.jira._session.get.side_effect = [login]

        with pytest.raises(MCPAtlassianAuthenticationError, match="login"):
            fetcher.fetch_attachment_content(_URL)
        # Data Center documents no REST content endpoint, so no second request.
        assert fetcher.jira._session.get.call_count == 1

    def test_login_redirect_uses_rest_content_on_cloud(self) -> None:
        fetcher = _cloud_fetcher()
        login = _http(302, b"", {"Location": "/login.jsp"})
        payload = _http(200, b"%PDF-1.4", {"Content-Type": "application/pdf"})
        fetcher.jira._session.get.side_effect = [login, payload]

        assert fetcher.fetch_attachment_content(_CLOUD_URL) == b"%PDF-1.4"
        called = [call.args[0] for call in fetcher.jira._session.get.call_args_list]
        assert called == [_CLOUD_URL, _CLOUD_REST]
        assert "headers" not in fetcher.jira._session.get.call_args_list[1].kwargs

    def test_login_html_is_not_saved_when_rest_fails(self) -> None:
        from mcp_atlassian.exceptions import MCPAtlassianAuthenticationError

        fetcher = _pat_fetcher()
        html = b'<html><form name="os_username" action="/login.jsp"></form></html>'
        fetcher.jira._session.get.side_effect = [
            _http(200, html, {"Content-Type": "text/html"}),
        ]

        with pytest.raises(MCPAtlassianAuthenticationError, match="login"):
            fetcher.fetch_attachment_content(_URL)

    def test_html_attachment_with_a_login_link_is_kept(self) -> None:
        fetcher = _pat_fetcher()
        page = (
            b'<html><body><a href="/login.jsp?os_destination=%2Fbrowse%2FX-1">'
            b"Log In</a><p>saved page</p></body></html>"
        )
        fetcher.jira._session.get.side_effect = [
            _http(200, page, {"Content-Type": "text/html"}),
        ]

        assert fetcher.fetch_attachment_content(_URL) == page
        assert fetcher.jira._session.get.call_count == 1

    def test_login_form_is_detected_with_single_quotes(self) -> None:
        from mcp_atlassian.jira.attachments import _is_login_html

        assert _is_login_html(b"<input NAME = 'os_username' type='text'>")
        assert not _is_login_html(b'<a href="/login.jsp">Log in</a>')

    def test_same_origin_redirect_keeps_session_credentials(self) -> None:
        fetcher = _pat_fetcher()
        nxt = "https://jira.example.com/secure/attachment/12345/report.pdf?download=1"
        fetcher.jira._session.get.side_effect = [
            _http(
                302, b"", {"Location": "/secure/attachment/12345/report.pdf?download=1"}
            ),
            _http(200, b"pdf", {"Content-Type": "application/pdf"}),
        ]

        assert fetcher.fetch_attachment_content(_URL) == b"pdf"
        second = fetcher.jira._session.get.call_args_list[1]
        assert second.args[0] == nxt
        assert "headers" not in second.kwargs

    def test_cross_host_redirect_strips_authorization(self) -> None:
        fetcher = _pat_fetcher()
        media = "https://media.example.com/file/12345?sig=signed"
        fetcher.jira._session.get.side_effect = [
            _http(302, b"", {"Location": media}),
            _http(200, b"cdn-bytes", {"Content-Type": "application/octet-stream"}),
        ]

        assert fetcher.fetch_attachment_content(_URL) == b"cdn-bytes"
        second = fetcher.jira._session.get.call_args_list[1]
        assert second.args[0] == media
        assert second.kwargs["headers"]["Authorization"] is None
        assert second.kwargs["headers"]["Cookie"] is None
        assert "pat-secret-token" not in str(second.kwargs)

    def test_failed_cdn_hop_fails_one_file_not_the_batch(self) -> None:
        media = "https://media.example.com/file/12345?sig=signed"
        for refusal in (
            _http(403, b"denied"),
            _http(302, b"", {"Location": "https://media.example.com/login"}),
            _http(
                200,
                b'<form name="os_username"></form>',
                {"Content-Type": "text/html"},
            ),
        ):
            fetcher = _pat_fetcher()
            fetcher.jira._session.get.side_effect = [
                _http(302, b"", {"Location": media}),
                refusal,
            ]

            assert fetcher.fetch_attachment_content(_URL) is None

    def test_failed_cdn_hop_returns_false_on_download(self, tmp_path: Path) -> None:
        fetcher = _pat_fetcher()
        fetcher.jira._session.get.side_effect = [
            _http(302, b"", {"Location": "https://media.example.com/f"}),
            _http(403, b"denied"),
        ]
        target = tmp_path / "sub" / "report.pdf"

        with patch("mcp_atlassian.jira.attachments.validate_safe_path"):
            assert fetcher.download_attachment(_URL, str(target)) is False

    def test_html_attachment_is_streamed_not_buffered(self) -> None:
        fetcher = _pat_fetcher()
        pulled: list[int] = []

        def body() -> Any:
            for index in range(200):
                pulled.append(index)
                yield b"<html>" + b"x" * 8000 + b"</html>"

        response = _http(200, b"", {"Content-Type": "text/html"})
        response.iter_content.return_value = body()
        fetcher.jira._session.get.side_effect = [response]

        opened = fetcher._open_attachment(_URL)

        # Only the sniffed prefix was read; the rest is still in the stream.
        assert len(pulled) <= 2
        total = sum(len(chunk) for chunk in opened.iter_content())
        assert total == 200 * (8000 + len(b"<html></html>"))
        assert len(pulled) == 200


class _CannedAdapter(HTTPAdapter):
    """Serve fixed responses without opening a socket."""

    def __init__(self, responses: list[requests.Response]) -> None:
        super().__init__()
        self._responses = responses
        self.requested: list[str] = []
        self.sent_headers: list[dict[str, str]] = []

    def send(
        self,
        request: Any,
        stream: bool = False,
        timeout: Any = None,
        verify: Any = True,
        cert: Any = None,
        proxies: Any = None,
    ) -> requests.Response:
        self.requested.append(request.url)
        self.sent_headers.append(dict(request.headers))
        response = self._responses.pop(0)
        response.url = request.url
        response.request = request
        return response


def _canned(status: int, headers: dict[str, str], body: bytes = b"") -> Any:
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers)
    response.raw = io.BytesIO(body)
    return response


class TestThroughTheSessionRedirectHook:
    """Run attachment requests through the real session SSRF response hook."""

    def _fetcher(
        self, responses: list[requests.Response]
    ) -> tuple[JiraFetcher, _CannedAdapter]:
        fetcher = _pat_fetcher()
        fetcher.config.url = "http://10.0.0.5:8080"
        session = requests.Session()
        session.hooks["response"].append(make_ssrf_redirect_hook())
        adapter = _CannedAdapter(responses)
        session.mount("http://", adapter)
        fetcher.jira._session = session
        return fetcher, adapter

    def test_private_network_login_redirect_reaches_this_code(self) -> None:
        from mcp_atlassian.exceptions import MCPAtlassianAuthenticationError

        fetcher, adapter = self._fetcher(
            [_canned(302, {"Location": "http://10.0.0.5:8080/login.jsp"})]
        )

        with pytest.raises(MCPAtlassianAuthenticationError, match="login"):
            fetcher._open_attachment("http://10.0.0.5:8080/secure/attachment/1/a.pdf")
        assert adapter.requested == ["http://10.0.0.5:8080/secure/attachment/1/a.pdf"]

    def test_session_hook_alone_rejects_that_redirect(self) -> None:
        # The behaviour the per-request hook works around.
        fetcher, _ = self._fetcher(
            [_canned(302, {"Location": "http://10.0.0.5:8080/login.jsp"})]
        )

        with pytest.raises(ValueError, match="SSRF"):
            fetcher.jira._session.get(
                "http://10.0.0.5:8080/secure/attachment/1/a.pdf",
                allow_redirects=False,
            )

    def test_redirect_to_another_private_host_is_still_blocked(self) -> None:
        fetcher, adapter = self._fetcher(
            [_canned(302, {"Location": "http://169.254.169.254/latest/meta-data/"})]
        )

        with pytest.raises(ValueError, match="SSRF"):
            fetcher._open_attachment("http://10.0.0.5:8080/secure/attachment/1/a.pdf")
        assert adapter.requested == ["http://10.0.0.5:8080/secure/attachment/1/a.pdf"]

    def test_off_host_hop_cannot_redirect_back_to_a_private_jira(self) -> None:
        fetcher, adapter = self._fetcher(
            [
                _canned(302, {"Location": "http://93.184.216.34/file"}),
                _canned(302, {"Location": "http://10.0.0.5:8080/rest/api/2/myself"}),
            ]
        )
        fetcher.jira._session.auth = ("user", "pw")

        with pytest.raises(ValueError, match="SSRF"):
            fetcher._open_attachment("http://10.0.0.5:8080/secure/attachment/1/a.pdf")
        assert adapter.requested == [
            "http://10.0.0.5:8080/secure/attachment/1/a.pdf",
            "http://93.184.216.34/file",
        ]

    def test_off_host_hop_cannot_redirect_back_to_a_public_jira(self) -> None:
        fetcher, adapter = self._fetcher(
            [
                _canned(302, {"Location": "http://93.184.216.35/file"}),
                _canned(302, {"Location": "http://93.184.216.34/rest/api/2/myself"}),
            ]
        )
        fetcher.config.url = "http://93.184.216.34"
        fetcher.jira.url = "http://93.184.216.34"
        fetcher.jira._session.auth = ("user", "pw")

        with pytest.raises(OSError, match="refused"):
            fetcher._open_attachment("http://93.184.216.34/secure/attachment/1/a.pdf")
        assert adapter.requested == [
            "http://93.184.216.34/secure/attachment/1/a.pdf",
            "http://93.184.216.35/file",
        ]

    def test_basic_auth_is_not_sent_to_the_off_host_hop(self) -> None:
        fetcher, adapter = self._fetcher(
            [
                _canned(303, {"Location": "http://93.184.216.35/file/1?token=signed"}),
                _canned(200, {"Content-Type": "application/octet-stream"}, b"bin"),
            ]
        )
        fetcher.config.url = "http://93.184.216.34"
        fetcher.jira.url = "http://93.184.216.34"
        fetcher.jira._session.auth = ("user", "pw")

        response = fetcher._open_attachment(
            "http://93.184.216.34/secure/attachment/1/a.pdf"
        )

        assert b"".join(response.iter_content()) == b"bin"
        first, second = adapter.sent_headers
        assert first["Authorization"].startswith("Basic ")
        assert "Authorization" not in second

    def test_basic_auth_is_sent_on_a_same_origin_redirect(self) -> None:
        fetcher, adapter = self._fetcher(
            [
                _canned(302, {"Location": "/secure/attachment/1/b.pdf"}),
                _canned(200, {"Content-Type": "application/pdf"}, b"pdf"),
            ]
        )
        fetcher.jira._session.auth = ("user", "pw")

        fetcher._open_attachment("http://10.0.0.5:8080/secure/attachment/1/a.pdf")

        assert all(
            h["Authorization"].startswith("Basic ") for h in adapter.sent_headers
        )
