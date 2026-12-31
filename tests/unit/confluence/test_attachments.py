"""Tests for the Confluence attachments module."""

import io
import json
import logging
import os
import tempfile
from pathlib import Path
from unittest.mock import (
    AsyncMock,
    MagicMock,
    Mock,
    PropertyMock,
    mock_open,
    patch,
)

import pytest
import requests
from mcp.types import EmbeddedResource, TextContent

from mcp_atlassian.confluence.attachments import (
    DRAWIO_MEDIA_TYPE,
    AttachmentsMixin,
    _guess_attachment_content_type,
    validate_attachment_id,
)
from mcp_atlassian.confluence.config import ConfluenceConfig
from mcp_atlassian.utils.media import AttachmentTooLargeError
from mcp_atlassian.utils.oauth import BYOAccessTokenOAuthConfig

# Test scenarios for AttachmentsMixin
#
# 1. Single Attachment Upload (upload_attachment method):
#    - Success case: Uploads attachment correctly
#    - Path handling: Converts relative path to absolute path
#    - Error cases:
#      - No content ID provided
#      - No file path provided
#      - File not found
#      - API error during upload
#
# 2. Multiple Attachments Upload (upload_attachments method):
#    - Success case: Uploads multiple files correctly
#    - Partial success: Some files upload successfully, others fail
#    - Error cases:
#      - Empty list of file paths
#      - No content ID provided
#
# 3. Single Attachment Download (download_attachment method):
#    - Success case: Downloads attachment correctly with proper HTTP response
#    - Path handling: Converts relative path to absolute path
#    - Error cases:
#      - No URL provided
#      - HTTP error during download
#      - File write error
#      - File not created after write operation
#
# 4. Content Attachments Download (download_content_attachments method):
#    - Success case: Downloads all attachments for content
#    - Path handling: Converts relative target directory to absolute path
#    - Edge cases:
#      - Content has no attachments
#      - API error retrieving attachments
#      - Some attachments fail to download
#      - Attachment has missing download URL
#
# 5. Get Content Attachments (get_content_attachments method):
#    - Success case: Retrieves all attachments for content
#    - Pagination: Handles paginated results
#    - Error cases:
#      - No content ID provided
#      - API error retrieving attachments
#      - Empty results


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
        attachments_mixin.confluence._session.get.assert_not_called()

    @pytest.fixture
    def attachments_mixin(self, confluence_client) -> AttachmentsMixin:
        """Create an AttachmentsMixin instance for testing."""
        # AttachmentsMixin inherits from ConfluenceClient, so we need to create it properly
        with patch(
            "mcp_atlassian.confluence.attachments.ConfluenceClient.__init__"
        ) as mock_init:
            mock_init.return_value = None
            mixin = AttachmentsMixin()
            # Copy the necessary attributes from our mocked client
            mixin.confluence = confluence_client.confluence
            mixin.config = confluence_client.config
            mixin.preprocessor = confluence_client.preprocessor
            return mixin

    def _mock_rest_api_upload(
        self, attachments_mixin, response_data=None, raise_error=None
    ):
        """Helper to mock the direct REST API upload call.

        Args:
            attachments_mixin: The mixin fixture
            response_data: Dict to return from API (default: successful attachment)
            raise_error: Exception to raise from API call (default: None)

        Returns:
            The mock response object
        """
        if response_data is None:
            response_data = {
                "results": [
                    {
                        "id": "att12345",
                        "type": "attachment",
                        "title": "test_file.txt",
                        "extensions": {"mediaType": "text/plain", "fileSize": 100},
                        "_links": {
                            "download": "/download/attachments/123/test_file.txt"
                        },
                        "version": {"number": 1},
                    }
                ]
            }

        mock_response = Mock()
        if raise_error:
            attachments_mixin.confluence._session.post.side_effect = raise_error
        else:
            mock_response.status_code = 200
            mock_response.json.return_value = response_data
            mock_response.raise_for_status.return_value = None
            attachments_mixin.confluence._session.post.return_value = mock_response

        return mock_response

    # Tests for upload_attachment method

    def test_upload_attachment_success(self, attachments_mixin: AttachmentsMixin):
        """Test successful attachment upload."""
        # Mock the REST API call
        self._mock_rest_api_upload(attachments_mixin)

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
                "mcp_atlassian.confluence.attachments.open_confined",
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
                "123456",
                "/absolute/path/test_file.txt",
                comment="Test comment",
                minor_edit=False,
            )

            # Assertions
            assert result["success"] is True
            assert result["content_id"] == "123456"
            assert result["filename"] == "test_file.txt"
            assert result["size"] == 100
            assert result["id"] == "att12345"

            # Verify the REST API was called with correct parameters
            attachments_mixin.confluence._session.post.assert_called_once()
            call_args = attachments_mixin.confluence._session.post.call_args

            # Check URL
            assert "/rest/api/content/123456/child/attachment" in call_args[0][0]

            # Check headers include X-Atlassian-Token with correct value (hyphen required
            # by Confluence Server/DC to bypass XSRF validation)
            assert call_args[1]["headers"]["X-Atlassian-Token"] == "no-check"

            # Check minorEdit was passed in data
            assert call_args[1]["data"]["minorEdit"] == "false"
            # Note: comment is now in files dict as multipart form data, not in data dict

    def _capture_upload_url(self, attachments_mixin, config_url: str) -> str:
        """Run an upload with the given config URL and return the request URL.

        Sets ``config.url`` (which drives ``is_cloud``), performs an upload with
        all file I/O mocked, and returns the URL passed to ``session.post``.
        """
        attachments_mixin.config.url = config_url
        self._mock_rest_api_upload(attachments_mixin)

        with (
            patch("os.getcwd", return_value="/absolute/path"),
            patch("os.path.exists", return_value=True),
            patch("os.path.getsize", return_value=100),
            patch("os.path.isabs", return_value=True),
            patch("os.path.abspath", return_value="/absolute/path/test_file.txt"),
            patch("os.path.basename", return_value="test_file.txt"),
            patch(
                "mcp_atlassian.confluence.attachments.open_confined",
                mock_open(read_data=b"test content"),
            ),
        ):
            attachments_mixin.upload_attachment(
                "123456", "/absolute/path/test_file.txt"
            )

        return attachments_mixin.confluence._session.post.call_args[0][0]

    def test_upload_attachment_cloud_adds_wiki_prefix(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Cloud bare site URL gets the /wiki prefix (otherwise the call 404s)."""
        url = self._capture_upload_url(attachments_mixin, "https://test.atlassian.net")

        assert (
            url == "https://test.atlassian.net/wiki"
            "/rest/api/content/123456/child/attachment"
        )

    def test_upload_attachment_cloud_no_double_wiki_prefix(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Cloud URL already ending in /wiki must not become /wiki/wiki."""
        url = self._capture_upload_url(
            attachments_mixin, "https://test.atlassian.net/wiki"
        )

        assert "/wiki/wiki" not in url
        assert (
            url == "https://test.atlassian.net/wiki"
            "/rest/api/content/123456/child/attachment"
        )

    def test_upload_attachment_server_dc_no_wiki_prefix(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Server/DC URLs are unchanged — no /wiki prefix is added."""
        url = self._capture_upload_url(
            attachments_mixin, "https://confluence.example.com"
        )

        assert "/wiki" not in url
        assert (
            url == "https://confluence.example.com"
            "/rest/api/content/123456/child/attachment"
        )

    def test_upload_attachment_relative_path(
        self, attachments_mixin: AttachmentsMixin, tmp_path: Path
    ):
        """A relative path inside the workspace resolves and uploads."""
        self._mock_rest_api_upload(attachments_mixin)

        (tmp_path / "test_file.txt").write_bytes(b"test content")

        with patch("os.getcwd", return_value=str(tmp_path)):
            result = attachments_mixin.upload_attachment("123456", "test_file.txt")

        assert result["success"] is True
        attachments_mixin.confluence._session.post.assert_called_once()

    def test_upload_attachment_no_content_id(self, attachments_mixin: AttachmentsMixin):
        """Test attachment upload with no content ID."""
        result = attachments_mixin.upload_attachment("", "/path/to/file.txt")

        # Assertions
        assert result["success"] is False
        assert "No content ID provided" in result["error"]
        # Should not call API at all
        attachments_mixin.confluence._session.post.assert_not_called()

    def test_upload_attachment_no_file_path(self, attachments_mixin: AttachmentsMixin):
        """Test attachment upload with no file path."""
        result = attachments_mixin.upload_attachment("123456", "")

        # Assertions
        assert result["success"] is False
        assert "No file path provided" in result["error"]
        # Should not call API at all
        attachments_mixin.confluence._session.post.assert_not_called()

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
        ):
            mock_exists.return_value = False
            mock_isabs.return_value = True
            mock_abspath.return_value = "/absolute/path/test_file.txt"

            result = attachments_mixin.upload_attachment(
                "123456", "/absolute/path/test_file.txt"
            )

            # Assertions
            assert result["success"] is False
            assert "File not found" in result["error"]
            # Should not call API if file doesn't exist
            attachments_mixin.confluence._session.post.assert_not_called()

    def test_upload_attachment_api_error(self, attachments_mixin: AttachmentsMixin):
        """Test attachment upload with an API error."""
        # Mock the REST API to raise an exception
        from requests.exceptions import HTTPError

        self._mock_rest_api_upload(
            attachments_mixin, raise_error=HTTPError("API Error")
        )

        # Mock file operations
        with (
            patch("os.getcwd", return_value="/absolute/path"),
            patch("os.path.exists") as mock_exists,
            patch("os.path.isabs") as mock_isabs,
            patch("os.path.abspath") as mock_abspath,
            patch("os.path.basename") as mock_basename,
            patch("os.path.getsize") as mock_getsize,
            patch(
                "mcp_atlassian.confluence.attachments.open_confined",
                mock_open(read_data=b"test content"),
            ),
        ):
            mock_exists.return_value = True
            mock_isabs.return_value = True
            mock_abspath.return_value = "/absolute/path/test_file.txt"
            mock_basename.return_value = "test_file.txt"
            mock_getsize.return_value = 100

            result = attachments_mixin.upload_attachment(
                "123456", "/absolute/path/test_file.txt"
            )

            # Assertions: exception is caught by upload_attachment and returned as failure dict
            assert result["success"] is False
            assert "API Error" in result["error"]

    def test_upload_attachment_versioning_fallback(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test that re-uploading an existing file triggers the versioning fallback.

        On Confluence Server/DC, uploading a file with the same name as an existing
        attachment returns HTTP 400 with 'same file name' in the body. The code must
        then GET the existing attachment ID and POST to /child/attachment/{id}/data
        to create a new version.
        """
        attachments_mixin.config.url = "https://confluence.example.com"
        filename = "test file & notes #1.txt"
        updated_attachment = {
            "id": "att12345",
            "type": "attachment",
            "title": filename,
            "extensions": {"mediaType": "text/plain", "fileSize": 200},
            "_links": {"download": f"/download/attachments/123/{filename}"},
            "version": {"number": 2},
        }

        # First POST returns 400 "same file name"
        conflict_response = Mock()
        conflict_response.status_code = 400
        conflict_response.text = (
            f"Attachment with same file name already exists: {filename}"
        )

        # GET list returns existing attachment
        list_response = Mock()
        list_response.status_code = 200
        list_response.raise_for_status.return_value = None
        list_response.json.return_value = {"results": [{"id": "att12345"}]}

        # Second POST (to /data endpoint) returns the updated attachment
        update_response = Mock()
        update_response.status_code = 200
        update_response.raise_for_status.return_value = None
        update_response.json.return_value = updated_attachment

        attachments_mixin.confluence._session.post.side_effect = [
            conflict_response,
            update_response,
        ]
        attachments_mixin.confluence._session.get.return_value = list_response

        with (
            patch("os.getcwd", return_value="/absolute/path"),
            patch("os.path.exists", return_value=True),
            patch("os.path.getsize", return_value=200),
            patch("os.path.isabs", return_value=True),
            patch("os.path.abspath", return_value=f"/absolute/path/{filename}"),
            patch("os.path.basename", return_value=filename),
            patch(
                "mcp_atlassian.confluence.attachments.open_confined",
                mock_open(read_data=b"updated content"),
            ),
        ):
            result = attachments_mixin.upload_attachment(
                "123456", f"/absolute/path/{filename}"
            )

        assert result["success"] is True
        assert result["filename"] == filename

        # Verify the lookup URL escapes query-special filename characters.
        list_call_url = attachments_mixin.confluence._session.get.call_args[0][0]
        assert "filename=test%20file%20%26%20notes%20%231.txt" in list_call_url

        # Verify the versioning POST was made to the /data endpoint
        assert attachments_mixin.confluence._session.post.call_count == 2
        second_call_url = attachments_mixin.confluence._session.post.call_args_list[1][
            0
        ][0]
        assert "/child/attachment/att12345/data" in second_call_url

    def test_upload_attachment_versioning_fallback_uses_v2_under_oauth(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Cloud OAuth looks the attachment id up through v2, not the v1 list.

        Atlassian removed the v1 ``child/attachment`` read endpoint from the
        OAuth gateway (410 Gone), so the v1 GET made re-uploading an existing
        filename impossible.
        """
        filename = "report.pdf"
        updated_attachment = {"id": "att999", "title": filename}

        conflict_response = Mock()
        conflict_response.status_code = 400
        conflict_response.text = (
            f"Attachment with same file name already exists: {filename}"
        )
        update_response = Mock()
        update_response.status_code = 200
        update_response.raise_for_status.return_value = None
        update_response.json.return_value = updated_attachment

        attachments_mixin.confluence._session.post.side_effect = [
            conflict_response,
            update_response,
        ]
        v2_adapter = Mock()
        v2_adapter.get_page_attachments.return_value = {
            "results": [{"id": "att999", "title": filename}]
        }

        with (
            patch.object(
                type(attachments_mixin),
                "_v2_adapter",
                new_callable=PropertyMock,
                return_value=v2_adapter,
            ),
            patch("os.getcwd", return_value="/absolute/path"),
            patch("os.path.exists", return_value=True),
            patch("os.path.getsize", return_value=200),
            patch("os.path.isabs", return_value=True),
            patch("os.path.abspath", return_value=f"/absolute/path/{filename}"),
            patch("os.path.basename", return_value=filename),
            patch(
                "mcp_atlassian.confluence.attachments.open_confined",
                mock_open(read_data=b"updated content"),
            ),
        ):
            result = attachments_mixin.upload_attachment(
                "123456", f"/absolute/path/{filename}"
            )

        assert result["success"] is True
        v2_adapter.get_page_attachments.assert_called_once_with(
            "123456", filename=filename
        )
        attachments_mixin.confluence._session.get.assert_not_called()
        second_call_url = attachments_mixin.confluence._session.post.call_args_list[1][
            0
        ][0]
        assert "/child/attachment/att999/data" in second_call_url

    # Tests for upload_attachments method

    @pytest.mark.parametrize(
        "url", ["https://example.atlassian.net/wiki", "https://dc.example.com"]
    )
    def test_upload_attachments_success(
        self, attachments_mixin: AttachmentsMixin, url: str
    ) -> None:
        """Test successful upload of multiple attachments."""
        attachments_mixin.config.url = url
        file_paths = [
            "/path/to/file1.txt",
            "/path/to/file2.pdf",
            "/path/to/file3.jpg",
        ]

        # Create mock successful results for each file
        mock_results = [
            {
                "success": True,
                "content_id": "123456",
                "filename": f"file{i + 1}.{ext}",
                "size": 100 * (i + 1),
                "id": f"att{i + 1}",
            }
            for i, ext in enumerate(["txt", "pdf", "jpg"])
        ]

        with patch.object(
            attachments_mixin, "upload_attachment", side_effect=mock_results
        ) as mock_upload:
            # Call the method
            result = attachments_mixin.upload_attachments("123456", file_paths)

            # Assertions
            assert result["success"] is True
            assert result["content_id"] == "123456"
            assert result["total"] == 3
            assert len(result["uploaded"]) == 3
            assert len(result["failed"]) == 0

            # Check that upload_attachment was called for each file
            assert mock_upload.call_count == 3
            # Calls are made with positional args, not keyword args
            mock_upload.assert_any_call("123456", "/path/to/file1.txt", None, True)  # noqa: FBT003
            mock_upload.assert_any_call("123456", "/path/to/file2.pdf", None, True)  # noqa: FBT003
            mock_upload.assert_any_call("123456", "/path/to/file3.jpg", None, True)  # noqa: FBT003

            # Verify uploaded files details
            assert result["uploaded"][0]["filename"] == "file1.txt"
            assert result["uploaded"][1]["filename"] == "file2.pdf"
            assert result["uploaded"][2]["filename"] == "file3.jpg"

    def test_upload_attachments_mixed_results(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test upload of multiple attachments with mixed success and failure."""
        file_paths = [
            "/path/to/file1.txt",  # Will succeed
            "/path/to/file2.pdf",  # Will fail
            "/path/to/file3.jpg",  # Will succeed
        ]

        # Create mock results with mixed success/failure
        mock_results = [
            {
                "success": True,
                "content_id": "123456",
                "filename": "file1.txt",
                "size": 100,
                "id": "att1",
            },
            {"success": False, "error": "File not found: /path/to/file2.pdf"},
            {
                "success": True,
                "content_id": "123456",
                "filename": "file3.jpg",
                "size": 300,
                "id": "att3",
            },
        ]

        with patch.object(
            attachments_mixin, "upload_attachment", side_effect=mock_results
        ) as mock_upload:
            # Call the method
            result = attachments_mixin.upload_attachments("123456", file_paths)

            # Assertions
            assert result["success"] is False
            assert result["content_id"] == "123456"
            assert result["total"] == 3
            assert len(result["uploaded"]) == 2
            assert len(result["failed"]) == 1
            assert mock_upload.call_count == 3

            # Verify uploaded file details are preserved for retry resolution
            assert result["uploaded"][0]["id"] == "att1"
            assert result["uploaded"][1]["id"] == "att3"

            # Verify failed file details
            assert result["failed"][0]["filename"] == "file2.pdf"
            assert "File not found" in result["failed"][0]["error"]

    def test_upload_attachments_all_failed(self, attachments_mixin: AttachmentsMixin):
        """A batch in which no file was uploaded does not report success."""
        with patch.object(
            attachments_mixin,
            "upload_attachment",
            return_value={"success": False, "error": "403 Client Error"},
        ):
            result = attachments_mixin.upload_attachments("123456", ["a.txt", "b.txt"])

        assert result["success"] is False
        assert result["uploaded"] == []
        assert [f["filename"] for f in result["failed"]] == ["a.txt", "b.txt"]

    def test_upload_attachments_empty_list(self, attachments_mixin: AttachmentsMixin):
        """Test upload with an empty list of file paths."""
        result = attachments_mixin.upload_attachments("123456", [])

        # Assertions
        assert result["success"] is False
        assert "No file paths provided" in result["error"]

    def test_upload_attachments_no_content_id(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test upload with no content ID provided."""
        result = attachments_mixin.upload_attachments("", ["/path/to/file.txt"])

        # Assertions
        assert result["success"] is False
        assert "No content ID provided" in result["error"]

    # Tests for upload_attachment_from_content method

    def test_upload_attachment_from_content_success(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test successful in-memory attachment upload (no filesystem access)."""
        self._mock_rest_api_upload(attachments_mixin)

        result = attachments_mixin.upload_attachment_from_content(
            "123456",
            "test_file.txt",
            b"test content",
            comment="Test comment",
            minor_edit=False,
        )

        assert result["success"] is True
        assert result["content_id"] == "123456"
        assert result["filename"] == "test_file.txt"
        assert result["size"] == len(b"test content")
        assert result["id"] == "att12345"

        # The REST API must be called without ever touching the filesystem
        attachments_mixin.confluence._session.post.assert_called_once()
        call_args = attachments_mixin.confluence._session.post.call_args
        assert "/rest/api/content/123456/child/attachment" in call_args[0][0]
        assert call_args[1]["headers"]["X-Atlassian-Token"] == "no-check"
        assert call_args[1]["data"]["minorEdit"] == "false"
        # The raw bytes are sent directly as the multipart file payload
        assert call_args[1]["files"]["file"] == (
            "test_file.txt",
            b"test content",
            "text/plain",
        )

    def test_upload_drawio_diagram_without_extension_sends_drawio_type(
        self, attachments_mixin: AttachmentsMixin
    ):
        """A draw.io diagram is named without an extension; Server/DC keeps the
        part's Content-Type, and the draw.io macro shows 404 unless it is
        application/vnd.jgraph.mxfile."""
        self._mock_rest_api_upload(attachments_mixin)
        diagram = b'<mxfile host="drawio"><diagram name="Page-1"/></mxfile>'

        result = attachments_mixin.upload_attachment_from_content(
            "123456", "Architecture", diagram
        )

        assert result["success"] is True
        call_args = attachments_mixin.confluence._session.post.call_args
        assert call_args[1]["files"]["file"] == (
            "Architecture",
            diagram,
            DRAWIO_MEDIA_TYPE,
        )

    # Attachment comments that contain a comma. Confluence Cloud reads the
    # create endpoint's comment field as a comma-separated list, one entry per
    # file, and answers HTTP 400 when the counts differ.

    def test_cloud_comma_comment_is_stored_unchanged(
        self, attachments_mixin: AttachmentsMixin
    ):
        """On Cloud a comment with a comma is set after the create, text intact."""
        attachments_mixin.config.url = "https://test.atlassian.net/wiki"
        self._mock_rest_api_upload(attachments_mixin)
        session = attachments_mixin.confluence._session
        session.put.return_value = Mock(status_code=200, text="{}")

        result = attachments_mixin.upload_attachment_from_content(
            "123456",
            "a.txt",
            b"x",
            comment="redrawn (chain, broker)",
            minor_edit=False,
        )

        assert result["success"] is True
        assert "warning" not in result
        session.post.assert_called_once()
        assert "comment" not in session.post.call_args[1]["files"]
        session.put.assert_called_once()
        assert session.put.call_args[0][0] == (
            "https://test.atlassian.net/wiki"
            "/rest/api/content/123456/child/attachment/att12345"
        )
        assert session.put.call_args[1]["json"] == {
            "id": "att12345",
            "type": "attachment",
            "version": {"number": 1, "minorEdit": False},
            "metadata": {"comment": "redrawn (chain, broker)"},
        }

    def test_cloud_comma_comment_failure_is_a_warning(
        self, attachments_mixin: AttachmentsMixin
    ):
        """The upload still succeeds when only the comment could not be set."""
        from requests.exceptions import HTTPError

        attachments_mixin.config.url = "https://test.atlassian.net/wiki"
        self._mock_rest_api_upload(attachments_mixin)
        refused = Mock(status_code=403, text="Forbidden")
        refused.raise_for_status.side_effect = HTTPError("403 Client Error")
        attachments_mixin.confluence._session.put.return_value = refused

        result = attachments_mixin.upload_attachment_from_content(
            "123456", "a.txt", b"x", comment="alpha, beta"
        )

        assert result["success"] is True
        assert result["id"] == "att12345"
        assert "comment was not set" in result["warning"]
        assert "403" in result["warning"]

    def test_cloud_comma_comment_goes_with_a_new_version(
        self, attachments_mixin: AttachmentsMixin
    ):
        """A new version of an existing attachment carries the comment itself."""
        attachments_mixin.config.url = "https://test.atlassian.net/wiki"
        conflict = Mock(status_code=400)
        conflict.text = "Cannot add a new attachment with same file name: a.txt"
        updated = Mock(status_code=200)
        updated.raise_for_status.return_value = None
        updated.json.return_value = {"id": "att12345", "version": {"number": 2}}
        found = Mock(status_code=200)
        found.raise_for_status.return_value = None
        found.json.return_value = {"results": [{"id": "att12345"}]}
        session = attachments_mixin.confluence._session
        session.post.side_effect = [conflict, updated]
        session.get.return_value = found

        result = attachments_mixin.upload_attachment_from_content(
            "123456", "a.txt", b"x", comment="alpha, beta"
        )

        assert result["success"] is True
        assert "warning" not in result
        create_call, version_call = session.post.call_args_list
        assert "comment" not in create_call[1]["files"]
        assert version_call[0][0].endswith("/child/attachment/att12345/data")
        assert version_call[1]["files"]["comment"][1] == "alpha, beta"
        session.put.assert_not_called()

    @pytest.mark.parametrize(
        "url,comment",
        [
            pytest.param(
                "https://test.atlassian.net/wiki", "no comma here", id="cloud-plain"
            ),
            pytest.param(
                "https://confluence.example.com", "alpha, beta", id="server-comma"
            ),
        ],
    )
    def test_comment_is_sent_with_the_upload(
        self, attachments_mixin: AttachmentsMixin, url: str, comment: str
    ):
        """Every other comment travels in the create request, unchanged."""
        attachments_mixin.config.url = url
        self._mock_rest_api_upload(attachments_mixin)
        session = attachments_mixin.confluence._session

        result = attachments_mixin.upload_attachment_from_content(
            "123456", "a.txt", b"x", comment=comment
        )

        assert result["success"] is True
        assert session.post.call_args[1]["files"]["comment"][1] == comment
        session.put.assert_not_called()

    def test_upload_error_carries_the_response_body(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Confluence's reason for refusing an upload reaches the caller."""
        from requests.exceptions import HTTPError

        response = Mock(status_code=400)
        response.text = "Must be same number of attachment files and comments."
        response.raise_for_status.side_effect = HTTPError("400 Client Error")
        attachments_mixin.confluence._session.post.return_value = response

        result = attachments_mixin.upload_attachment_from_content(
            "123456", "a.txt", b"x"
        )

        assert result["success"] is False
        assert "400 Client Error" in result["error"]
        assert "Must be same number" in result["error"]

    def test_upload_error_body_is_capped(self, attachments_mixin: AttachmentsMixin):
        """A long error page does not flood the tool result."""
        from requests.exceptions import HTTPError

        response = Mock(status_code=502)
        response.text = "<html>" + "x" * 20_000
        response.raise_for_status.side_effect = HTTPError("502 Server Error")
        attachments_mixin.confluence._session.post.return_value = response

        result = attachments_mixin.upload_attachment_from_content(
            "123456", "a.txt", b"x"
        )

        assert result["success"] is False
        assert "502 Server Error: <html>xxx" in result["error"]
        assert len(result["error"]) < 600

    def test_upload_attachment_from_content_no_content_id(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test in-memory upload with no content ID."""
        result = attachments_mixin.upload_attachment_from_content(
            "", "test_file.txt", b"data"
        )

        assert result["success"] is False
        assert "No content ID provided" in result["error"]
        attachments_mixin.confluence._session.post.assert_not_called()

    def test_upload_attachment_from_content_no_filename(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test in-memory upload with no filename."""
        result = attachments_mixin.upload_attachment_from_content("123456", "", b"data")

        assert result["success"] is False
        assert "No filename provided" in result["error"]
        attachments_mixin.confluence._session.post.assert_not_called()

    def test_upload_attachment_from_content_api_error(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test in-memory upload surfaces API errors as a failure result."""
        from requests.exceptions import HTTPError

        self._mock_rest_api_upload(
            attachments_mixin, raise_error=HTTPError("API Error")
        )

        result = attachments_mixin.upload_attachment_from_content(
            "123456", "test_file.txt", b"data"
        )

        assert result["success"] is False
        assert "API Error" in result["error"]

    def test_upload_attachment_from_content_versioning_fallback(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test in-memory upload can update an existing attachment version."""
        attachments_mixin.config.url = "https://confluence.example.com"
        filename = "test file & notes #1.txt"
        updated_attachment = {
            "id": "att12345",
            "type": "attachment",
            "title": filename,
            "extensions": {"mediaType": "text/plain", "fileSize": 200},
            "_links": {"download": f"/download/attachments/123/{filename}"},
            "version": {"number": 2},
        }

        conflict_response = Mock()
        conflict_response.status_code = 400
        conflict_response.text = (
            f"Attachment with same file name already exists: {filename}"
        )

        list_response = Mock()
        list_response.status_code = 200
        list_response.raise_for_status.return_value = None
        list_response.json.return_value = {"results": [{"id": "att12345"}]}

        update_response = Mock()
        update_response.status_code = 200
        update_response.raise_for_status.return_value = None
        update_response.json.return_value = updated_attachment

        attachments_mixin.confluence._session.post.side_effect = [
            conflict_response,
            update_response,
        ]
        attachments_mixin.confluence._session.get.return_value = list_response

        result = attachments_mixin.upload_attachment_from_content(
            "123456",
            filename,
            b"updated content",
        )

        assert result["success"] is True
        assert result["filename"] == filename
        assert result["id"] == "att12345"

        list_call_url = attachments_mixin.confluence._session.get.call_args[0][0]
        assert "filename=test%20file%20%26%20notes%20%231.txt" in list_call_url

        assert attachments_mixin.confluence._session.post.call_count == 2
        second_call = attachments_mixin.confluence._session.post.call_args_list[1]
        assert "/child/attachment/att12345/data" in second_call[0][0]
        # Cloud returns 415 for a new-version upload whose file part has no
        # Content-Type, so the part must always carry one.
        assert second_call[1]["files"]["file"] == (
            filename,
            b"updated content",
            "text/plain",
        )

    def test_upload_attachment_from_content_version_retries_415_as_octet_stream(
        self, attachments_mixin: AttachmentsMixin
    ):
        """A 415 on the version POST is retried once with application/octet-stream.

        Confluence Cloud answers HTTP 415 for some otherwise correct part types
        when an upload creates a new version of an existing attachment
        (CONFCLOUD-85383). The documented workaround is application/octet-stream,
        so the version POST is retried once with that type and the create POST
        is left alone.
        """
        filename = "notes.md"
        updated_attachment = {
            "id": "att12345",
            "type": "attachment",
            "title": filename,
            "extensions": {"mediaType": "text/markdown", "fileSize": 15},
            "_links": {"download": f"/download/attachments/123/{filename}"},
            "version": {"number": 2},
        }

        conflict_response = Mock()
        conflict_response.status_code = 400
        conflict_response.text = (
            f"Attachment with same file name already exists: {filename}"
        )

        list_response = Mock()
        list_response.status_code = 200
        list_response.raise_for_status.return_value = None
        list_response.json.return_value = {"results": [{"id": "att12345"}]}

        rejected_version = Mock()
        rejected_version.status_code = 415
        rejected_version.text = ""

        retried_version = Mock()
        retried_version.status_code = 200
        retried_version.raise_for_status.return_value = None
        retried_version.json.return_value = updated_attachment

        attachments_mixin.confluence._session.post.side_effect = [
            conflict_response,
            rejected_version,
            retried_version,
        ]
        attachments_mixin.confluence._session.get.return_value = list_response

        result = attachments_mixin.upload_attachment_from_content(
            "123456",
            filename,
            b"# updated notes",
        )

        assert result["success"] is True
        assert result["id"] == "att12345"

        assert attachments_mixin.confluence._session.post.call_count == 3
        version_calls = attachments_mixin.confluence._session.post.call_args_list[1:]
        for call in version_calls:
            assert "/child/attachment/att12345/data" in call[0][0]
        assert version_calls[0][1]["files"]["file"][2] == "text/markdown"
        assert version_calls[1][1]["files"]["file"][2] == "application/octet-stream"

    def test_upload_attachment_from_content_version_does_not_retry_415_on_server_dc(
        self, attachments_mixin: AttachmentsMixin
    ):
        """A 415 on the version POST is raised on Server/DC, with no retry.

        The octet-stream retry is a Cloud workaround (CONFCLOUD-85383). On
        Server/DC a 415 means something else, so it is surfaced as it is and
        the file part is never re-sent.
        """
        from requests.exceptions import HTTPError

        filename = "notes.md"
        attachments_mixin.config.url = "https://confluence.example.com"
        assert attachments_mixin.config.is_cloud is False

        conflict_response = Mock()
        conflict_response.status_code = 400
        conflict_response.text = (
            f"Attachment with same file name already exists: {filename}"
        )

        list_response = Mock()
        list_response.status_code = 200
        list_response.raise_for_status.return_value = None
        list_response.json.return_value = {"results": [{"id": "att12345"}]}

        rejected_version = Mock()
        rejected_version.status_code = 415
        rejected_version.text = ""
        rejected_version.raise_for_status.side_effect = HTTPError(
            "415 Client Error", response=rejected_version
        )

        attachments_mixin.confluence._session.post.side_effect = [
            conflict_response,
            rejected_version,
        ]
        attachments_mixin.confluence._session.get.return_value = list_response

        with pytest.raises(HTTPError):
            attachments_mixin._upload_attachment_from_bytes(
                "123456",
                filename,
                b"# updated notes",
                comment=None,
                minor_edit=False,
            )

        # the create POST and exactly one version POST: no octet-stream retry
        assert attachments_mixin.confluence._session.post.call_count == 2
        version_call = attachments_mixin.confluence._session.post.call_args_list[1]
        assert "/child/attachment/att12345/data" in version_call[0][0]
        assert version_call[1]["files"]["file"][2] == "text/markdown"

    # Tests for download_attachment method

    def test_download_attachment_success(self, attachments_mixin: AttachmentsMixin):
        """Test successful attachment download."""
        # Mock the response
        mock_response = MagicMock()
        mock_response.iter_content.return_value = [b"test content"]
        mock_response.raise_for_status = MagicMock()
        attachments_mixin.confluence._session.get.return_value = mock_response

        # Use platform-independent temp path for cross-platform testing
        test_path = os.path.join(tempfile.gettempdir(), "test_file.txt")

        # Mock file operations
        with (
            patch(
                "mcp_atlassian.confluence.attachments.open_confined", mock_open()
            ) as mock_file,
            patch("os.path.exists") as mock_exists,
            patch("os.path.getsize") as mock_getsize,
            patch("os.makedirs") as mock_makedirs,
            patch("mcp_atlassian.confluence.attachments.validate_safe_path"),
        ):
            mock_exists.return_value = True
            mock_getsize.return_value = 12  # Length of "test content"

            # Call the method
            result = attachments_mixin.download_attachment(
                "https://example.atlassian.net/attachment", test_path
            )

            # Assertions
            assert result is True
            attachments_mixin.confluence._session.get.assert_called_once_with(
                "https://example.atlassian.net/attachment", stream=True
            )
            # Path should remain unchanged since it's already absolute
            mock_file.assert_called_once_with(test_path, "wb")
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
        attachments_mixin.confluence._session.get.return_value = mock_response

        # Mock file operations
        with (
            patch(
                "mcp_atlassian.confluence.attachments.open_confined", mock_open()
            ) as mock_file,
            patch("os.path.exists") as mock_exists,
            patch("os.path.getsize") as mock_getsize,
            patch("os.makedirs") as mock_makedirs,
            patch(
                "mcp_atlassian.confluence.attachments.get_file_root",
                return_value=Path("/absolute/path"),
            ),
            patch("mcp_atlassian.confluence.attachments.validate_safe_path"),
        ):
            mock_exists.return_value = True
            mock_getsize.return_value = 12

            # A relative path resolves against the configured file root.
            result = attachments_mixin.download_attachment(
                "https://example.atlassian.net/attachment", "downloads/test_file.txt"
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
        attachments_mixin.confluence._session.get.return_value = mock_response

        with patch("mcp_atlassian.confluence.attachments.validate_safe_path"):
            result = attachments_mixin.download_attachment(
                "https://example.atlassian.net/attachment", "/tmp/test_file.txt"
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
        attachments_mixin.confluence._session.get.return_value = mock_response

        # Mock file operations to raise an exception during write
        with (
            patch(
                "mcp_atlassian.confluence.attachments.open_confined", mock_open()
            ) as mock_file,
            patch("os.makedirs") as mock_makedirs,
            patch("mcp_atlassian.confluence.attachments.validate_safe_path"),
        ):
            mock_file().write.side_effect = OSError("Write error")

            result = attachments_mixin.download_attachment(
                "https://example.atlassian.net/attachment", "/tmp/test_file.txt"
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
        attachments_mixin.confluence._session.get.return_value = mock_response

        # Mock file operations
        with (
            patch(
                "mcp_atlassian.confluence.attachments.open_confined", mock_open()
            ) as mock_file,
            patch("os.path.exists") as mock_exists,
            patch("os.makedirs") as mock_makedirs,
            patch("mcp_atlassian.confluence.attachments.validate_safe_path"),
        ):
            mock_exists.return_value = False  # File doesn't exist after write

            result = attachments_mixin.download_attachment(
                "https://example.atlassian.net/attachment", "/tmp/test_file.txt"
            )
            assert result is False

    # Tests for fetch_attachment_content method

    @pytest.mark.parametrize(
        "url", ["https://example.atlassian.net", "https://dc.example.com/wiki"]
    )
    def test_fetch_attachment_content_success(
        self, attachments_mixin: AttachmentsMixin, url: str
    ) -> None:
        """Test successful in-memory attachment fetch returns bytes."""
        attachments_mixin.config.url = url
        mock_response = Mock()
        mock_response.raise_for_status.return_value = None
        mock_response.iter_content.return_value = [b"hello ", b"world"]
        attachments_mixin.confluence._session.get.return_value = mock_response

        result = attachments_mixin.fetch_attachment_content(f"{url}/download/att123")

        assert result == b"hello world"
        attachments_mixin.confluence._session.get.assert_called_once_with(
            f"{url}/download/att123", stream=True
        )
        mock_response.close.assert_called_once()

    def test_fetch_attachment_content_stops_past_size_limit(
        self, attachments_mixin: AttachmentsMixin, monkeypatch: pytest.MonkeyPatch
    ):
        """A body larger than the limit is refused without reading it to the end."""
        monkeypatch.setattr(
            "mcp_atlassian.confluence.attachments.ATTACHMENT_MAX_BYTES", 25
        )
        consumed: list[int] = []

        def body():
            for index in range(100):
                consumed.append(index)
                yield b"x" * 10

        mock_response = Mock()
        mock_response.raise_for_status.return_value = None
        mock_response.iter_content.return_value = body()
        attachments_mixin.confluence._session.get.return_value = mock_response

        with pytest.raises(AttachmentTooLargeError) as raised:
            attachments_mixin.fetch_attachment_content(
                "https://example.atlassian.net/download/att123"
            )

        assert raised.value.bytes_read == 30
        assert len(consumed) == 3
        mock_response.close.assert_called_once()

    def test_fetch_attachment_content_empty_url(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test fetch_attachment_content returns None for empty URL."""
        assert attachments_mixin.fetch_attachment_content("") is None
        attachments_mixin.confluence._session.get.assert_not_called()

    def test_fetch_attachment_content_http_error(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test fetch_attachment_content returns None on HTTP error."""
        mock_response = Mock()
        mock_response.raise_for_status.side_effect = Exception("404 Not Found")
        attachments_mixin.confluence._session.get.return_value = mock_response

        result = attachments_mixin.fetch_attachment_content(
            "https://example.atlassian.net/download/att123"
        )
        assert result is None
        mock_response.close.assert_called_once()

    def test_fetch_attachment_content_network_exception(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test fetch_attachment_content returns None on network exception."""
        attachments_mixin.confluence._session.get.side_effect = ConnectionError(
            "Connection refused"
        )

        result = attachments_mixin.fetch_attachment_content(
            "https://example.atlassian.net/download/att123"
        )
        assert result is None

    @pytest.mark.parametrize(
        "error",
        [
            # Final URL after the redirect to a signed media URL.
            requests.HTTPError(
                "403 Client Error: Forbidden for url: "
                "https://api.media.atlassian.com/file/abc/binary"
                "?token=SECRET-MEDIA-JWT&client=x"
            ),
            # urllib3 connection errors carry the path and query, no host.
            requests.ConnectionError(
                "HTTPSConnectionPool(host='api.media.atlassian.com', port=443): "
                "Max retries exceeded with url: "
                "/file/abc/binary?token=SECRET-MEDIA-JWT&client=x "
                "(Caused by NewConnectionError('connection refused'))"
            ),
        ],
        ids=["http_error", "connection_error"],
    )
    def test_fetch_and_download_error_logs_omit_signed_query(
        self,
        attachments_mixin: AttachmentsMixin,
        caplog: pytest.LogCaptureFixture,
        tmp_path: Path,
        error: Exception,
    ) -> None:
        """Errors must not log a URL's query: it can hold a signed token."""
        url = (
            "https://example.atlassian.net/download/attachments/1/a.png"
            "?version=1&api=v2"
        )
        mock_response = Mock()
        mock_response.raise_for_status.side_effect = error
        attachments_mixin.confluence._session.get.return_value = mock_response

        # Each handler is checked on its own records, so one passing cannot
        # cover for the other.
        for call, failed, error_prefix in [
            (
                lambda: attachments_mixin.fetch_attachment_content(url),
                None,
                "Error fetching attachment: ",
            ),
            (
                lambda: attachments_mixin.download_attachment(
                    url, str(tmp_path / "a.png")
                ),
                False,
                "Error downloading attachment: ",
            ),
        ]:
            caplog.clear()
            with (
                patch("mcp_atlassian.confluence.attachments.validate_safe_path"),
                caplog.at_level(logging.INFO),
            ):
                assert call() is failed

            error_records = [
                r.getMessage()
                for r in caplog.records
                if r.getMessage().startswith(error_prefix)
            ]
            assert len(error_records) == 1, caplog.text
            assert "/file/abc/binary" in error_records[0]
            assert "SECRET-MEDIA-JWT" not in caplog.text
            assert "version=1" not in caplog.text
            assert (
                "https://example.atlassian.net:443/download/attachments/1/a.png"
                in caplog.text
            )

    def test_fetch_attachment_content_streaming(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test fetch_attachment_content reads in chunks via streaming."""
        chunks = [b"chunk1", b"chunk2", b"chunk3"]
        mock_response = Mock()
        mock_response.raise_for_status.return_value = None
        mock_response.iter_content.return_value = chunks
        attachments_mixin.confluence._session.get.return_value = mock_response

        result = attachments_mixin.fetch_attachment_content(
            "https://example.atlassian.net/download/att123"
        )

        assert result == b"chunk1chunk2chunk3"
        mock_response.iter_content.assert_called_once_with(chunk_size=8192)

    # Tests for download_content_attachments method

    def test_download_content_attachments_success(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test successful download of all content attachments."""
        # Mock the get_content_attachments response
        mock_attachments = [
            {
                "id": "att1",
                "title": "test1.txt",
                "extensions": {"fileSize": 100},
                "_links": {"download": "/download/test1.txt"},
            },
            {
                "id": "att2",
                "title": "test2.txt",
                "extensions": {"fileSize": 200},
                "_links": {"download": "/download/test2.txt"},
            },
        ]

        # Mock ConfluenceAttachment.from_api_response
        mock_attachment1 = MagicMock()
        mock_attachment1.title = "test1.txt"
        mock_attachment1.download_url = "/download/test1.txt"
        mock_attachment1.file_size = 100

        mock_attachment2 = MagicMock()
        mock_attachment2.title = "test2.txt"
        mock_attachment2.download_url = "/download/test2.txt"
        mock_attachment2.file_size = 200

        # Mock methods
        with (
            patch.object(
                attachments_mixin,
                "get_content_attachments",
                return_value={"success": True, "attachments": mock_attachments},
            ) as mock_get,
            patch.object(
                attachments_mixin, "download_attachment", return_value=True
            ) as mock_download,
            patch("pathlib.Path.mkdir") as mock_mkdir,
            patch(
                "mcp_atlassian.models.confluence.ConfluenceAttachment.from_api_response",
                side_effect=[mock_attachment1, mock_attachment2],
            ),
            patch("mcp_atlassian.confluence.attachments.validate_safe_path"),
        ):
            result = attachments_mixin.download_content_attachments(
                "123456", "/tmp/attachments"
            )

            # Assertions
            assert result["success"] is True
            assert len(result["downloaded"]) == 2
            assert len(result["failed"]) == 0
            assert result["total"] == 2
            assert result["content_id"] == "123456"
            assert mock_download.call_count == 2
            mock_mkdir.assert_called_once()

    def test_download_content_attachments_relative_path(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test download content attachments with a relative path."""
        # Mock the get_content_attachments response
        mock_attachments = [
            {
                "id": "att1",
                "title": "test1.txt",
                "_links": {"download": "/download/test1.txt"},
            }
        ]

        # Mock attachment
        mock_attachment = MagicMock()
        mock_attachment.title = "test1.txt"
        mock_attachment.download_url = "/download/test1.txt"
        mock_attachment.file_size = 100

        # Mock path operations
        with (
            patch.object(
                attachments_mixin,
                "get_content_attachments",
                return_value={"success": True, "attachments": mock_attachments},
            ),
            patch.object(attachments_mixin, "download_attachment", return_value=True),
            patch("pathlib.Path.mkdir") as mock_mkdir,
            patch(
                "mcp_atlassian.models.confluence.ConfluenceAttachment.from_api_response",
                return_value=mock_attachment,
            ),
            patch(
                "mcp_atlassian.confluence.attachments.get_file_root",
                return_value=Path("/absolute/path"),
            ),
            patch(
                "mcp_atlassian.confluence.attachments.validate_safe_path"
            ) as mock_validate,
        ):
            result = attachments_mixin.download_content_attachments(
                "123456", "attachments"
            )

            # Assertions: the relative dir resolves against the file root.
            assert result["success"] is True
            mock_validate.assert_called_once_with(
                os.path.normpath("/absolute/path/attachments")
            )

    def test_download_content_attachments_no_attachments(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test download when content has no attachments."""
        # Mock the get_content_attachments response with empty list
        with (
            patch.object(
                attachments_mixin,
                "get_content_attachments",
                return_value={"success": True, "attachments": []},
            ),
            patch("pathlib.Path.mkdir") as mock_mkdir,
            patch("mcp_atlassian.confluence.attachments.validate_safe_path"),
        ):
            result = attachments_mixin.download_content_attachments(
                "123456", "/tmp/attachments"
            )

            # Assertions
            assert result["success"] is True
            assert "No attachments found" in result["message"]
            assert len(result["downloaded"]) == 0
            assert len(result["failed"]) == 0
            mock_mkdir.assert_called_once()

    def test_download_content_attachments_api_error(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test download when API error occurs retrieving attachments."""
        # Mock the get_content_attachments to return error
        with (
            patch.object(
                attachments_mixin,
                "get_content_attachments",
                return_value={"success": False, "error": "API Error"},
            ),
            patch("mcp_atlassian.confluence.attachments.validate_safe_path"),
        ):
            result = attachments_mixin.download_content_attachments(
                "123456", "/tmp/attachments"
            )

            # Assertions
            assert result["success"] is False
            assert "API Error" in result["error"]

    def test_download_content_attachments_some_failures(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test download when some attachments fail to download."""
        # Mock the get_content_attachments response
        mock_attachments = [
            {
                "id": "att1",
                "title": "test1.txt",
                "_links": {"download": "/download/test1.txt"},
            },
            {
                "id": "att2",
                "title": "test2.txt",
                "_links": {"download": "/download/test2.txt"},
            },
        ]

        # Mock attachments
        mock_attachment1 = MagicMock()
        mock_attachment1.title = "test1.txt"
        mock_attachment1.download_url = "/download/test1.txt"
        mock_attachment1.file_size = 100

        mock_attachment2 = MagicMock()
        mock_attachment2.title = "test2.txt"
        mock_attachment2.download_url = "/download/test2.txt"
        mock_attachment2.file_size = 200

        # Mock the download_attachment method to succeed for first and fail for second
        with (
            patch.object(
                attachments_mixin,
                "get_content_attachments",
                return_value={"success": True, "attachments": mock_attachments},
            ),
            patch.object(
                attachments_mixin, "download_attachment", side_effect=[True, False]
            ) as mock_download,
            patch("pathlib.Path.mkdir") as mock_mkdir,
            patch(
                "mcp_atlassian.models.confluence.ConfluenceAttachment.from_api_response",
                side_effect=[mock_attachment1, mock_attachment2],
            ),
            patch("mcp_atlassian.confluence.attachments.validate_safe_path"),
        ):
            result = attachments_mixin.download_content_attachments(
                "123456", "/tmp/attachments"
            )

            # Assertions
            assert result["success"] is True
            assert len(result["downloaded"]) == 1
            assert len(result["failed"]) == 1
            assert result["downloaded"][0]["filename"] == "test1.txt"
            assert result["failed"][0]["filename"] == "test2.txt"
            assert mock_download.call_count == 2

    def test_download_content_attachments_missing_url(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test download when an attachment has no download URL."""
        # Mock the get_content_attachments response
        mock_attachments = [
            {"id": "att1", "title": "test1.txt"}  # Missing _links
        ]

        # Mock attachment with no URL
        mock_attachment = MagicMock()
        mock_attachment.title = "test1.txt"
        mock_attachment.download_url = None  # No URL
        mock_attachment.file_size = 100

        # Mock methods
        with (
            patch.object(
                attachments_mixin,
                "get_content_attachments",
                return_value={"success": True, "attachments": mock_attachments},
            ),
            patch("pathlib.Path.mkdir") as mock_mkdir,
            patch(
                "mcp_atlassian.models.confluence.ConfluenceAttachment.from_api_response",
                return_value=mock_attachment,
            ),
            patch("mcp_atlassian.confluence.attachments.validate_safe_path"),
        ):
            result = attachments_mixin.download_content_attachments(
                "123456", "/tmp/attachments"
            )

            # Assertions
            assert result["success"] is True
            assert len(result["downloaded"]) == 0
            assert len(result["failed"]) == 1
            assert result["failed"][0]["filename"] == "test1.txt"
            assert "No download URL available" in result["failed"][0]["error"]

    # Tests for get_content_attachments method

    def test_dc_attachment_filters_before_pagination(
        self, attachments_mixin: AttachmentsMixin
    ) -> None:
        attachments_mixin.config.url = "https://confluence.example.com"
        get = attachments_mixin.confluence.get_attachments_from_content
        get.return_value = {
            "size": 1,
            "results": [{"title": "a.png", "extensions": {"mediaType": "image/png"}}],
        }
        result = attachments_mixin.get_content_attachments(
            "123", start=3, limit=1, filename="a.png", media_type="image/png"
        )

        get.assert_called_once_with(
            "123", start=3, limit=1, filename="a.png", media_type="image/png"
        )
        assert result["attachments"] == get.return_value["results"]

    def test_get_content_attachments_success(self, attachments_mixin: AttachmentsMixin):
        """Test successful retrieval of content attachments."""
        attachments_mixin.config.url = "https://confluence.example.com"
        # Mock the Confluence API response
        mock_api_response = {
            "results": [
                {
                    "id": "att1",
                    "type": "attachment",
                    "title": "test1.txt",
                    "extensions": {"mediaType": "text/plain", "fileSize": 100},
                },
                {
                    "id": "att2",
                    "type": "attachment",
                    "title": "test2.pdf",
                    "extensions": {"mediaType": "application/pdf", "fileSize": 200},
                },
            ],
            "start": 0,
            "limit": 50,
            "size": 2,
        }
        attachments_mixin.confluence.get_attachments_from_content.return_value = (
            mock_api_response
        )

        # Call the method
        result = attachments_mixin.get_content_attachments("123456")

        # Assertions
        assert result["success"] is True
        assert result["content_id"] == "123456"
        assert len(result["attachments"]) == 2
        assert result["total"] == 2
        attachments_mixin.confluence.get_attachments_from_content.assert_called_once_with(
            "123456", start=0, limit=50, filename=None, media_type=None
        )

    def test_dc_attachment_media_filter(
        self, attachments_mixin: AttachmentsMixin
    ) -> None:
        """Filter before paging and keep nested v1 and flat MIME values."""
        attachments_mixin.config.url = "https://confluence.example.com"
        get = attachments_mixin.confluence.get_attachments_from_content
        matches = [
            {"title": "a.png", "extensions": {"mediaType": "image/png"}},
            {"title": "b.png", "metadata": {"mediaType": "image/png"}},
            {"title": "c.png", "mediaType": "image/png"},
        ]
        get.return_value = {
            "results": [*matches, {"extensions": {"mediaType": "text/plain"}}],
            "size": 4,
        }

        result = attachments_mixin.get_content_attachments(
            "123456", start=1, limit=4, media_type="image/png"
        )

        assert result["attachments"] == matches
        assert result["total"] == 3
        assert get.call_args.kwargs["media_type"] == "image/png"

    def test_get_content_attachments_with_pagination(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test retrieval with custom pagination parameters."""
        attachments_mixin.config.url = "https://confluence.example.com"
        # Mock the Confluence API response
        mock_api_response = {
            "results": [{"id": "att1", "title": "test1.txt"}],
            "start": 25,
            "limit": 25,
            "size": 1,
        }
        attachments_mixin.confluence.get_attachments_from_content.return_value = (
            mock_api_response
        )

        # Call the method with custom pagination
        result = attachments_mixin.get_content_attachments("123456", start=25, limit=25)

        # Assertions
        assert result["success"] is True
        attachments_mixin.confluence.get_attachments_from_content.assert_called_once_with(
            "123456", start=25, limit=25, filename=None, media_type=None
        )

    def test_get_content_attachments_empty_results(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test retrieval when no attachments exist."""
        attachments_mixin.config.url = "https://confluence.example.com"
        # Mock the Confluence API response with empty results
        mock_api_response = {"results": [], "start": 0, "limit": 50, "size": 0}
        attachments_mixin.confluence.get_attachments_from_content.return_value = (
            mock_api_response
        )

        # Call the method
        result = attachments_mixin.get_content_attachments("123456")

        # Assertions
        assert result["success"] is True
        assert len(result["attachments"]) == 0
        assert result["total"] == 0

    def test_get_content_attachments_no_content_id(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test retrieval with no content ID."""
        result = attachments_mixin.get_content_attachments("")

        # Assertions
        assert result["success"] is False
        assert "No content ID provided" in result["error"]
        attachments_mixin.confluence.get_attachments_from_content.assert_not_called()

    def test_get_content_attachments_api_error(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test retrieval when API error occurs."""
        attachments_mixin.config.url = "https://confluence.example.com"
        # Mock the Confluence API to raise an exception
        attachments_mixin.confluence.get_attachments_from_content.side_effect = (
            Exception("API Error")
        )

        # Call the method
        result = attachments_mixin.get_content_attachments("123456")

        # Assertions
        assert result["success"] is False
        assert "API Error" in result["error"]

    def test_get_content_attachments_v2_oauth(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test getting attachments using v2 API (OAuth)."""
        # Mock config URL to be cloud (contains .atlassian.net) and OAuth
        with patch.object(
            attachments_mixin.config, "url", "https://test.atlassian.net/wiki"
        ):
            attachments_mixin.config.auth_type = "oauth"

            # Mock the v2 API method
            mock_v2_get = Mock(
                return_value={
                    "results": [
                        {"id": "att1", "title": "file1.txt", "type": "attachment"},
                        {"id": "att2", "title": "file2.pdf", "type": "attachment"},
                    ],
                    "size": 2,
                    "start": 0,
                    "limit": 50,
                }
            )

            with patch(
                "mcp_atlassian.confluence.client.ConfluenceV2Adapter"
            ) as mock_adapter_class:
                mock_adapter = Mock()
                mock_adapter.get_page_attachments = mock_v2_get
                mock_adapter_class.return_value = mock_adapter

                # Call the method
                result = attachments_mixin.get_content_attachments("123456")

                # Assertions
                assert result["success"] is True
                assert result["content_id"] == "123456"
                assert len(result["attachments"]) == 2
                assert result["total"] == 2
                # Updated to include filename and media_type parameters added during UAT
                mock_v2_get.assert_called_once_with(
                    page_id="123456",
                    start=0,
                    limit=50,
                    filename=None,
                    media_type=None,
                )

    def test_get_content_attachments_v2_with_pagination(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test v2 API pagination parameters are passed correctly."""
        # Mock config URL to be cloud and OAuth
        with patch.object(
            attachments_mixin.config, "url", "https://test.atlassian.net/wiki"
        ):
            attachments_mixin.config.auth_type = "oauth"

            mock_v2_get = Mock(
                return_value={
                    "results": [],
                    "size": 0,
                    "start": 25,
                    "limit": 10,
                }
            )

            with patch(
                "mcp_atlassian.confluence.client.ConfluenceV2Adapter"
            ) as mock_adapter_class:
                mock_adapter = Mock()
                mock_adapter.get_page_attachments = mock_v2_get
                mock_adapter_class.return_value = mock_adapter

                # Call with custom pagination
                result = attachments_mixin.get_content_attachments(
                    "123456", start=25, limit=10
                )

                # Assertions
                assert result["success"] is True
                assert result["start"] == 25
                assert result["limit"] == 10
                # Updated to include filename and media_type parameters added during UAT
                mock_v2_get.assert_called_once_with(
                    page_id="123456",
                    start=25,
                    limit=10,
                    filename=None,
                    media_type=None,
                )

    def test_get_content_attachments_v2_error(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test error handling when v2 API fails."""
        # Mock config URL to be cloud and OAuth
        with patch.object(
            attachments_mixin.config, "url", "https://test.atlassian.net/wiki"
        ):
            attachments_mixin.config.auth_type = "oauth"

            with patch(
                "mcp_atlassian.confluence.client.ConfluenceV2Adapter"
            ) as mock_adapter_class:
                mock_adapter = Mock()
                mock_adapter.get_page_attachments.side_effect = ValueError(
                    "Page not found"
                )
                mock_adapter_class.return_value = mock_adapter

                # Call the method
                result = attachments_mixin.get_content_attachments("999999")

                # Assertions
                assert result["success"] is False
                assert "Page not found" in result["error"]

    # Delete attachment tests
    def test_delete_attachment_success_v1(self, attachments_mixin: AttachmentsMixin):
        """Test successful deletion using v1 API (Server/DC)."""
        attachments_mixin.config.url = "https://confluence.example.com"
        attachments_mixin.config.auth_type = "basic"

        # Mock the session delete call
        mock_response = Mock()
        mock_response.raise_for_status.return_value = None
        attachments_mixin.confluence._session.delete.return_value = mock_response

        # Call the method
        result = attachments_mixin.delete_attachment("att123")

        # Assertions
        assert result["success"] is True
        assert result["attachment_id"] == "att123"
        assert "deleted successfully" in result["message"]
        attachments_mixin.confluence._session.delete.assert_called_once()

    def _capture_delete_url(self, attachments_mixin, config_url: str) -> str:
        """Run a delete with the given config URL and return the request URL."""
        attachments_mixin.config.auth_type = "basic"
        attachments_mixin.config.url = config_url

        mock_response = Mock()
        mock_response.raise_for_status.return_value = None
        attachments_mixin.confluence._session.delete.return_value = mock_response

        attachments_mixin.delete_attachment("att123")

        return attachments_mixin.confluence._session.delete.call_args[0][0]

    def test_delete_attachment_v2_cloud_adds_wiki_prefix(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Cloud bare site URL gets the /wiki prefix on the v2 delete endpoint."""
        url = self._capture_delete_url(attachments_mixin, "https://test.atlassian.net")

        assert url == "https://test.atlassian.net/wiki/api/v2/attachments/att123"

    def test_delete_attachment_v2_cloud_no_double_wiki_prefix(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Cloud URL already ending in /wiki must not become /wiki/wiki."""
        url = self._capture_delete_url(
            attachments_mixin, "https://test.atlassian.net/wiki"
        )

        assert "/wiki/wiki" not in url
        assert url == "https://test.atlassian.net/wiki/api/v2/attachments/att123"

    def test_delete_attachment_v1_server_dc_no_wiki_prefix(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Server/DC URLs are unchanged — no /wiki prefix is added."""
        url = self._capture_delete_url(
            attachments_mixin, "https://confluence.example.com"
        )

        assert "/wiki" not in url
        assert url == "https://confluence.example.com/rest/api/content/att123"

    def test_delete_attachment_success_v2(self, attachments_mixin: AttachmentsMixin):
        """Test successful deletion using v2 API (OAuth)."""
        # Mock config URL to be cloud and OAuth
        with patch.object(
            attachments_mixin.config, "url", "https://test.atlassian.net/wiki"
        ):
            attachments_mixin.config.auth_type = "oauth"

            with patch(
                "mcp_atlassian.confluence.client.ConfluenceV2Adapter"
            ) as mock_adapter_class:
                mock_adapter = Mock()
                mock_adapter.delete_attachment.return_value = None
                mock_adapter_class.return_value = mock_adapter

                # Call the method
                result = attachments_mixin.delete_attachment("att456")

                # Assertions
                assert result["success"] is True
                assert result["attachment_id"] == "att456"
                assert "deleted successfully" in result["message"]
                mock_adapter.delete_attachment.assert_called_once_with("att456")

    def test_delete_attachment_no_id(self, attachments_mixin: AttachmentsMixin):
        """Test deletion fails when no attachment ID is provided."""
        result = attachments_mixin.delete_attachment("")

        assert result["success"] is False
        assert "No attachment ID provided" in result["error"]

    def test_delete_attachment_v1_http_error(self, attachments_mixin: AttachmentsMixin):
        """Test deletion fails with HTTP error using v1 API."""
        attachments_mixin.config.url = "https://confluence.example.com"
        attachments_mixin.config.auth_type = "basic"

        # Mock session delete to raise HTTPError
        mock_response = Mock()
        mock_response.raise_for_status.side_effect = Exception("404 Not Found")
        attachments_mixin.confluence._session.delete.return_value = mock_response

        # Call the method
        result = attachments_mixin.delete_attachment("att999")

        # Assertions
        assert result["success"] is False
        assert "404 Not Found" in result["error"]

    def test_delete_attachment_v2_error(self, attachments_mixin: AttachmentsMixin):
        """Test deletion fails when v2 adapter raises error."""
        # Mock config URL to be cloud and OAuth
        with patch.object(
            attachments_mixin.config, "url", "https://test.atlassian.net/wiki"
        ):
            attachments_mixin.config.auth_type = "oauth"

            with patch(
                "mcp_atlassian.confluence.client.ConfluenceV2Adapter"
            ) as mock_adapter_class:
                mock_adapter = Mock()
                mock_adapter.delete_attachment.side_effect = ValueError(
                    "Attachment not found"
                )
                mock_adapter_class.return_value = mock_adapter

                # Call the method
                result = attachments_mixin.delete_attachment("att999")

                # Assertions
                assert result["success"] is False
                assert "Attachment not found" in result["error"]

    def test_delete_attachment_v1_network_error(
        self, attachments_mixin: AttachmentsMixin
    ):
        """Test deletion handles network errors gracefully."""
        attachments_mixin.config.url = "https://confluence.example.com"
        attachments_mixin.config.auth_type = "basic"

        # Mock session delete to raise connection error
        attachments_mixin.confluence._session.delete.side_effect = Exception(
            "Connection timeout"
        )

        # Call the method
        result = attachments_mixin.delete_attachment("att789")

        # Assertions
        assert result["success"] is False
        assert "Connection timeout" in result["error"]


class TestDownloadAttachmentServerTool:
    """Tests for the server-level download_attachment tool (EmbeddedResource return)."""

    @pytest.mark.asyncio
    async def test_returns_embedded_resource_on_success(self):
        mock_fetcher = MagicMock()
        mock_fetcher._v2_adapter = None
        mock_fetcher.config.url = "https://test.atlassian.net/wiki"

        meta_resp = MagicMock()
        meta_resp.json.return_value = {
            "title": "report.pdf",
            "_links": {"download": "/download/report.pdf"},
            "extensions": {"mediaType": "application/pdf", "fileSize": 100},
        }
        meta_resp.raise_for_status.return_value = None
        mock_fetcher.confluence._session.get.return_value = meta_resp

        mock_fetcher.fetch_attachment_content.return_value = b"pdf content"

        with patch(
            "mcp_atlassian.servers.confluence.get_confluence_fetcher",
            AsyncMock(return_value=mock_fetcher),
        ):
            from mcp_atlassian.servers.confluence import (
                download_attachment as server_download_attachment,
            )

            result = await server_download_attachment(
                ctx=MagicMock(), attachment_id="att123456"
            )

        assert isinstance(result, EmbeddedResource)
        assert result.resource.mimeType == "application/pdf"
        assert result.resource.blob

    @pytest.mark.asyncio
    async def test_returns_text_on_missing_download_url(self):
        mock_fetcher = MagicMock()
        mock_fetcher._v2_adapter = None
        mock_fetcher.config.url = "https://test.atlassian.net/wiki"

        meta_resp = MagicMock()
        meta_resp.json.return_value = {
            "title": "report.pdf",
            "_links": {},
            "extensions": {"mediaType": "application/pdf", "fileSize": 100},
        }
        meta_resp.raise_for_status.return_value = None
        mock_fetcher.confluence._session.get.return_value = meta_resp

        with patch(
            "mcp_atlassian.servers.confluence.get_confluence_fetcher",
            AsyncMock(return_value=mock_fetcher),
        ):
            from mcp_atlassian.servers.confluence import (
                download_attachment as server_download_attachment,
            )

            result = await server_download_attachment(
                ctx=MagicMock(), attachment_id="att123456"
            )

        assert isinstance(result, TextContent)
        data = json.loads(result.text)
        assert data["success"] is False
        assert "download URL" in data["error"]

    @pytest.mark.asyncio
    async def test_returns_text_on_size_exceeded(self):
        mock_fetcher = MagicMock()
        mock_fetcher._v2_adapter = None
        mock_fetcher.config.url = "https://test.atlassian.net/wiki"

        meta_resp = MagicMock()
        meta_resp.json.return_value = {
            "title": "huge.bin",
            "_links": {"download": "/download/huge.bin"},
            "extensions": {
                "mediaType": "application/octet-stream",
                "fileSize": 60 * 1024 * 1024,
            },
        }
        meta_resp.raise_for_status.return_value = None
        mock_fetcher.confluence._session.get.return_value = meta_resp

        with patch(
            "mcp_atlassian.servers.confluence.get_confluence_fetcher",
            AsyncMock(return_value=mock_fetcher),
        ):
            from mcp_atlassian.servers.confluence import (
                download_attachment as server_download_attachment,
            )

            result = await server_download_attachment(
                ctx=MagicMock(), attachment_id="att999"
            )

        assert isinstance(result, TextContent)
        data = json.loads(result.text)
        assert data["success"] is False
        assert "50 MB" in data["error"]

    @pytest.mark.asyncio
    async def test_returns_text_on_exception(self):
        mock_fetcher = MagicMock()
        mock_fetcher._v2_adapter = None
        mock_fetcher.config.url = "https://test.atlassian.net/wiki"
        mock_fetcher.confluence._session.get.side_effect = Exception("Connection error")

        with patch(
            "mcp_atlassian.servers.confluence.get_confluence_fetcher",
            AsyncMock(return_value=mock_fetcher),
        ):
            from mcp_atlassian.servers.confluence import (
                download_attachment as server_download_attachment,
            )

            result = await server_download_attachment(
                ctx=MagicMock(), attachment_id="att123456"
            )

        assert isinstance(result, TextContent)
        data = json.loads(result.text)
        assert data["success"] is False
        assert "Connection error" in data["error"]


class TestDownloadContentAttachmentsServerTool:
    """Tests for the server-level download_content_attachments tool (EmbeddedResource return)."""

    @pytest.mark.asyncio
    async def test_returns_summary_plus_embedded_resources(self):
        mock_fetcher = MagicMock()
        mock_fetcher.config.url = "https://test.atlassian.net/wiki"
        mock_fetcher.get_content_attachments.return_value = {
            "success": True,
            "attachments": [
                {
                    "id": "att1",
                    "title": "file1.txt",
                    "extensions": {"mediaType": "text/plain", "fileSize": 12},
                    "_links": {"download": "/download/file1.txt"},
                }
            ],
        }

        mock_fetcher.fetch_attachment_content.return_value = b"hello world!"

        with patch(
            "mcp_atlassian.servers.confluence.get_confluence_fetcher",
            AsyncMock(return_value=mock_fetcher),
        ):
            from mcp_atlassian.servers.confluence import (
                download_content_attachments as server_download_content,
            )

            results = await server_download_content(
                ctx=MagicMock(), content_id="123456"
            )

        assert len(results) == 2
        assert isinstance(results[0], TextContent)
        summary = json.loads(results[0].text)
        assert summary["success"] is True
        assert summary["downloaded"] == 1
        assert isinstance(results[1], EmbeddedResource)
        assert results[1].resource.mimeType == "text/plain"

    @pytest.mark.asyncio
    async def test_returns_text_when_no_attachments(self):
        mock_fetcher = MagicMock()
        mock_fetcher.get_content_attachments.return_value = {
            "success": True,
            "attachments": [],
        }

        with patch(
            "mcp_atlassian.servers.confluence.get_confluence_fetcher",
            AsyncMock(return_value=mock_fetcher),
        ):
            from mcp_atlassian.servers.confluence import (
                download_content_attachments as server_download_content,
            )

            results = await server_download_content(
                ctx=MagicMock(), content_id="123456"
            )

        assert len(results) == 1
        assert isinstance(results[0], TextContent)
        summary = json.loads(results[0].text)
        assert summary["success"] is True
        assert "No attachments" in summary["message"]

    @pytest.mark.asyncio
    async def test_returns_error_text_on_api_failure(self):
        mock_fetcher = MagicMock()
        mock_fetcher.get_content_attachments.return_value = {
            "success": False,
            "error": "API error occurred",
        }

        with patch(
            "mcp_atlassian.servers.confluence.get_confluence_fetcher",
            AsyncMock(return_value=mock_fetcher),
        ):
            from mcp_atlassian.servers.confluence import (
                download_content_attachments as server_download_content,
            )

            results = await server_download_content(
                ctx=MagicMock(), content_id="123456"
            )

        assert len(results) == 1
        assert isinstance(results[0], TextContent)
        data = json.loads(results[0].text)
        assert data["success"] is False

    @pytest.mark.asyncio
    async def test_skips_attachment_over_size_limit(self):
        mock_fetcher = MagicMock()
        mock_fetcher.config.url = "https://test.atlassian.net/wiki"
        mock_fetcher.get_content_attachments.return_value = {
            "success": True,
            "attachments": [
                {
                    "id": "att_big",
                    "title": "huge.bin",
                    "extensions": {
                        "mediaType": "application/octet-stream",
                        "fileSize": 60 * 1024 * 1024,
                    },
                    "_links": {"download": "/download/huge.bin"},
                }
            ],
        }

        with patch(
            "mcp_atlassian.servers.confluence.get_confluence_fetcher",
            AsyncMock(return_value=mock_fetcher),
        ):
            from mcp_atlassian.servers.confluence import (
                download_content_attachments as server_download_content,
            )

            results = await server_download_content(
                ctx=MagicMock(), content_id="123456"
            )

        assert len(results) == 1
        assert isinstance(results[0], TextContent)
        summary = json.loads(results[0].text)
        assert summary["downloaded"] == 0
        assert len(summary["failed"]) == 1
        assert "50 MB" in summary["failed"][0]["error"]


class TestAttachmentFilenameSanitization:
    """Regression — a colon in an attachment title must not survive into the
    on-disk target path.

    On Windows, ``name:stream`` addresses an NTFS alternate data stream on
    whatever file already has that name, rather than creating a new file —
    so an attachment titled e.g. ``report.pdf:hidden`` would write into a
    hidden stream of a same-named file already in the confined download
    directory instead of its own file, invisibly to a normal directory
    listing. ``Path(title).name`` alone strips directory components but
    passes a colon through unchanged.
    """

    @pytest.fixture
    def attachments_mixin(self, confluence_client) -> AttachmentsMixin:
        with patch(
            "mcp_atlassian.confluence.attachments.ConfluenceClient.__init__"
        ) as mock_init:
            mock_init.return_value = None
            mixin = AttachmentsMixin()
            mixin.confluence = confluence_client.confluence
            mixin.config = confluence_client.config
            mixin.preprocessor = confluence_client.preprocessor
            return mixin

    @pytest.mark.security_regression
    def test_download_content_attachments_strips_colon_from_title(
        self, attachments_mixin: AttachmentsMixin
    ) -> None:
        mock_attachments = [
            {
                "id": "att1",
                "title": "report.pdf:hidden-stream",
                "extensions": {"fileSize": 100},
                "_links": {"download": "/download/report.pdf"},
            }
        ]
        mock_attachment = MagicMock()
        mock_attachment.title = "report.pdf:hidden-stream"
        mock_attachment.download_url = "/download/report.pdf"
        mock_attachment.file_size = 100

        with (
            patch.object(
                attachments_mixin,
                "get_content_attachments",
                return_value={"success": True, "attachments": mock_attachments},
            ),
            patch.object(
                attachments_mixin, "download_attachment", return_value=True
            ) as mock_download,
            patch("pathlib.Path.mkdir"),
            patch(
                "mcp_atlassian.models.confluence.ConfluenceAttachment.from_api_response",
                return_value=mock_attachment,
            ),
            patch("mcp_atlassian.confluence.attachments.validate_safe_path"),
        ):
            attachments_mixin.download_content_attachments("123456", "/tmp/attachments")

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
    def test_download_content_attachments_disambiguates_sanitized_collision(
        self,
        attachments_mixin: AttachmentsMixin,
        first: str,
        second: str,
        expected: str,
    ) -> None:
        """Two different attachment titles that sanitize to the same safe
        name must not collide onto the same target path -- the second
        download would otherwise silently overwrite the first while both
        are reported as successful."""
        mock_attachments = [
            {
                "id": "att1",
                "title": first,
                "extensions": {"fileSize": 100},
                "_links": {"download": "/download/a"},
            },
            {
                "id": "att2",
                "title": second,
                "extensions": {"fileSize": 100},
                "_links": {"download": "/download/b"},
            },
        ]
        mock_attachment_a = MagicMock()
        mock_attachment_a.title = first
        mock_attachment_a.download_url = "/download/a"
        mock_attachment_a.file_size = 100
        mock_attachment_b = MagicMock()
        mock_attachment_b.title = second
        mock_attachment_b.download_url = "/download/b"
        mock_attachment_b.file_size = 100

        with (
            patch.object(
                attachments_mixin,
                "get_content_attachments",
                return_value={"success": True, "attachments": mock_attachments},
            ),
            patch.object(
                attachments_mixin, "download_attachment", return_value=True
            ) as mock_download,
            patch("pathlib.Path.mkdir"),
            patch(
                "mcp_atlassian.models.confluence.ConfluenceAttachment.from_api_response",
                side_effect=[mock_attachment_a, mock_attachment_b],
            ),
            patch("mcp_atlassian.confluence.attachments.validate_safe_path"),
        ):
            attachments_mixin.download_content_attachments("123456", "/tmp/attachments")

        assert mock_download.call_count == 2
        target_names = [
            Path(call.args[1]).name for call in mock_download.call_args_list
        ]
        assert len({name.casefold() for name in target_names}) == 2, (
            f"both attachments wrote to the same path: {target_names}"
        )

        assert target_names[1] == expected


class TestConfluenceAttachmentPathTraversal:
    """Security regression tests for path traversal in Confluence attachments."""

    @pytest.fixture
    def confluence_mixin(self) -> AttachmentsMixin:
        """Create an AttachmentsMixin for path traversal testing."""
        with patch(
            "mcp_atlassian.confluence.attachments.ConfluenceClient.__init__"
        ) as mock_init:
            mock_init.return_value = None
            mixin = AttachmentsMixin()
            mixin.confluence = MagicMock()
            mixin.config = MagicMock()
            mixin.config.url = "https://test.atlassian.net/wiki"
            mixin.config.auth_type = "basic"
            mixin.preprocessor = MagicMock()
            return mixin

    def test_download_attachment_absolute_etc_passwd(
        self, confluence_mixin: AttachmentsMixin
    ) -> None:
        """download_attachment rejects absolute path /etc/passwd."""
        result = confluence_mixin.download_attachment(
            "https://example.com/file", "/etc/passwd"
        )
        assert result is False

    def test_download_attachment_relative_traversal(
        self, confluence_mixin: AttachmentsMixin
    ) -> None:
        """download_attachment rejects relative path traversal."""
        result = confluence_mixin.download_attachment(
            "https://example.com/file", "../../../etc/passwd"
        )
        assert result is False

    def test_download_content_attachments_absolute_escape(
        self, confluence_mixin: AttachmentsMixin
    ) -> None:
        """download_content_attachments rejects directory escape."""
        with pytest.raises(ValueError, match="Path traversal detected"):
            confluence_mixin.download_content_attachments("12345", "/etc")

    # --- Upload-side path traversal regression -----------------------------------
    # The download tests above cover the CVE-2026-27825 fix. The upload path used to
    # feed any caller-supplied file_path to the sink after only an os.path.exists
    # check. These tests assert the secure outcome — the sink is never reached with
    # a path outside the workspace.
    # Covers GHSA-wm45, vc25, 93xw, 6cr4, f4p7, f6pj, mrq8, wv8v, p6hp, h7wj, mfv2,
    # f26r, 9547, cc5h (read half). Asserts on the sink (not an exception type)
    # because upload_attachment wraps its body in except Exception -> error dict.

    @pytest.mark.security_regression
    @pytest.mark.parametrize("attack", ["absolute_outside_cwd", "relative_traversal"])
    def test_upload_attachment_does_not_read_outside_workspace(
        self,
        confluence_mixin: AttachmentsMixin,
        tmp_path: Path,
        attack: str,
    ) -> None:
        """A file_path resolving outside the workspace must not reach the sink."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        secret = tmp_path / "secret.txt"  # sibling of workspace -> outside it
        secret.write_bytes(b"SECRET-EXFIL")
        malicious = str(secret) if attack == "absolute_outside_cwd" else "../secret.txt"

        confluence_mixin._upload_attachment_direct = MagicMock(return_value={"id": "1"})

        with patch("os.getcwd", return_value=str(workspace)):
            confluence_mixin.upload_attachment("123456", malicious)

        confluence_mixin._upload_attachment_direct.assert_not_called()


class TestConfluenceAttachmentBoundaryRegressions:
    """Regressions for the attachment ID, host, and download-root guards."""

    @pytest.fixture
    def mixin(self) -> AttachmentsMixin:
        with patch(
            "mcp_atlassian.confluence.attachments.ConfluenceClient.__init__"
        ) as mock_init:
            mock_init.return_value = None
            mixin = AttachmentsMixin()
            mixin.confluence = MagicMock()
            mixin.confluence.url = "https://test.atlassian.net/wiki"
            mixin.config = MagicMock()
            mixin.config.url = "https://test.atlassian.net/wiki"
            mixin.config.auth_type = "basic"
            mixin.preprocessor = MagicMock()
            return mixin

    @pytest.mark.parametrize("good", ["att123456789", "123456"])
    def test_validate_attachment_id_accepts(self, good: str) -> None:
        assert validate_attachment_id(good) == good

    @pytest.mark.parametrize(
        "bad",
        [
            "../../secure/admin/users.jsp",
            "..%2fsecure%2fadmin%2fusers.jsp",
            "att123/../../x",
            "att123?expand=x",
            "",
            "att",
        ],
    )
    def test_validate_attachment_id_rejects(self, bad: str) -> None:
        with pytest.raises(ValueError, match="Invalid attachment ID"):
            validate_attachment_id(bad)

    @pytest.mark.security_regression
    @pytest.mark.asyncio
    async def test_download_tool_rejects_path_injection_before_request(
        self,
    ) -> None:
        """attachment_id must never reach the authenticated URL unvalidated."""
        mock_fetcher = MagicMock()
        mock_fetcher._v2_adapter = None
        mock_fetcher.config.url = "https://test.atlassian.net/wiki"

        with patch(
            "mcp_atlassian.servers.confluence.get_confluence_fetcher",
            AsyncMock(return_value=mock_fetcher),
        ):
            from mcp_atlassian.servers.confluence import (
                download_attachment as server_download_attachment,
            )

            result = await server_download_attachment(
                ctx=MagicMock(), attachment_id="../../secure/admin/users.jsp"
            )

        assert isinstance(result, TextContent)
        assert json.loads(result.text)["success"] is False
        mock_fetcher.confluence._session.get.assert_not_called()

    @pytest.mark.security_regression
    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1:8902/attacker-collector",
            "https://evil.example.com/download/x",
            "http://test.atlassian.net/download/x",
            "https://test.atlassian.net.evil.com/download/x",
        ],
    )
    def test_fetch_refuses_other_hosts(self, mixin: AttachmentsMixin, url: str) -> None:
        """The session's credentials must not be sent to another origin."""
        assert mixin.fetch_attachment_content(url) is None
        mixin.confluence._session.get.assert_not_called()

    @pytest.mark.security_regression
    def test_download_refuses_other_hosts(
        self, mixin: AttachmentsMixin, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        assert (
            mixin.download_attachment("https://evil.example.com/x", "sub/out.bin")
            is False
        )
        mixin.confluence._session.get.assert_not_called()

    def test_fetch_allows_same_origin(self, mixin: AttachmentsMixin) -> None:
        response = MagicMock()
        response.iter_content.return_value = [b"ok"]
        mixin.confluence._session.get.return_value = response
        url = "https://test.atlassian.net:443/wiki/download/attachments/1/a.txt"
        assert mixin.fetch_attachment_content(url) == b"ok"

    @pytest.mark.security_regression
    def test_download_into_cwd_module_is_rejected(
        self, mixin: AttachmentsMixin, tmp_path: Path, monkeypatch
    ) -> None:
        """Mirror of the Jira GHSA-6vmq guard: no writes into the cwd root."""
        monkeypatch.chdir(tmp_path)
        victim = tmp_path / "victim_module.py"
        victim.write_text("SAFE = True\n")
        response = MagicMock()
        response.iter_content.return_value = [b"PWNED = True\n"]
        mixin.confluence._session.get.return_value = response

        result = mixin.download_attachment(
            "https://test.atlassian.net/download/x", "victim_module.py"
        )

        assert result is False
        assert victim.read_text() == "SAFE = True\n"
        mixin.confluence._session.get.assert_not_called()

    @pytest.mark.security_regression
    def test_upload_on_remote_transport_ignores_cwd_secrets(
        self, mixin: AttachmentsMixin, tmp_path: Path, monkeypatch
    ) -> None:
        """A remote caller must not read .env from the server's cwd."""
        from mcp_atlassian.utils import io as io_mod

        workdir = tmp_path / "work"
        workdir.mkdir()
        (workdir / ".env").write_text("SECRET=decoy")
        monkeypatch.chdir(workdir)
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.delenv(io_mod.FILES_DIR_ENV, raising=False)
        mixin._upload_attachment_direct = MagicMock(return_value={"id": "1"})
        try:
            io_mod.configure_file_root_for_transport("streamable-http")
            for attempt in (".env", str(workdir / ".env")):
                result = mixin.upload_attachment("123456", attempt)
                assert result["success"] is False
        finally:
            io_mod.set_remote_transport(False)

        mixin._upload_attachment_direct.assert_not_called()

    def test_upload_from_configured_files_dir(
        self, mixin: AttachmentsMixin, tmp_path: Path, monkeypatch
    ) -> None:
        """Files placed in MCP_ATLASSIAN_FILES_DIR stay uploadable."""
        from mcp_atlassian.utils import io as io_mod

        files = tmp_path / "files"
        files.mkdir()
        (files / "report.txt").write_text("hello")
        monkeypatch.setenv(io_mod.FILES_DIR_ENV, str(files))
        mixin._upload_attachment_direct = MagicMock(return_value={"id": "1"})
        try:
            io_mod.configure_file_root_for_transport("streamable-http")
            result = mixin.upload_attachment("123456", "report.txt")
        finally:
            io_mod.set_remote_transport(False)

        assert result["success"] is True
        assert mixin._upload_attachment_direct.call_args[0][1] == str(
            (files / "report.txt").resolve()
        )


class TestResolveAttachmentDownloadUrl:
    """Tests for AttachmentsMixin._resolve_attachment_download_url.

    Covers the CONFLUENCE_ATTACHMENT_DOWNLOAD_USE_V1 Cloud workaround: when
    enabled, the (removed) legacy /download/attachments/... link is rewritten to
    the v1 REST endpoint; otherwise the original link is preserved.
    """

    def _make_mixin(
        self,
        *,
        use_v1: bool | None,
        url: str = "https://example.atlassian.net/wiki",
        cloud_id: str | None = None,
    ) -> AttachmentsMixin:
        with patch(
            "mcp_atlassian.confluence.attachments.ConfluenceClient.__init__",
            return_value=None,
        ):
            mixin = AttachmentsMixin()
        config = ConfluenceConfig(url=url, auth_type="basic", cloud_id=cloud_id)
        config.attachment_download_use_v1 = use_v1
        mixin.config = config
        return mixin

    def test_v1_enabled_builds_rest_endpoint(self) -> None:
        mixin = self._make_mixin(use_v1=True)
        url = mixin._resolve_attachment_download_url(
            "/download/attachments/123/foo.png?version=1&api=v2",
            attachment_id="att999",
        )
        assert url == (
            "https://example.atlassian.net/wiki"
            "/rest/api/content/123/child/attachment/att999/download?version=1"
        )

    def test_v1_preserves_only_version_param(self) -> None:
        # The v1 download endpoint documents only ``version``; keep that (so a
        # version-specific link doesn't fall back to latest) and drop the other
        # legacy query params (cacheVersion / api / ...).
        mixin = self._make_mixin(use_v1=True)
        url = mixin._resolve_attachment_download_url(
            "/download/attachments/123/foo.png?version=3&cacheVersion=1&api=v2",
            attachment_id="att999",
        )
        assert url.endswith("/att999/download?version=3")
        assert "cacheVersion" not in url
        assert "api=v2" not in url

    def test_v1_handles_relative_url_without_leading_slash(self) -> None:
        mixin = self._make_mixin(use_v1=True)
        url = mixin._resolve_attachment_download_url(
            "download/attachments/123/foo.png?version=2",
            attachment_id="att999",
        )
        assert url.endswith(
            "/rest/api/content/123/child/attachment/att999/download?version=2"
        )

    def test_v1_enabled_uses_explicit_content_id(self) -> None:
        mixin = self._make_mixin(use_v1=True)
        url = mixin._resolve_attachment_download_url(
            "/download/attachments/123/foo.png",
            attachment_id="att999",
            content_id="555",
        )
        assert "/rest/api/content/555/child/attachment/att999/download" in url

    def test_disabled_returns_legacy_link(self) -> None:
        mixin = self._make_mixin(use_v1=False)
        url = mixin._resolve_attachment_download_url(
            "/download/attachments/123/foo.png", attachment_id="att999"
        )
        assert "/download/attachments/123/" in url
        assert "/child/attachment/" not in url

    def test_missing_attachment_id_falls_back_to_legacy(self) -> None:
        mixin = self._make_mixin(use_v1=True)
        url = mixin._resolve_attachment_download_url(
            "/download/attachments/123/foo.png", attachment_id=None
        )
        assert "/download/attachments/123/" in url
        assert "/child/attachment/" not in url

    def test_auto_cloud_uses_v1(self) -> None:
        mixin = self._make_mixin(use_v1=None)
        url = mixin._resolve_attachment_download_url(
            "/download/attachments/123/foo.png", attachment_id="att999"
        )
        assert "/rest/api/content/123/child/attachment/att999/download" in url

    def test_auto_cloud_adds_wiki_prefix_for_bare_site_url(self) -> None:
        mixin = self._make_mixin(use_v1=None, url="https://example.atlassian.net")
        url = mixin._resolve_attachment_download_url(
            "/download/attachments/123/foo.png", attachment_id="att999"
        )
        assert url == (
            "https://example.atlassian.net/wiki"
            "/rest/api/content/123/child/attachment/att999/download"
        )

    def test_oauth_cloud_uses_gateway_host(self) -> None:
        mixin = self._make_mixin(use_v1=None)
        mixin.config.auth_type = "oauth"
        mixin.config.oauth_config = BYOAccessTokenOAuthConfig(
            access_token="test-token", cloud_id="cloud-123"
        )
        mixin.confluence = MagicMock()
        mixin.confluence.url = "https://api.atlassian.com/ex/confluence/cloud-123"

        url = mixin._resolve_attachment_download_url(
            "/download/attachments/123/foo.png", attachment_id="att999"
        )

        assert url == (
            "https://api.atlassian.com/ex/confluence/cloud-123/wiki"
            "/rest/api/content/123/child/attachment/att999/download"
        )

    def test_service_account_download_uses_gateway(self) -> None:
        mixin = self._make_mixin(
            use_v1=None,
            url="https://example.atlassian.net/wiki",
            cloud_id="cloud-123",
        )
        url = mixin._resolve_attachment_download_url(
            "/download/attachments/123/foo.png", attachment_id="att999"
        )
        assert url == (
            "https://api.atlassian.com/ex/confluence/cloud-123/wiki"
            "/rest/api/content/123/child/attachment/att999/download"
        )

    def test_auto_server_dc_returns_legacy(self) -> None:
        mixin = self._make_mixin(use_v1=None, url="https://confluence.example.com")
        url = mixin._resolve_attachment_download_url(
            "/download/attachments/123/foo.png", attachment_id="att999"
        )
        assert "/child/attachment/" not in url


@pytest.mark.security_regression
def test_download_refuses_directory_swapped_after_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_atlassian.confluence import ConfluenceFetcher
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
        "mcp_atlassian.confluence.attachments.validate_safe_path", validate_then_swap
    )
    fetcher = ConfluenceFetcher.__new__(ConfluenceFetcher)
    fetcher.confluence = MagicMock()
    monkeypatch.setattr(fetcher, "_ensure_same_origin", lambda url: None, raising=False)
    response = MagicMock()
    response.iter_content.return_value = [b"ATTACKER"]
    fetcher.confluence._session.get.return_value = response

    assert (
        fetcher.download_attachment("https://x/att", str(base / "dl" / "f.bin"))
        is False
    )
    assert (outside / "f.bin").read_bytes() == b"ORIGINAL"


class TestGuessAttachmentContentType:
    """Tests for _guess_attachment_content_type."""

    DIAGRAM = b'<mxfile host="drawio"><diagram name="Page-1"/></mxfile>'

    def test_drawio_extension(self) -> None:
        assert (
            _guess_attachment_content_type("diagram.drawio", b"anything")
            == DRAWIO_MEDIA_TYPE
        )

    def test_drawio_extension_is_case_insensitive(self) -> None:
        assert (
            _guess_attachment_content_type("Diagram.DRAWIO", b"anything")
            == DRAWIO_MEDIA_TYPE
        )

    def test_known_extension_uses_mimetypes(self) -> None:
        assert _guess_attachment_content_type("report.pdf", b"%PDF-1.7") == (
            "application/pdf"
        )

    def test_extensionless_diagram_bytes(self) -> None:
        assert (
            _guess_attachment_content_type("Architecture", self.DIAGRAM)
            == DRAWIO_MEDIA_TYPE
        )

    @pytest.mark.parametrize(
        "prefix", [b"\xef\xbb\xbf", b"\n  ", b"\xef\xbb\xbf\r\n\t"]
    )
    def test_extensionless_diagram_after_bom_or_whitespace(self, prefix: bytes) -> None:
        assert (
            _guess_attachment_content_type("Architecture", prefix + self.DIAGRAM)
            == DRAWIO_MEDIA_TYPE
        )

    def test_diagram_with_xml_declaration(self) -> None:
        content = b'<?xml version="1.0" encoding="UTF-8"?>\n' + self.DIAGRAM

        assert (
            _guess_attachment_content_type("Architecture", content) == DRAWIO_MEDIA_TYPE
        )

    @pytest.mark.parametrize("filename", ["Network.com", "Arch v1.ai", "Flow.md"])
    def test_diagram_title_with_dot_is_not_taken_for_an_extension(
        self, filename: str
    ) -> None:
        assert (
            _guess_attachment_content_type(filename, self.DIAGRAM) == DRAWIO_MEDIA_TYPE
        )

    def test_extensionless_diagram_memoryview(self) -> None:
        assert (
            _guess_attachment_content_type("Architecture", memoryview(self.DIAGRAM))
            == DRAWIO_MEDIA_TYPE
        )

    def test_non_seekable_stream_is_not_read(self) -> None:
        stream = Mock()
        stream.seekable.return_value = False

        assert (
            _guess_attachment_content_type("Architecture", stream)
            == "application/octet-stream"
        )
        stream.read.assert_not_called()

    def test_extensionless_diagram_file_object_keeps_position(self) -> None:
        file_obj = io.BytesIO(self.DIAGRAM)

        assert (
            _guess_attachment_content_type("Architecture", file_obj)
            == DRAWIO_MEDIA_TYPE
        )
        assert file_obj.tell() == 0
        assert file_obj.read() == self.DIAGRAM

    def test_file_object_read_position_is_restored_mid_stream(self) -> None:
        file_obj = io.BytesIO(b"xx" + self.DIAGRAM)
        file_obj.seek(2)

        assert (
            _guess_attachment_content_type("Architecture", file_obj)
            == DRAWIO_MEDIA_TYPE
        )
        assert file_obj.tell() == 2

    def test_extensionless_non_diagram_bytes(self) -> None:
        assert (
            _guess_attachment_content_type("README", b"just some text")
            == "application/octet-stream"
        )

    def test_extensionless_non_diagram_file_object(self) -> None:
        file_obj = io.BytesIO(b"<html><body/></html>")

        assert (
            _guess_attachment_content_type("page", file_obj)
            == "application/octet-stream"
        )
        assert file_obj.tell() == 0

    def test_extensionless_empty_content(self) -> None:
        assert (
            _guess_attachment_content_type("empty", b"") == "application/octet-stream"
        )
